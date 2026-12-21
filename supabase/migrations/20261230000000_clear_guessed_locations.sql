BEGIN;
-- The rooms imported from the 1151 timetable carry a guessed location, e.g.
-- "電資暨綜合教學大樓 1 樓（依 1151 課表教室代碼 ECG109 推定，未經校方確認）":
-- the building and floor the room page shows anyway. The location is
-- optional now; clear it, keeping 樓層未確認 where the floor is a guess.
UPDATE public.rooms
SET location_text = CASE
  WHEN location_text LIKE '%樓層未確認%' THEN '樓層未確認'
  ELSE ''
END
WHERE location_text LIKE '%推定，未經校方確認）';
COMMIT;
