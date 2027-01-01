"""Readable lines for Lock activity in Home Assistant's Activity view.

Home Assistant shows only the event type of an event entity there, not who or
how. event.py fires EVENT_LOCK_ACTIVITY with those, and this describes it.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from homeassistant.components.logbook import (
    LOGBOOK_ENTRY_ENTITY_ID,
    LOGBOOK_ENTRY_MESSAGE,
    LOGBOOK_ENTRY_NAME,
)
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import Event, HomeAssistant, callback

from .const import DOMAIN, EVENT_LOCK_ACTIVITY
from .models import UNKNOWN_OPERATOR, ActivityType

# Each follows the lock's name.
_MESSAGES: dict[str, str] = {
    ActivityType.unlocked: "unlocked",
    ActivityType.locked: "locked",
    ActivityType.unlock_failed: "unlock failed",
    ActivityType.lock_failed: "lock failed",
    ActivityType.door_opened: "opened",
    ActivityType.door_closed: "closed",
    ActivityType.door_left_open: "left open",
    ActivityType.tamper: "raised a tamper alert",
    ActivityType.lockout: "blocked itself after failed attempts",
}

# The word joining the operator to the message, where a person did it.
_OPERATOR_JOINS: dict[str, str] = {
    ActivityType.unlocked: "by",
    ActivityType.locked: "by",
    ActivityType.unlock_failed: "for",
    ActivityType.lock_failed: "for",
}


def _message(data: Mapping[str, Any]) -> str:
    """Say what happened, by whom and how, as far as the record tells."""
    event_type = data["event_type"]
    message = _MESSAGES.get(event_type) or f"reported: {data['description']}"
    operator = data["operator"]
    if operator and operator != UNKNOWN_OPERATOR and event_type in _OPERATOR_JOINS:
        message += f" {_OPERATOR_JOINS[event_type]} {operator}"
    if method := data["method"]:
        message += f" ({method.replace('_', ' ').replace('qr ', 'QR ')})"
    return message


@callback
def async_describe_events(
    hass: HomeAssistant,
    async_describe_event: Callable[[str, str, Callable[[Event], dict[str, str]]], None],
) -> None:
    """Register the description of Lock activity."""

    @callback
    def _describe(event: Event) -> dict[str, str]:
        entity_id = event.data[ATTR_ENTITY_ID]
        state = hass.states.get(entity_id)
        return {
            LOGBOOK_ENTRY_NAME: state.name if state else entity_id,
            LOGBOOK_ENTRY_MESSAGE: _message(event.data),
            LOGBOOK_ENTRY_ENTITY_ID: entity_id,
        }

    async_describe_event(DOMAIN, EVENT_LOCK_ACTIVITY, _describe)
