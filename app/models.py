import base64
import re
from datetime import datetime
from typing import Annotated, Literal, Self
from urllib.parse import urlparse
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)


from .campus_units import DEPARTMENT_PROGRAMS, STAFF_PROGRAM


Status = Literal[
    "pending", "approved", "rejected", "cancelled", "checked_out", "completed"
]
Role = Literal["borrower", "admin"]
KeyState = Literal["awaiting_pickup", "unreturned", "overdue"]
ReviewCheck = Literal["clear", "overlap"]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


ContactName = Annotated[str, Field(min_length=1, max_length=80)]
ContactPhone = Annotated[
    str, Field(min_length=8, max_length=24, pattern=r"^\+?[0-9 ()-]+$")
]


class AcademicAffiliation(Input):
    department: str
    program: str
    year: int | None = Field(default=None, strict=True, ge=1, le=32767)
    class_name: str | None = Field(default=None, min_length=1, max_length=40)

    @model_validator(mode="after")
    def validate_program_and_year(self) -> Self:
        programs = DEPARTMENT_PROGRAMS.get(self.department)
        if programs is None:
            raise ValueError("請選擇有效的系所或單位")
        if self.program == STAFF_PROGRAM:
            if self.year is not None or self.class_name is not None:
                raise ValueError("教職員不需填寫年級與班級")
        elif self.program not in programs:
            raise ValueError("請選擇該系所提供的學制")
        elif self.year is None:
            raise ValueError("請填寫年級")
        return self


class Register(Input):
    name: ContactName
    phone: ContactPhone
    institutional_id: str = Field(pattern=r"^[A-Za-z0-9]{6,16}$")
    affiliation: AcademicAffiliation | None = None
    department: str | None = Field(default=None, min_length=1, max_length=100)

    @model_validator(mode="after")
    def require_affiliation_or_legacy_department(self) -> Self:
        if (self.affiliation is None) == (self.department is None):
            raise ValueError("請擇一提供系所／單位或完整的系所學制資料")
        return self


class ProfileUpdate(Input):
    name: ContactName | None = None
    phone: ContactPhone | None = None
    affiliation: AcademicAffiliation | None = None

    @field_validator("name", "phone", "affiliation")
    @classmethod
    def reject_null(cls, value):
        if value is None:
            raise ValueError("欄位不可空白")
        return value

    @model_validator(mode="after")
    def require_profile_change(self) -> Self:
        if (
            self.name is None
            and self.phone is None
            and self.affiliation is None
        ):
            raise ValueError("請提供要更新的基本資料")
        return self


class Verify(Input):
    institutional_id: str = Field(pattern=r"^[A-Za-z0-9]{6,16}$")


class ReservationCreate(Input):
    room_id: UUID
    starts_at: datetime
    ends_at: datetime
    purpose: str = Field(min_length=1, max_length=500)
    attendees: int = Field(ge=1, le=1000)
    mode: Literal["immediate", "scheduled"]
    request_id: UUID

    @field_validator("starts_at", "ends_at")
    @classmethod
    def aware(cls, value):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("時間必須包含時區")
        return value


class StatusChange(Input):
    status: Status
    reason: str | None = Field(default=None, max_length=500)
    # Approving may also reject the pending requests it overlaps.
    reject_ids: list[UUID] = Field(default_factory=list, max_length=100)
    reject_reason: str | None = Field(default=None, max_length=500)


class BatchSelection(Input):
    reservation_ids: set[UUID] = Field(min_length=1)


class BatchReject(BatchSelection):
    reason: str = Field(min_length=1, max_length=500)


class UserChange(Input):
    suspended: bool


class RoomCreate(Input):
    """A classroom added by an admin; same limits as scripts/import_rooms.py."""

    code: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")
    name: str = Field(min_length=1, max_length=100)
    building: str = Field(min_length=1, max_length=100)
    floor: int = Field(ge=-20, le=100, strict=True)
    # None: the school has not provided it yet.
    capacity: int | None = Field(default=None, ge=1, le=1000, strict=True)
    equipment: list[str] = Field(default_factory=list, max_length=20)
    # Optional: the room page shows the building and floor anyway.
    location_text: str = Field(default="", max_length=1000)
    active: bool = Field(default=True, strict=True)

    @field_validator("code")
    @classmethod
    def upper_code(cls, value: str) -> str:
        # Campus codes are upper case (INS203); floor plans match on them.
        return value.upper()

    @field_validator("equipment")
    @classmethod
    def valid_equipment(cls, value: list[str]) -> list[str]:
        items = [item.strip() for item in value]
        if len(set(items)) != len(items) or any(
            not item or len(item) > 80 for item in items
        ):
            raise ValueError("設備名稱不可空白、重複或超過 80 字")
        return items


class RoomAvailabilityChange(Input):
    active: bool = Field(strict=True)


class ViolationCreate(Input):
    user_id: UUID
    reservation_id: UUID | None = None
    points: int = Field(ge=1, le=3)
    reason: str = Field(min_length=2, max_length=500)


class ViolationResolve(Input):
    resolved: Literal[True]


def validate_push_endpoint(endpoint: str) -> str:
    parsed = urlparse(endpoint)
    host = (parsed.hostname or "").lower()
    allowed = (
        host == "fcm.googleapis.com"
        or host == "updates.push.services.mozilla.com"
        or host == "web.push.apple.com"
        or host.endswith(".push.apple.com")
        or host.endswith(".notify.windows.com")
    )
    if (
        not allowed
        or parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or parsed.port not in {None, 443}
        or parsed.fragment
        or not parsed.path
        or parsed.path == "/"
    ):
        raise ValueError("不支援的推播端點")
    return endpoint


class PushKeys(Input):
    p256dh: str
    auth: str

    @field_validator("p256dh", "auth")
    @classmethod
    def valid_key(cls, value, info):
        if not re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", value):
            raise ValueError("推播金鑰格式錯誤")
        decoded = base64.urlsafe_b64decode(value + "=" * ((-len(value)) % 4))
        if info.field_name == "p256dh" and (
            len(decoded) != 65 or decoded[0] != 4
        ):
            raise ValueError("p256dh 必須為 P-256 公鑰")
        if info.field_name == "auth" and len(decoded) != 16:
            raise ValueError("auth 金鑰須為 16 bytes")
        return value


class PushSubscription(Input):
    endpoint: str = Field(max_length=2048)
    keys: PushKeys
    expirationTime: int | None = None

    @field_validator("endpoint")
    @classmethod
    def safe_endpoint(cls, value):
        return validate_push_endpoint(value)


class PushDelete(Input):
    endpoint: str = Field(max_length=2048)
