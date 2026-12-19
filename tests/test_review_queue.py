"""The admins' review queue: immediate requests first, then urgent ones,
each first come, first served; every pending request lists the bookings it overlaps; approving can
reject those in the same step. Also reading one booking and the grace time."""

import asyncio
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest

from app.rules import TAIPEI, urgent_cutoff
from tests.harness import ROOM_ID, add_profile, booking_payload

pytestmark = pytest.mark.asyncio


def taipei(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=TAIPEI)


@pytest.mark.parametrize(
    ("now", "cutoff"),
    [
        # Monday: urgent until Tuesday ends.
        ("2026-10-12T10:00", "2026-10-14T00:00"),
        ("2026-10-12T23:59", "2026-10-14T00:00"),
        # Friday and the weekend: urgent until Monday ends.
        ("2026-10-16T09:00", "2026-10-20T00:00"),
        ("2026-10-17T12:00", "2026-10-20T00:00"),
        ("2026-10-18T12:00", "2026-10-20T00:00"),
    ],
)
async def test_urgent_until_the_next_working_day_ends(now, cutoff):
    assert urgent_cutoff(taipei(now)) == taipei(cutoff)
    # The same instant given in UTC lands on the same Taipei day.
    assert urgent_cutoff(taipei(now).astimezone(timezone.utc)) == taipei(cutoff)


