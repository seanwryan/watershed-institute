"""Review notes, workbook export, site report and Quality hub. No database needed."""
from __future__ import annotations

import io
from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from dashboard import data_tools as dt
from dashboard import qa_review as qr
from dashboard.app import THRESHOLDS, app


@pytest.fixture(autouse=True)
def modes(monkeypatch):
    monkeypatch.setenv("READ_ONLY_MODE", "false")
    monkeypatch.setenv("PUBLIC_DEMO_MODE", "false")
    monkeypatch.delenv("STAFF_PASSWORD", raising=False)
    app.config["TESTING"] = True


# ------------------------------------------------------------------ standards

def test_review_standards_match_chart_thresholds():
    assert qr.STANDARDS == {k: v for k, v in THRESHOLDS.items() if v is not None}


def test_show_filter_validated_and_parameterised():
    with pytest.raises(ValueError):
        qr.parse_filters({"show": "drop table"})
    f, _ = qr.parse_filters({"show": "over_standard"})
    sql, params = qr._query(f)
    assert "::numeric > %s" in sql and 235 in params and "e_coli_mpn_100ml" in params
    f, _ = qr.parse_filters({"show": "open_notes"})
    sql, _ = qr._query(f)
    assert "record_note n WHERE n.status='open'" in sql
    assert "has_open_note" in qr._query({})[0]


# ---------------------------------------------------------------------- notes

def test_parse_note_target():
    assert dt.parse_note_target("") == ("visit", None)
    assert dt.parse_note_target("chemical:12") == ("chemical", 12)
    for bad in ("site:1", "chemical:x", "chemical:", "volunteer:3", "chemical:1;drop"):
        with pytest.raises(ValueError):
            dt.parse_note_target(bad)


def test_note_routes_need_the_form_token():
    client = app.test_client()
    with patch("dashboard.app.get_db", side_effect=AssertionError("connected")):
        assert client.post("/notes/add", data={"visit_id": "1", "body": "x"}).status_code == 400
        assert client.post("/notes/5/resolve").status_code == 400


def _client_with_token():
    client = app.test_client()
    with client.session_transaction() as s:
        s["note_csrf"] = "tok"
    return client


def test_note_add_checks_record_is_on_visit_then_inserts():
    conn = MagicMock(); cur = conn.cursor.return_value
    cur.fetchone.return_value = None
    with patch("dashboard.app.get_db", return_value=conn):
        r = _client_with_token().post("/notes/add", data={"csrf": "tok", "visit_id": "7", "about": "chemical:99", "body": "check"})
    assert r.status_code == 400 and not conn.commit.called
    cur.fetchone.return_value = (1,)
    with patch("dashboard.app.get_db", return_value=conn):
        r = _client_with_token().post("/notes/add", data={"csrf": "tok", "visit_id": "7", "about": "chemical:99",
                                                          "body": "  Units mix-up?  ", "author": "Jian"})
    assert r.status_code == 302 and r.headers["Location"].endswith("/visits/7#review-notes")
    insert = cur.execute.call_args_list[-1]
    assert "INSERT INTO record_note" in insert.args[0]
    assert insert.args[1] == (7, "chemical", 99, "Units mix-up?", "Jian")
    assert conn.commit.called


def test_notes_blocked_in_read_only_and_public_demo(monkeypatch):
    for env in ("READ_ONLY_MODE", "PUBLIC_DEMO_MODE"):
        monkeypatch.setenv(env, "true")
        with patch("dashboard.app.get_db", side_effect=AssertionError("connected")):
            r = _client_with_token().post("/notes/add", data={"csrf": "tok", "visit_id": "7", "body": "x"})
        assert r.status_code in (403, 404, 503), env  # public demo hides staff routes (404)
        monkeypatch.setenv(env, "false")


def test_visit_notes_degrade_when_table_missing():
    cur = MagicMock()
    def execute(sql, *a):
        if "FROM record_note" in sql:
            raise Exception("relation does not exist")
    cur.execute.side_effect = execute
    assert dt.load_visit_notes(cur, 1) is None


# --------------------------------------------------------------- workbook export

def test_workbook_mappings_match_the_loaders():
    from etl.chem_recon import CHEM_HEADER_ALIASES
    from etl.fill_master_gaps import BIO_COLUMNS, HABITAT_COLUMNS

    for header, field in dt.WORKBOOK_CHEM.items():
        assert header in CHEM_HEADER_ALIASES[field], header
    assert {h: c for h, (c, _) in BIO_COLUMNS.items()} == dt.WORKBOOK_BIO
    for header, field in HABITAT_COLUMNS.items():
        assert dt.WORKBOOK_HABITAT[header] == field
    for h in list(dt.WORKBOOK_CHEM) + list(dt.WORKBOOK_BIO) + list(dt.WORKBOOK_HABITAT):
        assert h in dt.WORKBOOK_HEADERS
    assert len(dt.WORKBOOK_HEADERS) == len(set(dt.WORKBOOK_HEADERS)) == 44


