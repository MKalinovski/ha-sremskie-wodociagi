"""Standalone client + parsers for the Śremskie Wodociągi eBOK (Python stdlib only).

The portal at https://ebok.sremskiewodociagi.pl is an **Oracle APEX** application
(ORDS). Two things had to be reverse-engineered from the live site:

1. **Login** — a ``wwv_flow.accept`` form submission. ``GET /ords/r/ebok/e/logowanie``
   yields a per-load ``p_instance``, salt (= p_page_submission_id), a "protected"
   blob and per-item checksums; those are replayed in a ``p_json`` POST with the
   username/password injected.

2. **Data** — the meter and balance regions are APEX *Cards* regions with
   ``lazyLoading`` enabled: the server HTML only contains an empty template, and
   the actual rows are fetched client-side via ``wwv_flow.ajax`` and rendered by
   JavaScript. So we replay those region fetches too: each page carries the
   region's signed ``ajaxIdentifier`` (base64 ``REGION TYPE~~<regionId>`` + HMAC),
   which we POST back to get a JSON ``fetchedData.values`` matrix. Column order is
   the APEX model's field order (captured below).

No Home Assistant imports here — run ``python api.py --username ... --password ...``
to validate credentials and scraping without a running HA instance.
"""
from __future__ import annotations

import base64
import html as _html
import http.client as httplib
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import date
from html.parser import HTMLParser
from http.cookies import SimpleCookie
from urllib.parse import urlencode, urljoin, urlparse

_LOGGER = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://ebok.sremskiewodociagi.pl"
LOGIN_PATH = "/ords/r/ebok/e/logowanie"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"
)

_VOID_TAGS = frozenset(
    {
        "area", "base", "br", "col", "embed", "hr", "img", "input",
        "link", "meta", "param", "source", "track", "wbr",
    }
)

# --- Region identifiers + column order (captured from the live APEX models) --- #
WODOMIERZE_REGION_ID = "12683187438785702"
BALANCE_REGION_ID = "663021778266211201"
INVOICES_REGION_ID = "336476427273993756"

# Field order of the invoices Cards region (R_LISTA_FAKTUR_I_ZAPLAT_80).
INVOICE_FIELDS = (
    "RRROZRACH_ID", "RRROZRACH_DATA_DOK", "UNIPODKLASA_NAZWA", "RRROZRACH_NR_DOK",
    "KWOTA", "RRROZRACH_TERMIN_PLAT", "OPIS_POZYCJI", "ODSETKI",
    "RRROZRACH_KWOTA_DO_ROZL", "STATUS", "STATUS_WWW", "INFPUNKT_SYMBOL",
)

# Field order of the wodomierze Cards region (R_AKTYWNE_WODOMIERZE_20).
METER_FIELDS = (
    "INFSIECINSTAL_ID", "URL_POKAZ", "GZKWODOMIERZ_NRFABR", "MIEJSCE",
    "DATA_OSTATNIEGO_STANU", "STAN", "ZUZYCIE", "SPRZEZONY", "STAN_SPRZEZONEGO",
    "ZUZYCIE_SPRZEZONEGO", "INFSIECELEMENT_DATADELEGAL", "GZKWODOMIERZ_NRSPRZEZ",
    "GZKCONST_ALARM_RODZ_V", "GZKCONST_ALARM_RODZ_V_SP", "TYP_INSTALACJI",
    "URL_DODAJ", "URL_ALARMY", "URL_ROZLICZENIA", "URL_RYCZALTY", "URL_LOKALIZACJA",
    "GZKWODOMIERZ_PRZEKROJ", "GZKWODOMIERZ_CZYPRYWATNY",
)
# Field order of the balance Cards region (R_LISTA_BIEZACE_SALDO_80).
BALANCE_FIELDS = ("TYP", "CZY_BEZWZGLEDNIE", "WARTOSC", "STAN", "KLASA")


class SremError(Exception):
    """Base error for the Śremskie Wodociągi client."""


