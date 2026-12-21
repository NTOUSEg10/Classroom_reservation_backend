import asyncio
import logging
from datetime import datetime

import asyncpg

from app.database import notify, transaction
from app.notification_email import Card, queue_card_email, slot_text
from app.rules import IMMEDIATE_REVIEW_WINDOW


logger = logging.getLogger(__name__)
EXPIRED_REASON = "逾期未審核，系統自動取消"
# Pending past this point can no longer be approved, so it is cancelled:
# a scheduled request once it starts; an immediate one (asked for minutes
# ahead, often already started) 15 minutes after it starts (review_deadline).
WINDOW_SECONDS = int(IMMEDIATE_REVIEW_WINDOW.total_seconds())
EXPIRED = (
    "r.status='pending' AND ((r.mode='scheduled' AND r.starts_at<=$1)"
    " OR (r.mode='immediate'"
    f" AND r.starts_at+make_interval(secs=>{WINDOW_SECONDS})<=$1)"
    " OR r.ends_at<=$1)"
)


async def cancel_expired_requests(pool: asyncpg.Pool, settings, now: datetime):
    """Cancel requests no admin reviewed in time and tell their owners.
    Returns the ids cancelled."""
    async with transaction(pool) as conn:
        # One scanner at a time across API replicas.
        if not await conn.fetchval(
            "SELECT pg_try_advisory_xact_lock(hashtextextended($1, 0))",
            "ntou:expired-requests",
        ):
            return []
        rows = await conn.fetch(
            f"""SELECT r.id,r.user_id,r.starts_at,r.ends_at,
                   room.name AS room_name,p.email
                FROM reservations r
                JOIN rooms room ON room.id=r.room_id
                JOIN profiles p ON p.id=r.user_id
                WHERE {EXPIRED}
                ORDER BY r.starts_at,r.id
                LIMIT 100 FOR UPDATE OF r SKIP LOCKED""",
            now,
        )
        for row in rows:
            await conn.execute(
                """UPDATE reservations SET status='cancelled',updated_at=$2,
                   decision_reason=$3 WHERE id=$1""",
                row["id"],
                now,
                EXPIRED_REASON,
            )
            await notify(
                conn,
                row["user_id"],
                "借用狀態更新",
                f"{row['room_name']}：已取消。原因：{EXPIRED_REASON}",
                now,
                row["id"],
            )
            slot = slot_text(row["starts_at"], row["ends_at"])
            await queue_card_email(
                conn,
                settings,
                now,
                recipient=row["email"],
                event_key=f"reservation-expired/{row['id']}",
                subject="海大教室借用｜申請已取消",
                card=Card(
                    tone="off",
                    chip="已自動取消",
                    title="申請逾期未審核，已自動取消",
                    lead="管理員沒能在時限內審核這筆申請，系統已自動取消。"
                    "如果還需要教室，請重新申請。",
                    action="重新查詢教室",
                    path="/",
                    rows=(("教室", row["room_name"]), ("時段", slot)),
                ),
                preheader=f"{row['room_name']}・{slot}：已自動取消",
            )
        return [row["id"] for row in rows]


async def run_expiry(pool, settings, *, clock):
    while True:
        try:
            await cancel_expired_requests(pool, settings, clock())
        except (asyncpg.PostgresError, OSError, TimeoutError):
            logger.exception("expired_request_cancel_unavailable")
        await asyncio.sleep(30)
