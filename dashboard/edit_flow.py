"""
One way to change a visit and its results (chemistry, bacteria, habitat), so every
edit is clear, signed and reversible:

  - Review before saving: the edit forms post here first and get a page that lists
    exactly what will change ("pH 7.2 → 7.4"), asks who is saving it (remembered for
    the session) and, optionally, why. Nothing is written until that is confirmed.
    If someone else changed the record in the meantime, the review says so.
  - When a fixed value carries a "needs attention" data condition (Outlier, Flagged,
    …), the review offers to update the condition in the same save.
  - Every save, delete and undo is tagged with the name and reason, which the
    data_change trigger (db/17_data_change_log.sql) records.
  - History: a visit page lists the changes to the visit and its results, and the
    newest change to each record can be undone (/changes/<id>/undo).
  - Delete: results and visits can be deleted from their edit forms, with a summary
    of what goes, and undone the same way.
"""
from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, time as dtime
from decimal import Decimal, InvalidOperation

import psycopg2
from flask import abort, redirect, render_template, request, session, url_for

from dashboard.data_browser import SCHEMA, column_label
from dashboard.record_editor import LOOSE_CHILDREN, csrf_token, delete_impact, link_label

# The records this workflow covers: table -> (key column, noun, URL slug under /visits/<id>/).
RECORDS = {
    "visit": ("visit_id", "visit", None),
    "chemical": ("chemical_id", "chemistry result", "chemistry"),
    "bacteria": ("bacteria_id", "bacteria result", "bacteria"),
    "habitat_assessment": ("habitat_id", "habitat assessment", "habitat"),
}
SLUG_TABLES = {slug: table for table, (_k, _n, slug) in RECORDS.items() if slug}
RESULT_TABLES = tuple(t for t in RECORDS if t != "visit")

# Field names people see, in place of column names. app.py adds the form labels.
LABELS = {
    "site_id": "Site", "sample_date": "Sample date", "sample_time": "Sample time",
    "sample_code": "Sample code", "method_id": "Method", "equipment_id": "Meter", "notes": "Field notes",
    "data_condition_id": "Data condition", "detection_limit_note": "Detection limit note",
    "visit_id": "Visit", "e_coli_mpn_100ml": "E. coli (MPN/100 mL)",
    "total_coliform_mpn": "Total coliform (MPN/100 mL)", "holding_time_flag": "Holding time exceeded",
    "holding_temp_flag": "Holding temperature exceeded",
}
HIDDEN_FROM_HISTORY = {"created_at", "updated_at"}

# Data conditions, grouped the way a reviewer thinks about them.
CONDITION_GROUPS = (
    ("Reviewed", ("Accepted", "Approved", "Validated", "Certified", "Corrected")),
    ("Not reviewed yet", ("Provisional", "Unchecked")),
    ("Needs attention", ("Outlier", "Flagged", "Duplicate?", "Site_Conflict", "Incomplete",
                         "Minor_Deviation", "Moderate_Deviation")),
    ("Don't use as is", ("Erroneous", "Duplicate", "Suppressed")),
    ("Calculated or adjusted", ("Adjusted", "Derived", "Estimated")),
)
NEEDS_ATTENTION = set(CONDITION_GROUPS[2][1])
FIXED_CONDITION = "Corrected"


class UndoError(Exception):
    pass


# ------------------------------------------------------------------ values

def condition_name(code):
    """'Minor_Deviation' -> 'Minor deviation'."""
    if not code:
        return code
    text = str(code).replace("_", " ")
    return text[:1].upper() + text[1:].lower() if "_" in str(code) else text


def group_conditions(conditions):
    """[(group title, [condition dicts])] in reviewer order; unknown codes go last."""
    by_code = {c["code"]: c for c in conditions}
    out, seen = [], set()
    for title, codes in CONDITION_GROUPS:
        items = [by_code[c] for c in codes if c in by_code]
        seen.update(c["code"] for c in items)
        if items:
            out.append((title, items))
    rest = [c for c in conditions if c["code"] not in seen]
    if rest:
        out.append(("Other", rest))
    return out


