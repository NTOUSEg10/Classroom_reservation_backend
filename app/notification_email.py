import json
from dataclasses import dataclass, replace
from datetime import datetime
from html import escape
from uuid import UUID

import asyncpg

from .config import Settings
from .rules import TAIPEI


# The site's own colours (DESIGN.md: 深海大藍＋金沙), written out: mail
# clients ignore CSS variables and <style> blocks, so every style is inline.
BOARD = "#1f3460"
GOLD = "#d9a441"
SAND = "#f3eee4"
INK = "#141414"
SOFT = "#3a3a3a"
MUTED = "#5f5f5f"
LINE = "#dadad6"
# Status chips, as the site's lamps: (background, text).
TONES = {
    "ok": ("#ddf2e5", "#157a45"),  # approved, restored
    "busy": ("#fbe0dd", "#b42318"),  # rejected, cancelled, suspended
    "wait": ("#fde6d3", "#b54708"),  # a warning: violation points
    "off": ("#ececea", MUTED),  # done by the system, not an admin
}
FONT = "'Microsoft JhengHei','PingFang TC','Noto Sans TC',Arial,sans-serif"
FOOTER = "此信由系統自動寄出，請勿直接回覆。"
WEEKDAYS = "一二三四五六日"


@dataclass(frozen=True)
class Card:
    """One notification email: what it says, drawn the same way for all."""

    tone: str
    chip: str
    title: str
    lead: str
    action: str
    path: str
    rows: tuple[tuple[str, str], ...] = ()


def slot_text(starts_at: datetime, ends_at: datetime) -> str:
    """2026/10/13 10:00–12:00（週二）, in Taipei time."""
    start = starts_at.astimezone(TAIPEI)
    end = ends_at.astimezone(TAIPEI)
    day = f"（週{WEEKDAYS[start.weekday()]}）"
    if start.date() == end.date():
        return f"{start:%Y/%m/%d %H:%M}–{end:%H:%M}{day}"
    return f"{start:%Y/%m/%d %H:%M} 至 {end:%Y/%m/%d %H:%M}"


def render_text(card: Card, url: str) -> str:
    lines = [card.title, card.lead, ""]
    lines += [f"{label}：{value}" for label, value in card.rows]
    lines += [
        f"{card.action}：{url}",
        "",
        FOOTER,
        "時間皆為台灣時間（UTC+8）。",
    ]
    return "\n".join(lines)


def render_html(card: Card, url: str, preheader: str) -> str:
    """Tables and inline styles only, so Gmail and Outlook draw it as on
    the site. Every value is escaped: rooms and reasons are typed by people."""
    chip_bg, chip_fg = TONES[card.tone]
    cell = f"padding:10px 0;border-top:1px solid {LINE};"
    rows = "".join(
        f'<tr><td style="{cell}width:84px;color:{MUTED};font-size:14px;'
        f'vertical-align:top">{escape(label)}</td>'
        f'<td style="{cell}color:{INK};font-size:15px;font-weight:700">'
        f"{escape(value)}</td></tr>"
        for label, value in card.rows
    )
    details = (
        '<tr><td style="padding:12px 28px 4px">'
        '<table role="presentation" width="100%" cellpadding="0" '
        f'cellspacing="0">{rows}<tr><td colspan="2" style="border-top:1px '
        f'solid {LINE};font-size:0;line-height:0">&nbsp;</td></tr></table>'
        "</td></tr>"
        if card.rows
        else ""
    )
    return (
        '<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{escape(card.title)}</title></head>"
        f'<body style="margin:0;padding:0;background:{SAND}">'
        # Shown beside the subject in the inbox, hidden in the mail.
        '<div style="display:none;max-height:0;overflow:hidden;opacity:0">'
        f"{escape(preheader)}</div>"
        f'<table role="presentation" width="100%" cellpadding="0" '
        f'cellspacing="0" style="background:{SAND};font-family:{FONT}">'
        '<tr><td align="center" style="padding:24px 12px">'
        '<table role="presentation" width="100%" cellpadding="0" '
        f'cellspacing="0" style="max-width:600px;background:#ffffff;'
        f'border:2px solid {BOARD}">'
        f'<tr><td style="background:{BOARD};padding:18px 28px;color:#ffffff;'
        'font-size:20px;font-weight:700;line-height:1.3">海大教室借用</td></tr>'
        f'<tr><td style="background:{GOLD};height:4px;line-height:4px;'
        'font-size:0">&nbsp;</td></tr>'
        '<tr><td style="padding:28px 28px 8px">'
        f'<span style="display:inline-block;padding:2px 10px;'
        f"background:{chip_bg};color:{chip_fg};font-size:13px;"
        f'font-weight:700">{escape(card.chip)}</span>'
        f'<h1 style="margin:12px 0 8px;color:{INK};font-size:24px;'
        f'line-height:1.35">{escape(card.title)}</h1>'
        f'<p style="margin:0;color:{SOFT};font-size:15px;line-height:1.7">'
        f"{escape(card.lead)}</p></td></tr>"
        f"{details}"
        '<tr><td style="padding:20px 28px 28px">'
        '<table role="presentation" cellpadding="0" cellspacing="0"><tr>'
        f'<td style="background:{GOLD};border-bottom:4px solid {BOARD}">'
        f'<a href="{escape(url)}" style="display:inline-block;'
        "padding:12px 24px;color:#111111;font-size:15px;font-weight:700;"
        f'text-decoration:none">{escape(card.action)}</a>'
        "</td></tr></table></td></tr>"
        f'<tr><td style="padding:16px 28px;background:{SAND};'
        f"border-top:1px solid {LINE};color:{MUTED};font-size:12px;"
        f'line-height:1.6">{FOOTER}<br>時間皆為台灣時間（UTC+8）。</td></tr>'
        "</table></td></tr></table></body></html>"
    )


