"""Test the TTLock webhook handler."""

import json
import logging
from typing import cast
from unittest.mock import ANY, AsyncMock, patch

from aiohttp.web import Request
from multidict import MultiDict
from pydantic import ValidationError
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ttlock.capture import LockTrafficCapture
from custom_components.ttlock.const import (
    CONF_WEBHOOK_STATUS,
    CONF_WEBHOOK_URL,
    DOMAIN,
    SIGNAL_LOCK_ACTIVITY,
    SIGNAL_NEW_DATA,
)
from custom_components.ttlock.models import LockActivity, WebhookEvent
from custom_components.ttlock.webhook import WebhookHandler
from homeassistant.const import CONF_WEBHOOK_ID, EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .const import WEBHOOK_LOCK_10AM_UTC, WEBHOOK_UNLOCK_10AM_UTC


def _mocked_entry(hass: HomeAssistant, **data) -> MockConfigEntry:
    """A config entry authenticated via the "mocked" client-id credential."""
    entry = MockConfigEntry(
        domain=DOMAIN, data={"auth_implementation": "mocked", **data}
    )
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
async def credential(hass: HomeAssistant, multi_account_credential) -> None:
    """Register the shared client-id credential these tests' entries use."""
    await multi_account_credential(hass)


class FakeRequest:
    """Minimal stand-in for aiohttp's web Request."""

    def __init__(self, post_data=None, text: str = ""):
        self._post_data = post_data if post_data is not None else MultiDict()
        self._text = text

    async def post(self):
        return self._post_data

    async def text(self):
        return self._text


def _request(post_data=None, text: str = "") -> Request:
    """Build a FakeRequest, typed as Request for handle_webhook's signature."""
    return cast(Request, FakeRequest(post_data, text))


@pytest.fixture
def entry(hass: HomeAssistant) -> MockConfigEntry:
    config_entry = MockConfigEntry(domain=DOMAIN, data={CONF_WEBHOOK_ID: "wh-id"})
    config_entry.add_to_hass(hass)
    return config_entry


@pytest.fixture
def handler(hass: HomeAssistant, entry: MockConfigEntry) -> WebhookHandler:
    return WebhookHandler(hass, entry, client_id="client-id")