def plain(v):
    """A stored value as people should see it: 25.00 -> '25', 0.0029 stays '0.0029'."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "Yes" if v else "No"
    if isinstance(v, float):
        v = Decimal(repr(v))
    if isinstance(v, Decimal):
        if not v.is_finite():
            return str(v)
        text = format(v.normalize(), "f")
        return "0" if text in ("-0", "") else text
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M")
    if isinstance(v, dtime):
        return v.strftime("%H:%M")
    if isinstance(v, date):
        return v.isoformat()
    return str(v)


def norm(v):
    """Comparable form of a stored or submitted value (so 25.00 == 25.0 and '' == None)."""
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float, Decimal)):
        try:
            return Decimal(repr(v) if isinstance(v, float) else str(v)).normalize()
        except InvalidOperation:
            return str(v)
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, dtime):
        return v.strftime("%H:%M")
    if isinstance(v, date):
        return v.isoformat()
    text = str(v).strip()
    if text == "":
        return None
    return text


def label_for(table, col):
    return LABELS.get(col) or column_label(col, SCHEMA.fks.get(table, {}).get(col))


def show_value(cur, table, col, v):
    """What a value means to a person: link ids become names, blanks say so."""
    if v is None or v == "":
        return None
    parent = SCHEMA.fks.get(table, {}).get(col)
    if parent:
        name = link_label(cur, parent, v)
        if name:
            return condition_name(name) if parent == "data_condition" else name
    return plain(v)


# ------------------------------------------------------------------ records

def record_values(cur, table, row):
    """[{label, value}] for a record's filled-in fields, for delete and undo pages."""
    key = RECORDS.get(table, (None,))[0]
    skip = {key, "visit_id", "source_data_condition"} | HIDDEN_FROM_HISTORY
    return [dict(label=label_for(table, c), value=show_value(cur, table, c, v))
            for c, v in row.items() if c not in skip and v not in (None, "")]


def key_and_noun(table):
    if table not in RECORDS:
        abort(404)
    return RECORDS[table][0], RECORDS[table][1]


def load_row(cur, table, record_id, lock=False):
    key, _ = key_and_noun(table)
    cur.execute(f'SELECT to_jsonb(t) FROM "{table}" t WHERE "{key}" = %s' + (" FOR UPDATE" if lock else ""),
                (record_id,))
    row = cur.fetchone()
    if not row:
        return None
    data = row[0]
    for c in HIDDEN_FROM_HISTORY:
        data.pop(c, None)
    return data


def version_of(row):
    text = json.dumps({k: str(norm(v)) for k, v in sorted(row.items())}, sort_keys=True)
    return hashlib.sha1(text.encode()).hexdigest()[:16]


def diff(row, proposed):
    """[(column, old, new)] for the proposed values that differ from the stored row."""
    return [(col, row.get(col), new) for col, new in proposed.items()
            if col in row and norm(row.get(col)) != norm(new)]


# ------------------------------------------------------------------ who and why

def editor_name():
    return session.get("editor_name", "")


def tag(cur, editor=None, reason=None):
    """Mark this transaction's changes with who made them and why (read by the trigger)."""
    cur.execute("SELECT set_config('streamwatch.editor', %s, true), set_config('streamwatch.source', 'web app', true), "
                "set_config('streamwatch.reason', %s, true)",
                ((editor if editor is not None else editor_name()) or "", (reason or "")[:500]))


def _check_csrf():
    from dashboard.record_editor import _check_csrf as check
    check()


def _signed():
    """(name, reason, error) from a confirm form; remembers the name for the session."""
    name = (request.form.get("editor") or "").strip()[:80]
    reason = (request.form.get("reason") or "").strip()[:500]
    if not name:
        return None, reason, "Enter your name so the history shows who made this change."
    session["editor_name"] = name
    return name, reason, None


def last_change_id(cur, table, record_id):
    cur.execute("SELECT max(change_id) FROM data_change WHERE table_name = %s AND record_key = %s",
                (table, str(record_id)))
    return cur.fetchone()[0]


def done(visit_id, what, change_id=None, **extra):
    """Back to the visit with a one-line confirmation (and Undo) at the top."""
    args = dict(done=what, **extra)
    if change_id:
        args["change"] = change_id
    return redirect(url_for("visit_detail_page", visit_id=visit_id, **args))


# ------------------------------------------------------------------ review

class Gate:
    """Result of review(): either a response to return, or the go-ahead to save."""

    def __init__(self, response=None, editor=None, reason=None):
        self.response, self.editor, self.reason = response, editor, reason

    def save(self, cur):
        tag(cur, self.editor, self.reason)