def _query_row(kind=1, **cells):
    chem = [cells.get(f) for f in dt.WORKBOOK_CHEM.values()]
    bio = [cells.get(f) for f in dt.WORKBOOK_BIO.values()]
    hab = [cells.get(f) for f in dt.WORKBOOK_HABITAT.values()]
    return [kind, 1, cells.get("cond"), cells.get("notes"), "CAT: Hanna", "AC1", date(2025, 6, 1), None,
            *chem, *bio, cells.get("mod"), cells.get("ecoli"), *hab]


def test_workbook_row_puts_values_under_the_right_headers():
    row = dt.workbook_row(_query_row(cond="Outlier; Incomplete", notes="=SUM(A1)", nitrate_ug_l=Decimal("0.2871"),
                                     ph=Decimal("7.00"), riparian_zone_right=8, ecoli=410))
    out = dict(zip(dt.WORKBOOK_HEADERS, row))
    assert out["Data Condition"] == "Outlier; Incomplete"
    assert out["Notes"] == "'=SUM(A1)"           # spreadsheet formula protection
    assert out["Nitrate (mg/L)"] == pytest.approx(0.2871) and out["pH"] == 7
    assert out["Riparian Vegetative Zone - Right"] == 8 and out["E. coli Result"] == 410
    assert out["NIT4_GL"] is None and out["Site"] == "AC1"


def test_workbook_sql_filters_each_branch():
    sql, params = dt.workbook_sql({"site_code": "AC1", "date_start": "2024-01-01", "date_end": ""})
    assert sql.count("s.site_code = %s") == 3 and params == ["AC1", "2024-01-01"] * 3
    assert "AC1" not in sql


def test_workbook_csv_opens_in_excel():
    import csv

    data = dt.build_workbook_csv([_query_row(ph=Decimal("6.5"), notes="°C µS")])
    assert data.startswith("\ufeff".encode("utf-8"))
    rows = list(csv.reader(io.StringIO(data.decode("utf-8-sig"))))
    assert rows[0] == dt.WORKBOOK_HEADERS
    out = dict(zip(rows[0], rows[1]))
    assert out["pH"] == "6.5" and out["Date"] == "2025-06-01" and out["Notes"] == "°C µS" and out["NIT4_GL"] == ""


def test_workbook_export_is_staff_only_in_public_demo(monkeypatch):
    monkeypatch.setenv("PUBLIC_DEMO_MODE", "true")
    with patch("dashboard.app.get_db", side_effect=AssertionError("connected")):
        assert app.test_client().get("/export/workbook.csv").status_code == 404


def test_workbook_export_rejects_bad_dates():
    with patch("dashboard.app.get_db", side_effect=AssertionError("connected")):
        assert app.test_client().get("/export/workbook.csv?date_start=nope").status_code == 400


# ------------------------------------------------------------- pages render

def test_data_quality_is_one_area_with_tabs():
    client = app.test_client()
    assert client.get("/qa?site_code=AC1").headers["Location"].endswith("/qa/review?site_code=AC1")
    with patch("dashboard.data_tools.quality_counts", return_value={"open_notes": 3, "over_standard": 1234}), \
         patch("dashboard.app.qr.review_rows", return_value=([], 0)), \
         patch("dashboard.app.get_db", return_value=MagicMock()):
        html = client.get("/qa/review?show=open_notes").get_data(as_text=True)
        assert "<h1>Data quality</h1>" in html
        assert 'class="qtab is-active" aria-current="page" title="3 across all sites and dates">Open notes' in html
        assert "1,234" in html and 'href="/qa/audit"' in html and 'href="/data/data_change"' in html
        assert 'id="review-show"' not in html  # the tabs replace the Show menu
        assert '<input type="hidden" name="show" value="open_notes">' in html
        # A filter narrows the results, so the all-site counts are left off the tabs.
        html = client.get("/qa/review?show=over_standard&site_code=AC1").get_data(as_text=True)
        assert "1,234" not in html
        assert "show=open_notes&amp;site_code=AC1" in html or "site_code=AC1&amp;show=open_notes" in html


def test_site_page_includes_printable_report():
    report = dict(stats=[dict(key="e_coli_mpn_100ml", label="E. coli", unit="MPN/100 mL", n=50, first=2015, last=2025,
                              median=Decimal("120"), latest=Decimal("300"), standard=235, over=9, over_recent=4)],
                  bugs=[dict(date=date(2024, 10, 1), njis=Decimal("18"), njis_rating="Good", hgmi_genus=None,
                             hgmi_family=None, hgmi_rating=None, cpmi=None, cpmi_rating=None)],
                  visits=80, first=date(2015, 5, 1), last=date(2025, 9, 1), generated="December 2, 2026")
    hub = sample_hub()
    with patch("dashboard.data_tools.site_report", return_value=report), \
         patch("dashboard.site_hub.site_hub", return_value=hub), \
         patch("dashboard.app.get_db", return_value=MagicMock()):
        html = app.test_client().get("/site/AC1").get_data(as_text=True)
    assert 'id="site-report"' in html and "9 of 50" in html and "rating-good" in html
    assert "show=over_standard" in html


