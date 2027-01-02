"""Provides the TTLock LockUpdateCoordinator.

State reaches HA two ways: polling and webhook push, both merging into
LockUpdateCoordinator. This module owns polling — LockUpdateCoordinator (per
lock) and GatewaysUpdateCoordinator (gateway online/offline), each on a
15-minute interval. LockUpdateCoordinator also listens for SIGNAL_NEW_DATA
(dispatched from webhook.py) via _process_webhook_data, which is why lock
state updates are close to real-time rather than poll-only — don't remove
the webhook path in favor of "just poll faster."
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import contextmanager, suppress
from copy import deepcopy
from dataclasses import dataclass, field, fields
from datetime import datetime, timedelta
import logging
from typing import Literal, TypeGuard

from aiohttp import ClientResponseError

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo, Entity
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import TTLockApi
from .ble import (
    BleData,
    BleError,
    async_bluetooth_available,
    async_read_status,
    async_track_address,
)
from .ble_protocol import LockStatus, LockVersion, ProtocolError, parse_aes_key
from .capture import LockTrafficCapture
from .const import (
    CONF_BLUETOOTH_ENABLED,
    CONF_POLL_INTERVAL,
    CONF_SLOW_POLL_INTERVAL,
    DEFAULT_BLUETOOTH_ENABLED,
    DEFAULT_POLL_INTERVAL_MINUTES,
    DEFAULT_SLOW_POLL_INTERVAL_HOURS,
    DOMAIN,
    SIGNAL_NEW_DATA,
    TT_GATEWAYS,
    TT_LOCKS,
)
from .models import (
    AccessLevel,
    Action,
    Features,
    Gateway,
    GatewayLink,
    LockSummary,
    PassageModeConfig,
    Sensor,
    SensorState,
    State,
    WebhookEvent,
)
from .store import LockStateStore

_LOGGER = logging.getLogger(__name__)

NOT_CONNECTABLE_REASON = (
    "No gateway paired, no WiFi, and not in Bluetooth range of Home Assistant - "
    "nothing can reach this lock. Live data isn't available until one of those "
    "changes."
)

# A lock the radio can still hear rides out this many failed state reads,
# retried at this cadence, before it goes unavailable and the poll returns
# to its normal interval.
RETRY_INTERVAL = timedelta(minutes=1)
REVERIFY_GRACE = 2

# A lock only the radio can reach has no webhook, so between polls nothing
# would notice a manual turn. Each refresh is a connect and costs the lock's
# battery, hence minutes rather than seconds.
LOCAL_REFRESH_INTERVAL = timedelta(minutes=5)

# TTLock's doorSensor/query can't distinguish "no sensor paired" from a
# transient failure (see api.get_sensor), so a lock only counts as confirmed
# absent after this many consecutive failed checks - see
# LockUpdateCoordinator._check_for_sensor.
SENSOR_ABSENT_AFTER_FAILURES = 3

type Part = Literal["bolt", "door"]


def _part_for_action(action: Action) -> Part | None:
    """Return which part of the lock an event action reports on."""
    if action in (Action.lock, Action.unlock):
        return "bolt"
    if action in (Action.close, Action.open):
        return "door"
    return None


@dataclass
class SensorData:
    """Internal state of the optional door sensor."""

    opened: bool | None = None
    battery: int | None = None
    last_fetched: datetime | None = None

    @property
    def present(self) -> bool:
        """To indicate if a sensor is installed."""
        return self.battery is not None


@dataclass
class LockState:
    """Internal state of the lock as managed by the co-oridinator."""

    name: str
    mac: str
    model: str | None = None
    battery_level: int | None = None
    hardware_version: str | None = None
    firmware_version: str | None = None
    features: Features = field(default_factory=lambda: Features(0))
    locked: bool | None = None
    action_pending: bool = False
    last_user: str | None = None
    last_reason: str | None = None
    lock_sound: bool | None = None
    sensor: SensorData | None = None
    auto_lock_seconds: int | None = None
    passage_mode_config: PassageModeConfig | None = None
    gateways: list[GatewayLink] = field(default_factory=list)

    @property
    def best_gateway(self) -> GatewayLink | None:
        """The gateway currently used to reach the lock, by best RSSI."""
        return self.gateways[0] if self.gateways else None

    def passage_mode_active(self, current_date: datetime | None = None) -> bool:
        """Check if passage mode is currently active."""
        if current_date is None:
            current_date = dt_util.now()
        if self.passage_mode_config and self.passage_mode_config.enabled:
            current_day = current_date.isoweekday()

            if current_day in self.passage_mode_config.week_days:
                if self.passage_mode_config.all_day:
                    return True

                current_minute = current_date.hour * 60 + current_date.minute
                if (
                    self.passage_mode_config.start_minute
                    <= current_minute
                    < self.passage_mode_config.end_minute
                ):
                    # Active by schedule
                    return True
        return False

    def auto_lock_delay(self, current_date: datetime) -> int | None:
        """Return the auto-lock delay in seconds, or None if auto-lock is currently disabled."""
        if self.auto_lock_seconds is None or self.auto_lock_seconds <= 0:
            return None

        if self.passage_mode_active(current_date):
            return None

        return self.auto_lock_seconds


def sensor_present(instance: SensorData | None) -> TypeGuard[SensorData]:
    """Check if a door sensor accessory is paired."""
    return instance is not None and instance.present


def door_state_known(instance: SensorData | None) -> TypeGuard[SensorData]:
    """Check if a door state is available, whatever reported it.

    A lock with a built-in door contact reports the door over the radio but
    has no accessory for doorSensor/query to describe, so an accessory is the
    wrong thing to wait for before publishing a door state.
    """
    return instance is not None and (instance.present or instance.opened is not None)


def _merge_polled_sensor(
    base: SensorData | None,
    polled: SensorData | None,
    live: SensorData | None,
) -> SensorData | None:
    """Merge the poll's door-sensor changes into the live sensor state.

    `base` is the sensor the poll started from, `polled` is that copy with the
    poll's reads applied, and `live` is the current sensor. Same rule as
    `merge_polled_state`: a live change wins over the poll's older copy.
    """
    if base is None or polled is None or live is None:
        # The sensor appeared or vanished on one side; the live-wins rule
        # still applies.
        return live if live != base else polled
    merged = deepcopy(live)
    for name in ("opened", "battery", "last_fetched"):
        polled_value = getattr(polled, name)
        if polled_value == getattr(base, name):
            continue
        if getattr(live, name) == getattr(base, name):
            setattr(merged, name, polled_value)
    return merged


def merge_polled_state(
    base: LockState, polled: LockState, live: LockState
) -> LockState:
    """Apply a poll's fetched changes to the state that is live now.

    `base` is a snapshot of `self.data` from before the poll awaited the
    cloud; `polled` is that snapshot with the poll's reads applied; `live` is
    `self.data` now. Webhooks, lock/unlock results, local reads and service
    calls can change state during those awaits - a poll change is kept only
    when the live field still equals `base`, so those updates are not
    overwritten by the poll's earlier copy. Fields the poll does not fetch
    (`action_pending`, `last_user`, `last_reason`) come from `live` as-is.
    """
    merged = deepcopy(live)
    for state_field in fields(LockState):
        name = state_field.name
        if name == "sensor":
            merged.sensor = _merge_polled_sensor(
                base.sensor, polled.sensor, live.sensor
            )
            continue
        polled_value = getattr(polled, name)
        if polled_value == getattr(base, name):
            continue
        if getattr(live, name) == getattr(base, name):
            setattr(merged, name, polled_value)
    return merged


def async_add_when_sensor_present(
    coordinator: LockUpdateCoordinator,
    add_entities: Callable[[], None],
    ready: Callable[[SensorData | None], bool] = sensor_present,
) -> None:
    """Call `add_entities` once `ready` holds - now, or later.

    Door-sensor presence isn't known at the cheap lock/list stage entities
    are created from at platform setup - it's only filled in once the
    coordinator's first refresh completes, which __init__.py runs in the
    background *after* platforms are set up (see _fill_lock_details), so
    sensor-backed entities can't just check coordinator.data.sensor at setup
    time. Instead: add immediately if `ready` already holds, otherwise watch
    for the update that makes it true and add then.
    """
    if ready(coordinator.data.sensor):
        add_entities()
        return

    remove: Callable[[], None] | None = None

    @callback
    def _check_and_add() -> None:
        if ready(coordinator.data.sensor):
            add_entities()
            if remove is not None:
                remove()

    remove = coordinator.async_add_listener(_check_and_add)


@contextmanager
def lock_action(controller: LockUpdateCoordinator):
    """Wrap a lock action so that in-progress state is managed correctly."""

    controller.data.action_pending = True
    controller.async_update_listeners()
    try:
        yield
    finally:
        controller.data.action_pending = False
        controller.async_update_listeners()


def lock_coordinators(hass: HomeAssistant, entry: ConfigEntry):
    """Help with entity setup."""
    coordinators: list[LockUpdateCoordinator] = hass.data[DOMAIN][entry.entry_id][
        TT_LOCKS
    ]
    yield from coordinators


def gateway_coordinator(
    hass: HomeAssistant, entry: ConfigEntry
) -> GatewaysUpdateCoordinator:
    """Get the gateway coordinator."""
    return hass.data[DOMAIN][entry.entry_id][TT_GATEWAYS]


def coordinator_for(
    hass: HomeAssistant, entity_id: str
) -> LockUpdateCoordinator | None:
    """Given an entity_id, return the coordinator for that entity."""
    for entry in hass.config_entries.async_entries(DOMAIN):
        for coordinator in lock_coordinators(hass, entry):
            for entity in coordinator.entities:
                if entity.entity_id == entity_id:
                    return coordinator
    return None


def _update_failed(err: Exception) -> UpdateFailed:
    """Wrap a polling error for DataUpdateCoordinator, which logs it at ERROR.

    aiohttp's ClientResponseError message embeds the request URL, and GET
    requests carry clientId and accessToken in the query string, so only the
    status is kept (as _not_ready_reason does for setup).
    """
    if isinstance(err, ClientResponseError):
        return UpdateFailed(f"TTLock cloud returned HTTP {err.status}: {err.message}")
    return UpdateFailed(err)


class LockUpdateCoordinator(DataUpdateCoordinator[LockState]):
    """Class to manage fetching Toon data from single endpoint."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        api: TTLockApi,
        summary: LockSummary,
        capture: LockTrafficCapture,
        store: LockStateStore,
    ) -> None:
        """Initialize the update co-ordinator for a single lock."""
        self.api = api
        self.lock_id = summary.id
        self.has_gateway = summary.hasGateway
        self.feature_value = summary.featureValue
        # Live v3/key/list record. Properties below forward into it; the
        # slow tier swaps it via _maybe_refresh_summary so admin-side
        # changes (freeze, remote toggle, validity edits) take effect
        # within a poll cycle.
        self.summary = summary
        # Cloud reachability is decided once at discovery; the Bluetooth
        # half of `connectable` is reconciled at runtime.
        self.cloud_connectable = summary.connectable
        self._capture = capture
        self._store = store

        # Latest passive Bluetooth presence for this lock.
        # Empty until async_start_ble_tracking hears the first
        # advertisement (or immediately, if the stack already has one)
        self.ble: BleData = BleData()
        self._ble_verified_at: datetime | None = None
        self._reverify_failures = 0
        # Whether a state read has ever landed, whatever it said. A lock that
        # answers "unknown" publishes that, so the state itself can no longer
        # stand in for "we have never managed to read this lock".
        self._state_ever_read = False

        # What lock/detail told us about talking to the lock directly. Kept
        # as received; parsed on use so an odd value costs a local read, not
        # the poll.
        self._ble_version: dict[str, int] | None = None
        self._ble_key: str | None = None

        # Whether we've already made this restart's one-shot door-sensor
        # recheck (see _check_for_sensor) - deliberately in-memory, not
        # persisted, so it naturally resets to False on every restart.
        self._sensor_recheck_done = False

        # The pending "assume auto-locked" timer started by the last unlock, if
        # any - kept so a newer unlock (or unload) can cancel it.
        self._auto_lock_task: asyncio.Task | None = None

        # Newest report seen about each part, by the lock's clock, and when we
        # last read or set that part's state, by ours - see _is_stale_report.
        # Both are in-memory, so a restart forgets the order.
        self._newest_report: dict[Part, datetime] = {}
        self._last_state_read: dict[Part, datetime] = {}

        # Slow-tier cadence and its per-call "last fetched" gates. Only lock
        # state is re-verified every poll; detail/passage/gateway fetches run
        # at most once per _slow_interval (see _async_update_data). Timestamps
        # are in-memory, so a restart re-fetches everything once - which is
        # what we want on startup anyway.
        options = config_entry.options if config_entry else {}
        poll_minutes = options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL_MINUTES)
        slow_hours = options.get(
            CONF_SLOW_POLL_INTERVAL, DEFAULT_SLOW_POLL_INTERVAL_HOURS
        )
        self._poll_interval = timedelta(minutes=poll_minutes)
        self._slow_interval = timedelta(hours=slow_hours)
        self._ble_option: bool = options.get(
            CONF_BLUETOOTH_ENABLED, DEFAULT_BLUETOOTH_ENABLED
        )
        self._details_last_fetched: datetime | None = None
        self._passage_last_fetched: datetime | None = None
        self._gateways_last_fetched: datetime | None = None

        # A successful local read vouches for the lock this long - longer
        # than the poll, so a healthy lock isn't unproven while waiting for
        # the poll that would confirm it.
        self._proven_reachable_for = 2 * self._poll_interval

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=config_entry,
            update_interval=self._poll_interval if self.connectable else None,
        )

        self.data = LockState(
            name=summary.name, mac=summary.mac, features=summary.features
        )
        # Ekey record refresh: in-memory shared cache + gate. Shared across
        # every coordinator for the same account via hass.data, so one
        # account-wide v3/key/list call per slow interval feeds all locks.
        self._summary_last_fetched: datetime | None = None

    async def _maybe_refresh_summary(self, now: datetime) -> None:
        """Pull this lock's ekey record from the shared cache if due."""
        if not self._slow_tier_due(self._summary_last_fetched, now):
            return
        for candidate in await self._shared_ekey_list(now):
            if candidate.id == self.lock_id:
                self.summary = candidate
                break
        self._summary_last_fetched = now

    async def _shared_ekey_list(self, now: datetime) -> list[LockSummary]:
        """One v3/key/list fetch per config entry per slow interval.

        Keyed on the entry_id (not id(api), which is recyclable after a
        reload) and single-flighted through an asyncio.Lock so concurrent
        coordinators from the same entry wait for the first fetch instead
        of each triggering their own.
        """
        assert self.config_entry is not None
        bucket = self.hass.data.setdefault(DOMAIN, {}).setdefault("_ekey_cache", {})
        slot = bucket.setdefault(
            self.config_entry.entry_id,
            {"fetched_at": None, "summaries": [], "lock": asyncio.Lock()},
        )
        async with slot["lock"]:
            if slot["fetched_at"] and slot["fetched_at"] > now - self._slow_interval:
                return slot["summaries"]
            slot["summaries"] = await self.api.get_locks()
            slot["fetched_at"] = now
            return slot["summaries"]

    @callback
    def async_start_webhook_tracking(self) -> CALLBACK_TYPE:
        """Begin handling the webhook events webhook.py dispatches.

        Returns an unsubscribe callable for the caller to register with
        `entry.async_on_unload`. Without it a reload leaves the replaced
        coordinator subscribed, so every later event is handled once per
        reload the entry has seen.
        """
        return async_dispatcher_connect(
            self.hass, SIGNAL_NEW_DATA, self._process_webhook_data
        )

    @callback
    def async_start_ble_tracking(self) -> CALLBACK_TYPE:
        """Begin watching this lock's Bluetooth presence.

        Returns an unsubscribe callable for the caller to register with
        `entry.async_on_unload`. When Bluetooth is off, or the bluetooth
        component isn't set up, there is nothing to watch, so this is a
        no-op that returns a no-op - the lock keeps working over the cloud
        exactly as before.
        """
        if not self.ble_enabled:
            return lambda: None
        return async_track_address(self.hass, self.data.mac, self._async_ble_updated)

    @callback
    def async_start_local_refresh(self) -> CALLBACK_TYPE:
        """Re-read state over the radio between polls, for locks that need it.

        Registered for every lock; whether a tick does anything is decided
        then, because both halves of that decision change while running.
        """
        return async_track_time_interval(
            self.hass,
            self._async_local_refresh,
            LOCAL_REFRESH_INTERVAL,
            name=f"ttlock local state refresh for {self.lock_id}",
        )

    async def _async_local_refresh(self, now: datetime) -> None:
        """Read the bolt over the radio and publish it if it moved.

        Only for a lock the cloud can't reach: one it can already has the
        webhook, which is faster and costs the lock nothing. A failed read
        publishes nothing and doesn't count against the poll's grace -
        availability stays the poll's call. Publishes without
        `async_set_updated_data`, which would reschedule the poll and, at
        this cadence, starve the slow tier that supplies the AES key.
        """
        if self.cloud_connectable or not self.ble_reachable:
            return

        status = await self.async_read_state_ble()
        if status is None or status.locked is None:
            return

        self._async_note_verified()
        self._note_state_read("bolt")

        new_data = deepcopy(self.data)
        new_data.locked = status.locked
        if status.battery is not None:
            new_data.battery_level = status.battery
        if new_data.sensor is not None and status.door_open is not None:
            new_data.sensor.opened = status.door_open
            self._note_state_read("door")

        if new_data == self.data:
            return
        self.data = new_data
        self.async_update_listeners()

    @property
    def ble_proven(self) -> bool:
        """Whether a local read succeeded recently enough to vouch for the lock.

        TTLock locks advertise in bursts minutes apart, so a completed read
        is better evidence of reachability than the age of the last packet.
        """
        if self._ble_verified_at is None:
            return False
        return dt_util.utcnow() - self._ble_verified_at <= self._proven_reachable_for

    @property
    def ble_enabled(self) -> bool:
        """Whether local Bluetooth is on for this entry and the component is loaded."""
        return self._ble_option and async_bluetooth_available(self.hass)

    @property
    def ble_reachable(self) -> bool:
        """Whether the local radio can reach the lock right now."""
        if not self._ble_option:
            return False
        return self.ble_proven or (self.ble.in_range and self.ble.connectable)

    @property
    def connectable(self) -> bool:
        """Whether anything - cloud or radio - can reach the lock."""
        return self.cloud_connectable or self.ble_reachable

    @property
    def access_level(self) -> AccessLevel:
        """Account-to-lock relationship from the current ekey record."""
        return self.summary.access_level

    @property
    def ekey_remote_unlock(self) -> bool:
        """Whether the ekey currently allows remote (gateway) unlock."""
        return self.summary.remote_unlock_enabled

    @property
    def ekey_key_status(self) -> str | None:
        """Raw keyStatus wire value from v3/key/list, for diagnostics."""
        return self.summary.keyStatus

    @property
    def ekey_start_date(self) -> int:
        """Millisecond epoch the ekey becomes valid (0 = unbounded)."""
        return self.summary.startDate

    @property
    def ekey_end_date(self) -> int:
        """Millisecond epoch the ekey expires (0 = unbounded)."""
        return self.summary.endDate

    @property
    def gateway_online(self) -> bool:
        """Whether at least one linked gateway for this lock is online."""
        if not self.cloud_connectable or not self.has_gateway:
            return False
        if (
            self.config_entry is not None
            and DOMAIN in self.hass.data
            and self.config_entry.entry_id in self.hass.data[DOMAIN]
            and TT_GATEWAYS in self.hass.data[DOMAIN][self.config_entry.entry_id]
        ):
            gw_coord = self.hass.data[DOMAIN][self.config_entry.entry_id][TT_GATEWAYS]
            if not gw_coord.last_update_success or not gw_coord.data:
                return False
            if self.data.gateways:
                return any(
                    (gw := gw_coord.data.get(link.id)) is not None and gw.is_online
                    for link in self.data.gateways
                )
            return any(gw.is_online for gw in gw_coord.data.values())
        return False

    @callback
    def _async_ble_updated(self, ble: BleData) -> None:
        """Record new presence and let entities re-read it.

        Advertisements themselves never trigger a poll or a connection; only
        the lock becoming (un)reachable starts or stops the poll.
        """
        was_connectable = self.connectable
        self.ble = ble
        self.async_update_listeners()
        if self.connectable != was_connectable:
            self._async_reconcile_polling()

    @callback
    def _async_reconcile_polling(self) -> None:
        """Start or stop the poll to match what can reach the lock now."""
        if not self.connectable:
            self.update_interval = None
            return
        self.update_interval = self._poll_interval
        self.hass.async_create_task(self.async_request_refresh())

    @callback
    def _async_resume_normal_polling(self) -> None:
        """Drop back to the normal cadence after a burst of retries."""
        if self.update_interval == RETRY_INTERVAL:
            self.update_interval = self._poll_interval

    @callback
    def _async_note_verified(self) -> None:
        self._state_ever_read = True
        self._reverify_failures = 0
        self._async_resume_normal_polling()

    @callback
    def _async_tolerate_failed_verification(self) -> bool:
        """Whether to keep the last known state after a failed state read.

        Only for a lock the radio can still hear: one connection that didn't
        take says nothing about the bolt. A lock nothing can hear goes
        unavailable on the first failure. Retries are quick only while the
        grace lasts - past it the lock is unavailable either way, and dialling
        it every minute just spends its battery.
        """
        if not (self.ble_reachable or self.gateway_online):
            return False
        self._reverify_failures += 1
        if self._reverify_failures > REVERIFY_GRACE:
            self._async_resume_normal_polling()
            return False
        self.update_interval = RETRY_INTERVAL
        return True

    def _ble_credentials(self) -> tuple[LockVersion, bytes] | None:
        """The protocol dialect and AES key, or None if lock/detail's aren't usable."""
        if self._ble_version is None or self._ble_key is None:
            return None
        with suppress(ValueError):
            return LockVersion.from_cloud(self._ble_version), parse_aes_key(
                self._ble_key
            )
        return None

    async def async_read_state_ble(self) -> LockStatus | None:
        """Read lock state over Bluetooth, or None if that isn't possible right now.

        Never raises - the caller has the cloud to fall back on, and a lock that
        is out of range or not answering is expected, not exceptional.
        """
        if not self.ble_enabled or not self.ble_reachable:
            return None
        credentials = self._ble_credentials()
        if credentials is None:
            return None
        version, aes_key = credentials
        try:
            status = await async_read_status(
                self.hass, self.data.mac, self.data.name, version, aes_key
            )
        except (BleError, ProtocolError) as err:
            _LOGGER.debug("Local state read for lock %s failed: %s", self.lock_id, err)
            self._ble_verified_at = None
            return None
        self._ble_verified_at = dt_util.utcnow()
        return status

    async def _async_update_data(self) -> LockState:
        if not self.connectable:
            raise UpdateFailed(
                f"Lock {self.lock_id} has no gateway, WiFi or Bluetooth route"
            )

        try:
            now = dt_util.now()
            base = deepcopy(self.data)
            new_data = deepcopy(base)

            # Refresh the ekey record first - downstream branches read
            # can_admin, remote_unlock_enabled, is_frozen, and the window.
            await self._maybe_refresh_summary(now)

            # Slow tier: lock/detail (battery, name, model, features,
            # autolock/sound config). Refreshed at most once per slow
            # interval; webhook push keeps lock/unlock state real-time.
            # Skipped for MEMBER - lock/detail returns 20002 there and
            # the summary already supplies name, features and lockVersion.
            if self.access_level.can_admin and self._slow_tier_due(
                self._details_last_fetched, now
            ):
                details = await self.api.get_lock(self.lock_id)
                new_data.name = details.name
                new_data.mac = details.mac
                new_data.model = details.model
                new_data.features = Features.from_feature_value(details.featureValue)
                new_data.battery_level = details.battery_level
                new_data.hardware_version = details.hardwareRevision
                new_data.firmware_version = details.firmwareRevision
                new_data.auto_lock_seconds = details.autoLockTime
                new_data.lock_sound = bool(details.lockSound)
                self._ble_version = details.lockVersion
                self._ble_key = details.aesKeyStr
                self._details_last_fetched = now

            if Features.door_sensor in new_data.features:
                # make sure we have a placeholder for sensor state if the lock supports it
                if new_data.sensor is None:
                    new_data.sensor = SensorData()

                if sensor_present(new_data.sensor):
                    await self._update_present_sensor(new_data.sensor)
                else:
                    await self._check_for_sensor(new_data.sensor)
            else:
                new_data.sensor = None

            # Fast tier: re-verify lock (and door) state every poll - this is
            # the real-time-relevant signal and the reason the poll exists.
            # A lock in Bluetooth range answers the same question locally,
            # without spending cloud quota; the cloud remains the fallback.
            status = await self.async_read_state_ble()
            if status is not None and status.locked is not None:
                self._async_note_verified()
                self._note_state_read("bolt")
                new_data.locked = status.locked
                if status.battery is not None:
                    new_data.battery_level = status.battery
                if new_data.sensor is not None and status.door_open is not None:
                    new_data.sensor.opened = status.door_open
                    self._note_state_read("door")
            else:
                try:
                    state = await self.api.get_lock_state(self.lock_id)
                    self._async_note_verified()
                    # `2` is the lock declining to answer - a bolt we could
                    # not read is not an unlocked one, so report neither.
                    if state.locked in (State.locked, State.unlocked):
                        new_data.locked = state.locked == State.locked
                        self._note_state_read("bolt")
                    else:
                        new_data.locked = None
                    # Read at the same moment as the bolt, where lock/detail's
                    # is as old as the lock's last check-in. The BLE branch
                    # above already takes the battery from the same reply.
                    if state.battery_level is not None:
                        new_data.battery_level = state.battery_level
                    if new_data.sensor is not None and state.opened in (
                        SensorState.opened,
                        SensorState.closed,
                    ):
                        new_data.sensor.opened = state.opened == SensorState.opened
                        self._note_state_read("door")
                except ConfigEntryAuthFailed:
                    # A dead token isn't a flaky read - never tolerate it.
                    raise
                except Exception as err:
                    if not self._state_ever_read:
                        # no read has ever landed: tolerate the failure so
                        # setup doesn't fail, entity shows "unknown"
                        _LOGGER.debug(
                            "Failed to fetch initial lock state", exc_info=True
                        )
                    elif self._async_tolerate_failed_verification():
                        _LOGGER.debug(
                            "Keeping the last known state of lock %s after "
                            "%d failed read(s)",
                            self.lock_id,
                            self._reverify_failures,
                            exc_info=True,
                        )
                    else:
                        # we previously had a verified state - a failure to re-verify now
                        # means we can no longer trust it (e.g. gateway/webhooks silently
                        # died), so surface it via the standard unavailable path
                        raise UpdateFailed(
                            f"Failed to re-verify lock state for {self.lock_id}"
                        ) from err

            # Slow tier: passage-mode schedule config, rarely changes.
            if self._slow_tier_due(self._passage_last_fetched, now):
                new_data.passage_mode_config = (
                    await self.api.get_lock_passage_mode_config(self.lock_id)
                )
                self._passage_last_fetched = now

            # Slow tier: gateway link (RSSI/name/mac for the signal sensor).
            if self.has_gateway:
                if self._slow_tier_due(self._gateways_last_fetched, now):
                    new_data.gateways = await self.api.get_gateways_for_lock(
                        self.lock_id
                    )
                    self._gateways_last_fetched = now
            else:
                new_data.gateways = []
        except ConfigEntryAuthFailed:
            # Let HA start reauth and stop polling; wrapped in UpdateFailed it
            # would keep sending the dead token every interval.
            raise
        except Exception as err:
            raise _update_failed(err) from err
        else:
            merged = merge_polled_state(base, new_data, self.data)
            if self.data.locked and merged.locked is False:
                # Nobody reported this unlock, so maybe nobody reports the
                # auto-lock either. Counted from now: late rather than early.
                self._handle_auto_lock(dt_util.now(), merged)
            return merged

    def _slow_tier_due(self, last_fetched: datetime | None, now: datetime) -> bool:
        """Whether a slow-tier fetch is due, given when it last ran.

        Due if never fetched (None - e.g. first poll after a restart) or if
        the slow interval has elapsed since the last fetch.
        """
        return last_fetched is None or last_fetched <= now - self._slow_interval

    async def _refresh_sensor(self, sensor: SensorData) -> Sensor | None:
        """Query the door sensor endpoint and stamp when we last did so."""
        result = await self.api.get_sensor(self.lock_id)
        sensor.last_fetched = dt_util.now()
        return result

    async def _update_present_sensor(self, sensor: SensorData) -> None:
        """A sensor is already known-present; refresh its battery once a day."""
        if (
            sensor.last_fetched is not None
            and sensor.last_fetched >= dt_util.now() - timedelta(days=1)
        ):
            return

        result = await self._refresh_sensor(sensor)
        if result:
            sensor.battery = result.battery_level

    async def _check_for_sensor(self, sensor: SensorData) -> None:
        """No sensor confirmed present yet - probe for one.

        TTLock's API can't distinguish "no sensor paired" from a transient
        failure (see api.get_sensor), so we only give up after
        SENSOR_ABSENT_AFTER_FAILURES consecutive failures, persisted via
        self._store so the count - and the final verdict - survive HA
        restarts. Once given up, re-probe just once per restart
        (self._sensor_recheck_done) rather than resuming the failure count
        from scratch, which would poll forever on a setup that restarts HA
        often.
        """
        stored = await self._store.async_get(self.lock_id)
        confirmed_absent = stored.get("door_sensor_confirmed_absent", False)

        if confirmed_absent:
            if self._sensor_recheck_done:
                return
            self._sensor_recheck_done = True
        else:
            last_failed = stored.get("door_sensor_last_failed_req")
            last_failed_dt = (
                dt_util.parse_datetime(last_failed) if last_failed else None
            )
            if (
                last_failed_dt is not None
                and last_failed_dt >= dt_util.now() - timedelta(days=1)
            ):
                return

        result = await self._refresh_sensor(sensor)

        if result:
            sensor.battery = result.battery_level
            await self._store.async_update(
                self.lock_id,
                door_sensor_confirmed_absent=False,
                door_sensor_count_failed_req=0,
            )
            return

        if confirmed_absent:
            # this was just this restart's one-shot recheck, and it also
            # failed - leave the persisted verdict as-is rather than
            # growing the failure count forever across restarts
            return

        failures = stored.get("door_sensor_count_failed_req", 0) + 1
        newly_confirmed_absent = failures >= SENSOR_ABSENT_AFTER_FAILURES
        if newly_confirmed_absent:
            # this call is what crossed the threshold, so it also counts as
            # this instance's one-shot recheck - otherwise the very next
            # scheduled refresh (15 minutes later, not gated by the daily
            # throttle above) would see confirmed_absent for "the first
            # time" and fire one more unbudgeted check before going quiet.
            self._sensor_recheck_done = True
        await self._store.async_update(
            self.lock_id,
            door_sensor_last_failed_req=dt_util.now().isoformat(),
            door_sensor_count_failed_req=failures,
            door_sensor_confirmed_absent=newly_confirmed_absent,
        )

    @callback
    def _async_refresh_finished(self) -> None:
        """Push refreshed device info back into the device registry.

        Entities snapshot `coordinator.device_info` once at add time, so once
        we start seeding placeholder data and filling it in progressively,
        this is what keeps the device registry's model/sw_version/hw_version
        in sync with later successful refreshes.
        """
        if self.last_update_success and self.config_entry is not None:
            registry = dr.async_get(self.hass)
            registry.async_get_or_create(
                config_entry_id=self.config_entry.entry_id, **self.device_info
            )

    @callback
    def _process_webhook_data(self, event: WebhookEvent):
        """Update data."""
        if event.id != self.lock_id:
            return

        _LOGGER.debug("Lock %s received %s", self.unique_id, event)

        if not event.success:
            return

        if not self.data:
            return

        if self._is_stale_report(event):
            _LOGGER.debug("Lock %s: stale report, not applied", self.lock_id)
            if self._contradicts(event) and self.connectable:
                # One of the two is wrong, so the lock decides. Not started
                # eagerly, so the rest of the same upload counts first.
                self.hass.async_create_task(
                    self.async_request_refresh(), eager_start=False
                )
            return

        self._note_report(event)

        new_data = deepcopy(self.data)
        new_data.battery_level = event.battery_level

        if state := event.state:
            if state.locked == State.locked:
                new_data.locked = True
                # the countdown is over - an old timer must not outlive a lock
                self._cancel_auto_lock()
            elif state.locked == State.unlocked:
                new_data.locked = False
                self._handle_auto_lock(event.lock_ts, self.data)

            if state.locked is not None:
                self._async_note_verified()
                new_data.last_user = event.user
                new_data.last_reason = event.event.description

        if door_state_known(new_data.sensor) and event.sensorState:
            if event.sensorState.opened == SensorState.opened:
                new_data.sensor.opened = True
            if event.sensorState.opened == SensorState.closed:
                new_data.sensor.opened = False
                # A closed door says nothing about the bolt: keep the last
                # known state. A pending auto-lock timer still covers the
                # unlocked case, and the next poll or lock event corrects it.

        if not self.last_update_success:
            # The lock is back, and a rejected token may have ended the polls.
            self.async_set_updated_data(new_data)
            return

        # Otherwise not that way: it cancels a read that waits for the
        # debounce, and puts off the poll.
        self.data = new_data
        self.async_update_listeners()

    def _is_stale_report(self, event: WebhookEvent) -> bool:
        """Whether a report came too late to be applied.

        TTLock can deliver reports late or out of order, and the lock stamps
        them with a clock that may be off. One from before the last read or
        command can confirm the state, and say who set it, but not change it.
        One from before the newest report of its part, or uploaded more than
        one poll interval after it was made, is not used at all.
        """
        # In UTC: local times repeat an hour when daylight saving ends.
        made = dt_util.as_utc(event.lock_ts)
        if dt_util.as_utc(event.server_ts) - made > self._poll_interval:
            return True
        part = _part_for_action(event.event.action)
        if part is None:
            return False

        newest = self._newest_report.get(part)
        if newest is not None and made < newest:
            return True
        read_at = self._last_state_read.get(part)
        return read_at is not None and made < read_at and self._contradicts(event)

    def _contradicts(self, event: WebhookEvent) -> bool:
        """Whether a report says something else than the state shown now."""
        action = event.event.action
        part = _part_for_action(action)
        if part == "bolt":
            return self.data.locked is not (action is Action.lock)
        if part == "door" and door_state_known(self.data.sensor):
            return self.data.sensor.opened is not (action is Action.open)
        return False

    def _note_report(self, event: WebhookEvent) -> None:
        """Note the newest report seen about the part it reports on."""
        part = _part_for_action(event.event.action)
        if part is not None:
            self._newest_report[part] = dt_util.as_utc(event.lock_ts)

    def _note_state_read(self, part: Part) -> None:
        """Record that the state of a part was read or set just now.

        When the answer is in, not when it was asked for: a report from in
        between may be the newer of the two, and is checked with the lock. In
        whole seconds, like the times locks put on their reports.
        """
        self._last_state_read[part] = dt_util.utcnow().replace(microsecond=0)

    @callback
    def _cancel_auto_lock(self) -> None:
        if self._auto_lock_task is not None:
            self._auto_lock_task.cancel()
            self._auto_lock_task = None

    async def async_shutdown(self) -> None:
        """Cancel any pending auto-lock timer along with scheduled refreshes."""
        self._cancel_auto_lock()
        await super().async_shutdown()

    def _handle_auto_lock(self, lock_ts: datetime, state: LockState):
        """Handle auto-locking the lock."""

        # a newer unlock restarts the lock's auto-lock countdown
        self._cancel_auto_lock()

        auto_lock_delay = state.auto_lock_delay(lock_ts)

        if auto_lock_delay is None:
            _LOGGER.debug("Auto-lock is disabled")

            return

        # Prefer our clock over the locks. Be late rather than early in checking
        async def _auto_locked(seconds: int):
            await asyncio.sleep(seconds)
            await self._async_verify_auto_lock()

        self._auto_lock_task = self.hass.async_create_background_task(
            _auto_locked(auto_lock_delay),
            name=f"ttlock auto-lock check for {self.lock_id}",
            eager_start=False,
        )

    async def _async_verify_auto_lock(self) -> None:
        """Read the bolt once auto-lock should have run, and publish what it says.

        The door may be held open or the bolt may have jammed.
        """
        if not self.connectable:
            return

        status = await self.async_read_state_ble()
        if status is not None and status.locked is not None:
            locked = status.locked
            battery = status.battery
            door_open = status.door_open
        else:
            try:
                state = await self.api.get_lock_state(self.lock_id)
            except ConfigEntryAuthFailed:
                # Surface a rejected token to reauth now instead of waiting for
                # the next poll.
                _LOGGER.warning(
                    "TTLock rejected the token while checking auto-lock for lock %s",
                    self.lock_id,
                )
                if self.config_entry is not None:
                    self.config_entry.async_start_reauth_if_available(self.hass)
                return
            except Exception:
                _LOGGER.debug(
                    "Could not check lock %s after its auto-lock delay",
                    self.lock_id,
                    exc_info=True,
                )
                return
            if state.locked not in (State.locked, State.unlocked):
                return
            locked = state.locked == State.locked
            battery = state.battery_level
            door_open = (
                state.opened == SensorState.opened
                if state.opened in (SensorState.opened, SensorState.closed)
                else None
            )

        self._async_note_verified()
        _LOGGER.debug(
            "Lock %s reads %s after its auto-lock delay",
            self.lock_id,
            "locked" if locked else "unlocked",
        )

        new_data = deepcopy(self.data)
        if locked and not new_data.locked:
            new_data.last_reason = "Auto Lock"
        new_data.locked = locked
        self._note_state_read("bolt")
        if battery is not None:
            new_data.battery_level = battery
        if new_data.sensor is not None and door_open is not None:
            new_data.sensor.opened = door_open
            self._note_state_read("door")

        if new_data == self.data:
            return
        self.data = new_data
        self.async_update_listeners()

    @property
    def unique_id(self) -> str:
        """Unique ID prefix for all entities for the lock."""
        return f"{DOMAIN}-{self.lock_id}"

    @property
    def device_info(self) -> DeviceInfo:
        """Device info for the lock.

        via_device_id links to the best-RSSI gateway currently in range (see
        GatewayLink), matching the identifier GatewaySensor registers in
        binary_sensor.py - this is what makes the lock's device page show
        "via device: <gateway>". Re-pushed on every successful poll by
        _async_refresh_finished, so it tracks the gateway TTLock's cloud
        would actually use if the best one changes.
        """
        info = DeviceInfo(
            identifiers={(DOMAIN, self.data.mac)},
            manufacturer="TT Lock",
            model=self.data.model,
            name=self.data.name,
            sw_version=self.data.firmware_version,
            hw_version=self.data.hardware_version,
        )
        if self.config_entry is not None and (best_gateway := self.data.best_gateway):
            gateway = dr.async_get(self.hass).async_get_device_by_identifier(
                (DOMAIN, best_gateway.mac), self.config_entry.entry_id
            )
            if gateway is not None:
                info["via_device_id"] = gateway.id
        return info

    @property
    def entities(self) -> list[Entity]:
        """Entities belonging to this co-ordinator.

        Not every registered listener is a bound entity method -
        async_add_when_sensor_present registers a plain closure while it
        waits to confirm door-sensor presence, which has no `__self__` at
        all, so that has to be tolerated rather than assumed away.
        """
        result: list[Entity] = []
        for listener_callback, _ in list(self._listeners.values()):
            owner = getattr(listener_callback, "__self__", None)
            if isinstance(owner, Entity):
                result.append(owner)
        return result

    def as_dict(self) -> dict:
        """Serialize for diagnostics."""
        return {
            "unique_id": self.unique_id,
            "connectable": self.connectable,
            "cloud_connectable": self.cloud_connectable,
            "ble_enabled": self.ble_enabled,
            "ble_reachable": self.ble_reachable,
            "ble_proven": self.ble_proven,
            "has_gateway": self.has_gateway,
            "feature_value": self.feature_value,
            # Ekey view of this lock from the authenticated account's
            # perspective - access_level drives capability gating, the
            # other fields explain why a service action was refused. The
            # ekey's `remarks` and `lockData` are deliberately NOT exposed
            # (set by the sharing admin / contain credentials).
            "access_level": self.access_level.value,
            "ekey_key_status": self.ekey_key_status,
            "ekey_remote_unlock": self.ekey_remote_unlock,
            "ekey_start_date": self.ekey_start_date,
            "ekey_end_date": self.ekey_end_date,
            "last_update_success": self.last_update_success,
            "device": self.data,
            "entities": [
                state.as_dict()
                for entity in self.entities
                if (state := self.hass.states.get(entity.entity_id)) is not None
            ],
            "debug_capture": self._capture.diagnostics_for(self.lock_id),
        }

    async def lock(self) -> None:
        """Try to lock the lock."""
        with lock_action(self):
            res = await self.api.lock(self.lock_id)
            if res:
                self.data.locked = True
                self._note_state_read("bolt")

    async def unlock(self) -> None:
        """Try to unlock the lock."""
        with lock_action(self):
            res = await self.api.unlock(self.lock_id)
            if res:
                self.data.locked = False
                self._note_state_read("bolt")

    async def set_auto_lock(self, on: bool) -> None:
        """Turn on/off Autolock."""
        seconds = 10 if on else 0
        res = await self.api.set_auto_lock(self.lock_id, seconds)
        if res:
            self.data.auto_lock_seconds = seconds
            if not on:
                # a countdown started under the old setting no longer applies
                self._cancel_auto_lock()
            self.async_update_listeners()

    async def set_lock_sound(self, on: bool) -> None:
        """Turn on/off lock sound."""
        value = 1 if on else 2
        res = await self.api.set_lock_sound(self.lock_id, value)
        if res:
            self.data.lock_sound = on
            self.async_update_listeners()


class GatewaysUpdateCoordinator(DataUpdateCoordinator[dict[int, Gateway]]):
    """Class to manage fetching Gateway data."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        api: TTLockApi,
    ) -> None:
        """Initialize the update co-ordinator for gateways."""
        self.api = api

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}-gateways",
            config_entry=config_entry,
            update_interval=timedelta(minutes=15),
        )

    async def _async_update_data(self) -> dict[int, Gateway]:
        try:
            gateways = await self.api.get_gateways()
            return {gateway.id: gateway for gateway in gateways}
        except ConfigEntryAuthFailed:
            raise
        except Exception as err:
            raise _update_failed(err) from err

    def as_dict(self) -> list[dict]:
        """Serialize for diagnostics."""
        return [
            {
                "id": gateway.id,
                "name": gateway.name,
                "is_online": gateway.is_online,
            }
            for gateway in (self.data or {}).values()
        ]
