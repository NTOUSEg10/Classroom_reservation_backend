BEGIN;
-- Most classrooms have no published capacity yet; leave it empty instead of
-- guessing. Searches by attendee count keep such rooms (marked unknown).
ALTER TABLE public.rooms ALTER COLUMN capacity DROP NOT NULL;
COMMIT;
