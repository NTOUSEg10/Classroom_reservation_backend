"""Requests no admin reviewed in time are cancelled by the worker: a
scheduled one when it starts, an immediate one 15 minutes after it starts."""

from datetime import timedelta
from uuid import UUID

import pytest

from notification_worker.expired import EXPIRED_REASON, cancel_expired_requests
from tests.harness import NOW, add_profile, booking_payload, settings_for
from tests.harness import test_database_url as database_url

pytestmark = pytest.mark.asyncio


async def book(api, auth, user, **changes):
    response = await api.post(
        "/api/reservations",
        headers=auth.headers(user),
        json=booking_payload(**changes),
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def statuses(db):
    return {
        str(row["id"]): (row["status"], row["decision_reason"])
        for row in await db.fetch(
            "SELECT id,status,decision_reason FROM reservations"
        )
    }


async def test_unreviewed_requests_are_cancelled_when_they_expire(
    api, db, pool, auth, borrower, other_borrower, admin
):
    third = await add_profile(db, auth, index=3)
    # Clock: 2026-10-12 10:00 Taipei.
    scheduled = await book(
        api,
        auth,
        borrower,
        start="2026-10-12T11:00:00+08:00",
        end="2026-10-12T12:00:00+08:00",
    )
    immediate = await book(
        api,
        auth,
        other_borrower,
        mode="immediate",
        start="2026-10-12T10:05:00+08:00",
        end="2026-10-12T11:30:00+08:00",
    )
    approved = await book(
        api,
        auth,
        third,
        start="2026-10-12T14:00:00+08:00",
        end="2026-10-12T15:00:00+08:00",
    )
    response = await api.patch(
        f"/api/reservations/{approved}/status",
        headers=auth.headers(admin),
        json={"status": "approved"},
    )
    assert response.status_code == 200, response.text
    settings = settings_for(database_url())

    # 10:19: the immediate one started at 10:05 and may still be approved.
    almost = NOW + timedelta(minutes=19)
    assert await cancel_expired_requests(pool, settings, almost) == []

    # 10:20: 15 minutes past its start, the immediate one is cancelled.
    window_end = NOW + timedelta(minutes=20)
    cancelled = await cancel_expired_requests(pool, settings, window_end)
    assert [str(x) for x in cancelled] == [immediate]
    rows = await statuses(db)
    assert rows[immediate] == ("cancelled", EXPIRED_REASON)
    assert rows[scheduled][0] == "pending"

    # 11:00: the scheduled one starts unreviewed.
    at_start = NOW + timedelta(hours=1)
    cancelled = await cancel_expired_requests(pool, settings, at_start)
    assert [str(x) for x in cancelled] == [scheduled]
    rows = await statuses(db)
    assert rows[scheduled] == ("cancelled", EXPIRED_REASON)
    assert rows[approved][0] == "approved"
    note = await db.fetchrow(
        "SELECT user_id,body FROM notifications WHERE reservation_id=$1"
        " AND title='借用狀態更新'",
        UUID(scheduled),
    )
    assert str(note["user_id"]) == borrower["id"]
    assert EXPIRED_REASON in note["body"]

    # Run again: nothing twice, and the approved one stays.
    assert await cancel_expired_requests(pool, settings, at_start) == []
    at_end = NOW + timedelta(minutes=90)
    assert await cancel_expired_requests(pool, settings, at_end) == []
    assert (await statuses(db))[approved][0] == "approved"


async def test_a_started_scheduled_request_cannot_be_approved(
    api, auth, borrower, admin, clock
):
    request = await book(
        api,
        auth,
        borrower,
        start="2026-10-12T11:00:00+08:00",
        end="2026-10-12T12:00:00+08:00",
    )
    clock.now = NOW + timedelta(hours=1)
    response = await api.patch(
        f"/api/reservations/{request}/status",
        headers=auth.headers(admin),
        json={"status": "approved"},
    )
    assert response.status_code == 409
    assert "逾期" in response.json()["detail"]


async def test_an_immediate_request_can_be_approved_for_15_minutes(
    api, auth, borrower, other_borrower, admin, clock
):
    # Clock: 10:00. Both start at 10:05.
    on_time = await book(
        api,
        auth,
        borrower,
        mode="immediate",
        start="2026-10-12T10:05:00+08:00",
        end="2026-10-12T11:00:00+08:00",
    )
    too_late = await book(
        api,
        auth,
        other_borrower,
        mode="immediate",
        start="2026-10-12T10:05:00+08:00",
        end="2026-10-12T11:00:00+08:00",
        room_id="11111111-1111-4111-8111-111111111112",
    )
    clock.now = NOW + timedelta(minutes=19)
    response = await api.patch(
        f"/api/reservations/{on_time}/status",
        headers=auth.headers(admin),
        json={"status": "approved"},
    )
    assert response.status_code == 200, response.text

    clock.now = NOW + timedelta(minutes=20)
    response = await api.patch(
        f"/api/reservations/{too_late}/status",
        headers=auth.headers(admin),
        json={"status": "approved"},
    )
    assert response.status_code == 409
    assert "15 分鐘" in response.json()["detail"]
