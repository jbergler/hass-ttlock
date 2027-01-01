"""Config flow for TTLock."""

from collections.abc import Mapping
import logging
import secrets
from typing import Any

import probatio as vol

from homeassistant.components import webhook
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigEntry,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, CONF_WEBHOOK_ID
from homeassistant.core import callback
from homeassistant.exceptions import (
    ImplementationUnavailableError,
    UnknownImplementationError,
)
from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .api import ErrcodeKind, classify_errcode
from .const import (
    CONF_BLUETOOTH_ENABLED,
    CONF_EVENT_MAX_AGE,
    CONF_POLL_INTERVAL,
    CONF_REGION,
    CONF_SLOW_POLL_INTERVAL,
    CONF_UID,
    CONF_WEBHOOK_URL,
    DEFAULT_BLUETOOTH_ENABLED,
    DEFAULT_EVENT_MAX_AGE_MINUTES,
    DEFAULT_POLL_INTERVAL_MINUTES,
    DEFAULT_REGION,
    DEFAULT_SLOW_POLL_INTERVAL_HOURS,
    DOMAIN,
    REGIONS,
)


class TTLockAuthFlowHandler(
    config_entry_oauth2_flow.AbstractOAuth2FlowHandler, domain=DOMAIN
):
    """Config flow to handle TTLock OAuth2 authentication."""

    DOMAIN = DOMAIN
    _region: str = DEFAULT_REGION

    @property
    def logger(self) -> logging.Logger:
        """Return logger."""
        return logging.getLogger(__name__)

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Re-authenticate an entry after TTLock rejected its token.

        Keep the entry's developer application and region: the webhook group
        is keyed by the credential's client_id (see webhook.py), and the
        region is baked into the entry's stored token host.
        """
        entry = self._get_reauth_entry()
        try:
            self.flow_impl = (
                await config_entry_oauth2_flow.async_get_config_entry_implementation(
                    self.hass, entry
                )
            )
        except UnknownImplementationError:
            return self.async_abort(reason="missing_configuration")
        except ImplementationUnavailableError:
            return self.async_abort(reason="oauth_implementation_unavailable")
        self._region = entry.data.get(CONF_REGION, DEFAULT_REGION)
        return await self.async_step_auth()

    async def async_step_auth(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select a region and authenticate against that region's cloud."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._region = user_input.get(CONF_REGION, self._region)
            # TTLock runs separate per-region clouds; point the OAuth token
            # request at the chosen region before logging in. The runtime
            # implementation is rebuilt from entry.data[CONF_REGION] on setup
            # (see application_credentials.async_get_auth_implementation), so
            # this flow-time mutation only needs to hold for login() here.
            self.flow_impl.token_url = REGIONS[self._region]["token_url"]  # ty: ignore[unresolved-attribute] - flow_impl is a TTLockAuthImplementation
            session = await self.flow_impl.login(  # ty: ignore[unresolved-attribute] - flow_impl is a TTLockAuthImplementation
                user_input[CONF_USERNAME], user_input[CONF_PASSWORD]
            )
            kind = classify_errcode(session)
            if kind is not ErrcodeKind.OK or not session.get("access_token"):
                errors["base"] = session.get("errmsg") or "login_rejected"
            elif self.source == SOURCE_REAUTH and not self._same_account(session):
                errors["base"] = "wrong_account"
            else:
                self.external_data = session
                return await self.async_step_creation()

        schema: dict[Any, Any] = {}
        if self.source != SOURCE_REAUTH:
            schema[vol.Required(CONF_REGION, default=self._region)] = SelectSelector(
                SelectSelectorConfig(
                    options=list(REGIONS),
                    mode=SelectSelectorMode.DROPDOWN,
                    translation_key="region",
                )
            )
        schema[vol.Required(CONF_USERNAME)] = str
        schema[vol.Required(CONF_PASSWORD)] = str
        return self.async_show_form(
            step_id="auth",
            data_schema=vol.Schema(schema),
            errors=errors,
        )

    def _same_account(self, session: Mapping[str, Any]) -> bool:
        """Whether a login reply belongs to the entry's own TTLock account."""
        expected = _stored_account_uid(self._get_reauth_entry())
        return expected is None or session.get("uid") == expected

    async def async_oauth_create_entry(self, data: dict[str, Any]) -> ConfigFlowResult:
        """Resolve the webhook id then let the user copy the URL before creating.

        Entries sharing one client_id's developer application also share one
        webhook registration (see webhook.py), so if a sibling entry already
        exists under this flow's client_id, adopt its webhook_id up front -
        setup's _resolve_group_webhook_id would reconcile it anyway, and
        showing the canonical URL here means the user doesn't paste a
        soon-to-be-replaced guess into the TTLock console.

        Reauth only swaps the token and account uid: the webhook and developer
        application are already registered.
        """
        if self.source == SOURCE_REAUTH:
            entry = self._get_reauth_entry()
            updates: dict[str, Any] = {"token": data["token"]}
            if (uid := data["token"].get("uid")) is not None:
                updates[CONF_UID] = uid
            return self.async_update_reload_and_abort(entry, data_updates=updates)
        if (uid := data["token"].get("uid")) is not None:
            data[CONF_UID] = uid
        data[CONF_REGION] = self._region
        auth_impl = self.flow_impl.domain
        data[CONF_WEBHOOK_ID] = (
            _sibling_webhook_id(self.hass, auth_impl) or secrets.token_hex()
        )
        self._oauth_data = data
        return await self.async_step_webhook()

    async def async_step_webhook(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the webhook URL so the user can register it with TTLock.

        A second, persistent copy also lives in the options flow and in the
        webhook_setup repair that fires if traffic never arrives, so the user
        can come back to this URL after setup if they missed this step.
        """
        if user_input is not None:
            return await super().async_oauth_create_entry(self._oauth_data)
        return self.async_show_form(
            step_id="webhook",
            description_placeholders={
                "webhook_url": _safe_webhook_url(
                    self.hass, self._oauth_data[CONF_WEBHOOK_ID]
                ),
                "console_url": "https://open.ttlock.com/manager",
                "docs_url": "https://github.com/jbergler/hass-ttlock?tab=readme-ov-file#creating-an-oauth-app",
            },
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Get the options flow for polling cadence, Bluetooth and events."""
        return TTLockOptionsFlow()


class TTLockOptionsFlow(OptionsFlow):
    """Let users tune how the integration reaches and reports on their locks.

    Four knobs, all global to the account entry: the fast poll interval
    that re-verifies lock state, the slow interval that governs how often
    detail/passage/gateway data is re-fetched (see coordinator.py), whether
    locks may be read over Bluetooth at all, and how old lock activity may be
    before it no longer fires an event (see event.py). Polling defaults are
    gentle because webhooks carry real-time changes; users whose webhooks are
    unreliable can dial the fast interval back down. Changing any of them
    reloads the entry so new coordinators and entities pick the values up.
    """

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage the polling, Bluetooth and event options."""
        if user_input is not None:
            return self.async_create_entry(data=user_input)

        options = self.config_entry.options
        webhook_id = self.config_entry.data.get(CONF_WEBHOOK_ID)
        webhook_url = self.config_entry.data.get(CONF_WEBHOOK_URL) or (
            _safe_webhook_url(self.hass, webhook_id) if webhook_id else ""
        )
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_POLL_INTERVAL,
                        default=options.get(
                            CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL_MINUTES
                        ),
                    ): vol.All(
                        NumberSelector(
                            NumberSelectorConfig(
                                min=5,
                                max=1440,
                                step=1,
                                unit_of_measurement="minutes",
                                mode=NumberSelectorMode.BOX,
                            )
                        ),
                        # NumberSelector yields floats; keep stored options as
                        # ints so the reload guard's snapshot compares cleanly.
                        vol.Coerce(int),
                    ),
                    vol.Required(
                        CONF_SLOW_POLL_INTERVAL,
                        default=options.get(
                            CONF_SLOW_POLL_INTERVAL, DEFAULT_SLOW_POLL_INTERVAL_HOURS
                        ),
                    ): vol.All(
                        NumberSelector(
                            NumberSelectorConfig(
                                min=1,
                                max=168,
                                step=1,
                                unit_of_measurement="hours",
                                mode=NumberSelectorMode.BOX,
                            )
                        ),
                        vol.Coerce(int),
                    ),
                    vol.Required(
                        CONF_BLUETOOTH_ENABLED,
                        default=options.get(
                            CONF_BLUETOOTH_ENABLED, DEFAULT_BLUETOOTH_ENABLED
                        ),
                    ): BooleanSelector(),
                    vol.Required(
                        CONF_EVENT_MAX_AGE,
                        default=options.get(
                            CONF_EVENT_MAX_AGE, DEFAULT_EVENT_MAX_AGE_MINUTES
                        ),
                    ): vol.All(
                        NumberSelector(
                            NumberSelectorConfig(
                                min=0,
                                max=43200,
                                step=1,
                                unit_of_measurement="minutes",
                                mode=NumberSelectorMode.BOX,
                            )
                        ),
                        vol.Coerce(int),
                    ),
                }
            ),
            description_placeholders={"webhook_url": webhook_url},
        )


def _stored_account_uid(entry: ConfigEntry) -> Any | None:
    """Return the TTLock account uid stored for an entry, if any.

    Entries created before CONF_UID existed carry the uid only inside the
    stored token from the password grant.
    """
    uid = entry.data.get(CONF_UID)
    if uid is not None:
        return uid
    return entry.data.get("token", {}).get("uid")


def _sibling_webhook_id(hass, auth_implementation: str) -> str | None:
    """Return the webhook_id another entry under this credential already uses.

    Keyed off the credential's auth_implementation domain, which is the same
    for every entry authorised against one TTLock developer application - no
    need to rebuild the OAuth implementation to compare client_ids.
    """
    return next(
        (
            webhook_id
            for entry in hass.config_entries.async_entries(DOMAIN)
            if entry.data.get("auth_implementation") == auth_implementation
            and (webhook_id := entry.data.get(CONF_WEBHOOK_ID))
        ),
        None,
    )


def _safe_webhook_url(hass, webhook_id: str) -> str:
    """Best-effort webhook URL - empty if HA has no base URL configured yet."""
    from homeassistant.helpers.network import (  # noqa: PLC0415
        NoURLAvailableError,
    )

    try:
        return webhook.async_generate_url(hass, webhook_id)
    except NoURLAvailableError:
        return ""
