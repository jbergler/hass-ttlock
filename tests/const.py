"""Dummy data for tests."""

from datetime import timedelta

from custom_components.ttlock.models import WebhookEvent
from homeassistant.util import dt as dt_util

# The lock the Bluetooth-presence tests advertise as. Matches BASIC_LOCK_DETAILS
# below so a single lock is consistent across cloud and BLE fixtures.
MOCK_LOCK_MAC = "16:72:4C:CC:01:C4"
MOCK_LOCK_NAME = "S31_c401cc"

# TTLock's GATT service, advertised by every lock. Used only to give the mock
# advertisement a plausible service uuid; ble.py's presence layer doesn't read
# it.
TTLOCK_SERVICE_UUID = "00001910-0000-1000-8000-00805f9b34fb"

# aesKeyStr as lock/detail returns it. Comma-delimited hex, the one encoding
# that is ambiguous with a Java signed-byte listing.
MOCK_LOCK_AES_KEY = "0f,1e,2d,3c,4b,5a,69,78,87,96,a5,b4,c3,d2,e1,f0"

BASIC_LOCK_DETAILS = {
    "date": 1669690212000,
    "lockAlias": "Front Door",
    "lockSound": 2,
    "modelNum": "SN9206_PV53",
    "lockMac": "16:72:4C:CC:01:C4",
    "privacyLock": 2,
    "deletePwd": "",
    "featureValue": "F44354CD5F3",
    "adminPwd": "<REMOVED>",
    "soundVolume": 5,
    "hasGateway": 1,
    "autoLockTime": 60,
    "wirelessKeypadFeatureValue": "0",
    "lockKey": "<REMOVED>",
    "isFrozen": 2,
    "lockName": "S31_c401cc",
    "resetButton": 1,
    "firmwareRevision": "6.0.6.210622",
    "tamperAlert": 1,
    "specialValue": 894227955,
    "displayPasscode": 0,
    "noKeyPwd": "<REMOVED>",
    "passageMode": 1,
    "passageModeAutoUnlock": 2,
    "timezoneRawOffset": 46800000,
    "lockId": 7252408,
    "electricQuantity": 90,
    "lockFlagPos": 0,
    "lockUpdateDate": 1682201024000,
    "keyboardPwdVersion": 4,
    "aesKeyStr": MOCK_LOCK_AES_KEY,
    "hardwareRevision": "1.6",
    "openDirection": 0,
    "lockVersion": {
        "groupId": 10,
        "protocolVersion": 3,
        "protocolType": 5,
        "orgId": 34,
        "scene": 2,
    },
    "sensitivity": -1,
}

# A single v3/key/list record (lightly redacted) for the shared-ekey tests.
# Admin-owned variant: userType=110301, keyRight=0. Mirrors the shape that
# captures in tests/fixtures/captures/admin/ show on hardware.
BASIC_EKEY_RECORD_OWNER: dict = {
    "date": 1669690212000,
    "deletePwd": "",
    "electricQuantity": 90,
    "endDate": 0,
    "featureValue": "F44354CD5F3",
    "hasGateway": 1,
    "keyId": 74733152,
    "keyName": "owner@example.invalid",
    "keyRight": 0,
    "keyStatus": "110401",
    "keyboardPwdVersion": 4,
    "lockAlias": "Front Door",
    "lockData": "OWNER_LOCK_DATA",
    "lockId": 7252408,
    "lockMac": "16:72:4C:CC:01:C4",
    "lockName": "S31_c401cc",
    "lockVersion": {
        "groupId": 10,
        "orgId": 34,
        "protocolType": 5,
        "protocolVersion": 3,
        "scene": 2,
    },
    "noKeyPwd": "<REMOVED>",
    "passageMode": 1,
    "remarks": "",
    "remoteEnable": 2,
    "specialValue": 894227955,
    "startDate": 0,
    "timezoneRawOffset": 46800000,
    "userType": "110301",
    "wirelessKeypadFeatureValue": "0",
}

# Authorized-member variant: userType=110302, keyRight=1. Everything an
# owner can do, as far as the integration cares.
BASIC_EKEY_RECORD_AUTHORIZED: dict = {
    **BASIC_EKEY_RECORD_OWNER,
    "keyId": 348832850,
    "keyName": "Authorized Share",
    "keyRight": 1,
    "remoteEnable": 1,
    "userType": "110302",
}

