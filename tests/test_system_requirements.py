"""System tests for FR-001～FR-012 and NFR-001/002/006.

Each test is named after its case in the STD (測試文件): test_fr_tcXXX is
CRS-FR-TC-XXX and test_nfr_tcXXX is CRS-NFR-TC-XXX, so a failure here
points straight at the requirement it breaks. The clock is fixed at
2026-10-12 10:00 (Taipei), so "tomorrow" below means 2026-10-13.
"""

import time
from datetime import datetime
from uuid import UUID

import pytest

from tests.harness import ROOM_ID, booking_payload

pytestmark = pytest.mark.asyncio

TOMORROW = "2026-10-13"
ROOM_CAPACITY = 48  # ENG-201 in supabase/seed.sql


def at(clock_time: str, day: str = TOMORROW) -> str:
    return f"{day}T{clock_time}:00+08:00"


async def book(api, auth, user, start="10:00", end="12:00", **changes):
    return await api.post(
        "/api/reservations",
        headers=auth.headers(user),
        json=booking_payload(start=at(start), end=at(end), **changes),
    )


async def booked(api, auth, user, start="10:00", end="12:00", **changes):
    response = await book(api, auth, user, start, end, **changes)
    assert response.status_code == 201, response.text
    return response.json()


async def set_status(api, auth, user, reservation_id, status, **extra):
    return await api.patch(
        f"/api/reservations/{reservation_id}/status",
        headers=auth.headers(user),
        json={"status": status, **extra},
    )


async def status_of(api, auth, user, reservation_id):
    response = await api.get(
        f"/api/reservations/{reservation_id}", headers=auth.headers(user)
    )
    assert response.status_code == 200, response.text
    return response.json()["status"]


async def room_available(api, start, end, **params):
    response = await api.get(
        "/api/rooms/availability",
        params={"start": at(start), "end": at(end), **params},
    )
    assert response.status_code == 200, response.text
    return {item["id"]: item["available"] for item in response.json()["items"]}


async def add_violation_points(db, user, admin, points):
    await db.execute(
        """INSERT INTO violations(user_id,points,reason,resolved,created_by)
           VALUES($1,$2,'系統測試違規',false,$3)""",
        UUID(user["id"]),
        points,
        UUID(admin["id"]),
    )


# FR-001 角色權限


async def test_fr_tc001_borrower_cannot_open_admin_pages(api, auth, borrower):
    for path in (
        "/api/admin/users",
        "/api/admin/violations",
        "/api/admin/rooms",
    ):
        response = await api.get(path, headers=auth.headers(borrower))
        assert response.status_code == 403, path


async def test_fr_tc002_admin_can_open_admin_pages(api, auth, admin):
    for path in (
        "/api/admin/users",
        "/api/admin/violations",
        "/api/admin/rooms",
    ):
        response = await api.get(path, headers=auth.headers(admin))
        assert response.status_code == 200, path


# FR-002 首次登入建檔


def onboarding(**changes):
    return {
        "name": "王小明",
        "phone": "0912345678",
        "department": "資訊工程學系",
        "institutional_id": "01357149",
        **changes,
    }


async def test_fr_tc003_first_login_creates_a_verified_profile(api, auth):
    user = auth.add_user("first-login@email.ntou.edu.tw")
    headers = auth.headers(user)
    identity = await api.get("/api/auth/identity", headers=headers)
    assert identity.json()["onboarding_required"] is True

    created = await api.post(
        "/api/auth/register", headers=headers, json=onboarding()
    )
    assert created.status_code == 201, created.text
    profile = created.json()
    assert profile["email"] == "first-login@email.ntou.edu.tw"
    assert profile["verified"] and profile["role"] == "borrower"

    # Logging in again no longer asks for the onboarding form.
    identity = await api.get("/api/auth/identity", headers=headers)
    assert identity.json()["onboarding_required"] is False


@pytest.mark.parametrize(
    "field,value",
    [
        ("phone", "0912345"),  # 7 碼，低於下限 8
        ("phone", "09123abc78"),  # 含英文
        ("institutional_id", "01357"),  # 5 碼，低於下限 6
        ("institutional_id", "A" * 17),  # 17 碼，超過上限 16
        ("institutional_id", "0135-149"),  # 含符號
        ("name", "   "),  # 空白
    ],
)
async def test_fr_tc004_onboarding_rejects_bad_formats(
    api, db, auth, field, value
):
    user = auth.add_user("bad-format@email.ntou.edu.tw")
    response = await api.post(
        "/api/auth/register",
        headers=auth.headers(user),
        json=onboarding(**{field: value}),
    )
    assert response.status_code == 422, response.text
    assert await db.fetchval("SELECT count(*) FROM profiles") == 0