class TestHandleWebhook:
    async def test_dispatches_parsed_event_for_each_record(
        self, hass: HomeAssistant, handler: WebhookHandler
    ):
        received = []
        async_dispatcher_connect(hass, SIGNAL_NEW_DATA, received.append)

        request = _request(MultiDict({"records": json.dumps([WEBHOOK_LOCK_10AM_UTC])}))
        await handler.handle_webhook(hass, "wh-id", request)
        await hass.async_block_till_done()

        assert len(received) == 1
        assert received[0].id == WEBHOOK_LOCK_10AM_UTC["lockId"]

    async def test_dispatches_event_for_every_records_field(
        self, hass: HomeAssistant, handler: WebhookHandler
    ):
        received = []
        async_dispatcher_connect(hass, SIGNAL_NEW_DATA, received.append)

        data = MultiDict()
        data.add("records", json.dumps([WEBHOOK_LOCK_10AM_UTC]))
        data.add("records", json.dumps([WEBHOOK_UNLOCK_10AM_UTC]))

        await handler.handle_webhook(hass, "wh-id", _request(data))
        await hass.async_block_till_done()

        assert len(received) == 2

    async def test_unknown_record_type_does_not_drop_the_rest(
        self, hass: HomeAssistant, handler: WebhookHandler
    ):
        """One record TTLock's EVENTS table has no entry for costs the batch.

        A gateway sends its backlog as a single records array, and RecordType
        names 20 types EVENTS does not describe - 64 DOOR_NOT_CLOSED_ALARM
        among them - so Event.validate raises ValueError for each of them.
        With one try around the whole loop, every record behind the unknown
        one was discarded, so a door event or an unlock arriving in the same
        POST was lost and the lock stayed stale until the next poll.
        """
        received = []
        async_dispatcher_connect(hass, SIGNAL_NEW_DATA, received.append)

        door_not_closed = {**WEBHOOK_LOCK_10AM_UTC, "recordType": 64}
        request = _request(
            MultiDict(
                {"records": json.dumps([door_not_closed, WEBHOOK_UNLOCK_10AM_UTC])}
            )
        )
        await handler.handle_webhook(hass, "wh-id", request)
        await hass.async_block_till_done()

        assert len(received) == 1
        assert received[0].event.description == "unlock by IC card"

    async def test_unknown_record_type_is_logged_without_its_secrets(
        self, hass: HomeAssistant, handler: WebhookHandler, caplog
    ):
        """The warning is on by default, and a record can hold a typed passcode."""
        record = {
            **WEBHOOK_UNLOCK_10AM_UTC,
            "recordType": 92,
            "keyboardPwd": "135790",
            "username": "Front Door User",
        }
        request = _request(MultiDict({"records": json.dumps([record])}))
        await handler.handle_webhook(hass, "wh-id", request)
        await hass.async_block_till_done()

        warnings = [
            r.getMessage()
            for r in caplog.records
            if r.levelname == "WARNING"
            and r.name.startswith("custom_components.ttlock")
        ]
        assert len(warnings) == 1
        assert "Ignoring unknown event type" in warnings[0]
        assert "'recordType': 92" in warnings[0]
        assert "135790" not in warnings[0]
        assert "Front Door User" not in warnings[0]

    async def test_entry_that_is_not_a_record_is_logged_by_type_only(
        self, hass: HomeAssistant, handler: WebhookHandler, caplog
    ):
        """There are no keys to redact by, so only its type is named."""
        request = _request(MultiDict({"records": json.dumps(["135790"])}))
        await handler.handle_webhook(hass, "wh-id", request)
        await hass.async_block_till_done()

        warnings = [
            r.getMessage()
            for r in caplog.records
            if r.levelname == "WARNING"
            and r.name.startswith("custom_components.ttlock")
        ]
        assert warnings == ["Ignoring unknown event type: str"]

    @pytest.mark.parametrize(
        "bad",
        [{"recordType": "92"}, {"lockDate": 10**30}, {"lockDate": 10**20}],
        ids=["type-not-an-int", "date-overflow", "date-out-of-range"],
    )
    async def test_malformed_record_does_not_drop_the_rest(
        self, hass: HomeAssistant, handler: WebhookHandler, bad: dict
    ):
        """These raise TypeError, OverflowError and OSError, not ValueError."""
        received = []
        async_dispatcher_connect(hass, SIGNAL_NEW_DATA, received.append)

        malformed = {**WEBHOOK_LOCK_10AM_UTC, **bad}
        request = _request(
            MultiDict({"records": json.dumps([malformed, WEBHOOK_UNLOCK_10AM_UTC])})
        )
        await handler.handle_webhook(hass, "wh-id", request)
        await hass.async_block_till_done()

        assert len(received) == 1
        assert received[0].event.description == "unlock by IC card"

    async def test_ignores_malformed_json(
        self, hass: HomeAssistant, handler: WebhookHandler
    ):
        received = []
        async_dispatcher_connect(hass, SIGNAL_NEW_DATA, received.append)

        request = _request(MultiDict({"records": "not-json"}))
        # Should not raise, just log and return.
        await handler.handle_webhook(hass, "wh-id", request)
        await hass.async_block_till_done()

        assert received == []

    async def test_handles_empty_payload(
        self, hass: HomeAssistant, handler: WebhookHandler
    ):
        received = []
        async_dispatcher_connect(hass, SIGNAL_NEW_DATA, received.append)

        request = _request(MultiDict(), text="")
        await handler.handle_webhook(hass, "wh-id", request)
        await hass.async_block_till_done()

        assert received == []

    async def test_resolves_setup_issue_on_first_success(
        self, hass: HomeAssistant, handler: WebhookHandler, entry: MockConfigEntry
    ):
        assert CONF_WEBHOOK_STATUS not in entry.data

        with patch.object(handler, "async_resolve_setup_issue") as mock_resolve:
            request = _request(
                MultiDict({"records": json.dumps([WEBHOOK_LOCK_10AM_UTC])})
            )
            await handler.handle_webhook(hass, "wh-id", request)

        mock_resolve.assert_called_once()

    async def test_does_not_resolve_setup_issue_when_already_resolved(
        self, hass: HomeAssistant, entry: MockConfigEntry
    ):
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_WEBHOOK_STATUS: True}
        )
        handler = WebhookHandler(hass, entry)

        with patch.object(handler, "async_resolve_setup_issue") as mock_resolve:
            request = _request(
                MultiDict({"records": json.dumps([WEBHOOK_LOCK_10AM_UTC])})
            )
            await handler.handle_webhook(hass, "wh-id", request)

        mock_resolve.assert_not_called()

    async def test_does_not_resolve_setup_issue_without_records(
        self, hass: HomeAssistant, handler: WebhookHandler
    ):
        with patch.object(handler, "async_resolve_setup_issue") as mock_resolve:
            await handler.handle_webhook(hass, "wh-id", _request(MultiDict()))

        mock_resolve.assert_not_called()


