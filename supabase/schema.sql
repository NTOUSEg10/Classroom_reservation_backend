-- Direct SQL bootstrap. Execute as the migration owner; not an application login.
-- No CLI migration history is invented. Future migrations must be generated with the CLI.
BEGIN;
CREATE EXTENSION IF NOT EXISTS btree_gist;
DO $$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'ntou_backend') THEN
    CREATE ROLE ntou_backend NOLOGIN NOSUPERUSER NOBYPASSRLS;
  END IF;
END $$;

CREATE TABLE public.profiles (
  id uuid PRIMARY KEY,
  name text NOT NULL CHECK (length(name) BETWEEN 1 AND 80),
  email text NOT NULL UNIQUE CHECK (email = lower(email)),
  phone text NOT NULL,
  department text NOT NULL,
  study_program text,
  study_year smallint CHECK (study_year > 0),
  class_name text CHECK (length(class_name) BETWEEN 1 AND 40),
  institutional_id text NOT NULL UNIQUE,
  role text NOT NULL DEFAULT 'borrower' CHECK (role IN ('borrower','admin')),
  verified boolean NOT NULL DEFAULT false,
  suspended boolean NOT NULL DEFAULT false,
  created_at timestamptz NOT NULL DEFAULT now()
);
DO $$ BEGIN
  IF to_regclass('auth.users') IS NOT NULL THEN
    ALTER TABLE public.profiles ADD CONSTRAINT profiles_auth_user_fk
      FOREIGN KEY (id) REFERENCES auth.users(id) ON DELETE CASCADE;
  END IF;
END $$;