class SremAuthError(SremError):
    """Login was rejected (wrong identifier / password)."""


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #
@dataclass
class WaterMeter:
    """A single water meter (wodomierz)."""

    number: str
    reading_m3: float | None = None  # "Stan" – cumulative meter index
    consumption_m3: float | None = None  # "Zużycie"
    last_reading_date: str | None = None  # "Data ostatniego stanu"
    alarm: str | None = None  # "Alarm", e.g. "Stan baterii"
    legalization_expiry: str | None = None  # "Data delegalizacji"
    location: str | None = None

    @property
    def has_alarm(self) -> bool:
        return bool(self.alarm and self.alarm.strip() not in {"", "-", "Brak"})


@dataclass
class Invoice:
    """A single invoice / receivable from the finanse page."""

    issue_date: str | None = None  # RRROZRACH_DATA_DOK (YYYY-MM-DD)
    number: str | None = None  # RRROZRACH_NR_DOK
    gross_amount: float | None = None  # KWOTA
    due_date: str | None = None  # RRROZRACH_TERMIN_PLAT
    amount_due: float | None = None  # RRROZRACH_KWOTA_DO_ROZL
    status: str | None = None  # STATUS ("Z" = paid)
    download_hash: str | None = None  # GET /ords/plik2?hash=&p_token=&sid= (the PDF)
    download_p_token: str | None = None
    download_sid: str | None = None

    @property
    def paid(self) -> bool:
        if self.amount_due is not None:
            return self.amount_due <= 0
        return str(self.status).strip().upper() == "Z"


def _date_key(value: str | None) -> tuple[int, int, int]:
    """Sortable key for a date string in YYYY-MM-DD or DD.MM.YYYY form."""
    if value:
        match = re.match(r"(\d{4})-(\d{2})-(\d{2})", value.strip())
        if match:
            return (int(match.group(1)), int(match.group(2)), int(match.group(3)))
        match = re.match(r"(\d{2})\.(\d{2})\.(\d{4})", value.strip())
        if match:
            return (int(match.group(3)), int(match.group(2)), int(match.group(1)))
    return (9999, 12, 31)


def parse_date(value: str | None) -> date | None:
    """Parse a YYYY-MM-DD / DD.MM.YYYY string into a ``date`` (None if absent/invalid)."""
    key = _date_key(value)
    if key == (9999, 12, 31):
        return None
    try:
        return date(*key)
    except ValueError:
        return None


@dataclass
class SremData:
    balance: float | None = None
    meters: list[WaterMeter] = field(default_factory=list)
    invoices: list[Invoice] = field(default_factory=list)

    @property
    def latest_invoice(self) -> Invoice | None:
        return self.invoices[0] if self.invoices else None

    @property
    def unpaid_invoices(self) -> list[Invoice]:
        return [inv for inv in self.invoices if not inv.paid]

    @property
    def total_unpaid(self) -> float:
        values = [i.amount_due for i in self.unpaid_invoices if i.amount_due is not None]
        return round(sum(values), 2) if values else 0.0

    @property
    def next_payment(self) -> Invoice | None:
        unpaid = self.unpaid_invoices
        return min(unpaid, key=lambda i: _date_key(i.due_date)) if unpaid else None

    @property
    def next_due_date(self) -> date | None:
        """Due date of the nearest unpaid invoice (None when everything is paid)."""
        nxt = self.next_payment
        return parse_date(nxt.due_date) if nxt else None


# --------------------------------------------------------------------------- #
# Shared parsing helpers
# --------------------------------------------------------------------------- #
def parse_pl_number(text: str | None) -> float | None:
    """'5,00' -> 5.0, '1 234,56 zł' -> 1234.56, '20 Φ' -> 20.0."""
    if not text:
        return None
    cleaned = re.sub(r"[^0-9,.\-]", "", text.replace("\xa0", "").replace(" ", ""))
    if not cleaned or cleaned in {"-", ".", ","}:
        return None
    if "," in cleaned:
        cleaned = cleaned.replace(".", "").replace(",", ".")
    try:
        return float(cleaned)
    except ValueError:
        return None


def _visible_text(html: str) -> str:
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", html)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", _html.unescape(text)).strip()


