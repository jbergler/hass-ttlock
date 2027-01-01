"""Models for parsing the TTLock API data."""

from datetime import datetime, timedelta
from enum import Enum, IntEnum, IntFlag, StrEnum, auto
from typing import Any, ClassVar, NamedTuple

from pydantic import (
    BaseModel,
    Field,
    GetCoreSchemaHandler,
    ValidationInfo,
    field_validator,
)
from pydantic_core import core_schema

from homeassistant.util import dt as dt_util


class EpochMs(datetime):
    """Parse millisecond epoch into a local datetime."""

    @classmethod
    def __get_pydantic_core_schema__(cls, source_type, handler: GetCoreSchemaHandler):
        """Return pydantic core schema."""
        return core_schema.no_info_plain_validator_function(cls.validate)

    @classmethod
    def validate(cls, v):
        """Use homeassistant time helpers to parse epoch."""
        return dt_util.as_local(dt_util.utc_from_timestamp(v / 1000))


class OnOff(Enum):
    """Tri-state bool for fields that are on/off."""

    unknown = 0
    on = 1
    off = 2

    def __bool__(self) -> bool:
        """Overload truthyness to 'on'."""
        return self == OnOff.on


class OpenDirection(Enum):
    """Tri-state for door open direction."""

    unknown = 0
    left = 1
    right = 2


class State(Enum):
    """State of the lock."""

    locked = 0
    unlocked = 1
    unknown = 2


class SensorState(Enum):
    """State of the sensor."""

    opened = 0
    closed = 1
    unknown = None


class AccessLevel(Enum):
    """How the authenticated account relates to a lock.

    Derived from the ekey record on v3/key/list (the only enumeration
    that returns shared-in locks; v3/lock/list is admin-only).

    - OWNER: top administrator (userType=110301).
    - AUTHORIZED: common ekey the owner promoted with keyRight=1.
      Empirically equivalent to OWNER for every admin REST call.
    - MEMBER: common ekey with keyRight=0. Can read state and (if
      remoteEnable=1) lock/unlock, but lock/detail and every admin
      endpoint return errcode=20002 "not lock admin".
    """

    OWNER = "owner"
    AUTHORIZED = "authorized"
    MEMBER = "member"

    @classmethod
    def from_ekey(cls, user_type: str, key_right: int) -> "AccessLevel":
        """Classify from the wire values; unknown userType falls back to shared."""
        if user_type == "110301":
            return cls.OWNER
        if key_right == 1:
            return cls.AUTHORIZED
        return cls.MEMBER

    @property
    def can_admin(self) -> bool:
        """True iff lock/detail and the admin-only REST endpoints will succeed."""
        return self is not AccessLevel.MEMBER


class LockMacModel(BaseModel):
    """Base for API models carrying a lock MAC.

    Normalises it at parse time so internal state is consistent no matter
    which endpoint (lock/list, lock/detail) it came from - HA matches BLE on
    upper-case MACs and the cloud isn't consistent about case.
    """

    mac: str = Field(..., alias="lockMac")

    @field_validator("mac")
    @classmethod
    def _normalise_mac(cls, mac: str) -> str:
        return mac.upper()


class Lock(LockMacModel):
    """Lock details."""

    id: int = Field(..., alias="lockId")
    type: str = Field(..., alias="lockName")
    name: str = Field("Lock", alias="lockAlias")
    battery_level: int | None = Field(None, alias="electricQuantity")
    featureValue: str | None = None
    timezoneRawOffset: int = 0
    model: str | None = Field(None, alias="modelNum")
    hardwareRevision: str | None = None
    firmwareRevision: str | None = None
    autoLockTime: int | None = Field(None, alias="autoLockTime")
    lockSound: OnOff = OnOff.unknown
    privacyLock: OnOff = OnOff.unknown
    tamperAlert: OnOff = OnOff.unknown
    resetButton: OnOff = OnOff.unknown
    openDirection: OpenDirection = OpenDirection.unknown
    passageMode: OnOff = OnOff.unknown
    passageModeAutoUnlock: OnOff = OnOff.unknown
    date: int
    # Protocol dialect every BLE frame echoes back, see ble_protocol.LockVersion.
    lockVersion: dict[str, int] | None = None

    # sensitive fields
    noKeyPwd: str = Field(alias="adminPwd")
    # Per-lock AES key BLE frames are encrypted with. Undocumented, redacted.
    aesKeyStr: str | None = None