def review(cur, conditions, *, table, record_id, visit, proposed, action, title, back):
    """
    Call after the edit form validated, before writing. Shows the review page until the
    person confirms it, then returns a Gate whose .save(cur) tags the transaction.
    """
    SCHEMA.load(cur)
    row = load_row(cur, table, record_id)
    if row is None:
        abort(404)
    changes = diff(row, proposed)
    if not changes:
        return Gate(done(visit["visit_id"], "unchanged"))

    cond_prompt = None
    cond_col_changed = any(c == "data_condition_id" for c, _o, _n in changes)
    if "data_condition_id" in row and not cond_col_changed and row.get("data_condition_id"):
        current = next((c for c in conditions if c["data_condition_id"] == row["data_condition_id"]), None)
        if current and current["code"] in NEEDS_ATTENTION:
            fixed = next((c for c in conditions if c["code"] == FIXED_CONDITION), None)
            cond_prompt = dict(current=current, suggested=fixed)

    error = stale = None
    if request.form.get("confirm") == "1":
        _check_csrf()
        if request.form.get("version") != version_of(row):
            stale = True
        else:
            name, reason, error = _signed()
            if not error:
                return Gate(editor=name, reason=reason)

    skip = {"confirm", "csrf", "editor", "reason", "version"}
    if cond_prompt:
        skip.add("data_condition_id")
    hidden = [(k, v) for k in request.form for v in request.form.getlist(k) if k not in skip]
    rows = [dict(label=label_for(table, c), old=show_value(cur, table, c, o), new=show_value(cur, table, c, n))
            for c, o, n in changes]
    _key, noun = key_and_noun(table)
    return Gate((render_template(
        "edit_review.html", visit=visit, noun=noun, title=title, changes=rows, hidden=hidden,
        action=action, back=back, version=version_of(row), editor_name=request.form.get("editor") or editor_name(),
        reason=request.form.get("reason", ""), error=error, stale=stale, cond_prompt=cond_prompt,
        condition_groups=group_conditions(conditions) if cond_prompt else None, csrf=csrf_token(),
    ), 409 if stale else 200))


# ------------------------------------------------------------------ history

def _has_reason(cur):
    cur.execute("SELECT 1 FROM information_schema.columns WHERE table_name = 'data_change' AND column_name = 'reason'")
    return cur.fetchone() is not None


def describe(cur, ch):
    """One line for a change: what changed, in plain words."""
    table, action = ch["table_name"], ch["action"]
    _key, noun, _slug = RECORDS.get(table, (None, table.replace("_", " "), None))
    if action == "insert":
        return f"Added {noun}", []
    if action == "delete":
        return f"Deleted {noun}", []
    old, new = ch["old_values"] or {}, ch["new_values"] or {}
    parts = []
    for col in ch["changed_columns"] or []:
        if col in HIDDEN_FROM_HISTORY:
            continue
        parts.append(dict(label=label_for(table, col), old=show_value(cur, table, col, old.get(col)),
                          new=show_value(cur, table, col, new.get(col))))
    return f"Edited {noun}", parts


def visit_history(cur, visit_id, limit=40):
    """Changes to a visit and its results, newest first; None when history isn't available."""
    try:
        cur.execute("SAVEPOINT visit_history")
        SCHEMA.load(cur)
        reason = "reason" if _has_reason(cur) else "NULL"
        cur.execute(f"""
            SELECT change_id, changed_at, table_name, record_key, action, changed_by, source,
                   changed_columns, old_values, new_values, {reason}
            FROM data_change
            WHERE (table_name = 'visit' AND record_key = %s)
               OR (table_name IN ('chemical', 'bacteria', 'habitat_assessment')
                   AND COALESCE(new_values ->> 'visit_id', old_values ->> 'visit_id') = %s)
            ORDER BY change_id DESC LIMIT %s""", (str(visit_id), str(visit_id), limit))
        cols = ["change_id", "changed_at", "table_name", "record_key", "action", "changed_by", "source",
                "changed_columns", "old_values", "new_values", "reason"]
        changes = [dict(zip(cols, r)) for r in cur.fetchall()]
        latest = _latest_ids(cur, {(c["table_name"], c["record_key"]) for c in changes})
        for c in changes:
            c["what"], c["parts"] = describe(cur, c)
            c["can_undo"] = c["change_id"] in latest and c["table_name"] in RECORDS
        cur.execute("RELEASE SAVEPOINT visit_history")
        return changes
    except psycopg2.Error:
        cur.execute("ROLLBACK TO SAVEPOINT visit_history")
        return None