# FR-003 查詢可用教室 / FR-016 重疊判定


async def test_fr_tc005_search_marks_an_approved_room_unavailable(
    api, auth, borrower, admin
):
    reservation = await booked(api, auth, borrower)
    approved = await set_status(api, auth, admin, reservation["id"], "approved")
    assert approved.status_code == 200, approved.text

    rooms = await room_available(
        api,
        "10:00",
        "12:00",
        building="工學院",
        capacity=30,
        equipment="投影機",
    )
    assert rooms == {str(ROOM_ID): False}


async def test_fr_tc006_back_to_back_slot_is_still_available(
    api, auth, borrower, admin
):
    reservation = await booked(api, auth, borrower)
    await set_status(api, auth, admin, reservation["id"], "approved")
    assert (await room_available(api, "12:00", "13:00"))[str(ROOM_ID)] is True
    assert (await room_available(api, "11:59", "13:00"))[str(ROOM_ID)] is False


# FR-004 提出借用申請


async def test_fr_tc007_new_request_is_pending(api, auth, borrower):
    reservation = await booked(
        api, auth, borrower, "14:00", "16:00", attendees=20, purpose="讀書會"
    )
    assert reservation["status"] == "pending"


@pytest.mark.parametrize(
    "end,accepted",
    [
        ("09:29", False),  # 29 分鐘
        ("09:30", True),  # 30 分鐘
        ("17:00", True),  # 8 小時
        ("17:01", False),  # 8 小時 1 分
    ],
)
async def test_fr_tc008_booking_length_boundaries(
    api, auth, borrower, end, accepted
):
    response = await book(api, auth, borrower, "09:00", end)
    if accepted:
        assert response.status_code == 201, response.text
    else:
        assert response.status_code == 422
        assert response.json()["detail"] == "借用時間須為 30 分鐘至 8 小時"


@pytest.mark.parametrize(
    "attendees,accepted",
    [(ROOM_CAPACITY, True), (ROOM_CAPACITY + 1, False)],
)
async def test_fr_tc009_attendees_cannot_exceed_capacity(
    api, auth, borrower, attendees, accepted
):
    response = await book(api, auth, borrower, attendees=attendees)
    if accepted:
        assert response.status_code == 201, response.text
    else:
        assert response.status_code == 422
        assert response.json()["detail"] == "借用人數超過教室容量"


@pytest.mark.parametrize(
    "start,end,accepted",
    [
        ("07:30", "09:00", False),
        ("08:00", "09:00", True),
        ("21:00", "22:00", True),
        ("21:30", "22:30", False),
    ],
)
async def test_fr_tc010_only_within_opening_hours(
    api, auth, borrower, start, end, accepted
):
    response = await book(api, auth, borrower, start, end)
    if accepted:
        assert response.status_code == 201, response.text
    else:
        assert response.status_code == 422
        assert response.json()["detail"] == "教室開放時間為同日 08:00–22:00"


async def test_fr_tc011_taken_slot_can_still_be_requested(
    api, auth, borrower, other_borrower, admin
):
    taken = await booked(api, auth, other_borrower)
    await set_status(api, auth, admin, taken["id"], "approved")
    reservation = await booked(api, auth, borrower)
    assert reservation["status"] == "pending"


# FR-005 審核借用申請 / FR-018 核准衝突


async def test_fr_tc012_admin_approves_a_request(api, auth, borrower, admin):
    reservation = await booked(api, auth, borrower)
    response = await set_status(api, auth, admin, reservation["id"], "approved")
    assert response.status_code == 200, response.text
    assert await status_of(api, auth, borrower, reservation["id"]) == "approved"


@pytest.mark.parametrize(
    "reason,accepted", [("", False), ("滿", False), ("時段已有活動", True)]
)
async def test_fr_tc013_rejecting_needs_a_reason(
    api, auth, borrower, admin, reason, accepted
):
    reservation = await booked(api, auth, borrower)
    response = await set_status(
        api, auth, admin, reservation["id"], "rejected", reason=reason
    )
    if accepted:
        assert response.status_code == 200, response.text
        assert (
            await status_of(api, auth, borrower, reservation["id"])
            == "rejected"
        )
    else:
        assert response.status_code == 422
        assert response.json()["detail"] == "拒絕申請須填寫理由"
        assert (
            await status_of(api, auth, borrower, reservation["id"]) == "pending"
        )