# --------------------------------------------------------------------------- #
# APEX form / page parsing
# --------------------------------------------------------------------------- #
class _FormParser(HTMLParser):
    """Collect every <input> (in document order) and the first <form action>."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.inputs: list[dict[str, str]] = []
        self.form_action: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: (v or "") for k, v in attrs}
        if tag == "form" and self.form_action is None:
            self.form_action = a.get("action")
        elif tag == "input":
            self.inputs.append(
                {
                    "name": a.get("name", ""),
                    "id": a.get("id", ""),
                    "value": a.get("value", ""),
                    "type": a.get("type", "text"),
                }
            )

    handle_startendtag = handle_starttag


def _parse_inputs(html: str) -> tuple[list[dict[str, str]], dict[str, str], dict[str, str]]:
    parser = _FormParser()
    parser.feed(html)
    by_id = {i["id"]: i["value"] for i in parser.inputs if i["id"]}
    by_name = {i["name"]: i["value"] for i in parser.inputs if i["name"]}
    return parser.inputs, by_id, by_name


def _item_checksum(inputs: list[dict[str, str]], name: str) -> str | None:
    """A protected item's ck sits in the unnamed/id-less input right after it."""
    for idx, inp in enumerate(inputs):
        if inp["name"] == name:
            nxt = inputs[idx + 1] if idx + 1 < len(inputs) else None
            if nxt and not nxt["name"] and not nxt["id"]:
                return nxt["value"]
    return None


# --------------------------------------------------------------------------- #
# Login form parsing / p_json building
# --------------------------------------------------------------------------- #
@dataclass
class _LoginForm:
    accept_url: str
    flow_id: str
    step_id: str
    instance: str
    page_submission_id: str
    protected: str
    row_version: str
    items: list[dict[str, str]]
    username_item: str
    password_item: str


def _parse_login_form(html: str, base_url: str) -> _LoginForm:
    parser = _FormParser()
    parser.feed(html)
    inputs = parser.inputs
    by_name = {i["name"]: i["value"] for i in inputs if i["name"]}
    by_id = {i["id"]: i["value"] for i in inputs if i["id"]}

    action = parser.form_action or ""
    ctx_match = re.search(r"p_context=([^\"'&]+)", action)
    if not ctx_match:
        raise SremError("APEX login form action / p_context not found")
    p_context = _html.unescape(ctx_match.group(1))
    accept_url = urljoin(base_url + "/ords/", "wwv_flow.accept?p_context=" + p_context)
    accept_path = accept_url[len(base_url):] if accept_url.startswith(base_url) else accept_url

    step_id = by_name.get("p_flow_step_id", "")
    item_prefix = f"P{step_id}_"
    items: list[dict[str, str]] = []
    username_item = password_item = ""
    for idx, inp in enumerate(inputs):
        name = inp["name"]
        if not name.startswith(item_prefix):
            continue
        item = {"n": name, "v": inp["value"]}
        nxt = inputs[idx + 1] if idx + 1 < len(inputs) else None
        if nxt and not nxt["name"] and not nxt["id"]:
            item["ck"] = nxt["value"]
        items.append(item)
        if inp["type"] == "password" or name.endswith("_PASSWORD"):
            password_item = name
        elif name.endswith("_USERNAME") or (inp["type"] == "text" and not username_item):
            username_item = name

    salt = by_name.get("p_page_submission_id") or by_id.get("pSalt", "")
    return _LoginForm(
        accept_url=accept_path,
        flow_id=by_name.get("p_flow_id", ""),
        step_id=step_id,
        instance=by_name.get("p_instance", ""),
        page_submission_id=salt,
        protected=by_id.get("pPageItemsProtected", ""),
        row_version=by_id.get("pPageItemsRowVersion", ""),
        items=items,
        username_item=username_item,
        password_item=password_item,
    )