def _latest_ids(cur, records):
    if not records:
        return set()
    tables = [t for t, _k in records]
    keys = [k for _t, k in records]
    cur.execute("""SELECT max(change_id) FROM data_change d
                   JOIN unnest(%s::text[], %s::text[]) AS r(t, k) ON d.table_name = r.t AND d.record_key = r.k
                   GROUP BY d.table_name, d.record_key""", (tables, keys))
    return {r[0] for r in cur.fetchall()}


def load_change(cur, change_id):
    reason = "reason" if _has_reason(cur) else "NULL"
    cur.execute(f"""SELECT change_id, changed_at, table_name, record_key, action, changed_by, source,
                           changed_columns, old_values, new_values, {reason}
                    FROM data_change WHERE change_id = %s""", (change_id,))
    r = cur.fetchone()
    if not r:
        return None
    return dict(zip(["change_id", "changed_at", "table_name", "record_key", "action", "changed_by", "source",
                     "changed_columns", "old_values", "new_values", "reason"], r))


# ------------------------------------------------------------------ undo

def _columns(table):
    return {c for c, _t in SCHEMA.columns.get(table, [])}


def undo_problem(cur, ch, lock=False):
    """Why this change can't be undone right now, or None. Locks the record when lock=True."""
    table = ch["table_name"]
    if table not in RECORDS:
        return "Only changes to visits and their results can be undone here."
    if ch["source"] != "web app" and ch["action"] != "update":
        return "This change didn't come from the web app, so it can't be undone here."
    latest = _latest_ids(cur, {(table, ch["record_key"])})
    if ch["change_id"] not in latest:
        return "This record has been changed again since. Undo the newer change first."
    row = load_row(cur, table, ch["record_key"], lock=lock)
    new = {k: v for k, v in (ch["new_values"] or {}).items() if k not in HIDDEN_FROM_HISTORY}
    if ch["action"] == "update":
        if row is None:
            return "This record has since been deleted."
    elif ch["action"] == "delete":
        if row is not None:
            return "A record with this ID already exists, so it can't be restored."
    elif ch["action"] == "insert":
        if row is None:
            return "This record has already been deleted."
        if any(norm(row.get(k)) != norm(v) for k, v in new.items() if k in row):
            return "This record has been edited since it was added. Undo those edits first."
        key, _ = key_and_noun(table)
        others = [i for i in delete_impact(cur, table, {key: int(ch["record_key"])}) if i[0] != "Automated flags"]
        if others:
            return "Other records belong to it (" + ", ".join(f"{n} {label.lower()}" for label, n, _e in others) + \
                   "). Remove those first."
    return None


def apply_undo(cur, ch):
    table, action = ch["table_name"], ch["action"]
    key, _ = key_and_noun(table)
    rid = int(ch["record_key"])
    cols_ok = _columns(table)
    if action == "update":
        cols = [c for c in (ch["changed_columns"] or []) if c in cols_ok and c not in HIDDEN_FROM_HISTORY]
        if not cols:
            raise UndoError("Nothing to restore.")
        sets = ", ".join(f'"{c}" = r."{c}"' for c in cols)
        cur.execute(f'UPDATE "{table}" t SET {sets} FROM jsonb_populate_record(NULL::"{table}", %s::jsonb) r '
                    f'WHERE t."{key}" = %s', (json.dumps(ch["old_values"]), rid))
    elif action == "delete":
        cols = [c for c in (ch["old_values"] or {}) if c in cols_ok and c not in HIDDEN_FROM_HISTORY]
        names = ", ".join(f'"{c}"' for c in cols)
        cur.execute(f'INSERT INTO "{table}" ({names}) SELECT {names} FROM jsonb_populate_record(NULL::"{table}", %s::jsonb)',
                    (json.dumps(ch["old_values"]),))
    elif action == "insert":
        _delete(cur, table, rid)
    if cur.rowcount != 1:
        raise UndoError("The record didn't change as expected, so nothing was saved.")


def _delete(cur, table, rid):
    key, _ = key_and_noun(table)
    if table in LOOSE_CHILDREN:
        cur.execute("DELETE FROM result_flag WHERE result_table = %s AND result_pk = %s", (table, rid))
    cur.execute(f'DELETE FROM "{table}" WHERE "{key}" = %s', (rid,))


def visit_of(ch):
    if ch["table_name"] == "visit":
        return int(ch["record_key"])
    vals = ch["new_values"] or ch["old_values"] or {}
    return vals.get("visit_id")


# ------------------------------------------------------------------ routes