class TestLockActivity:
    """The second pass, which sends every record to the event entities."""

    @pytest.fixture
    def activities(self, hass: HomeAssistant) -> list[LockActivity]:
        received: list[LockActivity] = []
        async_dispatcher_connect(
            hass, SIGNAL_LOCK_ACTIVITY, callback(lambda a: received.append(a))
        )
        return received

    @pytest.fixture
    def events(self, hass: HomeAssistant) -> list[WebhookEvent]:
        received: list[WebhookEvent] = []
        async_dispatcher_connect(
            hass, SIGNAL_NEW_DATA, callback(lambda e: received.append(e))
        )
        return received

    async def test_failed_record_is_sent(
        self, hass: HomeAssistant, handler: WebhookHandler, activities
    ):
        record = {**WEBHOOK_UNLOCK_10AM_UTC, "success": 0}
        request = _request(MultiDict({"records": json.dumps([record])}))
        await handler.handle_webhook(hass, "wh-id", request)

        assert [a.type for a in activities] == ["unlock_failed"]
        assert activities[0].lock_id == record["lockId"]

    @pytest.mark.parametrize(
        ("code", "expected"), [(64, "door_left_open"), (9999, "other")]
    )
    async def test_type_unknown_to_the_lock_state_is_sent_as_activity_only(
        self,
        hass: HomeAssistant,
        handler: WebhookHandler,
        activities,
        events,
        caplog,
        code,
        expected,
    ):
        """The lock state still ignores these, with the warning it always gave."""
        record = {**WEBHOOK_UNLOCK_10AM_UTC, "recordType": code}
        request = _request(MultiDict({"records": json.dumps([record])}))
        await handler.handle_webhook(hass, "wh-id", request)

        assert [a.type for a in activities] == [expected]
        assert events == []
        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1
        assert "Ignoring unknown event type" in warnings[0].getMessage()

    async def test_type_unknown_to_the_lock_state_does_not_resolve_setup_issue(
        self, hass: HomeAssistant, handler: WebhookHandler, activities
    ):
        record = {**WEBHOOK_UNLOCK_10AM_UTC, "recordType": 64}
        request = _request(MultiDict({"records": json.dumps([record])}))
        with patch.object(handler, "async_resolve_setup_issue") as mock_resolve:
            await handler.handle_webhook(hass, "wh-id", request)

        assert len(activities) == 1
        mock_resolve.assert_not_called()

    async def test_state_and_setup_issue_come_before_activity(
        self, hass: HomeAssistant, handler: WebhookHandler
    ):
        order: list[str] = []
        async_dispatcher_connect(
            hass,
            SIGNAL_LOCK_ACTIVITY,
            callback(lambda a: order.append(f"activity {a.type}")),
        )
        async_dispatcher_connect(
            hass,
            SIGNAL_NEW_DATA,
            callback(lambda e: order.append(f"state {e.event.action.name}")),
        )
        request = _request(
            MultiDict(
                {
                    "records": json.dumps(
                        [WEBHOOK_LOCK_10AM_UTC, WEBHOOK_UNLOCK_10AM_UTC]
                    )
                }
            )
        )
        with patch.object(
            handler,
            "async_resolve_setup_issue",
            side_effect=lambda: order.append("resolved"),
        ):
            await handler.handle_webhook(hass, "wh-id", request)

        assert order == [
            "state lock",
            "state unlock",
            "resolved",
            "activity locked",
            "activity unlocked",
        ]

    @pytest.mark.parametrize(
        "malformed",
        [
            "135790",
            None,
            {},
            {**WEBHOOK_LOCK_10AM_UTC, "lockDate": None},
            {**WEBHOOK_LOCK_10AM_UTC, "lockDate": 10**30},
            {**WEBHOOK_LOCK_10AM_UTC, "lockDate": 10**20},
        ],
        ids=["string", "null", "empty", "no-date", "date-overflow", "out-of-range"],
    )
    async def test_malformed_record_does_not_stop_the_others(
        self, hass: HomeAssistant, handler: WebhookHandler, activities, malformed
    ):
        batch = [WEBHOOK_LOCK_10AM_UTC, malformed, WEBHOOK_UNLOCK_10AM_UTC]
        request = _request(MultiDict({"records": json.dumps(batch)}))
        await handler.handle_webhook(hass, "wh-id", request)

        assert [a.type for a in activities] == ["locked", "unlocked"]

    async def test_records_around_invalid_json_are_sent(
        self, hass: HomeAssistant, handler: WebhookHandler, activities
    ):
        data = MultiDict()
        data.add("records", json.dumps([WEBHOOK_LOCK_10AM_UTC]))
        data.add("records", "not-json")
        data.add("records", json.dumps([WEBHOOK_UNLOCK_10AM_UTC]))
        await handler.handle_webhook(hass, "wh-id", _request(data))

        assert [a.type for a in activities] == ["locked", "unlocked"]

    async def test_records_before_a_payload_that_is_not_a_list_are_sent(
        self, hass: HomeAssistant, handler: WebhookHandler, activities, events
    ):
        """The state pass raises on it, as it always has, after sending these."""
        data = MultiDict()
        data.add("records", json.dumps([WEBHOOK_LOCK_10AM_UTC]))
        data.add("records", "null")
        with pytest.raises(TypeError):
            await handler.handle_webhook(hass, "wh-id", _request(data))

        assert len(events) == 1
        assert [a.type for a in activities] == ["locked"]

    async def test_no_secret_is_logged(
        self, hass: HomeAssistant, handler: WebhookHandler, activities, caplog
    ):
        """The new pass logs nothing at all, at any level."""
        caplog.set_level(logging.DEBUG)
        malformed = [
            {"keyboardPwd": "135790"},
            {**WEBHOOK_UNLOCK_10AM_UTC, "username": ["135790"]},
        ]
        for record in malformed:
            # These are only worth testing while the error quotes the passcode.
            with pytest.raises(ValidationError, match="135790"):
                LockActivity.model_validate(record)
        batch = [
            *malformed,
            {
                **WEBHOOK_UNLOCK_10AM_UTC,
                "recordType": 4,
                "keyboardPwd": "135790",
                "username": "135790",
            },
        ]

        request = _request(MultiDict({"records": json.dumps(batch)}))
        await handler.handle_webhook(hass, "wh-id", request)

        assert [a.operator for a in activities] == ["Unknown"]
        # The opt-in debug line of the raw request is the state pass's, and older
        # than lock activity. Everything else is checked, tracebacks included.
        lines = [
            caplog.handler.format(r)
            for r in caplog.records
            if not r.getMessage().startswith("Got webhook data")
        ]
        assert sum("Ignoring unknown event type" in line for line in lines) == 2
        assert not any("135790" in line for line in lines)

        caplog.clear()
        handler._dispatch_activity(hass, batch)

        assert len(activities) == 2
        assert not [
            r for r in caplog.records if r.name.startswith("custom_components.ttlock")
        ]
        assert "135790" not in caplog.text


