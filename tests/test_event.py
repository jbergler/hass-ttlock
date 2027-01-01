"""Test the lock activity event entity."""

from datetime import timedelta
import json
import logging
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import pytest

from custom_components.ttlock.api import TTLockApi
from custom_components.ttlock.const import (
    CONF_EVENT_MAX_AGE,
    DOMAIN,
    SIGNAL_LOCK_ACTIVITY,
    TT_LOCKS,
)
from custom_components.ttlock.models import (
    ActivityType,
    Lock,
    LockActivity,
    LockState,
    LockSummary,
)
from homeassistant.components import webhook
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_WEBHOOK_ID, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import DATA_DISPATCHER, async_dispatcher_send
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.translation import async_get_translations
from homeassistant.util import dt as dt_util
from homeassistant.util.aiohttp import MockRequest

from .const import (
    BASIC_EKEY_RECORD_MEMBER,
    BASIC_LOCK_DETAILS,
    LOCK_STATE_LOCKED,
    WEBHOOK_LOCK_10AM_UTC,
    WEBHOOK_UNLOCK_10AM_UTC,
)

ENTITY_ID = "event.front_door_activity"
LOCK_ID = BASIC_LOCK_DETAILS["lockId"]

# Changes nothing in the lock state, so it starts no auto-lock timer.
TAMPER = {**WEBHOOK_LOCK_10AM_UTC, "recordType": 44}


def _aged(record: dict[str, Any], age: timedelta) -> dict[str, Any]:
    """Return the record as if it reached TTLock this long after it happened."""
    return {
        **record,
        "lockDate": record["serverDate"] - int(age.total_seconds() * 1000),
    }


def _fire(hass: HomeAssistant, record: dict[str, Any]) -> None:
    """Dispatch one record as webhook.py does once it has parsed it."""
    async_dispatcher_send(
        hass, SIGNAL_LOCK_ACTIVITY, LockActivity.model_validate(record)
    )


async def _post(
    hass: HomeAssistant, entry: ConfigEntry, *records: dict[str, Any]
) -> None:
    """Post records to the entry's registered webhook, as TTLock does."""
    await webhook.async_handle_webhook(
        hass,
        entry.data[CONF_WEBHOOK_ID],
        MockRequest(
            method="POST",
            content=urlencode({"records": json.dumps(records)}).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            mock_source="test",
        ),
    )


def _track(hass: HomeAssistant, entity_id: str = ENTITY_ID) -> list[State]:
    """Collect every new state the entity takes from now on."""
    states: list[State] = []

    @callback
    def _changed(event) -> None:
        states.append(event.data["new_state"])

    async_track_state_change_event(hass, [entity_id], _changed)
    return states


@pytest.fixture(autouse=True)
async def base_url(hass: HomeAssistant) -> None:
    """Give Home Assistant a URL, without which no webhook is registered."""
    await hass.config.async_update(external_url="https://example.com")


@pytest.fixture
async def lock(component_setup, mock_api_responses):
    """Set up one lock whose unlocks start no auto-lock timer."""
    mock_api_responses("default")
    coordinator = await component_setup()
    coordinator.data.auto_lock_seconds = 0
    return coordinator


