"""Notification mails in the site's design: HTML with a plain-text twin."""

from datetime import datetime

from app.notification_email import (
    BOARD,
    GOLD,
    Card,
    render_html,
    render_text,
    slot_text,
)
from app.rules import TAIPEI


CARD = Card(
    tone="busy",
    chip="已取消",
    title="您的借用已被取消",
    lead="管理員取消了這筆借用。",
    action="查看借用紀錄",
    path="/reservations",
    rows=(("教室", "INS203"), ("原因", '<b onclick="x()">颱風</b> & 停借')),
)
URL = "https://rooms.example/reservations?a=1&b=2"


def at(hour, day=13):
    return datetime(2026, 10, day, hour, tzinfo=TAIPEI)


def test_slot_reads_as_one_day_with_its_weekday():
    assert slot_text(at(10), at(12)) == "2026/10/13 10:00–12:00（週二）"
    assert (
        slot_text(at(23, 12), at(1)) == "2026/10/12 23:00 至 2026/10/13 01:00"
    )


def test_html_uses_the_site_design_and_escapes_what_people_typed():
    html = render_html(CARD, URL, "INS203：已取消")
    assert "海大教室借用" in html and BOARD in html and GOLD in html
    assert "#fbe0dd" in html  # the red chip of a cancel
    assert "<b onclick" not in html
    assert "&lt;b onclick=&quot;x()&quot;&gt;颱風&lt;/b&gt; &amp; 停借" in html
    assert 'href="https://rooms.example/reservations?a=1&amp;b=2"' in html
    # The preheader is in the mail but hidden.
    assert "display:none" in html and "INS203：已取消" in html


def test_text_twin_says_the_same():
    text = render_text(CARD, URL)
    assert text.startswith("您的借用已被取消\n管理員取消了這筆借用。")
    assert '原因：<b onclick="x()">颱風</b> & 停借' in text
    assert f"查看借用紀錄：{URL}" in text
    assert "請勿直接回覆" in text
