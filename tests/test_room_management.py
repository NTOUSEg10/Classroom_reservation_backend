import asyncio
from pathlib import Path

import pytest

from tests.harness import ROOM_ID, booking_payload

pytestmark = pytest.mark.asyncio


async def test_only_admin_can_list_and_change_room_availability(
    api, auth, borrower
):
    endpoint = f"/api/admin/rooms/{ROOM_ID}/availability"
    headers = auth.headers(borrower)
    assert (await api.get("/api/admin/rooms")).status_code == 401
    assert (
        await api.get("/api/admin/rooms", headers=headers)
    ).status_code == 403
    assert (
        await api.patch(endpoint, headers=headers, json={"active": False})
    ).status_code == 403


def new_room(**changes):
    return {
        "code": "ins203",
        "name": "資工系館 203",
        "building": "資工系館",
        "floor": 2,
        "capacity": None,
        "equipment": ["投影機", " 白板 "],
        "location_text": "資工系館二樓，電梯出來右轉。",
        **changes,
    }


async def test_only_admin_can_create_room(api, auth, borrower):
    assert (
        await api.post("/api/admin/rooms", json=new_room())
    ).status_code == 401
    assert (
        await api.post(
            "/api/admin/rooms", headers=auth.headers(borrower), json=new_room()
        )
    ).status_code == 403


async def test_admin_creates_room_that_borrowers_can_find(api, auth, admin, db):
    headers = auth.headers(admin)
    created = await api.post(
        "/api/admin/rooms", headers=headers, json=new_room()
    )
    assert created.status_code == 201, created.text
    room = created.json()
    assert room["code"] == "INS203"
    assert room["capacity"] is None
    assert room["equipment"] == ["投影機", "白板"]
    assert room["active"] is True
    assert room["location_verified"] is False
    assert not {"map_url", "map_path", "has_map"} & room.keys()
    assert room["outstanding_reservations"] == 0
    assert (
        await db.fetchval(
            "SELECT count(*) FROM audit_logs WHERE action=$1",
            f"room_created:{room['id']}",
        )
        == 1
    )
    listed = await api.get("/api/admin/rooms", headers=headers)
    assert room["id"] in {item["id"] for item in listed.json()["items"]}
    public_rooms = await api.get("/api/rooms")
    assert room["id"] in {item["id"] for item in public_rooms.json()["items"]}

    duplicate = await api.post(
        "/api/admin/rooms", headers=headers, json=new_room(code="Ins203")
    )
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"] == "教室代碼已存在"


async def test_simultaneous_create_with_same_code_is_409(api, auth, admin, db):
    # Another admin's insert of INS205 is in flight: not yet committed, so
    # this request's pre-check cannot see it and the unique index decides.
    rival = db.transaction()
    await rival.start()
    try:
        await db.execute(
            """INSERT INTO rooms(code,name,building,floor,location_text)
            VALUES('INS205','資工系館 205','資工系館',2,'資工系館二樓')"""
        )
        request = asyncio.create_task(
            api.post(
                "/api/admin/rooms",
                headers=auth.headers(admin),
                json=new_room(code="ins205"),
            )
        )
        # Wait until that insert is blocked on the rival's row.
        for _ in range(100):
            if await db.fetchval(
                "SELECT count(*) FROM pg_locks WHERE NOT granted"
            ):
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("the request never waited on the rival insert")
    except BaseException:
        await rival.rollback()
        raise
    await rival.commit()

    response = await request
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "教室代碼已存在"
    assert (
        await db.fetchval("SELECT count(*) FROM rooms WHERE code='INS205'") == 1
    )
    assert (
        await db.fetchval(
            "SELECT count(*) FROM audit_logs WHERE action LIKE 'room_created:%'"
        )
        == 0
    )


async def test_room_created_paused_stays_hidden(api, auth, admin):
    created = await api.post(
        "/api/admin/rooms",
        headers=auth.headers(admin),
        json=new_room(code="INS204", capacity=40, active=False),
    )
    assert created.status_code == 201, created.text
    assert created.json()["capacity"] == 40
    public_rooms = await api.get("/api/rooms")
    assert created.json()["id"] not in {
        item["id"] for item in public_rooms.json()["items"]
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"code": "-bad"},
        {"name": " "},
        {"building": ""},
        {"floor": 101},
        {"floor": "2"},
        {"capacity": 0},
        {"capacity": 1001},
        {"equipment": ["投影機", "投影機"]},
        {"equipment": [""]},
        {"location_text": "x" * 1001},
        {"latitude": 25.15},
    ],
)
async def test_create_room_rejects_invalid_fields(api, auth, admin, changes):
    response = await api.post(
        "/api/admin/rooms",
        headers=auth.headers(admin),
        json=new_room(**changes),
    )
    assert response.status_code == 422, response.text