class LockSummary(LockMacModel):
    """Per-lock summary built from one v3/key/list record.

    v3/key/list is a strict superset of the old lock/list fields and the
    only enumeration that includes shared-in locks, so discovery feeds
    owned and shared through the same path. See AccessLevel.
    """

    # Server-side ekey status strings - mirrored from v3/key/list captures.
    KEY_STATUS_NORMAL: ClassVar[str] = "110401"
    KEY_STATUS_FROZEN: ClassVar[str] = "110405"

    id: int = Field(..., alias="lockId")
    name: str = Field("Lock", alias="lockAlias")
    battery_level: int | None = Field(None, alias="electricQuantity")
    featureValue: str | None = None
    hasGateway: int = 0
    # Protocol dialect for the BLE wire format. ble_protocol.LockVersion
    # reads protocolType/protocolVersion; the server also carries strings
    # (`logoUrl`) and bools (`showAdminKbpwdFlag`), so the value type is Any.
    lockVersion: dict[str, Any] | None = None
    timezoneRawOffset: int = 0

    # Ekey-local fields - drive AccessLevel, validity, and remote-unlock gating.
    userType: str | None = None
    keyRight: int = 0
    keyStatus: str | None = None
    # 1=yes, 2=no. Absent on OWNER records; default no so an unset flag
    # never reads as "allowed".
    remoteEnable: int = 2
    # TTLock validity window; 0 = unbounded on that side.
    startDate: int = 0
    endDate: int = 0

    # Opaque per-lock BLE credential blob. Scoped to this account's ekey
    # by the server; mutable (lock/updateLockData writes it); redacted via
    # const.TO_REDACT.
    lockData: str | None = None

    @property
    def features(self) -> "Features":
        """Parse the feature bitmask."""
        return Features.from_feature_value(self.featureValue)

    @property
    def connectable(self) -> bool:
        """True if the lock is reachable via a gateway or its own WiFi."""
        return self.hasGateway != 0 or Features.wifi in self.features

    @property
    def access_level(self) -> AccessLevel:
        """Classify this lock from its ekey record."""
        return AccessLevel.from_ekey(self.userType or "", self.keyRight)

    @property
    def remote_unlock_enabled(self) -> bool:
        """Admin's remoteEnable flag; only meaningful for shared ekeys."""
        return self.remoteEnable == 1

    @property
    def is_frozen(self) -> bool:
        """Whether the admin has frozen this ekey via v3/key/freeze."""
        return self.keyStatus == self.KEY_STATUS_FROZEN

    def is_valid_now(self, now_ms: int) -> tuple[bool, str | None]:
        """Whether the ekey is inside its validity window at `now_ms`.

        Returns (valid, reason). `reason` is the translation key the lock
        entity raises, or None when valid. Date=0 means unbounded.
        """
        if self.is_frozen:
            return False, "shared_lock_frozen"
        if self.startDate and now_ms < self.startDate:
            return False, "shared_lock_not_yet_valid"
        if self.endDate and now_ms >= self.endDate:
            return False, "shared_lock_expired"
        return True, None


class Sensor(BaseModel):
    """sensor details."""

    id: int = Field(..., alias="doorSensorId")
    name: str = Field("Sensor", alias="name")
    battery_level: int | None = Field(None, alias="electricQuantity")
    mac: str = Field(..., alias="mac")


class GatewayIdentity(BaseModel):
    """Fields common to every gateway/* response shape."""

    id: int = Field(..., alias="gatewayId")
    name: str = Field(..., alias="gatewayName")
    mac: str = Field(..., alias="gatewayMac")


class Gateway(GatewayIdentity):
    """Gateway details."""

    is_online: bool = Field(..., alias="isOnline")
    network_name: str | None = Field(None, alias="networkName")


class GatewayLink(GatewayIdentity):
    """A gateway currently in range of a lock, from gateway/listByLock."""

    rssi: int


