#!/usr/bin/env python3
"""Read-only inspection of the Sandbox API, cross-referenced with the local data pack.

    python -I analysis/inspect_api.py --data-pack analize/data --dry-run     # prints the plan, no network
    python -I analysis/inspect_api.py --data-pack analize/data               # live, GET only
    python -I analysis/inspect_api.py --data-pack data-pack.zip --save-raw out/   # zip works too

Safety:
  * Every request goes through `_get()`, which only ever builds a GET (no body) and refuses
    any path that is not in READ_ONLY_PATHS or that carries a query string.
  * --dry-run performs no network I/O at all: it prints the GETs it would make and exits.
  * GROUPON_API_KEY is read from .env (or the environment) and never printed or logged;
    anything echoed passes through `_redact()`.
"""
import argparse
import csv
import io
import json
import os
import sys
import urllib.error
import urllib.request
import zipfile
from collections import Counter
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# The only paths this script will ever request. All are fetched with GET.
READ_ONLY_PATHS = ("/me", "/routing/switch", "/marks", "/soldouts/today")
# Optional discovery GETs (index / schema), only with --discover.
DISCOVERY_PATHS = ("/", "/openapi.json")

_SECRET = None


# ----------------------------------------------------------------------------- env & safety
def load_env(path):
    vals = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            vals[k.strip()] = v.strip().strip('"').strip("'")
    for k in ("GROUPON_API_KEY", "SANDBOX_BASE_URL"):
        if os.environ.get(k):
            vals[k] = os.environ[k]
    return vals


def _redact(text):
    text = str(text)
    if _SECRET:
        text = text.replace(_SECRET, "***")
    return text


def _get(base, path, key, timeout=20):
    """The one network call in this file. GET only, allow-listed path, no query string, no body."""
    allowed = READ_ONLY_PATHS + DISCOVERY_PATHS
    if path not in allowed or "?" in path or "#" in path:
        raise ValueError(f"refusing non-allow-listed path: {path!r}")
    req = urllib.request.Request(base.rstrip("/") + path, method="GET", headers={
        "Authorization": f"Bearer {key}", "X-API-Key": key, "Accept": "application/json",
        "User-Agent": "inspect-api/1.0 (read-only)"})
    assert req.get_method() == "GET" and req.data is None
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status, body = resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        status, body = e.code, e.read().decode("utf-8", "replace")
    except urllib.error.URLError as e:
        status, body = None, f"network error: {e.reason}"
    try:
        data = json.loads(body)
    except ValueError:
        data = body
    print(f"GET {path} -> {status}", file=sys.stderr)
    return status, data


# ----------------------------------------------------------------------------- data pack
def read_pack(pack):
    """Dict of table name -> list of dict rows, from a folder of CSVs or a .zip."""
    tables = {}
    if pack is None:
        return tables
    pack = Path(pack)
    if pack.is_dir():
        for p in pack.glob("*.csv"):
            with open(p, newline="", encoding="utf-8") as f:
                tables[p.stem] = list(csv.DictReader(f))
    elif zipfile.is_zipfile(pack):
        with zipfile.ZipFile(pack) as z:
            for n in z.namelist():
                if n.endswith(".csv") and not n.startswith("__MACOSX"):
                    with z.open(n) as f:
                        tables[Path(n).stem] = list(csv.DictReader(io.TextIOWrapper(f, encoding="utf-8", newline="")))
    else:
        raise SystemExit(f"--data-pack {pack}: not a folder or a zip")
    return tables


def pack_index(tables, as_of):
    mer = {r["merchant_id"]: r for r in tables.get("merchants", [])}
    reps = {r["rep_id"]: r.get("rep_name", "") for r in tables.get("reps", [])}
    auto = set()
    for r in tables.get("auto_replenish_schedules", []):
        if r["start_date"] <= as_of and (not r["end_date"] or as_of <= r["end_date"]):
            auto.add(r["deal_id"])
    # merchant refund rate: refunds_gbp / gp_gbp over the last 3 months available
    mm = {}
    for r in tables.get("merchant_months", []):
        mm.setdefault(r["merchant_id"], []).append(r)
    refund_rate = {}
    for m, rows in mm.items():
        rows = sorted(rows, key=lambda r: r["month"])[-3:]
        gp = sum(float(r["gp_gbp"] or 0) for r in rows)
        rf = sum(float(r["refunds_gbp"] or 0) for r in rows)
        refund_rate[m] = rf / gp if gp > 0 else None
    return dict(mer=mer, reps=reps, auto=auto, refund_rate=refund_rate)


