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


async def test_room_availability_keeps_existing_bookings_and_map(
    api, auth, borrower, admin, db
):
    admin_headers = auth.headers(admin)
    borrower_headers = auth.headers(borrower)
    endpoint = f"/api/admin/rooms/{ROOM_ID}/availability"
    await db.execute(
        "UPDATE rooms SET map_path=$2 WHERE id=$1",
        ROOM_ID,
        f"{ROOM_ID}/existing.png",
    )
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
    assert room["has_map"] is True
    assert room["map_url"].endswith("fixture.png?token=test")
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
