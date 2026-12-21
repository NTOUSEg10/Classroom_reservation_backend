from datetime import date, datetime

from fastapi import HTTPException
from pydantic import BaseModel, Field, model_validator

from .course_source import PERIODS, CourseSnapshot
from .database import audit


SYNC_LOCK = 4_181_034
PUBLICATION_LOCK = 4_181_035


class CourseScheduleSync(BaseModel):
    term: str = Field(pattern=r"^[0-9]{3}[12]$")
    first_day: date
    last_day: date
    excluded_dates: list[date] = Field(default_factory=list, max_length=90)

    @model_validator(mode="after")
    def validate_teaching_dates(self):
        academic_year = int(self.term[:3]) + 1911
        teaching_year = academic_year + (self.term[-1] == "2")
        if not (
            0 <= (self.last_day - self.first_day).days <= 184
            and self.first_day.year == teaching_year
            and self.last_day.year in {teaching_year, teaching_year + 1}
        ):
            raise ValueError("上課起迄日期須對應學期，且不超過 185 天")
        if any(
            not self.first_day <= d <= self.last_day
            for d in self.excluded_dates
        ):
            raise ValueError("停課日期須在上課起迄日期內")
        return self


async def publish_courses(
    conn,
    data: CourseScheduleSync,
    snapshot: CourseSnapshot,
    actor_id,
    now: datetime,
):
    async with conn.transaction():
        await conn.execute("SET LOCAL lock_timeout='5s'")
        await conn.execute("SET LOCAL statement_timeout='10s'")
        await conn.execute(
            "SELECT pg_advisory_xact_lock($1::int8)", PUBLICATION_LOCK
        )
        await conn.execute(
            """INSERT INTO course_schedule_terms(term,first_day,last_day,excluded_dates,synced_at)
               VALUES($1,$2,$3,$4,$5)
               ON CONFLICT(term) DO UPDATE SET
               first_day=EXCLUDED.first_day,last_day=EXCLUDED.last_day,
               excluded_dates=EXCLUDED.excluded_dates,synced_at=EXCLUDED.synced_at""",
            data.term,
            data.first_day,
            data.last_day,
            sorted(set(data.excluded_dates)),
            now,
        )
        # Each sync replaces the whole term; what it changed is told apart
        # from the rows the term held, so a resync shows whether it did any.
        before = {
            tuple(row)
            for row in await conn.fetch(
                """SELECT room_code,weekday,starts,ends,code,title
                   FROM course_schedule_slots WHERE term=$1""",
                data.term,
            )
        }
        after = {
            (s.room_code, s.weekday, *PERIODS[s.period], s.code, s.title)
            for s in snapshot.slots
        }
        await conn.execute(
            "DELETE FROM course_schedule_slots WHERE term=$1", data.term
        )
        await conn.execute(
            """INSERT INTO course_schedule_slots(term,room_code,weekday,starts,ends,code,title)
               SELECT $1, slot.* FROM unnest(
                 $2::text[],$3::int2[],$4::time[],$5::time[],$6::text[],$7::text[]
               ) AS slot""",
            data.term,
            [s.room_code for s in snapshot.slots],
            [s.weekday for s in snapshot.slots],
            [PERIODS[s.period][0] for s in snapshot.slots],
            [PERIODS[s.period][1] for s in snapshot.slots],
            [s.code for s in snapshot.slots],
            [s.title for s in snapshot.slots],
        )
        # Codes no room carries: kept all the same (a room given the code
        # later is blocked at once), but listed so the admin can fix them.
        unmatched = await conn.fetch(
            """SELECT s.room_code AS code,count(*)::int AS slots
               FROM course_schedule_slots s
               WHERE s.term=$1 AND NOT EXISTS(
                 SELECT 1 FROM rooms WHERE upper(btrim(rooms.code))=s.room_code
               )
               GROUP BY s.room_code ORDER BY count(*) DESC,s.room_code""",
            data.term,
        )
        conflicts = await conn.fetchval(
            """SELECT count(*) FROM reservations r JOIN rooms ON rooms.id=r.room_id
               WHERE r.status IN ('pending','approved','checked_out') AND r.ends_at>$1
               AND (r.starts_at AT TIME ZONE 'Asia/Taipei')::date BETWEEN $2 AND $3
               AND EXISTS(SELECT 1 FROM room_course_blocks(rooms.code,r.starts_at,r.ends_at))""",
            now,
            data.first_day,
            data.last_day,
        )
        await audit(conn, actor_id, f"course_schedule_synced:{data.term}", now)
    return {
        "term": data.term,
        "slots": len(snapshot.slots),
        "added": len(after - before),
        "removed": len(before - after),
        "unchanged": len(after & before),
        "unmatched_rooms": len(unmatched),
        "unmatched_codes": [dict(row) for row in unmatched],
        "skipped": snapshot.skipped,
        "conflicts": conflicts,
        "synced_at": now,
    }


async def ensure_course_free(conn, code: str, starts: datetime, ends: datetime):
    await conn.execute(
        "SELECT pg_advisory_xact_lock_shared($1::int8)", PUBLICATION_LOCK
    )
    title = await conn.fetchval(
        """SELECT title FROM room_course_blocks($1,$2,$3)
           ORDER BY starts_at LIMIT 1""",
        code,
        starts,
        ends,
    )
    if title:
        raise HTTPException(409, f"此時段有課程「{title}」，無法借用教室。")