class TestEntity:
    async def test_starts_empty_with_every_event_type(self, hass: HomeAssistant, lock):
        state = hass.states.get(ENTITY_ID)

        assert state is not None
        assert state.state == STATE_UNKNOWN
        assert state.attributes["event_types"] == [t.value for t in ActivityType]
        assert state.name == "Front Door Activity"

    async def test_shares_the_locks_device(self, hass: HomeAssistant, lock):
        registry = er.async_get(hass)
        entry = registry.async_get(ENTITY_ID)
        lock_entity = registry.async_get("lock.front_door")

        assert entry is not None
        assert lock_entity is not None
        assert entry.unique_id == f"ttlock-{LOCK_ID}-lockactivityevent"
        assert entry.device_id == lock_entity.device_id

    async def test_every_event_type_has_a_label(self, hass: HomeAssistant, lock):
        labels = await async_get_translations(hass, "en", "entity", {DOMAIN})
        prefix = (
            f"component.{DOMAIN}.entity.event.activity"
            ".state_attributes.event_type.state."
        )

        assert {
            key.removeprefix(prefix) for key in labels if key.startswith(prefix)
        } == {t.value for t in ActivityType}

    async def test_created_for_a_member_shared_lock(
        self, hass: HomeAssistant, ekey_component_setup
    ):
        coordinator = await ekey_component_setup(BASIC_EKEY_RECORD_MEMBER)
        entity_id = er.async_get(hass).async_get_entity_id(
            "event", DOMAIN, f"{coordinator.unique_id}-lockactivityevent"
        )
        assert entity_id is not None

        _fire(hass, {**TAMPER, "lockId": coordinator.lock_id})

        state = hass.states.get(entity_id)
        assert state is not None
        assert state.attributes["event_type"] == "tamper"

    async def test_stays_available_when_polling_fails(self, hass: HomeAssistant, lock):
        lock.async_set_update_error(TimeoutError())

        lock_state = hass.states.get("lock.front_door")
        assert lock_state is not None
        assert lock_state.state == STATE_UNAVAILABLE
        state = hass.states.get(ENTITY_ID)
        assert state is not None
        assert state.state == STATE_UNKNOWN

        _fire(hass, TAMPER)

        state = hass.states.get(ENTITY_ID)
        assert state is not None
        assert state.attributes["event_type"] == "tamper"


