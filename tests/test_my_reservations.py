"""我的借用 lists only the caller's own bookings, admins included; no
parameter widens a borrower's list beyond their own."""

import pytest

from tests.harness import booking_payload

pytestmark = pytest.mark.asyncio


async def book(api, auth, user, **changes):
    response = await api.post(
        "/api/reservations",
        headers=auth.headers(user),
        json=booking_payload(**changes),
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def listed(api, auth, user, **params):
    response = await api.get(
        "/api/reservations", headers=auth.headers(user), params=params
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == len(body["items"])
    return {item["id"] for item in body["items"]}


async def test_mine_limits_admins_to_their_own_bookings(
    api, auth, borrower, other_borrower, admin
):
    theirs = await book(api, auth, borrower)
    others = await book(
        api,
        auth,
        other_borrower,
        start="2026-10-13T13:00:00+08:00",
        end="2026-10-13T14:00:00+08:00",
    )
    own = await book(
        api,
        auth,
        admin,
        start="2026-10-13T15:00:00+08:00",
        end="2026-10-13T16:00:00+08:00",
    )
    assert await listed(api, auth, admin) == {theirs, others, own}
    assert await listed(api, auth, admin, mine="true") == {own}
    assert await listed(api, auth, admin, mine="true", status="pending") == {
        own
    }


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"mine": "false"},
        {"mine": "true"},
        {"status": "pending"},
        {"overdue": "true"},
        {"limit": 100, "offset": 0},
    ],
)
async def test_no_parameter_widens_a_borrowers_list(
    api, auth, borrower, other_borrower, params
):
    theirs = await book(api, auth, borrower)
    await book(
        api,
        auth,
        other_borrower,
        start="2026-10-13T13:00:00+08:00",
        end="2026-10-13T14:00:00+08:00",
    )
    expected = set() if params.get("overdue") else {theirs}
    assert await listed(api, auth, borrower, **params) == expected
