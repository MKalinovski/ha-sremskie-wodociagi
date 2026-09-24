# Śremskie Wodociągi eBOK — Home Assistant integration

Pulls water-meter data from the **Śremskie Wodociągi** customer portal
([ebok.sremskiewodociagi.pl](https://ebok.sremskiewodociagi.pl)) into Home Assistant.

> Unofficial, not affiliated with Śremskie Wodociągi. The portal is an Oracle APEX
> app with no public API — this logs in with your eBOK credentials and scrapes the
> same pages you see in the browser. Use at your own risk.

## Sensors

Per water meter (device named `Wodomierz <number>`):

| Sensor | Unit | Notes |
|--------|------|-------|
| **Meter reading** (Stan) | m³ | `total_increasing` cumulative index → usable in the **Energy dashboard → Water** |
| **Consumption** (Zużycie) | m³ | Usage reported for the latest reading |
| **Alarm** | — | Diagnostic; meter alarm text (e.g. "Stan baterii") or `OK` |

Account-level sensors:

| Sensor | Unit | Notes |
|--------|------|-------|
| **Balance** | PLN | "Saldo z odsetkami ogółem" |
| **Next payment** | PLN | Total unpaid; attributes: nearest due date, amount, invoice number, unpaid count |
| **Last invoice** | PLN | Latest invoice gross amount; attributes: number, issue/due dates, status, and an `invoices` list of the last ~12 |

Attributes on the meter sensors include the meter number, last reading date and
legalization-expiry date. Data is polled every 12 hours.

### Water dashboard

Add **Meter reading** as a water source in **Settings → Dashboards → Energy → Water
consumption**.

## Installation

**HACS (custom repository):** add this repo as an *Integration*, install, restart HA.

**Manual:** copy `custom_components/sremskie_wodociagi` into your HA
`config/custom_components/` and restart.

Then **Settings → Devices & Services → Add Integration → Śremskie Wodociągi eBOK**
and sign in with your eBOK identifier/e-mail and password.

## Testing your credentials without Home Assistant

The client is dependency-free stdlib and can be run directly:

```bash
cd custom_components/sremskie_wodociagi
python api.py --username your-id --password 'secret'
# or: SREM_USERNAME=... SREM_PASSWORD=... python api.py
```

It prints the balance and meter readings it can see.

## How it works

The portal is **Oracle APEX** (ORDS), a fully client-rendered app — there is no
plain HTML to scrape, so two things are replayed:

1. **Login** — `GET /ords/r/ebok/e/logowanie` yields a per-load `p_instance`, salt,
   "protected" blob and per-item checksums; those are POSTed back to
   `wwv_flow.accept` as a `p_json` with the username/password injected.
2. **Data** — the meter and balance regions are lazy-loaded APEX *Cards* regions:
   the page HTML is just an empty template, and the rows are fetched by a
   `wwv_flow.ajax` call. The integration replays that call (using each region's
   signed `ajaxIdentifier` from the page) and reads the JSON
   `regions[0].fetchedData.values` matrix, mapping columns by the APEX model's
   field order.

APEX regenerates session tokens, checksums and `ajaxIdentifier`s on every load,
and region ids / column order can change if the portal is rebuilt — if login or
data fetch breaks, start with `custom_components/sremskie_wodociagi/api.py` and the
tests in `tests/`. The region ids and column orders are captured as constants near
the top of `api.py`.