class TestPerLockLogging:
    async def test_debug_on_one_locks_logger_does_not_capture_anothers_webhook_data(
        self, hass: HomeAssistant, handler: WebhookHandler, caplog
    ):
        # See the equivalent test in tests/test_api.py for why the WARNING
        # call must come first: caplog.set_level shares one handler whose
        # level is overwritten by each call.
        caplog.set_level(logging.WARNING, logger="custom_components.ttlock.device.2")
        caplog.set_level(
            logging.DEBUG, logger="custom_components.ttlock.device.7252408"
        )

        request = _request(
            MultiDict(
                {"lockId": "7252408", "records": json.dumps([WEBHOOK_LOCK_10AM_UTC])}
            )
        )
        await handler.handle_webhook(hass, "wh-id", request)
        await hass.async_block_till_done()

        assert any(
            record.name == "custom_components.ttlock.device.7252408"
            for record in caplog.records
        )
        assert not any(
            record.name == "custom_components.ttlock.device.2"
            for record in caplog.records
        )

    async def test_webhook_data_without_lock_id_logs_via_shared_logger(
        self, hass: HomeAssistant, handler: WebhookHandler, caplog
    ):
        caplog.set_level(logging.DEBUG, logger="custom_components.ttlock.webhook")

        request = _request(MultiDict({"records": json.dumps([WEBHOOK_LOCK_10AM_UTC])}))
        await handler.handle_webhook(hass, "wh-id", request)
        await hass.async_block_till_done()

        assert any(
            record.name == "custom_components.ttlock.webhook"
            for record in caplog.records
        )


