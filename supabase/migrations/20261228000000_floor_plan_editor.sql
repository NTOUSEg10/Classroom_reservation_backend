BEGIN;
-- Admins draw floor plans in the web editor (PUT/DELETE /api/admin/floor-plans)
-- on a squared-up photo of the evacuation plan, kept in a private bucket.
ALTER TABLE public.floor_plans ADD COLUMN IF NOT EXISTS photo uuid;
GRANT INSERT, UPDATE, DELETE ON public.floor_plans, public.room_plan_shapes
  TO ntou_backend;

-- Phone photos are JPEG and often over 2 MB, which room-maps refuses.
DO $$ BEGIN
  IF to_regclass('storage.buckets') IS NOT NULL THEN
    INSERT INTO storage.buckets(id, name, public, file_size_limit, allowed_mime_types)
    VALUES ('floor-plan-photos', 'floor-plan-photos', false, 15728640,
            ARRAY['image/jpeg', 'image/png', 'image/webp'])
    ON CONFLICT (id) DO NOTHING;
  END IF;
END $$;
COMMIT;
