from datetime import datetime
from unittest.mock import AsyncMock

from app import main
from app.course_source import (
    CourseSlot,
    CourseSnapshot,
    CourseSourceError,
    CourseTermUnavailable,
)
from tests.harness import ROOM_ID, ROOT, booking_payload


SYNC = "/api/admin/rooms/course-schedule/sync"
TERM = {
    "term": "1152",
    "first_day": "2027-02-22",
    "last_day": "2027-06-11",
    "excluded_dates": ["2027-03-01"],
}


async def test_only_admin_can_read_published_term_and_source_errors_are_visible(
    api, admin, borrower, auth, monkeypatch
):
    lookup = AsyncMock(side_effect=["1152", CourseSourceError()])
    monkeypatch.setattr(main, "current_course_term", lookup)
    url = "/api/admin/rooms/course-schedule/term"
    assert (
        await api.get(url, headers=auth.headers(borrower))
    ).status_code == 403
    lookup.assert_not_awaited()
    current = await api.get(url, headers=auth.headers(admin))
    assert current.json() == {"term": "1152"}
    unavailable = await api.get(url, headers=auth.headers(admin))
    assert unavailable.status_code == 502


async def test_admin_syncs_an_empty_term_before_matching_classrooms(
    api, db, admin, borrower, auth, clock, monkeypatch
):
    clock.now = datetime.fromisoformat("2027-02-22T07:00:00+08:00")
    download = AsyncMock(
        return_value=CourseSnapshot(
            (CourseSlot("BOH101", 1, 1, "B1234567", "資料結構"),), 1
        )
    )
    monkeypatch.setattr(main, "fetch_courses", download)

    denied = await api.post(SYNC, headers=auth.headers(borrower), json=TERM)
    assert denied.status_code == 403
    download.assert_not_awaited()

    sync = await api.post(SYNC, headers=auth.headers(admin), json=TERM)
    assert sync.status_code == 200, sync.text
    assert sync.json()["unmatched_rooms"] == 1
    download.assert_awaited_once_with("1152")

    await db.execute("UPDATE rooms SET code='BOH101' WHERE id=$1", ROOM_ID)
    url = f"/api/rooms/{ROOM_ID}/schedule"
    day = {
        "start": "2027-02-22T08:00:00+08:00",
        "end": "2027-02-22T10:00:00+08:00",
    }
    available = await api.get("/api/rooms/availability", params=day)
    assert available.status_code == 200, available.text
    assert not next(
        room["available"]
        for room in available.json()["items"]
        if room["id"] == str(ROOM_ID)
    )
    public = await api.get(url, params=day)
    assert [course["title"] for course in public.json()["courses"]] == [
        "資料結構"
    ]
    headers = auth.headers(borrower)
    blocked = await api.post(
        "/api/reservations",
        headers=headers,
        json=booking_payload(start=day["start"], end=day["end"]),
    )
    assert blocked.status_code == 409
    assert "資料結構" in blocked.json()["detail"]
    holiday = await api.post(
        "/api/reservations",
        headers=headers,
        json=booking_payload(
            start="2027-03-01T08:00:00+08:00", end="2027-03-01T10:00:00+08:00"
        ),
    )
    assert holiday.status_code == 201, holiday.text
    adjacent = await api.post(
        "/api/reservations",
        headers=headers,
        json=booking_payload(start="2027-02-22T09:10:00+08:00", end=day["end"]),
    )
    assert adjacent.status_code == 201, adjacent.text
    review = f"/api/reservations/{adjacent.json()['id']}/status"
    approved = await api.patch(
        review, headers=auth.headers(admin), json={"status": "approved"}
    )
    assert approved.status_code == 200, approved.text
    batch = await api.post(
        "/api/admin/reservations/batch-approve",
        headers=auth.headers(admin),
        json={"reservation_ids": [holiday.json()["id"]]},
    )
    assert batch.status_code == 200, batch.text
    assert batch.json()["approved_ids"] == [holiday.json()["id"]]
    clock.now = datetime.fromisoformat("2027-02-22T09:00:00+08:00")
    checked_out = await api.patch(
        review, headers=auth.headers(admin), json={"status": "checked_out"}
    )
    assert checked_out.status_code == 200, checked_out.text


async def test_resync_updates_the_term_and_preserves_the_previous_success_on_failure(
    api, db, admin, borrower, auth, clock, monkeypatch
):
    clock.now = datetime.fromisoformat("2027-02-22T07:00:00+08:00")
    await db.execute("UPDATE rooms SET code='BOH101' WHERE id=$1", ROOM_ID)
    day = {
        "start": "2027-02-22T08:00:00+08:00",
        "end": "2027-02-22T09:45:00+08:00",
    }
    application = await api.post(
        "/api/reservations",
        headers=auth.headers(borrower),
        json=booking_payload(start=day["start"], end=day["end"]),
    )
    assert application.status_code == 201
    download = AsyncMock(
        side_effect=[
            CourseSnapshot(
                (CourseSlot("BOH101", 1, 1, "B1234567", "資料結構"),), 0
            ),
            CourseSnapshot(
                (CourseSlot("BOH101", 1, 2, "B1234567", "資料結構"),), 0
            ),
            CourseTermUnavailable(),
        ]
    )
    monkeypatch.setattr(main, "fetch_courses", download)
    headers = auth.headers(admin)
    first = await api.post(SYNC, headers=headers, json=TERM)
    assert first.json()["conflicts"] == 1
    approval = await api.patch(
        f"/api/reservations/{application.json()['id']}/status",
        headers=headers,
        json={"status": "approved"},
    )
    assert (
        approval.status_code == 409 and "資料結構" in approval.json()["detail"]
    )
    assert (await api.post(SYNC, headers=headers, json=TERM)).status_code == 200
    assert (await api.post(SYNC, headers=headers, json=TERM)).status_code == 409
    schedule = await api.get(f"/api/rooms/{ROOM_ID}/schedule", params=day)
    assert len(schedule.json()["courses"]) == 1
    assert datetime.fromisoformat(
        schedule.json()["courses"][0]["starts_at"]
    ) == (datetime.fromisoformat("2027-02-22T09:20:00+08:00"))


