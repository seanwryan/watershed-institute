"""Global search, the date format and the app shell. No database needed."""
from __future__ import annotations

from datetime import date, datetime
from unittest.mock import MagicMock, patch

import pytest

from dashboard import search as sr
from dashboard.app import app, fdate, fdatetime


@pytest.fixture(autouse=True)
def modes(monkeypatch):
    monkeypatch.setenv("READ_ONLY_MODE", "false")
    monkeypatch.setenv("PUBLIC_DEMO_MODE", "false")
    monkeypatch.delenv("STAFF_PASSWORD", raising=False)
    app.config["TESTING"] = True


def test_one_date_style():
    assert fdate(date(2025, 11, 6)) == "Nov 6, 2025"
    assert fdate("2025-11-16") == "Nov 16, 2025"
    assert fdate("2025-11-16T08:00:00") == "Nov 16, 2025"
    assert fdate(None) == "—" and fdate("", "never") == "never"
    assert fdate("sometime in May") == "sometime in May"
    assert fdatetime(datetime(2026, 12, 2, 15, 4)) == "Dec 2, 2026, 3:04 PM"


def test_parameters_and_pages_match_plain_words():
    assert [p for p, _ in sr.match_parameters("ac5 nitrate")] == ["nitrate_ug_l"]
    assert [p for p, _ in sr.match_parameters("ecoli")] == ["e_coli_mpn_100ml"]
    with app.test_request_context():
        titles = [p["title"] for p in sr.match_pages("export", public=False)]
        assert titles == ["Downloads"]
        assert "Volunteers" not in [p["title"] for p in sr.match_pages("volunteers", public=True)]


def _client_with(rows_by_call):
    conn = MagicMock()
    cur = conn.cursor.return_value
    cur.fetchall.side_effect = rows_by_call
    cur.fetchone.return_value = ("AC5",)
    return conn, cur


def test_site_and_parameter_offer_the_chart_first():
    conn, cur = _client_with([[("AC5", "Assunpink Creek", True, 0)], [], [], []])
    with patch("dashboard.app.get_db", return_value=conn):
        data = app.test_client().get("/api/search?q=AC5 nitrate").get_json()
    labels = [g["label"] for g in data["groups"]]
    assert labels[0] == "Chart" and "Sites" in labels
    assert data["groups"][0]["items"][0]["url"] == "/explore?site_code=AC5&parameter=nitrate_ug_l"
    assert conn.close.called


def test_public_demo_leaves_out_people_and_tables(monkeypatch):
    monkeypatch.setenv("PUBLIC_DEMO_MODE", "true")
    conn, cur = _client_with([[], []])
    with patch("dashboard.app.get_db", return_value=conn):
        data = app.test_client().get("/api/search?q=smith").get_json()
    sqls = " ".join(c.args[0] for c in cur.execute.call_args_list)
    assert "volunteer" not in sqls and "equipment" not in sqls
    assert all(g["label"] not in ("Volunteers", "Tables") for g in data["groups"])


def test_empty_query_skips_the_database():
    with patch("dashboard.app.get_db", side_effect=AssertionError("connected")):
        assert app.test_client().get("/api/search?q=").get_json() == {"query": "", "groups": []}


def test_like_patterns_are_escaped():
    assert sr._like("50%_x") == "%50\\%\\_x%"


def test_unknown_page_is_friendly_and_api_stays_json():
    client = app.test_client()
    r = client.get("/no-such-page")
    assert r.status_code == 404 and b"find that page" in r.data and b'id="search-dialog"' in r.data
    r = client.get("/api/no-such-thing")
    assert r.status_code == 404 and r.get_json() == {"error": "Not found"}


def test_fdatetime_shows_eastern_time_for_utc_timestamps():
    from datetime import timezone
    assert fdatetime(datetime(2026, 12, 3, 22, 32, tzinfo=timezone.utc)) == "Dec 3, 2026, 5:32 PM"
