"""
Edit, add and delete any Data-browser record, including its links to other
tables (site, visit, method, …), from one generic form.

  /data/<table>/record?<key>=…   edit one record (GET form, POST save)
  /data/<table>/new              add a record (link columns can be prefilled: ?visit_id=12)
  /data/<table>/delete?<key>=…   confirm, then delete (shows what else goes with it)

Every change goes through the database trigger in db/17_data_change_log.sql, so it
lands in the edit history (data_change) with the editor's name and "web app".

Safety
  - Only Data-browser tables, and only their real columns (from information_schema),
    ever appear in SQL; values are bound parameters.
  - Volunteer contact details stay hidden and are never written here (the
    volunteer form edits those).
  - Staff only, blocked in read-only and public-demo modes, CSRF-protected.
"""
from __future__ import annotations

import secrets
from datetime import date, datetime, time as dtime
from decimal import Decimal, InvalidOperation

import psycopg2
from flask import abort, redirect, render_template, request, session, url_for

from dashboard.data_browser import (ALWAYS_HIDDEN, CATALOG, HIDDEN_TYPES, LINK_LABEL, SCHEMA, _IDENT,
                                    column_label, format_value)

import re as _re

LONG_TEXT = _re.compile(r"(note|description|comment|summary|reason|detail|instruction|directions)", _re.I)
SELECT_LIMIT = 1500       # link columns get a dropdown when the parent table is this small
HISTORY_LIMIT = 50
INT_TYPES = {"integer", "bigint", "smallint"}
NUM_TYPES = {"numeric", "real", "double precision"}
# Kept in step with the trigger: results that other tables point at loosely (no foreign key).
LOOSE_CHILDREN = {"chemical": "chemical", "bacteria": "bacteria",
                  "macro_analysis": "macro_analysis", "habitat_assessment": "habitat_assessment"}


class FormError(ValueError):
    pass


# ------------------------------------------------------------------ metadata

def key_columns(table):
    return SCHEMA.pk_cols.get(table, [])


def editable_fields(table):
    """Field dicts for the form, in column order. Auto-numbered keys and timestamps are left out."""
    details = SCHEMA.details.get(table, {})
    hidden = ALWAYS_HIDDEN | CATALOG[table].get("hidden", set())
    keys = key_columns(table)
    fks = SCHEMA.fks.get(table, {})
    out = []
    for col, dtype in SCHEMA.columns.get(table, []):
        d = details.get(col, {})
        if col in hidden or dtype in HIDDEN_TYPES or not _IDENT.match(col):
            continue
        auto = bool(d.get("default") and "nextval(" in d["default"])
        if col in keys and auto:
            continue
        kind = ("link" if col in fks else "bool" if dtype == "boolean" else "int" if dtype in INT_TYPES
                else "num" if dtype in NUM_TYPES else "date" if dtype == "date"
                else "time" if dtype.startswith("time without") else "datetime" if dtype.startswith("timestamp")
                else "enum" if dtype == "USER-DEFINED" else "text")
        out.append(dict(name=col, label=column_label(col, fks.get(col)), kind=kind, parent=fks.get(col),
                        udt=d.get("udt"), required=not d.get("nullable", True) and not d.get("default"),
                        key=col in keys, long=kind == "text" and bool(LONG_TEXT.search(col))))
    return out


def enum_values(cur, udt):
    cur.execute("SELECT e.enumlabel FROM pg_enum e JOIN pg_type t ON t.oid = e.enumtypid "
                "WHERE t.typname = %s ORDER BY e.enumsortorder", (udt,))
    return [r[0] for r in cur.fetchall()]


def link_options(cur, parent):
    """[(id, label)] for a small parent table, or None when it's too big for a dropdown."""
    ppk = SCHEMA.pk.get(parent)
    if not ppk:
        return None
    cur.execute(f'SELECT count(*) FROM "{parent}"')
    if cur.fetchone()[0] > SELECT_LIMIT:
        return None
    label = LINK_LABEL.get(parent, "NULL").format(k=f'p."{ppk}"')
    cur.execute(f'SELECT p."{ppk}", {label} FROM "{parent}" p ORDER BY 2 NULLS LAST, 1')
    return [(r[0], f"{r[1]} ({r[0]})" if r[1] else str(r[0])) for r in cur.fetchall()]


def link_label(cur, parent, value):
    if value in (None, "") or parent not in LINK_LABEL:
        return None
    cur.execute("SELECT " + LINK_LABEL[parent].format(k="%s"), (value,))
    row = cur.fetchone()
    return row[0] if row else None


