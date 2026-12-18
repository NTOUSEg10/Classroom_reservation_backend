BEGIN;
ALTER TABLE public.profiles
  ADD COLUMN IF NOT EXISTS study_program text,
  ADD COLUMN IF NOT EXISTS study_year smallint CHECK (study_year > 0),
  ADD COLUMN IF NOT EXISTS class_name text CHECK (length(class_name) BETWEEN 1 AND 40);
GRANT UPDATE (department,study_program,study_year,class_name)
  ON public.profiles TO ntou_backend;
COMMIT;
