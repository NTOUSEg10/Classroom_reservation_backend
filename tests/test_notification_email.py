import asyncio
import json
from datetime import timedelta
from uuid import uuid4

import httpx
import pytest

from app.main import create_app
from app.notification_email import queue_notification_email
from notification_worker.email import RETRY_WINDOW, dispatch_next_email
from tests.harness import NOW, ROOM_ID, ROOT, booking_payload, settings_for


@pytest.fixture
def email_settings():
    settings = settings_for("")
    settings.resend_api_key = "re_test_only"
    settings.resend_from_email = "no-reply@example.test"
    return settings


@pytest.fixture
async def email_api(pool, auth, clock, email_settings):
    app = create_app(
        email_settings,
        auth_transport=httpx.MockTransport(auth.handle),
        pool=pool,
        clock=clock,
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            yield client


async def queue_sample(conn, settings):
    await queue_notification_email(
        conn,
        settings,
        NOW,
        recipient="borrower@example.test",
        event_key="sample/123",
        subject="測試通知",
        message="測試內容",
    )


@pytest.mark.parametrize(
    "status,label", [("approved", "已核准"), ("rejected", "已拒絕")]
)
async def test_review_sends_one_email_to_applicant(
    email_api,
    email_settings,
    db,
    pool,
    auth,
    borrower,
    admin,
    clock,
    status,
    label,
):
    created = await email_api.post(
        "/api/reservations",
        headers=auth.headers(borrower),
        json=booking_payload(),
    )
    assert created.status_code == 201
    booking = created.json()
    decision = await email_api.patch(
        f"/api/reservations/{booking['id']}/status",
        headers=auth.headers(admin),
        json={"status": status, "reason": "審核測試"},
    )
    assert decision.status_code == 200
    sent = []
    responses = iter([503, 200])

    def provider(request):
        assert request.url == httpx.URL("https://api.resend.com/emails")
        assert request.headers["Authorization"] == "Bearer re_test_only"
        assert (
            request.headers["Idempotency-Key"]
            == f"reservation-decision/{booking['id']}/{status}"
        )
        if next(responses) == 503:
            return httpx.Response(503)
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "test-msg"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(provider)
    ) as client:
        assert await dispatch_next_email(
            pool, client, email_settings.resend_api_key, clock=clock
        )
        assert not await dispatch_next_email(
            pool, client, email_settings.resend_api_key, clock=clock
        )
        assert await db.fetchval("SELECT status FROM reservations") == status
        assert not sent
        clock.now += timedelta(seconds=30)
        assert await dispatch_next_email(
            pool, client, email_settings.resend_api_key, clock=clock
        )
        assert not await dispatch_next_email(
            pool, client, email_settings.resend_api_key, clock=clock
        )
    assert len(sent) == 1
    mail = sent[0]
    assert mail["to"] == [borrower["email"]]
    assert mail["from"] == email_settings.resend_from_email
    assert label in mail["subject"] and booking["room_name"] in mail["text"]
    # The HTML twin carries the site's look and the same facts.
    assert "海大教室借用" in mail["html"] and "#1f3460" in mail["html"]
    assert booking["room_name"] in mail["html"]
    assert (
        "2026/10/13 10:00" in mail["text"] and "/reservations" in mail["text"]
    )
    assert (
        await db.fetchval("SELECT accepted_at FROM email_outbox") == clock.now
    )


async def test_points_auto_suspend_and_manual_suspend_emails(
    email_api, db, auth, borrower, other_borrower, admin
):
    headers = auth.headers(admin)
    for points in (1, 2):
        response = await email_api.post(
            "/api/admin/violations",
            headers=headers,
            json={
                "user_id": borrower["id"],
                "points": points,
                "reason": "逾期歸還",
            },
        )
        assert response.status_code == 201
        key = f"violation-created/{response.json()['id']}"
        mail = json.loads(
            await db.fetchval(
                "SELECT payload FROM email_outbox WHERE event_key=$1", key
            )
        )
        assert mail["to"] == [borrower["email"]]
        assert f"新增 {points} 點" in mail["text"]
        assert ("已暫停" in mail["text"]) == (points == 2)

    for user in (borrower, other_borrower, other_borrower):
        response = await email_api.patch(
            f"/api/admin/users/{user['id']}",
            headers=headers,
            json={"suspended": True},
        )
        assert response.status_code == 200
    assert await db.fetchval("SELECT count(*) FROM email_outbox") == 3
    manual = json.loads(
        await db.fetchval(
            "SELECT payload FROM email_outbox WHERE event_key LIKE 'account-suspension/%'"
        )
    )
    assert (
        manual["to"] == [other_borrower["email"]]
        and "停權" in manual["subject"]
    )


