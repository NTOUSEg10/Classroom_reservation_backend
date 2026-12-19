import json
from datetime import datetime
from uuid import UUID

import asyncpg

from .config import Settings
from .rules import TAIPEI


async def queue_reservation_decision(
    conn: asyncpg.Connection,
    settings: Settings,
    now: datetime,
    *,
    reservation_id: UUID,
    recipient: str,
    room_name: str,
    starts_at: datetime,
    ends_at: datetime,
    status: str,
    reason: str | None = None,
) -> None:
    """An admin's decision on a booking: approved, rejected or cancelled
    (by an admin or a room closure). The reason is given for a cancel."""
    decision = {
        "approved": "已核准",
        "rejected": "已拒絕",
        "cancelled": "已取消",
    }[status]
    start = starts_at.astimezone(TAIPEI).strftime("%Y/%m/%d %H:%M")
    end = ends_at.astimezone(TAIPEI).strftime("%Y/%m/%d %H:%M")
    details_url = settings.frontend_origin.rstrip("/") + "/reservations"
    await queue_notification_email(
        conn,
        settings,
        now,
        recipient=recipient,
        event_key=f"reservation-decision/{reservation_id}/{status}",
        subject=f"海大教室借用｜申請{decision}",
        message=(
            f"教室：{room_name}\n"
            f"借用時段：{start} 至 {end}（台灣時間）\n"
            f"{'處理結果' if status == 'cancelled' else '審核結果'}：{decision}\n"
            + (f"原因：{reason}\n" if status == "cancelled" and reason else "")
            + f"查看借用紀錄：{details_url}"
        ),
    )


async def queue_notification_email(
    conn: asyncpg.Connection,
    settings: Settings,
    now: datetime,
    *,
    recipient: str,
    event_key: str,
    subject: str,
    message: str,
) -> None:
    if not (settings.resend_api_key and settings.resend_from_email):
        return
    payload = {
        "from": settings.resend_from_email,
        "to": [recipient],
        "subject": subject,
        "text": message + "\n\n此信由系統自動寄出，請勿直接回覆。",
    }
    await conn.execute(
        """INSERT INTO email_outbox(event_key,payload,created_at,next_attempt_at)
           VALUES ($1,$2::jsonb,$3,$3) ON CONFLICT (event_key) DO NOTHING""",
        event_key,
        json.dumps(payload),
        now,
    )