class TestDebugCapture:
    async def test_lock_scoped_webhook_data_is_captured_without_any_logger_opt_in(
        self, hass: HomeAssistant, entry: MockConfigEntry
    ):
        """Capture is always-on: no caplog/logger level is touched here at all."""
        capture = LockTrafficCapture()
        handler = WebhookHandler(hass, entry, capture)

        request = _request(
            MultiDict(
                {"lockId": "7252408", "records": json.dumps([WEBHOOK_LOCK_10AM_UTC])}
            )
        )
        await handler.handle_webhook(hass, "wh-id", request)
        await hass.async_block_till_done()

        captured = capture.diagnostics_for(7252408)
        assert captured["window"] is not None
        assert any(
            "Got webhook data" in record["message"] for record in captured["records"]
        )

    async def test_sensitive_webhook_fields_are_redacted(
        self, hass: HomeAssistant, entry: MockConfigEntry
    ):
        """Form identity fields and decoded record secrets are redacted."""
        capture = LockTrafficCapture()
        handler = WebhookHandler(hass, entry, capture)

        record = {
            **WEBHOOK_UNLOCK_10AM_UTC,
            "keyboardPwd": "135790",
            "username": "Front Door User",
        }
        request = _request(
            MultiDict(
                {
                    "lockId": "7252408",
                    "records": json.dumps([record]),
                    "admin": "owner@example.com",
                }
            )
        )
        await handler.handle_webhook(hass, "wh-id", request)
        await hass.async_block_till_done()

        captured = [r["message"] for r in capture.diagnostics_for(7252408)["records"]]
        webhook_lines = [m for m in captured if "Got webhook data" in m]
        assert webhook_lines
        assert all(message.count("**REDACTED**") == 3 for message in webhook_lines)
        for secret in ("135790", "Front Door User", "owner@example.com"):
            assert not any(secret in message for message in captured)

    async def test_webhook_data_without_lock_id_is_not_captured(
        self, hass: HomeAssistant, entry: MockConfigEntry
    ):
        """Account-wide (non-lock-scoped) webhook payloads have nothing to key a buffer on."""
        capture = LockTrafficCapture()
        handler = WebhookHandler(hass, entry, capture)

        request = _request(MultiDict({"records": json.dumps([WEBHOOK_LOCK_10AM_UTC])}))
        await handler.handle_webhook(hass, "wh-id", request)
        await hass.async_block_till_done()

        assert capture.diagnostics_for(7252408)["records"] == []