async def test_two_workers_retry_with_same_payload_after_lost_ack(
    db, pool, clock, email_settings
):
    await queue_sample(db, email_settings)
    deliveries = {}
    attempts = []

    def provider(request):
        key = request.headers["Idempotency-Key"]
        deliveries.setdefault(key, request.content)
        assert request.content == deliveries[key]
        attempts.append(key)
        if len(attempts) == 1:
            raise httpx.ReadTimeout("lost response")
        return httpx.Response(200, json={"id": "same-accepted-email"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(provider)
    ) as first:
        assert sorted(
            await asyncio.gather(
                *(
                    dispatch_next_email(pool, first, "test", clock=clock)
                    for _ in range(2)
                )
            )
        ) == [False, True]
        assert not await dispatch_next_email(pool, first, "test", clock=clock)

    clock.now += timedelta(seconds=30)
    # A new sender only has the durable DB record, as after a restart.
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(provider)
    ) as restarted:
        assert await dispatch_next_email(pool, restarted, "test", clock=clock)
        assert not await dispatch_next_email(
            pool, restarted, "test", clock=clock
        )
    assert attempts == ["sample/123", "sample/123"]
    assert len(deliveries) == 1
    row = await db.fetchrow(
        "SELECT attempts,last_error,accepted_at FROM email_outbox"
    )
    assert tuple(row) == (2, None, clock.now)


@pytest.mark.parametrize(
    "status,body,headers,delay",
    [
        (503, {}, {}, 30),
        (429, {}, {"Retry-After": "120"}, 120),
        (409, {"name": "concurrent_idempotent_requests"}, {}, 30),
        (200, {}, {}, 30),
        (422, {}, {}, None),
        (409, {"name": "invalid_idempotent_request"}, {}, None),
    ],
)
async def test_provider_failure_policy(
    db, pool, clock, email_settings, status, body, headers, delay
):
    await queue_sample(db, email_settings)
    transport = httpx.MockTransport(
        lambda _: httpx.Response(status, json=body, headers=headers)
    )
    async with httpx.AsyncClient(transport=transport) as client:
        await dispatch_next_email(pool, client, "test", clock=clock)
    row = await db.fetchrow(
        "SELECT next_attempt_at,last_error,accepted_at FROM email_outbox"
    )
    assert row["accepted_at"] is None and row["last_error"]
    assert row["next_attempt_at"] == (
        NOW + timedelta(seconds=delay) if delay else None
    )


async def test_abandoned_claim_recovers_but_expired_key_is_not_resent(
    db, pool, clock, email_settings
):
    await queue_sample(db, email_settings)
    # Simulate a process stopping after committing its first send claim.
    await db.execute(
        "UPDATE email_outbox SET attempts=1,first_attempt_at=$1,next_attempt_at=$2",
        NOW,
        NOW + timedelta(seconds=30),
    )
    calls = []

    def provider(request):
        calls.append(request)
        return httpx.Response(503)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(provider)
    ) as client:
        assert not await dispatch_next_email(pool, client, "test", clock=clock)
        clock.now += timedelta(seconds=30)
        assert await dispatch_next_email(pool, client, "test", clock=clock)
        clock.now = NOW + RETRY_WINDOW
        assert await dispatch_next_email(pool, client, "test", clock=clock)
    assert len(calls) == 1
    row = await db.fetchrow(
        "SELECT next_attempt_at,last_error FROM email_outbox"
    )
    assert tuple(row) == (None, "retry_window_expired")


async def test_failed_outbox_write_rolls_back_decision(
    email_api, db, auth, admin, borrower
):
    created = await email_api.post(
        "/api/reservations",
        headers=auth.headers(borrower),
        json=booking_payload(),
    )
    assert created.status_code == 201
    await db.execute("REVOKE INSERT ON email_outbox FROM ntou_backend")
    response = await email_api.patch(
        f"/api/reservations/{created.json()['id']}/status",
        headers=auth.headers(admin),
        json={"status": "approved"},
    )
    assert response.status_code >= 500
    assert await db.fetchval("SELECT status FROM reservations") == "pending"
    assert await db.fetchval("SELECT count(*) FROM email_outbox") == 0
    assert (
        await db.fetchval(
            "SELECT count(*) FROM audit_logs WHERE action='reservation_status_changed'"
        )
        == 0
    )