# ------------------------------------------------------------------- values

def parse_value(field, raw, enums=None):
    """Form text -> Python value for the column (None for blank). Raises FormError."""
    kind, label = field["kind"], field["label"]
    if kind == "bool":
        return {"yes": True, "no": False}.get(raw or "", None)
    raw = (raw or "").strip()
    if raw == "":
        if field["required"]:
            raise FormError(f"{label} is required.")
        return None
    try:
        if kind in ("int", "link"):
            return int(raw)
        if kind == "num":
            v = Decimal(raw)
            if not v.is_finite():
                raise InvalidOperation
            return v
        if kind == "date":
            return date.fromisoformat(raw)
        if kind == "time":
            return dtime.fromisoformat(raw)
        if kind == "datetime":
            return datetime.fromisoformat(raw)
    except (ValueError, InvalidOperation):
        raise FormError(f"{label}: “{raw}” isn't a valid {'number' if kind in ('int', 'num', 'link') else kind}.") from None
    if kind == "enum" and enums is not None and raw not in enums:
        raise FormError(f"{label}: choose one of the listed values.")
    return raw


def form_value(field, v):
    """Python value -> what the input shows."""
    if v is None:
        return ""
    if field["kind"] == "bool":
        return "yes" if v else "no"
    if field["kind"] == "datetime" and isinstance(v, datetime):
        return v.strftime("%Y-%m-%dT%H:%M")
    if field["kind"] == "time" and isinstance(v, dtime):
        return v.strftime("%H:%M")
    return format_value(v)


def same(a, b):
    if isinstance(a, Decimal) and isinstance(b, Decimal):
        return a == b
    if isinstance(a, datetime) and isinstance(b, datetime):
        return a.replace(tzinfo=None, second=0, microsecond=0) == b.replace(tzinfo=None, second=0, microsecond=0)
    if isinstance(a, dtime) and isinstance(b, dtime):
        return a.replace(second=0, microsecond=0) == b.replace(second=0, microsecond=0)
    return a == b


def read_key(table, args):
    """{key column: int/str value} from the query string, or abort 404."""
    cols = key_columns(table)
    if not cols:
        abort(404)
    key = {}
    for c in cols:
        raw = (args.get(c) or "").strip()
        if not raw:
            abort(404)
        key[c] = int(raw) if raw.lstrip("-").isdigit() else raw
    return key


def key_text(key):
    """How the trigger writes record_key, so history lookups match."""
    if len(key) == 1:
        return str(next(iter(key.values())))
    return ", ".join(f"{c}={v}" for c, v in key.items())


def where_key(key):
    return " AND ".join(f'"{c}" = %s' for c in key), list(key.values())


def friendly_db_error(exc):
    msg = (getattr(exc, "pgerror", None) or str(exc)).strip().splitlines()[0]
    code = getattr(exc, "pgcode", None)
    if code == "23505":
        return "That would duplicate a record that already exists (" + msg.replace("ERROR:  ", "") + ")."
    if code == "23503":
        return "That link points at a record that doesn't exist, or other records still depend on this one."
    if code == "23514":
        return "A value is outside what this column allows (" + msg.replace("ERROR:  ", "") + ")."
    return "The database didn't accept that: " + msg.replace("ERROR:  ", "")


def tag_change(cur, editor):
    """Who made this transaction's changes, and why (the form's optional reason); the trigger records both."""
    cur.execute("SELECT set_config('streamwatch.editor', %s, true), set_config('streamwatch.source', 'web app', true), "
                "set_config('streamwatch.reason', %s, true)",
                (editor, (request.form.get("reason") or "").strip()[:500]))


# ------------------------------------------------------------------ history

def record_history(cur, table, key):
    try:
        cur.execute("SAVEPOINT history_probe")
        cur.execute("""SELECT to_char(changed_at AT TIME ZONE 'America/New_York', 'Mon DD, YYYY HH12:MI AM'),
                              action, COALESCE(changed_by, '—'), source, summary
                       FROM data_change WHERE table_name = %s AND record_key = %s
                       ORDER BY changed_at DESC LIMIT %s""", (table, key_text(key), HISTORY_LIMIT))
        rows = cur.fetchall()
        cur.execute("RELEASE SAVEPOINT history_probe")
    except psycopg2.Error:
        cur.execute("ROLLBACK TO SAVEPOINT history_probe")
        return None
    return [dict(zip(["when", "action", "who", "source", "summary"], r)) for r in rows]