async def queue_card_email(
    conn: asyncpg.Connection,
    settings: Settings,
    now: datetime,
    *,
    recipient: str,
    event_key: str,
    subject: str,
    card: Card,
    preheader: str | None = None,
) -> None:
    """Queue a notification in our design, with the same words as plain
    text for clients that do not show HTML."""
    url = settings.frontend_origin.rstrip("/") + card.path
    await queue_notification_email(
        conn,
        settings,
        now,
        recipient=recipient,
        event_key=event_key,
        subject=subject,
        message=render_text(card, url),
        html=render_html(card, url, preheader or card.title),
    )


DECISIONS = {
    "approved": Card(
        tone="ok",
        chip="已核准",
        title="您的借用申請已核准",
        lead="借用開始前 15 分鐘起可以領取鑰匙，請準時到場。",
        action="查看借用紀錄",
        path="/reservations",
    ),
    "rejected": Card(
        tone="busy",
        chip="未通過",
        title="您的借用申請未通過",
        lead="如果還需要教室，可以換個時段重新申請。",
        action="查看借用紀錄",
        path="/reservations",
    ),
    "cancelled": Card(
        tone="busy",
        chip="已取消",
        title="您的借用已被取消",
        lead="管理員取消了這筆借用。造成不便，敬請見諒。",
        action="查看借用紀錄",
        path="/reservations",
    ),
}
SUBJECTS = {"approved": "申請已核准", "rejected": "申請已拒絕"}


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
    (by an admin or a room closure), with the reason when one is given."""
    base = DECISIONS[status]
    slot = slot_text(starts_at, ends_at)
    rows = (("教室", room_name), ("時段", slot))
    if reason and status != "approved":
        rows += (("原因", reason),)
    card = replace(base, rows=rows)
    await queue_card_email(
        conn,
        settings,
        now,
        recipient=recipient,
        event_key=f"reservation-decision/{reservation_id}/{status}",
        subject=f"海大教室借用｜{SUBJECTS.get(status, '借用已取消')}",
        card=card,
        preheader=f"{room_name}・{slot}：{base.chip}",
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
    html: str | None = None,
) -> None:
    """message is the plain text; html, when given, is what most clients
    show, with message kept as its fallback."""
    if not (settings.resend_api_key and settings.resend_from_email):
        return
    text = message if html else message + "\n\n" + FOOTER
    payload = {
        "from": settings.resend_from_email,
        "to": [recipient],
        "subject": subject,
        "text": text,
    }
    if html:
        payload["html"] = html
    await conn.execute(
        """INSERT INTO email_outbox(event_key,payload,created_at,next_attempt_at)
           VALUES ($1,$2::jsonb,$3,$3) ON CONFLICT (event_key) DO NOTHING""",
        event_key,
        json.dumps(payload),
        now,
    )