class LockState(BaseModel):
    """Lock state."""

    locked: State | None = Field(State.unknown, alias="state")
    opened: SensorState | None = Field(SensorState.unknown, alias="sensorState")
    battery_level: int | None = Field(None, alias="electricQuantity")


class PassageModeConfig(BaseModel):
    """The passage mode configuration of the lock."""

    enabled: OnOff = Field(OnOff.unknown, alias="passageMode")
    start_minute: int = Field(0, alias="startDate")
    end_minute: int = Field(0, alias="endDate")
    all_day: OnOff = Field(OnOff.unknown, alias="isAllDay")
    week_days: list[int] = Field([], alias="weekDays")  # monday = 1, sunday = 7
    auto_unlock: OnOff = Field(OnOff.unknown, alias="autoUnlock")

    @field_validator("start_minute", mode="before")
    @classmethod
    def _set_start_minute(cls, start_minute: int | None) -> int:
        return start_minute or 0

    @field_validator("end_minute", mode="before")
    @classmethod
    def _set_end_minute(cls, end_minute: int | None) -> int:
        return end_minute or 0


class PasscodeType(IntEnum):
    """Type of passcode.

    Reference: https://euopen.ttlock.com/document/doc?urlName=cloud%2Fpasscode%2FgetEn.html
    """

    unknown = 0
    one_time = 1  # Only valid for once within 6 hours from the Start Time
    permanent = 2  # Must be used at least once within 24 hours after Start Time
    period = 3  # Must be used at least once within 24 hours after Start Time
    delete = 4  # This code will delete all other codes
    weekends = 5  # Valid during time period at the weekend
    daily = 6  # Valid during time period everyday
    weekdays = 7  # Valid during time period on workdays
    mondays = 8  # Valid during time period on Mondays
    tuesdays = 9  # Valid during time period on Tuesdays
    wednesdays = 10  # Valid during time period on Wednesdays
    thursdays = 11  # Valid during time period on Thursdays
    fridays = 12  # Valid during time period on Fridays
    saturdays = 13  # Valid during time period on Saturdays
    sundays = 14  # Valid during time period on Sundays

    # Backward compatibility alias
    temporary = 3  # Alias for period


class Passcode(BaseModel):
    """A single passcode on a lock."""

    id: int | None = Field(None, alias="keyboardPwdId")
    passcode: str | None = Field(None, alias="keyboardPwd")
    name: str | None = Field(None, alias="keyboardPwdName")
    type: PasscodeType | None = Field(None, alias="keyboardPwdType")
    start_date: EpochMs | None = Field(None, alias="startDate")
    end_date: EpochMs | None = Field(None, alias="endDate")

    @property
    def expired(self) -> bool:
        """True if the passcode expired."""
        # Time-bounded passcode types that can expire
        time_bounded_types = (
            PasscodeType.period,
            PasscodeType.one_time,
            PasscodeType.delete,
            PasscodeType.weekends,
            PasscodeType.daily,
            PasscodeType.weekdays,
            PasscodeType.mondays,
            PasscodeType.tuesdays,
            PasscodeType.wednesdays,
            PasscodeType.thursdays,
            PasscodeType.fridays,
            PasscodeType.saturdays,
            PasscodeType.sundays,
        )
        if self.type in time_bounded_types and self.end_date:
            return self.end_date < dt_util.now()

        # Assume not expired for other types
        return False


class CardType(IntEnum):
    """Type of IC card.

    Reference: https://euopen.ttlock.com/document/doc?urlName=cloud%2Fcard%2FlistEn.html
    """

    normal = 1
    cyclic = 4


class Card(BaseModel):
    """A single IC card enrolled on a lock."""

    id: int | None = Field(None, alias="cardId")
    number: str | None = Field(None, alias="cardNumber")
    name: str | None = Field(None, alias="cardName")
    type: CardType | None = Field(None, alias="cardType")
    start_date: EpochMs | None = Field(None, alias="startDate")
    end_date: EpochMs | None = Field(None, alias="endDate")
    sender: str | None = Field(None, alias="senderUsername")

    @field_validator("start_date", "end_date", mode="before")
    @classmethod
    def _zero_is_permanent(cls, value: int | None) -> int | None:
        # The API uses startDate == endDate == 0 to mean a permanent credential.
        return value or None

    @property
    def expired(self) -> bool:
        """True if the card has an end date that is in the past."""
        if self.end_date:
            return self.end_date < dt_util.now()
        return False


