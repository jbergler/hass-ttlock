"""Test ttlock setup process."""

import asyncio
from datetime import datetime, timedelta
import logging
from types import MappingProxyType
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

from aiohttp import ClientResponseError, RequestInfo
import dateparser
from multidict import CIMultiDict, CIMultiDictProxy
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from yarl import URL

from custom_components.ttlock.api import AuthFailed, RequestFailed, TTLockApi
from custom_components.ttlock.ble import BleData
from custom_components.ttlock.ble_protocol import LockStatus
from custom_components.ttlock.capture import LockTrafficCapture
from custom_components.ttlock.const import (
    CONF_BLUETOOTH_ENABLED,
    CONF_POLL_INTERVAL,
    CONF_SLOW_POLL_INTERVAL,
    DOMAIN,
    TT_GATEWAYS,
)
from custom_components.ttlock.coordinator import (
    LOCAL_REFRESH_INTERVAL,
    RETRY_INTERVAL,
    REVERIFY_GRACE,
    GatewaysUpdateCoordinator,
    LockState,
    LockUpdateCoordinator,
    SensorData,
    async_add_when_sensor_present,
    door_state_known,
    lock_action,
)
from custom_components.ttlock.models import (
    Gateway,
    GatewayLink,
    LockState as WireLockState,
    LockSummary,
    PassageModeConfig,
    WebhookEvent,
)
from custom_components.ttlock.store import LockStateStore
from homeassistant.config_entries import ConfigEntry
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    BASIC_LOCK_DETAILS,
    LOCK_STATE_LOCKED,
    LOCK_STATE_UNKNOWN,
    LOCK_STATE_UNLOCKED,
    LOCK_STATE_UNLOCKED_DOOR_CLOSED,
    PASSAGE_MODE_6_TO_6_7_DAYS,
    PASSAGE_MODE_ALL_DAY_WEEKDAYS,
    WEBHOOK_LOCK_10AM_UTC,
    WEBHOOK_SENSOR_CLOSE,
    WEBHOOK_SENSOR_OPEN,
    WEBHOOK_UNLOCK_10AM_UTC,
    webhook_event,
)


@pytest.fixture(params=[{"auto_lock_seconds": 30}])
def lock_state(request):
    return LockState(
        name="Test Lock",
        mac="00:00:00:00:00:00",
        auto_lock_seconds=request.param["auto_lock_seconds"],
    )


def ts(time: str = "now"):
    return dateparser.parse(time)


def _patch_lock_state(monkeypatch, state, on_read=None):
    """Replace the cloud lock-state read; `on_read` runs inside the await."""

    async def mock_get_lock_state(*args, **kwargs):
        if on_read is not None:
            on_read()
        return WireLockState.model_validate(state)

    monkeypatch.setattr(
        "custom_components.ttlock.api.TTLockApi.get_lock_state",
        mock_get_lock_state,
    )


class TestLockState:
    class TestPassageModeActive:
        @pytest.mark.parametrize(
            "time",
            [
                "6am on Sunday",
                "10am on Wednesday",
                "5:59pm on Friday",
            ],
        )
        def test_is_true_during_set_passage_mode_times(self, lock_state, time):
            lock_state.passage_mode_config = PassageModeConfig.model_validate(
                PASSAGE_MODE_6_TO_6_7_DAYS
            )
            assert lock_state.passage_mode_active(ts(time)) is True

        @pytest.mark.parametrize(
            "time",
            [
                "Midnight on Monday",
                "5:59am on Tuesday",
                "6pm on Thursday",
                "11:59pm on Sunday",
            ],
        )
        def test_is_false_outside_set_passage_mode_times(self, lock_state, time):
            lock_state.passage_mode_config = PassageModeConfig.model_validate(
                PASSAGE_MODE_6_TO_6_7_DAYS
            )
            assert lock_state.passage_mode_active(ts(time)) is False

    class TestAutoLockDelay:
        @pytest.mark.parametrize(
            "lock_state", [{"auto_lock_seconds": -1}], indirect=True
        )
        def test_is_none_without_config(self, lock_state):
            assert lock_state.auto_lock_delay(ts()) is None

        def test_is_auto_lock_without_passage_mode(self, lock_state):
            assert lock_state.auto_lock_delay(ts()) == lock_state.auto_lock_seconds

        @pytest.mark.parametrize(
            "time",
            [
                "Midnight on Monday",
                "5:59am on Tuesday",
                "6pm on Thursday",
                "11:59pm on Sunday",
            ],
        )
        def test_is_auto_lock_outside_set_passage_mode_times(self, lock_state, time):
            lock_state.passage_mode_config = PassageModeConfig.model_validate(
                PASSAGE_MODE_6_TO_6_7_DAYS
            )
            assert lock_state.auto_lock_delay(ts(time)) == lock_state.auto_lock_seconds

        @pytest.mark.parametrize(
            "time",
            [
                "6am on Sunday",
                "10am on Wednesday",
                "5:59pm on Friday",
            ],
        )
        def test_is_none_during_set_passage_mode_times(self, lock_state, time):
            lock_state.passage_mode_config = PassageModeConfig.model_validate(
                PASSAGE_MODE_6_TO_6_7_DAYS
            )
            assert lock_state.auto_lock_delay(ts(time)) is None

        @pytest.mark.parametrize(
            "time",
            [
                "1am on Monday",
                "3pm on Thursday",
                "11:30pm on Friday",
            ],
        )
        def test_is_none_when_passage_mode_is_all_day(self, lock_state, time):
            lock_state.passage_mode_config = PassageModeConfig.model_validate(
                PASSAGE_MODE_ALL_DAY_WEEKDAYS
            )
            assert lock_state.auto_lock_delay(ts(time)) is None


class TestAsyncAddWhenSensorPresent:
    """coordinator.py's __init__.py always calls this before a lock's first
    refresh has run (see async_add_when_sensor_present's own docstring), so
    the "already present" branch is never exercised through the real
    component_setup flow - test it directly as a unit instead.
    """

    async def test_adds_immediately_when_already_present(
        self, coordinator: LockUpdateCoordinator
    ):
        coordinator.data.sensor = SensorData(battery=50)
        calls = []

        async_add_when_sensor_present(coordinator, lambda: calls.append(True))

        assert calls == [True]

    async def test_defers_until_presence_confirmed(
        self, coordinator: LockUpdateCoordinator
    ):
        calls = []

        async_add_when_sensor_present(coordinator, lambda: calls.append(True))
        assert calls == []

        coordinator.data.sensor = SensorData(battery=50)
        coordinator.async_update_listeners()

        assert calls == [True]

    async def test_a_door_state_alone_is_enough_for_the_door_entity(
        self, coordinator: LockUpdateCoordinator
    ):
        """A lock with a built-in contact reports the door and has no
        accessory, so the door entity waits for the state, not the accessory.
        """
        calls = []

        async_add_when_sensor_present(
            coordinator, lambda: calls.append(True), ready=door_state_known
        )
        coordinator.data.sensor = SensorData(opened=True)
        coordinator.async_update_listeners()

        assert calls == [True]

    async def test_a_door_state_alone_does_not_add_the_accessory_battery(
        self, coordinator: LockUpdateCoordinator
    ):
        """There is no accessory to report a battery for."""
        calls = []

        async_add_when_sensor_present(coordinator, lambda: calls.append(True))
        coordinator.data.sensor = SensorData(opened=True)
        coordinator.async_update_listeners()

        assert calls == []

    async def test_listener_is_removed_after_firing(
        self, coordinator: LockUpdateCoordinator
    ):
        calls = []

        async_add_when_sensor_present(coordinator, lambda: calls.append(True))

        coordinator.data.sensor = SensorData(battery=50)
        coordinator.async_update_listeners()
        coordinator.async_update_listeners()

        assert calls == [True]


