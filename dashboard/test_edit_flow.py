from dashboard import edit_flow


def test_describe_names_every_record_type():
    for table, (_key, noun, _slug) in edit_flow.RECORDS.items():
        assert edit_flow.describe(None, {"table_name": table, "action": "insert"}) == (f"Added {noun}", [])
        assert edit_flow.describe(None, {"table_name": table, "action": "delete"}) == (f"Deleted {noun}", [])


def test_describe_falls_back_for_other_tables():
    assert edit_flow.describe(None, {"table_name": "site_note", "action": "delete"}) == ("Deleted site note", [])


def test_plain_drops_trailing_zeros():
    from decimal import Decimal
    assert edit_flow.plain(Decimal("25.00")) == "25"
    assert edit_flow.plain(Decimal("0.50")) == "0.5"
