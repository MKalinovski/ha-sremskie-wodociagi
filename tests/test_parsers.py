"""Parser + login-payload tests for the Śremskie Wodociągi eBOK client.

Run standalone (no pytest needed):  python -m tests.test_parsers
Or with pytest:                      pytest integrations/sremskie_wodociagi/tests
"""
from __future__ import annotations

import json
import pathlib
import sys
from datetime import date

# Import api.py directly (stdlib-only) without triggering the HA package __init__.
_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "custom_components" / "sremskie_wodociagi"))

import base64  # noqa: E402

from api import (  # noqa: E402
    INVOICE_FIELDS,
    METER_FIELDS,
    SremData,
    balance_from_values,
    build_login_payload,
    find_region_ajax_id,
    invoice_from_row,
    meter_from_row,
    parse_date,
    parse_pl_number,
    _extract_redirect_url,
    _extract_session,
    _find_nav_link,
)

_FIXTURES = pathlib.Path(__file__).parent / "fixtures"


def _load(name: str) -> str:
    return (_FIXTURES / name).read_text(encoding="utf-8")


def test_parse_pl_number() -> None:
    assert parse_pl_number("5,00") == 5.0
    assert parse_pl_number("123,50") == 123.5
    assert parse_pl_number("1\xa0234,56 zł") == 1234.56
    assert parse_pl_number("20 Φ") == 20.0
    assert parse_pl_number(None) is None


def test_build_login_payload() -> None:
    html = _load("login_page.html")
    path, body = build_login_payload(html, "myuser", "mypass")

    assert path == "/ords/wwv_flow.accept?p_context=e/logowanie/1623388291819"
    assert body["p_flow_id"] == "150"
    assert body["p_flow_step_id"] == "102"
    assert body["p_instance"] == "1623388291819"
    assert body["p_request"] == "P102_ZALOGUJ"
    assert body["p_page_submission_id"] == "SALT123"

    payload = json.loads(body["p_json"])
    assert payload["salt"] == "SALT123"
    assert payload["pageItems"]["protected"] == "PROTECTED_BLOB"
    items = {it["n"]: it for it in payload["pageItems"]["itemsToSubmit"]}

    # Username/password injected.
    assert items["P102_USERNAME"]["v"] == "myuser"
    assert items["P102_PASSWORD"]["v"] == "mypass"
    # Protected items carry their per-item checksum from the following blank input.
    assert items["P102_AUTENTI_STATUS"]["ck"] == "CK_AUTENTI"
    assert items["P102_NAZWA"]["ck"] == "CK_NAZWA"
    assert items["P102_WLASCICIEL"]["ck"] == "CK_WLASCICIEL"
    # Non-protected items carry no checksum.
    assert "ck" not in items["P102_HTTP"]
    assert "ck" not in items["P102_USERNAME"]
    assert items["P102_HTTP"]["v"] == "https:"


def test_meter_from_row() -> None:
    # A wodomierze region value-array in APEX model field order (sanitized,
    # mirrors the live fetchedData.values layout).
    row = [
        "108064", "javascript:...", "TEST12345", "Testowo, Testowa 1/2",
        "2026-07-10", "5,00", "1,00", None, None, None, "2030-11-30", None,
        "Stan baterii", None, "Zwykły", "js", "js", "js", "js", "js", "20", "Firmowy",
    ]
    assert len(row) == len(METER_FIELDS)
    meter = meter_from_row(row)
    assert meter.number == "TEST12345"
    assert meter.reading_m3 == 5.0
    assert meter.consumption_m3 == 1.0
    assert meter.last_reading_date == "2026-07-10"
    assert meter.alarm == "Stan baterii"
    assert meter.legalization_expiry == "2030-11-30"
    assert meter.location == "Testowo, Testowa 1/2"
    assert meter.has_alarm is True
    # No alarm -> has_alarm False
    row_no_alarm = list(row)
    row_no_alarm[12] = None
    assert meter_from_row(row_no_alarm).has_alarm is False


def _inv_row(date, number, kwota, due, to_pay, status):
    row = [""] * len(INVOICE_FIELDS)
    idx = {f: i for i, f in enumerate(INVOICE_FIELDS)}
    row[idx["RRROZRACH_DATA_DOK"]] = date
    row[idx["RRROZRACH_NR_DOK"]] = number
    row[idx["KWOTA"]] = kwota
    row[idx["RRROZRACH_TERMIN_PLAT"]] = due
    row[idx["RRROZRACH_KWOTA_DO_ROZL"]] = to_pay
    row[idx["STATUS"]] = status
    return row


