import asyncio
from datetime import datetime
from uuid import UUID, uuid4

from tests.harness import ROOM_ID, booking_payload


CLOSURES = "/api/admin/room-closures"
AVAILABLE = "/api/rooms/availability"


def at(hour):
    return f"2026-10-13T{hour}:00+08:00"


async def book(api, auth, borrower, start="10:00", end="12:00"):
    response = await api.post(
        "/api/reservations",
        headers=auth.headers(borrower),
        json=booking_payload(start=at(start), end=at(end)),
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def draft(rooms, start="09:00", end="17:00", reason="颱風停借"):
    return {
        "id": str(uuid4()),
        "room_ids": [str(room) for room in rooms],
        "starts_at": at(start),
        "ends_at": at(end),
        "reason": reason,
    }


async def is_available(api, room_id, start="10:00", end="11:00"):
    result = await api.get(
        AVAILABLE, params={"start": at(start), "end": at(end)}
    )
    assert result.status_code == 200, result.text
    return next(
        (
            row["available"]
            for row in result.json()["items"]
            if row["id"] == str(room_id)
        ),
        None,
    )


async def test_closure_preview_cancel_and_partial_release(
    api, db, auth, borrower, other_borrower, admin
):
    other_room = await db.fetchval(
        "SELECT id FROM rooms WHERE id<>$1 AND active ORDER BY id LIMIT 1",
        ROOM_ID,
    )
    assert other_room
    first = await book(api, auth, borrower)
    pending = await book(api, auth, other_borrower, "13:00", "14:00")
    payload = draft([ROOM_ID, other_room])
    preview = {key: value for key, value in payload.items() if key != "id"}
    headers = auth.headers(admin)
    denied = await api.post(
        CLOSURES + "/preview", headers=auth.headers(borrower), json=preview
    )
    assert denied.status_code == 403
    response = await api.post(
        CLOSURES + "/preview", headers=headers, json=preview
    )
    assert response.status_code == 200, response.text
    assert [row["id"] for row in response.json()["reservations"]] == [
        first,
        pending,
    ]
    assert all(row["can_cancel"] for row in response.json()["reservations"])

    payload["cancel_ids"] = [first]
    for _ in range(2):
        response = await api.post(CLOSURES, headers=headers, json=payload)
        assert response.status_code == 201, response.text
        assert response.json()["cancelled_count"] == 1
    assert (
        await db.fetchval(
            "SELECT status FROM reservations WHERE id=$1", UUID(first)
        )
        == "cancelled"
    )
    assert (
        await db.fetchval(
            """SELECT count(*) FROM notifications
           WHERE reservation_id=$1 AND body LIKE '%颱風停借%'""",
            UUID(first),
        )
        == 1
    )

    for room in (ROOM_ID, other_room):
        assert await is_available(api, room) is False
    blocked = await api.post(
        "/api/reservations",
        headers=auth.headers(borrower),
        json=booking_payload(),
    )
    assert blocked.status_code == 409 and "颱風停借" in blocked.json()["detail"]
    single = await api.patch(
        f"/api/reservations/{pending}/status",
        headers=headers,
        json={"status": "approved"},
    )
    assert single.status_code == 409 and "颱風停借" in single.json()["detail"]
    approval = await api.post(
        "/api/admin/reservations/batch-approve",
        headers=headers,
        json={"reservation_ids": [pending]},
    )
    assert approval.status_code == 200, approval.text
    assert approval.json()["approved_ids"] == []
    assert "颱風停借" in approval.json()["skipped"][0]["reason"]

    overlap = draft([other_room], "10:00", "11:00", "另有系館公告")
    assert (
        await api.post(CLOSURES, headers=headers, json=overlap)
    ).status_code == 201
    release_url = f"{CLOSURES}/{payload['id']}/release"
    result = await api.post(
        release_url, headers=headers, json={"room_ids": [str(ROOM_ID)]}
    )
    assert result.json() == {"released_count": 1}
    assert await is_available(api, ROOM_ID) is True
    assert await is_available(api, other_room, "12:00", "13:00") is False
    result = await api.post(
        release_url, headers=headers, json={"room_ids": [str(other_room)]}
    )
    assert result.json() == {"released_count": 1}
    assert await is_available(api, other_room) is False
    assert await is_available(api, other_room, "11:00", "12:00") is True
    assert (
        await db.fetchval(
            "SELECT status FROM reservations WHERE id=$1", UUID(first)
        )
        == "cancelled"
    )
    assert (await api.get(CLOSURES, headers=headers)).json()["items"]


async def test_closure_expiry_and_key_returns(
    api, db, auth, borrower, admin, clock
):
    booking = await book(api, auth, borrower)
    headers = auth.headers(admin)
    status_url = f"/api/reservations/{booking}/status"
    approval = await api.patch(
        status_url, headers=headers, json={"status": "approved"}
    )
    assert approval.status_code == 200, approval.text
    clock.now = datetime.fromisoformat(at("09:50"))
    handover = await api.patch(
        status_url, headers=headers, json={"status": "checked_out"}
    )
    assert handover.status_code == 200, handover.text

    payload = draft([ROOM_ID], "10:00", "12:00")
    preview = await api.post(
        CLOSURES + "/preview",
        headers=headers,
        json={key: value for key, value in payload.items() if key != "id"},
    )
    row = preview.json()["reservations"][0]
    assert row["status"] == "checked_out" and row["can_cancel"] is False
    closure = await api.post(
        CLOSURES, headers=headers, json={**payload, "cancel_ids": [booking]}
    )
    assert closure.status_code == 201, closure.text
    assert closure.json()["skipped_count"] == 1
    clock.now = datetime.fromisoformat(at("10:30"))
    assert (
        await api.patch(
            status_url, headers=headers, json={"status": "completed"}
        )
    ).status_code == 200
    result = await api.get(
        f"/api/rooms/{ROOM_ID}/schedule",
        params={"start": at("09:00"), "end": at("13:00")},
    )
    assert result.json()["closures"][0]["reason"] == payload["reason"]
    assert await is_available(api, ROOM_ID, "11:00", "12:00") is False
    assert await is_available(api, ROOM_ID, "12:00", "13:00") is True

    await db.execute("UPDATE rooms SET active=false WHERE id=$1", ROOM_ID)
    release = await api.post(
        f"{CLOSURES}/{payload['id']}/release",
        headers=headers,
        json={"room_ids": [str(ROOM_ID)]},
    )
    assert release.json() == {"released_count": 1}
    assert await is_available(api, ROOM_ID, "11:00", "12:00") is None


async def test_closure_waits_for_reservation_before_locking_its_room(
    api, db, auth, borrower, admin
):
    booking = await book(api, auth, borrower)
    payload = {**draft([ROOM_ID]), "cancel_ids": [booking]}
    closing = None
    try:
        async with db.transaction():
            await db.fetchval(
                "SELECT id FROM reservations WHERE id=$1 FOR UPDATE",
                UUID(booking),
            )
            closing = asyncio.create_task(
                api.post(CLOSURES, headers=auth.headers(admin), json=payload)
            )
            async with asyncio.timeout(3):
                while True:
                    await db.execute("SELECT pg_stat_clear_snapshot()")
                    if await db.fetchval(
                        """SELECT EXISTS (
                           SELECT 1 FROM pg_stat_activity
                           WHERE wait_event_type='Lock'
                             AND query LIKE 'SELECT r.*, rooms.name AS room_name,rooms.code%')"""
                    ):
                        break
                    await asyncio.sleep(0.01)
            await db.execute("SET LOCAL lock_timeout='800ms'")
            await db.fetchval(
                "SELECT id FROM rooms WHERE id=$1 FOR UPDATE", ROOM_ID
            )
    finally:
        if closing is not None:
            response = await closing
    assert response.status_code == 201, response.text
    assert response.json()["cancelled_count"] == 1


async def test_disabled_rooms_require_reselecting_before_creating_a_closure(
    api, db, auth, admin
):
    headers = auth.headers(admin)
    payload = draft([ROOM_ID])
    window = {key: value for key, value in payload.items() if key != "id"}
    preview = await api.post(
        CLOSURES + "/preview", headers=headers, json=window
    )
    assert preview.status_code == 200, preview.text

    await db.execute("UPDATE rooms SET active=false WHERE id=$1", ROOM_ID)
    create = await api.post(CLOSURES, headers=headers, json=payload)
    assert create.status_code == 409, create.text
    preview = await api.post(
        CLOSURES + "/preview", headers=headers, json=window
    )
    assert preview.status_code == 409, preview.text
    assert (await db.fetchval("SELECT count(*) FROM room_closures")) == 0


async def test_closure_history_searches_overlapping_days_latest_first(
    api, auth, admin, clock
):
    headers = auth.headers(admin)
    for start, end in [
        ("08:00", "10:00"),
        ("13:00", "15:00"),
        ("18:00", "20:00"),
    ]:
        created = await api.post(
            CLOSURES, headers=headers, json=draft([ROOM_ID], start, end)
        )
        assert created.status_code == 201, created.text
    clock.now = datetime.fromisoformat("2026-10-20T09:00:00+08:00")

    async def search(start, end, **extra):
        return await api.get(
            CLOSURES + "/history",
            headers=headers,
            params={"from": start, "to": end, **extra},
        )

    page = await search("2026-10-13", "2026-10-13", limit=2)
    assert page.status_code == 200, page.text
    body = page.json()
    assert body["total"] == 3
    assert [item["starts_at"][11:16] for item in body["items"]] == [
        "10:00",  # 18:00 Taipei, in UTC
        "05:00",
    ]
    assert body["items"][0]["rooms"][0]["id"] == str(ROOM_ID)
    rest = (await search("2026-10-13", "2026-10-13", limit=2, offset=2)).json()
    assert [item["starts_at"][11:16] for item in rest["items"]] == ["00:00"]
    assert (await search("2026-10-14", "2026-10-20")).json()["total"] == 0
    assert (await search("2026-10-01", "2026-10-12")).json()["total"] == 0

    assert (await search("2026-10-14", "2026-10-13")).status_code == 422
    assert (await search("2026-10-13", "2026-10-21")).status_code == 422
    assert (await search("2025-10-19", "2026-10-20")).status_code == 422
    assert (await search("2025-10-20", "2026-10-20")).status_code == 200


async def test_closure_keeps_the_scope_it_was_set_with(api, db, auth, admin):
    headers = auth.headers(admin)
    building = await db.fetchval(
        "SELECT building FROM rooms WHERE id=$1", ROOM_ID
    )
    elsewhere = await db.fetchval(
        "SELECT id FROM rooms WHERE active AND building<>$1 LIMIT 1", building
    )
    assert elsewhere

    async def create(rooms, **scope):
        return await api.post(
            CLOSURES, headers=headers, json={**draft(rooms), **scope}
        )

    assert (await create([ROOM_ID], scope="building")).status_code == 422
    assert (
        await create([ROOM_ID], scope="rooms", scope_building=building)
    ).status_code == 422
    mixed = await create(
        [ROOM_ID, elsewhere], scope="building", scope_building=building
    )
    assert mixed.status_code == 422, mixed.text

    kept = draft([ROOM_ID])
    first = await api.post(
        CLOSURES,
        headers=headers,
        json={**kept, "scope": "building", "scope_building": building},
    )
    assert first.status_code == 201, first.text
    changed = await api.post(
        CLOSURES, headers=headers, json={**kept, "scope": "rooms"}
    )
    assert changed.status_code == 409, changed.text
    legacy = await create([elsewhere])
    assert legacy.status_code == 201, legacy.text

    items = (await api.get(CLOSURES, headers=headers)).json()["items"]
    scopes = {
        item["id"]: (item["scope"], item["scope_building"]) for item in items
    }
    assert scopes[kept["id"]] == ("building", building)
    assert scopes[legacy.json()["id"]] == (None, None)
