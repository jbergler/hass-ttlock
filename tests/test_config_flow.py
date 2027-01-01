"""Test the TTLock config flow region selection."""

from unittest.mock import patch

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ttlock.api import TTLockAuthImplementation
from custom_components.ttlock.const import (
    CONF_BLUETOOTH_ENABLED,
    CONF_POLL_INTERVAL,
    CONF_REGION,
    CONF_SLOW_POLL_INTERVAL,
    CONF_WEBHOOK_URL,
    DOMAIN,
)
from homeassistant import config_entries
from homeassistant.components.application_credentials import (
    ClientCredential,
    async_import_client_credential,
)
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, CONF_WEBHOOK_ID
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ImplementationUnavailableError
from homeassistant.helpers.network import NoURLAvailableError
from homeassistant.setup import async_setup_component

TOKEN = {
    "access_token": "access",
    "refresh_token": "refresh",
    "expires_in": 7776000,
    "token_type": "Bearer",
    "scope": "",
}


@pytest.mark.parametrize(
    ("region", "token_url"),
    [
        ("eu", "https://euapi.ttlock.com/oauth2/token"),
        ("cn", "https://cnapi.ttlock.com/oauth2/token"),
    ],
)
async def test_flow_persists_region_and_targets_its_token_url(
    hass: HomeAssistant, region: str, token_url: str
):
    """Selecting a region persists it and points login at that region's cloud."""
    assert await async_setup_component(hass, "application_credentials", {})
    await async_import_client_credential(
        hass, DOMAIN, ClientCredential("client-id", "client-secret"), "mocked"
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    if result["step_id"] == "pick_implementation":
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"implementation": "mocked"}
        )
    assert result["step_id"] == "auth"
    captured: dict[str, str] = {}

    async def fake_token_request(self: TTLockAuthImplementation, data: dict) -> dict:
        captured["token_url"] = self.token_url
        return dict(TOKEN)

    with (
        patch.object(TTLockAuthImplementation, "_token_request", fake_token_request),
        patch("custom_components.ttlock.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_REGION: region,
                CONF_USERNAME: "user",
                CONF_PASSWORD: "pass",
            },
        )

        # New webhook step - shows the URL so the user can register it
        # in the TTLock console, then submits to actually create the entry.
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "webhook"
        placeholders = result.get("description_placeholders") or {}
        assert placeholders["webhook_url"]

        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_REGION] == region
    assert result["data"][CONF_WEBHOOK_ID]
    assert captured["token_url"] == token_url


async def test_options_flow_saves_polling_cadence(hass: HomeAssistant):
    """The options flow persists the fast/slow polling intervals."""
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_POLL_INTERVAL: 45,
            CONF_SLOW_POLL_INTERVAL: 12,
            CONF_BLUETOOTH_ENABLED: True,
        },
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    # coerced to int (NumberSelector yields floats) so the reload guard's
    # snapshot comparison stays clean
    assert entry.options[CONF_POLL_INTERVAL] == 45
    assert isinstance(entry.options[CONF_POLL_INTERVAL], int)
    assert entry.options[CONF_SLOW_POLL_INTERVAL] == 12
    assert isinstance(entry.options[CONF_SLOW_POLL_INTERVAL], int)
    assert entry.options[CONF_BLUETOOTH_ENABLED] is True


async def test_options_flow_can_disable_bluetooth(hass: HomeAssistant):
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_POLL_INTERVAL: 30,
            CONF_SLOW_POLL_INTERVAL: 6,
            CONF_BLUETOOTH_ENABLED: False,
        },
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_BLUETOOTH_ENABLED] is False


async def test_options_flow_shows_webhook_url(hass: HomeAssistant):
    """The webhook URL is shown in the options flow so the user can see it later."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_WEBHOOK_ID: "wh-123",
            CONF_WEBHOOK_URL: "https://example.com/api/webhook/wh-123",
        },
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] is FlowResultType.FORM
    placeholders = result.get("description_placeholders") or {}
    assert placeholders["webhook_url"] == "https://example.com/api/webhook/wh-123"


async def test_config_flow_adopts_sibling_webhook_id(hass: HomeAssistant):
    """Second account under the same client_id reuses the existing webhook_id."""
    assert await async_setup_component(hass, "application_credentials", {})
    await async_import_client_credential(
        hass, DOMAIN, ClientCredential("client-id", "client-secret"), "mocked"
    )

    existing = MockConfigEntry(
        domain=DOMAIN,
        data={"auth_implementation": "mocked", CONF_WEBHOOK_ID: "shared-wh"},
    )
    existing.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    if result["step_id"] == "pick_implementation":
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"implementation": "mocked"}
        )

    async def fake_token_request(self: TTLockAuthImplementation, data: dict) -> dict:
        return dict(TOKEN)

    with (
        patch.object(TTLockAuthImplementation, "_token_request", fake_token_request),
        patch("custom_components.ttlock.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_REGION: "eu", CONF_USERNAME: "user2", CONF_PASSWORD: "pass"},
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_WEBHOOK_ID] == "shared-wh"


async def test_options_flow_shows_empty_url_when_ha_has_no_base_url(
    hass: HomeAssistant,
):
    """A stored webhook_id with no CONF_WEBHOOK_URL still renders the form."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_WEBHOOK_ID: "wh-only"},
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.ttlock.config_flow.webhook.async_generate_url",
        side_effect=NoURLAvailableError,
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)

    placeholders = result.get("description_placeholders") or {}
    assert placeholders["webhook_url"] == ""