class FingerprintType(IntEnum):
    """Type of fingerprint.

    Reference: https://euopen.ttlock.com/document/doc?urlName=cloud%2Ffingerprint%2FlistEn.html
    """

    normal = 1
    cyclic = 4


class Fingerprint(BaseModel):
    """A single fingerprint enrolled on a lock."""

    id: int | None = Field(None, alias="fingerprintId")
    number: str | None = Field(None, alias="fingerprintNumber")
    name: str | None = Field(None, alias="fingerprintName")
    type: FingerprintType | None = Field(None, alias="fingerprintType")
    start_date: EpochMs | None = Field(None, alias="startDate")
    end_date: EpochMs | None = Field(None, alias="endDate")
    sender: str | None = Field(None, alias="senderUsername")

    @field_validator("start_date", "end_date", mode="before")
    @classmethod
    def _zero_is_permanent(cls, value: int | None) -> int | None:
        # The API uses startDate == endDate == 0 to mean a permanent credential.
        return value or None

    @property
    def expired(self) -> bool:
        """True if the fingerprint has an end date that is in the past."""
        if self.end_date:
            return self.end_date < dt_util.now()
        return False


class RecordType(IntEnum):
    """Type of lock record."""

    BLUETOOTH_UNLOCK = 1
    PASSWORD_UNLOCK = 4
    PARKING_LOCK = 5
    PARKING_SPACE_LOCK_AND_LOWERING = 6
    IC_CARD_UNLOCK = 7
    FINGERPRINT_UNLOCK = 8
    BRACELET_UNLOCK = 9
    MECHANICAL_KEY_UNLOCK = 10
    BLUETOOTH_LOCK = 11
    GATEWAY_UNLOCK = 12
    ILLEGAL_UNLOCKING = 29
    DOOR_MAGNET_CLOSED = 30
    DOOR_SENSOR_OPEN = 31
    OPEN_DOOR_FROM_INSIDE = 32
    FINGERPRINT_LOCK = 33
    PASSWORD_LOCK = 34
    IC_CARD_LOCK = 35
    MECHANICAL_KEY_LOCK = 36
    APP_BUTTON_CONTROL = 37
    POST_OFFICE_LOCAL_MAIL = 42
    POST_OFFICE_OUT_OF_TOWN_MAIL = 43
    ANTI_THEFT_ALARM = 44
    AUTOMATIC_LOCK_TIMEOUT = 45
    UNLOCK_BUTTON = 46
    LOCK_BUTTON = 47
    SYSTEM_LOCKED = 48
    HOTEL_CARD_UNLOCK = 49
    HIGH_TEMPERATURE_UNLOCK = 50
    DELETED_CARD_UNLOCK = 51
    LOCK_WITH_APP = 52
    LOCK_WITH_PASSWORD = 53
    CAR_LEAVES = 54
    REMOTE_CONTROL = 55
    QR_CODE_UNLOCK_SUCCESS = 57
    QR_CODE_UNLOCK_FAILED_EXPIRED = 58
    OPEN_ANTI_LOCK = 59
    CLOSE_ANTI_LOCK = 60
    QR_CODE_LOCK_SUCCESS = 61
    QR_CODE_UNLOCK_FAILED_LOCKED = 62
    AUTOMATIC_UNLOCKING_NORMAL_OPEN_TIME = 63
    DOOR_NOT_CLOSED_ALARM = 64
    UNLOCK_TIMEOUT = 65
    LOCKOUT_TIMEOUT = 66
    THREE_D_FACE_UNLOCK_SUCCESS = 67
    THREE_D_FACE_UNLOCK_FAILED_LOCKED = 68
    THREE_D_FACE_LOCK = 69
    THREE_D_FACE_RECOGNITION_FAILED_EXPIRED = 71
    APP_AUTHORIZATION_BUTTON_UNLOCK_SUCCESS = 75
    GATEWAY_AUTHORIZATION_KEY_UNLOCK_SUCCESS = 76
    DUAL_AUTHENTICATION_BLUETOOTH_UNLOCK_SUCCESS = 77
    DUAL_AUTHENTICATION_PASSWORD_UNLOCK_SUCCESS = 78
    DUAL_AUTHENTICATION_FINGERPRINT_UNLOCK_SUCCESS = 79
    DUAL_AUTHENTICATION_IC_CARD_UNLOCK_SUCCESS = 80
    DUAL_AUTHENTICATION_FACE_CARD_UNLOCK_SUCCESS = 81
    DUAL_AUTHENTICATION_REMOTE_UNLOCK_SUCCESS = 82
    DUAL_AUTHENTICATION_PALM_VEIN_UNLOCK_SUCCESS = 83
    PALM_VEIN_UNLOCK_SUCCESS = 84
    PALM_VEIN_UNLOCK_FAILED_LOCKED = 85
    PALM_VEIN_ATRESIA = 86
    PALM_VEIN_OPENING_FAILED_EXPIRED = 88
    IC_CARD_UNLOCK_FAILED = 91
    ADMINISTRATOR_PASSWORD_UNLOCK = 92


