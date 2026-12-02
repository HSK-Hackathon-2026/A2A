"""Format conversion and extraction — CSV ↔ JSON, and amounts and dates out of receipt text.

Input
  op    csv_to_json | json_to_csv | extract
  text  (csv_to_json, extract) the source text
  rows  (json_to_csv) an array of objects
Output
  csv_to_json → {rows, columns, count}
  json_to_csv → {csv, columns, count}
  extract     → {amounts: [{value, currency, raw}], dates: [YYYY-MM-DD], total_by_currency}

The same input always gives the same output. Amounts are returned as strings, decimals kept as written.
"""
import csv
import io
import re
from decimal import Decimal, InvalidOperation

# currency words and date units as receipts write them. The Korean ones here and in the patterns below are
# data to match, not text shown to anyone
CURRENCY = {"원": "KRW", "₩": "KRW", "krw": "KRW", "$": "USD", "usd": "USD", "달러": "USD", "usdc": "USDC",
            "usdt": "USDT", "hsk": "HSK", "eth": "ETH", "€": "EUR", "eur": "EUR", "¥": "JPY", "엔": "JPY"}
_NUM = r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?"
_AFTER = re.compile(r"(" + _NUM + r")\s*(원|달러|엔|USDC|USDT|USD|KRW|HSK|ETH|EUR)(?![A-Za-z])", re.I)
_BEFORE = re.compile(r"([$₩€¥])\s*(" + _NUM + r")")
_DATES = [
    (re.compile(r"(?<!\d)(\d{4})[-./](\d{1,2})[-./](\d{1,2})(?!\d)"), (1, 2, 3)),
    (re.compile(r"(\d{4})\s*년\s*(\d{1,2})\s*월\s*(\d{1,2})\s*일"), (1, 2, 3)),
    (re.compile(r"(?<!\d)(\d{1,2})/(\d{1,2})/(\d{4})(?!\d)"), (3, 1, 2)),
]


def _decimal(text):
    try:
        return Decimal(text.replace(",", ""))
    except InvalidOperation:
        return None


def _csv_to_json(text):
    reader = csv.DictReader(io.StringIO(text.strip()))
    columns = [c.strip() for c in reader.fieldnames or []]
    rows = [{(k or "").strip(): (v or "").strip() for k, v in row.items() if k is not None} for row in reader]
    return {"rows": rows, "columns": columns, "count": len(rows)}


def _json_to_csv(rows):
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        return {"error": "rows must be an array of objects"}
    columns = []
    for r in rows:
        for k in r:
            if k not in columns:
                columns.append(k)
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=columns, lineterminator="\n")
    writer.writeheader()
    for r in rows:
        writer.writerow({k: "" if r.get(k) is None else r.get(k) for k in columns})
    return {"csv": out.getvalue(), "columns": columns, "count": len(rows)}


def _extract(text):
    found = []
    for m in _AFTER.finditer(text):
        found.append((m.start(), m.group(1), CURRENCY[m.group(2).lower()], m.group(0)))
    for m in _BEFORE.finditer(text):
        found.append((m.start(), m.group(2), CURRENCY[m.group(1)], m.group(0)))
    amounts, totals = [], {}
    for _pos, num, cur, raw in sorted(found):
        value = _decimal(num)
        if value is None:
            continue
        amounts.append({"value": format(value, "f"), "currency": cur, "raw": raw.strip()})
        totals[cur] = totals.get(cur, Decimal(0)) + value
    dates = []
    for pattern, (y, mo, d) in _DATES:
        for m in pattern.finditer(text):
            year, month, day = int(m.group(y)), int(m.group(mo)), int(m.group(d))
            if 1 <= month <= 12 and 1 <= day <= 31:
                iso = f"{year:04d}-{month:02d}-{day:02d}"
                if iso not in dates:
                    dates.append(iso)
    return {"amounts": amounts, "dates": sorted(dates),
            "total_by_currency": {k: format(v, "f") for k, v in sorted(totals.items())}}


def run(input):
    op = input.get("op")
    if op == "csv_to_json":
        return _csv_to_json(str(input.get("text", "")))
    if op == "json_to_csv":
        return _json_to_csv(input.get("rows"))
    if op == "extract":
        return _extract(str(input.get("text", "")))
    return {"error": "op must be one of csv_to_json, json_to_csv, extract"}
