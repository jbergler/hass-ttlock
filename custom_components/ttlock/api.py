"""API for TTLock bound to Home Assistant OAuth.

This integration talks to TTLock's cloud API, not the locks directly — locks
connect via a TTLock gateway or WiFi, and the gateway/lock relays commands
from TTLock's cloud. Full API docs: docs/ttlock-cloud-api/ (mirrored from
https://euopen.ttlock.com/document). TTLock runs separate per-region clouds
(EU/International euapi.ttlock.com, China cnapi.ttlock.com); the region is
chosen in the config flow and selects TTLockApi's base host (const.REGIONS,
keyed off entry.data[CONF_REGION], defaulting to EU).

Auth is OAuth2, wired up through HA's application_credentials component
(application_credentials.py, config_flow.py), but TTLock's OAuth2 is
non-standard: the initial grant is username + MD5-hashed password
(TTLockAuthImplementation.login), not an authorization-code redirect. Token
endpoint: <host>/oauth2/token, region-specific (const.REGIONS[...]["token_url"],
built in application_credentials.async_get_auth_implementation). Docs:
docs/ttlock-cloud-api/oauth2/getAccessToken.md (mirrored from
https://euopen.ttlock.com/document/doc?urlName=cloud%2Foauth2%2FgetAccessTokenEn.html)

Every request additionally carries clientId, accessToken, and a date (ms
timestamp) as query/form params — this is TTLock's own scheme layered on top
of the OAuth token, handled by TTLockApi._add_auth. Requests go through
TTLockApi.get/.post, which centralize this plus response parsing: TTLock
returns HTTP 200 with an errcode/errmsg pair even on failure, so
_parse_resp checks errcode and raises RequestFailed (AuthFailed for
credential errcodes, which starts reauth) — an HTTP-level success does not
mean the call succeeded. The token endpoint does the same, so
TTLockAuthImplementation checks a refresh reply before Home Assistant
stores it.
"""

import asyncio
from collections.abc import Mapping
from enum import Enum
from hashlib import md5
from http import HTTPStatus
import json
import logging
from secrets import token_hex
import time
from typing import Any, cast
from urllib.parse import urljoin

from aiohttp import ClientResponse, ClientSession, RequestInfo
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from homeassistant.components.application_credentials import AuthImplementation
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    HomeAssistantError,
    OAuth2TokenRequestConnectionError,
    OAuth2TokenRequestReauthError,
    OAuth2TokenRequestTransientError,
)
from homeassistant.helpers import config_entry_oauth2_flow

from .capture import LockTrafficCapture, log_and_capture
from .const import DEFAULT_REGION, REGIONS, get_device_logger
from .models import (
    AccessLevel,
    AddPasscodeConfig,
    Card,
    Fingerprint,
    Gateway,
    GatewayLink,
    Lock,
    LockRecord,
    LockState,
    LockSummary,
    PassageModeConfig,
    Passcode,
    Sensor,
)

_LOGGER = logging.getLogger(__name__)

# Serializes gateway-relayed commands (lock/unlock, passcode add/modify/
# delete, passage mode, autolock, sound — type=2/changeType=2/addType=2/
# deleteType=2 params, "via gateway" comments). TTLock's gateway can't
# reliably handle concurrent commands; don't remove this to "parallelize"
# lock operations.
GW_LOCK = asyncio.Lock()


class RequestFailed(HomeAssistantError):
    """Exception when TTLock API returns an error.

    A HomeAssistantError so a failing service action surfaces as a normal
    action error and honours `continue_on_error` in scripts/automations
    (HA only lets that flag swallow HomeAssistantError).
    """

    def __init__(self, message: str, errcode: int | None = None) -> None:
        """Keep the API's errcode around so callers can classify the failure."""
        super().__init__(message)
        self.errcode = errcode


class AuthFailed(RequestFailed, ConfigEntryAuthFailed):
    """TTLock rejected the account's token or developer application credentials.

    The credential errcodes live in AUTH_ERRCODES. Also a ConfigEntryAuthFailed,
    so setup and DataUpdateCoordinator start Home Assistant's reauth flow
    instead of retrying something only a new login can fix.
    """


