from pathlib import Path

from regon_mcp import parse

FIXTURES = Path(__file__).parent / "fixtures"


def _load(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def test_parse_search_results_maps_fields():
    rows = parse.parse_search_results(_load("search_result.xml"))
    assert len(rows) == 1
    row = rows[0]
    assert row["regon"] == "000331501"
    assert row["nip"] == "5261040567"
    assert row["name"] == "PRZYKLADOWA SPOLKA AKCYJNA"
    assert row["postal_code"] == "00925"
    assert row["type"] == "P"
    assert row["type_label"] == "legal person"
    # Empty elements become None, not "".
    assert row["unit_number"] is None
    assert row["nip_status"] is None


def test_parse_search_results_empty():
    assert parse.parse_search_results("") == []


def test_parse_report_snake_cases_tags():
    rows = parse.parse_report(_load("full_report.xml"))
    assert len(rows) == 1
    row = rows[0]
    assert row["praw_regon9"] == "000331501"
    assert row["praw_nazwa"] == "PRZYKLADOWA SPOLKA AKCYJNA"
    assert row["praw_ad_siedz_kod_pocztowy"] == "00925"


def test_dtd_is_refused():
    import pytest

    from regon_mcp.errors import RegonProtocolError
    from regon_mcp.parse import parse_search_results

    with pytest.raises(RegonProtocolError):
        parse_search_results('<!DOCTYPE root [<!ENTITY a "b">]><root><dane><Nazwa>&a;</Nazwa></dane></root>')


def test_row_count_and_field_length_are_bounded():
    import pytest

    from regon_mcp.errors import RegonProtocolError
    from regon_mcp.parse import parse_search_results

    long_name = "x" * 10_000
    (row,) = parse_search_results(f"<root><dane><Nazwa>{long_name}</Nazwa></dane></root>")
    assert len(row["name"]) == 2000
    with pytest.raises(RegonProtocolError):
        parse_search_results("<root>" + "<dane><Nip>1</Nip></dane>" * 2001 + "</root>")