def build_login_payload(
    html: str, username: str, password: str, base_url: str = DEFAULT_BASE_URL
) -> tuple[str, dict[str, str]]:
    """Return (accept_path, urlencodable body dict) for the login POST."""
    form = _parse_login_form(html, base_url)
    if not form.username_item or not form.password_item:
        raise SremError("Could not locate username/password fields on the login page")

    overrides = {form.username_item: username, form.password_item: password}
    items_to_submit = []
    for item in form.items:
        entry = {"n": item["n"], "v": overrides.get(item["n"], item["v"])}
        if "ck" in item:
            entry["ck"] = item["ck"]
        items_to_submit.append(entry)

    p_json = {
        "pageItems": {
            "itemsToSubmit": items_to_submit,
            "protected": form.protected,
            "rowVersion": form.row_version,
            "formRegionChecksums": [],
        },
        "salt": form.page_submission_id,
    }
    body = {
        "p_flow_id": form.flow_id,
        "p_flow_step_id": form.step_id,
        "p_instance": form.instance,
        "p_debug": "",
        "p_request": f"P{form.step_id}_ZALOGUJ",
        "p_reload_on_submit": "S",
        "p_page_submission_id": form.page_submission_id,
        "p_json": json.dumps(p_json, ensure_ascii=False, separators=(",", ":")),
    }
    return form.accept_url, body


# --------------------------------------------------------------------------- #
# APEX region data fetch (lazy-loaded Cards regions)
# --------------------------------------------------------------------------- #
def find_region_ajax_id(html: str, region_id: str) -> str | None:
    """Locate a region's signed ajaxIdentifier in the page.

    A data-fetch identifier is ``base64("REGION TYPE~~<regionId>") + "/" + hmac``;
    the head (before the first '/') decodes to exactly that marker.
    """
    want = f"REGION TYPE~~{region_id}".encode()
    for match in re.finditer(r'"ajaxIdentifier"\s*:\s*"([^"]+)"', html):
        # The '/' separating the base64 marker from the HMAC is JSON-escaped
        # as / in the server HTML — restore it before splitting.
        ident = match.group(1).replace("\\u002F", "/").replace("\\u002f", "/")
        head = ident.split("/", 1)[0]
        try:
            decoded = base64.urlsafe_b64decode(head + "=" * (-len(head) % 4))
        except Exception:  # noqa: BLE001 - malformed candidate, skip it
            continue
        if decoded == want:
            return ident
    return None


def meter_from_row(row: list) -> WaterMeter:
    """Map a wodomierze region value-array to a WaterMeter."""
    data = dict(zip(METER_FIELDS, row))
    return WaterMeter(
        number=str(data.get("GZKWODOMIERZ_NRFABR") or "").strip(),
        reading_m3=parse_pl_number(data.get("STAN")),
        consumption_m3=parse_pl_number(data.get("ZUZYCIE")),
        last_reading_date=data.get("DATA_OSTATNIEGO_STANU") or None,
        alarm=data.get("GZKCONST_ALARM_RODZ_V") or None,
        legalization_expiry=data.get("INFSIECELEMENT_DATADELEGAL") or None,
        location=data.get("MIEJSCE") or None,
    )


def balance_from_values(values: list) -> float | None:
    """Map the balance region value-arrays to the total balance (WARTOSC)."""
    rows = [dict(zip(BALANCE_FIELDS, row)) for row in values]
    for row in rows:
        if "odsetkami" in str(row.get("TYP", "")).lower():
            return parse_pl_number(row.get("WARTOSC"))
    return parse_pl_number(rows[0].get("WARTOSC")) if rows else None


_UESCAPE_RE = re.compile(r"\\u([0-9A-Fa-f]{4})")
# The "Pobierz" (download) action embeds a *doubly* percent-encoded query
# string (APEX renders a JS string literal with \u escapes for the '/' etc.,
# itself carrying single-percent-encoded query params) inside one of the
# row's extra columns beyond INVOICE_FIELDS — e.g.
# "...podglad_pliku?p45_data=.%2Fplik2%3Fhash%3D<hash>%26p_token%3D<token>%26sid%3D<sid>...".
# Search the whole row rather than a hardcoded index: the column position of
# this field isn't part of the documented model and could drift.
_PLIK2_RE = re.compile(r"hash%3D([0-9]+).*?p_token%3D([0-9A-Fa-f]+).*?sid%3D([0-9A-Fa-f]+)")