async def test_room_availability_keeps_existing_bookings(
    api, auth, borrower, admin, db
):
    admin_headers = auth.headers(admin)
    borrower_headers = auth.headers(borrower)
    endpoint = f"/api/admin/rooms/{ROOM_ID}/availability"
    booked = await api.post(
        "/api/reservations", headers=borrower_headers, json=booking_payload()
    )
    assert booked.status_code == 201, booked.text
    approved_endpoint = f"/api/reservations/{booked.json()['id']}/status"
    approved = await api.patch(
        approved_endpoint, headers=admin_headers, json={"status": "approved"}
    )
    assert approved.status_code == 200, approved.text

    pending_payload = booking_payload(
        start="2026-10-13T13:00:00+08:00",
        end="2026-10-13T14:00:00+08:00",
    )
    pending = await api.post(
        "/api/reservations", headers=borrower_headers, json=pending_payload
    )
    assert pending.status_code == 201, pending.text
    pending_endpoint = f"/api/reservations/{pending.json()['id']}/status"

    for _ in range(2):
        stopped = await api.patch(
            endpoint, headers=admin_headers, json={"active": False}
        )
        assert stopped.json() == {"id": str(ROOM_ID), "active": False}
    assert (
        await db.fetchval(
            "SELECT count(*) FROM audit_logs WHERE action=$1",
            f"room_availability_changed:{ROOM_ID}",
        )
        == 1
    )

    listed = await api.get("/api/admin/rooms", headers=admin_headers)
    assert listed.status_code == 200, listed.text
    [room] = [
        item for item in listed.json()["items"] if item["id"] == str(ROOM_ID)
    ]
    assert room["active"] is False
    assert room["outstanding_reservations"] == 1

    public_rooms = await api.get("/api/rooms")
    assert str(ROOM_ID) not in {
        item["id"] for item in public_rooms.json()["items"]
    }
    blocked = await api.post(
        "/api/reservations",
        headers=borrower_headers,
        json=booking_payload(
            start="2026-10-14T10:00:00+08:00",
            end="2026-10-14T11:00:00+08:00",
        ),
    )
    assert blocked.status_code == 404
    conflict = await api.patch(
        pending_endpoint, headers=admin_headers, json={"status": "approved"}
    )
    assert conflict.status_code == 409

    reservations = await api.get("/api/reservations", headers=borrower_headers)
    assert {
        item["id"]: item["status"] for item in reservations.json()["items"]
    } == {
        booked.json()["id"]: "approved",
        pending.json()["id"]: "pending",
    }
    resumed = await api.patch(
        endpoint, headers=admin_headers, json={"active": True}
    )
    assert resumed.json() == {"id": str(ROOM_ID), "active": True}
    public_rooms = await api.get("/api/rooms")
    assert str(ROOM_ID) in {item["id"] for item in public_rooms.json()["items"]}
    approved = await api.patch(
        pending_endpoint, headers=admin_headers, json={"status": "approved"}
    )
    assert approved.status_code == 200, approved.text


async def test_room_without_capacity_is_listed_and_bookable(
    api, auth, borrower, db
):
    await db.execute("UPDATE rooms SET capacity=NULL WHERE id=$1", ROOM_ID)
    listed = await api.get("/api/rooms", params={"capacity": 500})
    assert [room["id"] for room in listed.json()["items"]] == [str(ROOM_ID)]
    assert listed.json()["items"][0]["capacity"] is None
    available = await api.get(
        "/api/rooms/availability",
        params={
            "start": "2026-10-13T10:00:00+08:00",
            "end": "2026-10-13T12:00:00+08:00",
            "capacity": 500,
        },
    )
    assert str(ROOM_ID) in [room["id"] for room in available.json()["items"]]
    booked = await api.post(
        "/api/reservations",
        headers=auth.headers(borrower),
        json=booking_payload(attendees=300),
    )
    assert booked.status_code == 201, booked.text


async def test_room_location_is_optional(api, auth, admin):
    room = dict(new_room())
    del room["location_text"]
    created = await api.post(
        "/api/admin/rooms", headers=auth.headers(admin), json=room
    )
    assert created.status_code == 201, created.text
    assert created.json()["location_text"] == ""
    blank = await api.post(
        "/api/admin/rooms",
        headers=auth.headers(admin),
        json=new_room(code="INS204", location_text="   "),
    )
    assert blank.status_code == 201, blank.text
    assert blank.json()["location_text"] == ""


async def test_migration_clears_locations_guessed_from_the_timetable(db):
    migration = (
        Path(__file__).resolve().parents[1]
        / "supabase/migrations/20261230000000_clear_guessed_locations.sql"
    )
    rows = {
        "ECG109": "電資暨綜合教學大樓 1 樓（依 1151 課表教室代碼 ECG109 推定，未經校方確認）",
        "ADM002": "行政大樓 樓層未確認（依 1151 課表教室代碼 ADM002 推定，未經校方確認）",
        "INS203": "資工系館二樓，電梯出來右轉。",
    }
    for code, text in rows.items():
        await db.execute(
            """INSERT INTO rooms(code,name,building,floor,location_text)
               VALUES($1,$1,'測試館',1,$2)""",
            code,
            text,
        )
    await db.execute(migration.read_text(encoding="utf-8"))
    found = dict(
        await db.fetch(
            "SELECT code,location_text FROM rooms WHERE code=ANY($1)",
            list(rows),
        )
    )
    assert found == {
        "ECG109": "",
        "ADM002": "樓層未確認",
        "INS203": "資工系館二樓，電梯出來右轉。",
    }