class LockRecord(BaseModel):
    """A single record entry from a lock."""

    id: int | None = Field(None, alias="recordId")
    lock_id: int | None = Field(None, alias="lockId")
    record_type: RecordType | None = Field(None, alias="recordType")
    success: bool = Field(...)
    username: str | None = Field(None)
    keyboard_pwd: str | None = Field(None, alias="keyboardPwd")
    lock_date: EpochMs | None = Field(None, alias="lockDate")
    server_date: EpochMs | None = Field(None, alias="serverDate")


class AddPasscodeConfig(BaseModel):
    """The passcode creation configuration."""

    passcode: str | None = Field(None, alias="passcode")
    passcode_name: str | None = Field(None, alias="passcodeName")
    start_minute: int | None = Field(None, alias="startDate")
    end_minute: int | None = Field(None, alias="endDate")


class Action(Enum):
    """Lock action from an event."""

    unknown = auto()
    lock = auto()
    unlock = auto()
    open = auto()
    close = auto()


class EventDescription(NamedTuple):
    """Human-readable description of a lock event."""

    action: Action
    description: str


class Event:
    """Event description for lock events."""

    def __init__(self, event_id: int):
        """Initialize from int event id."""
        self._value_ = event_id

    EVENTS: ClassVar[dict[int, EventDescription]] = {
        1: EventDescription(Action.unlock, "unlock by app"),
        4: EventDescription(Action.unlock, "unlock by passcode"),
        7: EventDescription(Action.unlock, "unlock by IC card"),
        8: EventDescription(Action.unlock, "unlock by fingerprint"),
        9: EventDescription(Action.unlock, "unlock by wrist strap"),
        10: EventDescription(Action.unlock, "unlock by Mechanical key"),
        11: EventDescription(Action.lock, "lock by app"),
        12: EventDescription(Action.unlock, "unlock by gateway"),
        29: EventDescription(Action.unknown, "apply some force on the Lock"),
        30: EventDescription(Action.close, "Door sensor closed"),
        31: EventDescription(Action.open, "Door sensor open"),
        32: EventDescription(Action.open, "open from inside"),
        33: EventDescription(Action.lock, "lock by fingerprint"),
        34: EventDescription(Action.lock, "lock by passcode"),
        35: EventDescription(Action.lock, "lock by IC card"),
        36: EventDescription(Action.lock, "lock by Mechanical key"),
        37: EventDescription(Action.unknown, "Remote Control"),
        42: EventDescription(Action.unknown, "received new local mail"),
        43: EventDescription(Action.unknown, "received new other cities' mail"),
        44: EventDescription(Action.unknown, "Tamper alert"),
        45: EventDescription(Action.lock, "Auto Lock"),
        46: EventDescription(Action.unlock, "unlock by unlock key"),
        47: EventDescription(Action.lock, "lock by lock key"),
        48: EventDescription(
            Action.unknown,
            "System locked ( Caused by, for example: Using INVALID Passcode/Fingerprint/Card several times)",
        ),
        49: EventDescription(Action.unlock, "unlock by hotel card"),
        50: EventDescription(Action.unlock, "unlocked due to the high temperature"),
        51: EventDescription(Action.unknown, "Try to unlock with a deleted card"),
        52: EventDescription(Action.unknown, "Dead lock with APP"),
        53: EventDescription(Action.unknown, "Dead lock with passcode"),
        54: EventDescription(Action.unknown, "The car left (for parking lock)"),
        55: EventDescription(Action.unlock, "unlock with key fob"),
        57: EventDescription(Action.unlock, "unlock with QR code success"),
        58: EventDescription(
            Action.unknown, "Unlock with QR code failed, it's expired"
        ),
        59: EventDescription(Action.unknown, "Double locked"),
        60: EventDescription(Action.unknown, "Cancel double lock"),
        61: EventDescription(Action.lock, "Lock with QR code success"),
        62: EventDescription(
            Action.unknown, "Lock with QR code failed, the lock is double locked"
        ),
        63: EventDescription(Action.unlock, "auto unlock at passage mode"),
        67: EventDescription(Action.unlock, "3D Face Unlock Success"),
        68: EventDescription(Action.unknown, "3D Face Unlock Failed (Locked)"),
        69: EventDescription(Action.lock, "Locked via 3D Face"),
        71: EventDescription(Action.unknown, "3D Face Recognition Failed (Expired)"),
    }

    @property
    def _info(self) -> EventDescription:
        return self.EVENTS.get(
            self._value_, EventDescription(Action.unknown, "unknown")
        )

    @property
    def action(self) -> Action:
        """The action this event represents."""
        return self._info.action

    @property
    def description(self) -> str:
        """A description of the event."""
        return self._info.description

    @property
    def is_passcode(self) -> bool:
        """Whether someone used a passcode."""
        return self._value_ in (4, 34)

    @classmethod
    def __get_pydantic_core_schema__(cls, source_type, handler: GetCoreSchemaHandler):
        """Return pydantic core schema."""
        return core_schema.no_info_plain_validator_function(cls.validate)

    @classmethod
    def validate(cls, v):
        """Validate for pydantic type."""
        if not isinstance(v, int):
            raise TypeError("int required")

        if v not in cls.EVENTS:
            raise ValueError("invalid record")

        return cls(v)

    def __repr__(self):
        """Representation of the event."""
        return f"Event({self._info})"


