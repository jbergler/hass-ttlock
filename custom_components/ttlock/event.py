"""Lock activity: one event per record TTLock pushes to the webhook.

Deliberately separate from the lock state path. webhook.py dispatches every
record as a LockActivity on SIGNAL_LOCK_ACTIVITY, including failures, alarms and
record types the coordinator has no use for. A state the integration inferred
itself (see LockUpdateCoordinator._async_verify_auto_lock) is never an event.
"""

from __future__ import annotations

from datetime import timedelta
import logging

from homeassistant.components.event import EventEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    CONF_EVENT_MAX_AGE,
    DEFAULT_EVENT_MAX_AGE_MINUTES,
    DOMAIN,
    EVENT_LOCK_ACTIVITY,
    SIGNAL_LOCK_ACTIVITY,
)
from .coordinator import LockUpdateCoordinator, lock_coordinators
from .lock import Lock
from .models import ActivityType, LockActivity

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up an activity event for every lock, whatever the access level."""
    max_age = timedelta(
        minutes=entry.options.get(CONF_EVENT_MAX_AGE, DEFAULT_EVENT_MAX_AGE_MINUTES)
    )
    async_add_entities(
        LockActivityEvent(coordinator, max_age)
        for coordinator in lock_coordinators(hass, entry)
    )


class LockActivityEvent(EventEntity):
    """Fires for each record TTLock reports about a lock.

    Not a BaseLockEntity: this follows the webhook rather than the
    coordinator, so a failed poll must not make it unavailable.
    """

    _attr_should_poll = False
    _attr_translation_key = "activity"

    def __init__(self, coordinator: LockUpdateCoordinator, max_age: timedelta) -> None:
        """Initialize. A max_age of zero accepts activity of any age."""
        self._lock_id = coordinator.lock_id
        self._lock_entity_unique_id = Lock.unique_id_for(coordinator)
        self._max_age = max_age
        self._attr_unique_id = f"{coordinator.unique_id}-lockactivityevent"
        self._attr_device_info = coordinator.device_info
        self._attr_name = f"{coordinator.data.name} Activity"
        self._attr_event_types = [activity_type.value for activity_type in ActivityType]

    async def async_added_to_hass(self) -> None:
        """Listen for activity from the webhook."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_LOCK_ACTIVITY, self._handle_activity
            )
        )

    @callback
    def _handle_activity(self, activity: LockActivity) -> None:
        """Fire for this lock's activity, unless it reached TTLock too late."""
        if activity.lock_id != self._lock_id:
            return

        if self._max_age and activity.age > self._max_age:
            # No operator here: logs get shared more freely than state.
            _LOGGER.debug(
                "Ignoring old activity for lock %s: record type %s, age %s",
                activity.lock_id,
                activity.record_type,
                activity.age,
            )
            return

        self._trigger_event(
            activity.type,
            {
                "method": activity.method,
                "operator": activity.operator,
                "success": activity.success,
                "description": activity.description,
                # Strings, since Home Assistant stores these to restore them.
                "lock_time": activity.lock_time.isoformat(),
                "server_time": activity.server_time.isoformat(),
                "record_type": activity.record_type,
                "record_type_from_lock": activity.record_type_from_lock,
            },
        )
        self.async_write_ha_state()

        # Filed under the lock, where people look for it. Without one (it can be
        # removed from the registry), under this entity.
        lock_entity_id = er.async_get(self.hass).async_get_entity_id(
            "lock", DOMAIN, self._lock_entity_unique_id
        )
        self.hass.bus.async_fire(
            EVENT_LOCK_ACTIVITY,
            {
                ATTR_ENTITY_ID: lock_entity_id or self.entity_id,
                "event_type": activity.type.value,
                "method": activity.method,
                "operator": activity.operator,
                "description": activity.description,
            },
        )
