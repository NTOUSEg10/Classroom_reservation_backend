# GET /api/rooms/schedules in one statement: a row per active room (kind
# "room", first) and then each piece of its day, in the order and with the
# fields /api/rooms/{id}/schedule gives them (requests and closures by
# start then id, courses, which have no id, by start then end). One
# statement is one snapshot, so a room switched on or off meanwhile cannot
# go missing from the list, and it is one round trip to the database
# instead of a transaction around four reads.
DAY_SCHEDULES = """
WITH active AS (SELECT id,code FROM rooms WHERE active)
SELECT * FROM (
  SELECT 0 AS part,'room' AS kind,a.id AS room_id,NULL::uuid AS id,
    NULL::timestamptz AS starts_at,NULL::timestamptz AS ends_at,
    NULL::text AS status,NULL::text AS title,NULL::text AS reason
  FROM active a
  UNION ALL
  SELECT 1,'items',r.room_id,r.id,r.starts_at,r.ends_at,r.status,NULL,NULL
  FROM reservations r JOIN active a ON a.id=r.room_id
  WHERE r.starts_at<$2 AND r.ends_at>$1
    AND (r.status IN ('approved','checked_out') OR ($3 AND r.status='pending'))
  UNION ALL
  SELECT 1,'courses',a.id,NULL,b.starts_at,b.ends_at,NULL,b.title,NULL
  FROM active a CROSS JOIN LATERAL room_course_blocks(a.code,$1,$2) b
  UNION ALL
  SELECT 1,'closures',a.id,b.id,b.starts_at,b.ends_at,NULL,NULL,b.reason
  FROM active a CROSS JOIN LATERAL room_closure_blocks(a.id,$1,$2) b
) day
ORDER BY part,starts_at,id,ends_at
"""

FIELDS = {
    "items": ("id", "starts_at", "ends_at", "status"),
    "courses": ("starts_at", "ends_at", "title"),
    "closures": ("id", "starts_at", "ends_at", "reason"),
}


def day_schedules(rows):
    """Group DAY_SCHEDULES rows into {room id: its /schedule answer}."""
    items: dict[str, dict[str, list]] = {}
    for row in rows:
        room = str(row["room_id"])
        if row["kind"] == "room":
            items[room] = {"items": [], "courses": [], "closures": []}
            continue
        fields = FIELDS[row["kind"]]
        items[room][row["kind"]].append({key: row[key] for key in fields})
    return items
