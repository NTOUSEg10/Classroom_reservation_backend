import asyncio
import json
import logging
from datetime import timedelta

import asyncpg
import httpx


logger = logging.getLogger(__name__)
# Leave margin before Resend's 24-hour idempotency key expires.
RETRY_WINDOW = timedelta(hours=23, minutes=59)


async def dispatch_next_email(pool, client, api_key, *, clock) -> bool:
    now = clock()
    # Claim one job for 30 seconds. A crashed sender leaves a recoverable job.
    row = await pool.fetchrow(
        """WITH ready AS (
               SELECT event_key FROM public.email_outbox
               WHERE next_attempt_at <= $1
               ORDER BY next_attempt_at,event_key LIMIT 1 FOR UPDATE SKIP LOCKED
           ) UPDATE public.email_outbox e SET
               attempts=e.attempts+1,
               first_attempt_at=COALESCE(e.first_attempt_at,$1),
               next_attempt_at=$1::timestamptz + interval '30 seconds'
           FROM ready WHERE e.event_key=ready.event_key
           RETURNING e.event_key,e.payload,e.first_attempt_at,e.attempts""",
        now,
    )
    if not row:
        return False

    deadline = row["first_attempt_at"] + RETRY_WINDOW
    retry_at = accepted_at = None
    error = None
    if now >= deadline:
        error = "retry_window_expired"
    else:
        try:
            async with asyncio.timeout(8):
                response = await client.post(
                    "https://api.resend.com/emails",
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Idempotency-Key": row["event_key"],
                    },
                    json=json.loads(row["payload"]),
                    timeout=5.0,
                )
            try:
                body = response.json()
            except ValueError:
                body = None
            body = body if isinstance(body, dict) else {}
            if (
                response.is_success
                and isinstance(body.get("id"), str)
                and body["id"]
            ):
                accepted_at = clock()
            else:
                status = response.status_code
                error = (
                    "invalid_ack" if response.is_success else f"http_{status}"
                )
                retryable = (
                    response.is_success
                    or status in (408, 429)
                    or status >= 500
                    or (
                        status == 409
                        and body.get("name") == "concurrent_idempotent_requests"
                    )
                )
                if retryable:
                    retry_at = next_retry(clock(), row["attempts"], response)
        except (httpx.RequestError, TimeoutError) as exc:
            error = type(exc).__name__
            retry_at = next_retry(clock(), row["attempts"])

    # A stale sender must not overwrite the result of a newer claim.
    await pool.execute(
        """UPDATE public.email_outbox
           SET next_attempt_at=$3,accepted_at=$4,last_error=$5
           WHERE event_key=$1 AND attempts=$2""",
        row["event_key"],
        row["attempts"],
        min(retry_at, deadline) if retry_at else None,
        accepted_at,
        error,
    )
    if error:
        logger.warning(
            "notification_email_failed error=%s attempts=%s retry=%s",
            error,
            row["attempts"],
            retry_at is not None,
        )
    return True


def next_retry(now, attempts, response=None):
    delay = min(3600, 30 * 2 ** min(attempts - 1, 7))
    if response is not None:
        # Resend supplies Retry-After as a number of seconds.
        retry_after = response.headers.get("Retry-After", "")
        if (
            retry_after.isascii()
            and retry_after.isdigit()
            and len(retry_after) <= 9
        ):
            delay = max(delay, min(int(retry_after), 86400))
    return now + timedelta(seconds=delay)


async def run_email_worker(pool, api_key, *, clock):
    async with httpx.AsyncClient(follow_redirects=False) as client:
        while True:
            try:
                await dispatch_next_email(pool, client, api_key, clock=clock)
            except (asyncpg.PostgresError, OSError, TimeoutError):
                logger.exception("email_worker_unavailable")
            await asyncio.sleep(1)