# TTLock errcodes (docs/ttlock-cloud-api/errorCode.md) meaning the account's
# login or the developer application's credentials are bad. Retrying does not
# fix them; re-authenticating does (see AuthFailed and _async_refresh_token).
AUTH_ERRCODES = frozenset({10000, 10001, 10003, 10004, 10007, 10011})

# Normal transient failures: API rate limit, clock skew right after boot, and
# internal server error. Every other non-zero errcode is a rejected request.
TRANSIENT_ERRCODES = frozenset({30006, 80000, 90000})


class ErrcodeKind(Enum):
    """How a TTLock reply's errcode classifies."""

    OK = "ok"
    AUTH = "auth"
    TRANSIENT = "transient"
    REJECTED = "rejected"


def classify_errcode(reply: Mapping[str, Any]) -> ErrcodeKind:
    """Classify a TTLock reply by its errcode/errmsg pair.

    TTLock returns HTTP 200 with an errcode body even on failure, so every
    reply has to be classified. A missing or zero errcode means success.
    """
    errcode = reply.get("errcode", 0)
    if errcode == 0:
        return ErrcodeKind.OK
    if errcode in AUTH_ERRCODES:
        return ErrcodeKind.AUTH
    if errcode in TRANSIENT_ERRCODES:
        return ErrcodeKind.TRANSIENT
    return ErrcodeKind.REJECTED


class TTLockAuthImplementation(
    AuthImplementation,
):
    """TTLock Local OAuth2 implementation."""

    async def login(self, username: str, password: str) -> dict:
        """Make a token request."""
        return await self._token_request(
            {
                "username": username,
                "password": md5(password.encode("utf-8")).hexdigest(),
            }
        )

    async def _async_refresh_token(self, token: dict) -> dict:
        """Refresh tokens, checking the reply before Home Assistant stores it.

        TTLock answers a rejected refresh with HTTP 200 and an errcode body,
        which the HTTP-level checks in _token_request never see. Merging that
        body would keep the dead access_token and expires_in, and Home
        Assistant would store it as valid for another full token lifetime
        (#391).
        """
        new_token = await self._token_request(
            {
                "grant_type": "refresh_token",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "refresh_token": token["refresh_token"],
            }
        )
        if (kind := classify_errcode(new_token)) is not ErrcodeKind.OK:
            # Fail closed: only known transient errcodes retry; a credential
            # rejection (or an errcode we do not know) needs a new login.
            error = (
                OAuth2TokenRequestTransientError
                if kind is ErrcodeKind.TRANSIENT
                else OAuth2TokenRequestReauthError
            )
            raise error(
                request_info=RequestInfo(
                    URL(self.token_url), "POST", CIMultiDictProxy(CIMultiDict())
                ),
                # RFC 6749 §5.2 maps a rejected token request to a 400; TTLock
                # answers with HTTP 200 and an errcode body instead.
                status=HTTPStatus.BAD_REQUEST,
                message=(
                    f"TTLock rejected the token refresh: "
                    f"errcode={new_token.get('errcode')}, "
                    f"errmsg={new_token.get('errmsg')}"
                ),
                domain=self.service_domain,
            )
        if not new_token.get("access_token"):
            raise OAuth2TokenRequestConnectionError(domain=self.service_domain)
        return {**token, **new_token}

    async def async_resolve_external_data(self, external_data: Any) -> dict:
        """Resolve the authorization code to tokens."""
        return dict(external_data)