def register(app, get_db):
    app.jinja_env.filters["condition_name"] = condition_name
    app.jinja_env.globals["group_conditions"] = group_conditions

    def _visit_header(cur, visit_id):
        cur.execute("""SELECT v.visit_id, s.site_code, to_char(v.sample_date, 'YYYY-MM-DD')
                       FROM visit v JOIN site s ON s.site_id = v.site_id WHERE v.visit_id = %s""", (visit_id,))
        r = cur.fetchone()
        return dict(visit_id=r[0], site_code=r[1], sample_date=r[2]) if r else None

    @app.route("/changes/<int:change_id>/undo", methods=["GET", "POST"])
    def change_undo(change_id):
        conn = get_db()
        try:
            cur = conn.cursor()
            SCHEMA.load(cur)
            ch = load_change(cur, change_id)
            if not ch:
                abort(404)
            ch["what"], ch["parts"] = describe(cur, ch)
            visit_id = visit_of(ch)
            visit = _visit_header(cur, visit_id) if visit_id else None
            problem = undo_problem(cur, ch, lock=request.method == "POST")
            error = None
            if request.method == "POST" and not problem:
                _check_csrf()
                name, reason, error = _signed()
                if not error:
                    try:
                        tag(cur, name, reason or f"Undo of change #{change_id}")
                        apply_undo(cur, ch)
                        undo_id = last_change_id(cur, ch["table_name"], ch["record_key"])
                        conn.commit()
                    except (UndoError, psycopg2.Error) as e:
                        conn.rollback()
                        error = str(e) if isinstance(e, UndoError) else \
                            "The database didn't accept the undo, so nothing changed."
                    else:
                        if ch["table_name"] == "visit" and ch["action"] == "insert":
                            return redirect(url_for("sites_page", done="undone"))
                        return done(visit_id, "undone", undo_id)
            restored = None
            if ch["action"] == "delete":
                restored = record_values(cur, ch["table_name"], ch["old_values"] or {})
            conn.rollback()  # release the lock taken while checking
            return render_template("change_undo.html", ch=ch, visit=visit, problem=problem, error=error,
                                   restored=restored, editor_name=editor_name(), csrf=csrf_token()), \
                (400 if error else 409 if problem and request.method == "POST" else 200)
        finally:
            conn.close()

    def _delete_page(cur, conn, table, record_id, visit):
        key, noun = key_and_noun(table)
        row = load_row(cur, table, record_id)
        if row is None or (table != "visit" and row.get("visit_id") != visit["visit_id"]):
            abort(404)
        impact = delete_impact(cur, table, {key: record_id})
        flags = sum(n for label, n, _e in impact if label == "Automated flags")
        blocked = [(label, n) for label, n, _e in impact if label != "Automated flags"]
        error = None
        if request.method == "POST" and not blocked:
            _check_csrf()
            name, reason, error = _signed()
            if not error:
                try:
                    tag(cur, name, reason)
                    _delete(cur, table, record_id)
                    if cur.rowcount != 1:
                        raise psycopg2.DataError("expected one record")
                    change_id = last_change_id(cur, table, record_id)
                    conn.commit()
                except psycopg2.Error:
                    conn.rollback()
                    error = "The database didn't accept the delete, so nothing changed."
                else:
                    if table == "visit":
                        return redirect(url_for("site_detail_page", site_code=visit["site_code"], done="deleted",
                                                change=change_id))
                    return done(visit["visit_id"], "deleted", change_id)
        values = record_values(cur, table, row)
        return render_template("record_remove.html", table=table, noun=noun, visit=visit, values=values,
                               blocked=blocked, flags=flags, error=error, editor_name=editor_name(),
                               csrf=csrf_token()), (400 if error else 200)

    @app.route("/visits/<int:visit_id>/<slug>/<int:record_id>/delete", methods=["GET", "POST"])
    def result_delete(visit_id, slug, record_id):
        table = SLUG_TABLES.get(slug) or abort(404)
        conn = get_db()
        try:
            cur = conn.cursor()
            SCHEMA.load(cur)
            visit = _visit_header(cur, visit_id) or abort(404)
            return _delete_page(cur, conn, table, record_id, visit)
        finally:
            conn.close()

    @app.route("/visits/<int:visit_id>/delete", methods=["GET", "POST"])
    def visit_delete(visit_id):
        conn = get_db()
        try:
            cur = conn.cursor()
            SCHEMA.load(cur)
            visit = _visit_header(cur, visit_id) or abort(404)
            return _delete_page(cur, conn, "visit", visit_id, visit)
        finally:
            conn.close()
