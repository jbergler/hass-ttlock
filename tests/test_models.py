from datetime import datetime, timedelta

from pydantic import BaseModel, ValidationError
import pytest

from custom_components.ttlock.models import (
    AccessLevel,
    ActivityType,
    Card,
    CardType,
    EpochMs,
    Features,
    Fingerprint,
    Lock,
    LockActivity,
    LockSummary,
    OnOff,
    PassageModeConfig,
    Passcode,
    WebhookEvent,
)

from .const import WEBHOOK_UNLOCK_10AM_UTC


class TestEpochMs:
    class model_under_test(BaseModel):
        ts: EpochMs

    @pytest.mark.parametrize(
        ("epoch", "tz", "day", "hour"),
        [
            (1675400802000, "Europe/Amsterdam", 5, 6),
            (1675400802000, "Pacific/Auckland", 5, 18),
            (1675400802000, "America/Los_Angeles", 4, 21),
            (1682244497000, "Europe/Amsterdam", 7, 12),
            (1682244497000, "Pacific/Auckland", 7, 22),
            (1682244497000, "America/Los_Angeles", 7, 3),
        ],
    )
    async def test_with_tz(self, hass, epoch, tz, day, hour):
        await hass.config.async_set_time_zone(tz)
        ts = self.model_under_test(ts=epoch).ts
        assert ts.isoweekday() == day
        assert ts.hour == hour


class TestPassageModeConfig:
    def test_passage_mode(self):
        parsed = PassageModeConfig.model_validate(
            {
                "autoUnlock": 2,
                "isAllDay": 2,
                "endDate": 1200,
                "weekDays": [1, 2, 3, 4, 5, 6, 7],
                "passageMode": 1,
                "startDate": 420,
            }
        )
        assert parsed.enabled
        assert not parsed.all_day
        assert not parsed.auto_unlock

    def test_null_start_end_date(self):
        parsed = PassageModeConfig.model_validate(
            {
                "autoUnlock": 2,
                "isAllDay": 1,
                "endDate": None,
                "weekDays": [1, 2, 3, 4, 5, 6, 7],
                "passageMode": 2,
                "startDate": None,
            }
        )
        assert parsed.start_minute == 0
        assert parsed.end_minute == 0


class TestFeatures:
    @pytest.fixture
    def features(self, feature_value):
        return Features.from_feature_value(feature_value)

    @pytest.mark.parametrize(
        ("feature_value", "expected"),
        [
            (
                "10C2F44754CF5F7",
                (
                    Features.lock_remotely,
                    Features.unlock_via_gateway,
                    Features.passage_mode,
                    Features.wifi,
                    Features.door_sensor,
                ),
            ),
            (
                "F44354CD5F3",
                (
                    Features.lock_remotely,
                    Features.unlock_via_gateway,
                    Features.passage_mode,
                ),
            ),
        ],
    )
    def test_flags(self, features: Features, expected):
        for feature in Features:
            assert (feature in features) == (feature in expected)


class TestPasscode:
    def test_permanent_code(self):
        code = Passcode.model_validate(
            {
                "endDate": 0,
                "sendDate": 1690412306000,
                "keyboardPwdId": 311183184,
                "nickName": "Person A",
                "keyboardPwdType": 2,
                "lockId": 4567,
                "keyboardPwdVersion": 4,
                "isCustom": 0,
                "keyboardPwdName": "Person A",
                "keyboardPwd": "1234",
                "startDate": 1690408800000,
                "senderUsername": "some@email.com",
                "receiverUsername": "",
                "status": 1,
            }
        )
        assert code.expired is False

    @pytest.mark.parametrize(
        ("offset", "expired"),
        [
            (timedelta(weeks=-1), True),
            (timedelta(weeks=1), False),
        ],
    )
    def test_temporary_code(self, offset, expired):
        code = Passcode.model_validate(
            {
                "startDate": 1690408800000,
                "endDate": round((datetime.now() + offset).timestamp() * 1000),
                "keyboardPwdId": 311183184,
                "keyboardPwdType": 3,
                "keyboardPwdName": "Person A",
                "keyboardPwd": "1234",
            }
        )
        assert code.expired == expired

    def test_friday_code(self):
        """Test Friday-specific passcode (type 12)."""
        code = Passcode.model_validate(
            {
                "endDate": 1704495600000,
                "sendDate": 1704314923000,
                "keyboardPwdId": 398584274,
                "nickName": "Test User",
                "keyboardPwdType": 12,
                "lockId": 12345,
                "keyboardPwdVersion": 4,
                "isCustom": 0,
                "keyboardPwdName": "Friday Code",
                "keyboardPwd": "123456",
                "startDate": 1704456000000,
                "senderUsername": "test@example.com",
                "receiverUsername": "",
                "status": 2,
            }
        )
        assert code.expired is True  # endDate 1704495600000 is in the past

    @pytest.mark.parametrize(
        ("passcode_type", "offset", "expired"),
        [
            (8, timedelta(weeks=-1), True),  # Monday
            (9, timedelta(weeks=1), False),  # Tuesday
            (10, timedelta(weeks=-1), True),  # Wednesday
            (11, timedelta(weeks=1), False),  # Thursday
            (12, timedelta(weeks=-1), True),  # Friday
            (13, timedelta(weeks=1), False),  # Saturday
            (14, timedelta(weeks=-1), True),  # Sunday
            (1, timedelta(weeks=-1), True),  # One-time
            (4, timedelta(weeks=1), False),  # Cyclic
            (5, timedelta(weeks=-1), True),  # Weekend cyclic
            (7, timedelta(weeks=1), False),  # Workday cyclic
        ],
    )
    def test_time_bounded_codes(self, passcode_type, offset, expired):
        """Test day-specific and other time-bounded passcodes."""
        code = Passcode.model_validate(
            {
                "startDate": 1690408800000,
                "endDate": round((datetime.now() + offset).timestamp() * 1000),
                "keyboardPwdId": 311183184,
                "keyboardPwdType": passcode_type,
                "keyboardPwdName": "Test Code",
                "keyboardPwd": "1234",
            }
        )
        assert code.expired == expired