def sample_hub():
    from dashboard.site_hub import _param_tile
    tile = _param_tile("e_coli_mpn_100ml", "E. coli", "MPN/100 mL",
                       [(date(2024, 6, 1), Decimal("120")), (date(2025, 6, 1), Decimal("300"))])
    site = dict(site_code="AC1", waterbody="Assunpink Creek", description="Below the dam", latitude=40.2,
                longitude=-74.6, is_active=True, habitat_type="Low Gradient", municipalities=["Hamilton"],
                subwatersheds=[], property_type=None, notes=None, walking_directions=None, parking_details=None,
                water_access=None, environmental_hazards=None)
    visits = [dict(visit_id=7, sample_date=date(2025, 6, 1), sample_time=None, sample_code=None, method="BACT",
                   chemistry=False, bacteria=True, biology=False, habitat=False, open_notes=1)]
    return dict(site=site, params=[tile], chart=[dict(key=tile["key"], label=tile["label"], unit=tile["unit"],
                standard=tile["standard"], series=tile["series"])], visits=visits, bugs=[], people=[],
                years=[2025], visit_count=1, first=date(2024, 6, 1), last=date(2025, 6, 1), over_total=1, days_since=40)


def test_site_hub_page_shows_tiles_tabs_and_visits():
    with patch("dashboard.data_tools.site_report", return_value=None), \
         patch("dashboard.site_hub.site_hub", return_value=sample_hub()), \
         patch("dashboard.app.get_db", return_value=MagicMock()):
        html = app.test_client().get("/site/AC1").get_data(as_text=True)
    assert 'data-param="e_coli_mpn_100ml"' in html and "Over 235" in html  # latest 300 > 235
    assert 'role="tab"' in html and 'id="panel-visits"' in html and "/visits/7" in html
    assert "1 open note" in html and "Jun 1, 2025" in html and "Loading" not in html


def test_unknown_site_is_a_friendly_404():
    with patch("dashboard.site_hub.site_hub", return_value=None), \
         patch("dashboard.app.get_db", return_value=MagicMock()):
        r = app.test_client().get("/site/NOPE")
    assert r.status_code == 404 and b"find site NOPE" in r.data


def test_sparkline_scales_points_into_the_box():
    from dashboard.site_hub import sparkline
    sp = sparkline([(date(2024, 1, 1), 1), (date(2024, 7, 1), 3), (date(2025, 1, 1), 2)], standard=2.5)
    xs = [float(p.split(",")[0]) for p in sp["points"].split()]
    assert xs[0] == 3 and xs[-1] == 157 and sp["std_y"] is not None
    assert sparkline([(date(2024, 1, 1), 1)]) is None


def test_export_page_offers_workbook_layout():
    html = app.test_client().get("/export").get_data(as_text=True)
    assert "Master workbook layout" in html and "/export/workbook.csv" in html


def test_downloads_page_lists_every_download(monkeypatch):
    html = app.test_client().get("/export").get_data(as_text=True)
    assert "<h1>Downloads</h1>" in html and "Other downloads" in html
    for href in ("/reports/completeness", "/qa/review", "/data", "/reports/training", "/explore"):
        assert f'href="{href}"' in html, href
    monkeypatch.setenv("PUBLIC_DEMO_MODE", "true")
    html = app.test_client().get("/export").get_data(as_text=True)
    assert 'href="/qa/review"' not in html and 'href="/reports/training"' not in html
    assert 'href="/reports/completeness"' in html


def test_methods_page_carries_the_definitions():
    cur = MagicMock()
    cur.fetchall.side_effect = [[("Exceedance", "Exceeds regulatory threshold")],
                                [("Provisional", "Not final", "quality_status"), ("Odd", "", None)]]
    conn = MagicMock()
    conn.cursor.return_value = cur
    with patch("dashboard.app.get_db", return_value=conn), \
         patch("dashboard.app.read_method_rows", return_value=[]):
        html = app.test_client().get("/methods").get_data(as_text=True)
    assert 'id="data-conditions"' in html and "Duplicate?" in html
    assert "Exceeds regulatory threshold" in html
    assert "Data Conditions: quality status" in html and "Data Conditions: other" in html


def test_sidebar_has_one_data_quality_entry(monkeypatch):
    with patch("dashboard.app.get_db", side_effect=Exception("down")):
        html = app.test_client().get("/sites").get_data(as_text=True)
    assert html.count('href="/qa"') == 1 and "Quality overview" not in html and "Edit history" not in html
    assert ">Downloads<" in html
    monkeypatch.setenv("PUBLIC_DEMO_MODE", "true")
    with patch("dashboard.app.get_db", side_effect=Exception("down")):
        html = app.test_client().get("/sites").get_data(as_text=True)
    assert 'href="/qa"' in html  # public: Data quality opens on completeness
    assert app.test_client().get("/qa").headers["Location"].endswith("/reports/completeness")