# ------------------------------------------------------------- delete impact

def delete_impact(cur, table, key):
    """[(label, count, effect)] for records that point at this one. effect: delete | unlink | block."""
    out = []
    if len(key) != 1:
        return out
    (value,) = key.values()
    cur.execute("""SELECT c.conrelid::regclass::text, a.attname, c.confdeltype FROM pg_constraint c
                   JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
                   WHERE c.contype = 'f' AND c.confrelid = %s::regclass""", (table,))
    for child, col, rule in cur.fetchall():
        if not _IDENT.match(child) or not _IDENT.match(col):
            continue
        cur.execute(f'SELECT count(*) FROM "{child}" WHERE "{col}" = %s', (value,))
        n = cur.fetchone()[0]
        if n:
            label = CATALOG.get(child, {}).get("label", column_label(child))
            out.append((label, n, {"c": "delete", "n": "unlink", "d": "unlink"}.get(rule, "block")))
    if table in LOOSE_CHILDREN:
        cur.execute("SELECT count(*) FROM result_flag WHERE result_table = %s AND result_pk = %s", (table, value))
        n = cur.fetchone()[0]
        if n:
            out.append(("Automated flags", n, "delete"))
    return out


# ------------------------------------------------------------------- routes

def csrf_token():
    if "edit_csrf" not in session:
        session["edit_csrf"] = secrets.token_hex(24)
    return session["edit_csrf"]


def _check_csrf():
    sent = request.form.get("csrf", "")
    if not session.get("edit_csrf") or not secrets.compare_digest(session["edit_csrf"], sent):
        abort(400, "This form expired. Reload the page and try again.")


def _editor_name():
    name = (request.form.get("editor") or "").strip()[:80]
    if not name:
        raise FormError("Enter your name so the edit history shows who made the change.")
    session["editor_name"] = name
    return name


