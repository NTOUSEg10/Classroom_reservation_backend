import asyncio
from datetime import timedelta
from uuid import UUID, uuid4

from notification_worker.overdue import (
    BORROWER_TITLE,
    REMINDER_TITLE,
    notify_overdue_returns,
)
from tests.harness import NOW, ROOM_ID, add_profile


async def test_admins_and_borrower_get_one_reminder_at_thirty_minutes(
    db, pool, auth, borrower, admin
):
    second_admin = await add_profile(db, auth, index=1002, role="admin")
    borrower_id = UUID(borrower["id"])
    admin_id = UUID(admin["id"])

    async def insert_reservation(status, ends_at):
        starts_at = ends_at - timedelta(hours=1)
        handed_at = starts_at if status != "approved" else None
        returned_at = ends_at if status == "completed" else None
        return await db.fetchval(
            """INSERT INTO reservations
               (user_id,room_id,starts_at,ends_at,purpose,attendees,mode,
                status,key_handed_at,key_handed_by,key_returned_at,
                key_returned_by,request_id)
               VALUES($1,$2,$3,$4,'歸還測試',1,'scheduled',$5,$6,$7,$8,$9,$10)
               RETURNING id""",
            borrower_id,
            ROOM_ID,
            starts_at,
            ends_at,
            status,
            handed_at,
            admin_id if handed_at else None,
            returned_at,
            admin_id if returned_at else None,
            uuid4(),
        )

    ends_at = NOW - timedelta(minutes=30)
    open_loan = await insert_reservation("checked_out", ends_at)
    await insert_reservation("completed", ends_at - timedelta(hours=2))
    await insert_reservation("approved", ends_at - timedelta(hours=4))

    await notify_overdue_returns(pool, NOW - timedelta(microseconds=1))
    assert await db.fetchval("SELECT count(*) FROM notifications") == 0

    await asyncio.gather(
        notify_overdue_returns(pool, NOW), notify_overdue_returns(pool, NOW)
    )
    await notify_overdue_returns(pool, NOW + timedelta(minutes=1))
    notes = await db.fetch(
        "SELECT user_id,reservation_id,title,created_at FROM notifications"
    )
    assert len(notes) == 3
    assert {(row["user_id"], row["title"]) for row in notes} == {
        (admin_id, REMINDER_TITLE),
        (UUID(second_admin["id"]), REMINDER_TITLE),
        (borrower_id, BORROWER_TITLE),
    }
    assert {row["reservation_id"] for row in notes} == {open_loan}
    assert {row["created_at"] for row in notes} == {NOW}
    assert await db.fetchval("SELECT count(*) FROM violations") == 0
    assert not await db.fetchval(
        "SELECT suspended FROM profiles WHERE id=$1", borrower_id
    )
