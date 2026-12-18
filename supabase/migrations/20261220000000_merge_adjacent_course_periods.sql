BEGIN;
CREATE OR REPLACE FUNCTION public.room_course_blocks(
  p_room_code text, p_start timestamptz, p_end timestamptz
)
RETURNS TABLE(starts_at timestamptz, ends_at timestamptz, title text)
LANGUAGE sql STABLE SET search_path TO pg_catalog,public
AS $$
  WITH dates AS (
    SELECT (p_start AT TIME ZONE 'Asia/Taipei')::date + offset_days AS day
    FROM generate_series(
      0, (p_end AT TIME ZONE 'Asia/Taipei')::date
           - (p_start AT TIME ZONE 'Asia/Taipei')::date
    ) AS span(offset_days)
  ), occurrences AS (
    SELECT (dates.day + s.starts) AT TIME ZONE 'Asia/Taipei' AS starts_at,
           (dates.day + s.ends) AT TIME ZONE 'Asia/Taipei' AS ends_at,
           dates.day,s.term,s.code,s.title
    FROM dates
    JOIN public.course_schedule_terms t
      ON dates.day BETWEEN t.first_day AND t.last_day
      AND NOT dates.day = ANY(t.excluded_dates)
    JOIN public.course_schedule_slots s
      ON s.term=t.term AND s.room_code=upper(btrim(p_room_code))
      AND s.weekday=extract(isodow from dates.day)
  ), merged_courses AS (
    -- Extend each period just for grouping so adjacent class breaks merge.
    SELECT o.title,range_agg(tstzrange(o.starts_at,o.ends_at+interval '10 minutes','[]')) AS periods
    FROM occurrences o
    GROUP BY o.day,o.term,o.code,o.title
  ), blocks AS (
    SELECT lower(block.period) AS starts_at,
           upper(block.period)-interval '10 minutes' AS ends_at,
           course.title
    FROM merged_courses course
    CROSS JOIN LATERAL unnest(course.periods) AS block(period)
  )
  -- Filter the finished blocks, so a query wholly inside a class break is occupied too.
  SELECT b.starts_at,b.ends_at,string_agg(DISTINCT b.title,'／' ORDER BY b.title)
  FROM blocks b
  WHERE b.starts_at<p_end AND b.ends_at>p_start
  GROUP BY b.starts_at,b.ends_at
$$;
COMMIT;
