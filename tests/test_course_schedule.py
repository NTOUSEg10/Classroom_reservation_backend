from datetime import datetime
from unittest.mock import AsyncMock

from app import main
from app.course_source import CourseSlot, CourseSnapshot, CourseTermUnavailable
from tests.harness import ROOM_ID, booking_payload


SYNC = "/api/admin/rooms/course-schedule/sync"
TERM = {
    "term": "1152",
    "first_day": "2027-02-22",
    "last_day": "2027-06-11",
    "excluded_dates": ["2027-03-01"],
}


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