async def test_migration_preserves_jobs_and_disabled_email_skips_queue(
    db, pool, email_settings
):
    migration = ROOT / "supabase/migrations/20261217000000_email_outbox.sql"
    await db.execute("DROP TABLE public.email_outbox")
    await db.execute(migration.read_text(encoding="utf-8"))
    async with pool.acquire() as conn:
        await queue_sample(conn, email_settings)
    await db.execute(migration.read_text(encoding="utf-8"))
    await queue_sample(db, email_settings)
    assert await pool.fetchval("SELECT count(*) FROM email_outbox") == 1
    await db.execute("TRUNCATE email_outbox")
    email_settings.resend_api_key = ""
    await queue_sample(db, email_settings)
    assert await db.fetchval("SELECT count(*) FROM email_outbox") == 0


async def outbox(db, key):
    payload = await db.fetchval(
        "SELECT payload FROM email_outbox WHERE event_key=$1", key
    )
    return json.loads(payload) if payload else None


async def test_admin_cancel_emails_the_borrower_with_the_reason(
    email_api, db, auth, borrower, admin
):
    booked = []
    for start, end in (("10:00", "11:00"), ("13:00", "14:00")):
        response = await email_api.post(
            "/api/reservations",
            headers=auth.headers(borrower),
            json=booking_payload(
                start=f"2026-10-13T{start}:00+08:00",
                end=f"2026-10-13T{end}:00+08:00",
            ),
        )
        assert response.status_code == 201, response.text
        booked.append(response.json())
    by_admin, by_self = booked
    approved = await email_api.patch(
        f"/api/reservations/{by_admin['id']}/status",
        headers=auth.headers(admin),
        json={"status": "approved"},
    )
    assert approved.status_code == 200, approved.text
    cancelled = await email_api.patch(
        f"/api/reservations/{by_admin['id']}/status",
        headers=auth.headers(admin),
        json={"status": "cancelled", "reason": "教室臨時維修"},
    )
    assert cancelled.status_code == 200, cancelled.text
    mail = await outbox(db, f"reservation-decision/{by_admin['id']}/cancelled")
    assert mail["to"] == [borrower["email"]]
    assert "已取消" in mail["subject"]
    assert "原因：教室臨時維修" in mail["text"]
    assert by_admin["room_name"] in mail["text"]

    # The borrower's own cancel sends nothing.
    own = await email_api.patch(
        f"/api/reservations/{by_self['id']}/status",
        headers=auth.headers(borrower),
        json={"status": "cancelled"},
    )
    assert own.status_code == 200, own.text
    assert (
        await outbox(db, f"reservation-decision/{by_self['id']}/cancelled")
        is None
    )


async def test_room_closure_cancel_emails_the_borrower(
    email_api, db, auth, borrower, admin
):
    response = await email_api.post(
        "/api/reservations",
        headers=auth.headers(borrower),
        json=booking_payload(),
    )
    assert response.status_code == 201, response.text
    booking = response.json()
    closure = await email_api.post(
        "/api/admin/room-closures",
        headers=auth.headers(admin),
        json={
            "id": str(uuid4()),
            "room_ids": [str(ROOM_ID)],
            "starts_at": "2026-10-13T09:00:00+08:00",
            "ends_at": "2026-10-13T17:00:00+08:00",
            "reason": "颱風停借",
            "cancel_ids": [booking["id"]],
        },
    )
    assert closure.status_code == 201, closure.text
    mail = await outbox(db, f"reservation-decision/{booking['id']}/cancelled")
    assert mail["to"] == [borrower["email"]]
    assert "原因：颱風停借" in mail["text"]


async def test_restoring_an_account_emails_once_per_restore(
    email_api, db, auth, borrower, admin
):
    headers = auth.headers(admin)
    for suspended in (True, False, False):
        response = await email_api.patch(
            f"/api/admin/users/{borrower['id']}",
            headers=headers,
            json={"suspended": suspended},
        )
        assert response.status_code == 200, response.text
    rows = await db.fetch(
        "SELECT payload FROM email_outbox"
        " WHERE event_key LIKE 'account-restored/%'"
    )
    # Restoring an account that is not suspended sends nothing.
    assert len(rows) == 1
    mail = json.loads(rows[0]["payload"])
    assert mail["to"] == [borrower["email"]]
    assert "已恢復" in mail["subject"]