# All the required fields
MINIMAL_LOCK = {
    "lockId": 1,
    "lockName": "A Lock",
    "lockAlias": "My Lock",
    "lockMac": "00:00:00:00:00:0",
    "date": 0,
    "adminPwd": "1234",
}


class TestLock:
    def test_basic_lock(self):
        lock = Lock.model_validate(
            {
                **MINIMAL_LOCK,
                "lockId": 123,
            }
        )
        assert lock.id == 123

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (1, OnOff.on),
            (2, OnOff.off),
        ],
    )
    def test_lock_sound(self, value, expected):
        lock = Lock.model_validate(
            {
                **MINIMAL_LOCK,
                "lockSound": value,
            }
        )
        assert lock.lockSound == expected


class TestCard:
    def test_permanent_card_has_no_dates(self):
        card = Card.model_validate(
            {
                "cardId": 1,
                "cardName": "Permanent",
                "cardType": 1,
                "startDate": 0,
                "endDate": 0,
            }
        )
        assert card.type == CardType.normal
        assert card.start_date is None
        assert card.end_date is None
        assert card.expired is False

    def test_expired_card(self):
        past = int((datetime.now() - timedelta(days=1)).timestamp() * 1000)
        card = Card.model_validate({"cardId": 1, "endDate": past})
        assert card.expired is True

    def test_active_card_not_expired(self):
        future = int((datetime.now() + timedelta(days=1)).timestamp() * 1000)
        card = Card.model_validate({"cardId": 1, "endDate": future})
        assert card.expired is False


class TestFingerprint:
    def test_permanent_fingerprint_has_no_dates(self):
        fingerprint = Fingerprint.model_validate(
            {
                "fingerprintId": 1,
                "fingerprintName": "Permanent",
                "fingerprintType": 1,
                "startDate": 0,
                "endDate": 0,
            }
        )
        assert fingerprint.start_date is None
        assert fingerprint.end_date is None
        assert fingerprint.expired is False

    def test_expired_fingerprint(self):
        past = int((datetime.now() - timedelta(days=1)).timestamp() * 1000)
        fingerprint = Fingerprint.model_validate({"fingerprintId": 1, "endDate": past})
        assert fingerprint.expired is True


