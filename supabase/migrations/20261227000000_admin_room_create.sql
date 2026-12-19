BEGIN;
-- Admins add classrooms from the room management page (POST /api/admin/rooms).
GRANT INSERT(code,name,building,floor,capacity,equipment,location_text,active)
  ON public.rooms TO ntou_backend;
COMMIT;