def test_invoice_from_row() -> None:
    inv = invoice_from_row(
        _inv_row("2026-06-11", "R/2026/51701", "   21,37", "2026-06-28", "   0,00", "Z")
    )
    assert inv.issue_date == "2026-06-11"
    assert inv.number == "R/2026/51701"
    assert inv.gross_amount == 21.37
    assert inv.due_date == "2026-06-28"
    assert inv.amount_due == 0.0
    assert inv.paid is True

    unpaid = invoice_from_row(
        _inv_row("2026-07-11", "R/2026/60000", "30,00", "2026-07-28", "30,00", "N")
    )
    assert unpaid.paid is False


def test_invoice_from_row_extracts_download_params() -> None:
    # A sanitized excerpt of the real "Pobierz" column, as it looks *after*
    # json.loads() has already resolved the JSON-level \u escapes (real '/'
    # and '&', but hash/p_token/sid stay single-percent-encoded as %3D/%26 —
    # that's the query string APEX embeds inside the dialog's p45_data param).
    pobierz_field = (
        "javascript:apex.theme42.dialog('/ords/r/ebok/e/podglad_pliku"
        "?p45_data=.%2Fplik2%3Fhash%3D0000000000000000000000001"
        "%26p_token%3DAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
        "%26sid%3DBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB"
        "&clear=80')"
    )
    row = _inv_row("2026-06-11", "R/2026/51701", "21,37", "2026-06-28", "0,00", "Z")
    row.append(pobierz_field)
    inv = invoice_from_row(row)
    assert inv.download_hash == "0000000000000000000000001"
    assert inv.download_p_token == "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    assert inv.download_sid == "BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB"

    no_download = invoice_from_row(
        _inv_row("2026-07-11", "R/2026/60000", "30,00", "2026-07-28", "30,00", "N")
    )
    assert no_download.download_hash is None


def test_next_payment_helpers() -> None:
    data = SremData(
        invoices=[
            invoice_from_row(_inv_row("2026-06-11", "A", "21,37", "2026-06-28", "0,00", "Z")),
            invoice_from_row(_inv_row("2026-07-11", "B", "30,00", "2026-08-15", "30,00", "N")),
            invoice_from_row(_inv_row("2026-07-12", "C", "12,50", "2026-07-31", "12,50", "N")),
        ]
    )
    assert len(data.unpaid_invoices) == 2
    assert data.total_unpaid == 42.50
    assert data.latest_invoice.number == "A"  # first row as served
    assert data.next_payment.number == "C"  # earliest due date among unpaid
    assert data.next_due_date == date(2026, 7, 31)
    assert SremData(invoices=[data.invoices[0]]).next_due_date is None  # all paid


def test_parse_date() -> None:
    assert parse_date("2026-07-31") == date(2026, 7, 31)
    assert parse_date("31.07.2026") == date(2026, 7, 31)
    assert parse_date(None) is None
    assert parse_date("2026-02-31") is None  # impossible date


def test_balance_from_values() -> None:
    # Balance region: BALANCE_FIELDS = TYP, CZY_BEZWZGLEDNIE, WARTOSC, STAN, KLASA
    values = [["Saldo z odsetkami", "N", "0,00", None, None]]
    assert balance_from_values(values) == 0.0
    assert balance_from_values([["Saldo z odsetkami", "N", "123,45", None, None]]) == 123.45
    assert balance_from_values([]) is None


def test_find_region_ajax_id() -> None:
    region_id = "12683187438785702"
    head = base64.urlsafe_b64encode(f"REGION TYPE~~{region_id}".encode()).decode().rstrip("=")
    # In the server HTML the '/' before the HMAC is escaped as /.
    html = (
        '{"regionId":' + region_id + ','
        '"ajaxIdentifier":"' + head + '\\u002FHMAC_SIGNATURE_PART_xyz"}'
    )
    found = find_region_ajax_id(html, region_id)
    assert found == head + "/HMAC_SIGNATURE_PART_xyz"  # unescaped, ready to POST
    assert find_region_ajax_id(html, "999999") is None


def test_extract_redirect_url() -> None:
    # APEX returns the success redirect as JSON with escaped slashes.
    body = '{"redirectURL":"\\/ords\\/r\\/ebok\\/e\\/finanse?session=17406982138766"}'
    url = _extract_redirect_url(body)
    assert url == "/ords/r/ebok/e/finanse?session=17406982138766"
    assert "\\" not in url  # slashes un-escaped, no stray backslashes
    assert _extract_redirect_url("<html>not json</html>") is None


def test_nav_and_session_helpers() -> None:
    html = _load("finanse.html")
    link = _find_nav_link(html, "wodomierze")
    assert link is not None and "/e/wodomierze" in link
    assert "&" in link and "&amp;" not in link  # entities unescaped
    assert _extract_session(link) == "1623388291819"


def _run() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failures = 0
    for test in tests:
        try:
            test()
            print(f"PASS {test.__name__}")
        except AssertionError as exc:
            failures += 1
            print(f"FAIL {test.__name__}: {exc}")
    print(f"\n{len(tests) - failures}/{len(tests)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(_run())