# The operator shown when the one who used the lock has no name.
UNKNOWN_OPERATOR = "Unknown"


def looks_like_passcode(name: str) -> bool:
    """Whether a name is only digits, as many as a passcode has (4 to 9)."""
    return name.isdecimal() and 4 <= len(name) <= 9


def hide_passcode(name: str | None, event: Event | None) -> str | None:
    """Drop a passcode the cloud sent as the name of the one who typed it."""
    if name and event is not None and event.is_passcode and looks_like_passcode(name):
        return UNKNOWN_OPERATOR
    return name


class WebhookEvent(BaseModel):
    """Event from the API (via webhook)."""

    id: int = Field(..., alias="lockId")
    mac: str = Field(..., alias="lockMac")
    battery_level: int | None = Field(None, alias="electricQuantity")
    server_ts: EpochMs = Field(..., alias="serverDate")
    lock_ts: EpochMs = Field(..., alias="lockDate")
    event: Event = Field(..., alias="recordType")
    user: str | None = Field(None, alias="username")
    success: bool

    # keyboardPwd - ignore for now

    @field_validator("user")
    @classmethod
    def _hide_passcode(cls, user: str | None, info: ValidationInfo) -> str | None:
        """Drop a passcode the cloud sent as the name of the one who typed it."""
        return hide_passcode(user, info.data.get("event"))

    @property
    def state(self) -> LockState:
        """The end state of the lock after this event."""
        if self.success and self.event.action == Action.lock:
            return LockState(state=State.locked)
        if self.success and self.event.action == Action.unlock:
            return LockState(state=State.unlocked)
        return LockState(state=None)

    @property
    def sensorState(self) -> LockState:
        """The end state of the sensor after this event."""
        if self.success and self.event.action == Action.close:
            return LockState(state=State.locked, sensorState=SensorState.closed)
        if self.success and self.event.action == Action.open:
            return LockState(sensorState=SensorState.opened)
        return LockState(sensorState=None)