def _find_download_params(row: list) -> tuple[str, str, str] | None:
    row_text = " ".join(str(v) for v in row if v)
    decoded = _UESCAPE_RE.sub(lambda m: chr(int(m.group(1), 16)), row_text)
    match = _PLIK2_RE.search(decoded)
    return (match.group(1), match.group(2), match.group(3)) if match else None


def invoice_from_row(row: list) -> Invoice:
    """Map an invoices region value-array to an Invoice."""
    data = dict(zip(INVOICE_FIELDS, row))
    download = _find_download_params(row)
    return Invoice(
        issue_date=data.get("RRROZRACH_DATA_DOK") or None,
        number=data.get("RRROZRACH_NR_DOK") or None,
        gross_amount=parse_pl_number(data.get("KWOTA")),
        due_date=data.get("RRROZRACH_TERMIN_PLAT") or None,
        amount_due=parse_pl_number(data.get("RRROZRACH_KWOTA_DO_ROZL")),
        status=(str(data.get("STATUS")).strip() or None) if data.get("STATUS") else None,
        download_hash=download[0] if download else None,
        download_p_token=download[1] if download else None,
        download_sid=download[2] if download else None,
    )


# Backwards-compatible name used by older callers/tests.
def parse_balance(html: str) -> float | None:
    text = _visible_text(html)
    for label in ("Saldo z odsetkami ogółem", "Saldo z odsetkami", "Bieżące saldo ogółem"):
        match = re.search(rf"{label}\s*(-?[\d .,]+z[łl])", text, re.IGNORECASE)
        if match:
            return parse_pl_number(match.group(1))
    return None


