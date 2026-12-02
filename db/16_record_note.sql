-- Review notes: staff comments on a visit or one of its results, so questions
-- about the data stay with the data. Open notes appear in Quality > Review.
-- Additive and safe to re-run.

CREATE TABLE IF NOT EXISTS record_note (
  note_id       SERIAL PRIMARY KEY,
  visit_id      INT NOT NULL REFERENCES visit(visit_id) ON DELETE CASCADE,
  -- Which record on the visit the note is about ('visit' = the visit as a whole).
  result_table  TEXT NOT NULL DEFAULT 'visit'
                CHECK (result_table IN ('visit', 'chemical', 'bacteria', 'macro_analysis', 'habitat_assessment')),
  record_id     INT,
  body          TEXT NOT NULL CHECK (length(btrim(body)) BETWEEN 1 AND 2000),
  author        TEXT CHECK (author IS NULL OR length(author) <= 80),
  status        TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'resolved')),
  created_at    TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
  resolved_at   TIMESTAMPTZ,
  CHECK ((result_table = 'visit') = (record_id IS NULL))
);
CREATE INDEX IF NOT EXISTS idx_record_note_visit ON record_note (visit_id);
CREATE INDEX IF NOT EXISTS idx_record_note_open ON record_note (status) WHERE status = 'open';