class TestSetup:
    async def test_registers_immediately_when_hass_running(
        self, hass: HomeAssistant, handler: WebhookHandler
    ):
        assert hass.state is CoreState.running

        with patch.object(
            handler, "register_webhook", new_callable=AsyncMock
        ) as mock_register:
            await handler.setup()

        mock_register.assert_awaited_once_with()

    async def test_waits_for_started_event_when_not_running(
        self, hass: HomeAssistant, handler: WebhookHandler
    ):
        hass.set_state(CoreState.not_running)

        with patch.object(
            handler, "register_webhook", new_callable=AsyncMock
        ) as mock_register:
            await handler.setup()
            mock_register.assert_not_called()

            hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
            await hass.async_block_till_done()

        mock_register.assert_awaited_once_with(ANY)

    async def test_started_event_failure_creates_repair_issue(
        self, hass: HomeAssistant, handler: WebhookHandler
    ):
        """The deferred startup path degrades to polling like the inline path."""
        hass.set_state(CoreState.not_running)

        with (
            patch.object(
                handler,
                "register_webhook",
                new_callable=AsyncMock,
                side_effect=ValueError("registration failed"),
            ),
            patch(
                "homeassistant.helpers.issue_registry.async_create_issue"
            ) as mock_issue,
        ):
            await handler.setup()
            hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
            await hass.async_block_till_done()

        mock_issue.assert_called_once_with(
            hass,
            DOMAIN,
            "webhook_registration_failed_client-id",
            is_fixable=False,
            severity=ANY,
            translation_key="webhook_registration_failed",
        )


class TestRegisterWebhook:
    async def test_does_not_log_the_webhook_url(
        self, hass: HomeAssistant, handler: WebhookHandler, caplog
    ):
        """The URL is what lets anyone post events, so it stays out of the log."""
        caplog.set_level(logging.INFO, logger="custom_components.ttlock.webhook")
        url = "https://example.invalid/api/webhook/secret-webhook-id"

        with patch.object(handler, "get_url", new_callable=AsyncMock, return_value=url):
            await handler.register_webhook()

        messages = [record.getMessage() for record in caplog.records]
        assert "Webhook registered" in messages
        assert not any("secret-webhook-id" in message for message in messages)

    async def test_refreshes_setup_issue_when_reacquired_url_changes(
        self,
        hass: HomeAssistant,
        handler: WebhookHandler,
        mock_cloud,
    ):
        """The repair must show the cloudhook selected on a later reload."""
        with (
            patch(
                "custom_components.ttlock.webhook.webhook.async_generate_url",
                return_value="https://local.example/fallback",
            ),
            patch(
                "homeassistant.helpers.issue_registry.async_create_issue"
            ) as mock_issue,
        ):
            await handler.register_webhook()

            mock_cloud.async_active_subscription.return_value = True
            mock_cloud.async_get_or_create_cloudhook.return_value = (
                "https://hooks.nabucasa.com/current"
            )
            await handler.register_webhook()

        assert mock_issue.call_count == 2
        assert (
            mock_issue.call_args.kwargs["translation_placeholders"]["webhook_url"]
            == "https://hooks.nabucasa.com/current"
        )


class TestGetUrl:
    async def test_replaces_stored_fallback_when_cloudhook_becomes_available(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        mock_cloud,
    ):
        """A transient cloud failure must not make its local fallback permanent."""
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_WEBHOOK_URL: "https://local.example/hook"}
        )
        mock_cloud.async_active_subscription.return_value = True
        mock_cloud.async_get_or_create_cloudhook.return_value = (
            "https://hooks.nabucasa.com/current"
        )

        url = await WebhookHandler(hass, entry).get_url()

        assert url == "https://hooks.nabucasa.com/current"
        mock_cloud.async_get_or_create_cloudhook.assert_awaited_once_with(
            hass, entry.data[CONF_WEBHOOK_ID]
        )


