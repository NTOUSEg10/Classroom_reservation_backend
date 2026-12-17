import asyncio
import logging
from datetime import datetime, timedelta

import asyncpg

from app.database import transaction


logger = logging.getLogger(__name__)
RETURN_GRACE_PERIOD = timedelta(minutes=30)
REMINDER_TITLE = "鑰匙逾期未歸還"


async def notify_overdue_returns(pool: asyncpg.Pool, now: datetime) -> None:
    async with transaction(pool) as conn:
        # Serialize scans across API replicas. The next SQL statement then
        # sees notifications committed by the previous scanner.
        if not await conn.fetchval(
            "SELECT pg_try_advisory_xact_lock(hashtextextended($1, 0))",
            "ntou:overdue-key-returns",
        ):
            return
        await conn.execute(
            """WITH overdue AS (
                SELECT r.id,r.room_id FROM reservations r
                WHERE r.status='checked_out' AND r.key_returned_at IS NULL
                  AND r.ends_at <= $1
                  AND EXISTS (SELECT 1 FROM profiles WHERE role='admin')
                  AND NOT EXISTS (
                      SELECT 1 FROM notifications n
                      WHERE n.reservation_id=r.id AND n.title=$2
                  )
                ORDER BY r.ends_at,r.id
                LIMIT 100 FOR UPDATE OF r SKIP LOCKED
            )
            INSERT INTO notifications
                (user_id,reservation_id,title,body,created_at,next_attempt_at)
            SELECT admin.id,overdue.id,$2,
                   room.name || '的鑰匙在借用結束 30 分鐘後仍未歸還。'
                   || '請至管理台確認，並視情況手動記點。紀錄編號：'
                   || overdue.id::text,
                   $3,$3
            FROM overdue
            JOIN rooms room ON room.id=overdue.room_id
            CROSS JOIN profiles admin
            WHERE admin.role='admin'""",
            now - RETURN_GRACE_PERIOD,
            REMINDER_TITLE,
            now,
        )


async def run_overdue_reminders(pool, *, clock):
    while True:
        try:
            await notify_overdue_returns(pool, clock())
        except (asyncpg.PostgresError, OSError, TimeoutError):
            logger.exception("overdue_return_reminders_unavailable")
        await asyncio.sleep(10)