class TestFiring:
    async def test_webhook_record_fires_with_every_attribute(
        self, hass: HomeAssistant, config_entry, lock
    ):
        states = _track(hass)
        record = {
            **_aged(WEBHOOK_UNLOCK_10AM_UTC, timedelta(seconds=5)),
            "recordTypeFromLock": 17,
            "keyboardPwd": "135790",
        }

        await _post(hass, config_entry, record)

        assert len(states) == 1
        attributes = dict(states[0].attributes)
        lock_time = attributes.pop("lock_time")
        server_time = attributes.pop("server_time")
        assert attributes == {
            "event_types": [t.value for t in ActivityType],
            "event_type": "unlocked",
            "friendly_name": "Front Door Activity",
            "method": "card",
            "operator": "test",
            "success": True,
            "description": "unlock by IC card",
            "record_type": 7,
            "record_type_from_lock": 17,
        }
        for value, sent in (
            (lock_time, record["lockDate"]),
            (server_time, record["serverDate"]),
        ):
            parsed = dt_util.parse_datetime(value)
            assert parsed is not None
            assert parsed.timestamp() * 1000 == sent

    async def test_attributes_survive_json(self, hass: HomeAssistant, lock):
        _fire(hass, WEBHOOK_UNLOCK_10AM_UTC)

        state = hass.states.get(ENTITY_ID)
        assert state is not None
        attributes = dict(state.attributes)
        assert json.loads(json.dumps(attributes)) == attributes

    async def test_attributes_without_a_value_are_still_present(
        self, hass: HomeAssistant, config_entry, lock
    ):
        """A record type the integration does not know, from nobody."""
        states = _track(hass)

        await _post(
            hass,
            config_entry,
            {**WEBHOOK_UNLOCK_10AM_UTC, "recordType": 999, "username": ""},
        )

        assert len(states) == 1
        attributes = states[0].attributes
        assert attributes["event_type"] == "other"
        assert attributes["record_type"] == 999
        for name in ("method", "operator", "record_type_from_lock"):
            assert attributes[name] is None

    async def test_failed_unlock_fires(self, hass: HomeAssistant, config_entry, lock):
        states = _track(hass)

        await _post(hass, config_entry, {**WEBHOOK_UNLOCK_10AM_UTC, "success": 0})

        assert [s.attributes["event_type"] for s in states] == ["unlock_failed"]
        assert states[0].attributes["success"] is False

    async def test_records_in_one_webhook_have_different_timestamps(
        self, hass: HomeAssistant, config_entry, lock
    ):
        states = _track(hass)

        await _post(hass, config_entry, WEBHOOK_UNLOCK_10AM_UTC, WEBHOOK_LOCK_10AM_UTC)

        assert [s.attributes["event_type"] for s in states] == ["unlocked", "locked"]
        assert states[0].state < states[1].state

    async def test_identical_unlocks_each_change_the_state(
        self, hass: HomeAssistant, config_entry, lock
    ):
        states = _track(hass)

        await _post(hass, config_entry, WEBHOOK_UNLOCK_10AM_UTC)
        await _post(hass, config_entry, WEBHOOK_UNLOCK_10AM_UTC)

        assert [s.attributes["event_type"] for s in states] == ["unlocked"] * 2
        assert states[0].state < states[1].state

    async def test_ignores_another_locks_records(
        self, hass: HomeAssistant, config_entry, lock
    ):
        states = _track(hass)

        await _post(hass, config_entry, {**TAMPER, "lockId": lock.lock_id + 1})

        assert states == []

    async def test_inferred_auto_lock_fires_nothing(
        self, hass: HomeAssistant, config_entry, lock, monkeypatch
    ):
        monkeypatch.setattr(
            lock.api,
            "get_lock_state",
            AsyncMock(return_value=LockState.model_validate(LOCK_STATE_LOCKED)),
        )
        lock.data.auto_lock_seconds = 1
        lock.data.passage_mode_config = None
        states = _track(hass)

        await _post(hass, config_entry, WEBHOOK_UNLOCK_10AM_UTC)
        assert lock.data.locked is False
        await hass.async_block_till_done()

        assert lock.data.locked is True
        assert lock.data.last_reason == "Auto Lock"
        assert [s.attributes["event_type"] for s in states] == ["unlocked"]

    async def test_reported_auto_lock_fires(
        self, hass: HomeAssistant, config_entry, lock
    ):
        states = _track(hass)

        await _post(hass, config_entry, {**WEBHOOK_LOCK_10AM_UTC, "recordType": 45})

        assert [s.attributes["method"] for s in states] == ["auto_lock"]

    async def test_one_event_per_record_after_a_reload(
        self, hass: HomeAssistant, config_entry, lock
    ):
        await _post(hass, config_entry, TAMPER)
        before = hass.states.get(ENTITY_ID)
        assert before is not None

        assert await hass.config_entries.async_reload(config_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)

        # Home Assistant brings the last event back
        restored = hass.states.get(ENTITY_ID)
        assert restored is not None
        assert restored.state == before.state
        assert restored.attributes == before.attributes
        # A leaked listener would not show in the states: Home Assistant ignores
        # writes from a removed entity.
        assert len(hass.data[DATA_DISPATCHER][SIGNAL_LOCK_ACTIVITY]) == 1

        states = _track(hass)
        await _post(hass, config_entry, TAMPER)

        assert len(states) == 1
        assert states[0].state > before.state


