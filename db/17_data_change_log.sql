-- Edit history: one row for every insert, update or delete on StreamWatch's data
-- tables, written by a trigger so it catches every change wherever it comes from
-- (the web app, an ETL script, or the Neon console).
--
-- The app tags its own changes with who made them:
--   SELECT set_config('streamwatch.editor', 'Jian Smith', true),
--          set_config('streamwatch.source', 'web app', true),
--          set_config('streamwatch.reason', 'Typo on the field sheet', true);
-- A bulk reload can skip logging with SET streamwatch.skip_change_log = 'on'.
-- Volunteer contact details are never copied into the log (recorded as "hidden").
-- Additive and safe to re-run.

CREATE TABLE IF NOT EXISTS data_change (
  change_id        BIGSERIAL PRIMARY KEY,
  changed_at       TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
  table_name       TEXT NOT NULL,
  record_key       TEXT NOT NULL,
  action           TEXT NOT NULL CHECK (action IN ('insert', 'update', 'delete')),
  changed_by       TEXT,
  source           TEXT NOT NULL,
  summary          TEXT NOT NULL,
  changed_columns  TEXT[],
  old_values       JSONB,
  new_values       JSONB
);
CREATE INDEX IF NOT EXISTS idx_data_change_record ON data_change (table_name, record_key, changed_at DESC);
CREATE INDEX IF NOT EXISTS idx_data_change_time ON data_change (changed_at DESC);
-- Why the change was made (optional; the app asks for it when saving an edit).
ALTER TABLE data_change ADD COLUMN IF NOT EXISTS reason TEXT;
-- A visit's history covers its results too, so they're found by the visit they belong to.
CREATE INDEX IF NOT EXISTS idx_data_change_visit ON data_change ((COALESCE(new_values ->> 'visit_id', old_values ->> 'visit_id')))
  WHERE table_name IN ('chemical', 'bacteria', 'habitat_assessment');

-- TG_ARGV[0]: primary-key column(s), comma-separated. TG_ARGV[1] (optional):
-- columns whose values must not be copied into the log.
CREATE OR REPLACE FUNCTION log_data_change() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  old_j    jsonb;
  new_j    jsonb;
  changed  text[];
  key_txt  text;
  hidden   text[] := CASE WHEN TG_NARGS > 1 THEN string_to_array(TG_ARGV[1], ',') ELSE '{}'::text[] END;
  col      text;
  summary  text;
BEGIN
  IF current_setting('streamwatch.skip_change_log', true) = 'on' THEN
    RETURN NULL;
  END IF;
  IF TG_OP <> 'INSERT' THEN old_j := to_jsonb(OLD) - 'created_at' - 'updated_at'; END IF;
  IF TG_OP <> 'DELETE' THEN new_j := to_jsonb(NEW) - 'created_at' - 'updated_at'; END IF;

  IF TG_OP = 'UPDATE' THEN
    SELECT array_agg(k ORDER BY k) INTO changed
    FROM jsonb_object_keys(new_j) AS k WHERE new_j -> k IS DISTINCT FROM old_j -> k;
    IF changed IS NULL THEN
      RETURN NULL;  -- nothing but timestamps changed
    END IF;
  END IF;

  FOREACH col IN ARRAY hidden LOOP
    IF old_j ? col AND old_j ->> col IS NOT NULL THEN old_j := jsonb_set(old_j, ARRAY[col], '"hidden"'); END IF;
    IF new_j ? col AND new_j ->> col IS NOT NULL THEN new_j := jsonb_set(new_j, ARRAY[col], '"hidden"'); END IF;
  END LOOP;

  SELECT string_agg(CASE WHEN TG_NARGS = 0 OR position(',' IN TG_ARGV[0]) = 0
                         THEN COALESCE(new_j, old_j) ->> k
                         ELSE k || '=' || (COALESCE(new_j, old_j) ->> k) END, ', ')
    INTO key_txt
  FROM unnest(string_to_array(TG_ARGV[0], ',')) AS k;

  IF TG_OP = 'UPDATE' THEN
    SELECT string_agg(k || ': ' || COALESCE(old_j ->> k, '—') || ' → ' || COALESCE(new_j ->> k, '—'), '; ' ORDER BY k)
      INTO summary FROM unnest(changed) AS k;
  ELSIF TG_OP = 'INSERT' THEN
    summary := 'Added';
  ELSE
    summary := 'Deleted';
  END IF;

  INSERT INTO data_change (table_name, record_key, action, changed_by, source, summary,
                           changed_columns, old_values, new_values, reason)
  VALUES (TG_TABLE_NAME, COALESCE(key_txt, '?'), lower(TG_OP),
          NULLIF(current_setting('streamwatch.editor', true), ''),
          COALESCE(NULLIF(current_setting('streamwatch.source', true), ''), 'direct database change'),
          left(summary, 1000), changed, old_j, new_j,
          NULLIF(left(current_setting('streamwatch.reason', true), 500), ''));
  RETURN NULL;
END $$;

-- Attach to every data table (lookups included; audit and app-bookkeeping tables excluded).
SET client_min_messages = warning;
DO $$
DECLARE
  t record;
BEGIN
  FOR t IN
    SELECT c.relname AS tbl,
           (SELECT string_agg(a.attname, ',' ORDER BY array_position(i.indkey::int2[], a.attnum))
              FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY (i.indkey)
             WHERE i.indrelid = c.oid AND i.indisprimary) AS pk
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public' AND c.relkind = 'r'
      AND c.relname = ANY (ARRAY[
        'site', 'waterbody', 'municipality', 'subwatershed', 'junc_site_municipality', 'junc_site_subwatershed',
        'tbl_huc13', 'tbl_huc14', 'visit', 'chemical', 'bacteria', 'habitat_assessment', 'macro_analysis',
        'bug_count', 'bug_list', 'rbp100_bug', 'volunteer', 'junc_assignments', 'training', 'training_log',
        'junc_attendance', 'equipment', 'meter_testing', 'session', 'sensor', 'meter_maintenance',
        'calibration_log', 'equipment_loans', 'temp_corrections', 'data_condition', 'result_flag', 'flag_type',
        'lst_method', 'lst_role', 'lst_priority', 'lst_groundtruthing_status', 'lst_training_type',
        'lst_session_type', 'lst_troubleshooting'])
  LOOP
    IF t.pk IS NULL THEN CONTINUE; END IF;
    EXECUTE format('DROP TRIGGER IF EXISTS trg_data_change ON %I', t.tbl);  -- re-run safe
    IF t.tbl = 'volunteer' THEN
      EXECUTE format('CREATE TRIGGER trg_data_change AFTER INSERT OR UPDATE OR DELETE ON %I '
                     'FOR EACH ROW EXECUTE FUNCTION log_data_change(%L, %L)', t.tbl, t.pk,
                     'email,alt_email,phone,alt_phone,address,zip_code,perfect_id');
    ELSE
      EXECUTE format('CREATE TRIGGER trg_data_change AFTER INSERT OR UPDATE OR DELETE ON %I '
                     'FOR EACH ROW EXECUTE FUNCTION log_data_change(%L)', t.tbl, t.pk);
    END IF;
  END LOOP;
END $$;
