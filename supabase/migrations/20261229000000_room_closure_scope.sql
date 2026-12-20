BEGIN;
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
COMMIT;
