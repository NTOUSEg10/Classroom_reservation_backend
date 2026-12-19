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
-- Read only for the app; plans are loaded with scripts/import_floor_plans.py.
GRANT SELECT ON public.floor_plans,public.room_plan_shapes TO ntou_backend;
COMMIT;