class ActivityType(StrEnum):
    """What happened, as an event entity's event type."""

    unlocked = "unlocked"
    locked = "locked"
    unlock_failed = "unlock_failed"
    lock_failed = "lock_failed"
    door_opened = "door_opened"
    door_closed = "door_closed"
    door_left_open = "door_left_open"
    tamper = "tamper"
    lockout = "lockout"
    other = "other"


class ActivityInfo(NamedTuple):
    """How a record type is reported as lock activity."""

    type: ActivityType
    method: str | None
    # Only for record types Event.EVENTS does not describe.
    description: str | None = None


# Meanings follow TTLock's record type page, not the names in RecordType, which
# are misleading for some codes: 77-83 are the first of two people verifying,
# not an unlock.
# https://euopen.ttlock.com/document/doc?urlName=cloud/lockRecord/recordTypeFromCloudEn.html
ACTIVITIES: dict[int, ActivityInfo] = {
    1: ActivityInfo(ActivityType.unlocked, "app"),
    4: ActivityInfo(ActivityType.unlocked, "passcode"),
    5: ActivityInfo(ActivityType.other, None, "parking lock raised"),
    6: ActivityInfo(ActivityType.other, None, "parking lock lowered"),
    7: ActivityInfo(ActivityType.unlocked, "card"),
    8: ActivityInfo(ActivityType.unlocked, "fingerprint"),
    9: ActivityInfo(ActivityType.unlocked, "wrist_strap"),
    10: ActivityInfo(ActivityType.unlocked, "mechanical_key"),
    11: ActivityInfo(ActivityType.locked, "app"),
    12: ActivityInfo(ActivityType.unlocked, "gateway"),
    29: ActivityInfo(ActivityType.tamper, None),
    30: ActivityInfo(ActivityType.door_closed, "door_sensor"),
    31: ActivityInfo(ActivityType.door_opened, "door_sensor"),
    32: ActivityInfo(ActivityType.door_opened, "inside_handle"),
    33: ActivityInfo(ActivityType.locked, "fingerprint"),
    34: ActivityInfo(ActivityType.locked, "passcode"),
    35: ActivityInfo(ActivityType.locked, "card"),
    36: ActivityInfo(ActivityType.locked, "mechanical_key"),
    37: ActivityInfo(ActivityType.other, None),
    42: ActivityInfo(ActivityType.other, None),
    43: ActivityInfo(ActivityType.other, None),
    44: ActivityInfo(ActivityType.tamper, None),
    45: ActivityInfo(ActivityType.locked, "auto_lock"),
    46: ActivityInfo(ActivityType.unlocked, "button"),
    47: ActivityInfo(ActivityType.locked, "button"),
    48: ActivityInfo(ActivityType.lockout, None),
    49: ActivityInfo(ActivityType.unlocked, "hotel_card"),
    50: ActivityInfo(ActivityType.unlocked, "high_temperature"),
    51: ActivityInfo(ActivityType.unlock_failed, "card"),
    52: ActivityInfo(ActivityType.other, None),
    53: ActivityInfo(ActivityType.other, None),
    54: ActivityInfo(ActivityType.other, None),
    55: ActivityInfo(ActivityType.unlocked, "key_fob"),
    57: ActivityInfo(ActivityType.unlocked, "qr_code"),
    58: ActivityInfo(ActivityType.unlock_failed, "qr_code"),
    59: ActivityInfo(ActivityType.other, None),
    60: ActivityInfo(ActivityType.other, None),
    61: ActivityInfo(ActivityType.locked, "qr_code"),
    62: ActivityInfo(ActivityType.unlock_failed, "qr_code"),
    63: ActivityInfo(ActivityType.unlocked, "passage_mode"),
    64: ActivityInfo(ActivityType.door_left_open, None, "door left open"),
    65: ActivityInfo(ActivityType.unlock_failed, None, "failed to unlock"),
    66: ActivityInfo(ActivityType.lock_failed, None, "failed to lock"),
    67: ActivityInfo(ActivityType.unlocked, "face"),
    68: ActivityInfo(ActivityType.unlock_failed, "face"),
    69: ActivityInfo(ActivityType.locked, "face"),
    71: ActivityInfo(ActivityType.unlock_failed, "face"),
    75: ActivityInfo(
        ActivityType.unlocked, "app_authorization", "unlock by app authorization"
    ),
    76: ActivityInfo(
        ActivityType.unlocked, "remote_authorization", "unlock by remote authorization"
    ),
    77: ActivityInfo(
        ActivityType.other, None, "first user verified, waiting for second user"
    ),
    78: ActivityInfo(
        ActivityType.other, None, "first user verified, waiting for second user"
    ),
    79: ActivityInfo(
        ActivityType.other, None, "first user verified, waiting for second user"
    ),
    80: ActivityInfo(
        ActivityType.other, None, "first user verified, waiting for second user"
    ),
    81: ActivityInfo(
        ActivityType.other, None, "first user verified, waiting for second user"
    ),
    82: ActivityInfo(
        ActivityType.other, None, "first user verified, waiting for second user"
    ),
    83: ActivityInfo(
        ActivityType.other, None, "first user verified, waiting for second user"
    ),
    84: ActivityInfo(ActivityType.unlocked, "palm_vein", "unlock by palm vein"),
    85: ActivityInfo(ActivityType.unlocked, "palm_vein", "unlock by palm vein"),
    86: ActivityInfo(ActivityType.locked, "palm_vein", "lock by palm vein"),
    88: ActivityInfo(
        ActivityType.unlock_failed, "palm_vein", "unlock by palm vein failed, expired"
    ),
    91: ActivityInfo(ActivityType.unlock_failed, "card", "unlock by IC card failed"),
    92: ActivityInfo(
        ActivityType.unlocked, "admin_passcode", "unlock by admin passcode"
    ),
}