-- Legacy roster is retained for existing records; Google onboarding never reads it.
CREATE TABLE public.institutional_roster (
  institutional_id text PRIMARY KEY,
  email text NOT NULL UNIQUE CHECK (email = lower(email)),
  enabled boolean NOT NULL DEFAULT true
);
CREATE TABLE public.rooms (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  code text NOT NULL UNIQUE,
  name text NOT NULL,
  building text NOT NULL,
  floor integer NOT NULL,
  capacity integer CHECK (capacity > 0), -- NULL: not provided by the school yet
  equipment text[] NOT NULL DEFAULT '{}',
  latitude double precision CHECK (latitude BETWEEN -90 AND 90),
  longitude double precision CHECK (longitude BETWEEN -180 AND 180),
  map_x double precision CHECK (map_x BETWEEN 0 AND 100),
  map_y double precision CHECK (map_y BETWEEN 0 AND 100),
  map_path text,
  location_text text NOT NULL,
  location_verified boolean NOT NULL DEFAULT false,
  active boolean NOT NULL DEFAULT true
);
CREATE TABLE public.reservations (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id uuid NOT NULL REFERENCES public.profiles(id),
  room_id uuid NOT NULL REFERENCES public.rooms(id),
  starts_at timestamptz NOT NULL,
  ends_at timestamptz NOT NULL,
  purpose text NOT NULL CHECK (length(purpose) BETWEEN 1 AND 500),
  attendees integer NOT NULL CHECK (attendees > 0),
  mode text NOT NULL CHECK (mode IN ('immediate','scheduled')),
  status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','rejected','cancelled','checked_out','completed')),
  decision_reason text,
  reviewed_by uuid REFERENCES public.profiles(id),
  key_handed_at timestamptz,
  key_handed_by uuid REFERENCES public.profiles(id),
  key_returned_at timestamptz,
  key_returned_by uuid REFERENCES public.profiles(id),
  request_id uuid NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  CHECK (ends_at > starts_at),
  CHECK ((key_handed_at IS NULL) = (key_handed_by IS NULL)),
  CHECK ((key_returned_at IS NULL) = (key_returned_by IS NULL)),
  CHECK (key_returned_at IS NULL OR key_handed_at IS NOT NULL),
  UNIQUE(user_id, request_id),
  CONSTRAINT reservations_no_overlap EXCLUDE USING gist
    (room_id WITH =, tstzrange(starts_at,ends_at,'[)') WITH &&)
    WHERE (status IN ('approved','checked_out'))
);
CREATE INDEX reservations_owner_history ON public.reservations(user_id,created_at DESC);
CREATE INDEX reservations_room_time ON public.reservations(room_id,starts_at);
CREATE INDEX reservations_pending ON public.reservations(created_at) WHERE status='pending';
CREATE TABLE public.violations (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id uuid NOT NULL REFERENCES public.profiles(id),
  reservation_id uuid REFERENCES public.reservations(id),
  points integer NOT NULL CHECK (points BETWEEN 1 AND 3),
  reason text NOT NULL CHECK (length(reason) BETWEEN 2 AND 500),
  resolved boolean NOT NULL DEFAULT false,
  created_by uuid NOT NULL REFERENCES public.profiles(id),
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX violations_active_owner ON public.violations(user_id) WHERE NOT resolved;
CREATE TABLE public.notifications (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id uuid NOT NULL REFERENCES public.profiles(id),
  reservation_id uuid REFERENCES public.reservations(id),
  title text NOT NULL,
  body text NOT NULL,
  read_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  delivered_at timestamptz,
  attempts integer NOT NULL DEFAULT 0,
  next_attempt_at timestamptz NOT NULL DEFAULT now(),
  last_error text,
  claimed_at timestamptz
);
CREATE INDEX notifications_owner_history ON public.notifications(user_id,created_at DESC);
CREATE INDEX notifications_outbox ON public.notifications(next_attempt_at,created_at) WHERE delivered_at IS NULL;
CREATE TABLE IF NOT EXISTS public.email_outbox (
  event_key text PRIMARY KEY,
  payload jsonb NOT NULL,
  created_at timestamptz NOT NULL,
  next_attempt_at timestamptz,
  first_attempt_at timestamptz,
  attempts integer NOT NULL DEFAULT 0,
  accepted_at timestamptz,
  last_error text
);
CREATE INDEX IF NOT EXISTS email_outbox_ready ON public.email_outbox(next_attempt_at)
  WHERE next_attempt_at IS NOT NULL;
ALTER TABLE public.email_outbox ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.email_outbox FROM PUBLIC;
DO $$ DECLARE client_role text; BEGIN
  FOREACH client_role IN ARRAY ARRAY['anon','authenticated','service_role'] LOOP
    IF EXISTS (SELECT FROM pg_roles WHERE rolname=client_role) THEN
      EXECUTE format('REVOKE ALL ON public.email_outbox FROM %I',client_role);
    END IF;
  END LOOP;
END $$;
DROP POLICY IF EXISTS email_worker_access ON public.email_outbox;
CREATE POLICY email_worker_access ON public.email_outbox TO ntou_backend
  USING (true) WITH CHECK (true);
GRANT SELECT, INSERT, UPDATE(next_attempt_at,first_attempt_at,attempts,accepted_at,last_error)
  ON public.email_outbox TO ntou_backend;
CREATE TABLE public.push_subscriptions (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id uuid NOT NULL REFERENCES public.profiles(id),
  endpoint text NOT NULL UNIQUE,
  p256dh text NOT NULL,
  auth text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX push_subscriptions_owner ON public.push_subscriptions(user_id);
CREATE TABLE public.audit_logs (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  actor_id uuid NOT NULL REFERENCES public.profiles(id),
  action text NOT NULL,
  reservation_id uuid REFERENCES public.reservations(id),
  target_user_id uuid REFERENCES public.profiles(id),
  old_status text,
  new_status text,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE public.auth_rate_limits (
  key_hash text PRIMARY KEY,
  hits integer NOT NULL,
  expires_at timestamptz NOT NULL
);
CREATE INDEX auth_rate_limits_expiry ON public.auth_rate_limits(expires_at);

-- No client can create a profile, elevate a role, mutate a booking or read the roster.
DO $$ DECLARE tbl text; BEGIN
  FOREACH tbl IN ARRAY ARRAY['profiles','institutional_roster','rooms','reservations','violations','notifications','push_subscriptions','audit_logs','auth_rate_limits'] LOOP
    EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY',tbl);
    EXECUTE format('REVOKE ALL ON public.%I FROM PUBLIC',tbl);
    EXECUTE format('CREATE POLICY backend_access ON public.%I TO ntou_backend USING (true) WITH CHECK (true)',tbl);
    IF EXISTS (SELECT FROM pg_roles WHERE rolname='anon') THEN
      EXECUTE format('REVOKE ALL ON public.%I FROM anon',tbl);
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname='authenticated') THEN
      EXECUTE format('REVOKE ALL ON public.%I FROM authenticated',tbl);
    END IF;
  END LOOP;
END $$;
GRANT USAGE ON SCHEMA public TO ntou_backend;
GRANT SELECT ON public.profiles,public.rooms,public.reservations,public.violations,public.notifications,public.push_subscriptions,public.audit_logs TO ntou_backend;
GRANT INSERT ON public.profiles,public.reservations,public.violations,public.notifications,public.push_subscriptions,public.audit_logs TO ntou_backend;
GRANT UPDATE (name,phone,department,study_program,study_year,class_name,verified,suspended)
  ON public.profiles TO ntou_backend;
GRANT UPDATE ON public.reservations,public.violations,public.notifications TO ntou_backend;
GRANT UPDATE(map_path,active) ON public.rooms TO ntou_backend;
GRANT INSERT(code,name,building,floor,capacity,equipment,location_text,active)
  ON public.rooms TO ntou_backend;
GRANT DELETE ON public.push_subscriptions TO ntou_backend;
GRANT USAGE,SELECT ON SEQUENCE public.audit_logs_id_seq TO ntou_backend;
GRANT SELECT,INSERT,UPDATE,DELETE ON public.auth_rate_limits TO ntou_backend;

DO $$ BEGIN
  IF EXISTS (SELECT FROM pg_roles WHERE rolname='authenticated') AND to_regprocedure('auth.uid()') IS NOT NULL THEN
    GRANT SELECT ON public.profiles,public.notifications TO authenticated;
    CREATE POLICY profile_owner_read ON public.profiles FOR SELECT TO authenticated USING ((SELECT auth.uid()) = id);
    CREATE POLICY notification_owner_read ON public.notifications FOR SELECT TO authenticated USING ((SELECT auth.uid()) = user_id);
  END IF;
  IF EXISTS (SELECT FROM pg_publication WHERE pubname='supabase_realtime') THEN
    ALTER PUBLICATION supabase_realtime ADD TABLE public.notifications;
  END IF;
  IF to_regclass('storage.buckets') IS NOT NULL THEN
    INSERT INTO storage.buckets(id,name,public,file_size_limit,allowed_mime_types)
      VALUES('room-maps','room-maps',false,2097152,ARRAY['image/png','image/webp']) ON CONFLICT(id) DO NOTHING;
  END IF;
  IF EXISTS (SELECT FROM pg_roles WHERE rolname='service_role') THEN
    GRANT SELECT ON public.notifications,public.push_subscriptions TO service_role;
    GRANT DELETE ON public.push_subscriptions TO service_role;
  END IF;
END $$;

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
REVOKE ALL ON FUNCTION public.room_course_blocks(text,timestamptz,timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.room_course_blocks(text,timestamptz,timestamptz) TO ntou_backend;

CREATE TABLE IF NOT EXISTS public.room_closures (
  id uuid PRIMARY KEY,
  starts_at timestamptz NOT NULL,
  ends_at timestamptz NOT NULL CHECK (ends_at > starts_at),
  reason text NOT NULL CHECK (length(btrim(reason)) BETWEEN 1 AND 500),
  created_at timestamptz NOT NULL,
  created_by uuid NOT NULL REFERENCES public.profiles(id),
  requested_cancel_ids uuid[] NOT NULL DEFAULT '{}',
  cancelled_count integer NOT NULL DEFAULT 0
);

-- What a closure batch was set on (批次停借: 全校教室, 指定系館 or 指定教室),
-- so the history names it as chosen; older batches leave it empty.
ALTER TABLE public.room_closures
  ADD COLUMN IF NOT EXISTS scope text,
  ADD COLUMN IF NOT EXISTS scope_building text;
DO $$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_constraint WHERE conname='room_closures_scope_check') THEN
    ALTER TABLE public.room_closures ADD CONSTRAINT room_closures_scope_check CHECK (
      (scope IS NULL OR scope IN ('all','building','rooms'))
      AND CASE WHEN scope='building'
        THEN length(btrim(scope_building)) BETWEEN 1 AND 120
        ELSE scope_building IS NULL END
    );
  END IF;
END $$;

CREATE TABLE IF NOT EXISTS public.room_closure_rooms (
  closure_id uuid NOT NULL REFERENCES public.room_closures(id),
  room_id uuid NOT NULL REFERENCES public.rooms(id),
  released_at timestamptz,
  PRIMARY KEY (closure_id,room_id)
);

CREATE INDEX IF NOT EXISTS room_closure_rooms_room ON public.room_closure_rooms (room_id);
ALTER TABLE public.room_closures ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.room_closure_rooms ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.room_closures,public.room_closure_rooms FROM PUBLIC;
DO $$ DECLARE client_role text; BEGIN
  FOREACH client_role IN ARRAY ARRAY['anon','authenticated','service_role'] LOOP
    IF EXISTS (SELECT FROM pg_roles WHERE rolname=client_role) THEN
      EXECUTE format('REVOKE ALL ON public.room_closures,public.room_closure_rooms FROM %I',client_role);
    END IF;
  END LOOP;
END $$;
DROP POLICY IF EXISTS backend_access ON public.room_closures;
CREATE POLICY backend_access ON public.room_closures TO ntou_backend
  USING (true) WITH CHECK (true);
DROP POLICY IF EXISTS backend_access ON public.room_closure_rooms;
CREATE POLICY backend_access ON public.room_closure_rooms TO ntou_backend
  USING (true) WITH CHECK (true);
GRANT SELECT,INSERT ON public.room_closures,public.room_closure_rooms TO ntou_backend;
GRANT UPDATE(cancelled_count) ON public.room_closures TO ntou_backend;
GRANT UPDATE(released_at) ON public.room_closure_rooms TO ntou_backend;

CREATE OR REPLACE FUNCTION public.room_closure_blocks(
  p_room_id uuid, p_start timestamptz, p_end timestamptz
)
RETURNS TABLE(id uuid, starts_at timestamptz, ends_at timestamptz, reason text)
LANGUAGE sql STABLE SET search_path TO pg_catalog,public
AS $$
  SELECT c.id,c.starts_at,least(c.ends_at,m.released_at),c.reason
  FROM public.room_closure_rooms m
  JOIN public.room_closures c ON c.id=m.closure_id
  WHERE m.room_id=p_room_id AND c.starts_at<p_end
    AND least(c.ends_at,m.released_at)>greatest(c.starts_at,p_start)
$$;
REVOKE ALL ON FUNCTION public.room_closure_blocks(uuid,timestamptz,timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.room_closure_blocks(uuid,timestamptz,timestamptz) TO ntou_backend;
COMMIT;

BEGIN;
-- Vector floor plans traced from the evacuation-plan photos, and where each
-- room sits on them. Rooms are matched by code, so a rebuilt rooms table keeps
-- its positions.
CREATE TABLE IF NOT EXISTS public.floor_plans (
  id text PRIMARY KEY CHECK (id ~ '^[a-z0-9][a-z0-9-]{0,39}$'),
  label text NOT NULL CHECK (length(label) BETWEEN 1 AND 100),
  building_codes text[] NOT NULL CHECK (cardinality(building_codes) BETWEEN 1 AND 4),
  floor smallint NOT NULL CHECK (floor BETWEEN -20 AND 100),
  view_box real[] NOT NULL CHECK (cardinality(view_box) = 4),
  shapes jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(shapes) = 'array'),
  updated_at timestamptz NOT NULL DEFAULT now()
);
-- The squared-up photo a plan was traced on (floor-plan-photos bucket).
ALTER TABLE public.floor_plans ADD COLUMN IF NOT EXISTS photo uuid;

CREATE TABLE IF NOT EXISTS public.room_plan_shapes (
  room_code text PRIMARY KEY CHECK (room_code ~ '^[A-Z0-9][A-Z0-9._-]{0,39}$'),
  floor_plan_id text NOT NULL REFERENCES public.floor_plans(id) ON DELETE CASCADE,
  points jsonb NOT NULL CHECK (jsonb_typeof(points) = 'array' AND jsonb_array_length(points) = 4)
);

CREATE INDEX IF NOT EXISTS room_plan_shapes_plan
  ON public.room_plan_shapes (floor_plan_id);

ALTER TABLE public.floor_plans ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.room_plan_shapes ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.floor_plans,public.room_plan_shapes FROM PUBLIC;
DO $$ DECLARE client_role text; BEGIN
  FOREACH client_role IN ARRAY ARRAY['anon','authenticated','service_role'] LOOP
    IF EXISTS (SELECT FROM pg_roles WHERE rolname=client_role) THEN
      EXECUTE format('REVOKE ALL ON public.floor_plans,public.room_plan_shapes FROM %I',client_role);
    END IF;
  END LOOP;
END $$;
DROP POLICY IF EXISTS backend_access ON public.floor_plans;
CREATE POLICY backend_access ON public.floor_plans TO ntou_backend
  USING (true) WITH CHECK (true);
DROP POLICY IF EXISTS backend_access ON public.room_plan_shapes;
CREATE POLICY backend_access ON public.room_plan_shapes TO ntou_backend
  USING (true) WITH CHECK (true);
-- Admins edit plans in the web editor; scripts/import_floor_plans.py also loads them.
GRANT SELECT, INSERT, UPDATE, DELETE ON public.floor_plans,public.room_plan_shapes TO ntou_backend;
COMMIT;
