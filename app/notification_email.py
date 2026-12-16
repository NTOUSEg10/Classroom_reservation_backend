import logging
from datetime import datetime
from uuid import UUID

import httpx

from .config import Settings
from .rules import TAIPEI


logger = logging.getLogger(__name__)


async def send_reservation_decision(
    client: httpx.AsyncClient,
    settings: Settings,
    *,
    reservation_id: UUID,
    recipient: str,
    room_name: str,
    starts_at: datetime,
    ends_at: datetime,
    status: str,
) -> None:
    decision = {"approved": "已核准", "rejected": "已拒絕"}[status]
    start = starts_at.astimezone(TAIPEI).strftime("%Y/%m/%d %H:%M")
    end = ends_at.astimezone(TAIPEI).strftime("%Y/%m/%d %H:%M")
    details_url = settings.frontend_origin.rstrip("/") + "/reservations"
    await send_notification_email(
        client,
        settings,
        recipient=recipient,
        event_key=f"reservation-decision/{reservation_id}/{status}",
        subject=f"海大教室借用｜申請{decision}",
        message=(
            f"教室：{room_name}\n"
            f"借用時段：{start} 至 {end}（台灣時間）\n"
            f"審核結果：{decision}\n"
            f"查看借用紀錄：{details_url}"
        ),
    )


async def send_notification_email(
    client: httpx.AsyncClient,
    settings: Settings,
    *,
    recipient: str,
    event_key: str,
    subject: str,
    message: str,
) -> None:
    if not (settings.resend_api_key and settings.resend_from_email):
        return
    try:
        response = await client.post(
            "https://api.resend.com/emails",
            headers={
                "Authorization": f"Bearer {settings.resend_api_key}",
                "Idempotency-Key": event_key,
            },
            json={
                "from": settings.resend_from_email,
                "to": [recipient],
                "subject": subject,
                "text": message + "\n\n此信由系統自動寄出，請勿直接回覆。",
            },
            timeout=5.0,
        )
        response.raise_for_status()
    except httpx.HTTPStatusError as error:
        logger.warning(
            "notification_email_rejected status=%s",
            error.response.status_code,
        )
    except httpx.RequestError:
        logger.warning("notification_email_request_failed")
