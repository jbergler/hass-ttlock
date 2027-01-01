"""Test the lines Lock activity adds to the Activity view."""

from collections.abc import Callable
from typing import Any

import pytest

from custom_components.ttlock.const import (
    DOMAIN,
    EVENT_LOCK_ACTIVITY,
    SIGNAL_LOCK_ACTIVITY,
)
from custom_components.ttlock.logbook import async_describe_events
from custom_components.ttlock.models import LockActivity
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import WEBHOOK_UNLOCK_10AM_UTC

LOCK = "lock.front_door"


def _fire(hass: HomeAssistant, **changes: Any) -> None:
    """Dispatch one record, as webhook.py does once it has parsed it."""
    async_dispatcher_send(
        hass,
        SIGNAL_LOCK_ACTIVITY,
        LockActivity.model_validate({**WEBHOOK_UNLOCK_10AM_UTC, **changes}),
    )


@pytest.fixture
async def events(hass: HomeAssistant, component_setup, mock_api_responses):
    """Set up one lock and collect the activity it puts on the event bus."""
    mock_api_responses("default")
    await component_setup()
    fired: list[Event] = []

    @callback
    def _collect(event: Event) -> None:
        fired.append(event)

    hass.bus.async_listen(EVENT_LOCK_ACTIVITY, _collect)
    return fired


@pytest.fixture
def describe(hass: HomeAssistant) -> Callable[[Event], dict[str, str]]:
    """Return the describer registered with the logbook."""
    registered = {}

    @callback
    def _register(domain, event_type, describer) -> None:
        registered[domain, event_type] = describer

    async_describe_events(hass, _register)
    return registered[DOMAIN, EVENT_LOCK_ACTIVITY]


@pytest.mark.parametrize(
    ("record", "message"),
    [
        ({"recordType": 8, "username": "Dan"}, "unlocked by Dan (fingerprint)"),
        ({"recordType": 11, "username": "Dan"}, "locked by Dan (app)"),
        ({"recordType": 45, "username": ""}, "locked (auto lock)"),
        ({"recordType": 57, "username": ""}, "unlocked (QR code)"),
        (
            {"recordType": 7, "username": "Dan", "success": 0},
            "unlock failed for Dan (card)",
        ),
        # A wrong code arrives as the name, which the model hides.
        (
            {"recordType": 4, "username": "135790", "success": 0},
            "unlock failed (passcode)",
        ),
        ({"recordType": 66, "username": ""}, "lock failed"),
        ({"recordType": 32, "username": ""}, "opened (inside handle)"),
        ({"recordType": 30, "username": ""}, "closed (door sensor)"),
        ({"recordType": 64, "username": ""}, "left open"),
        ({"recordType": 44, "username": "Dan"}, "raised a tamper alert"),
        ({"recordType": 48, "username": ""}, "blocked itself after failed attempts"),
        ({"recordType": 999, "username": ""}, "reported: unknown record type 999"),
    ],
)
async def test_line(
    hass: HomeAssistant, events, describe, record: dict[str, Any], message: str
):
    _fire(hass, **record)
    await hass.async_block_till_done()

    assert [describe(event) for event in events] == [
        {"name": "Front Door", "message": message, "entity_id": LOCK}
    ]


async def test_event_never_holds_the_passcode(hass: HomeAssistant, events):
    _fire(hass, recordType=4, username="135790", keyboardPwd="135790")
    await hass.async_block_till_done()

    assert len(events) == 1
    assert "135790" not in str(events[0].data)


async def test_follows_a_renamed_lock(hass: HomeAssistant, events):
    er.async_get(hass).async_update_entity(LOCK, new_entity_id="lock.porch")
    await hass.async_block_till_done()

    _fire(hass)
    await hass.async_block_till_done()

    assert [event.data["entity_id"] for event in events] == ["lock.porch"]


async def test_without_a_lock_entity(hass: HomeAssistant, events, describe):
    er.async_get(hass).async_remove(LOCK)
    await hass.async_block_till_done()

    _fire(hass)
    await hass.async_block_till_done()

    assert [describe(event)["entity_id"] for event in events] == [
        "event.front_door_activity"
    ]


async def test_line_for_an_entity_since_removed(hass: HomeAssistant, events, describe):
    _fire(hass)
    await hass.async_block_till_done()
    hass.states.async_remove(LOCK)

    assert describe(events[0])["name"] == LOCK


async def test_ignored_activity_adds_no_line(hass: HomeAssistant, events):
    _fire(hass, lockDate=0)
    _fire(hass, lockId=1)
    await hass.async_block_till_done()

    assert events == []