async def test_fr_tc014_second_overlapping_approval_fails(
    api, auth, borrower, other_borrower, admin
):
    first = await booked(api, auth, borrower)
    second = await booked(api, auth, other_borrower, "11:00", "13:00")
    assert (
        await set_status(api, auth, admin, first["id"], "approved")
    ).status_code == 200

    response = await set_status(api, auth, admin, second["id"], "approved")
    assert response.status_code == 409
    assert response.json()["detail"] == "此教室時段已被核准借用"
    assert await status_of(api, auth, other_borrower, second["id"]) == "pending"


# FR-006 修改借用狀態


async def test_fr_tc015_admin_cancels_an_approved_booking(
    api, auth, borrower, admin
):
    reservation = await booked(api, auth, borrower)
    await set_status(api, auth, admin, reservation["id"], "approved")
    response = await set_status(
        api, auth, admin, reservation["id"], "cancelled"
    )
    assert response.status_code == 200, response.text
    assert (
        await status_of(api, auth, borrower, reservation["id"]) == "cancelled"
    )


async def test_fr_tc016_rejected_booking_cannot_be_approved(
    api, auth, borrower, admin
):
    reservation = await booked(api, auth, borrower)
    await set_status(
        api, auth, admin, reservation["id"], "rejected", reason="時段已有活動"
    )
    response = await set_status(api, auth, admin, reservation["id"], "approved")
    assert response.status_code == 409
    assert response.json()["detail"] == "不允許此借用狀態變更"


async def test_only_admins_change_status(api, auth, borrower):
    reservation = await booked(api, auth, borrower)
    response = await set_status(
        api, auth, borrower, reservation["id"], "approved"
    )
    assert response.status_code == 403


# FR-007 記錄鑰匙借還


async def test_fr_tc017_key_handover_and_return(
    api, db, auth, clock, borrower, admin
):
    reservation = await booked(api, auth, borrower)
    await set_status(api, auth, admin, reservation["id"], "approved")

    clock.now = datetime.fromisoformat(at("09:50"))
    handed = await set_status(
        api, auth, admin, reservation["id"], "checked_out"
    )
    assert handed.status_code == 200, handed.text

    clock.now = datetime.fromisoformat(at("11:55"))
    returned = await set_status(
        api, auth, admin, reservation["id"], "completed"
    )
    assert returned.status_code == 200, returned.text

    row = await db.fetchrow(
        "SELECT status,key_handed_at,key_returned_at FROM reservations WHERE id=$1",
        UUID(reservation["id"]),
    )
    assert row["status"] == "completed"
    assert row["key_handed_at"] == datetime.fromisoformat(at("09:50"))
    assert row["key_returned_at"] == datetime.fromisoformat(at("11:55"))


@pytest.mark.parametrize(
    "moment,accepted",
    [
        ("09:44", False),  # 開始前 16 分鐘
        ("09:45", True),  # 開始前 15 分鐘
        ("12:00", False),  # 已結束
    ],
)
async def test_fr_tc018_key_handover_window(
    api, auth, clock, borrower, admin, moment, accepted
):
    reservation = await booked(api, auth, borrower)
    await set_status(api, auth, admin, reservation["id"], "approved")
    clock.now = datetime.fromisoformat(at(moment))
    response = await set_status(
        api, auth, admin, reservation["id"], "checked_out"
    )
    if accepted:
        assert response.status_code == 200, response.text
    else:
        assert response.status_code == 409
        assert (
            response.json()["detail"]
            == "鑰匙交付須於借用開始前 15 分鐘至結束前"
        )


# FR-008 查看借用紀錄


async def test_fr_tc019_borrower_sees_only_own_records(
    api, auth, borrower, other_borrower, admin
):
    pending = await booked(api, auth, borrower, "08:00", "09:00")
    approved = await booked(api, auth, borrower, "10:00", "11:00")
    rejected = await booked(api, auth, borrower, "13:00", "14:00")
    await set_status(api, auth, admin, approved["id"], "approved")
    await set_status(
        api, auth, admin, rejected["id"], "rejected", reason="時段已有活動"
    )
    await booked(api, auth, other_borrower, "15:00", "16:00")

    response = await api.get(
        "/api/reservations", headers=auth.headers(borrower)
    )
    assert response.status_code == 200, response.text
    assert {
        item["id"]: item["status"] for item in response.json()["items"]
    } == {
        pending["id"]: "pending",
        approved["id"]: "approved",
        rejected["id"]: "rejected",
    }


# FR-009 登入失敗 / FR-010 申請前驗證