class LockActivity(BaseModel):
    """A record TTLock pushed to the webhook, whatever its type or outcome.

    Kept apart from WebhookEvent, which drives the lock state and so rejects
    record types it does not know. keyboardPwd is deliberately not a field, so
    the passcode is dropped at parsing.
    """

    lock_id: int = Field(..., alias="lockId")
    # Must stay above operator, whose validator reads it.
    record_type: int = Field(..., alias="recordType")
    record_type_from_lock: int | None = Field(None, alias="recordTypeFromLock")
    success: bool
    operator: str | None = Field(None, alias="username")
    lock_time: EpochMs = Field(..., alias="lockDate")
    server_time: EpochMs = Field(..., alias="serverDate")

    @field_validator("operator")
    @classmethod
    def _clean_operator(cls, operator: str | None, info: ValidationInfo) -> str | None:
        """Hide a passcode sent as the name, and treat an empty name as none."""
        record_type = info.data.get("record_type")
        event = None if record_type is None else Event(record_type)
        return hide_passcode(operator, event) or None

    @property
    def type(self) -> ActivityType:
        """What happened."""
        info = ACTIVITIES.get(self.record_type)
        if info is None:
            return ActivityType.other
        if not self.success:
            if info.type is ActivityType.unlocked:
                return ActivityType.unlock_failed
            if info.type is ActivityType.locked:
                return ActivityType.lock_failed
        return info.type

    @property
    def method(self) -> str | None:
        """How it happened, if the record type says."""
        info = ACTIVITIES.get(self.record_type)
        return info.method if info else None

    @property
    def description(self) -> str:
        """A description of the record type."""
        if event := Event.EVENTS.get(self.record_type):
            return event.description
        info = ACTIVITIES.get(self.record_type)
        if info and info.description:
            return info.description
        return f"unknown record type {self.record_type}"

    @property
    def age(self) -> timedelta:
        """How old the record was when it reached TTLock's server.

        Negative if the lock's clock is ahead. Compared in UTC: subtracting
        local times is an hour out when they straddle a clock change.
        """
        return dt_util.as_utc(self.server_time) - dt_util.as_utc(self.lock_time)


class Features(IntFlag):
    """Parses the features bitmask from the hex string in the api response."""

    # Docs: https://euopen.ttlock.com/document/doc?urlName=cloud%2Flock%2FfeatureValueEn.html.

    lock_remotely = 2**8
    unlock_via_gateway = 2**10
    door_sensor = 2**13
    passage_mode = 2**22
    wifi = 2**56

    @classmethod
    def from_feature_value(cls, value: str | None):
        """Parse the hex feature_value string."""
        return Features(int(value, 16)) if value else Features(0)
