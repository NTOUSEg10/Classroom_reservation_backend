from datetime import datetime
from uuid import UUID

from fastapi import HTTPException
from pydantic import AwareDatetime, Field, model_validator

from .models import Input


# Booking and key handover take a shared lock before their row locks.
ROOM_CLOSURE_LOCK = 4_181_036


class ClosureWindow(Input):
    room_ids: set[UUID] = Field(min_length=1)
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    reason: str = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def valid_period(self):
        if self.starts_at >= self.ends_at:
            raise ValueError("結束時間須晚於開始時間")
        return self


class ClosureCreate(ClosureWindow):
    id: UUID
    cancel_ids: set[UUID] = Field(default_factory=set)


class ClosureRelease(Input):
    room_ids: set[UUID] = Field(min_length=1)


async def closure_rooms(
    conn, data: ClosureWindow, now: datetime, *, lock_rooms: bool = False
):
    if data.ends_at <= now:
        raise HTTPException(422, "停借結束時間須晚於目前時間")
    lock = " FOR SHARE" if lock_rooms else ""
    rooms = await conn.fetch(
        """SELECT id,name,code,building,active FROM rooms
           WHERE id=ANY($1::uuid[]) ORDER BY building,code"""
        + lock,
        sorted(data.room_ids),
    )
    if len(rooms) != len(data.room_ids):
        raise HTTPException(404, "部分教室已不存在，請重新選擇")
    if any(not room["active"] for room in rooms):
        raise HTTPException(409, "部分教室已手動停借，請重新選擇")
    return [dict(room) for room in rooms]


async def closure_impact(conn, data: ClosureWindow, now: datetime):
    rows = await conn.fetch(
        """SELECT r.id,r.status,r.starts_at,r.ends_at,r.purpose,
                  rooms.name AS room_name,p.name AS user_name,
                  (r.status IN ('pending','approved') AND r.starts_at>$4) AS can_cancel
           FROM reservations r
           JOIN rooms ON rooms.id=r.room_id JOIN profiles p ON p.id=r.user_id
           WHERE r.room_id=ANY($1::uuid[]) AND r.starts_at<$3 AND r.ends_at>$2
             AND ((r.status IN ('pending','approved') AND r.ends_at>$4)
               OR (r.status='checked_out' AND r.key_returned_at IS NULL))
           ORDER BY r.starts_at,r.id""",
        sorted(data.room_ids),
        data.starts_at,
        data.ends_at,
        now,
    )
    return [dict(row) for row in rows]


async def closure_history(conn, now: datetime):
    rows = await conn.fetch(
        """WITH recent AS (
             SELECT id FROM room_closures ORDER BY created_at DESC,id LIMIT 20
           )
           SELECT c.id,c.starts_at,c.ends_at,c.reason,c.created_at,c.cancelled_count,
                  m.room_id,m.released_at,r.name,r.code,r.building,r.active
           FROM room_closures c JOIN room_closure_rooms m ON m.closure_id=c.id
           JOIN rooms r ON r.id=m.room_id
           WHERE c.id IN (SELECT id FROM recent)
             OR (c.ends_at>$1 AND EXISTS(
               SELECT 1 FROM room_closure_rooms pending
               WHERE pending.closure_id=c.id AND pending.released_at IS NULL))
           ORDER BY c.created_at DESC,c.id,r.building,r.code""",
        now,
    )
    batches = {}
    for row in rows:
        batch = batches.setdefault(
            row["id"],
            {
                "id": row["id"],
                "starts_at": row["starts_at"],
                "ends_at": row["ends_at"],
                "reason": row["reason"],
                "created_at": row["created_at"],
                "cancelled_count": row["cancelled_count"],
                "rooms": [],
            },
        )
        batch["rooms"].append(
            {
                "id": row["room_id"],
                "name": row["name"],
                "code": row["code"],
                "building": row["building"],
                "active": row["active"],
                "released_at": row["released_at"],
            }
        )
    return list(batches.values())


async def ensure_room_open(
    conn, room_id: UUID, starts: datetime, ends: datetime
):
    reason = await conn.fetchval(
        """SELECT reason FROM room_closure_blocks($1,$2,$3)
           ORDER BY starts_at,id LIMIT 1""",
        room_id,
        starts,
        ends,
    )
    if reason:
        raise HTTPException(409, f"此時段教室暫停借用。原因：{reason}")