class TestLockSummary:
    def _summary(self, **overrides):
        data = {
            "lockId": 1,
            "lockAlias": "Front Door",
            "lockMac": "00:00:00:00:00:00",
            "hasGateway": 0,
            "featureValue": "0",
        }
        data.update(overrides)
        return LockSummary.model_validate(data)

    def test_connectable_via_gateway(self):
        assert self._summary(hasGateway=1).connectable is True

    def test_connectable_via_wifi(self):
        assert self._summary(featureValue=f"{2**56:X}").connectable is True

    def test_not_connectable_without_gateway_or_wifi(self):
        assert self._summary(hasGateway=0, featureValue="0").connectable is False

    def test_mac_is_upper_cased(self):
        """HA matches BLE on upper-case MACs; the cloud isn't consistent about case."""
        assert self._summary(lockMac="16:72:4c:cc:01:c4").mac == "16:72:4C:CC:01:C4"

    def test_lock_data_is_parsed_when_present(self):
        """lock/list is the only endpoint that returns the BLE credential blob."""
        assert self._summary(lockData="Ax9dQ0pF").lockData == "Ax9dQ0pF"

    def test_lock_data_is_none_when_absent(self):
        """Older accounts and trimmed fixtures omit it - that must not be fatal."""
        assert self._summary().lockData is None

    def test_lock_version_tolerates_mixed_wire_types(self):
        """v3/key/list's lockVersion carries strings and bools alongside ints.

        `logoUrl` is a string (often empty) and `showAdminKbpwdFlag` a bool;
        the lock/detail-shaped `dict[str, int]` typing raised ValidationError
        against the real response until this was widened. Fixture mirrors a
        captured payload.
        """
        summary = self._summary(
            lockVersion={
                "groupId": 10,
                "logoUrl": "",
                "orgId": 34,
                "protocolType": 5,
                "protocolVersion": 3,
                "scene": 2,
                "showAdminKbpwdFlag": True,
            }
        )
        assert summary.lockVersion is not None
        assert summary.lockVersion["protocolType"] == 5
        assert summary.lockVersion["logoUrl"] == ""
        assert summary.lockVersion["showAdminKbpwdFlag"] is True


class TestAccessLevel:
    def test_top_admin_is_owner(self):
        """userType=110301 on the authenticated account's own ekey."""
        assert AccessLevel.from_ekey("110301", 0) is AccessLevel.OWNER
        assert AccessLevel.from_ekey("110301", 1) is AccessLevel.OWNER

    def test_authorized_shared_key(self):
        """Common ekey (userType=110302) promoted with keyRight=1."""
        assert AccessLevel.from_ekey("110302", 1) is AccessLevel.AUTHORIZED

    def test_plain_shared_key_is_member(self):
        """keyRight=0 on a common ekey is the default share."""
        assert AccessLevel.from_ekey("110302", 0) is AccessLevel.MEMBER

    def test_unknown_user_type_falls_back_to_shared(self):
        """A new TTLock userType value must not misclassify as OWNER."""
        assert AccessLevel.from_ekey("999999", 0) is AccessLevel.MEMBER
        assert AccessLevel.from_ekey("999999", 1) is AccessLevel.AUTHORIZED

    def test_can_admin(self):
        """OWNER and AUTHORIZED can admin; MEMBER cannot."""
        assert AccessLevel.OWNER.can_admin is True
        assert AccessLevel.AUTHORIZED.can_admin is True
        assert AccessLevel.MEMBER.can_admin is False


class TestLockSummaryAccess:
    """access_level/remote_unlock_enabled derived from ekey record."""

    def _summary(self, **overrides):
        data = {
            "lockId": 1,
            "lockAlias": "Front Door",
            "lockMac": "00:00:00:00:00:00",
            "hasGateway": 1,
            "featureValue": "0",
        }
        data.update(overrides)
        return LockSummary.model_validate(data)

    def test_owner_from_user_type(self):
        assert (
            self._summary(userType="110301", keyRight=0).access_level
            is AccessLevel.OWNER
        )

    def test_member_default(self):
        """No userType (older summaries) classifies as MEMBER - never OWNER."""
        assert self._summary().access_level is AccessLevel.MEMBER

    def test_authorized_from_key_right(self):
        assert (
            self._summary(userType="110302", keyRight=1).access_level
            is AccessLevel.AUTHORIZED
        )

    def test_remote_unlock_enabled_matches_wire_value(self):
        """remoteEnable is 1=yes, 2=no on the API; default is 2."""
        assert self._summary(remoteEnable=1).remote_unlock_enabled is True
        assert self._summary(remoteEnable=2).remote_unlock_enabled is False
        assert self._summary().remote_unlock_enabled is False

    def test_is_valid_now_unbounded_is_always_valid(self):
        """startDate=0 and endDate=0 mean 'unbounded on that side'."""
        assert self._summary(startDate=0, endDate=0).is_valid_now(
            1_700_000_000_000
        ) == (
            True,
            None,
        )

    def test_is_valid_now_before_start(self):
        valid, reason = self._summary(startDate=2_000_000_000_000).is_valid_now(
            1_000_000_000_000
        )
        assert valid is False
        assert reason == "shared_lock_not_yet_valid"

    def test_is_valid_now_after_end(self):
        valid, reason = self._summary(endDate=1_000_000_000_000).is_valid_now(
            2_000_000_000_000
        )
        assert valid is False
        assert reason == "shared_lock_expired"

    def test_is_valid_now_frozen_shadows_window(self):
        """Frozen beats everything: don't claim the window excluded the user."""
        valid, reason = self._summary(
            keyStatus="110405", startDate=0, endDate=0
        ).is_valid_now(1_700_000_000_000)
        assert valid is False
        assert reason == "shared_lock_frozen"

    def test_is_frozen_matches_wire_status(self):
        assert self._summary(keyStatus="110405").is_frozen is True
        assert self._summary(keyStatus="110401").is_frozen is False
        assert self._summary().is_frozen is False


