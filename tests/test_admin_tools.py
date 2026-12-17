"""Admin helpers for recording violations: user search, borrower-only
violations and the overdue-key filter."""

from datetime import datetime, timedelta
from uuid import UUID

import pytest

from tests.harness import add_profile, booking_payload

pytestmark = pytest.mark.asyncio


async def test_violation_only_targets_borrowers(api, db, auth, borrower, admin):
    other_admin = await add_profile(db, auth, index=1002, role="admin")
    refused = await api.post(
        "/api/admin/violations",
        headers=auth.headers(admin),
        json={"user_id": other_admin["id"], "points": 1, "reason": "測試"},
    )
    assert refused.status_code == 422, refused.text
    accepted = await api.post(
        "/api/admin/violations",
        headers=auth.headers(admin),
        json={"user_id": borrower["id"], "points": 1, "reason": "逾時歸還"},
    )
    assert accepted.status_code == 201, accepted.text


async def test_admin_user_search_by_text_and_role(
    api, auth, borrower, other_borrower, admin
):
    headers = auth.headers(admin)
    borrowers = await api.get(
        "/api/admin/users", headers=headers, params={"role": "borrower"}
    )
    assert borrowers.status_code == 200, borrowers.text
    assert {item["id"] for item in borrowers.json()["items"]} == {
        borrower["id"],
        other_borrower["id"],
    }
    assert borrowers.json()["total"] == 2

    by_id = await api.get(
        "/api/admin/users",
        headers=headers,
        params={"q": borrower["institutional_id"].lower()},
    )
    assert [item["id"] for item in by_id.json()["items"]] == [borrower["id"]]

    by_email = await api.get(
        "/api/admin/users", headers=headers, params={"q": "fixture2@"}
    )
    assert [item["id"] for item in by_email.json()["items"]] == [
        other_borrower["id"]
    ]

    # Wildcards are literal: "%" must not match everyone.
    wildcard = await api.get(
        "/api/admin/users", headers=headers, params={"q": "%"}
    )
    assert wildcard.json() == {"items": [], "total": 0}

    everyone = await api.get("/api/admin/users", headers=headers)
    assert everyone.json()["total"] == 3

    bad_role = await api.get(
        "/api/admin/users", headers=headers, params={"role": "owner"}
    )
    assert bad_role.status_code == 422


async def test_overdue_lists_keys_not_back_after_the_booking(
    api, db, auth, borrower, admin, clock
):
    headers = auth.headers(admin)
    created = await api.post(
        "/api/reservations",
        headers=auth.headers(borrower),
        json=booking_payload(),
    )
    assert created.status_code == 201, created.text
    booking = created.json()
    for status in ("approved", "checked_out"):
        if status == "checked_out":
            clock.now = datetime.fromisoformat(booking["starts_at"])
        response = await api.patch(
            f"/api/reservations/{booking['id']}/status",
            headers=headers,
            json={"status": status},
        )
        assert response.status_code == 200, response.text

    during = await api.get(
        "/api/reservations", headers=headers, params={"overdue": "true"}
    )
    assert during.json() == {"items": [], "total": 0}

    # Overdue only 30 minutes after the end, as the admins' reminder.
    ended = datetime.fromisoformat(booking["ends_at"])
    for wait in (timedelta(0), timedelta(minutes=29)):
        clock.now = ended + wait
        grace = await api.get(
            "/api/reservations", headers=headers, params={"overdue": "true"}
        )
        assert grace.json() == {"items": [], "total": 0}

    clock.now = ended + timedelta(minutes=30)
    after = await api.get(
        "/api/reservations", headers=headers, params={"overdue": "true"}
    )
    assert after.json()["total"] == 1
    assert [item["id"] for item in after.json()["items"]] == [booking["id"]]

    # A key on record as back counts as returned even if the status lags,
    # the same check the admins' reminder uses.
    await db.execute(
        "UPDATE reservations SET key_returned_at=$2,key_returned_by=$3 WHERE id=$1",
        UUID(booking["id"]),
        clock.now,
        UUID(admin["id"]),
    )
    recorded = await api.get(
        "/api/reservations", headers=headers, params={"overdue": "true"}
    )
    assert recorded.json() == {"items": [], "total": 0}
    await db.execute(
        "UPDATE reservations SET key_returned_at=NULL,key_returned_by=NULL WHERE id=$1",
        UUID(booking["id"]),
    )

    returned = await api.patch(
        f"/api/reservations/{booking['id']}/status",
        headers=headers,
        json={"status": "completed"},
    )
    assert returned.status_code == 200, returned.text
    cleared = await api.get(
        "/api/reservations", headers=headers, params={"overdue": "true"}
    )
    assert cleared.json()["total"] == 0


async def test_user_list_shows_unresolved_violation_points(
    api, auth, borrower, other_borrower, admin
):
    headers = auth.headers(admin)
    first = await api.post(
        "/api/admin/violations",
        headers=headers,
        json={"user_id": borrower["id"], "points": 2, "reason": "逾時歸還"},
    )
    assert first.status_code == 201, first.text
    resolved = await api.post(
        "/api/admin/violations",
        headers=headers,
        json={"user_id": borrower["id"], "points": 1, "reason": "未鎖門"},
    )
    assert resolved.status_code == 201, resolved.text
    closed = await api.patch(
        f"/api/admin/violations/{resolved.json()['id']}",
        headers=headers,
        json={"resolved": True},
    )
    assert closed.status_code == 200, closed.text

    listed = await api.get(
        "/api/admin/users", headers=headers, params={"role": "borrower"}
    )
    assert listed.status_code == 200, listed.text
    points = {
        item["id"]: item["violation_points"] for item in listed.json()["items"]
    }
    # Only open violations count, as for eligibility.
    assert points == {borrower["id"]: 2, other_borrower["id"]: 0}