def register(app, get_db):
    app.jinja_env.globals["edit_csrf_token"] = csrf_token
    app.jinja_env.filters["zip_rows"] = lambda cols, row: [(c, row[c]) for c in cols]

    def table_or_404(table):
        if table not in CATALOG or CATALOG[table].get("readonly"):
            abort(404)
        return table

    def build_form(cur, table, values):
        fields = editable_fields(table)
        for f in fields:
            f["value"] = form_value(f, values.get(f["name"]))
            if f["kind"] == "enum":
                f["choices"] = enum_values(cur, f["udt"])
            elif f["kind"] == "link":
                f["choices"] = link_options(cur, f["parent"])
                if f["choices"] is None:
                    f["current_label"] = link_label(cur, f["parent"], values.get(f["name"]))
        return fields

    def read_form(cur, table, fields):
        values, errors = {}, []
        for f in fields:
            try:
                values[f["name"]] = parse_value(f, request.form.get(f["name"]),
                                                enum_values(cur, f["udt"]) if f["kind"] == "enum" else None)
            except FormError as e:
                errors.append(str(e))
        return values, errors

    def render(table, mode, fields, key=None, history=None, error=None, status=200, record_label=None):
        return render_template("record_form.html", table=table, info=CATALOG[table], mode=mode, fields=fields,
                               key=key or {}, history=history, error=error, record_label=record_label,
                               editor_name=session.get("editor_name", ""),
                               hidden_note=bool(CATALOG[table].get("hidden"))), status

    @app.route("/data/<table>/record", methods=["GET", "POST"])
    def record_edit(table):
        table_or_404(table)
        conn = get_db()
        try:
            cur = conn.cursor()
            SCHEMA.load(cur)
            key = read_key(table, request.values)
            fields = editable_fields(table)
            names = [f["name"] for f in fields]
            where, params = where_key(key)
            cur.execute(f'SELECT {", ".join(f"{chr(34)}{n}{chr(34)}" for n in names)} FROM "{table}" WHERE {where}', params)
            row = cur.fetchone()
            if row is None:
                abort(404)
            current = dict(zip(names, row))
            error = None
            if request.method == "POST":
                _check_csrf()
                try:
                    editor = _editor_name()
                    new, errors = read_form(cur, table, fields)
                    if errors:
                        raise FormError(" ".join(errors))
                    changes = {n: v for n, v in new.items() if not same(v, current.get(n))}
                    if changes:
                        tag_change(cur, editor)
                        sets = ", ".join(f'"{n}" = %s' for n in changes)
                        cur.execute(f'UPDATE "{table}" SET {sets} WHERE {where}', list(changes.values()) + params)
                        conn.commit()
                    new_key = {c: changes.get(c, v) for c, v in key.items()}
                    return redirect(url_for("record_edit", table=table, saved=1 if changes else 0, **new_key))
                except FormError as e:
                    error = str(e)
                except psycopg2.Error as e:
                    conn.rollback()
                    error = friendly_db_error(e)
                fields = build_form(cur, table, current)
                for f in fields:
                    f["value"] = request.form.get(f["name"], "")
                return render(table, "edit", fields, key, record_history(cur, table, key), error, 400)
            label = link_label(cur, table, next(iter(key.values()))) if len(key) == 1 else None
            return render(table, "edit", build_form(cur, table, current), key, record_history(cur, table, key),
                          record_label=label)
        finally:
            conn.close()

    @app.route("/data/<table>/new", methods=["GET", "POST"])
    def record_new(table):
        table_or_404(table)
        conn = get_db()
        try:
            cur = conn.cursor()
            SCHEMA.load(cur)
            if not key_columns(table):
                abort(404)
            fields = editable_fields(table)
            if request.method == "POST":
                _check_csrf()
                try:
                    editor = _editor_name()
                    values, errors = read_form(cur, table, fields)
                    if errors:
                        raise FormError(" ".join(errors))
                    values = {n: v for n, v in values.items() if v is not None}
                    if not values:
                        raise FormError("Fill in at least one field.")
                    tag_change(cur, editor)
                    keys = key_columns(table)
                    cols = ", ".join(f'"{n}"' for n in values)
                    cur.execute(f'INSERT INTO "{table}" ({cols}) VALUES ({", ".join(["%s"] * len(values))}) '
                                f'RETURNING {", ".join(f"{chr(34)}{k}{chr(34)}" for k in keys)}', list(values.values()))
                    new_key = dict(zip(keys, cur.fetchone()))
                    conn.commit()
                    return redirect(url_for("record_edit", table=table, saved=1, **new_key))
                except FormError as e:
                    error = str(e)
                except psycopg2.Error as e:
                    conn.rollback()
                    error = friendly_db_error(e)
                fields = build_form(cur, table, {})
                for f in fields:
                    f["value"] = request.form.get(f["name"], "")
                return render(table, "new", fields, error=error, status=400)
            prefill = {f["name"]: request.args.get(f["name"]) for f in fields if request.args.get(f["name"])}
            fields = build_form(cur, table, {})
            for f in fields:
                if f["name"] in prefill:
                    f["value"] = prefill[f["name"]]
                    if f["kind"] == "link" and f.get("choices") is None:
                        f["current_label"] = link_label(cur, f["parent"], prefill[f["name"]])
            return render(table, "new", fields)
        finally:
            conn.close()

    @app.route("/data/<table>/delete", methods=["GET", "POST"])
    def record_delete(table):
        table_or_404(table)
        conn = get_db()
        try:
            cur = conn.cursor()
            SCHEMA.load(cur)
            key = read_key(table, request.values)
            where, params = where_key(key)
            cur.execute(f'SELECT 1 FROM "{table}" WHERE {where}', params)
            if not cur.fetchone():
                abort(404)
            impact = delete_impact(cur, table, key)
            blocked = [i for i in impact if i[2] == "block"]
            error = None
            if request.method == "POST" and not blocked:
                _check_csrf()
                try:
                    editor = _editor_name()
                    tag_change(cur, editor)
                    if table in LOOSE_CHILDREN and len(key) == 1:
                        cur.execute("DELETE FROM result_flag WHERE result_table = %s AND result_pk = %s",
                                    (table, next(iter(key.values()))))
                    cur.execute(f'DELETE FROM "{table}" WHERE {where}', params)
                    if cur.rowcount != 1:
                        raise psycopg2.DataError("expected exactly one record")
                    conn.commit()
                    return redirect(url_for("data_table_page", table=table, deleted=1))
                except FormError as e:
                    error = str(e)
                except psycopg2.Error as e:
                    conn.rollback()
                    error = friendly_db_error(e)
            label = None
            if len(key) == 1 and table in LINK_LABEL:
                label = link_label(cur, table, next(iter(key.values())))
            return render_template("record_delete.html", table=table, info=CATALOG[table], key=key,
                                   label=label, impact=impact, blocked=blocked, error=error,
                                   editor_name=session.get("editor_name", "")), (400 if error else 200)
        finally:
            conn.close()