class TestTryGenerateCloudhook:
    async def test_returns_none_without_active_subscription(
        self, handler: WebhookHandler, mock_cloud
    ):
        mock_cloud.async_active_subscription.return_value = False

        assert await handler.try_generate_cloudhook() is None
        mock_cloud.async_get_or_create_cloudhook.assert_not_called()

    async def test_returns_cloudhook_url_with_active_subscription(
        self, handler: WebhookHandler, mock_cloud
    ):
        mock_cloud.async_active_subscription.return_value = True
        mock_cloud.async_get_or_create_cloudhook.return_value = (
            "https://hooks.nabucasa.com/abc"
        )

        assert (
            await handler.try_generate_cloudhook() == "https://hooks.nabucasa.com/abc"
        )
        mock_cloud.async_get_or_create_cloudhook.assert_awaited_once_with(
            handler.hass, handler.entry.data[CONF_WEBHOOK_ID]
        )

    async def test_already_registered_cloudhook_is_not_fatal(
        self, handler: WebhookHandler, mock_cloud
    ):
        """Regression test for #313: a cloudhook already existing for this
        webhook_id must not raise past try_generate_cloudhook - that's what
        the old async_create_cloudhook call did, and it failed entry setup.
        """
        mock_cloud.async_active_subscription.return_value = True
        mock_cloud.async_get_or_create_cloudhook.return_value = (
            "https://hooks.nabucasa.com/existing"
        )

        assert (
            await handler.try_generate_cloudhook()
            == "https://hooks.nabucasa.com/existing"
        )

    async def test_cloud_not_available_degrades_to_none(
        self, handler: WebhookHandler, mock_cloud
    ):
        mock_cloud.async_active_subscription.return_value = True
        mock_cloud.async_get_or_create_cloudhook.side_effect = (
            mock_cloud.CloudNotConnected()
        )

        assert await handler.try_generate_cloudhook() is None


class TestResolveSetupIssue:
    async def test_marks_status_and_resolves_issue(
        self, hass: HomeAssistant, handler: WebhookHandler, entry: MockConfigEntry
    ):
        assert CONF_WEBHOOK_STATUS not in entry.data

        with patch(
            "homeassistant.helpers.issue_registry.async_delete_issue"
        ) as mock_delete:
            handler.async_resolve_setup_issue()

        assert entry.data[CONF_WEBHOOK_STATUS] is True
        mock_delete.assert_called_once_with(hass, DOMAIN, "webhook_setup_client-id")


