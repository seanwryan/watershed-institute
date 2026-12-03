"""Record editor: field rules, value parsing, safety and the edit-history tagging. No database needed."""
from __future__ import annotations

import time
from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from dashboard import record_editor as re_
from dashboard.app import app
from dashboard.data_browser import SCHEMA


@pytest.fixture(autouse=True)
def schema(monkeypatch):
    monkeypatch.setenv("READ_ONLY_MODE", "false")
    monkeypatch.setenv("PUBLIC_DEMO_MODE", "false")
    monkeypatch.delenv("STAFF_PASSWORD", raising=False)
    app.config["TESTING"] = True
    cols = {
        "chemical": [("chemical_id", "integer"), ("visit_id", "integer"), ("data_condition_id", "integer"),
                     ("ph", "numeric"), ("water_temp_c", "numeric"), ("detection_limit_note", "text"),
                     ("created_at", "timestamp with time zone")],
        "volunteer": [("volunteer_id", "integer"), ("first_name", "character varying"), ("email", "character varying"),
                      ("active_cat", "boolean"), ("status", "USER-DEFINED")],
        "junc_site_municipality": [("site_id", "integer"), ("municipality_id", "integer")],
    }
    details = {
        "chemical": {"chemical_id": dict(nullable=False, default="nextval('chemical_chemical_id_seq')", udt="int4", max_length=None),
                     "visit_id": dict(nullable=False, default=None, udt="int4", max_length=None),
                     "data_condition_id": dict(nullable=True, default=None, udt="int4", max_length=None),
                     "ph": dict(nullable=True, default=None, udt="numeric", max_length=None),
                     "water_temp_c": dict(nullable=True, default=None, udt="numeric", max_length=None),
                     "detection_limit_note": dict(nullable=True, default=None, udt="text", max_length=None),
                     "created_at": dict(nullable=True, default="now()", udt="timestamptz", max_length=None)},
        "volunteer": {"volunteer_id": dict(nullable=False, default="nextval('v')", udt="int4", max_length=None),
                      "first_name": dict(nullable=False, default=None, udt="varchar", max_length=80),
                      "email": dict(nullable=True, default=None, udt="varchar", max_length=120),
                      "active_cat": dict(nullable=True, default=None, udt="bool", max_length=None),
                      "status": dict(nullable=True, default=None, udt="volunteer_status_enum", max_length=None)},
        "junc_site_municipality": {"site_id": dict(nullable=False, default=None, udt="int4", max_length=None),
                                   "municipality_id": dict(nullable=False, default=None, udt="int4", max_length=None)},
    }
    monkeypatch.setattr(SCHEMA, "columns", cols)
    monkeypatch.setattr(SCHEMA, "details", details)
    monkeypatch.setattr(SCHEMA, "pk", {"chemical": "chemical_id", "volunteer": "volunteer_id", "visit": "visit_id",
                                       "data_condition": "data_condition_id"})
    monkeypatch.setattr(SCHEMA, "pk_cols", {"chemical": ["chemical_id"], "volunteer": ["volunteer_id"],
                                            "junc_site_municipality": ["site_id", "municipality_id"]})
    monkeypatch.setattr(SCHEMA, "fks", {"chemical": {"visit_id": "visit", "data_condition_id": "data_condition"},
                                        "junc_site_municipality": {"site_id": "site", "municipality_id": "municipality"}})
    monkeypatch.setattr(SCHEMA, "loaded_at", time.time() + 10_000)


def field(table, name):
    return next(f for f in re_.editable_fields(table) if f["name"] == name)


def test_fields_skip_auto_keys_timestamps_and_contact_details():
    names = [f["name"] for f in re_.editable_fields("chemical")]
    assert names == ["visit_id", "data_condition_id", "ph", "water_temp_c", "detection_limit_note"]
    assert field("chemical", "visit_id")["kind"] == "link" and field("chemical", "visit_id")["required"]
    vol = [f["name"] for f in re_.editable_fields("volunteer")]
    assert "email" not in vol and "volunteer_id" not in vol
    assert field("volunteer", "status")["kind"] == "enum" and field("volunteer", "active_cat")["kind"] == "bool"
    junc = re_.editable_fields("junc_site_municipality")
    assert [f["name"] for f in junc] == ["site_id", "municipality_id"] and all(f["key"] for f in junc)


