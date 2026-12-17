ALTER TABLE public.reservations
  DROP CONSTRAINT IF EXISTS reservations_purpose_check,
  ADD CONSTRAINT reservations_purpose_check CHECK (length(purpose) BETWEEN 1 AND 500);