# --------------------------------------------------------------------------- #
# HTTP client
# --------------------------------------------------------------------------- #
class SremClient:
    """Blocking Śremskie Wodociągi eBOK client. Call ``fetch()`` from an executor."""

    def __init__(
        self,
        username: str,
        password: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: int = 30,
    ) -> None:
        self.username = username
        self.password = password
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._host = urlparse(self.base_url).hostname or ""
        self._https = urlparse(self.base_url).scheme != "http"
        self._cookies: dict[str, str] = {}

    def _connect(self) -> httplib.HTTPConnection:
        if self._https:
            return httplib.HTTPSConnection(self._host, timeout=self.timeout)
        return httplib.HTTPConnection(self._host, timeout=self.timeout)

    def _cookie_header(self) -> str:
        return "; ".join(f"{k}={v}" for k, v in self._cookies.items())

    def _store_cookies(self, response: httplib.HTTPResponse) -> None:
        for header in response.headers.get_all("Set-Cookie") or []:
            jar = SimpleCookie()
            jar.load(header)
            for key, morsel in jar.items():
                self._cookies[key] = morsel.value

    def _raw(
        self, method: str, path: str, body: str | None = None
    ) -> tuple[int, dict[str, str], str]:
        conn = self._connect()
        try:
            headers = {
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/json,*/*",
            }
            if self._cookies:
                headers["Cookie"] = self._cookie_header()
            if body is not None:
                headers["Content-Type"] = "application/x-www-form-urlencoded"
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            self._store_cookies(response)
            data = response.read().decode("utf-8", "replace")
            return response.status, {k.lower(): v for k, v in response.getheaders()}, data
        finally:
            conn.close()

    def _raw_bytes(self, method: str, path: str) -> tuple[int, bytes]:
        conn = self._connect()
        try:
            headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
            if self._cookies:
                headers["Cookie"] = self._cookie_header()
            conn.request(method, path, headers=headers)
            response = conn.getresponse()
            self._store_cookies(response)
            return response.status, response.read()
        finally:
            conn.close()

    def download_invoice(self, invoice: Invoice) -> bytes:
        """Fetch one invoice's PDF. Must be called after ``login()``/``fetch()``
        on this same client so the session cookie is still set."""
        if not (invoice.download_hash and invoice.download_p_token and invoice.download_sid):
            raise SremError(f"Invoice {invoice.number!r} has no download parameters")
        path = (
            "/ords/plik2"
            f"?hash={invoice.download_hash}"
            f"&p_token={invoice.download_p_token}"
            f"&sid={invoice.download_sid}"
        )
        status, data = self._raw_bytes("GET", path)
        if status != 200:
            raise SremError(f"GET {path} returned status {status}")
        return data

    def _get(self, path: str, max_redirects: int = 6) -> tuple[str, str]:
        for _ in range(max_redirects):
            status, headers, body = self._raw("GET", path)
            if status in (301, 302, 303, 307, 308):
                location = headers.get("location")
                if not location:
                    raise SremError(f"Redirect without Location for {path}")
                path = self._to_path(location)
                continue
            if status != 200:
                raise SremError(f"GET {path} returned status {status}")
            return path, body
        raise SremError(f"Too many redirects for {path}")

    def _to_path(self, url: str) -> str:
        url = _html.unescape(url).replace("\\/", "/").strip()
        if url.startswith("http"):
            parsed = urlparse(url)
            return parsed.path + (f"?{parsed.query}" if parsed.query else "")
        if not url.startswith("/"):
            return "/ords/" + url
        return url

    # -- login ------------------------------------------------------------- #
    def login(self) -> str:
        """Authenticate and return the landing (home) page HTML."""
        _, html = self._get(LOGIN_PATH)
        accept_path, body = build_login_payload(
            html, self.username, self.password, self.base_url
        )
        status, headers, resp = self._raw("POST", accept_path, urlencode(body))

        redirect: str | None = None
        if status in (301, 302, 303):
            redirect = headers.get("location")
        if redirect is None:
            redirect = _extract_redirect_url(resp)
        if redirect is None:
            if "_USERNAME" in resp and "wwv_flow" in resp:
                raise SremAuthError("Śremskie Wodociągi rejected the credentials")
            raise SremError("Unexpected login response (no redirect)")
        if "logowanie" in redirect or "notification_msg" in redirect:
            raise SremAuthError("Śremskie Wodociągi rejected the credentials")

        final_path, landing = self._get(self._to_path(redirect))
        self._session = _extract_session(final_path)
        return landing

    # -- region data fetch ------------------------------------------------- #
    def _region_fetch(
        self,
        page_html: str,
        page_name: str,
        region_id: str,
        page_items: list[dict[str, str]] | None = None,
    ) -> list[list]:
        inputs, by_id, by_name = _parse_inputs(page_html)
        instance = by_name.get("p_instance") or by_id.get("pInstance", "")
        flow_id = by_name.get("p_flow_id") or by_id.get("pFlowId", "")
        step_id = by_name.get("p_flow_step_id") or by_id.get("pFlowStepId", "")
        ajax_id = find_region_ajax_id(page_html, region_id)
        if not ajax_id:
            raise SremError(
                f"APEX data endpoint for region {region_id} not found on {page_name}"
            )

        p_json: dict = {
            "regions": [
                {
                    "id": region_id,
                    "ajaxIdentifier": ajax_id,
                    "fetchData": {"version": 1, "firstRow": 1, "maxRows": 100},
                }
            ]
        }
        if page_items is not None:
            p_json["pageItems"] = {
                "itemsToSubmit": page_items,
                "protected": by_id.get("pPageItemsProtected", ""),
                "rowVersion": by_id.get("pPageItemsRowVersion", ""),
                "formRegionChecksums": [],
            }
            p_json["salt"] = by_name.get("p_page_submission_id") or by_id.get(
                "pPageSubmissionId", ""
            )

        body = urlencode(
            {
                "p_flow_id": flow_id,
                "p_flow_step_id": step_id,
                "p_instance": instance,
                "p_debug": "",
                "p_json": json.dumps(p_json, ensure_ascii=False, separators=(",", ":")),
            }
        )
        path = f"/ords/wwv_flow.ajax?p_context=e/{page_name}/{instance}"
        status, _headers, resp = self._raw("POST", path, body)
        if status != 200:
            raise SremError(f"Region fetch on {page_name} returned status {status}")
        try:
            data = json.loads(resp)
        except ValueError as err:
            raise SremError(f"Region fetch on {page_name} returned non-JSON") from err
        for region in data.get("regions", []):
            fetched = region.get("fetchedData") or {}
            if "values" in fetched:
                return fetched["values"]
        return []

    def _fetch_meters(self, wodomierze_html: str) -> list[WaterMeter]:
        inputs, _by_id, _by_name = _parse_inputs(wodomierze_html)
        ck = _item_checksum(inputs, "P20_INFSIECINSTAL_ID")
        item: dict[str, str] = {"n": "P20_INFSIECINSTAL_ID", "v": ""}
        if ck:
            item["ck"] = ck
        page_items = [item, {"n": "P20_PUNKTY", "v": ""}, {"n": "P20_WODOMIERZ", "v": ""}]
        values = self._region_fetch(
            wodomierze_html, "wodomierze", WODOMIERZE_REGION_ID, page_items
        )
        meters = [meter_from_row(row) for row in values]
        return [m for m in meters if m.number]

    def _fetch_balance(self, finanse_html: str) -> float | None:
        values = self._region_fetch(finanse_html, "finanse", BALANCE_REGION_ID)
        return balance_from_values(values)

    def _fetch_invoices(self, finanse_html: str) -> list[Invoice]:
        values = self._region_fetch(finanse_html, "finanse", INVOICES_REGION_ID)
        invoices = [invoice_from_row(row) for row in values]
        return [inv for inv in invoices if inv.number or inv.issue_date]

    def fetch(self) -> SremData:
        landing = self.login()

        meters: list[WaterMeter] = []
        wod_href = _find_nav_link(landing, "wodomierze")
        if wod_href:
            _, wod_html = self._get(self._to_path(wod_href))
            meters = self._fetch_meters(wod_html)

        # The landing page is the finanse home; the balance + invoice regions live
        # there. Fall back to re-fetching finanse via nav if that ever fails.
        finanse_html = landing
        balance: float | None = None
        invoices: list[Invoice] = []
        try:
            balance = self._fetch_balance(finanse_html)
            invoices = self._fetch_invoices(finanse_html)
        except SremError as err:
            _LOGGER.debug("Finanse fetch from landing failed: %s", err)
            fin_href = _find_nav_link(landing, "finanse")
            if fin_href:
                _, finanse_html = self._get(self._to_path(fin_href))
                try:
                    balance = self._fetch_balance(finanse_html)
                    invoices = self._fetch_invoices(finanse_html)
                except SremError as err2:
                    _LOGGER.debug("Finanse fetch from finanse page failed: %s", err2)

        return SremData(balance=balance, meters=meters, invoices=invoices)


def _extract_redirect_url(body: str) -> str | None:
    """Read the APEX accept response's redirect target (JSON, escaped slashes)."""
    if not body:
        return None
    try:
        parsed = json.loads(body)
    except (ValueError, TypeError):
        parsed = None
    if isinstance(parsed, dict):
        for key in ("redirectURL", "redirect", "url"):
            if parsed.get(key):
                return str(parsed[key])
    match = re.search(r'"redirectURL"\s*:\s*"([^"]+)"', body)
    if match:
        return match.group(1).replace("\\/", "/")
    return None


def _find_nav_link(html: str, page: str) -> str | None:
    match = re.search(rf'href="([^"]*\/e\/{page}[^"]*)"', html)
    return _html.unescape(match.group(1)) if match else None


def _extract_session(path: str) -> str | None:
    match = re.search(r"session=(\d+)", path)
    return match.group(1) if match else None


if __name__ == "__main__":  # pragma: no cover - manual credential check
    import argparse
    import os

    logging.basicConfig(level=logging.INFO)
    ap = argparse.ArgumentParser(description="Test the Śremskie Wodociągi eBOK client.")
    ap.add_argument("--username", default=os.environ.get("SREM_USERNAME"))
    ap.add_argument("--password", default=os.environ.get("SREM_PASSWORD"))
    args = ap.parse_args()
    if not args.username or not args.password:
        ap.error("provide --username/--password or SREM_USERNAME/SREM_PASSWORD env vars")

    client = SremClient(args.username, args.password)
    result = client.fetch()
    print(json.dumps(
        {
            "balance": result.balance,
            "total_unpaid": result.total_unpaid,
            "meters": [m.__dict__ for m in result.meters],
            "invoices": [i.__dict__ for i in result.invoices],
        },
        indent=2,
        ensure_ascii=False,
    ))