def test_parse_value():
    assert re_.parse_value(field("chemical", "ph"), " 7.25 ") == Decimal("7.25")
    assert re_.parse_value(field("chemical", "ph"), "") is None
    with pytest.raises(re_.FormError):
        re_.parse_value(field("chemical", "ph"), "seven")
    with pytest.raises(re_.FormError):
        re_.parse_value(field("chemical", "ph"), "NaN")
    with pytest.raises(re_.FormError):
        re_.parse_value(field("chemical", "visit_id"), "")  # required link
    assert re_.parse_value(field("volunteer", "active_cat"), "no") is False
    assert re_.parse_value(field("volunteer", "active_cat"), "") is None
    with pytest.raises(re_.FormError):
        re_.parse_value(field("volunteer", "status"), "Hacked", ["Active", "Inactive"])


def test_key_text_matches_the_trigger():
    assert re_.key_text({"chemical_id": 15}) == "15"
    assert re_.key_text({"site_id": 1, "municipality_id": 2}) == "site_id=1, municipality_id=2"


def test_same_ignores_formatting_noise():
    assert re_.same(Decimal("7.0"), Decimal("7.00")) and not re_.same(Decimal("7"), None)


def test_routes_need_form_token_and_name():
    client = app.test_client()
    conn = MagicMock()
    cur = conn.cursor.return_value
    cur.fetchone.return_value = (100, None, Decimal("7.00"), None, None)
    with patch("dashboard.app.get_db", return_value=conn):
        assert client.post("/data/chemical/record?chemical_id=15", data={"ph": "7.1"}).status_code == 400
        with client.session_transaction() as s:
            s["edit_csrf"] = "tok"
        r = client.post("/data/chemical/record?chemical_id=15",
                        data={"csrf": "tok", "visit_id": "100", "ph": "7.1", "editor": ""})
    assert r.status_code == 400 and not conn.commit.called
    assert b"Enter your name" in r.data


def test_update_writes_only_changed_columns_and_tags_editor():
    client = app.test_client()
    with client.session_transaction() as s:
        s["edit_csrf"] = "tok"
    conn = MagicMock()
    cur = conn.cursor.return_value
    cur.fetchone.return_value = (100, None, Decimal("7.00"), Decimal("12.50"), None)
    with patch("dashboard.app.get_db", return_value=conn):
        r = client.post("/data/chemical/record?chemical_id=15",
                        data={"csrf": "tok", "editor": "Jian", "visit_id": "100", "data_condition_id": "",
                              "ph": "7.2", "water_temp_c": "12.5", "detection_limit_note": ""})
    assert r.status_code == 302 and "saved=1" in r.headers["Location"]
    sqls = [c.args[0] for c in cur.execute.call_args_list]
    tag = next(c for c in cur.execute.call_args_list if "streamwatch.editor" in c.args[0])
    assert tag.args[1] == ("Jian", "")  # name, and no reason given
    update = next(c for c in cur.execute.call_args_list if c.args[0].startswith("UPDATE"))
    assert update.args[0] == 'UPDATE "chemical" SET "ph" = %s WHERE "chemical_id" = %s'
    assert update.args[1] == [Decimal("7.2"), 15]
    assert sqls.index(tag.args[0]) < sqls.index(update.args[0]) and conn.commit.called
    with client.session_transaction() as s:
        assert s["editor_name"] == "Jian"


def test_unknown_or_history_tables_cannot_be_edited():
    with patch("dashboard.app.get_db", side_effect=AssertionError("connected")):
        client = app.test_client()
        assert client.get("/data/pg_authid/record?oid=1").status_code == 404
        assert client.get("/data/data_change/record?change_id=1").status_code == 404
        assert client.get("/data/data_change/new").status_code == 404


def test_editing_blocked_in_read_only_and_public_demo(monkeypatch):
    for env in ("READ_ONLY_MODE", "PUBLIC_DEMO_MODE"):
        monkeypatch.setenv(env, "true")
        with patch("dashboard.app.get_db", side_effect=AssertionError("connected")):
            for url in ("/data/chemical/record?chemical_id=1", "/data/chemical/new", "/data/chemical/delete?chemical_id=1"):
                assert app.test_client().get(url).status_code in (403, 404, 503), (env, url)
        monkeypatch.setenv(env, "false")


def test_friendly_db_errors():
    e = MagicMock(pgcode="23505", pgerror='ERROR:  duplicate key value violates unique constraint "x"')
    assert "duplicate" in re_.friendly_db_error(e)
    assert "doesn't exist" in re_.friendly_db_error(MagicMock(pgcode="23503", pgerror="ERROR:  fk"))


def test_change_log_sql_covers_the_browser_tables():
    from pathlib import Path
    from dashboard.data_browser import CATALOG

    sql = (Path(__file__).resolve().parent.parent / "db" / "17_data_change_log.sql").read_text()
    for table, info in CATALOG.items():
        if not info.get("readonly"):
            assert f"'{table}'" in sql, table
    for col in ("email", "phone", "address"):
        assert col in sql.split("'volunteer'")[-1]