# ----------------------------------------------------------------------------- summarise
def find_list(obj):
    """The list of records inside a response (top level, or the first list-valued key)."""
    if isinstance(obj, list):
        return obj, None
    if isinstance(obj, dict):
        for k in ("soldouts", "sold_outs", "items", "data", "results", "records", "deals"):
            if isinstance(obj.get(k), list):
                return obj[k], k
        for k, v in obj.items():
            if isinstance(v, list) and v and isinstance(v[0], dict):
                return v, k
    return [], None


def pick(rec, *names):
    for n in names:
        cur = rec
        ok = True
        for part in n.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                ok = False
                break
        if ok and cur not in (None, ""):
            return cur
    return None


def truthy(v):
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    if isinstance(v, dict):
        return truthy(pick(v, "active", "enabled", "on", "is_active"))
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "y", "on", "active")
    return False


def summarise_soldouts(data, idx, high_refund):
    recs, key = find_list(data)
    out = {"records_key": key, "count": len(recs)}
    if isinstance(data, dict):
        out["envelope"] = {k: v for k, v in data.items() if not isinstance(v, list)}
    if not recs:
        return out, []
    keys = Counter(k for r in recs if isinstance(r, dict) for k in r)
    out["fields"] = dict(keys)
    rows = []
    for r in recs:
        mid = pick(r, "merchant_id", "merchant.id", "merchant.merchant_id")
        did = pick(r, "deal_id", "deal.id", "deal.deal_id")
        m = idx["mer"].get(mid, {}) if mid else {}
        band = pick(r, "size_band", "band", "merchant.size_band") or m.get("size_band")
        cat = pick(r, "category", "merchant.category", "deal.category") or m.get("category")
        rep = pick(r, "rep_id", "rep", "owner_id", "owner", "merchant.rep_id") or m.get("rep_id")
        if isinstance(rep, dict):
            rep = pick(rep, "rep_id", "id", "name")
        api_auto = pick(r, "auto_replenish", "auto_replenish_active", "autoreplenish", "auto_top_up", "deal.auto_replenish")
        api_dnc = pick(r, "do_not_contact", "dnc", "merchant.do_not_contact")
        api_rr = pick(r, "refund_rate", "refund_rate_90d", "refund_rate_30d", "merchant.refund_rate", "refunds.rate")
        rr = float(api_rr) if isinstance(api_rr, (int, float, str)) and str(api_rr).replace(".", "", 1).isdigit() else None
        rows.append({
            "merchant_id": mid, "deal_id": did, "merchant_name": pick(r, "merchant_name"), "band": band,
            "category": cat, "rep": rep, "cap": pick(r, "cap"), "sold_out_at": pick(r, "sold_out_at"),
            "posted_in_channel": pick(r, "posted_in_channel"),
            "auto_api": None if api_auto is None else truthy(api_auto),
            "auto_pack": (did in idx["auto"]) if did else None,
            "dnc_api": None if api_dnc is None else truthy(api_dnc),
            "dnc_pack": (m.get("do_not_contact") == "1") if m else None,
            "refund_rate_api": rr,
            "refund_rate_pack": idx["refund_rate"].get(mid) if mid else None,
        })

    def ct(field):
        return dict(Counter(str(x[field]) for x in rows).most_common())

    out["by_band"], out["by_category"], out["by_rep"] = ct("band"), ct("category"), ct("rep")
    for f in ("auto_api", "auto_pack", "dnc_api", "dnc_pack"):
        vals = [x[f] for x in rows if x[f] is not None]
        out[f] = {"known": len(vals), "true": sum(vals)}
    for f in ("refund_rate_api", "refund_rate_pack"):
        vals = [x[f] for x in rows if x[f] is not None]
        out[f] = {"known": len(vals), f"> {high_refund:.0%}": sum(v > high_refund for v in vals)}
    caps = [float(x["cap"]) for x in rows if isinstance(x["cap"], (int, float))]
    out["cap"] = {"known": len(caps), "min": min(caps, default=None), "median": sorted(caps)[len(caps) // 2] if caps else None,
                  "max": max(caps, default=None), "null": len(rows) - len(caps)}
    out["posted_in_channel"] = dict(Counter(str(x["posted_in_channel"]) for x in rows))
    ts = sorted(str(x["sold_out_at"]) for x in rows if x["sold_out_at"])
    out["sold_out_at_range"] = [ts[0], ts[-1]] if ts else None
    rr = sorted(((x["refund_rate_pack"], x["merchant_id"]) for x in rows if x["refund_rate_pack"] is not None), reverse=True)
    out["refund_rate_pack_top3"] = [(m, round(v, 4)) for v, m in rr[:3]]
    return out, recs, rows


def table(rows):
    cols = ["merchant_id", "merchant_name", "deal_id", "band", "category", "rep", "cap", "posted_in_channel",
            "dnc_api", "auto_pack", "refund_rate_pack"]
    lines = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    for x in rows:
        cells = []
        for c in cols:
            v = x[c]
            cells.append(f"{v:.1%}" if c == "refund_rate_pack" and v is not None else ("" if v is None else str(v)))
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def main():
    global _SECRET
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data-pack", type=Path, help="folder of data-pack CSVs, or data-pack.zip")
    ap.add_argument("--env", type=Path, default=ROOT / ".env")
    ap.add_argument("--dry-run", action="store_true", help="print the GETs that would be made; no network I/O")
    ap.add_argument("--discover", action="store_true", help="also GET / and /openapi.json")
    ap.add_argument("--save-raw", type=Path, help="write each raw JSON response here")
    ap.add_argument("--high-refund", type=float, default=0.10, help="refund/GP threshold for 'high' (default 0.10)")
    ap.add_argument("--samples", type=int, default=3)
    args = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")

    env = load_env(args.env)
    base, key = env.get("SANDBOX_BASE_URL"), env.get("GROUPON_API_KEY")
    _SECRET = key or None
    paths = (DISCOVERY_PATHS if args.discover else ()) + READ_ONLY_PATHS

    if args.dry_run:
        print("DRY RUN - no network I/O. Requests this run would make:")
        for p in paths:
            print(f"  GET {base or '<SANDBOX_BASE_URL unset>'}{p}   headers: Authorization: Bearer ***, X-API-Key: ***")
        print(f"key present: {bool(key)} (value never printed); data pack: {args.data_pack}")
        return
    if not base or not key:
        raise SystemExit("SANDBOX_BASE_URL and GROUPON_API_KEY must be set in .env")

    raw = {}
    for p in paths:
        raw[p] = _get(base, p, key)
    if args.save_raw:
        args.save_raw.mkdir(parents=True, exist_ok=True)
        for p, (st, d) in raw.items():
            name = (p.strip("/").replace("/", "_") or "index") + ".json"
            (args.save_raw / name).write_text(_redact(json.dumps({"status": st, "body": d}, indent=2, ensure_ascii=False)),
                                              encoding="utf-8")

    st_me, me = raw["/me"]
    clock = pick(me, "team_time", "team_clock", "clock", "now", "date") if isinstance(me, dict) else None
    as_of = str(clock)[:10] if clock else date.today().isoformat()
    idx = pack_index(read_pack(args.data_pack), as_of)

    print("## /me")
    print(_redact(json.dumps({"status": st_me, "body": me}, indent=2, ensure_ascii=False)))
    for p in ("/routing/switch", "/marks"):
        st, d = raw[p]
        print(f"\n## {p}")
        print(_redact(json.dumps({"status": st, "body": d}, indent=2, ensure_ascii=False)))
    st, so = raw["/soldouts/today"]
    summary, recs, rows = summarise_soldouts(so, idx, args.high_refund)
    print(f"\n## /soldouts/today (status {st}; data pack as-of {as_of})")
    print(_redact(json.dumps(summary, indent=2, ensure_ascii=False, default=str)))
    print("\n### per record (auto_pack = active auto-replenish schedule on the team-clock date; "
          "refund_rate_pack = merchant refunds / GP, last 3 months in merchant_months)")
    print(_redact(table(rows)))
    print(f"\n### first {args.samples} records")
    print(_redact(json.dumps(recs[: args.samples], indent=2, ensure_ascii=False)))


if __name__ == "__main__":
    main()