class TTLockApi:
    """Provide TTLock authentication tied to an OAuth2 based config entry."""

    def __init__(
        self,
        websession: ClientSession,
        oauth_session: config_entry_oauth2_flow.OAuth2Session,
        capture: LockTrafficCapture | None = None,
        region: str = DEFAULT_REGION,
    ) -> None:
        """Initialize TTLock auth."""
        self._web_session = websession
        self._oauth_session = oauth_session
        self._capture = capture
        self._base = REGIONS[region]["api_base"]

    async def async_get_access_token(self) -> str:
        """Return a valid access token."""
        if not self._oauth_session.valid_token:
            await self._oauth_session.async_ensure_token_valid()

        return self._oauth_session.token["access_token"]

    async def _add_auth(self, **kwargs) -> dict:
        kwargs["clientId"] = self._oauth_session.implementation.client_id  # ty: ignore[unresolved-attribute] - implementation is a TTLockAuthImplementation
        kwargs["accessToken"] = await self.async_get_access_token()
        kwargs["date"] = str(round(time.time() * 1000))
        return kwargs

    def _logger_for(self, kwargs: Mapping[str, Any]) -> logging.Logger:
        """Return the lock-scoped logger for a request, or the shared logger.

        Requests carrying a `lockId` (almost everything except account-wide
        enumeration endpoints like lock/list) log through that lock's own
        child logger instead of the shared integration logger.
        """
        if (lock_id := kwargs.get("lockId")) is not None:
            return get_device_logger(lock_id)
        return _LOGGER

    def _debug(
        self, logger: logging.Logger, lock_id: int | None, msg: str, *args: Any
    ) -> None:
        """Emit a live debug log line and, for lock-scoped calls, always capture it too."""
        log_and_capture(self._capture, logger, lock_id, msg, *args)

    async def _parse_resp(
        self,
        resp: ClientResponse,
        log_id: str,
        logger: logging.Logger,
        lock_id: int | None,
    ) -> Mapping[str, Any]:
        if resp.status >= 400:
            body = await resp.text()
            self._debug(
                logger,
                lock_id,
                "[%s] Request failed: status=%s, body=%s",
                log_id,
                resp.status,
                body,
            )
        else:
            body = await resp.json()
            self._debug(
                logger,
                lock_id,
                "[%s] Received response: status=%s: body=%s",
                log_id,
                resp.status,
                body,
            )

        resp.raise_for_status()

        res = cast(dict, await resp.json())
        if (kind := classify_errcode(res)) is not ErrcodeKind.OK:
            self._debug(logger, lock_id, "[%s] API returned: %s", log_id, res)
            error = AuthFailed if kind is ErrcodeKind.AUTH else RequestFailed
            raise error(f"API returned: {res}", errcode=res["errcode"])

        return cast(dict, await resp.json())

    async def get(self, path: str, **kwargs: Any) -> Mapping[str, Any]:
        """Make GET request to the API with kwargs as query params."""
        log_id = token_hex(2)
        lock_id = kwargs.get("lockId")
        logger = self._logger_for(kwargs)

        url = urljoin(self._base, path)
        self._debug(
            logger,
            lock_id,
            "[%s] Sending request to %s with args=%s",
            log_id,
            url,
            kwargs,
        )
        resp = await self._web_session.get(
            url,
            params=await self._add_auth(**kwargs),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        return await self._parse_resp(resp, log_id, logger, lock_id)

    async def post(self, path: str, **kwargs: Any) -> Mapping[str, Any]:
        """Make GET request to the API with kwargs as query params."""
        log_id = token_hex(2)
        lock_id = kwargs.get("lockId")
        logger = self._logger_for(kwargs)

        url = urljoin(self._base, path)
        self._debug(
            logger,
            lock_id,
            "[%s] Sending request to %s with args=%s",
            log_id,
            url,
            kwargs,
        )
        resp = await self._web_session.post(
            url,
            params=await self._add_auth(),
            data=kwargs,
        )
        return await self._parse_resp(resp, log_id, logger, lock_id)

    async def get_locks(self) -> list[LockSummary]:
        """Enumerate every lock this account can touch.

        Sources from v3/key/list, which returns both owned (admin) and
        shared (common-ekey) records - v3/lock/list is owner-only. See
        models.AccessLevel for the classification. The server returns one
        ekey per lock per account, but we still dedup by lockId as a
        belt-and-suspenders.
        """
        summaries: dict[int, LockSummary] = {}
        page = 1
        while True:
            res = await self.post("key/list", pageNo=page, pageSize=1000)
            for record in res.get("list", []) or []:
                summary = LockSummary.model_validate(record)
                summaries.setdefault(summary.id, summary)
            if page >= res.get("pages", 1):
                break
            page += 1

        if _LOGGER.isEnabledFor(logging.INFO):
            by_level = dict.fromkeys(AccessLevel, 0)
            for summary in summaries.values():
                by_level[summary.access_level] += 1
            _LOGGER.info(
                "Discovered %d lock(s): owner=%d authorized=%d member=%d",
                len(summaries),
                by_level[AccessLevel.OWNER],
                by_level[AccessLevel.AUTHORIZED],
                by_level[AccessLevel.MEMBER],
            )
        return list(summaries.values())

    async def get_gateways(self) -> list[Gateway]:
        """Enumerate all gateways in the account."""
        res = await self.get("gateway/list", pageNo=1, pageSize=1000)
        return [Gateway.model_validate(gateway) for gateway in res["list"]]

    async def get_gateways_for_lock(self, lock_id: int) -> list[GatewayLink]:
        """List gateways currently in range of a lock, best signal first."""
        res = await self.get("gateway/listByLock", lockId=lock_id)
        return sorted(
            (GatewayLink.model_validate(gateway) for gateway in res["list"]),
            key=lambda gateway: gateway.rssi,
            reverse=True,
        )

    async def get_lock(self, lock_id: int) -> Lock:
        """Get a lock by ID."""
        res = await self.get("lock/detail", lockId=lock_id)
        return Lock.model_validate(res)

    async def get_sensor(self, lock_id: int) -> Sensor | None:
        """Get the Sensor."""

        try:
            res = await self.get("doorSensor/query", lockId=lock_id)
            return Sensor.model_validate(res)
        except AuthFailed:
            raise
        except RequestFailed:
            # Janky but the API doesn't return different errors if the sensor is missing or there's some other problem
            return None

    async def get_lock_state(self, lock_id: int) -> LockState:
        """Get the state of a lock."""
        async with GW_LOCK:
            res = await self.get("lock/queryOpenState", lockId=lock_id)
        return LockState.model_validate(res)

    async def get_lock_passage_mode_config(self, lock_id: int) -> PassageModeConfig:
        """Get the passage mode configuration of a lock."""
        res = await self.get("lock/getPassageModeConfig", lockId=lock_id)
        return PassageModeConfig.model_validate(res)

    async def lock(self, lock_id: int) -> bool:
        """Try to lock the lock."""
        async with GW_LOCK:
            res = await self.get("lock/lock", lockId=lock_id)

        if "errcode" in res and res["errcode"] != 0:
            _LOGGER.error("Failed to lock %s: %s", lock_id, res["errmsg"])
            return False

        return True

    async def unlock(self, lock_id: int) -> bool:
        """Try to unlock the lock."""
        async with GW_LOCK:
            res = await self.get("lock/unlock", lockId=lock_id)

        if "errcode" in res and res["errcode"] != 0:
            _LOGGER.error("Failed to unlock %s: %s", lock_id, res["errmsg"])
            return False

        return True

    async def set_passage_mode(self, lock_id: int, config: PassageModeConfig) -> bool:
        """Configure passage mode."""

        async with GW_LOCK:
            res = await self.post(
                "lock/configPassageMode",
                lockId=lock_id,
                type=2,  # via gateway
                passageMode=1 if config.enabled else 2,
                autoUnlock=1 if config.auto_unlock else 2,
                isAllDay=1 if config.all_day else 2,
                startDate=config.start_minute,
                endDate=config.end_minute,
                weekDays=json.dumps(config.week_days),
            )

        if "errcode" in res and res["errcode"] != 0:
            _LOGGER.error("Failed to unlock %s: %s", lock_id, res["errmsg"])
            return False

        return True

    async def add_passcode(self, lock_id: int, config: AddPasscodeConfig) -> bool:
        """Add new passcode."""

        async with GW_LOCK:
            params: dict[str, Any] = {
                "lockId": lock_id,
                "addType": 2,  # via gateway
                "keyboardPwd": config.passcode,
                "keyboardPwdName": config.passcode_name,
            }

            # Only include dates and set type to temporary if dates are provided
            if config.start_minute is not None or config.end_minute is not None:
                params["keyboardPwdType"] = 3  # temporary passcode
                if config.start_minute is not None:
                    params["startDate"] = config.start_minute
                if config.end_minute is not None:
                    params["endDate"] = config.end_minute
            else:
                params["keyboardPwdType"] = 2  # permanent passcode

            res = await self.post("keyboardPwd/add", **params)

        if "errcode" in res and res["errcode"] != 0:
            _LOGGER.error(
                "Failed to create passcode for %s: %s", lock_id, res["errmsg"]
            )
            return False

        return True

    async def modify_passcode(
        self, lock_id: int, passcode_id: int, config: AddPasscodeConfig
    ) -> bool:
        """Modify an existing passcode."""

        async with GW_LOCK:
            params: dict[str, Any] = {
                "lockId": lock_id,
                "changeType": 2,  # via gateway
                "keyboardPwdId": passcode_id,
            }

            # Only include fields being changed (None values are omitted per API spec)
            if config.passcode is not None:
                params["newKeyboardPwd"] = config.passcode
            if config.passcode_name is not None:
                params["keyboardPwdName"] = config.passcode_name
            if config.start_minute is not None:
                params["startDate"] = config.start_minute
            if config.end_minute is not None:
                params["endDate"] = config.end_minute

            res = await self.post("keyboardPwd/change", **params)

        if "errcode" in res and res["errcode"] != 0:
            _LOGGER.error(
                "Failed to modify passcode for %s: %s", lock_id, res["errmsg"]
            )
            return False

        return True

    async def list_passcodes(self, lock_id: int) -> list[Passcode]:
        """Get currently configured passcodes from lock."""

        res = await self.get(
            "lock/listKeyboardPwd", lockId=lock_id, pageNo=1, pageSize=100
        )
        return [Passcode.model_validate(passcode) for passcode in res["list"]]

    async def delete_passcode(self, lock_id: int, passcode_id: int) -> bool:
        """Delete a passcode from lock."""

        async with GW_LOCK:
            resDel = await self.post(
                "keyboardPwd/delete",
                lockId=lock_id,
                deleteType=2,  # via gateway
                keyboardPwdId=passcode_id,
            )

        if "errcode" in resDel and resDel["errcode"] != 0:
            _LOGGER.error(
                "Failed to delete passcode for %s: %s",
                lock_id,
                resDel["errmsg"],
            )
            return False

        return True

    async def list_cards(self, lock_id: int) -> list[Card]:
        """Get currently enrolled IC cards from a lock."""

        res = await self.get(
            "identityCard/list",
            lockId=lock_id,
            pageNo=1,
            pageSize=200,
            orderBy=1,
        )
        return [Card.model_validate(card) for card in res["list"]]

    async def rename_card(self, lock_id: int, card_id: int, name: str) -> bool:
        """Rename an enrolled IC card."""

        res = await self.post(
            "identityCard/rename",
            lockId=lock_id,
            cardId=card_id,
            cardName=name,
        )

        if "errcode" in res and res["errcode"] != 0:
            _LOGGER.error("Failed to rename card for %s: %s", lock_id, res["errmsg"])
            return False

        return True

    async def add_card(
        self,
        lock_id: int,
        card_number: str,
        name: str,
        start_ms: int = 0,
        end_ms: int = 0,
        reversed_number: bool = False,
    ) -> int:
        """Add an IC card to a lock via gateway, returning the new card id.

        start_ms == end_ms == 0 makes the card permanent. By default the number
        is sent as the cloud reports it (identityCard/add); reversed_number uses
        identityCard/addForReversedCardNumber for numbers read by an external
        reader in the opposite byte order.
        """

        path = (
            "identityCard/addForReversedCardNumber"
            if reversed_number
            else "identityCard/add"
        )
        async with GW_LOCK:
            res = await self.post(
                path,
                lockId=lock_id,
                cardNumber=card_number,
                cardName=name,
                startDate=start_ms,
                endDate=end_ms,
                addType=2,  # via gateway
            )

        if "cardId" not in res:
            raise RequestFailed(f"{path}: response without cardId: {res}")

        return int(res["cardId"])

    async def delete_card(self, lock_id: int, card_id: int) -> bool:
        """Delete an IC card from a lock."""

        async with GW_LOCK:
            res = await self.post(
                "identityCard/delete",
                lockId=lock_id,
                cardId=card_id,
                deleteType=2,  # via gateway
            )

        if "errcode" in res and res["errcode"] != 0:
            _LOGGER.error("Failed to delete card for %s: %s", lock_id, res["errmsg"])
            return False

        return True

    async def list_fingerprints(self, lock_id: int) -> list[Fingerprint]:
        """Get currently enrolled fingerprints from a lock."""

        res = await self.get(
            "fingerprint/list",
            lockId=lock_id,
            pageNo=1,
            pageSize=200,
            orderBy=1,
        )
        return [Fingerprint.model_validate(fingerprint) for fingerprint in res["list"]]

    async def rename_fingerprint(
        self, lock_id: int, fingerprint_id: int, name: str
    ) -> bool:
        """Rename an enrolled fingerprint."""

        res = await self.post(
            "fingerprint/rename",
            lockId=lock_id,
            fingerprintId=fingerprint_id,
            fingerprintName=name,
        )

        if "errcode" in res and res["errcode"] != 0:
            _LOGGER.error(
                "Failed to rename fingerprint for %s: %s", lock_id, res["errmsg"]
            )
            return False

        return True

    async def delete_fingerprint(self, lock_id: int, fingerprint_id: int) -> bool:
        """Delete a fingerprint from a lock."""

        async with GW_LOCK:
            res = await self.post(
                "fingerprint/delete",
                lockId=lock_id,
                fingerprintId=fingerprint_id,
                deleteType=2,  # via gateway
            )

        if "errcode" in res and res["errcode"] != 0:
            _LOGGER.error(
                "Failed to delete fingerprint for %s: %s", lock_id, res["errmsg"]
            )
            return False

        return True

    async def set_auto_lock(self, lock_id: int, seconds: int) -> bool:
        """Set the AutoLock feature of the lock."""

        async with GW_LOCK:
            res = await self.post(
                "lock/setAutoLockTime",
                lockId=lock_id,
                seconds=seconds,
                type=2,
            )

        if "errcode" in res and res["errcode"] != 0:
            _LOGGER.error(
                "Failed to update autolock for %s: %s",
                lock_id,
                res["errmsg"],
            )
            return False

        return True

    async def set_lock_sound(self, lock_id: int, value: int) -> bool:
        """Set the LockSound feature of the lock."""

        async with GW_LOCK:
            res = await self.post(
                "lock/updateSetting",
                lockId=lock_id,
                value=value,
                type=6,
                changeType=2,
            )

        if "errcode" in res and res["errcode"] != 0:
            _LOGGER.error(
                "Failed to update sound setting for %s: %s",
                lock_id,
                res["errmsg"],
            )
            return False

        return True

    async def get_lock_records(
        self,
        lock_id: int,
        start_date: int | None = None,
        end_date: int | None = None,
        page_no: int = 1,
        page_size: int = 20,
    ) -> list[LockRecord]:
        """Get the operation records for a lock."""
        params = {
            "lockId": lock_id,
            "pageNo": page_no,
            "pageSize": min(page_size, 200),
            "date": str(round(time.time() * 1000)),
        }

        if start_date is not None:
            params["startDate"] = start_date
        if end_date is not None:
            params["endDate"] = end_date

        res = await self.get("lockRecord/list", **params)

        # Serialize each record to ensure datetime objects are handled
        return [LockRecord.model_validate(record) for record in res["list"]]
