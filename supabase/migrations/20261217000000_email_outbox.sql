BEGIN;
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
COMMIT;
