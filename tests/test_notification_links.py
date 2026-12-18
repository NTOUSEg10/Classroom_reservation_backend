"""Each notice says whether its booking is the reader's own, so the app
opens it in 我的借用 or, for admins' notices about others, 借用管理."""

from datetime import timedelta

import pytest

from notification_worker.overdue import REMINDER_TITLE, notify_overdue_returns
from tests.harness import NOW, booking_payload

pytestmark = pytest.mark.asyncio


async def notices(api, auth, user):
    response = await api.get("/api/notifications", headers=auth.headers(user))
    assert response.status_code == 200, response.text
    return response.json()["items"]


async def test_notices_tell_own_bookings_from_others(
    api, pool, auth, borrower, admin
):
    headers = auth.headers(admin)
    # The admin's own booking, and a borrower's whose key goes overdue.
    own = await api.post(
        "/api/reservations",
        headers=headers,
        json=booking_payload(
            start="2026-10-13T14:00:00+08:00", end="2026-10-13T15:00:00+08:00"
        ),
    )
    assert own.status_code == 201, own.text
    theirs = await api.post(
        "/api/reservations",
        headers=auth.headers(borrower),
        json=booking_payload(
            start="2026-10-12T10:10:00+08:00", end="2026-10-12T11:00:00+08:00"
        ),
    )
    assert theirs.status_code == 201, theirs.text
    for status in ("approved", "checked_out"):
        response = await api.patch(
            f"/api/reservations/{theirs.json()['id']}/status",
            headers=headers,
            json={"status": status},
        )
        assert response.status_code == 200, response.text
    await notify_overdue_returns(pool, NOW + timedelta(hours=2))

    by_title = {n["title"]: n for n in await notices(api, auth, admin)}
    assert by_title["借用申請已送出"]["own_reservation"] is True
    assert by_title[REMINDER_TITLE]["own_reservation"] is False

    # The borrower's notices are all about their own booking.
    assert {
        n["own_reservation"] for n in await notices(api, auth, borrower)
    } == {True}

    # Marking one read answers the same shape.
    reminder = by_title[REMINDER_TITLE]
    read = await api.patch(
        f"/api/notifications/{reminder['id']}/read", headers=headers
    )
    assert read.status_code == 200, read.text
    assert read.json()["own_reservation"] is False
    assert read.json()["read_at"]


async def test_a_notice_without_a_booking_has_no_owner(
    api, auth, borrower, admin
):
    response = await api.patch(
        f"/api/admin/users/{borrower['id']}",
        headers=auth.headers(admin),
        json={"suspended": True},
    )
    assert response.status_code == 200, response.text
    (notice,) = await notices(api, auth, borrower)
    assert notice["reservation_id"] is None
    assert notice["own_reservation"] is None