class TestResolveGroupWebhookId:
    """Reconciling config entries that share one client_id's webhook."""

    async def test_mints_new_id_when_group_has_none(
        self, hass: HomeAssistant, credential: None
    ):
        entry = _mocked_entry(hass)
        handler = WebhookHandler(hass, entry, client_id="client-id")

        webhook_id, confirmed = await handler._resolve_group_webhook_id()

        assert webhook_id
        assert confirmed is False
        assert entry.data[CONF_WEBHOOK_ID] == webhook_id

    async def test_single_existing_value_has_no_ambiguity(
        self, hass: HomeAssistant, credential: None
    ):
        entry_a = _mocked_entry(hass, **{CONF_WEBHOOK_ID: "wh-a"})
        entry_b = _mocked_entry(hass)
        handler = WebhookHandler(hass, entry_a, client_id="client-id")

        with patch(
            "homeassistant.helpers.issue_registry.async_create_issue"
        ) as mock_issue:
            webhook_id, confirmed = await handler._resolve_group_webhook_id()

        assert webhook_id == "wh-a"
        assert confirmed is False
        assert entry_b.data[CONF_WEBHOOK_ID] == "wh-a"
        mock_issue.assert_not_called()

    async def test_confirmed_entry_wins_when_values_diverge(
        self, hass: HomeAssistant, credential: None
    ):
        entry_a = _mocked_entry(
            hass, **{CONF_WEBHOOK_ID: "wh-a", CONF_WEBHOOK_STATUS: True}
        )
        entry_b = _mocked_entry(hass, **{CONF_WEBHOOK_ID: "wh-b"})
        handler = WebhookHandler(hass, entry_a, client_id="client-id")

        with patch(
            "homeassistant.helpers.issue_registry.async_create_issue"
        ) as mock_issue:
            webhook_id, confirmed = await handler._resolve_group_webhook_id()

        assert webhook_id == "wh-a"
        assert confirmed is True
        assert entry_b.data[CONF_WEBHOOK_ID] == "wh-a"
        assert entry_b.data[CONF_WEBHOOK_STATUS] is True
        mock_issue.assert_not_called()

    async def test_multiple_entries_confirming_the_same_value_has_no_ambiguity(
        self, hass: HomeAssistant, credential: None
    ):
        """Two confirmed entries that already agree aren't "ambiguous" just
        because more than one of them is confirmed.
        """
        entry_a = _mocked_entry(
            hass, **{CONF_WEBHOOK_ID: "wh-a", CONF_WEBHOOK_STATUS: True}
        )
        entry_b = _mocked_entry(
            hass, **{CONF_WEBHOOK_ID: "wh-a", CONF_WEBHOOK_STATUS: True}
        )
        entry_c = _mocked_entry(hass, **{CONF_WEBHOOK_ID: "wh-c"})
        handler = WebhookHandler(hass, entry_a, client_id="client-id")

        with patch(
            "homeassistant.helpers.issue_registry.async_create_issue"
        ) as mock_issue:
            webhook_id, confirmed = await handler._resolve_group_webhook_id()

        assert webhook_id == "wh-a"
        assert confirmed is True
        assert entry_b.data[CONF_WEBHOOK_ID] == "wh-a"
        assert entry_c.data[CONF_WEBHOOK_ID] == "wh-a"
        assert entry_c.data[CONF_WEBHOOK_STATUS] is True
        mock_issue.assert_not_called()

    async def test_ambiguous_values_fall_back_to_entry_order_and_raise_repair_issue(
        self, hass: HomeAssistant, credential: None
    ):
        entry_a = _mocked_entry(hass, **{CONF_WEBHOOK_ID: "wh-a"})
        entry_b = _mocked_entry(hass, **{CONF_WEBHOOK_ID: "wh-b"})
        handler = WebhookHandler(hass, entry_a, client_id="client-id")

        with patch(
            "homeassistant.helpers.issue_registry.async_create_issue"
        ) as mock_issue:
            webhook_id, confirmed = await handler._resolve_group_webhook_id()

        assert webhook_id == "wh-a"
        assert confirmed is False
        assert entry_b.data[CONF_WEBHOOK_ID] == "wh-a"
        mock_issue.assert_called_once()
        assert (
            mock_issue.call_args.args[2] == "webhook_consolidation_ambiguous_client-id"
        )
        # The current webhook URL is embedded directly in the issue - it
        # can't just point at the "TTLock Setup" notification, since that
        # gets dismissed the moment traffic arrives while the repair issue
        # stays open regardless.
        placeholders = mock_issue.call_args.kwargs["translation_placeholders"]
        assert "wh-a" in placeholders["webhook_url"]

    async def test_ambiguous_guess_matching_a_conflicting_confirmed_id_is_not_confirmed(
        self, hass: HomeAssistant, credential: None
    ):
        """A guess isn't "confirmed" just because it happens to equal one of
        several conflicting previously-confirmed ids - by definition we
        can't trust it, and marking it confirmed would suppress the setup
        notification carrying the guessed URL.
        """
        entry_a = _mocked_entry(
            hass, **{CONF_WEBHOOK_ID: "wh-a", CONF_WEBHOOK_STATUS: True}
        )
        _mocked_entry(hass, **{CONF_WEBHOOK_ID: "wh-b", CONF_WEBHOOK_STATUS: True})
        handler = WebhookHandler(hass, entry_a, client_id="client-id")

        with patch("homeassistant.helpers.issue_registry.async_create_issue"):
            webhook_id, confirmed = await handler._resolve_group_webhook_id()

        # "wh-a" (entry_a's own id) wins the entry-order fallback and is
        # also, coincidentally, one of the two conflicting confirmed ids -
        # that coincidence must not be read as "the group is confirmed".
        assert webhook_id == "wh-a"
        assert confirmed is False