async def test_fr_tc021_non_campus_google_account_is_refused(api, db, auth):
    user = auth.add_user("someone@gmail.com")
    response = await api.get("/api/auth/identity", headers=auth.headers(user))
    assert response.status_code == 403
    assert await db.fetchval("SELECT count(*) FROM profiles") == 0


async def test_fr_tc022_booking_without_login_is_refused(api, db):
    response = await api.post(
        "/api/reservations",
        json=booking_payload(start=at("10:00"), end=at("12:00")),
    )
    assert response.status_code == 401
    assert await db.fetchval("SELECT count(*) FROM reservations") == 0


# FR-011 取消借用申請


async def test_fr_tc023_cancelling_frees_the_slot(api, auth, borrower, admin):
    reservation = await booked(api, auth, borrower)
    await set_status(api, auth, admin, reservation["id"], "approved")
    assert (await room_available(api, "10:00", "12:00"))[str(ROOM_ID)] is False

    response = await set_status(
        api, auth, borrower, reservation["id"], "cancelled"
    )
    assert response.status_code == 200, response.text
    assert (await room_available(api, "10:00", "12:00"))[str(ROOM_ID)] is True


async def test_fr_tc024_started_booking_cannot_be_cancelled_by_borrower(
    api, auth, clock, borrower, admin
):
    reservation = await booked(api, auth, borrower)
    await set_status(api, auth, admin, reservation["id"], "approved")
    clock.now = datetime.fromisoformat(at("10:10"))
    response = await set_status(
        api, auth, borrower, reservation["id"], "cancelled"
    )
    assert response.status_code == 409
    assert response.json()["detail"] == "借用已開始，無法自行取消"


async def test_borrower_cannot_cancel_someone_elses_booking(
    api, auth, borrower, other_borrower
):
    reservation = await booked(api, auth, borrower)
    response = await set_status(
        api, auth, other_borrower, reservation["id"], "cancelled"
    )
    assert response.status_code == 403


# FR-012 修改個人資料


@pytest.mark.xfail(
    strict=True,
    reason="FR-012 尚未實作：後端沒有修改個人資料的 API（缺失報告 005）",
)
async def test_fr_tc025_borrower_updates_name_and_phone(api, auth, borrower):
    response = await api.patch(
        "/api/me",
        headers=auth.headers(borrower),
        json={"name": "王大明", "phone": "0987654321"},
    )
    assert response.status_code == 200, response.text
    profile = (await api.get("/api/me", headers=auth.headers(borrower))).json()
    assert profile["name"] == "王大明" and profile["phone"] == "0987654321"


# NFR 回應時間（後端處理時間；網路與畫面時間另以瀏覽器量測）


async def elapsed(request) -> float:
    started = time.perf_counter()
    response = await request
    assert response.status_code < 400, response.text
    return time.perf_counter() - started


async def test_nfr_tc001_search_and_week_view_answer_within_2_seconds(api):
    for _ in range(10):
        search = api.get(
            "/api/rooms/availability",
            params={"start": at("10:00"), "end": at("12:00")},
        )
        assert await elapsed(search) < 2
        assert (
            await elapsed(
                api.get(
                    f"/api/rooms/{ROOM_ID}/schedule",
                    params={
                        "start": at("00:00"),
                        "end": at("00:00", "2026-10-19"),
                    },
                )
            )
            < 2
        )


async def test_nfr_tc002_submitting_a_request_answers_within_2_seconds(
    api, auth, borrower
):
    for hour in range(8, 18):
        request = book(api, auth, borrower, f"{hour:02}:00", f"{hour:02}:30")
        assert await elapsed(request) < 2


async def test_nfr_tc005_violation_check_answers_within_half_a_second(
    api, db, auth, borrower, admin
):
    await add_violation_points(db, borrower, admin, 2)
    for _ in range(10):
        check = api.get("/api/me/eligibility", headers=auth.headers(borrower))
        assert await elapsed(check) < 0.5

    await add_violation_points(db, borrower, admin, 1)
    response = await book(api, auth, borrower)
    assert response.status_code == 403
    eligibility = await api.get(
        "/api/me/eligibility", headers=auth.headers(borrower)
    )
    assert eligibility.json()["eligible"] is False


async def test_nfr_tc005_resolved_violations_do_not_count(
    api, db, auth, borrower, admin
):
    await add_violation_points(db, borrower, admin, 3)
    await db.execute("UPDATE violations SET resolved=true")
    response = await book(api, auth, borrower)
    assert response.status_code == 201, response.text