async def test_config_flow_ignores_other_integrations_webhook_ids(
    hass: HomeAssistant,
):
    """A sibling under a different credential does not get its webhook_id adopted."""
    assert await async_setup_component(hass, "application_credentials", {})
    await async_import_client_credential(
        hass, DOMAIN, ClientCredential("client-id", "client-secret"), "mocked"
    )

    unrelated = MockConfigEntry(
        domain=DOMAIN,
        data={"auth_implementation": "other-cred", CONF_WEBHOOK_ID: "other-wh"},
    )
    unrelated.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    if result["step_id"] == "pick_implementation":
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"implementation": "mocked"}
        )

    async def fake_token_request(self: TTLockAuthImplementation, data: dict) -> dict:
        return dict(TOKEN)

    with (
        patch.object(TTLockAuthImplementation, "_token_request", fake_token_request),
        patch("custom_components.ttlock.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_REGION: "eu", CONF_USERNAME: "user", CONF_PASSWORD: "pass"},
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_WEBHOOK_ID] != "other-wh"


async def _reauth_to_auth_form(
    hass: HomeAssistant, token: dict
) -> tuple[MockConfigEntry, str]:
    """A cn-region entry with a dead token, its reauth flow at the login form."""
    assert await async_setup_component(hass, "application_credentials", {})
    await async_import_client_credential(
        hass, DOMAIN, ClientCredential("client-id", "client-secret"), "mocked"
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "auth_implementation": "mocked",
            "token": token,
            CONF_REGION: "cn",
            CONF_WEBHOOK_ID: "wh-keep",
        },
    )
    entry.add_to_hass(hass)

    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "auth"
    # Region is tied to the entry's developer application - not the user's to change.
    schema = result["data_schema"]
    assert schema is not None
    assert CONF_REGION not in schema.schema
    return entry, result["flow_id"]


@pytest.mark.parametrize("stored_uid", [1234, None], ids=["uid", "no_uid"])
async def test_reauth_replaces_only_the_token(
    hass: HomeAssistant, stored_uid: int | None
):
    """Reauth logs in against the entry's region and keeps its webhook."""
    dead_token = {**TOKEN, "access_token": "dead"}
    if stored_uid is not None:
        dead_token["uid"] = stored_uid
    entry, flow_id = await _reauth_to_auth_form(hass, dead_token)
    captured: dict[str, str] = {}

    async def fake_token_request(self: TTLockAuthImplementation, data: dict) -> dict:
        captured["token_url"] = self.token_url
        return {**TOKEN, "uid": 1234}

    with (
        patch.object(TTLockAuthImplementation, "_token_request", fake_token_request),
        patch("custom_components.ttlock.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_USERNAME: "user", CONF_PASSWORD: "pass"}
        )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert captured["token_url"] == "https://cnapi.ttlock.com/oauth2/token"
    assert entry.data["token"]["access_token"] == "access"
    assert entry.data[CONF_WEBHOOK_ID] == "wh-keep"
    assert entry.data[CONF_REGION] == "cn"


async def test_reauth_rejects_a_different_account(hass: HomeAssistant):
    """Logging in as another TTLock account would swap every lock on the entry."""
    entry, flow_id = await _reauth_to_auth_form(
        hass, {**TOKEN, "access_token": "dead", "uid": 1234}
    )

    async def fake_token_request(self: TTLockAuthImplementation, data: dict) -> dict:
        return {**TOKEN, "uid": 9999}

    with patch.object(TTLockAuthImplementation, "_token_request", fake_token_request):
        result = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_USERNAME: "someone-else", CONF_PASSWORD: "pass"}
        )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_account"
    assert entry.data["token"]["access_token"] == "dead"


async def test_reauth_wrong_password_shows_the_login_form_again(hass: HomeAssistant):
    """A rejected login keeps the user on the reauth form with TTLock's reason."""
    entry, flow_id = await _reauth_to_auth_form(hass, {**TOKEN, "access_token": "dead"})

    async def fake_token_request(self: TTLockAuthImplementation, data: dict) -> dict:
        return {"errcode": 10007, "errmsg": "invalid account or invalid password"}

    with patch.object(TTLockAuthImplementation, "_token_request", fake_token_request):
        result = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_USERNAME: "user", CONF_PASSWORD: "wrong"}
        )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "auth"
    assert result["errors"] == {"base": "invalid account or invalid password"}
    assert entry.data["token"]["access_token"] == "dead"


async def test_reauth_aborts_when_the_credential_is_gone(hass: HomeAssistant):
    """Without the entry's developer application there is nothing to log in against."""
    assert await async_setup_component(hass, "application_credentials", {})
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"auth_implementation": "deleted", "token": TOKEN},
    )
    entry.add_to_hass(hass)

    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "missing_configuration"


async def test_reauth_aborts_when_the_provider_is_unavailable(
    hass: HomeAssistant,
):
    """A provider outage aborts reauth instead of crashing the flow."""
    assert await async_setup_component(hass, "application_credentials", {})
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"auth_implementation": "mocked", "token": TOKEN},
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.ttlock.config_flow."
        "config_entry_oauth2_flow.async_get_config_entry_implementation",
        side_effect=ImplementationUnavailableError(),
    ):
        result = await entry.start_reauth_flow(hass)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "oauth_implementation_unavailable"
