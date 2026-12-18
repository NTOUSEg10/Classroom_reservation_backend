BEGIN;
CREATE TABLE IF NOT EXISTS public.course_schedule_terms (
  term text PRIMARY KEY CHECK (term ~ '^[0-9]{3}[12]$'),
  first_day date NOT NULL,
  last_day date NOT NULL,
  excluded_dates date[] NOT NULL DEFAULT '{}',
  synced_at timestamptz NOT NULL,
  CHECK (last_day - first_day BETWEEN 0 AND 184)
);

CREATE TABLE IF NOT EXISTS public.course_schedule_slots (
  term text NOT NULL REFERENCES public.course_schedule_terms(term) ON DELETE CASCADE,
  room_code text NOT NULL,
  weekday smallint NOT NULL CHECK (weekday BETWEEN 1 AND 7),
  starts time NOT NULL,
  ends time NOT NULL CHECK (ends > starts),
  code text NOT NULL,
  title text NOT NULL,
  PRIMARY KEY (term,room_code,weekday,starts,code,title)
);

CREATE INDEX IF NOT EXISTS course_schedule_slots_room_day
  ON public.course_schedule_slots (room_code,weekday,term);

ALTER TABLE public.course_schedule_terms ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.course_schedule_slots ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.course_schedule_terms,public.course_schedule_slots FROM PUBLIC;
DO $$ DECLARE client_role text; BEGIN
  FOREACH client_role IN ARRAY ARRAY['anon','authenticated','service_role'] LOOP
    IF EXISTS (SELECT FROM pg_roles WHERE rolname=client_role) THEN
      EXECUTE format('REVOKE ALL ON public.course_schedule_terms,public.course_schedule_slots FROM %I',client_role);
    END IF;
  END LOOP;
END $$;
DROP POLICY IF EXISTS backend_access ON public.course_schedule_terms;
CREATE POLICY backend_access ON public.course_schedule_terms TO ntou_backend
  USING (true) WITH CHECK (true);
DROP POLICY IF EXISTS backend_access ON public.course_schedule_slots;
CREATE POLICY backend_access ON public.course_schedule_slots TO ntou_backend
  USING (true) WITH CHECK (true);
GRANT SELECT,INSERT,UPDATE ON public.course_schedule_terms TO ntou_backend;
GRANT SELECT,INSERT,DELETE ON public.course_schedule_slots TO ntou_backend;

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
           s.title
    FROM dates
    JOIN public.course_schedule_terms t
      ON dates.day BETWEEN t.first_day AND t.last_day
      AND NOT dates.day = ANY(t.excluded_dates)
    JOIN public.course_schedule_slots s
      ON s.term=t.term AND s.room_code=upper(btrim(p_room_code))
      AND s.weekday=extract(isodow from dates.day)
  )
  SELECT o.starts_at,o.ends_at,string_agg(DISTINCT o.title,'／' ORDER BY o.title)
  FROM occurrences o
  WHERE o.starts_at<p_end AND o.ends_at>p_start
  GROUP BY o.starts_at,o.ends_at
$$;
REVOKE ALL ON FUNCTION public.room_course_blocks(text,timestamptz,timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.room_course_blocks(text,timestamptz,timestamptz) TO ntou_backend;
COMMIT;