async def book(api, auth, user, clock, **changes):
    clock.now += timedelta(minutes=1)  # distinct request times
    response = await api.post(
        "/api/reservations",
        headers=auth.headers(user),
        json=booking_payload(**changes),
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def pending_list(api, auth, admin, **params):
    response = await api.get(
        "/api/reservations",
        headers=auth.headers(admin),
        params={"status": "pending", **params},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def test_reservation_room_filters_apply_before_pagination(
    api, auth, borrower, other_borrower, admin, clock
):
    science_room = UUID("11111111-1111-4111-8111-111111111112")
    engineering = await book(api, auth, borrower, clock)
    first = await book(api, auth, borrower, clock, room_id=science_room)
    second = await book(api, auth, other_borrower, clock, room_id=science_room)

    page = await pending_list(
        api,
        auth,
        admin,
        building="理學院",
        room_q=" sci-102 ",
        limit=1,
        offset=1,
    )
    assert page["total"] == 2
    assert [item["id"] for item in page["items"]] == [second]
    by_name = await pending_list(api, auth, admin, room_q="工學院")
    assert [item["id"] for item in by_name["items"]] == [engineering]
    own = await pending_list(api, auth, borrower, building="理學院")
    assert [item["id"] for item in own["items"]] == [first]

    path = "/api/admin/reservations/buildings"
    assert (
        await api.get(path, headers=auth.headers(borrower))
    ).status_code == 403
    response = await api.get(path, headers=auth.headers(admin))
    assert response.status_code == 200
    assert {"理學院", "工學院"} <= set(response.json()["items"])


async def test_select_all_pending_keeps_filters_and_allows_reviewing_more_than_100(
    api, db, auth, borrower, other_borrower, admin, clock
):
    science_room = UUID("11111111-1111-4111-8111-111111111112")
    other_room = await book(api, auth, borrower, clock)
    approved = await book(
        api,
        auth,
        other_borrower,
        clock,
        room_id=science_room,
        start="2026-10-14T10:00:00+08:00",
        end="2026-10-14T12:00:00+08:00",
    )
    admin_headers = auth.headers(admin)
    assert (
        await api.patch(
            f"/api/reservations/{approved}/status",
            headers=admin_headers,
            json={"status": "approved"},
        )
    ).status_code == 200

    inserted = await db.fetch(
        """INSERT INTO reservations
           (user_id,room_id,starts_at,ends_at,purpose,attendees,mode,request_id)
           SELECT $1,$2,$3,$4,'全選測試',1,'scheduled',gen_random_uuid()
           FROM generate_series(1,101) RETURNING id""",
        UUID(borrower["id"]),
        science_room,
        taipei("2026-10-13T10:00"),
        taipei("2026-10-13T12:00"),
    )
    filters = {
        "building": "理學院",
        "room_q": " sci-102 ",
        "review_check": "overlap",
        "limit": 5,
    }
    page = await pending_list(api, auth, admin, **filters)
    assert page["total"] == 101
    assert len(page["items"]) == 5
    everything = await pending_list(
        api, auth, admin, **filters, offset=5, all_pending="true"
    )
    ids = [item["id"] for item in everything["items"]]
    assert everything["total"] == 101
    assert set(ids) == {str(row["id"]) for row in inserted}

    forbidden = await api.get(
        "/api/reservations",
        headers=auth.headers(borrower),
        params={"status": "pending", "all_pending": "true"},
    )
    assert forbidden.status_code == 403
    assert (
        await api.post(
            "/api/admin/reservations/batch-approve",
            headers=admin_headers,
            json={"reservation_ids": ids},
        )
    ).status_code == 409
    rejected = await api.post(
        "/api/admin/reservations/batch-reject",
        headers=admin_headers,
        json={"reservation_ids": ids, "reason": "滿"},
    )
    assert rejected.status_code == 200, rejected.text
    assert set(rejected.json()["rejected_ids"]) == set(ids)
    assert rejected.json()["skipped_ids"] == []
    assert (
        await db.fetchval(
            "SELECT status FROM reservations WHERE id=$1", UUID(other_room)
        )
        == "pending"
    )


async def test_immediate_then_urgent_then_first_come_first_served(
    api, db, auth, borrower, other_borrower, admin, clock
):
    third = await add_profile(db, auth, index=3)
    fourth = await add_profile(db, auth, index=4)
    # Clock: Monday 10:00 Taipei, so urgent means starting before Wednesday.
    later = await book(
        api,
        auth,
        borrower,
        clock,
        start="2026-10-15T10:00:00+08:00",
        end="2026-10-15T12:00:00+08:00",
    )
    urgent_late = await book(api, auth, other_borrower, clock)
    urgent_early_request = await book(
        api,
        auth,
        third,
        clock,
        start="2026-10-13T14:00:00+08:00",
        end="2026-10-13T16:00:00+08:00",
    )
    # Asked last, but for now: it goes before every other.
    immediate = await book(
        api,
        auth,
        fourth,
        clock,
        mode="immediate",
        start="2026-10-12T10:10:00+08:00",
        end="2026-10-12T11:00:00+08:00",
    )
    # urgent_late was asked before urgent_early_request: it comes first.
    items = (await pending_list(api, auth, admin))["items"]
    assert [item["id"] for item in items] == [
        immediate,
        urgent_late,
        urgent_early_request,
        later,
    ]
    assert [item["urgent"] for item in items] == [True, True, True, False]

    # The admin tabs' dot asks only for waiting immediate requests.
    only = await pending_list(api, auth, admin, mode="immediate", limit=1)
    assert only["total"] == 1
    assert [item["id"] for item in only["items"]] == [immediate]

    # Other lists keep newest first.
    everything = await api.get("/api/reservations", headers=auth.headers(admin))
    assert [item["id"] for item in everything.json()["items"]] == [
        immediate,
        urgent_early_request,
        urgent_late,
        later,
    ]


async def test_conflicts_cover_every_page_and_approved_bookings(
    api, db, auth, borrower, other_borrower, admin, clock
):
    third = await add_profile(db, auth, index=3)
    fourth = await add_profile(db, auth, index=4)
    other_room = await db.fetchval(
        "SELECT id FROM rooms WHERE id<>$1 AND active LIMIT 1", ROOM_ID
    )
    approved = await book(api, auth, borrower, clock)
    response = await api.patch(
        f"/api/reservations/{approved}/status",
        headers=auth.headers(admin),
        json={"status": "approved"},
    )
    assert response.status_code == 200, response.text

    # 10:00–12:00 is approved. Overlapping: 11:00–13:00 and 11:30–12:30.
    first = await book(
        api,
        auth,
        other_borrower,
        clock,
        start="2026-10-13T11:00:00+08:00",
        end="2026-10-13T13:00:00+08:00",
    )
    second = await book(
        api,
        auth,
        third,
        clock,
        start="2026-10-13T11:30:00+08:00",
        end="2026-10-13T12:30:00+08:00",
    )
    # Not overlapping: right after the 11:00–13:00 one (an edge only)...
    after = await book(
        api,
        auth,
        fourth,
        clock,
        start="2026-10-13T13:00:00+08:00",
        end="2026-10-13T14:00:00+08:00",
    )
    # ...and the same time in another room.
    elsewhere = await book(api, auth, borrower, clock, room_id=other_room)

    # One per page: the overlaps are still found.
    pages = [
        (await pending_list(api, auth, admin, limit=1, offset=offset))["items"][
            0
        ]
        for offset in range(4)
    ]
    conflicts = {
        item["id"]: [(c["id"], c["status"]) for c in item["conflicts"]]
        for item in pages
    }
    assert conflicts == {
        first: [(approved, "approved"), (second, "pending")],
        second: [(approved, "approved"), (first, "pending")],
        after: [],
        elsewhere: [],
    }
    assert set(pages[0]["conflicts"][0]) == {
        "id",
        "status",
        "user_name",
        "starts_at",
        "ends_at",
        "created_at",
        "purpose",
        "attendees",
    }

    overlapping = await pending_list(
        api, auth, admin, review_check="overlap", limit=1, offset=1
    )
    assert overlapping["total"] == 2
    assert [item["id"] for item in overlapping["items"]] == [second]
    clear = await pending_list(api, auth, admin, review_check="clear")
    assert clear["total"] == 2
    assert {item["id"] for item in clear["items"]} == {after, elsewhere}

    # Borrowers never see others' bookings through this.
    own = await api.get(
        "/api/reservations", headers=auth.headers(other_borrower)
    )
    assert [item["id"] for item in own.json()["items"]] == [first]
    assert "conflicts" not in own.json()["items"][0]
    filtered_own = await api.get(
        "/api/reservations",
        headers=auth.headers(other_borrower),
        params={"status": "pending", "review_check": "overlap"},
    )
    assert filtered_own.status_code == 403

    cancelled = await api.patch(
        f"/api/reservations/{approved}/status",
        headers=auth.headers(admin),
        json={"status": "cancelled"},
    )
    assert cancelled.status_code == 200
    pending_only = await pending_list(api, auth, admin, review_check="overlap")
    assert {item["id"] for item in pending_only["items"]} == {first, second}
    assert all(
        [item["status"] for item in row["conflicts"]] == ["pending"]
        for row in pending_only["items"]
    )


async def test_approving_can_reject_the_overlapping_requests(
    api, db, auth, borrower, other_borrower, admin, clock
):
    third = await add_profile(db, auth, index=3)
    chosen = await book(api, auth, borrower, clock)
    loser = await book(api, auth, other_borrower, clock)
    not_overlapping = await book(
        api,
        auth,
        third,
        clock,
        start="2026-10-13T14:00:00+08:00",
        end="2026-10-13T16:00:00+08:00",
    )
    headers = auth.headers(admin)

    # A reason is needed, and only approving may reject others.
    no_reason = await api.patch(
        f"/api/reservations/{chosen}/status",
        headers=headers,
        json={"status": "approved", "reject_ids": [loser]},
    )
    assert no_reason.status_code == 422, no_reason.text
    not_approving = await api.patch(
        f"/api/reservations/{chosen}/status",
        headers=headers,
        json={
            "status": "rejected",
            "reason": "不符規定",
            "reject_ids": [loser],
            "reject_reason": "該時段已核准其他借用",
        },
    )
    assert not_approving.status_code == 422, not_approving.text

    before = await db.fetchval("SELECT count(*) FROM notifications")
    response = await api.patch(
        f"/api/reservations/{chosen}/status",
        headers=headers,
        json={
            "status": "approved",
            "reject_ids": [loser, not_overlapping],
            "reject_reason": "該時段已核准其他借用",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "approved"
    assert response.json()["rejected_ids"] == [loser]

    rows = {
        str(row["id"]): row
        for row in await db.fetch(
            "SELECT id,status,decision_reason FROM reservations"
        )
    }
    assert rows[chosen]["status"] == "approved"
    assert rows[loser]["status"] == "rejected"
    assert rows[loser]["decision_reason"] == "該時段已核准其他借用"
    assert rows[not_overlapping]["status"] == "pending"
    # Both owners are told.
    assert await db.fetchval("SELECT count(*) FROM notifications") == before + 2


async def test_batch_reject_uses_one_reason_and_skips_processed_requests(
    api, db, auth, borrower, other_borrower, admin, clock
):
    first = await book(api, auth, borrower, clock)
    second = await book(
        api,
        auth,
        other_borrower,
        clock,
        start="2026-10-13T14:00:00+08:00",
        end="2026-10-13T16:00:00+08:00",
    )
    approved = await book(
        api,
        auth,
        borrower,
        clock,
        start="2026-10-14T10:00:00+08:00",
        end="2026-10-14T12:00:00+08:00",
    )
    headers = auth.headers(admin)
    assert (
        await api.patch(
            f"/api/reservations/{approved}/status",
            headers=headers,
            json={"status": "approved"},
        )
    ).status_code == 200
    missing = str(uuid4())
    path = "/api/admin/reservations/batch-reject"
    reason = "該時段教室需進行設備維護"
    payload = {
        "reservation_ids": [first, second, approved, missing],
        "reason": f" {reason} ",
    }
    assert (
        await api.post(path, headers=auth.headers(borrower), json=payload)
    ).status_code == 403
    for changes in ({"reason": "   "}, {"reservation_ids": []}):
        assert (
            await api.post(path, headers=headers, json={**payload, **changes})
        ).status_code == 422

    notification_count = await db.fetchval("SELECT count(*) FROM notifications")
    response = await api.post(path, headers=headers, json=payload)
    assert response.status_code == 200, response.text
    assert set(response.json()["rejected_ids"]) == {first, second}
    assert set(response.json()["skipped_ids"]) == {approved, missing}
    rows = {
        str(row["id"]): row
        for row in await db.fetch(
            "SELECT id,status,decision_reason,reviewed_by FROM reservations"
        )
    }
    for identifier in (first, second):
        assert rows[identifier]["status"] == "rejected"
        assert rows[identifier]["decision_reason"] == reason
        assert rows[identifier]["reviewed_by"] == UUID(admin["id"])
    assert rows[approved]["status"] == "approved"
    retry = await api.post(path, headers=headers, json=payload)
    assert retry.status_code == 200, retry.text
    assert retry.json()["rejected_ids"] == []
    assert await db.fetchval("SELECT count(*) FROM notifications") == (
        notification_count + 2
    )


async def test_batch_reject_accepts_one_request_with_a_one_character_reason(
    api, db, auth, borrower, admin, clock
):
    identifier = await book(api, auth, borrower, clock)
    response = await api.post(
        "/api/admin/reservations/batch-reject",
        headers=auth.headers(admin),
        json={"reservation_ids": [identifier], "reason": " 滿 "},
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"rejected_ids": [identifier], "skipped_ids": []}
    row = await db.fetchrow(
        "SELECT status,decision_reason FROM reservations WHERE id=$1",
        UUID(identifier),
    )
    assert row["status"] == "rejected"
    assert row["decision_reason"] == "滿"


async def test_batch_approve_leaves_every_request_pending_when_selection_overlaps(
    api, db, auth, borrower, other_borrower, admin, clock
):
    first = await book(api, auth, borrower, clock)
    second = await book(api, auth, other_borrower, clock)
    adjacent = await book(
        api,
        auth,
        borrower,
        clock,
        start="2026-10-13T12:00:00+08:00",
        end="2026-10-13T14:00:00+08:00",
    )
    path = "/api/admin/reservations/batch-approve"
    response = await api.post(
        path,
        headers=auth.headers(admin),
        json={"reservation_ids": [second, adjacent, first]},
    )
    assert response.status_code == 409, response.text
    assert "請先取消勾選" in response.json()["detail"]
    assert (
        await db.fetchval(
            "SELECT count(*) FROM reservations WHERE status='pending'"
        )
        == 3
    )

    resolved = await api.post(
        path,
        headers=auth.headers(admin),
        json={"reservation_ids": [first, adjacent]},
    )
    assert resolved.status_code == 200, resolved.text
    assert set(resolved.json()["approved_ids"]) == {first, adjacent}
    assert resolved.json()["skipped"] == []
    assert (
        await db.fetchval(
            "SELECT status FROM reservations WHERE id=$1", UUID(second)
        )
        == "pending"
    )


async def test_batch_approve_accepts_one_remaining_selection(
    api, auth, borrower, admin, clock
):
    booking = await book(api, auth, borrower, clock)
    response = await api.post(
        "/api/admin/reservations/batch-approve",
        headers=auth.headers(admin),
        json={"reservation_ids": [booking]},
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"approved_ids": [booking], "skipped": []}


async def test_parallel_batches_can_approve_requests_across_the_same_rooms(
    api, db, auth, borrower, other_borrower, admin
):
    science_room = UUID("11111111-1111-4111-8111-111111111112")
    schedules = [
        (borrower, ROOM_ID, "10:00", "12:00"),
        (other_borrower, science_room, "10:00", "12:00"),
        (other_borrower, science_room, "14:00", "16:00"),
        (borrower, ROOM_ID, "14:00", "16:00"),
    ]
    ids = [UUID(int=index) for index in range(1, 5)]
    await db.executemany(
        """INSERT INTO reservations
           (id,user_id,room_id,starts_at,ends_at,purpose,attendees,mode,request_id)
           VALUES ($1,$2,$3,$4,$5,'並行審核測試',1,'scheduled',gen_random_uuid())""",
        [
            (
                identifier,
                UUID(user["id"]),
                room,
                taipei(f"2026-10-13T{start}"),
                taipei(f"2026-10-13T{end}"),
            )
            for identifier, (user, room, start, end) in zip(ids, schedules)
        ],
    )
    batches = [
        [str(identifier) for identifier in ids[index : index + 2]]
        for index in (0, 2)
    ]
    responses = await asyncio.gather(
        *(
            api.post(
                "/api/admin/reservations/batch-approve",
                headers=auth.headers(admin),
                json={"reservation_ids": batch},
            )
            for batch in batches
        )
    )
    for response, batch in zip(responses, batches):
        assert response.status_code == 200, response.text
        assert response.json() == {"approved_ids": batch, "skipped": []}


async def test_single_review_and_batch_review_lock_reservations_in_one_order(
    api, db, auth, borrower, other_borrower, admin, clock
):
    chosen = await book(api, auth, borrower, clock)
    competing = await book(api, auth, other_borrower, clock)
    await db.execute(
        """CREATE FUNCTION pause_review_update() RETURNS trigger LANGUAGE plpgsql AS $$
           BEGIN PERFORM pg_sleep(0.5); RETURN NEW; END $$"""
    )
    await db.execute(
        f"""CREATE TRIGGER pause_chosen_review BEFORE UPDATE ON reservations
            FOR EACH ROW WHEN (NEW.id='{chosen}'::uuid AND NEW.status='approved')
            EXECUTE FUNCTION pause_review_update()"""
    )
    headers = auth.headers(admin)
    single = asyncio.create_task(
        api.patch(
            f"/api/reservations/{chosen}/status",
            headers=headers,
            json={
                "status": "approved",
                "reject_ids": [competing],
                "reject_reason": "該時段已核准其他借用",
            },
        )
    )
    for _ in range(100):
        if await db.fetchval(
            """SELECT EXISTS(SELECT 1 FROM pg_stat_activity
               WHERE query LIKE 'UPDATE reservations SET status=%'
                 AND wait_event='PgSleep')"""
        ):
            break
        await asyncio.sleep(0.01)
    else:
        pytest.fail("Single review did not reach the controlled update")
    batch_task = asyncio.create_task(
        api.post(
            "/api/admin/reservations/batch-approve",
            headers=headers,
            json={"reservation_ids": [competing]},
        )
    )
    for _ in range(80):
        if await db.fetchval(
            """SELECT EXISTS(SELECT 1 FROM pg_stat_activity
               WHERE query LIKE 'SELECT * FROM reservations%'
                 AND wait_event_type='Lock')"""
        ):
            break
        await asyncio.sleep(0.005)
    else:
        pytest.fail("Batch review did not wait for the single review's lock")
    batch = await batch_task
    approved = await single
    assert approved.status_code == 200, approved.text
    assert approved.json()["rejected_ids"] == [competing]
    assert batch.status_code == 200, batch.text
    assert batch.json() == {
        "approved_ids": [],
        "skipped": [{"id": competing, "reason": "申請已處理或找不到"}],
    }


async def test_single_rejection_and_batch_approval_lock_profiles_before_room(
    api, db, auth, borrower, other_borrower, admin, clock
):
    chosen = await book(api, auth, borrower, clock)
    rejected = await book(api, auth, other_borrower, clock)
    later = await book(
        api,
        auth,
        other_borrower,
        clock,
        start="2026-10-13T14:00:00+08:00",
        end="2026-10-13T16:00:00+08:00",
    )
    await db.execute(
        """CREATE FUNCTION pause_review_update() RETURNS trigger LANGUAGE plpgsql AS $$
           BEGIN PERFORM pg_sleep(0.5); RETURN NEW; END $$"""
    )
    await db.execute(
        f"""CREATE TRIGGER pause_chosen_review BEFORE UPDATE ON reservations
            FOR EACH ROW WHEN (NEW.id='{chosen}'::uuid AND NEW.status='approved')
            EXECUTE FUNCTION pause_review_update()"""
    )
    headers = auth.headers(admin)
    single = asyncio.create_task(
        api.patch(
            f"/api/reservations/{chosen}/status",
            headers=headers,
            json={
                "status": "approved",
                "reject_ids": [rejected],
                "reject_reason": "該時段已核准其他借用",
            },
        )
    )
    for _ in range(100):
        if await db.fetchval(
            """SELECT EXISTS(SELECT 1 FROM pg_stat_activity
               WHERE query LIKE 'UPDATE reservations SET status=%'
                 AND wait_event='PgSleep')"""
        ):
            break
        await asyncio.sleep(0.01)
    else:
        pytest.fail("Single review did not reach the controlled update")
    batch_task = asyncio.create_task(
        api.post(
            "/api/admin/reservations/batch-approve",
            headers=headers,
            json={"reservation_ids": [later]},
        )
    )
    for _ in range(80):
        if await db.fetchval(
            """SELECT EXISTS(SELECT 1 FROM pg_stat_activity
               WHERE query LIKE 'SELECT * FROM profiles WHERE id=ANY%'
                 AND wait_event_type='Lock')"""
        ):
            break
        await asyncio.sleep(0.005)
    else:
        pytest.fail("Batch review did not wait for the borrower's profile")
    batch = await batch_task
    approved = await single
    assert approved.status_code == 200, approved.text
    assert approved.json()["rejected_ids"] == [rejected]
    assert batch.status_code == 200, batch.text
    assert batch.json() == {"approved_ids": [later], "skipped": []}


async def test_batch_approve_reports_unavailable_items_and_applies_valid_ones(
    api, db, auth, borrower, other_borrower, admin, clock
):
    held = await book(api, auth, borrower, clock)
    overlap = await book(api, auth, other_borrower, clock)
    free = await book(
        api,
        auth,
        other_borrower,
        clock,
        start="2026-10-13T14:00:00+08:00",
        end="2026-10-13T16:00:00+08:00",
    )
    admin_headers = auth.headers(admin)
    assert (
        await api.patch(
            f"/api/reservations/{held}/status",
            headers=admin_headers,
            json={"status": "approved"},
        )
    ).status_code == 200
    path = "/api/admin/reservations/batch-approve"
    payload = {"reservation_ids": [held, overlap, free]}
    assert (
        await api.post(path, headers=auth.headers(borrower), json=payload)
    ).status_code == 403
    response = await api.post(path, headers=admin_headers, json=payload)
    assert response.status_code == 200, response.text
    assert response.json()["approved_ids"] == [free]
    assert {
        item["id"]: item["reason"] for item in response.json()["skipped"]
    } == {held: "申請已處理或找不到", overlap: "此教室時段已被核准借用"}
    assert (
        await db.fetchval(
            "SELECT status FROM reservations WHERE id=$1", UUID(overlap)
        )
        == "pending"
    )
    assert await db.fetchval(
        "SELECT reviewed_by FROM reservations WHERE id=$1", UUID(free)
    ) == UUID(admin["id"])


async def test_one_booking_reads_for_its_owner_and_admins(
    api, auth, borrower, other_borrower, admin, clock
):
    mine = await book(api, auth, borrower, clock)
    own = await api.get(
        f"/api/reservations/{mine}", headers=auth.headers(borrower)
    )
    assert own.status_code == 200, own.text
    assert own.json()["id"] == mine
    assert "conflicts" not in own.json()

    as_admin = await api.get(
        f"/api/reservations/{mine}", headers=auth.headers(admin)
    )
    assert as_admin.status_code == 200, as_admin.text
    assert as_admin.json()["conflicts"] == []

    stranger = await api.get(
        f"/api/reservations/{mine}", headers=auth.headers(other_borrower)
    )
    assert stranger.status_code == 404


async def test_config_gives_the_return_grace(api):
    response = await api.get("/api/config")
    assert response.json()["return_grace_minutes"] == 30


async def test_key_desk_lists_by_start_time_and_keeps_keys_out(
    api, db, auth, borrower, other_borrower, admin, clock
):
    third = await add_profile(db, auth, index=3)
    fourth = await add_profile(db, auth, index=4)
    headers = auth.headers(admin)

    async def approve(reservation_id, *more):
        for status in ("approved", *more):
            response = await api.patch(
                f"/api/reservations/{reservation_id}/status",
                headers=headers,
                json={"status": status},
            )
            assert response.status_code == 200, response.text

    # Clock: Monday 2026-10-12 10:00 Taipei.
    tomorrow = await book(api, auth, third, clock)
    later_today = await book(
        api,
        auth,
        other_borrower,
        clock,
        start="2026-10-12T14:00:00+08:00",
        end="2026-10-12T16:00:00+08:00",
    )
    out = await book(
        api,
        auth,
        borrower,
        clock,
        # Not started yet (approval closes at the start); the key may go
        # out from 09:55.
        start="2026-10-12T10:10:00+08:00",
        end="2026-10-12T11:00:00+08:00",
    )
    await book(  # still pending: not the key desk's
        api,
        auth,
        fourth,
        clock,
        start="2026-10-12T16:00:00+08:00",
        end="2026-10-12T17:00:00+08:00",
    )
    await approve(tomorrow)
    await approve(later_today)
    await approve(out, "checked_out")

    async def desk(**params):
        response = await api.get(
            "/api/reservations",
            headers=headers,
            params={"keys": "true", **params},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        if "limit" not in params:
            assert body["total"] == len(body["items"])
        return [item["id"] for item in body["items"]]

    assert await desk(day="2026-10-12") == [out, later_today]
    assert await desk() == [out, later_today, tomorrow]
    assert await desk(key_state="awaiting_pickup") == [later_today, tomorrow]
    assert await desk(day="2026-10-12", key_state="awaiting_pickup") == [
        later_today
    ]
    clock.now = taipei("2026-10-12T11:29")
    assert await desk(key_state="unreturned") == [out]
    assert await desk(key_state="overdue") == []
    clock.now = taipei("2026-10-12T11:30")
    assert await desk(key_state="unreturned") == []
    assert await desk(key_state="overdue") == [out]
    assert await desk(day="2026-10-12", limit=1, offset=1) == [later_today]
    paged = await api.get(
        "/api/reservations",
        headers=headers,
        params={"keys": "true", "day": "2026-10-12", "limit": 1},
    )
    assert paged.json()["total"] == 2

    # Next morning: yesterday's key is still out; the ended booking is gone.
    clock.now = taipei("2026-10-13T09:00")
    assert await desk(day="2026-10-13") == [out, tomorrow]
    assert await desk() == [out, tomorrow]

    # A return time means the key is back even if the status lags behind.
    await db.execute(
        """UPDATE reservations SET key_returned_at=$2,
           key_returned_by=key_handed_by WHERE id=$1""",
        UUID(out),
        clock.now,
    )
    assert await desk(day="2026-10-13") == [tomorrow]
    assert await desk() == [tomorrow]
    assert await desk(key_state="overdue") == []
