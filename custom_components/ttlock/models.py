"""Models for parsing the TTLock API data."""

from datetime import datetime, timedelta
from enum import Enum, IntEnum, IntFlag, StrEnum, auto
from typing import Any, ClassVar, NamedTuple

from pydantic import (
    BaseModel,
    Field,
    GetCoreSchemaHandler,
    TypeAdapter,
    ValidationError,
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


class ActivityType(StrEnum):
    """Lock activity event types; each value is a translation key.

    The event entity lists these in `_attr_event_types`, and HA translates
    each value under `entity.event.activity`.
    """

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


class RecordInfo(NamedTuple):
    """Everything known about one TTLock record type."""

    activity: ActivityType
    description: str
    method: str | None = None
    # Non-None only for records WebhookEvent accepts for the lock state path.
    # Action.unknown is accepted but changes no state.
    state_action: Action | None = None


# Meanings follow TTLock's record type page, not the names in RecordType, which
# are misleading for some codes: 77-83 are the first of two people verifying,
# not an unlock.
# https://euopen.ttlock.com/document/doc?urlName=cloud/lockRecord/recordTypeFromCloudEn.html
RECORD_INFO: dict[RecordType, RecordInfo] = {
    RecordType.BLUETOOTH_UNLOCK: RecordInfo(
        ActivityType.unlocked, "unlock by app", "app", Action.unlock
    ),
    RecordType.PASSWORD_UNLOCK: RecordInfo(
        ActivityType.unlocked, "unlock by passcode", "passcode", Action.unlock
    ),
    RecordType.PARKING_LOCK: RecordInfo(ActivityType.other, "parking lock raised"),
    RecordType.PARKING_SPACE_LOCK_AND_LOWERING: RecordInfo(
        ActivityType.other, "parking lock lowered"
    ),
    RecordType.IC_CARD_UNLOCK: RecordInfo(
        ActivityType.unlocked, "unlock by IC card", "card", Action.unlock
    ),
    RecordType.FINGERPRINT_UNLOCK: RecordInfo(
        ActivityType.unlocked, "unlock by fingerprint", "fingerprint", Action.unlock
    ),
    RecordType.BRACELET_UNLOCK: RecordInfo(
        ActivityType.unlocked, "unlock by wrist strap", "wrist_strap", Action.unlock
    ),
    RecordType.MECHANICAL_KEY_UNLOCK: RecordInfo(
        ActivityType.unlocked,
        "unlock by Mechanical key",
        "mechanical_key",
        Action.unlock,
    ),
    RecordType.BLUETOOTH_LOCK: RecordInfo(
        ActivityType.locked, "lock by app", "app", Action.lock
    ),
    RecordType.GATEWAY_UNLOCK: RecordInfo(
        ActivityType.unlocked, "unlock by gateway", "gateway", Action.unlock
    ),
    RecordType.ILLEGAL_UNLOCKING: RecordInfo(
        ActivityType.tamper,
        "apply some force on the Lock",
        state_action=Action.unknown,
    ),
    RecordType.DOOR_MAGNET_CLOSED: RecordInfo(
        ActivityType.door_closed, "Door closed", "door_sensor", Action.close
    ),
    RecordType.DOOR_SENSOR_OPEN: RecordInfo(
        ActivityType.door_opened, "Door opened", "door_sensor", Action.open
    ),
    RecordType.OPEN_DOOR_FROM_INSIDE: RecordInfo(
        ActivityType.door_opened,
        "Door opened from inside",
        "inside_handle",
        Action.open,
    ),
    RecordType.FINGERPRINT_LOCK: RecordInfo(
        ActivityType.locked, "lock by fingerprint", "fingerprint", Action.lock
    ),
    RecordType.PASSWORD_LOCK: RecordInfo(
        ActivityType.locked, "lock by passcode", "passcode", Action.lock
    ),
    RecordType.IC_CARD_LOCK: RecordInfo(
        ActivityType.locked, "lock by IC card", "card", Action.lock
    ),
    RecordType.MECHANICAL_KEY_LOCK: RecordInfo(
        ActivityType.locked,
        "lock by Mechanical key",
        "mechanical_key",
        Action.lock,
    ),
    RecordType.APP_BUTTON_CONTROL: RecordInfo(
        ActivityType.other, "App button control", state_action=Action.unknown
    ),
    RecordType.POST_OFFICE_LOCAL_MAIL: RecordInfo(
        ActivityType.other,
        "received new local mail",
        state_action=Action.unknown,
    ),
    RecordType.POST_OFFICE_OUT_OF_TOWN_MAIL: RecordInfo(
        ActivityType.other,
        "received new other cities' mail",
        state_action=Action.unknown,
    ),
    RecordType.ANTI_THEFT_ALARM: RecordInfo(
        ActivityType.tamper, "Tamper alert", state_action=Action.unknown
    ),
    RecordType.AUTOMATIC_LOCK_TIMEOUT: RecordInfo(
        ActivityType.locked, "Auto Lock", "auto_lock", Action.lock
    ),
    RecordType.UNLOCK_BUTTON: RecordInfo(
        ActivityType.unlocked, "unlock by unlock key", "button", Action.unlock
    ),
    RecordType.LOCK_BUTTON: RecordInfo(
        ActivityType.locked, "lock by lock key", "button", Action.lock
    ),
    RecordType.SYSTEM_LOCKED: RecordInfo(
        ActivityType.lockout,
        "System locked ( Caused by, for example: Using INVALID Passcode/Fingerprint/Card several times)",
        state_action=Action.unknown,
    ),
    RecordType.HOTEL_CARD_UNLOCK: RecordInfo(
        ActivityType.unlocked, "unlock by hotel card", "hotel_card", Action.unlock
    ),
    RecordType.HIGH_TEMPERATURE_UNLOCK: RecordInfo(
        ActivityType.unlocked,
        "unlocked due to the high temperature",
        "high_temperature",
        Action.unlock,
    ),
    RecordType.DELETED_CARD_UNLOCK: RecordInfo(
        ActivityType.unlock_failed,
        "Try to unlock with a deleted card",
        "card",
        state_action=Action.unknown,
    ),
    RecordType.LOCK_WITH_APP: RecordInfo(
        ActivityType.other, "Dead lock with APP", state_action=Action.unknown
    ),
    RecordType.LOCK_WITH_PASSWORD: RecordInfo(
        ActivityType.other, "Dead lock with passcode", state_action=Action.unknown
    ),
    RecordType.CAR_LEAVES: RecordInfo(
        ActivityType.other,
        "The car left (for parking lock)",
        state_action=Action.unknown,
    ),
    RecordType.REMOTE_CONTROL: RecordInfo(
        ActivityType.unlocked, "unlock with key fob", "key_fob", Action.unlock
    ),
    RecordType.QR_CODE_UNLOCK_SUCCESS: RecordInfo(
        ActivityType.unlocked,
        "unlock with QR code success",
        "qr_code",
        Action.unlock,
    ),
    RecordType.QR_CODE_UNLOCK_FAILED_EXPIRED: RecordInfo(
        ActivityType.unlock_failed,
        "Unlock with QR code failed, it's expired",
        "qr_code",
        state_action=Action.unknown,
    ),
    RecordType.OPEN_ANTI_LOCK: RecordInfo(
        ActivityType.other, "Double locked", state_action=Action.unknown
    ),
    RecordType.CLOSE_ANTI_LOCK: RecordInfo(
        ActivityType.other, "Cancel double lock", state_action=Action.unknown
    ),
    RecordType.QR_CODE_LOCK_SUCCESS: RecordInfo(
        ActivityType.locked, "Lock with QR code success", "qr_code", Action.lock
    ),
    RecordType.QR_CODE_UNLOCK_FAILED_LOCKED: RecordInfo(
        ActivityType.unlock_failed,
        "Lock with QR code failed, the lock is double locked",
        "qr_code",
        state_action=Action.unknown,
    ),
    RecordType.AUTOMATIC_UNLOCKING_NORMAL_OPEN_TIME: RecordInfo(
        ActivityType.unlocked,
        "auto unlock at passage mode",
        "passage_mode",
        Action.unlock,
    ),
    RecordType.DOOR_NOT_CLOSED_ALARM: RecordInfo(
        ActivityType.door_left_open, "Door left open"
    ),
    RecordType.UNLOCK_TIMEOUT: RecordInfo(
        ActivityType.unlock_failed, "Failed to unlock"
    ),
    RecordType.LOCKOUT_TIMEOUT: RecordInfo(ActivityType.lock_failed, "Failed to lock"),
    RecordType.THREE_D_FACE_UNLOCK_SUCCESS: RecordInfo(
        ActivityType.unlocked, "3D Face Unlock Success", "face", Action.unlock
    ),
    RecordType.THREE_D_FACE_UNLOCK_FAILED_LOCKED: RecordInfo(
        ActivityType.unlock_failed,
        "3D Face Unlock Failed (Locked)",
        "face",
        state_action=Action.unknown,
    ),
    RecordType.THREE_D_FACE_LOCK: RecordInfo(
        ActivityType.locked, "Locked via 3D Face", "face", Action.lock
    ),
    RecordType.THREE_D_FACE_RECOGNITION_FAILED_EXPIRED: RecordInfo(
        ActivityType.unlock_failed,
        "3D Face Recognition Failed (Expired)",
        "face",
        state_action=Action.unknown,
    ),
    RecordType.APP_AUTHORIZATION_BUTTON_UNLOCK_SUCCESS: RecordInfo(
        ActivityType.unlocked,
        "unlock by app authorization",
        "app_authorization",
    ),
    RecordType.GATEWAY_AUTHORIZATION_KEY_UNLOCK_SUCCESS: RecordInfo(
        ActivityType.unlocked,
        "unlock by remote authorization",
        "remote_authorization",
    ),
    RecordType.DUAL_AUTHENTICATION_BLUETOOTH_UNLOCK_SUCCESS: RecordInfo(
        ActivityType.other, "first user verified by Bluetooth, waiting for second user"
    ),
    RecordType.DUAL_AUTHENTICATION_PASSWORD_UNLOCK_SUCCESS: RecordInfo(
        ActivityType.other, "first user verified by passcode, waiting for second user"
    ),
    RecordType.DUAL_AUTHENTICATION_FINGERPRINT_UNLOCK_SUCCESS: RecordInfo(
        ActivityType.other,
        "first user verified by fingerprint, waiting for second user",
    ),
    RecordType.DUAL_AUTHENTICATION_IC_CARD_UNLOCK_SUCCESS: RecordInfo(
        ActivityType.other, "first user verified by IC card, waiting for second user"
    ),
    RecordType.DUAL_AUTHENTICATION_FACE_CARD_UNLOCK_SUCCESS: RecordInfo(
        ActivityType.other, "first user verified by face, waiting for second user"
    ),
    RecordType.DUAL_AUTHENTICATION_REMOTE_UNLOCK_SUCCESS: RecordInfo(
        ActivityType.other,
        "first user verified by wireless key, waiting for second user",
    ),
    RecordType.DUAL_AUTHENTICATION_PALM_VEIN_UNLOCK_SUCCESS: RecordInfo(
        ActivityType.other, "first user verified by palm vein, waiting for second user"
    ),
    RecordType.PALM_VEIN_UNLOCK_SUCCESS: RecordInfo(
        ActivityType.unlocked, "unlock by palm vein", "palm_vein"
    ),
    RecordType.PALM_VEIN_UNLOCK_FAILED_LOCKED: RecordInfo(
        ActivityType.unlocked, "unlock by palm vein", "palm_vein"
    ),
    RecordType.PALM_VEIN_ATRESIA: RecordInfo(
        ActivityType.locked, "lock by palm vein", "palm_vein"
    ),
    RecordType.PALM_VEIN_OPENING_FAILED_EXPIRED: RecordInfo(
        ActivityType.unlock_failed,
        "Palm vein unlock failed (expired or ineffective)",
        "palm_vein",
    ),
    RecordType.IC_CARD_UNLOCK_FAILED: RecordInfo(
        ActivityType.unlock_failed, "IC card unlock failed", "card"
    ),
    RecordType.ADMINISTRATOR_PASSWORD_UNLOCK: RecordInfo(
        ActivityType.unlocked, "unlock by admin passcode", "admin_passcode"
    ),
}


def record_info(record_type: int) -> RecordInfo | None:
    """Return metadata for a TTLock record type, or None if unknown."""
    try:
        key = RecordType(record_type)
    except ValueError:
        return None
    return RECORD_INFO.get(key)


class Event:
    """Event description for lock events."""

    def __init__(self, event_id: int):
        """Initialize from int event id."""
        self._value_ = event_id

    @property
    def _info(self) -> RecordInfo | None:
        return record_info(self._value_)

    @property
    def action(self) -> Action:
        """The action this event represents."""
        info = self._info
        if info is None or info.state_action is None:
            return Action.unknown
        return info.state_action

    @property
    def description(self) -> str:
        """A description of the event."""
        info = self._info
        return info.description if info else "unknown"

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

        info = record_info(v)
        if info is None or info.state_action is None:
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


_MAC_ADAPTER = TypeAdapter(str)
_BATTERY_ADAPTER = TypeAdapter(int | None)


class LockActivity(BaseModel):
    """A record TTLock pushed to the webhook, whatever its type or outcome.

    Parsed once for both consumers: `state_event` projects it into the stricter
    WebhookEvent when the record type is one the lock state understands and its
    state-only fields are valid. keyboardPwd is deliberately not a field, so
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
    # State-only fields, kept raw so activity still parses if they are missing
    # or malformed; `state_event` validates them for the state path.
    mac: Any = Field(None, alias="lockMac", exclude=True)
    battery_level: Any = Field(None, alias="electricQuantity", exclude=True)

    @field_validator("record_type", mode="before")
    @classmethod
    def _record_type_is_int(cls, value: Any) -> Any:
        """Keep Event.validate's strict int check for the state projection."""
        if not isinstance(value, int):
            raise TypeError("recordType must be an integer")
        return value

    @field_validator("operator")
    @classmethod
    def _clean_operator(cls, operator: str | None, info: ValidationInfo) -> str | None:
        """Hide a passcode sent as the name, and treat an empty name as none."""
        record_type = info.data.get("record_type")
        event = None if record_type is None else Event(record_type)
        return hide_passcode(operator, event) or None

    @property
    def state_event(self) -> WebhookEvent | None:
        """The lock-state view of this record, if the state path knows it."""
        info = record_info(self.record_type)
        if info is None or info.state_action is None:
            return None
        try:
            mac = _MAC_ADAPTER.validate_python(self.mac)
            battery_level = _BATTERY_ADAPTER.validate_python(self.battery_level)
        except ValidationError:
            return None
        return WebhookEvent.model_construct(
            id=self.lock_id,
            mac=mac,
            battery_level=battery_level,
            server_ts=self.server_time,
            lock_ts=self.lock_time,
            event=Event(self.record_type),
            user=self.operator,
            success=self.success,
        )

    @property
    def type(self) -> ActivityType:
        """What happened."""
        info = record_info(self.record_type)
        if info is None:
            return ActivityType.other
        if not self.success:
            if info.activity is ActivityType.unlocked:
                return ActivityType.unlock_failed
            if info.activity is ActivityType.locked:
                return ActivityType.lock_failed
        return info.activity

    @property
    def method(self) -> str | None:
        """How it happened, if the record type says."""
        info = record_info(self.record_type)
        return info.method if info else None

    @property
    def description(self) -> str:
        """A description of the record type."""
        info = record_info(self.record_type)
        return info.description if info else f"unknown record type {self.record_type}"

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