def test_a_passcode_record_can_have_no_username():
    event = WebhookEvent.model_validate(
        {**WEBHOOK_UNLOCK_10AM_UTC, "recordType": 4, "username": None}
    )

    assert event.user is None


# A literal copy of the agreed mapping, deliberately not derived from
# the implementation: (record types, type when successful, method).
ACTIVITY_ROWS: list[tuple[tuple[int, ...], str, str | None]] = [
    ((1,), "unlocked", "app"),
    ((4,), "unlocked", "passcode"),
    ((7,), "unlocked", "card"),
    ((8,), "unlocked", "fingerprint"),
    ((9,), "unlocked", "wrist_strap"),
    ((10,), "unlocked", "mechanical_key"),
    ((12,), "unlocked", "gateway"),
    ((46,), "unlocked", "button"),
    ((49,), "unlocked", "hotel_card"),
    ((50,), "unlocked", "high_temperature"),
    ((55,), "unlocked", "key_fob"),
    ((57,), "unlocked", "qr_code"),
    ((63,), "unlocked", "passage_mode"),
    ((67,), "unlocked", "face"),
    ((75,), "unlocked", "app_authorization"),
    ((76,), "unlocked", "remote_authorization"),
    ((84, 85), "unlocked", "palm_vein"),
    ((92,), "unlocked", "admin_passcode"),
    ((11,), "locked", "app"),
    ((33,), "locked", "fingerprint"),
    ((34,), "locked", "passcode"),
    ((35,), "locked", "card"),
    ((36,), "locked", "mechanical_key"),
    ((45,), "locked", "auto_lock"),
    ((47,), "locked", "button"),
    ((61,), "locked", "qr_code"),
    ((69,), "locked", "face"),
    ((86,), "locked", "palm_vein"),
    ((51, 91), "unlock_failed", "card"),
    ((58, 62), "unlock_failed", "qr_code"),
    ((65,), "unlock_failed", None),
    ((68, 71), "unlock_failed", "face"),
    ((88,), "unlock_failed", "palm_vein"),
    ((66,), "lock_failed", None),
    ((30,), "door_closed", "door_sensor"),
    ((31,), "door_opened", "door_sensor"),
    ((32,), "door_opened", "inside_handle"),
    ((64,), "door_left_open", None),
    ((29, 44), "tamper", None),
    ((48,), "lockout", None),
    ((5, 6, 37, 42, 43, 52, 53, 54, 59, 60), "other", None),
    ((77, 78, 79, 80, 81, 82, 83), "other", None),
]
ACTIVITY_MAPPING = [
    (code, activity_type, method)
    for codes, activity_type, method in ACTIVITY_ROWS
    for code in codes
]

ACTIVITY_DESCRIPTIONS = {
    5: "parking lock raised",
    6: "parking lock lowered",
    64: "Door left open",
    65: "Failed to unlock",
    66: "Failed to lock",
    75: "unlock by app authorization",
    76: "unlock by remote authorization",
    77: "first user verified by Bluetooth, waiting for second user",
    78: "first user verified by passcode, waiting for second user",
    79: "first user verified by fingerprint, waiting for second user",
    80: "first user verified by IC card, waiting for second user",
    81: "first user verified by face, waiting for second user",
    82: "first user verified by wireless key, waiting for second user",
    83: "first user verified by palm vein, waiting for second user",
    84: "unlock by palm vein",
    85: "unlock by palm vein",
    86: "lock by palm vein",
    88: "Palm vein unlock failed (expired or ineffective)",
    91: "IC card unlock failed",
    92: "unlock by admin passcode",
}