class TestMaxAge:
    @pytest.mark.parametrize(
        ("options", "age", "fires"),
        [
            ({CONF_EVENT_MAX_AGE: 10}, timedelta(minutes=9, seconds=59), True),
            ({CONF_EVENT_MAX_AGE: 10}, timedelta(minutes=10), True),
            ({CONF_EVENT_MAX_AGE: 10}, timedelta(minutes=10, milliseconds=1), False),
            ({CONF_EVENT_MAX_AGE: 0}, timedelta(days=365), True),
            ({CONF_EVENT_MAX_AGE: 10}, timedelta(days=-1), True),
            ({}, timedelta(minutes=60), True),
            ({}, timedelta(minutes=60, milliseconds=1), False),
        ],
        ids=[
            "under",
            "at-limit",
            "over",
            "no-limit",
            "lock-clock-ahead",
            "default-at-limit",
            "default-over",
        ],
    )
    async def test_limit(
        self,
        hass: HomeAssistant,
        multi_account_credential,
        new_mocked_entry,
        mock_api_responses,
        options: dict[str, int],
        age: timedelta,
        fires: bool,
    ):
        mock_api_responses("default")
        await multi_account_credential(hass)
        entry = new_mocked_entry(options)
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        states = _track(hass)

        _fire(hass, _aged(TAMPER, age))

        assert len(states) == fires

    async def test_changing_the_option_applies_it(
        self, hass: HomeAssistant, config_entry, lock
    ):
        old = _aged(TAMPER, timedelta(hours=2))
        states = _track(hass)
        _fire(hass, old)
        assert states == []

        hass.config_entries.async_update_entry(
            config_entry, options={CONF_EVENT_MAX_AGE: 0}
        )
        await hass.async_block_till_done(wait_background_tasks=True)
        states = _track(hass)
        _fire(hass, old)

        assert len(states) == 1

    async def test_old_activity_is_logged_without_its_operator(
        self, hass: HomeAssistant, lock, caplog
    ):
        caplog.set_level(logging.DEBUG, logger="custom_components.ttlock.event")
        record = {
            **_aged(TAMPER, timedelta(hours=2)),
            "username": "Front Door User",
            "keyboardPwd": "135790",
        }

        _fire(hass, record)

        messages = [
            r.getMessage()
            for r in caplog.records
            if r.name == "custom_components.ttlock.event"
        ]
        assert messages == [
            f"Ignoring old activity for lock {LOCK_ID}: record type 44, age 2:00:00"
        ]

    async def test_entries_sharing_a_webhook_apply_their_own_limit(
        self,
        hass: HomeAssistant,
        multi_account_credential,
        new_mocked_entry,
        mock_api_responses,
        monkeypatch,
    ):
        mock_api_responses("default")
        details = {
            lock_id: {
                **BASIC_LOCK_DETAILS,
                "lockId": lock_id,
                "lockAlias": name,
                "lockMac": mac,
            }
            for lock_id, name, mac in (
                (1, "Strict", "00:00:00:00:00:01"),
                (2, "Lenient", "00:00:00:00:00:02"),
            )
        }

        async def get_lock(self, lock_id: int) -> Lock:
            return Lock.model_validate(details[lock_id])

        monkeypatch.setattr(TTLockApi, "get_lock", get_lock)
        await multi_account_credential(hass)

        # One at a time: adding both first would let the first setup start the
        # second (see test_capture_is_shared_across_config_entries).
        entries = []
        for lock_id, max_age in ((1, 10), (2, 120)):
            summary = LockSummary.model_validate(
                {**details[lock_id], "userType": "110301"}
            )
            monkeypatch.setattr(
                TTLockApi, "get_locks", AsyncMock(return_value=[summary])
            )
            entry = new_mocked_entry({CONF_EVENT_MAX_AGE: max_age})
            entry.add_to_hass(hass)
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done(wait_background_tasks=True)
            assert [c.lock_id for c in hass.data[DOMAIN][entry.entry_id][TT_LOCKS]] == [
                lock_id
            ]
            entries.append(entry)
        assert entries[0].data[CONF_WEBHOOK_ID] == entries[1].data[CONF_WEBHOOK_ID]
        strict = _track(hass, "event.strict_activity")
        lenient = _track(hass, "event.lenient_activity")

        for age in (timedelta(minutes=5), timedelta(hours=1), timedelta(hours=3)):
            record = _aged(TAMPER, age)
            await _post(
                hass, entries[0], {**record, "lockId": 1}, {**record, "lockId": 2}
            )

        assert len(strict) == 1
        assert len(lenient) == 2