class TestLockUpdateCoordinator:
    class TestAsyncRefresh:
        async def test_coordinator_loads_data(
            self, coordinator: LockUpdateCoordinator, mock_api_responses
        ):
            mock_api_responses("default")
            await coordinator.async_refresh()

            assert coordinator.data.name == BASIC_LOCK_DETAILS["lockAlias"]
            assert coordinator.data.locked is False
            assert coordinator.data.sensor is None
            assert coordinator.data.action_pending is False
            assert coordinator.data.last_user is None
            assert coordinator.data.last_reason is None
            assert coordinator.data.features is not None

        async def test_coordinator_loads_sensor_data(
            self, coordinator: LockUpdateCoordinator, mock_api_responses
        ):
            mock_api_responses("with_sensor")
            await coordinator.async_refresh()

            assert coordinator.data.sensor is not None
            assert coordinator.data.sensor.opened is False
            assert coordinator.data.sensor.battery == 85
            assert coordinator.data.sensor.last_fetched is not None
            assert coordinator.data.sensor.last_fetched > dt_util.now() - timedelta(
                seconds=3
            )

        async def test_a_cloud_read_refreshes_the_battery(
            self,
            coordinator: LockUpdateCoordinator,
            mock_api_responses,
            monkeypatch,
        ):
            """queryOpenState reads the battery at the same moment as the
            bolt, where lock/detail's copy is as old as the lock's last
            check-in.
            """
            mock_api_responses("default")
            await coordinator.async_refresh()
            assert coordinator.data.battery_level == 90

            async def mock_get_lock_state_half_empty(*args, **kwargs):
                return WireLockState.model_validate(
                    {**LOCK_STATE_UNLOCKED, "electricQuantity": 55}
                )

            monkeypatch.setattr(
                "custom_components.ttlock.api.TTLockApi.get_lock_state",
                mock_get_lock_state_half_empty,
            )

            await coordinator.async_refresh()
            assert coordinator.data.battery_level == 55

        async def test_a_cloud_unknown_does_not_claim_the_door_is_closed(
            self, coordinator: LockUpdateCoordinator, mock_api_responses
        ):
            """queryOpenState omits sensorState when the lock can't read its
            door; the last known state beats inventing a closed one.
            """
            mock_api_responses("sensor_state_unknown")
            await coordinator.async_refresh()
            assert coordinator.data.sensor is not None
            assert coordinator.data.sensor.opened is None

            coordinator.data.sensor.opened = True
            await coordinator.async_refresh()

            assert coordinator.data.sensor.opened is True

        async def test_a_cloud_door_state_needs_no_accessory(
            self, coordinator: LockUpdateCoordinator, mock_api_responses
        ):
            """A lock with a built-in door contact reports the door in
            queryOpenState and has no accessory for doorSensor/query to
            describe, so requiring one threw that door state away.
            """
            mock_api_responses("door_without_accessory")
            await coordinator.async_refresh()

            assert coordinator.data.sensor is not None
            assert coordinator.data.sensor.present is False
            assert coordinator.data.sensor.opened is False

        async def test_coordinator_handles_missing_sensor(
            self, coordinator: LockUpdateCoordinator, mock_api_responses
        ):
            mock_api_responses("sensor_not_installed")
            await coordinator.async_refresh()

            assert coordinator.data.sensor is not None
            assert coordinator.data.sensor.present is False
            assert coordinator.data.sensor.last_fetched is not None
            assert coordinator.data.sensor.last_fetched > dt_util.now() - timedelta(
                seconds=3
            )

        async def test_sensor_data_only_fetched_once(
            self, coordinator: LockUpdateCoordinator, mock_api_responses
        ):
            mock_api_responses("with_sensor")

            await coordinator.async_refresh()
            assert coordinator.data.sensor is not None
            t0 = coordinator.data.sensor.last_fetched

            await coordinator.async_refresh()
            assert coordinator.data.sensor is not None
            t1 = coordinator.data.sensor.last_fetched

            assert t0 == t1

        async def test_present_sensor_battery_refetched_after_a_day(
            self, coordinator: LockUpdateCoordinator, mock_api_responses
        ):
            mock_api_responses("with_sensor")

            await coordinator.async_refresh()
            assert coordinator.data.sensor is not None
            coordinator.data.sensor.last_fetched = dt_util.now() - timedelta(days=2)

            await coordinator.async_refresh()

            assert coordinator.data.sensor is not None
            assert coordinator.data.sensor.last_fetched > dt_util.now() - timedelta(
                seconds=3
            )

        async def test_locked_state_reverified_every_refresh(
            self,
            coordinator: LockUpdateCoordinator,
            mock_api_responses,
            monkeypatch,
        ):
            mock_api_responses("default")
            await coordinator.async_refresh()
            assert coordinator.data.locked is False

            async def mock_get_lock_state_locked(*args, **kwargs):
                return WireLockState.model_validate(LOCK_STATE_LOCKED)

            monkeypatch.setattr(
                "custom_components.ttlock.api.TTLockApi.get_lock_state",
                mock_get_lock_state_locked,
            )

            await coordinator.async_refresh()
            assert coordinator.data.locked is True

        async def test_an_action_finishing_mid_poll_does_not_stay_pending(
            self,
            coordinator: LockUpdateCoordinator,
            mock_api_responses,
            monkeypatch,
        ):
            """The poll copies state before its awaits; an action that ends
            while they are in flight must not be resurrected by that copy.
            """
            mock_api_responses("default")
            await coordinator.async_refresh()

            action = lock_action(coordinator)
            action.__enter__()

            _patch_lock_state(
                monkeypatch,
                LOCK_STATE_LOCKED,
                on_read=lambda: action.__exit__(None, None, None),
            )

            await coordinator.async_refresh()

            assert coordinator.data.locked is True
            assert coordinator.data.action_pending is False

        async def test_an_action_starting_mid_poll_stays_pending(
            self,
            coordinator: LockUpdateCoordinator,
            mock_api_responses,
            monkeypatch,
        ):
            mock_api_responses("default")
            await coordinator.async_refresh()

            action = lock_action(coordinator)
            _patch_lock_state(monkeypatch, LOCK_STATE_LOCKED, on_read=action.__enter__)

            await coordinator.async_refresh()
            assert coordinator.data.action_pending is True

            action.__exit__(None, None, None)
            assert coordinator.data.action_pending is False

        async def test_a_lock_finishing_mid_poll_keeps_its_state(
            self,
            coordinator: LockUpdateCoordinator,
            mock_api_responses,
            monkeypatch,
        ):
            """A lock command sets `locked` when the cloud call returns. A
            poll that read the bolt before that must not put the old state
            back.
            """
            mock_api_responses("default")
            await coordinator.async_refresh()
            assert coordinator.data.locked is False

            def finish_lock():
                coordinator.data.locked = True

            _patch_lock_state(monkeypatch, LOCK_STATE_UNLOCKED, on_read=finish_lock)

            await coordinator.async_refresh()

            assert coordinator.data.locked is True

        async def test_a_webhook_during_a_poll_is_not_overwritten(
            self,
            coordinator: LockUpdateCoordinator,
            mock_api_responses,
            monkeypatch,
        ):
            """A webhook replaces `self.data` while the poll awaits; the
            poll's older copy must not undo it.
            """
            mock_api_responses("default")
            await coordinator.async_refresh()
            assert coordinator.data.locked is False

            def webhook_locks():
                coordinator._process_webhook_data(webhook_event(WEBHOOK_LOCK_10AM_UTC))

            _patch_lock_state(monkeypatch, LOCK_STATE_UNLOCKED, on_read=webhook_locks)

            await coordinator.async_refresh()

            assert coordinator.data.locked is True
            assert coordinator.data.battery_level == 40
            assert coordinator.data.last_user == "test"
            assert coordinator.data.last_reason == "lock by lock key"

        async def test_a_door_that_opens_mid_read_stays_open(
            self,
            coordinator: LockUpdateCoordinator,
            mock_api_responses,
            monkeypatch,
        ):
            """The lock answered before the door opened."""
            mock_api_responses("with_sensor")
            await coordinator.async_refresh()
            assert coordinator.data.sensor is not None
            assert coordinator.data.sensor.opened is False

            _patch_lock_state(
                monkeypatch,
                LOCK_STATE_UNLOCKED_DOOR_CLOSED,
                on_read=lambda: coordinator._process_webhook_data(
                    webhook_event(WEBHOOK_SENSOR_OPEN)
                ),
            )
            await coordinator.async_refresh()

            assert coordinator.data.sensor.opened is True

        async def test_a_cloud_unknown_does_not_claim_the_lock_is_unlocked(
            self,
            coordinator: LockUpdateCoordinator,
            mock_api_responses,
            monkeypatch,
        ):
            """queryOpenState answers `2` for a lock it could not reach.

            A bolt nobody could read is neither locked nor unlocked, and the
            lock entity says so instead of picking one.
            """
            mock_api_responses("locked")
            await coordinator.async_refresh()
            assert coordinator.data.locked is True

            async def mock_get_lock_state_unknown(*args, **kwargs):
                return WireLockState.model_validate(LOCK_STATE_UNKNOWN)

            monkeypatch.setattr(
                "custom_components.ttlock.api.TTLockApi.get_lock_state",
                mock_get_lock_state_unknown,
            )

            await coordinator.async_refresh()
            assert coordinator.data.locked is None

        async def test_a_lock_that_only_ever_answers_unknown_stays_unknown(
            self, coordinator: LockUpdateCoordinator, mock_api_responses
        ):
            mock_api_responses("state_unknown")
            await coordinator.async_refresh()

            assert coordinator.data.locked is None

        async def test_a_lock_that_answered_unknown_still_goes_unavailable(
            self,
            coordinator: LockUpdateCoordinator,
            mock_api_responses,
            monkeypatch,
        ):
            """An unknown answer is still an answer.

            Not being able to read the lock at all is a different thing from
            the lock telling us it doesn't know, and keeps the unavailable
            path that a published `None` can no longer stand in for.
            """
            mock_api_responses("state_unknown")
            await coordinator.async_refresh()
            assert coordinator.data.locked is None
            assert coordinator.last_update_success is True

            async def mock_get_lock_state_fails(*args, **kwargs):
                raise RequestFailed("boom")

            monkeypatch.setattr(
                "custom_components.ttlock.api.TTLockApi.get_lock_state",
                mock_get_lock_state_fails,
            )

            await coordinator.async_refresh()

            assert coordinator.last_update_success is False

        async def test_first_lock_state_fetch_failure_tolerated(
            self,
            coordinator: LockUpdateCoordinator,
            mock_api_responses,
            monkeypatch,
        ):
            mock_api_responses("default")

            async def mock_get_lock_state_fails(*args, **kwargs):
                raise RequestFailed("boom")

            monkeypatch.setattr(
                "custom_components.ttlock.api.TTLockApi.get_lock_state",
                mock_get_lock_state_fails,
            )

            await coordinator.async_refresh()

            assert coordinator.data.locked is None
            assert coordinator.last_update_success is True

        async def test_lock_state_reverification_failure_marks_unavailable(
            self,
            coordinator: LockUpdateCoordinator,
            mock_api_responses,
            monkeypatch,
        ):
            mock_api_responses("default")
            await coordinator.async_refresh()
            assert coordinator.data.locked is False
            assert coordinator.last_update_success is True

            async def mock_get_lock_state_fails(*args, **kwargs):
                raise RequestFailed("boom")

            monkeypatch.setattr(
                "custom_components.ttlock.api.TTLockApi.get_lock_state",
                mock_get_lock_state_fails,
            )

            await coordinator.async_refresh()

            assert coordinator.last_update_success is False

        async def test_non_connectable_lock_never_polled(self, hass, api):
            config_entry = MockConfigEntry(domain=DOMAIN)
            config_entry.add_to_hass(hass)
            summary = LockSummary(
                lockId=1,
                lockAlias="No Gateway",
                lockMac="00:00:00:00:00:01",
                hasGateway=0,
                userType="110301",
            )
            coordinator = LockUpdateCoordinator(
                hass,
                config_entry,
                api,
                summary,
                LockTrafficCapture(),
                LockStateStore(hass),
            )

            assert coordinator.connectable is False
            assert coordinator.update_interval is None

            await coordinator.async_refresh()

            assert coordinator.last_update_success is False

    class TestReverifyGrace:
        """A lock the radio can hear rides out a couple of failed state reads.

        One connection that didn't take says nothing about the bolt; a lock
        nothing can hear still goes unavailable on the first failure.
        """

        @pytest.fixture
        async def verified(self, coordinator, mock_api_responses):
            """The coordinator, holding a state it has verified once."""
            mock_api_responses("default")
            await coordinator.async_refresh()
            assert coordinator.data.locked is False
            return coordinator

        @pytest.fixture
        def cloud_state(self, monkeypatch):
            """Control whether lock/queryOpenState answers; returns the switch."""
            failing = False

            async def get_lock_state(self, lock_id):
                if failing:
                    raise RequestFailed("boom")
                return WireLockState.model_validate(LOCK_STATE_LOCKED)

            def _set(fails: bool) -> None:
                nonlocal failing
                failing = fails

            monkeypatch.setattr(
                "custom_components.ttlock.api.TTLockApi.get_lock_state",
                get_lock_state,
            )
            return _set

        async def test_an_audible_lock_rides_out_one_failed_read(
            self, verified, cloud_state
        ):
            verified.ble = BleData(rssi=-60, connectable=True)
            cloud_state(fails=True)

            await verified.async_refresh()

            assert verified.last_update_success is True
            assert verified.data.locked is False
            assert verified.update_interval == RETRY_INTERVAL

        async def test_the_grace_runs_out(self, verified, cloud_state):
            verified.ble = BleData(rssi=-60, connectable=True)
            cloud_state(fails=True)

            for _ in range(REVERIFY_GRACE):
                await verified.async_refresh()
                assert verified.last_update_success is True
            await verified.async_refresh()

            assert verified.last_update_success is False
            assert verified.update_interval == verified._poll_interval

        async def test_a_lock_that_stays_silent_is_not_retried_forever(
            self, verified, cloud_state
        ):
            """Past the grace every poll is a failed GATT session; keep them rare."""
            verified.ble = BleData(rssi=-60, connectable=True)
            cloud_state(fails=True)
            for _ in range(REVERIFY_GRACE):
                await verified.async_refresh()

            for _ in range(3):
                await verified.async_refresh()
                assert verified.last_update_success is False
                assert verified.update_interval == verified._poll_interval

        async def test_recovery_after_the_grace_ran_out(self, verified, cloud_state):
            verified.ble = BleData(rssi=-60, connectable=True)
            cloud_state(fails=True)
            for _ in range(REVERIFY_GRACE + 1):
                await verified.async_refresh()

            cloud_state(fails=False)
            await verified.async_refresh()

            assert verified.last_update_success is True
            assert verified._reverify_failures == 0
            assert verified.update_interval == verified._poll_interval

        async def test_one_good_read_resets_the_grace(self, verified, cloud_state):
            verified.ble = BleData(rssi=-60, connectable=True)
            cloud_state(fails=True)
            for _ in range(REVERIFY_GRACE):
                await verified.async_refresh()

            cloud_state(fails=False)
            await verified.async_refresh()
            assert verified.update_interval == timedelta(minutes=30)

            cloud_state(fails=True)
            for _ in range(REVERIFY_GRACE):
                await verified.async_refresh()
                assert verified.last_update_success is True

        async def test_a_silent_lock_gets_no_grace(self, verified, cloud_state):
            cloud_state(fails=True)

            await verified.async_refresh()

            assert verified.last_update_success is False
            assert verified.update_interval == timedelta(minutes=30)

        async def test_a_passive_sighting_gets_no_grace(self, verified, cloud_state):
            verified.ble = BleData(rssi=-60, connectable=False)
            cloud_state(fails=True)

            await verified.async_refresh()

            assert verified.last_update_success is False

        async def test_an_online_gateway_grants_grace_without_ble(
            self, hass, verified, cloud_state, api
        ):
            gw_coord = GatewaysUpdateCoordinator(hass, verified.config_entry, api)
            gw_coord.last_update_success = True
            gw_coord.data = {
                1: Gateway(
                    gatewayId=1,
                    gatewayMac="00:00:00:00:00:01",
                    gatewayName="Front Gateway",
                    isOnline=True,
                )
            }
            hass.data.setdefault(DOMAIN, {})[verified.config_entry.entry_id] = {
                TT_GATEWAYS: gw_coord
            }

            # Fallback when data.gateways is empty uses any online gateway in gw_coord
            assert verified.gateway_online is True

            # Explicit link in data.gateways checks the linked gateway's online status
            verified.data.gateways = [
                GatewayLink(
                    gatewayId=1,
                    gatewayName="Front Gateway",
                    gatewayMac="00:00:00:00:00:01",
                    rssi=-68,
                )
            ]
            assert verified.gateway_online is True

            cloud_state(fails=True)
            await verified.async_refresh()
            assert verified.last_update_success is True
            assert verified.update_interval == RETRY_INTERVAL

            # Webhook state update resets reverify failures and restores poll interval
            verified._process_webhook_data(webhook_event(WEBHOOK_LOCK_10AM_UTC))
            assert verified._reverify_failures == 0
            assert verified.update_interval == verified._poll_interval

            # Unsuccessful gw_coord or non-gateway lock returns gateway_online False
            gw_coord.last_update_success = False
            assert verified.gateway_online is False
            verified.has_gateway = False
            assert verified.gateway_online is False

    class TestLocalRefresh:
        """Between polls, a lock only the radio can reach is asked again.

        Asking costs the lock's battery, so every test here is about not
        asking when it buys nothing.
        """

        @staticmethod
        def _gatewayless(hass, api, options=None) -> LockUpdateCoordinator:
            config_entry = MockConfigEntry(domain=DOMAIN, options=options or {})
            config_entry.add_to_hass(hass)
            summary = LockSummary(
                lockId=1,
                lockAlias="No Gateway",
                lockMac="00:00:00:00:00:00",
                hasGateway=0,
                userType="110301",
            )
            return LockUpdateCoordinator(
                hass,
                config_entry,
                api,
                summary,
                LockTrafficCapture(),
                LockStateStore(hass),
            )

        @pytest.fixture
        async def gatewayless(self, hass, api):
            lock = self._gatewayless(hass, api)
            yield lock
            await lock.async_shutdown()

        @pytest.fixture
        def heard(self, gatewayless) -> LockUpdateCoordinator:
            gatewayless.ble = BleData(rssi=-60, connectable=True)
            gatewayless.data.locked = False
            return gatewayless

        @pytest.fixture
        def radio(self, monkeypatch):
            """Script what the radio answers; returns the setter."""

            def _answers(status: LockStatus | None) -> None:
                async def async_read_state_ble(self):
                    return status

                monkeypatch.setattr(
                    LockUpdateCoordinator, "async_read_state_ble", async_read_state_ble
                )

            return _answers

        @pytest.fixture
        def radio_untouched(self, monkeypatch):
            async def async_read_state_ble(self):
                raise AssertionError("the radio should not have been used")

            monkeypatch.setattr(
                LockUpdateCoordinator, "async_read_state_ble", async_read_state_ble
            )

        async def test_a_cloud_reachable_lock_is_left_alone(
            self, coordinator, radio_untouched
        ):
            """It already has the webhook, which is faster and free."""
            coordinator.ble = BleData(rssi=-60, connectable=True)

            await coordinator._async_local_refresh(dt_util.utcnow())

        async def test_a_lock_out_of_range_is_not_dialled(
            self, gatewayless, radio_untouched
        ):
            await gatewayless._async_local_refresh(dt_util.utcnow())

        async def test_a_lock_with_bluetooth_turned_off_is_not_dialled(
            self, hass, api, radio_untouched
        ):
            lock = self._gatewayless(hass, api, {CONF_BLUETOOTH_ENABLED: False})
            lock.ble = BleData(rssi=-60, connectable=True)

            await lock._async_local_refresh(dt_util.utcnow())

        async def test_a_bolt_that_moved_is_published(self, heard, radio):
            heard.data.sensor = SensorData(battery=50)
            radio(LockStatus(battery=87, locked=True, door_open=False))
            notified = Mock()
            heard.async_update_listeners = notified

            await heard._async_local_refresh(dt_util.utcnow())

            assert heard.data.locked is True
            assert heard.data.battery_level == 87
            assert heard.data.sensor.opened is False
            assert notified.call_count == 1

        async def test_a_webhook_older_than_the_local_read_is_ignored(
            self, heard, radio
        ):
            radio(LockStatus(battery=87, locked=True, door_open=None))
            await heard._async_local_refresh(dt_util.utcnow())

            heard._process_webhook_data(
                webhook_event(
                    {**WEBHOOK_UNLOCK_10AM_UTC, "lockId": heard.lock_id},
                    made=-timedelta(minutes=1),
                )
            )

            assert heard.data.locked is True

        async def test_a_lock_without_a_door_gets_no_door_state(self, heard, radio):
            """No door byte in the reply, so there is nothing to publish."""
            heard.data.sensor = SensorData()
            radio(LockStatus(battery=87, locked=True, door_open=None))

            await heard._async_local_refresh(dt_util.utcnow())

            assert heard.data.locked is True
            assert heard.data.sensor.opened is None

        async def test_a_door_reported_by_the_lock_needs_no_accessory(
            self, heard, radio
        ):
            """Only a lock with a door to report sends the byte, and a door
            built into the lock has no accessory for doorSensor/query to find -
            so the reading is the whole evidence of presence.
            """
            heard.data.sensor = SensorData()
            radio(LockStatus(battery=87, locked=True, door_open=True))

            await heard._async_local_refresh(dt_util.utcnow())

            assert heard.data.sensor.opened is True
            assert door_state_known(heard.data.sensor)

        async def test_a_lock_that_cannot_have_a_door_is_left_alone(self, heard, radio):
            """No door-sensor feature bit, so there is no sensor to fill in."""
            heard.data.sensor = None
            radio(LockStatus(battery=87, locked=True, door_open=True))

            await heard._async_local_refresh(dt_util.utcnow())

            assert heard.data.sensor is None

        async def test_publishing_does_not_reschedule_the_poll(self, heard, radio):
            """`async_set_updated_data` would restart the poll timer; at this
            cadence the poll, and the lock/detail read with it, would never
            come round again."""
            radio(LockStatus(battery=87, locked=True, door_open=None))
            set_updated = Mock()
            heard.async_set_updated_data = set_updated

            await heard._async_local_refresh(dt_util.utcnow())

            assert heard.data.locked is True
            assert set_updated.call_count == 0

        async def test_a_failed_read_publishes_nothing_and_spends_no_grace(
            self, heard, radio
        ):
            radio(None)
            notified = Mock()
            heard.async_update_listeners = notified

            await heard._async_local_refresh(dt_util.utcnow())

            assert heard.data.locked is False
            assert heard._reverify_failures == 0
            assert notified.call_count == 0

        async def test_a_reply_without_a_bolt_publishes_nothing(self, heard, radio):
            radio(LockStatus(battery=None, locked=None, door_open=None))
            notified = Mock()
            heard.async_update_listeners = notified

            await heard._async_local_refresh(dt_util.utcnow())

            assert heard.data.locked is False
            assert notified.call_count == 0

        async def test_a_bolt_that_did_not_move_notifies_nobody(self, heard, radio):
            heard.data.locked = True
            heard.data.battery_level = 87
            radio(LockStatus(battery=87, locked=True, door_open=None))
            notified = Mock()
            heard.async_update_listeners = notified

            await heard._async_local_refresh(dt_util.utcnow())

            assert notified.call_count == 0

        async def test_a_successful_read_ends_the_grace_period(self, heard, radio):
            heard._reverify_failures = 2
            heard.update_interval = RETRY_INTERVAL
            radio(LockStatus(battery=87, locked=True, door_open=None))

            await heard._async_local_refresh(dt_util.utcnow())

            assert heard._reverify_failures == 0
            assert heard.update_interval == heard._poll_interval

        async def test_the_timer_fires_on_schedule(self, hass, heard, radio):
            radio(LockStatus(battery=87, locked=True, door_open=None))
            unsubscribe = heard.async_start_local_refresh()

            async_fire_time_changed(hass, dt_util.utcnow() + LOCAL_REFRESH_INTERVAL)
            await hass.async_block_till_done()

            assert heard.data.locked is True
            unsubscribe()

        async def test_the_timer_is_unsubscribable(self, hass, heard, radio_untouched):
            unsubscribe = heard.async_start_local_refresh()
            unsubscribe()

            async_fire_time_changed(hass, dt_util.utcnow() + LOCAL_REFRESH_INTERVAL)
            await hass.async_block_till_done()

    class TestGatewayLinks:
        """gateway/listByLock results feed LockState.gateways/best_gateway,
        and device_info.via_device_id (see coordinator.py's device_info
        docstring for why this matters)."""

        @pytest.mark.parametrize("with_gateway", [False, True])
        async def test_refresh_accepts_device_info_without_pop(
            self,
            hass,
            coordinator: LockUpdateCoordinator,
            mock_api_responses,
            monkeypatch,
            with_gateway,
        ):
            mock_api_responses("default")
            await coordinator.async_refresh()

            info = dict(coordinator.device_info)
            assert coordinator.config_entry is not None
            registry = dr.async_get(hass)
            gateway = registry.async_get_or_create(
                config_entry_id=coordinator.config_entry.entry_id,
                identifiers={(DOMAIN, "00:00:00:00:00:02")},
                name="Strong",
            )
            if with_gateway:
                info["via_device_id"] = gateway.id
            monkeypatch.setattr(
                LockUpdateCoordinator,
                "device_info",
                PropertyMock(return_value=MappingProxyType(info)),
            )

            await coordinator.async_refresh()

            device = registry.async_get_device_by_identifier(
                (DOMAIN, coordinator.data.mac), coordinator.config_entry.entry_id
            )
            assert device is not None
            assert device.name == info["name"]
            assert device.model == info["model"]
            assert device.via_device_id == (gateway.id if with_gateway else None)
            assert ("via_device_id" in info) == with_gateway

        async def test_best_gateway_by_rssi_and_via_device_id(
            self,
            hass,
            coordinator: LockUpdateCoordinator,
            mock_api_responses,
            monkeypatch,
        ):
            mock_api_responses("default")
            assert coordinator.config_entry is not None
            gateway = dr.async_get(hass).async_get_or_create(
                config_entry_id=coordinator.config_entry.entry_id,
                identifiers={(DOMAIN, "00:00:00:00:00:02")},
                name="Strong",
            )

            async def mock_get_gateways_for_lock(*args, **kwargs):
                return [
                    GatewayLink(
                        gatewayId=2,
                        gatewayName="Strong",
                        gatewayMac="00:00:00:00:00:02",
                        rssi=-60,
                    ),
                    GatewayLink(
                        gatewayId=1,
                        gatewayName="Weak",
                        gatewayMac="00:00:00:00:00:01",
                        rssi=-85,
                    ),
                ]

            monkeypatch.setattr(
                "custom_components.ttlock.api.TTLockApi.get_gateways_for_lock",
                mock_get_gateways_for_lock,
            )

            await coordinator.async_refresh()

            assert coordinator.data.best_gateway is not None
            assert coordinator.data.best_gateway.name == "Strong"
            assert coordinator.device_info["via_device_id"] == gateway.id

        async def test_refresh_links_lock_device_to_gateway_by_id(
            self,
            hass,
            coordinator: LockUpdateCoordinator,
            mock_api_responses,
            monkeypatch,
        ):
            """_async_refresh_finished links the lock's device to the gateway
            via via_device_id (resolved ourselves), not the deprecated
            `via_device` identifier tuple removed in HA 2027.8.0."""
            mock_api_responses("default")

            assert coordinator.config_entry is not None
            registry = dr.async_get(hass)
            gateway = registry.async_get_or_create(
                config_entry_id=coordinator.config_entry.entry_id,
                identifiers={(DOMAIN, "00:00:00:00:00:02")},
                name="Strong",
            )
            lookup = Mock(wraps=registry.async_get_device_by_identifier)
            monkeypatch.setattr(registry, "async_get_device_by_identifier", lookup)
            monkeypatch.setattr(
                registry,
                "async_get_device",
                Mock(side_effect=AssertionError("Deprecated lookup called")),
            )

            async def mock_get_gateways_for_lock(*args, **kwargs):
                return [
                    GatewayLink(
                        gatewayId=2,
                        gatewayName="Strong",
                        gatewayMac="00:00:00:00:00:02",
                        rssi=-60,
                    ),
                ]

            monkeypatch.setattr(
                "custom_components.ttlock.api.TTLockApi.get_gateways_for_lock",
                mock_get_gateways_for_lock,
            )

            await coordinator.async_refresh()

            lock_device = registry.async_get_device_by_identifier(
                (DOMAIN, coordinator.data.mac), coordinator.config_entry.entry_id
            )
            assert lock_device is not None
            assert lock_device.via_device_id == gateway.id
            lookup.assert_any_call(
                (DOMAIN, "00:00:00:00:00:02"), coordinator.config_entry.entry_id
            )

        @pytest.mark.parametrize("other_entry_gateway", [False, True])
        async def test_refresh_tolerates_unregistered_gateway(
            self,
            hass,
            coordinator: LockUpdateCoordinator,
            mock_api_responses,
            monkeypatch,
            other_entry_gateway,
        ):
            """If the best gateway isn't in the device registry yet, the lock
            device is still created, just without a via_device link."""
            mock_api_responses("default")
            assert coordinator.config_entry is not None
            registry = dr.async_get(hass)
            if other_entry_gateway:
                other_entry = MockConfigEntry(domain=DOMAIN)
                other_entry.add_to_hass(hass)
                registry.async_get_or_create(
                    config_entry_id=other_entry.entry_id,
                    identifiers={(DOMAIN, "00:00:00:00:00:02")},
                    name="Other account gateway",
                )
            lookup = Mock(wraps=registry.async_get_device_by_identifier)
            monkeypatch.setattr(registry, "async_get_device_by_identifier", lookup)
            monkeypatch.setattr(
                registry,
                "async_get_device",
                Mock(side_effect=AssertionError("Deprecated lookup called")),
            )

            async def mock_get_gateways_for_lock(*args, **kwargs):
                return [
                    GatewayLink(
                        gatewayId=2,
                        gatewayName="Strong",
                        gatewayMac="00:00:00:00:00:02",
                        rssi=-60,
                    ),
                ]

            monkeypatch.setattr(
                "custom_components.ttlock.api.TTLockApi.get_gateways_for_lock",
                mock_get_gateways_for_lock,
            )

            await coordinator.async_refresh()

            lock_device = registry.async_get_device_by_identifier(
                (DOMAIN, coordinator.data.mac), coordinator.config_entry.entry_id
            )
            assert lock_device is not None
            assert lock_device.via_device_id is None
            lookup.assert_any_call(
                (DOMAIN, "00:00:00:00:00:02"), coordinator.config_entry.entry_id
            )

        async def test_no_gateways_in_range_omits_via_device_id(
            self,
            coordinator: LockUpdateCoordinator,
            mock_api_responses,
        ):
            mock_api_responses("default")

            await coordinator.async_refresh()

            assert coordinator.data.best_gateway is None
            assert "via_device_id" not in coordinator.device_info

        async def test_wifi_only_lock_never_fetches_gateways(
            self, hass, api, mock_api_responses, monkeypatch
        ):
            mock_api_responses("default")

            called = False

            async def mock_get_gateways_for_lock(*args, **kwargs):
                nonlocal called
                called = True
                return []

            monkeypatch.setattr(
                "custom_components.ttlock.api.TTLockApi.get_gateways_for_lock",
                mock_get_gateways_for_lock,
            )

            config_entry = MockConfigEntry(domain=DOMAIN)
            config_entry.add_to_hass(hass)
            summary = LockSummary(
                lockId=1,
                lockAlias="WiFi Only",
                lockMac="00:00:00:00:00:01",
                hasGateway=0,
                featureValue=f"{2**56:X}",  # Features.wifi
                userType="110301",
            )
            wifi_coordinator = LockUpdateCoordinator(
                hass,
                config_entry,
                api,
                summary,
                LockTrafficCapture(),
                LockStateStore(hass),
            )

            await wifi_coordinator.async_refresh()

            assert wifi_coordinator.connectable is True
            assert called is False
            assert wifi_coordinator.data.gateways == []

    class TestPollingCadence:
        """Lock state is re-verified every poll; slow-changing detail,
        passage-mode config and the gateway link are fetched at most once per
        slow interval (see coordinator.py _async_update_data). Cadence is
        driven by the entry's options, defaulting to 30 min / 6 h."""

        @staticmethod
        def _spy(monkeypatch, name):
            """Wrap the currently-installed mock for `name` in a call counter."""
            current = getattr(TTLockApi, name)
            spy = AsyncMock(side_effect=current)
            monkeypatch.setattr(f"custom_components.ttlock.api.TTLockApi.{name}", spy)
            return spy

        def _make_coordinator(self, hass, api, options=None):
            config_entry = MockConfigEntry(domain=DOMAIN, options=options or {})
            config_entry.add_to_hass(hass)
            summary = LockSummary(
                lockId=7252408,
                lockAlias="Test Lock",
                lockMac="00:00:00:00:00:00",
                hasGateway=1,
                userType="110301",
            )
            return LockUpdateCoordinator(
                hass,
                config_entry,
                api,
                summary,
                LockTrafficCapture(),
                LockStateStore(hass),
            )

        async def test_defaults_when_no_options(self, hass, api):
            coordinator = self._make_coordinator(hass, api)
            assert coordinator.update_interval == timedelta(minutes=30)
            assert coordinator._slow_interval == timedelta(hours=6)

        async def test_intervals_from_options(self, hass, api):
            coordinator = self._make_coordinator(
                hass,
                api,
                options={CONF_POLL_INTERVAL: 45, CONF_SLOW_POLL_INTERVAL: 12},
            )
            assert coordinator.update_interval == timedelta(minutes=45)
            assert coordinator._slow_interval == timedelta(hours=12)

        async def test_state_reverified_every_poll_detail_fetched_once(
            self, coordinator, mock_api_responses, monkeypatch
        ):
            mock_api_responses("with_sensor")
            get_lock = self._spy(monkeypatch, "get_lock")
            get_state = self._spy(monkeypatch, "get_lock_state")
            get_passage = self._spy(monkeypatch, "get_lock_passage_mode_config")
            get_gateways = self._spy(monkeypatch, "get_gateways_for_lock")

            await coordinator.async_refresh()
            await coordinator.async_refresh()
            await coordinator.async_refresh()

            # fast tier: every poll
            assert get_state.call_count == 3
            # slow tier: once, then gated
            assert get_lock.call_count == 1
            assert get_passage.call_count == 1
            assert get_gateways.call_count == 1

        async def test_concurrent_locks_share_one_ekey_refresh(
            self, hass, api, mock_api_responses, monkeypatch
        ):
            """One account-wide key/list request refreshes every lock in an entry."""
            mock_api_responses("default")
            config_entry = MockConfigEntry(domain=DOMAIN)
            config_entry.add_to_hass(hass)
            store = LockStateStore(hass)

            def summary(lock_id: int, name: str) -> LockSummary:
                return LockSummary(
                    lockId=lock_id,
                    lockAlias=name,
                    lockMac=f"00:00:00:00:00:{lock_id:02x}",
                    hasGateway=1,
                    userType="110301",
                )

            coordinators = [
                LockUpdateCoordinator(
                    hass,
                    config_entry,
                    api,
                    summary(lock_id, "Before"),
                    LockTrafficCapture(),
                    store,
                )
                for lock_id in (1, 2)
            ]
            get_locks = AsyncMock(
                return_value=[summary(1, "Front Door"), summary(2, "Shed")]
            )
            monkeypatch.setattr(api, "get_locks", get_locks)

            await asyncio.gather(
                *(coordinator.async_refresh() for coordinator in coordinators)
            )

            get_locks.assert_awaited_once_with()
            assert [coordinator.summary.name for coordinator in coordinators] == [
                "Front Door",
                "Shed",
            ]

        async def test_slow_tier_refetched_after_interval(
            self, coordinator, mock_api_responses, monkeypatch
        ):
            mock_api_responses("default")
            get_lock = self._spy(monkeypatch, "get_lock")
            get_passage = self._spy(monkeypatch, "get_lock_passage_mode_config")
            get_gateways = self._spy(monkeypatch, "get_gateways_for_lock")

            await coordinator.async_refresh()
            # simulate the slow interval having elapsed since the last fetch
            past = dt_util.now() - timedelta(hours=7)
            coordinator._details_last_fetched = past
            coordinator._passage_last_fetched = past
            coordinator._gateways_last_fetched = past

            await coordinator.async_refresh()

            assert get_lock.call_count == 2
            assert get_passage.call_count == 2
            assert get_gateways.call_count == 2

        async def test_detail_carried_forward_when_slow_tier_skipped(
            self, coordinator, mock_api_responses, monkeypatch
        ):
            mock_api_responses("default")
            await coordinator.async_refresh()
            name = coordinator.data.name
            battery = coordinator.data.battery_level
            assert name is not None

            # second poll skips get_lock but must preserve prior detail
            await coordinator.async_refresh()
            assert coordinator.data.name == name
            assert coordinator.data.battery_level == battery

    class TestSensorAbsenceTracking:
        """See coordinator.py's _check_for_sensor - the whole reason issue
        #181 exists: TTLock's doorSensor/query can't distinguish "no sensor"
        from a transient failure, so we only give up after repeated
        failures, persist that verdict, and only re-probe once per restart
        afterwards.
        """

        LOCK_ID = 7252408

        def _make_coordinator(
            self, hass, api, store: LockStateStore
        ) -> LockUpdateCoordinator:
            config_entry = MockConfigEntry(domain=DOMAIN)
            config_entry.add_to_hass(hass)
            summary = LockSummary(
                lockId=self.LOCK_ID,
                lockAlias="Test Lock",
                lockMac="00:00:00:00:00:00",
                hasGateway=1,
                userType="110301",
            )
            return LockUpdateCoordinator(
                hass, config_entry, api, summary, LockTrafficCapture(), store
            )

        async def _expire_daily_gate(self, store: LockStateStore) -> None:
            await store.async_update(
                self.LOCK_ID,
                door_sensor_last_failed_req=(
                    dt_util.now() - timedelta(days=2)
                ).isoformat(),
            )

        async def test_does_not_recheck_within_the_same_day(
            self, hass, api, mock_api_responses
        ):
            mock_api_responses("sensor_not_installed")
            store = LockStateStore(hass)
            coordinator = self._make_coordinator(hass, api, store)

            await coordinator.async_refresh()
            await coordinator.async_refresh()

            entry = await store.async_get(self.LOCK_ID)
            assert entry["door_sensor_count_failed_req"] == 1

        async def test_confirms_absent_after_three_consecutive_failures(
            self, hass, api, mock_api_responses
        ):
            mock_api_responses("sensor_not_installed")
            store = LockStateStore(hass)
            coordinator = self._make_coordinator(hass, api, store)

            await coordinator.async_refresh()
            entry = await store.async_get(self.LOCK_ID)
            assert entry["door_sensor_count_failed_req"] == 1
            assert entry.get("door_sensor_confirmed_absent", False) is False

            await self._expire_daily_gate(store)
            await coordinator.async_refresh()
            entry = await store.async_get(self.LOCK_ID)
            assert entry["door_sensor_count_failed_req"] == 2
            assert entry.get("door_sensor_confirmed_absent", False) is False

            await self._expire_daily_gate(store)
            await coordinator.async_refresh()
            entry = await store.async_get(self.LOCK_ID)
            assert entry["door_sensor_count_failed_req"] == 3
            assert entry["door_sensor_confirmed_absent"] is True

        async def test_no_extra_check_immediately_after_crossing_the_threshold(
            self, hass, api, mock_api_responses, monkeypatch
        ):
            """The refresh that crosses the failure threshold must itself
            count as this instance's one-shot recheck - otherwise the very
            next scheduled refresh (minutes later, not gated by the daily
            throttle that applied while still counting) would see
            confirmed_absent for "the first time" and fire one more
            unbudgeted call before finally going quiet.
            """
            mock_api_responses("sensor_not_installed")
            store = LockStateStore(hass)
            coordinator = self._make_coordinator(hass, api, store)

            await coordinator.async_refresh()
            await self._expire_daily_gate(store)
            await coordinator.async_refresh()
            await self._expire_daily_gate(store)
            await coordinator.async_refresh()

            entry = await store.async_get(self.LOCK_ID)
            assert entry["door_sensor_confirmed_absent"] is True

            call_count = 0

            async def counting_get_sensor(self, lock_id):
                nonlocal call_count
                call_count += 1

            monkeypatch.setattr(
                "custom_components.ttlock.api.TTLockApi.get_sensor",
                counting_get_sensor,
            )

            await coordinator.async_refresh()

            assert call_count == 0

        async def test_success_resets_failure_count(
            self, hass, api, mock_api_responses
        ):
            store = LockStateStore(hass)
            await store.async_update(self.LOCK_ID, door_sensor_count_failed_req=2)

            mock_api_responses("with_sensor")
            coordinator = self._make_coordinator(hass, api, store)
            await coordinator.async_refresh()

            entry = await store.async_get(self.LOCK_ID)
            assert entry["door_sensor_count_failed_req"] == 0
            assert entry["door_sensor_confirmed_absent"] is False

        async def test_new_instance_gets_one_recheck_after_confirmed_absent(
            self, hass, api, mock_api_responses, monkeypatch
        ):
            """Simulates an HA restart: a fresh LockUpdateCoordinator sharing
            the persisted store makes exactly one check, not the full
            three-strike sequence again.
            """
            mock_api_responses("sensor_not_installed")
            store = LockStateStore(hass)

            coordinator_a = self._make_coordinator(hass, api, store)
            await coordinator_a.async_refresh()
            await self._expire_daily_gate(store)
            await coordinator_a.async_refresh()
            await self._expire_daily_gate(store)
            await coordinator_a.async_refresh()

            entry = await store.async_get(self.LOCK_ID)
            assert entry["door_sensor_confirmed_absent"] is True

            call_count = 0

            async def counting_get_sensor(self, lock_id):
                nonlocal call_count
                call_count += 1

            monkeypatch.setattr(
                "custom_components.ttlock.api.TTLockApi.get_sensor",
                counting_get_sensor,
            )

            coordinator_b = self._make_coordinator(hass, api, store)
            await coordinator_b.async_refresh()
            await coordinator_b.async_refresh()
            await coordinator_b.async_refresh()

            assert call_count == 1

        async def test_confirmed_absent_recheck_success_clears_state(
            self, hass, api, mock_api_responses
        ):
            mock_api_responses("with_sensor")
            store = LockStateStore(hass)
            await store.async_update(
                self.LOCK_ID,
                door_sensor_confirmed_absent=True,
                door_sensor_count_failed_req=3,
            )

            coordinator = self._make_coordinator(hass, api, store)
            await coordinator.async_refresh()

            assert coordinator.data.sensor is not None
            assert coordinator.data.sensor.present is True

            entry = await store.async_get(self.LOCK_ID)
            assert entry["door_sensor_confirmed_absent"] is False
            assert entry["door_sensor_count_failed_req"] == 0

        async def test_confirmed_absent_recheck_failure_leaves_state_unchanged(
            self, hass, api, mock_api_responses
        ):
            mock_api_responses("sensor_not_installed")
            store = LockStateStore(hass)
            await store.async_update(
                self.LOCK_ID,
                door_sensor_confirmed_absent=True,
                door_sensor_count_failed_req=3,
            )

            coordinator = self._make_coordinator(hass, api, store)
            await coordinator.async_refresh()

            entry = await store.async_get(self.LOCK_ID)
            assert entry["door_sensor_confirmed_absent"] is True
            assert entry["door_sensor_count_failed_req"] == 3

    class TestProcessWebhookData:
        async def test_lock_works(
            self, coordinator: LockUpdateCoordinator, mock_api_responses
        ):
            mock_api_responses("default")
            await coordinator.async_refresh()
            coordinator.data.locked = False

            event = webhook_event(WEBHOOK_LOCK_10AM_UTC)

            coordinator._process_webhook_data(event)

            assert coordinator.data.locked is True
            assert coordinator.data.last_user == "test"
            assert coordinator.data.last_reason == "lock by lock key"

        async def test_unlock_works(
            self, coordinator: LockUpdateCoordinator, mock_api_responses
        ):
            mock_api_responses("default")
            await coordinator.async_refresh()
            coordinator.data.locked = True
            coordinator.data.auto_lock_seconds = -1
            event = webhook_event(WEBHOOK_UNLOCK_10AM_UTC)

            coordinator._process_webhook_data(event)

            assert coordinator.data.locked is False
            assert coordinator.data.last_user == "test"
            assert coordinator.data.last_reason == "unlock by IC card"

        @pytest.mark.parametrize(
            ("record_type", "username", "shown"),
            [
                (4, "135790", "Unknown"),
                (34, "1357", "Unknown"),
                (4, "135790246", "Unknown"),
                (4, "1357902468", "1357902468"),
                (4, "Cleaner", "Cleaner"),
                (4, "Room 12", "Room 12"),
                (4, "101", "101"),
                (1, "135790246", "135790246"),
            ],
        )
        async def test_a_passcode_is_not_shown_as_the_operator(
            self, coordinator, mock_api_responses, caplog, record_type, username, shown
        ):
            """The cloud can send the passcode typed as the username.

            Other names stay, digits or not.
            """
            caplog.set_level(logging.DEBUG)
            mock_api_responses("default")
            await coordinator.async_refresh()
            coordinator.data.auto_lock_seconds = -1

            coordinator._process_webhook_data(
                webhook_event(
                    {
                        **WEBHOOK_UNLOCK_10AM_UTC,
                        "recordType": record_type,
                        "username": username,
                    }
                )
            )

            assert coordinator.data.last_user == shown
            assert (username in caplog.text) is (username == shown)

        async def test_auto_lock_works(
            self, coordinator: LockUpdateCoordinator, monkeypatch
        ):
            coordinator.data.locked = True
            coordinator.data.auto_lock_seconds = 1
            get_lock_state = AsyncMock(
                return_value=WireLockState.model_validate(LOCK_STATE_LOCKED)
            )
            monkeypatch.setattr(coordinator.api, "get_lock_state", get_lock_state)
            coordinator.data.passage_mode_config = PassageModeConfig.model_validate(
                PASSAGE_MODE_6_TO_6_7_DAYS
            )

            # its own date, as the hour decides whether passage mode is on
            event = WebhookEvent.model_validate(WEBHOOK_UNLOCK_10AM_UTC)

            assert coordinator.data.auto_lock_delay(event.lock_ts) == 1

            coordinator._process_webhook_data(event)

            assert coordinator.data.locked is False
            assert coordinator.data.last_user == "test"
            assert coordinator.data.last_reason == "unlock by IC card"

            await asyncio.sleep(2)

            # the lock was asked, and said locked
            get_lock_state.assert_awaited_once()
            assert coordinator.data.locked is True
            assert coordinator.data.last_user == "test"
            assert coordinator.data.last_reason == "Auto Lock"

        async def test_auto_lock_asks_the_lock_instead_of_assuming(
            self, coordinator: LockUpdateCoordinator, mock_api_responses, monkeypatch
        ):
            mock_api_responses("default")
            await coordinator.async_refresh()
            coordinator.data.locked = True
            coordinator.data.auto_lock_seconds = 1
            coordinator.data.passage_mode_config = None
            # the door is held open, or the bolt jammed: it never re-locked
            get_lock_state = AsyncMock(
                return_value=WireLockState.model_validate(LOCK_STATE_UNLOCKED)
            )
            monkeypatch.setattr(coordinator.api, "get_lock_state", get_lock_state)

            coordinator._process_webhook_data(webhook_event(WEBHOOK_UNLOCK_10AM_UTC))
            await asyncio.sleep(1.5)

            get_lock_state.assert_awaited_once()
            assert coordinator.data.locked is False
            assert coordinator.data.last_reason == "unlock by IC card"

        async def test_auto_lock_auth_failure_starts_reauth(
            self,
            coordinator: LockUpdateCoordinator,
            mock_api_responses,
            monkeypatch,
            caplog,
        ):
            mock_api_responses("default")
            await coordinator.async_refresh()
            coordinator.data.locked = True
            coordinator.data.auto_lock_seconds = 1
            coordinator.data.passage_mode_config = None
            get_lock_state = AsyncMock(
                side_effect=AuthFailed("dead token", errcode=10004)
            )
            monkeypatch.setattr(coordinator.api, "get_lock_state", get_lock_state)

            with patch.object(
                ConfigEntry, "async_start_reauth_if_available"
            ) as start_reauth:
                coordinator._process_webhook_data(
                    webhook_event(WEBHOOK_UNLOCK_10AM_UTC)
                )
                await asyncio.sleep(1.5)

            start_reauth.assert_called_once_with(coordinator.hass)
            assert "rejected the token while checking auto-lock" in caplog.text
            # One missed check doesn't make the lock unavailable.
            assert coordinator.last_update_success is True

        async def test_auto_lock_failed_read_keeps_last_known_state(
            self, coordinator: LockUpdateCoordinator, mock_api_responses, monkeypatch
        ):
            mock_api_responses("default")
            await coordinator.async_refresh()
            coordinator.data.locked = True
            coordinator.data.auto_lock_seconds = 1
            coordinator.data.passage_mode_config = None
            get_lock_state = AsyncMock(side_effect=RequestFailed("cloud is down"))
            monkeypatch.setattr(coordinator.api, "get_lock_state", get_lock_state)

            coordinator._process_webhook_data(webhook_event(WEBHOOK_UNLOCK_10AM_UTC))
            await asyncio.sleep(1.5)

            get_lock_state.assert_awaited_once()
            assert coordinator.data.locked is False
            # one missed check doesn't make the lock unavailable
            assert coordinator.last_update_success is True

        async def test_auto_lock_unanswered_read_keeps_last_known_state(
            self, coordinator: LockUpdateCoordinator, mock_api_responses, monkeypatch
        ):
            mock_api_responses("default")
            await coordinator.async_refresh()
            coordinator.data.locked = True
            coordinator.data.auto_lock_seconds = 1
            coordinator.data.passage_mode_config = None
            get_lock_state = AsyncMock(
                return_value=WireLockState.model_validate(LOCK_STATE_UNKNOWN)
            )
            monkeypatch.setattr(coordinator.api, "get_lock_state", get_lock_state)

            coordinator._process_webhook_data(webhook_event(WEBHOOK_UNLOCK_10AM_UTC))
            await asyncio.sleep(1.5)

            get_lock_state.assert_awaited_once()
            assert coordinator.data.locked is False

        async def test_auto_lock_ignores_a_slow_lock_clock(
            self, coordinator: LockUpdateCoordinator, monkeypatch
        ):
            coordinator.data.locked = True
            coordinator.data.auto_lock_seconds = 1
            coordinator.data.passage_mode_config = None
            get_lock_state = AsyncMock(
                return_value=WireLockState.model_validate(LOCK_STATE_LOCKED)
            )
            monkeypatch.setattr(coordinator.api, "get_lock_state", get_lock_state)

            # the lock's clock is a minute behind the server's
            event = webhook_event(WEBHOOK_UNLOCK_10AM_UTC, made=-timedelta(minutes=1))
            coordinator._process_webhook_data(event)
            await asyncio.sleep(0.5)

            # the countdown still runs its full length
            get_lock_state.assert_not_awaited()
            assert coordinator.data.locked is False

            await asyncio.sleep(1)
            get_lock_state.assert_awaited_once()
            assert coordinator.data.locked is True

        async def test_a_command_confirmed_by_a_slow_lock_clock_auto_locks(
            self, coordinator: LockUpdateCoordinator, mock_api_responses, monkeypatch
        ):
            """The report that confirms the unlock is stamped before it was
            sent. It still says who unlocked, and starts the countdown.
            """
            mock_api_responses("locked")
            await coordinator.async_refresh()
            coordinator.data.auto_lock_seconds = 1
            coordinator.data.passage_mode_config = None
            monkeypatch.setattr(coordinator.api, "unlock", AsyncMock(return_value=True))
            get_lock_state = AsyncMock(
                return_value=WireLockState.model_validate(LOCK_STATE_LOCKED)
            )
            monkeypatch.setattr(coordinator.api, "get_lock_state", get_lock_state)

            await coordinator.unlock()
            coordinator._process_webhook_data(
                webhook_event(WEBHOOK_UNLOCK_10AM_UTC, made=-timedelta(seconds=3))
            )
            assert coordinator.data.locked is False
            assert coordinator.data.last_user == "test"

            await asyncio.sleep(1.5)
            get_lock_state.assert_awaited_once()
            assert coordinator.data.locked is True
            assert coordinator.data.last_reason == "Auto Lock"

        async def test_auto_lock_does_not_ask_an_unreachable_lock(self, hass, api):
            config_entry = MockConfigEntry(domain=DOMAIN)
            config_entry.add_to_hass(hass)
            summary = LockSummary(
                lockId=1,
                lockAlias="No Gateway",
                lockMac="00:00:00:00:00:01",
                hasGateway=0,
                userType="110301",
            )
            coordinator = LockUpdateCoordinator(
                hass,
                config_entry,
                api,
                summary,
                LockTrafficCapture(),
                LockStateStore(hass),
            )
            assert coordinator.connectable is False
            coordinator.data.locked = True
            coordinator.data.auto_lock_seconds = 1
            get_lock_state = AsyncMock(
                return_value=WireLockState.model_validate(LOCK_STATE_LOCKED)
            )
            api.get_lock_state = get_lock_state

            coordinator._process_webhook_data(
                WebhookEvent.model_validate({**WEBHOOK_UNLOCK_10AM_UTC, "lockId": 1})
            )
            await asyncio.sleep(1.5)

            get_lock_state.assert_not_awaited()
            assert coordinator.data.locked is False
            assert coordinator.last_update_success is True

        async def test_open_works(
            self, coordinator: LockUpdateCoordinator, mock_api_responses
        ):
            mock_api_responses("with_sensor")
            await coordinator.async_refresh()

            coordinator.data.locked = True
            coordinator.data.auto_lock_seconds = -1
            assert coordinator.data.sensor is not None
            coordinator.data.sensor.opened = False

            event = webhook_event(WEBHOOK_SENSOR_OPEN)
            coordinator._process_webhook_data(event)

            assert coordinator.data.locked is True
            assert coordinator.data.sensor is not None
            assert coordinator.data.sensor.opened is True

        async def test_close_does_not_assume_locked(
            self, hass, coordinator: LockUpdateCoordinator, mock_api_responses
        ):
            mock_api_responses("with_sensor")
            await coordinator.async_refresh()

            coordinator.data.locked = False
            coordinator.data.auto_lock_seconds = -1
            assert coordinator.data.sensor is not None
            coordinator.data.sensor.opened = True

            event = webhook_event(WEBHOOK_SENSOR_CLOSE)
            coordinator._process_webhook_data(event)

            # a closed door says nothing about the bolt
            assert coordinator.data.locked is False
            assert coordinator.data.sensor is not None
            assert coordinator.data.sensor.opened is False

            # the lock still reports unlocked when asked
            await hass.async_block_till_done()
            assert coordinator.data.locked is False

        async def test_close_does_not_read_the_lock(
            self,
            hass,
            coordinator: LockUpdateCoordinator,
            mock_api_responses,
            monkeypatch,
        ):
            mock_api_responses("with_sensor")
            await coordinator.async_refresh()

            coordinator.data.locked = False
            coordinator.data.auto_lock_seconds = -1
            assert coordinator.data.sensor is not None
            coordinator.data.sensor.opened = True

            get_lock_state = AsyncMock(
                return_value=WireLockState.model_validate(LOCK_STATE_LOCKED)
            )
            monkeypatch.setattr(coordinator.api, "get_lock_state", get_lock_state)

            event = webhook_event(WEBHOOK_SENSOR_CLOSE)
            coordinator._process_webhook_data(event)
            await hass.async_block_till_done()

            # a door close costs no extra lock-state read
            get_lock_state.assert_not_awaited()
            assert coordinator.data.locked is False

        async def test_close_on_unreachable_lock_keeps_last_known_state(
            self, hass, api
        ):
            config_entry = MockConfigEntry(domain=DOMAIN)
            config_entry.add_to_hass(hass)
            summary = LockSummary(
                lockId=1,
                lockAlias="No Gateway",
                lockMac="00:00:00:00:00:01",
                hasGateway=0,
                userType="110301",
            )
            coordinator = LockUpdateCoordinator(
                hass,
                config_entry,
                api,
                summary,
                LockTrafficCapture(),
                LockStateStore(hass),
            )
            assert coordinator.connectable is False
            coordinator.data.locked = False
            coordinator.data.sensor = SensorData(opened=True, battery=90)

            event = WebhookEvent.model_validate({**WEBHOOK_SENSOR_CLOSE, "lockId": 1})
            coordinator._process_webhook_data(event)
            await hass.async_block_till_done()

            assert coordinator.data.locked is False
            assert coordinator.data.sensor.opened is False
            # no refresh was attempted, so the lock isn't marked unavailable
            assert coordinator.last_update_success is True

        async def test_second_unlock_restarts_auto_lock_timer(
            self, coordinator: LockUpdateCoordinator, mock_api_responses, monkeypatch
        ):
            mock_api_responses("default")
            await coordinator.async_refresh()
            coordinator.data.locked = True
            coordinator.data.auto_lock_seconds = 2
            coordinator.data.passage_mode_config = None
            monkeypatch.setattr(
                coordinator.api,
                "get_lock_state",
                AsyncMock(return_value=WireLockState.model_validate(LOCK_STATE_LOCKED)),
            )

            event = webhook_event(WEBHOOK_UNLOCK_10AM_UTC)

            coordinator._process_webhook_data(event)
            await asyncio.sleep(1)
            assert coordinator.data.locked is False

            # unlocked again before the first timer ran out
            coordinator._process_webhook_data(event)
            await asyncio.sleep(1.5)

            # the first unlock's timer would have fired by now
            assert coordinator.data.locked is False

            await asyncio.sleep(1)
            assert coordinator.data.locked is True
            assert coordinator.data.last_reason == "Auto Lock"

        async def test_shutdown_cancels_pending_auto_lock(
            self, coordinator: LockUpdateCoordinator, mock_api_responses
        ):
            mock_api_responses("default")
            await coordinator.async_refresh()
            coordinator.data.locked = True
            coordinator.data.auto_lock_seconds = 1
            coordinator.data.passage_mode_config = None

            event = webhook_event(WEBHOOK_UNLOCK_10AM_UTC)
            coordinator._process_webhook_data(event)

            await coordinator.async_shutdown()
            await asyncio.sleep(1.5)

            assert coordinator.data.locked is False

        async def test_lock_event_cancels_pending_auto_lock(
            self, coordinator: LockUpdateCoordinator, mock_api_responses
        ):
            mock_api_responses("default")
            await coordinator.async_refresh()
            coordinator.data.locked = True
            coordinator.data.auto_lock_seconds = 1
            coordinator.data.passage_mode_config = None

            coordinator._process_webhook_data(webhook_event(WEBHOOK_UNLOCK_10AM_UTC))
            coordinator._process_webhook_data(webhook_event(WEBHOOK_LOCK_10AM_UTC))
            assert coordinator.data.locked is True

            # unlocked again by a path that sends no webhook
            coordinator.data.locked = False
            await asyncio.sleep(1.5)

            # the timer from before the lock doesn't fire
            assert coordinator.data.locked is False

        async def test_a_door_without_an_accessory_still_follows_events(
            self, coordinator: LockUpdateCoordinator, mock_api_responses
        ):
            """A door built into the lock has no accessory, but the events it
            reports are the same ones.
            """
            mock_api_responses("sensor_not_installed")
            await coordinator.async_refresh()
            assert coordinator.data.sensor is not None
            coordinator.data.sensor.opened = False

            event = webhook_event(WEBHOOK_SENSOR_OPEN)
            coordinator._process_webhook_data(event)

            assert coordinator.data.sensor.opened is True

        async def test_ignores_events_for_other_locks(
            self, coordinator: LockUpdateCoordinator, mock_api_responses
        ):
            mock_api_responses("default")
            await coordinator.async_refresh()
            coordinator.data.locked = False

            coordinator._process_webhook_data(
                webhook_event(
                    {**WEBHOOK_LOCK_10AM_UTC, "lockId": coordinator.lock_id + 1},
                    made=timedelta(minutes=1),
                )
            )
            assert coordinator.data.locked is False
            coordinator._process_webhook_data(webhook_event(WEBHOOK_LOCK_10AM_UTC))
            assert coordinator.data.locked is True

        async def test_ignores_unsuccessful_events(
            self, coordinator: LockUpdateCoordinator, mock_api_responses
        ):
            mock_api_responses("default")
            await coordinator.async_refresh()
            coordinator.data.locked = False

            coordinator._process_webhook_data(
                webhook_event(
                    {**WEBHOOK_LOCK_10AM_UTC, "success": 0},
                    made=timedelta(minutes=1),
                )
            )
            assert coordinator.data.locked is False
            coordinator._process_webhook_data(webhook_event(WEBHOOK_LOCK_10AM_UTC))
            assert coordinator.data.locked is True

    class TestLateReports:
        """Reports can arrive late, out of order, or stamped by a clock that
        is off. One from before the last read or command can confirm the
        state, but not change it. One from before the newest report, or over a
        poll interval late, is not used. If either says something else than is
        shown, the lock is asked.
        """

        @pytest.fixture
        def lock_says(self, coordinator, monkeypatch):
            """Script the lock's answer; returns the mock, to count the reads."""

            def _says(state: dict) -> AsyncMock:
                read = AsyncMock(return_value=WireLockState.model_validate(state))
                monkeypatch.setattr(coordinator.api, "get_lock_state", read)
                return read

            return _says

        @pytest.mark.parametrize(
            "truth",
            [LOCK_STATE_LOCKED, LOCK_STATE_UNLOCKED],
            ids=["locked", "unlocked"],
        )
        @pytest.mark.parametrize(
            ("shown", "report"),
            [
                (LOCK_STATE_LOCKED, WEBHOOK_UNLOCK_10AM_UTC),
                (LOCK_STATE_UNLOCKED, WEBHOOK_LOCK_10AM_UTC),
            ],
            ids=["unlock", "lock"],
        )
        async def test_a_report_from_before_the_last_read_only_asks_the_lock(
            self,
            hass,
            coordinator: LockUpdateCoordinator,
            mock_api_responses,
            lock_says,
            shown: dict,
            report: dict,
            truth: dict,
        ):
            """Either the report is late, or the lock's clock is slow."""
            mock_api_responses("default")
            lock_says(shown)
            await coordinator.async_refresh()
            read = lock_says(truth)

            coordinator._process_webhook_data(
                webhook_event(report, made=-timedelta(minutes=1))
            )
            assert coordinator.data.locked is (shown is LOCK_STATE_LOCKED)
            assert coordinator.data.last_user is None

            await hass.async_block_till_done()
            read.assert_awaited_once()
            assert coordinator.data.locked is (truth is LOCK_STATE_LOCKED)

        @pytest.mark.parametrize(
            "truth",
            [LOCK_STATE_LOCKED, LOCK_STATE_UNLOCKED],
            ids=["locked", "unlocked"],
        )
        @pytest.mark.parametrize(
            ("newest", "older"),
            [
                (WEBHOOK_UNLOCK_10AM_UTC, WEBHOOK_LOCK_10AM_UTC),
                (WEBHOOK_LOCK_10AM_UTC, WEBHOOK_UNLOCK_10AM_UTC),
            ],
            ids=["lock", "unlock"],
        )
        async def test_a_report_from_before_the_newest_only_asks_the_lock(
            self,
            hass,
            coordinator: LockUpdateCoordinator,
            mock_api_responses,
            lock_says,
            newest: dict,
            older: dict,
            truth: dict,
        ):
            """Either it arrived out of order, or the lock's clock was set back."""
            mock_api_responses("default")
            read = lock_says(truth)
            coordinator._process_webhook_data(webhook_event(newest))
            shown = coordinator.data.locked

            coordinator._process_webhook_data(
                webhook_event(older, made=-timedelta(minutes=1))
            )
            assert coordinator.data.locked is shown

            await hass.async_block_till_done()
            read.assert_awaited_once()
            assert coordinator.data.locked is (truth is LOCK_STATE_LOCKED)

        @pytest.mark.parametrize(
            ("late", "applied"),
            [
                (timedelta(minutes=30), True),
                (timedelta(minutes=30, seconds=1), False),
            ],
        )
        async def test_a_report_over_a_poll_interval_late_only_asks_the_lock(
            self,
            hass,
            coordinator: LockUpdateCoordinator,
            mock_api_responses,
            lock_says,
            late: timedelta,
            applied: bool,
        ):
            mock_api_responses("default")
            read = lock_says(LOCK_STATE_UNLOCKED)
            coordinator.data.locked = False

            coordinator._process_webhook_data(
                webhook_event(WEBHOOK_LOCK_10AM_UTC, made=-late)
            )
            await hass.async_block_till_done()

            assert coordinator.data.locked is applied
            assert read.await_count == (0 if applied else 1)

        async def test_a_late_door_report_only_asks_the_lock(
            self,
            hass,
            coordinator: LockUpdateCoordinator,
            mock_api_responses,
            lock_says,
        ):
            mock_api_responses("with_sensor")
            await coordinator.async_refresh()
            assert coordinator.data.sensor is not None
            assert coordinator.data.sensor.opened is False
            read = lock_says({**LOCK_STATE_UNLOCKED, "sensorState": 0})

            coordinator._process_webhook_data(
                webhook_event(WEBHOOK_SENSOR_OPEN, made=-timedelta(minutes=1))
            )
            assert coordinator.data.sensor.opened is False

            await hass.async_block_till_done()
            read.assert_awaited_once()
            assert coordinator.data.sensor.opened is True

        async def test_the_bolt_and_the_door_have_their_own_order(
            self, coordinator: LockUpdateCoordinator
        ):
            """An unlock counts when the door it let open is reported first."""
            coordinator.data.locked = True
            coordinator.data.sensor = SensorData(opened=False, battery=90)

            coordinator._process_webhook_data(webhook_event(WEBHOOK_SENSOR_OPEN))
            coordinator._process_webhook_data(
                webhook_event(WEBHOOK_UNLOCK_10AM_UTC, made=-timedelta(seconds=3))
            )

            assert coordinator.data.locked is False
            assert coordinator.data.sensor.opened is True

        async def test_an_older_report_does_not_replace_the_operator(
            self,
            hass,
            coordinator: LockUpdateCoordinator,
            mock_api_responses,
            lock_says,
        ):
            """Nor is the lock asked, as the report agrees with what is shown."""
            mock_api_responses("default")
            read = lock_says(LOCK_STATE_UNLOCKED)
            for username, made in (("newest", 0), ("older", -60)):
                coordinator._process_webhook_data(
                    webhook_event(
                        {**WEBHOOK_UNLOCK_10AM_UTC, "username": username},
                        made=timedelta(seconds=made),
                    )
                )
            await hass.async_block_till_done()

            assert coordinator.data.last_user == "newest"
            read.assert_not_awaited()

        async def test_a_late_report_that_agrees_is_not_used_either(
            self,
            hass,
            coordinator: LockUpdateCoordinator,
            mock_api_responses,
            lock_says,
        ):
            """Whoever unlocked it yesterday did not unlock it now."""
            mock_api_responses("default")
            read = lock_says(LOCK_STATE_UNLOCKED)
            coordinator.data.locked = False

            coordinator._process_webhook_data(
                webhook_event(WEBHOOK_UNLOCK_10AM_UTC, made=-timedelta(days=1))
            )
            await hass.async_block_till_done()

            assert coordinator.data.last_user is None
            read.assert_not_awaited()

        async def test_an_unknown_answer_makes_no_report_stale(
            self, coordinator: LockUpdateCoordinator, mock_api_responses
        ):
            """The lock could not say, so an earlier report is all there is."""
            mock_api_responses("state_unknown")
            await coordinator.async_refresh()
            assert coordinator.data.locked is None

            coordinator._process_webhook_data(
                webhook_event(WEBHOOK_LOCK_10AM_UTC, made=-timedelta(seconds=30))
            )

            assert coordinator.data.locked is True

        async def test_a_late_report_about_neither_part_is_ignored(
            self,
            hass,
            coordinator: LockUpdateCoordinator,
            mock_api_responses,
            lock_says,
        ):
            mock_api_responses("default")
            read = lock_says(LOCK_STATE_UNLOCKED)
            coordinator.data.battery_level = 90

            coordinator._process_webhook_data(
                webhook_event(
                    {**WEBHOOK_LOCK_10AM_UTC, "recordType": 44},
                    made=-timedelta(minutes=31),
                )
            )
            await hass.async_block_till_done()

            assert coordinator.data.battery_level == 90
            read.assert_not_awaited()

        async def test_a_report_about_neither_part_does_not_set_the_order(
            self, coordinator: LockUpdateCoordinator
        ):
            coordinator._process_webhook_data(
                webhook_event(
                    {**WEBHOOK_LOCK_10AM_UTC, "recordType": 44},
                    made=timedelta(minutes=1),
                )
            )
            coordinator._process_webhook_data(webhook_event(WEBHOOK_LOCK_10AM_UTC))

            assert coordinator.data.locked is True

        async def test_reports_with_the_same_timestamp_count_in_order(
            self, coordinator: LockUpdateCoordinator
        ):
            for payload, locked in (
                (WEBHOOK_UNLOCK_10AM_UTC, False),
                (WEBHOOK_LOCK_10AM_UTC, True),
            ):
                coordinator._process_webhook_data(WebhookEvent.model_validate(payload))
                assert coordinator.data.locked is locked

        async def test_a_report_from_the_second_of_the_last_read_is_not_stale(
            self, coordinator: LockUpdateCoordinator, mock_api_responses, freezer
        ):
            """Locks stamp whole seconds, so it may be newer than the answer."""
            freezer.move_to(dt_util.utcnow().replace(microsecond=400_000))
            mock_api_responses("default")
            await coordinator.async_refresh()

            coordinator._process_webhook_data(webhook_event(WEBHOOK_LOCK_10AM_UTC))

            assert coordinator.data.locked is True

        async def test_the_hour_repeated_when_daylight_saving_ends_keeps_its_order(
            self, coordinator: LockUpdateCoordinator
        ):
            """The second report is newer, but reads earlier on a local clock."""
            for payload, made in (
                (WEBHOOK_UNLOCK_10AM_UTC, "2026-11-01T01:59:30-07:00"),
                (WEBHOOK_LOCK_10AM_UTC, "2026-11-01T01:00:10-08:00"),
            ):
                date = int(datetime.fromisoformat(made).timestamp()) * 1000
                coordinator._process_webhook_data(
                    WebhookEvent.model_validate(
                        {**payload, "lockDate": date, "serverDate": date}
                    )
                )

            assert coordinator.data.locked is True

        async def test_a_batch_of_late_reports_does_not_flood_the_lock(
            self,
            hass,
            coordinator: LockUpdateCoordinator,
            mock_api_responses,
            lock_says,
        ):
            """A phone can upload weeks of reports at once."""
            mock_api_responses("locked")
            await coordinator.async_refresh()
            read = lock_says(LOCK_STATE_LOCKED)

            for days in range(5, 0, -1):
                coordinator._process_webhook_data(
                    webhook_event(WEBHOOK_UNLOCK_10AM_UTC, made=-timedelta(days=days))
                )
            await hass.async_block_till_done()

            read.assert_awaited_once()

        @pytest.mark.parametrize(
            ("first", "then", "second", "finally_"),
            [
                (
                    WEBHOOK_UNLOCK_10AM_UTC,
                    LOCK_STATE_UNLOCKED,
                    WEBHOOK_LOCK_10AM_UTC,
                    LOCK_STATE_LOCKED,
                ),
                (
                    WEBHOOK_LOCK_10AM_UTC,
                    LOCK_STATE_LOCKED,
                    WEBHOOK_UNLOCK_10AM_UTC,
                    LOCK_STATE_UNLOCKED,
                ),
            ],
            ids=["unlocks-and-locks", "locks-and-unlocks"],
        )
        async def test_a_slow_lock_clock_is_followed_through_two_turns(
            self,
            hass,
            coordinator: LockUpdateCoordinator,
            mock_api_responses,
            lock_says,
            first: dict,
            then: dict,
            second: dict,
            finally_: dict,
        ):
            """Each report looks older than the read the one before it caused.

            The second read waits for Home Assistant's debounce.
            """
            slow = -timedelta(minutes=1)
            mock_api_responses("default")
            lock_says(finally_)
            await coordinator.async_refresh()

            lock_says(then)
            coordinator._process_webhook_data(webhook_event(first, made=slow))
            await hass.async_block_till_done()
            assert coordinator.data.locked is (then is LOCK_STATE_LOCKED)

            read = lock_says(finally_)
            coordinator._process_webhook_data(webhook_event(second, made=slow))
            await hass.async_block_till_done()
            read.assert_not_awaited()

            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
            await hass.async_block_till_done()

            read.assert_awaited_once()
            assert coordinator.data.locked is (finally_ is LOCK_STATE_LOCKED)

        async def test_a_waiting_read_survives_another_report(
            self,
            hass,
            coordinator: LockUpdateCoordinator,
            mock_api_responses,
            lock_says,
        ):
            """The second read waits for the debounce, and a report that is
            applied meanwhile, here one about neither the bolt nor the door,
            must not cancel it: the door is unlocked.
            """
            slow = -timedelta(seconds=30)
            mock_api_responses("default")
            lock_says(LOCK_STATE_LOCKED)
            await coordinator.async_refresh()
            unlock = webhook_event(WEBHOOK_UNLOCK_10AM_UTC, made=slow)
            coordinator._process_webhook_data(unlock)
            await hass.async_block_till_done()
            assert coordinator.data.locked is True

            lock_says(LOCK_STATE_UNLOCKED)
            coordinator._process_webhook_data(unlock)
            await hass.async_block_till_done()
            coordinator._process_webhook_data(
                webhook_event({**WEBHOOK_LOCK_10AM_UTC, "recordType": 44}, made=slow)
            )
            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
            await hass.async_block_till_done()

            assert coordinator.data.locked is False

        async def test_a_report_after_a_rejected_token_starts_the_polls_again(
            self,
            hass,
            coordinator: LockUpdateCoordinator,
            mock_api_responses,
            monkeypatch,
        ):
            """Or the state it brought would be shown until the entry reloads."""
            monkeypatch.setattr(ConfigEntry, "async_start_reauth_if_available", Mock())
            mock_api_responses("default")
            unsubscribe = coordinator.async_add_listener(lambda: None)
            read = AsyncMock(side_effect=AuthFailed("rejected", 10003))
            monkeypatch.setattr(coordinator.api, "get_lock_state", read)
            await coordinator.async_refresh()
            assert coordinator.last_update_success is False

            coordinator._process_webhook_data(webhook_event(WEBHOOK_LOCK_10AM_UTC))
            assert coordinator.last_update_success is True
            read.reset_mock()
            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=31))
            await hass.async_block_till_done()

            read.assert_awaited_once()
            assert coordinator.last_update_success is False
            unsubscribe()

        async def test_a_report_from_while_a_read_was_queued_is_stale(
            self, hass, coordinator: LockUpdateCoordinator, monkeypatch, freezer
        ):
            """All locks share one queue to the cloud, so a lock can be asked
            well after the read was started.
            """
            queue = asyncio.Lock()
            monkeypatch.setattr("custom_components.ttlock.api.GW_LOCK", queue)
            monkeypatch.setattr(
                coordinator.api, "get", AsyncMock(return_value=LOCK_STATE_UNLOCKED)
            )

            async with queue:
                check = hass.async_create_task(coordinator._async_verify_auto_lock())
                await asyncio.sleep(0)
                freezer.tick(20)
            await check
            assert coordinator.data.locked is False

            coordinator._process_webhook_data(
                webhook_event(WEBHOOK_LOCK_10AM_UTC, made=-timedelta(seconds=15))
            )

            assert coordinator.data.locked is False

        async def test_an_unlock_found_by_a_read_starts_the_auto_lock_countdown(
            self,
            hass,
            coordinator: LockUpdateCoordinator,
            mock_api_responses,
            lock_says,
        ):
            """The lock then locks itself, and no report of that arrives."""
            mock_api_responses("no_passage_mode")
            lock_says(LOCK_STATE_LOCKED)
            await coordinator.async_refresh()
            coordinator.data.auto_lock_seconds = 1

            lock_says(LOCK_STATE_UNLOCKED)
            await coordinator.async_refresh()
            assert coordinator.data.locked is False

            lock_says(LOCK_STATE_LOCKED)
            await asyncio.sleep(1.1)
            await hass.async_block_till_done()

            assert coordinator.data.locked is True

        async def test_the_first_read_after_a_restart_starts_the_countdown_too(
            self,
            coordinator: LockUpdateCoordinator,
            mock_api_responses,
            lock_says,
        ):
            """The same poll finds the unlock and the auto-lock setting."""
            mock_api_responses("no_passage_mode")
            lock_says(LOCK_STATE_UNLOCKED)
            coordinator.data.locked = True
            assert coordinator.data.auto_lock_seconds is None

            await coordinator.async_refresh()

            assert coordinator.data.locked is False
            assert coordinator._auto_lock_task is not None
            coordinator._cancel_auto_lock()

        @pytest.mark.parametrize(
            ("command", "late", "locked"),
            [
                ("lock", WEBHOOK_UNLOCK_10AM_UTC, True),
                ("unlock", WEBHOOK_LOCK_10AM_UTC, False),
            ],
        )
        async def test_a_report_from_while_a_command_was_queued_is_stale(
            self,
            hass,
            coordinator: LockUpdateCoordinator,
            monkeypatch,
            freezer,
            command: str,
            late: dict,
            locked: bool,
        ):
            """Commands wait in the same queue as reads."""
            queue = asyncio.Lock()
            monkeypatch.setattr("custom_components.ttlock.api.GW_LOCK", queue)
            monkeypatch.setattr(
                coordinator.api, "get", AsyncMock(return_value={"errcode": 0})
            )

            async with queue:
                sent = hass.async_create_task(getattr(coordinator, command)())
                await asyncio.sleep(0)
                freezer.tick(20)
            await sent
            assert coordinator.data.locked is locked

            coordinator._process_webhook_data(
                webhook_event(late, made=-timedelta(seconds=15))
            )

            assert coordinator.data.locked is locked

        async def test_a_lock_that_is_not_connectable_is_not_asked(
            self, hass, coordinator: LockUpdateCoordinator, lock_says
        ):
            """The refresh could only fail."""
            read = lock_says(LOCK_STATE_UNLOCKED)
            coordinator.cloud_connectable = False
            coordinator.data.locked = True

            coordinator._process_webhook_data(
                webhook_event(WEBHOOK_UNLOCK_10AM_UTC, made=-timedelta(days=1))
            )
            await hass.async_block_till_done()

            read.assert_not_awaited()
            assert coordinator.last_update_success is True

        async def test_a_report_from_before_the_auto_lock_check_is_not_applied(
            self, coordinator: LockUpdateCoordinator, lock_says
        ):
            lock_says(LOCK_STATE_LOCKED)
            await coordinator._async_verify_auto_lock()
            assert coordinator.data.locked is True

            coordinator._process_webhook_data(
                webhook_event(WEBHOOK_UNLOCK_10AM_UTC, made=-timedelta(minutes=1))
            )

            assert coordinator.data.locked is True

    class TestAsyncUpdateDataErrors:
        async def test_wraps_api_errors_in_update_failed(
            self, coordinator: LockUpdateCoordinator, monkeypatch
        ):
            monkeypatch.setattr(
                coordinator.api,
                "get_lock",
                AsyncMock(side_effect=RequestFailed("boom")),
            )

            with pytest.raises(UpdateFailed):
                await coordinator._async_update_data()

        async def test_auth_failed_from_lock_state_is_not_tolerated(
            self, coordinator: LockUpdateCoordinator, mock_api_responses, monkeypatch
        ):
            """A rejected token is not a flaky read - it has to reach reauth."""
            mock_api_responses("default")
            monkeypatch.setattr(
                coordinator.api,
                "get_lock_state",
                AsyncMock(side_effect=AuthFailed("dead token", errcode=10004)),
            )

            with pytest.raises(ConfigEntryAuthFailed):
                await coordinator._async_update_data()

    class TestLockUnlock:
        async def test_lock_success_updates_state(
            self, coordinator: LockUpdateCoordinator, mock_api_responses, monkeypatch
        ):
            mock_api_responses("default")
            await coordinator.async_refresh()
            coordinator.data.locked = False

            async def mock_lock(lock_id):
                # verify action_pending is set for the duration of the call
                assert coordinator.data.action_pending is True
                return True

            monkeypatch.setattr(coordinator.api, "lock", mock_lock)

            await coordinator.lock()

            assert coordinator.data.locked is True
            assert coordinator.data.action_pending is False

        async def test_lock_failure_leaves_state_unchanged(
            self, coordinator: LockUpdateCoordinator, mock_api_responses, monkeypatch
        ):
            mock_api_responses("default")
            await coordinator.async_refresh()
            coordinator.data.locked = False
            monkeypatch.setattr(coordinator.api, "lock", AsyncMock(return_value=False))

            await coordinator.lock()

            assert coordinator.data.locked is False
            assert coordinator.data.action_pending is False

        @pytest.mark.parametrize(
            ("command", "stale", "expected"),
            [
                ("lock", WEBHOOK_UNLOCK_10AM_UTC, True),
                ("unlock", WEBHOOK_LOCK_10AM_UTC, False),
            ],
        )
        async def test_an_event_older_than_the_command_is_ignored(
            self,
            coordinator: LockUpdateCoordinator,
            monkeypatch,
            command: str,
            stale: dict,
            expected: bool,
        ):
            coordinator.data.locked = command == "unlock"
            monkeypatch.setattr(coordinator.api, command, AsyncMock(return_value=True))

            await getattr(coordinator, command)()
            coordinator._process_webhook_data(
                webhook_event(stale, made=-timedelta(minutes=1))
            )

            assert coordinator.data.locked is expected

        async def test_unlock_success_updates_state(
            self, coordinator: LockUpdateCoordinator, mock_api_responses, monkeypatch
        ):
            mock_api_responses("default")
            await coordinator.async_refresh()
            coordinator.data.locked = True
            monkeypatch.setattr(coordinator.api, "unlock", AsyncMock(return_value=True))

            await coordinator.unlock()

            assert coordinator.data.locked is False
            assert coordinator.data.action_pending is False

        async def test_unlock_failure_leaves_state_unchanged(
            self, coordinator: LockUpdateCoordinator, mock_api_responses, monkeypatch
        ):
            mock_api_responses("default")
            await coordinator.async_refresh()
            coordinator.data.locked = True
            monkeypatch.setattr(
                coordinator.api, "unlock", AsyncMock(return_value=False)
            )

            await coordinator.unlock()

            assert coordinator.data.locked is True
            assert coordinator.data.action_pending is False

    class TestSetAutoLock:
        async def test_turning_on_sets_default_delay(
            self, coordinator: LockUpdateCoordinator, mock_api_responses, monkeypatch
        ):
            mock_api_responses("default")
            await coordinator.async_refresh()
            monkeypatch.setattr(
                coordinator.api, "set_auto_lock", AsyncMock(return_value=True)
            )

            await coordinator.set_auto_lock(True)

            assert coordinator.data.auto_lock_seconds == 10

        async def test_turning_off_clears_delay(
            self, coordinator: LockUpdateCoordinator, mock_api_responses, monkeypatch
        ):
            mock_api_responses("default")
            await coordinator.async_refresh()
            monkeypatch.setattr(
                coordinator.api, "set_auto_lock", AsyncMock(return_value=True)
            )

            await coordinator.set_auto_lock(False)

            assert coordinator.data.auto_lock_seconds == 0

        async def test_turning_off_cancels_pending_auto_lock(
            self, coordinator: LockUpdateCoordinator, mock_api_responses, monkeypatch
        ):
            mock_api_responses("default")
            await coordinator.async_refresh()
            coordinator.data.locked = True
            coordinator.data.auto_lock_seconds = 1
            coordinator.data.passage_mode_config = None
            monkeypatch.setattr(
                coordinator.api, "set_auto_lock", AsyncMock(return_value=True)
            )

            coordinator._process_webhook_data(webhook_event(WEBHOOK_UNLOCK_10AM_UTC))
            await coordinator.set_auto_lock(False)
            await asyncio.sleep(1.5)

            assert coordinator.data.locked is False

        async def test_failure_leaves_state_unchanged(
            self, coordinator: LockUpdateCoordinator, mock_api_responses, monkeypatch
        ):
            mock_api_responses("default")
            await coordinator.async_refresh()
            coordinator.data.auto_lock_seconds = 60
            monkeypatch.setattr(
                coordinator.api, "set_auto_lock", AsyncMock(return_value=False)
            )

            await coordinator.set_auto_lock(True)

            assert coordinator.data.auto_lock_seconds == 60

    class TestSetLockSound:
        async def test_turning_on_updates_state(
            self, coordinator: LockUpdateCoordinator, mock_api_responses, monkeypatch
        ):
            mock_api_responses("default")
            await coordinator.async_refresh()
            monkeypatch.setattr(
                coordinator.api, "set_lock_sound", AsyncMock(return_value=True)
            )

            await coordinator.set_lock_sound(True)

            assert coordinator.data.lock_sound is True

        async def test_turning_off_updates_state(
            self, coordinator: LockUpdateCoordinator, mock_api_responses, monkeypatch
        ):
            mock_api_responses("default")
            await coordinator.async_refresh()
            monkeypatch.setattr(
                coordinator.api, "set_lock_sound", AsyncMock(return_value=True)
            )

            await coordinator.set_lock_sound(False)

            assert coordinator.data.lock_sound is False

        async def test_failure_leaves_state_unchanged(
            self, coordinator: LockUpdateCoordinator, mock_api_responses, monkeypatch
        ):
            mock_api_responses("default")
            await coordinator.async_refresh()
            coordinator.data.lock_sound = True
            monkeypatch.setattr(
                coordinator.api, "set_lock_sound", AsyncMock(return_value=False)
            )

            await coordinator.set_lock_sound(False)

            assert coordinator.data.lock_sound is True


