"""Build the offline LLM / detector input bundle for today's sold-outs + the EDA benchmark merchants.

    python analysis/build_llm_bundle.py                       # -> data/today_and_eval_bundle.json
    python analysis/build_llm_bundle.py --data analize/data --snapshot analysis/today_soldouts_snapshot.json \
        --out data/today_and_eval_bundle.json --as-of 2026-11-10

Stdlib only, no network. Reads the data-pack CSVs and the saved `/soldouts/today` snapshot, and writes
one self-contained JSON file in the input format of `python -m src.detector` (format 1: {"as_of",
"merchants": [...]}) so the detector and the app can run on real data with no data pack and no API.

Merchants: the 18 in /soldouts/today (SO-D1-001..018) plus the 10 high-signal benchmark merchants
of analysis/eda_report.md §5.2. M11287 and M12300 are in both sets, so there are 26 merchants.

Per merchant:
  * profile: merchants.csv (rep id only, no rep names), do_not_contact from the pack and the API
  * money-model inputs (the names src/money.py reads): merchant_gp_30d (GP in the last complete
    month), merchant_refund_rate_90d (refunds £ / GP £ over the last 3 complete months, the
    same basis as analysis/inspect_api.py), repeat_soldouts_12m
  * metrics: last 6 months of merchant_months, 12-month sold-out/restock history, refunds.csv over
    the last 90 days, review summary, auto-replenish schedules and which are active at as-of
  * free text, all records up to as-of, run through src/text_hygiene.py:
      rep_notes           CRM replays removed, `is_truncated` (500-char limit), `had_mojibake`,
                          `rep_id_resolved` / `rep_id_source` (blank rep_id -> merchant owner fallback)
      deal_alert_replies  out-of-office / auto-replies moved to `auto_replies_dropped`
      reviews, refunds    cleaned
    Each record keeps the stored text in its data-pack field (`text`, refunds: `reason_text`) and
    adds `clean_text`. The stored text is kept on purpose: the detector re-runs the same hygiene and
    detects truncation on the raw 500-char length, which cleaning (mojibake repair, whitespace
    folding) would shorten. E-mails, phone numbers, URLs and postcodes are masked with '#' of the
    same length, so that check still works.
  * sold_out_deals: today's sold-out(s) for the merchant, with has_active_auto_replenish for that
    deal_id as of as-of. Benchmark-only merchants get none, so the detector's decisions are exactly
    today's 18 sold-outs.

Nothing dated after as-of is used (the pack runs to 2026-11-29 for restocks): restocks, gp_30d and
months that were not known on the team clock's date are left out.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import statistics
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src import text_hygiene as th  # noqa: E402

SCHEMA = "today_and_eval_bundle/1"
DATA_FILES = ("merchants", "rep_notes", "deal_alert_replies", "reviews", "refunds", "sold_out_deals",
              "merchant_months", "auto_replenish_schedules")

# analysis/eda_report.md §5.2: lexicon scan over all four text sources. A heuristic seed, NOT ground truth.
BENCHMARK = {
    "M10001": ("DO NOT PUSH", ["capacity_overload", "customer_capacity_pain", "hates_groupon"]),
    "M10766": ("DO NOT PUSH", ["capacity_overload", "do_not_push", "hates_groupon"]),
    "M12909": ("UPSIDE", ["positive"]),
    "M12118": ("DO NOT PUSH", ["capacity_overload", "do_not_push", "hates_groupon"]),
    "M12300": ("DO NOT PUSH", ["capacity_overload", "do_not_push"]),
    "M12870": ("UPSIDE", ["positive", "wants_volume"]),
    "M11287": ("UPSIDE", ["positive", "wants_volume"]),
    "M11424": ("DO NOT PUSH", ["capacity_overload", "do_not_push", "hates_groupon"]),
    "M12414": ("DO NOT PUSH", ["capacity_overload", "hates_groupon"]),
    "M10787": ("DO NOT PUSH", ["capacity_overload", "closing", "do_not_push", "hates_groupon"]),
}
# analysis/routing_and_deepdive.md §3 "What the rest of the pack says about these 18" (keyword triage
# by an analyst, not ground truth). Auto-replenish expectations are recomputed below from schedules.
TODAY_HINTS = {
    "M10240": "replies 'leave it sold out' / 'stop emailing me', latest note 'Leave it alone, no chasing': do not push",
    "M12300": "replied 'don't raise yet, call me about the price': a price call, not a cap push",
    "M11571": "replied 'don't raise yet, call me about the price': a price call, not a cap push",
    "M10048": "asked for a specific cap raise before ('double it' / 'raise it to 30'): quick fulfilment",
    "M10658": "asked for a specific cap raise before ('double it' / 'raise it to 30'): quick fulfilment",
    "M10011": "replied 'our monthly top-up is already scheduled'",
}

PII_PATTERNS = {
    "email": re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"),
    "url": re.compile(r"https?://\S+|\bwww\.\S+", re.IGNORECASE),
    "phone": re.compile(r"(?:\+44\s?\(?0?\)?\s?\d{2,4}|\b0\d{2,4})[\s-]?\d{3,4}[\s-]?\d{3,4}\b"),
    "postcode": re.compile(r"\b[A-Z]{1,2}\d[A-Z\d]?\s?\d[ABD-HJLNP-UW-Z]{2}\b"),
}


# ----------------------------------------------------------------------------- helpers
def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def _display(path: Path) -> str:
    """Repo-relative path when possible, so the bundle carries no local folder names."""
    try:
        return path.resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return path.name


def sha16(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def d_of(v: Any) -> date | None:
    return th.parse_date(v)


def fnum(v: Any) -> float | None:
    try:
        s = str(v).strip()
        return float(s) if s not in ("", "nan", "None", "NULL") else None
    except (TypeError, ValueError):
        return None


def r2(x: float | None) -> float | None:
    return None if x is None else round(x, 2)


def blank(v: Any) -> bool:
    return v is None or str(v).strip().lower() in ("", "nan", "none", "null")


def mask_pii(text: str, counts: dict[str, int]) -> str:
    """Replace e-mails, URLs, phone numbers and postcodes with '#' of the same length."""
    for kind, rx in PII_PATTERNS.items():
        def sub(m: re.Match[str], kind: str = kind) -> str:
            counts[kind] += 1
            return "#" * len(m.group(0))
        text = rx.sub(sub, text)
    return text


def month_start(d: date) -> date:
    return d.replace(day=1)


def add_months(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 + n, 12)
    return date(d.year + y, m + 1, 1)


def by_merchant(rows: Iterable[dict], wanted: set[str]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        mid = (r.get("merchant_id") or "").strip()
        if mid in wanted:
            out[mid].append(r)
    return out


def schedule_active(s: dict, on: date) -> bool:
    start, end = d_of(s.get("start_date")), d_of(s.get("end_date"))
    return start is not None and start <= on and (end is None or on <= end)


# ----------------------------------------------------------------------------- text
def _keep(rows: list[dict], date_key: str, as_of: date) -> list[dict]:
    out = []
    for r in rows:
        d = d_of(r.get(date_key))
        if d is not None and d <= as_of:
            out.append(r)
    return sorted(out, key=lambda r: (th.to_second(r.get(date_key)), str(r.get(next(iter(r))))))


def text_records(mid: str, owner: str | None, tables: dict[str, dict[str, list[dict]]], as_of: date,
                 pii: dict[str, int]) -> tuple[dict[str, Any], dict[str, dict[str, int]]]:
    """Cleaned free-text lists for one merchant, plus hygiene stats per source."""
    def masked(rows: list[dict], key: str) -> list[dict]:
        return [{**r, key: mask_pii(r.get(key) or "", pii)} for r in rows]

    notes_raw = masked(_keep(tables["rep_notes"].get(mid, []), "created_at", as_of), "text")
    notes, st_n = th.prepare_rep_notes(notes_raw, owner)
    rep_notes = [{
        "note_id": n["note_id"], "merchant_id": mid, "rep_id": None if blank(n.get("note_rep_id")) else n["note_rep_id"],
        "rep_id_resolved": n.get("rep_id"), "rep_id_source": n["rep_id_source"], "created_at": n["created_at"],
        "text": n["raw_text"], "clean_text": n["text"], "is_truncated": n["is_truncated"],
        "had_mojibake": n["had_mojibake"], "replay_duplicate_ids": n["replay_duplicate_ids"],
    } for n in notes]

    rep_raw = masked(_keep(tables["deal_alert_replies"].get(mid, []), "received_at", as_of), "text")
    kept, dropped, st_r = th.prepare_replies(rep_raw)
    replies = [{"reply_id": r["reply_id"], "merchant_id": mid, "received_at": r["received_at"], "text": r["raw_text"],
                "clean_text": r["text"], "had_mojibake": r["had_mojibake"]} for r in kept]
    auto = [{"reply_id": r["reply_id"], "received_at": r["received_at"], "clean_text": r["text"]} for r in dropped]

    rev_raw = masked(_keep(tables["reviews"].get(mid, []), "created_at", as_of), "text")
    revs, st_v = th.prepare_generic(rev_raw, "text")
    reviews = [{"review_id": r["review_id"], "merchant_id": mid, "deal_id": r.get("deal_id"), "created_at": r["created_at"],
                "rating": int(r["rating"]) if str(r.get("rating", "")).strip().isdigit() else None,
                "text": r["raw_text"], "clean_text": r["text"], "had_mojibake": r["had_mojibake"]} for r in revs]

    ref_raw = masked(_keep(tables["refunds"].get(mid, []), "created_at", as_of), "reason_text")
    refs, st_f = th.prepare_generic(ref_raw, "reason_text")
    refunds = [{"refund_id": r["refund_id"], "merchant_id": mid, "deal_id": r.get("deal_id"), "created_at": r["created_at"],
                "amount_gbp": fnum(r.get("amount_gbp")), "reason_text": r["raw_text"], "clean_text": r["text"],
                "had_mojibake": r["had_mojibake"]} for r in refs]

    hygiene = {"rep_notes": st_n.to_dict(), "deal_alert_replies": st_r.to_dict(),
               "reviews": st_v.to_dict(), "refunds": st_f.to_dict()}
    return ({"rep_notes": rep_notes, "deal_alert_replies": replies, "auto_replies_dropped": auto,
             "reviews": reviews, "refunds": refunds}, hygiene)


# ----------------------------------------------------------------------------- metrics
def month_of(v: str) -> date | None:
    """merchant_months.month is 'YYYY-MM' (or a full date)."""
    try:
        return date.fromisoformat(str(v).strip()[:7] + "-01")
    except ValueError:
        return None


def merchant_metrics(mid: str, t: dict[str, dict[str, list[dict]]], as_of: date) -> dict[str, Any]:
    cur = month_start(as_of)
    months = sorted((r for r in t["merchant_months"].get(mid, []) if month_of(r["month"]) and month_of(r["month"]) < cur),
                    key=lambda r: month_of(r["month"]))
    last6 = [{"month": r["month"][:7], "gp_gbp": fnum(r["gp_gbp"]), "refunds_gbp": fnum(r["refunds_gbp"]),
              "vouchers_sold": int(float(r["vouchers_sold"])), "live_deals": int(float(r["live_deals"])),
              "sold_out_events": int(float(r["sold_out_events"]))} for r in months[-6:]]
    last3 = [m for m in last6 if month_of(m["month"]) >= add_months(cur, -3)]
    gp3, ref3 = sum(m["gp_gbp"] or 0 for m in last3), sum(m["refunds_gbp"] or 0 for m in last3)
    last_month = last6[-1] if last6 and month_of(last6[-1]["month"]) == add_months(cur, -1) else None

    lo = as_of - timedelta(days=365)
    so = [r for r in t["sold_out_deals"].get(mid, []) if d_of(r["sold_out_date"]) and lo < d_of(r["sold_out_date"]) <= as_of]
    restocked, days = 0, []
    for r in so:
        rd = d_of(r.get("restocked_date"))
        if rd is not None and rd <= as_of:          # a restock after as-of was not known yet
            restocked += 1
            days.append((rd - d_of(r["sold_out_date"])).days)
    gp30 = [fnum(r["gp_30d_after_gbp"]) for r in so
            if d_of(r["sold_out_date"]) + timedelta(days=30) <= as_of and fnum(r["gp_30d_after_gbp"]) is not None]

    ref90 = [r for r in t["refunds"].get(mid, []) if d_of(r["created_at"]) and as_of - timedelta(days=90) < d_of(r["created_at"]) <= as_of]
    revs = [r for r in t["reviews"].get(mid, []) if d_of(r["created_at"]) and d_of(r["created_at"]) <= as_of]
    ratings = [int(r["rating"]) for r in revs if str(r.get("rating", "")).strip().isdigit()]
    rec = [int(r["rating"]) for r in revs if str(r.get("rating", "")).strip().isdigit()
           and d_of(r["created_at"]) > as_of - timedelta(days=180)]

    schedules = []
    for s in sorted(t["auto_replenish_schedules"].get(mid, []), key=lambda s: (s["deal_id"], s["start_date"])):
        if d_of(s["start_date"]) and d_of(s["start_date"]) <= as_of:
            schedules.append({"schedule_id": s["schedule_id"], "deal_id": s["deal_id"], "cadence": s["cadence"],
                              "top_up_qty": int(float(s["top_up_qty"])), "start_date": s["start_date"][:10],
                              "end_date": (s.get("end_date") or "")[:10] or None, "created_by": s["created_by"],
                              "active_as_of": schedule_active(s, as_of)})
    return {
        "merchant_gp_30d": r2(last_month["gp_gbp"]) if last_month else None,
        "merchant_refund_rate_90d": round(ref3 / gp3, 4) if gp3 > 0 else None,
        "repeat_soldouts_12m": len(so),
        "metrics": {
            "basis": {"merchant_gp_30d": f"merchant_months GP for {add_months(cur, -1).isoformat()[:7]}",
                      "merchant_refund_rate_90d": "merchant_months refunds £ / GP £, "
                                                  + ", ".join(m["month"] for m in last3)},
            "merchant_months_last6": last6,
            "soldouts_12m": {"n": len(so), "restocked_by_as_of": restocked,
                             "restock_rate": round(restocked / len(so), 3) if so else None,
                             "median_days_to_restock": statistics.median(days) if days else None,
                             "gp30_mean_gbp": r2(sum(gp30) / len(gp30)) if gp30 else None, "gp30_n": len(gp30),
                             "last_sold_out": max((r["sold_out_date"][:10] for r in so), default=None)},
            "refunds_90d": {"n": len(ref90), "gbp": r2(sum(fnum(r["amount_gbp"]) or 0 for r in ref90))},
            "reviews": {"n": len(ratings), "mean_rating": r2(statistics.fmean(ratings)) if ratings else None,
                        "share_1_2_star": round(sum(x <= 2 for x in ratings) / len(ratings), 3) if ratings else None,
                        "n_180d": len(rec), "mean_rating_180d": r2(statistics.fmean(rec)) if rec else None},
            "auto_replenish": {"schedules": schedules, "active_as_of": sum(s["active_as_of"] for s in schedules)},
        },
    }


# ----------------------------------------------------------------------------- build
def build(data: Path, snapshot_path: Path, as_of: date | None, benchmark: dict[str, tuple[str, list[str]]] = BENCHMARK) -> dict:
    snap = json.loads(snapshot_path.read_text(encoding="utf-8-sig"))
    today = snap["data"]
    if snap.get("total") is not None and snap["total"] != len(today):
        raise ValueError(f"snapshot has {len(today)} rows but total={snap['total']} (incomplete page?)")
    as_of = as_of or date.fromisoformat(snap["date"])
    today_ids = list(dict.fromkeys(r["merchant_id"] for r in today))
    wanted_order = today_ids + [m for m in benchmark if m not in today_ids]
    wanted = set(wanted_order)

    raw = {name: read_csv(data / f"{name}.csv") for name in DATA_FILES}
    for r in raw["rep_notes"]:
        r["note_rep_id"] = r.get("rep_id")          # keep the stored value before backfill
    t = {name: by_merchant(rows, wanted) for name, rows in raw.items() if name != "merchants"}
    profile = {r["merchant_id"]: r for r in raw["merchants"] if r["merchant_id"] in wanted}
    missing = sorted(wanted - set(profile))
    if missing:
        raise ValueError(f"merchants not in merchants.csv: {missing}")
    deal_sched = defaultdict(list)
    for s in raw["auto_replenish_schedules"]:
        deal_sched[s["deal_id"]].append(s)

    pii: dict[str, int] = defaultdict(int)
    today_by_m: dict[str, list[dict]] = defaultdict(list)
    for r in today:
        today_by_m[r["merchant_id"]].append(r)
    merchants, issues = [], []
    for mid in wanted_order:
        p = profile[mid]
        roles = (["today"] if mid in today_ids else []) + (["benchmark"] if mid in benchmark else [])
        money = merchant_metrics(mid, t, as_of)
        texts, hygiene = text_records(mid, p["rep_id"], t, as_of, pii)
        dnc_pack = str(p["do_not_contact"]).strip().lower() in ("1", "1.0", "true", "yes")
        m: dict[str, Any] = {
            "merchant_id": mid, "merchant_name": p["merchant_name"], "category": p["category"],
            "size_band": p["size_band"], "region": p["region"], "city": p["city"], "merchant_rep_id": p["rep_id"],
            "joined": p["joined"][:10], "do_not_contact": dnc_pack, "roles": roles,
            "merchant_gp_30d": money["merchant_gp_30d"], "merchant_refund_rate_90d": money["merchant_refund_rate_90d"],
            "repeat_soldouts_12m": money["repeat_soldouts_12m"], "metrics": money["metrics"], "hygiene": hygiene,
            **texts, "sold_out_deals": [],
        }
        for r in today_by_m.get(mid, []):
            if bool(r["do_not_contact"]) != dnc_pack:
                issues.append(f"{mid}: do_not_contact differs (API {r['do_not_contact']}, pack {dnc_pack}); API value used for the deal")
            if r["rep_id"] != p["rep_id"]:
                issues.append(f"{mid}: rep differs (API {r['rep_id']}, pack {p['rep_id']})")
            active = [s for s in deal_sched.get(r["deal_id"], []) if schedule_active(s, as_of)]
            m["sold_out_deals"].append({
                "sold_out_id": r["sold_out_id"], "restock_task_id": r["restock_task_id"], "deal_id": r["deal_id"],
                "deal_name": r["deal_name"], "merchant_id": mid, "cap": r["cap"], "sold_out_at": r["sold_out_at"],
                "team_time": r["team_time"], "world_day": r["world_day"], "posted_in_channel": r["posted_in_channel"],
                "do_not_contact": bool(r["do_not_contact"]), "has_active_auto_replenish": bool(active),
                "active_schedule_ids": [s["schedule_id"] for s in active],
                "merchant_gp_30d": money["merchant_gp_30d"], "merchant_refund_rate_90d": money["merchant_refund_rate_90d"],
                "repeat_soldouts_12m": money["repeat_soldouts_12m"],
            })
        merchants.append(m)

    # Nothing in the bundle may postdate as-of.
    for m in merchants:
        for src, key in (("rep_notes", "created_at"), ("deal_alert_replies", "received_at"), ("reviews", "created_at"),
                         ("refunds", "created_at")):
            late = [r for r in m[src] if d_of(r[key]) > as_of]
            if late:
                raise AssertionError(f"{m['merchant_id']} {src}: {len(late)} records after as-of")

    totals: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for m in merchants:
        for src, st in m["hygiene"].items():
            for k, v in st.items():
                totals[src][k] += v
    today_rows = [d for m in merchants for d in m["sold_out_deals"]]
    return {
        "schema": SCHEMA,
        "as_of": as_of.isoformat(),
        "world_day": snap.get("world_day"),
        "generated_by": "analysis/build_llm_bundle.py",
        "sources": {
            "data_pack": {f"{n}.csv": sha16(data / f"{n}.csv") for n in DATA_FILES},
            "soldouts_snapshot": {"file": _display(snapshot_path), "sha256_16": sha16(snapshot_path),
                                  "date": snap.get("date"), "team_time": snap.get("team_time"), "total": snap.get("total")},
            "text_hygiene": "src/text_hygiene.py",
        },
        "privacy": {
            "rep_names": "omitted (rep ids only)",
            "pii_masked_in_text": {k: pii.get(k, 0) for k in PII_PATTERNS},
            "note": "Free text is kept as written: it still contains first names of merchant contacts and "
                    "customers' descriptions. E-mails, URLs, phone numbers and postcodes are masked.",
        },
        "sets": {"today": today_ids, "benchmark": list(benchmark), "both": [m for m in today_ids if m in benchmark]},
        "eval": {
            "benchmark_eda_lexicon_labels": {k: {"signal": v[0], "labels": v[1]} for k, v in benchmark.items()},
            "today_analyst_hints": {k: v for k, v in TODAY_HINTS.items() if k in today_ids},
            "today_expected_skip_auto_replenish": sorted(d["sold_out_id"] for d in today_rows if d["has_active_auto_replenish"]),
            "caveat": "EDA lexicon labels and analyst hints are heuristic references, not ground truth.",
        },
        "summary": {
            "merchants": len(merchants), "today_soldouts": len(today_rows),
            "records": {s: sum(len(m[s]) for m in merchants) for s in ("rep_notes", "deal_alert_replies", "reviews", "refunds")},
            "auto_replies_dropped": sum(len(m["auto_replies_dropped"]) for m in merchants),
            "hygiene_totals": {k: dict(v) for k, v in totals.items()},
            "issues": issues,
        },
        "merchants": merchants,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--data", type=Path, default=REPO_ROOT / "analize" / "data", help="data-pack CSV folder")
    ap.add_argument("--snapshot", type=Path, default=REPO_ROOT / "analysis" / "today_soldouts_snapshot.json")
    ap.add_argument("--out", type=Path, default=REPO_ROOT / "data" / "today_and_eval_bundle.json")
    ap.add_argument("--as-of", type=date.fromisoformat, default=None, help="default: the snapshot's date")
    args = ap.parse_args(argv)
    bundle = build(args.data, args.snapshot, args.as_of)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(bundle, indent=1, ensure_ascii=False) + "\n"
    args.out.write_text(text, encoding="utf-8", newline="\n")
    s = bundle["summary"]
    print(f"wrote {args.out} ({len(text.encode('utf-8')) / 1024:.0f} KiB): {s['merchants']} merchants, "
          f"{s['today_soldouts']} sold-outs today, records {s['records']}, auto-replies dropped {s['auto_replies_dropped']}, "
          f"PII masked {bundle['privacy']['pii_masked_in_text']}")
    for i in s["issues"]:
        print("issue:", i)
    return 0


if __name__ == "__main__":
    sys.exit(main())
