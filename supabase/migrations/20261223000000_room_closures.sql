BEGIN;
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