async def test_adjacent_periods_share_a_block_across_the_short_break(
    api, db, admin, auth, monkeypatch
):
    await db.execute("UPDATE rooms SET code='104B' WHERE id=$1", ROOM_ID)
    title = "蛋白質體學於食品科學之應用"
    monkeypatch.setattr(
        main,
        "fetch_courses",
        AsyncMock(
            return_value=CourseSnapshot(
                (
                    CourseSlot("104B", 1, 7, "M32015XX", "食品科學導論"),
                    CourseSlot("104B", 1, 8, "M32015XO", title),
                    CourseSlot("104B", 1, 9, "M32015XO", title),
                    CourseSlot("104B", 1, 10, "M32015XO", title),
                    CourseSlot("104B", 2, 6, "M32015XO", title),
                    CourseSlot("104B", 2, 7, "M32015XO", title),
                    CourseSlot("104B", 2, 8, "M32015XO", title),
                ),
                0,
            )
        ),
    )
    result = await api.post(SYNC, headers=auth.headers(admin), json=TERM)
    assert result.status_code == 200, result.text

    schedule = f"/api/rooms/{ROOM_ID}/schedule"
    monday = {
        "start": "2027-02-22T13:00:00+08:00",
        "end": "2027-02-22T19:00:00+08:00",
    }
    gap = {
        "start": "2027-02-22T16:00:00+08:00",
        "end": "2027-02-22T16:05:00+08:00",
    }
    combined = {
        "starts_at": "2027-02-22T07:10:00+00:00",
        "ends_at": "2027-02-22T08:55:00+00:00",
        "title": title,
    }
    assert (await api.get(schedule, params=gap)).json()["courses"] == [combined]

    migrations = ROOT / "supabase" / "migrations"
    await db.execute(
        (migrations / "20261219000000_course_schedule.sql").read_text(
            encoding="utf-8"
        )
    )
    assert (await api.get(schedule, params=gap)).json()["courses"] == []
    await db.execute(
        (
            migrations / "20261220000000_merge_adjacent_course_periods.sql"
        ).read_text(encoding="utf-8")
    )
    assert (await api.get(schedule, params=gap)).json()["courses"] == [combined]
    blocks = (await api.get(schedule, params=monday)).json()["courses"]
    assert [block["title"] for block in blocks] == [
        "食品科學導論",
        title,
        title,
    ]
    assert blocks[1] == combined

    available = (await api.get("/api/rooms/availability", params=gap)).json()
    assert not next(
        room["available"]
        for room in available["items"]
        if room["id"] == str(ROOM_ID)
    )
    tuesday = {
        "start": "2027-02-23T14:00:00+08:00",
        "end": "2027-02-23T14:10:00+08:00",
    }
    assert (await api.get(schedule, params=tuesday)).json()["courses"] == [
        {
            "starts_at": "2027-02-23T05:10:00+00:00",
            "ends_at": "2027-02-23T08:00:00+00:00",
            "title": title,
        }
    ]


async def test_sync_reports_what_changed_and_which_codes_found_no_room(
    api, db, admin, auth, monkeypatch
):
    await db.execute("UPDATE rooms SET code='BOH101' WHERE id=$1", ROOM_ID)
    kept = CourseSlot("BOH101", 1, 1, "B1234567", "資料結構")
    moved = CourseSlot("ZZZ999", 2, 3, "B7654321", "線性代數")
    download = AsyncMock(
        side_effect=[
            CourseSnapshot(
                (
                    kept,
                    moved,
                    CourseSlot("ZZZ999", 2, 4, "B7654321", "線性代數"),
                    CourseSlot("YYY888", 3, 1, "B1111111", "微積分"),
                ),
                0,
            ),
            CourseSnapshot(
                (
                    kept,
                    moved,
                    # 2/4 moved to 2/5; 微積分 dropped; a new course added.
                    CourseSlot("ZZZ999", 2, 5, "B7654321", "線性代數"),
                    CourseSlot("BOH101", 4, 2, "B2222222", "演算法"),
                ),
                0,
            ),
        ]
    )
    monkeypatch.setattr(main, "fetch_courses", download)
    headers = auth.headers(admin)

    first = (await api.post(SYNC, headers=headers, json=TERM)).json()
    assert (first["added"], first["removed"], first["unchanged"]) == (4, 0, 0)
    assert first["unmatched_rooms"] == 2
    # Most periods first, so the codes that block the most come up top.
    assert first["unmatched_codes"] == [
        {"code": "ZZZ999", "slots": 2},
        {"code": "YYY888", "slots": 1},
    ]

    second = (await api.post(SYNC, headers=headers, json=TERM)).json()
    assert (second["added"], second["removed"], second["unchanged"]) == (
        2,
        2,
        2,
    )
    assert second["unmatched_codes"] == [{"code": "ZZZ999", "slots": 2}]
    assert second["slots"] == 4