class TestGatewaysUpdateCoordinator:
    async def test_wraps_api_errors_in_update_failed(self, hass, api):
        config_entry = MockConfigEntry(domain=DOMAIN)
        gateways_coordinator = GatewaysUpdateCoordinator(hass, config_entry, api)
        api.get_gateways = AsyncMock(side_effect=RequestFailed("boom"))

        with pytest.raises(UpdateFailed):
            await gateways_coordinator._async_update_data()

    async def test_auth_failed_is_not_wrapped_in_update_failed(self, hass, api):
        config_entry = MockConfigEntry(domain=DOMAIN)
        gateways_coordinator = GatewaysUpdateCoordinator(hass, config_entry, api)
        api.get_gateways = AsyncMock(
            side_effect=AuthFailed("dead token", errcode=10004)
        )

        with pytest.raises(ConfigEntryAuthFailed):
            await gateways_coordinator._async_update_data()

    async def test_http_error_log_leaves_out_the_request_url(self, hass, api, caplog):
        """The request URL carries accessToken, and the coordinator logs at ERROR."""
        url = URL(
            "https://euapi.ttlock.com/v3/gateway/list"
            "?clientId=client-id&accessToken=secret-token"
        )
        api.get_gateways = AsyncMock(
            side_effect=ClientResponseError(
                RequestInfo(url, "GET", CIMultiDictProxy(CIMultiDict()), url),
                (),
                status=500,
                message="Internal Server Error",
            )
        )
        gateways_coordinator = GatewaysUpdateCoordinator(
            hass, MockConfigEntry(domain=DOMAIN), api
        )

        await gateways_coordinator.async_refresh()

        errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert any("TTLock cloud returned HTTP 500" in message for message in errors)
        assert not any("secret-token" in message for message in errors)