# Plain-member variant: userType=110302, keyRight=0. Matches the fields
# captures/member/ actually carries - no deletePwd or noKeyPwd.
BASIC_EKEY_RECORD_MEMBER: dict = {
    k: v
    for k, v in BASIC_EKEY_RECORD_OWNER.items()
    if k not in {"deletePwd", "noKeyPwd"}
}
BASIC_EKEY_RECORD_MEMBER.update(
    {
        "keyId": 348832760,
        "keyName": "Shared With Member",
        "keyRight": 0,
        "remoteEnable": 1,
        "userType": "110302",
    }
)

# Variant of MEMBER with remote unlock disabled, to exercise the
# shared_lock_no_remote_unlock guard on the lock entity.
BASIC_EKEY_RECORD_MEMBER_NO_REMOTE: dict = {
    **BASIC_EKEY_RECORD_MEMBER,
    "keyId": 348832761,
    "remoteEnable": 2,
}

# Variant of MEMBER with the ekey frozen - exercises shared_lock_frozen.
BASIC_EKEY_RECORD_MEMBER_FROZEN: dict = {
    **BASIC_EKEY_RECORD_MEMBER,
    "keyId": 348832762,
    "keyStatus": "110405",
}

# The lockVersion object lock/detail returns, identifying the protocol dialect
# every BLE frame must echo back. Matches BASIC_LOCK_DETAILS above.
MOCK_LOCK_VERSION = BASIC_LOCK_DETAILS["lockVersion"]

LOCK_DETAILS_WITH_SENSOR = {
    **BASIC_LOCK_DETAILS,
    "featureValue": "F44354CF5F3",
}

SENSOR_DETAILS = {
    "doorSensorId": 2323,
    "name": "Door sensor for front door",
    "electricQuantity": 85,
    "version": "1.0.0.210903",
    "mac": "63:42:BB:C2:61:A9",
    "number": "DS2_a961c2",
}

LOCK_STATE_LOCKED = {"state": 0, "electricQuantity": 90, "lockTime": 1621459200000}

LOCK_STATE_UNLOCKED = {"state": 1, "electricQuantity": 90, "lockTime": 1621459200000}

# A lock with a working door sensor reports it alongside the bolt; one that
# can't read its door right now omits the field - see SensorState.unknown.
LOCK_STATE_UNLOCKED_DOOR_CLOSED = {**LOCK_STATE_UNLOCKED, "sensorState": 1}

# What queryOpenState returns for a lock it could not reach - a WiFi lock
# asleep, or a gateway that didn't answer in time.
LOCK_STATE_UNKNOWN = {"state": 2, "electricQuantity": 90, "lockTime": 1621459200000}

PASSAGE_MODE_6_TO_6_7_DAYS = {
    "autoUnlock": 2,
    "isAllDay": 2,
    "endDate": (6 + 12) * 60,
    "weekDays": [1, 2, 3, 4, 5, 6, 7],
    "passageMode": 1,
    "startDate": 6 * 60,
}

PASSAGE_MODE_ALL_DAY_WEEKDAYS = {
    "autoUnlock": 1,
    "isAllDay": 1,
    "weekDays": [1, 2, 3, 4, 5],
    "passageMode": 1,
}

_WEBHOOK_BASE = {
    "lockId": BASIC_LOCK_DETAILS["lockId"],
    "lockMac": BASIC_LOCK_DETAILS["lockMac"],
    "electricQuantity": 40,
    "serverDate": 1682244497000,
    "lockDate": 1682244497000,
}

WEBHOOK_LOCK_10AM_UTC = {
    **_WEBHOOK_BASE,
    "recordType": 47,
    "username": "test",
    "success": 1,
}

WEBHOOK_UNLOCK_10AM_UTC = {
    **_WEBHOOK_BASE,
    "recordType": 7,
    "username": "test",
    "success": 1,
}

WEBHOOK_SENSOR_OPEN = {
    **_WEBHOOK_BASE,
    "recordType": 31,
    "username": "test",
    "success": 1,
}

WEBHOOK_SENSOR_CLOSE = {
    **_WEBHOOK_BASE,
    "recordType": 30,
    "username": "test",
    "success": 1,
}


def webhook_event(payload: dict, *, made: timedelta = timedelta(0)) -> WebhookEvent:
    """The payload as a report uploaded now, and made this long from now.

    The payloads above keep a fixed date, which is older than anything a test
    reads from the lock. In whole seconds, like the dates locks send.
    """
    now = int(dt_util.utcnow().timestamp())
    return WebhookEvent.model_validate(
        {
            **payload,
            "lockDate": (now + int(made.total_seconds())) * 1000,
            "serverDate": now * 1000,
        }
    )
