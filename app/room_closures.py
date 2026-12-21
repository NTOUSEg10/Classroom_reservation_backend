from datetime import date, datetime
from typing import Literal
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
    # How the rooms were chosen; left out by older clients.
    scope: Literal["all", "building", "rooms"] | None = None
    scope_building: str | None = Field(None, min_length=1, max_length=120)

    @model_validator(mode="after")
    def building_with_its_scope(self):
        if (self.scope == "building") != (self.scope_building is not None):
            raise ValueError("指定系館時須填系館，其他範圍不填")
        return self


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
                  c.scope,c.scope_building,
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
    return closure_batches(rows)


# Columns closure_batches groups: one row per room of a batch.
BATCH_COLUMNS = """c.id,c.starts_at,c.ends_at,c.reason,c.created_at,c.cancelled_count,
                  c.scope,c.scope_building,
                  m.room_id,m.released_at,r.name,r.code,r.building,r.active"""


def add_year(day: date) -> date:
    """The same day a year on; 29 February becomes 28 February."""
    try:
        return day.replace(year=day.year + 1)
    except ValueError:
        return day.replace(year=day.year + 1, day=28)


async def closure_search(
    conn, start: datetime, end: datetime, limit: int, offset: int
):
    """Batches whose period overlaps [start, end), latest start first."""
    total = await conn.fetchval(
        "SELECT count(*) FROM room_closures WHERE starts_at<$2 AND ends_at>$1",
        start,
        end,
    )
    rows = await conn.fetch(
        f"""WITH page AS (
             SELECT id,starts_at FROM room_closures
             WHERE starts_at<$2 AND ends_at>$1
             ORDER BY starts_at DESC,id LIMIT $3 OFFSET $4
           )
           SELECT {BATCH_COLUMNS}
           FROM page JOIN room_closures c ON c.id=page.id
           JOIN room_closure_rooms m ON m.closure_id=c.id
           JOIN rooms r ON r.id=m.room_id
           ORDER BY page.starts_at DESC,c.id,r.building,r.code""",
        start,
        end,
        limit,
        offset,
    )
    return closure_batches(rows), total


def closure_batches(rows):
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
                "scope": row["scope"],
                "scope_building": row["scope_building"],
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