class TestLockActivity:
    def _activity(self, **overrides) -> LockActivity:
        return LockActivity.model_validate({**WEBHOOK_UNLOCK_10AM_UTC, **overrides})

    def test_activity_types(self):
        assert {str(member) for member in ActivityType} == {
            "unlocked",
            "locked",
            "unlock_failed",
            "lock_failed",
            "door_opened",
            "door_closed",
            "door_left_open",
            "tamper",
            "lockout",
            "other",
        }

    @pytest.mark.parametrize(("code", "expected", "method"), ACTIVITY_MAPPING)
    def test_successful_record(self, code, expected, method):
        activity = self._activity(recordType=code, success=1)

        assert activity.success is True
        assert activity.type == expected
        assert activity.method == method
        assert not activity.description.startswith("unknown")

    @pytest.mark.parametrize(("code", "expected", "method"), ACTIVITY_MAPPING)
    def test_failed_record(self, code, expected, method):
        """A failure only changes the type of unlocked and locked records."""
        failed = {"unlocked": "unlock_failed", "locked": "lock_failed"}

        activity = self._activity(recordType=code, success=0)

        assert activity.success is False
        assert activity.type == failed.get(expected, expected)
        assert activity.method == method

    @pytest.mark.parametrize("success", [0, 1])
    def test_unknown_record_type(self, success):
        activity = self._activity(
            recordType=9999, recordTypeFromLock=123, success=success
        )

        assert activity.type is ActivityType.other
        assert activity.method is None
        assert activity.record_type == 9999
        assert activity.record_type_from_lock == 123
        assert activity.description == "unknown record type 9999"

    @pytest.mark.parametrize("code", range(77, 84))
    @pytest.mark.parametrize("success", [0, 1])
    def test_first_of_two_users_is_not_an_unlock(self, code, success):
        activity = self._activity(recordType=code, success=success)

        assert activity.type is ActivityType.other

    @pytest.mark.parametrize(("code", "expected"), ACTIVITY_DESCRIPTIONS.items())
    def test_description_of_types_the_lock_state_ignores(self, code, expected):
        assert self._activity(recordType=code).description == expected

    def test_description_is_shared_with_the_lock_state(self):
        assert self._activity(recordType=8).description == "unlock by fingerprint"

    @pytest.mark.parametrize("code", [4, 34])
    def test_passcode_as_name_is_hidden(self, code):
        activity = self._activity(recordType=code, username="123456")

        assert activity.operator == "Unknown"
        assert "123456" not in repr(activity)

    def test_passcode_is_hidden_whatever_the_field_order(self):
        record = {**WEBHOOK_UNLOCK_10AM_UTC, "username": "123456"}
        del record["recordType"]

        activity = LockActivity.model_validate({**record, "recordType": 4})

        assert activity.operator == "Unknown"

    @pytest.mark.parametrize(
        ("code", "name"),
        [(7, "123456"), (92, "123456"), (9999, "123456"), (4, "Person A"), (4, "123")],
    )
    def test_other_names_are_kept(self, code, name):
        assert self._activity(recordType=code, username=name).operator == name

    @pytest.mark.parametrize("code", [4, 7])
    @pytest.mark.parametrize("name", ["", None])
    def test_empty_name_is_none(self, code, name):
        assert self._activity(recordType=code, username=name).operator is None

    def test_optional_fields_can_be_missing(self):
        record = {**WEBHOOK_UNLOCK_10AM_UTC}
        record.pop("username")
        record.pop("recordTypeFromLock", None)

        activity = LockActivity.model_validate(record)

        assert activity.operator is None
        assert activity.record_type_from_lock is None

    @pytest.mark.parametrize(
        "field", ["lockId", "recordType", "success", "lockDate", "serverDate"]
    )
    def test_required_fields(self, field):
        record = {**WEBHOOK_UNLOCK_10AM_UTC}
        del record[field]

        with pytest.raises(ValidationError):
            LockActivity.model_validate(record)

    def test_keyboard_pwd_does_not_survive_parsing(self):
        activity = self._activity(recordType=4, keyboardPwd="86420975")

        assert "86420975" not in repr(activity)
        assert "86420975" not in activity.model_dump_json()
        assert "86420975" not in str(vars(activity))
        assert not activity.model_extra
        assert not hasattr(activity, "keyboardPwd")

    @pytest.mark.parametrize("seconds", [0, 90, -90])
    def test_age(self, seconds):
        """Negative when the lock's clock is ahead."""
        activity = self._activity(
            lockDate=1682244497000, serverDate=1682244497000 + seconds * 1000
        )

        assert activity.age == timedelta(seconds=seconds)

    async def test_age_across_a_clock_change(self, hass):
        """Clocks in Amsterdam went forward at 01:00 UTC on 26 March 2023."""
        await hass.config.async_set_time_zone("Europe/Amsterdam")
        change = 1679792400000

        activity = self._activity(lockDate=change - 60_000, serverDate=change + 60_000)

        assert activity.age == timedelta(minutes=2)
