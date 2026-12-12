"""Free-text merchant signal detector, with an optional deterministic decision per sold-out deal.

    python -m src.detector --input in.json --output out.json [--offline]
    python -m src.detector --input in.json --output out.json --mode llm [--write-llm-cache c.json]
    python -m src.detector --input in.json --output out.json --offline --llm-cache c.json

Both modes read the same input and write the same output schema (`signals.SCHEMA_VERSION`).

Offline mode (the default, and forced by --offline) runs text hygiene + the guarded rule lexicon,
optionally merges a pre-computed LLM cache (re-verified against this input), and blocks every
socket for the whole run, so it cannot reach the network whatever the input contains.

Input (JSON, UTF-8; a BOM is tolerated), any of:
  1. {"as_of": "YYYY-MM-DD", "merchants": [{merchant_id, merchant_rep_id, category, size_band,
      do_not_contact, ..., "rep_notes": [...], "deal_alert_replies": [...], "reviews": [...],
      "refunds": [...], "sold_out_deals": [...]}]}
  2. flat tables keyed like the data pack: {"merchants": [...rows], "rep_notes": [...], ...}
  3. a directory holding the data pack CSVs (merchants, rep_notes, deal_alert_replies, reviews, refunds)
Record fields follow the data pack: rep_notes(note_id, merchant_id, rep_id, created_at, text),
deal_alert_replies(reply_id, received_at, text), reviews(review_id, created_at, rating, text),
refunds(refund_id, created_at, amount_gbp, reason_text).
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import json
import os
import socket
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from types import MappingProxyType
from typing import Any, Iterator, Mapping

from . import lexicon, money
from . import text_hygiene as th
from .signals import BOOL_SIGNALS, CAP_REQUEST_SIGNAL, SCHEMA_VERSION, SOURCES, Evidence, Quote, Record, Signals

RULES_VERSION = "lexicon-2026-12-12"

# How far back a piece of evidence still counts, per signal (days before as_of). Judgment defaults:
# an explicit cap request is about the current sell-out; an opt-out is respected for a year.
DEFAULT_LOOKBACK_DAYS: dict[str, int] = {
    CAP_REQUEST_SIGNAL: 45,
    "merchant_opt_out": 365,
    "prefers_no_calls": 365,
    "capacity_overload": 120,
    "customer_capacity_pain": 120,
    "wants_price_call": 90,
    "broken_link": 60,
    "positive_volume": 180,
    "alerts_opt_out": 365,
    "already_auto_topup": 365,
    "phishing_concern": 365,
}
# In LLM mode these are OR-ed with the rule lexicon: a missed opt-out costs more than a missed call.
SAFETY_SIGNALS = frozenset({"merchant_opt_out", "capacity_overload", "customer_capacity_pain", "alerts_opt_out"})

SOURCE_FIELDS: dict[str, tuple[str, str, str]] = {  # source -> (id field, date field, text field)
    "rep_notes": ("note_id", "created_at", "text"),
    "deal_alert_replies": ("reply_id", "received_at", "text"),
    "reviews": ("review_id", "created_at", "text"),
    "refunds": ("refund_id", "created_at", "reason_text"),
}
MERCHANT_DEAL_DEFAULTS = ("do_not_contact", "category", "size_band", "merchant_gp_30d",
                          "merchant_refund_rate_90d", "repeat_soldouts_12m", "has_active_auto_replenish")


@dataclass(frozen=True)
class DetectorConfig:
    lookback_days: Mapping[str, int] = field(
        default_factory=lambda: MappingProxyType(dict(DEFAULT_LOOKBACK_DAYS)), hash=False)
    max_quotes_per_signal: int = 3
    max_quote_chars: int = 240
    llm_max_records_per_source: int = 25
    llm_max_record_age_days: int = 365


# ----------------------------------------------------------------------------- network kill-switch
class NetworkBlockedError(RuntimeError):
    pass


_REAL_SOCKET = socket.socket


class _BlockedSocket(_REAL_SOCKET):
    def __init__(self, *args: Any, **kwargs: Any) -> None:  # noqa: D401
        raise NetworkBlockedError("network access is disabled in offline mode")


def _blocked(*args: Any, **kwargs: Any):
    raise NetworkBlockedError("network access is disabled in offline mode")


@contextlib.contextmanager
def network_disabled() -> Iterator[None]:
    """Block socket creation, connects and DNS for the duration (restores whatever was there)."""
    names = ("socket", "create_connection", "getaddrinfo", "gethostbyname", "gethostbyname_ex")
    saved = {n: getattr(socket, n) for n in names}
    socket.socket = _BlockedSocket  # type: ignore[misc]
    for n in names[1:]:
        setattr(socket, n, _blocked)
    try:
        yield
    finally:
        for n, v in saved.items():
            setattr(socket, n, v)


# ----------------------------------------------------------------------------- input
def _group_tables(data: Mapping[str, Any]) -> list[dict[str, Any]]:
    bundles: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    def bundle(mid: str) -> dict[str, Any]:
        if mid not in bundles:
            bundles[mid] = {"merchant_id": mid}
            order.append(mid)
        return bundles[mid]

    for row in data.get("merchants") or []:
        b = bundle(str(row.get("merchant_id", "")).strip())
        b.update({k: v for k, v in row.items() if k not in (*SOURCES, "sold_out_deals")})
        if "merchant_rep_id" not in b and "rep_id" in row:
            b["merchant_rep_id"] = row["rep_id"]
    for table in (*SOURCES, "sold_out_deals"):
        for row in data.get(table) or []:
            b = bundle(str(row.get("merchant_id", "")).strip())
            b.setdefault(table, []).append(row)
    return [bundles[m] for m in order if m]


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as f:  # utf-8-sig: tolerate an Excel BOM
        return list(csv.DictReader(f))


def load_input(path: Path) -> tuple[str | None, list[dict[str, Any]]]:
    """Returns (as_of from the input or None, merchant bundles)."""
    if path.is_dir():
        tables = {name: _read_csv(path / f"{name}.csv") for name in ("merchants", *SOURCES)
                  if (path / f"{name}.csv").exists()}
        if not tables:
            raise ValueError(f"no data-pack CSVs found in {path}")
        return None, _group_tables(tables)
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if isinstance(data, list):
        data = {"merchants": data}
    if not isinstance(data, dict):
        raise ValueError("input JSON must be an object or a list of merchants")
    as_of = data.get("as_of")
    if any(isinstance(data.get(k), list) for k in (*SOURCES, "sold_out_deals")):
        return as_of, _group_tables(data)
    merchants = data.get("merchants")
    if not isinstance(merchants, list):
        raise ValueError("input JSON needs a 'merchants' list (or flat tables such as 'rep_notes')")
    return as_of, merchants


# ----------------------------------------------------------------------------- prepare
@dataclass
class PreparedMerchant:
    merchant_id: str
    meta: dict[str, Any]
    records: list[Record]
    hygiene: dict[str, dict[str, int]]
    truncated_note_ids: list[str]
    auto_reply_ids: list[str]
    deals: list[dict[str, Any]]


def prepare_merchant(bundle: Mapping[str, Any]) -> PreparedMerchant:
    mid = str(bundle.get("merchant_id", "")).strip()
    rep_id = bundle.get("merchant_rep_id")
    notes_in = [{**n, "merchant_id": n.get("merchant_id") or mid} for n in bundle.get("rep_notes") or []]
    notes, st_notes = th.prepare_rep_notes(notes_in, rep_id)
    replies, dropped, st_rep = th.prepare_replies(bundle.get("deal_alert_replies") or [])
    reviews, st_rev = th.prepare_generic(bundle.get("reviews") or [], "text")
    refunds, st_ref = th.prepare_generic(bundle.get("refunds") or [], "reason_text")

    records: list[Record] = []
    for source, rows in (("rep_notes", notes), ("deal_alert_replies", replies), ("reviews", reviews), ("refunds", refunds)):
        id_key, date_key, _ = SOURCE_FIELDS[source]
        for i, r in enumerate(rows):
            if not r["text"]:
                continue
            d = th.parse_date(r.get(date_key))
            records.append(Record(
                source=source, record_id=str(r.get(id_key) or f"{source}:{i}"), merchant_id=mid,
                date=d.isoformat() if d else None, text=r["text"], is_truncated=bool(r.get("is_truncated")),
            ))
    meta = {k: v for k, v in bundle.items() if k not in (*SOURCES, "sold_out_deals")}
    return PreparedMerchant(
        merchant_id=mid, meta=meta, records=records,
        hygiene={"rep_notes": st_notes.to_dict(), "deal_alert_replies": st_rep.to_dict(),
                 "reviews": st_rev.to_dict(), "refunds": st_ref.to_dict()},
        truncated_note_ids=[str(n.get("note_id")) for n in notes if n.get("is_truncated")],
        auto_reply_ids=[str(r.get("reply_id")) for r in dropped],
        deals=list(bundle.get("sold_out_deals") or []),
    )


# ----------------------------------------------------------------------------- rule evidence
def quote_span(text: str, start: int, end: int, max_chars: int) -> tuple[int, int]:
    """The sentence containing [start, end), or a word-aligned window of it when too long."""
    a, b = lexicon.sentence_of(text, start)
    if b - a <= max_chars:
        return a, b
    width = max(max_chars, end - start)
    a2 = max(a, min(start, start - (width - (end - start)) // 2))
    b2 = min(b, max(end, a2 + width))
    if a2 > a and not text[a2 - 1].isspace():
        nxt = text.find(" ", a2, start)
        a2 = nxt + 1 if nxt != -1 else a2
    if b2 < b and not text[b2].isspace():
        prv = text.rfind(" ", end, b2)
        b2 = prv if prv != -1 else b2
    while a2 < b2 and text[a2].isspace():
        a2 += 1
    while b2 > a2 and text[b2 - 1].isspace():
        b2 -= 1
    return a2, b2


def rule_evidence(records: list[Record], cfg: DetectorConfig) -> list[Evidence]:
    out: list[Evidence] = []
    seen: set[tuple[str, str, str]] = set()
    for i, rec in enumerate(records):
        for h in lexicon.scan_message(rec.text, rec.source):
            a, b = quote_span(rec.text, h.start, h.end, cfg.max_quote_chars)
            q = rec.text[a:b]
            key = (h.signal, rec.record_id, q)
            if key in seen and h.qty is None and h.multiplier is None:
                continue
            seen.add(key)
            out.append(Evidence(
                quote=Quote(text=q, source=rec.source, record_id=rec.record_id, date=rec.date,
                            signal=h.signal, is_truncated=rec.is_truncated, origin="rules"),
                qty=h.qty, multiplier=h.multiplier, order=i,
            ))
    return out


# ----------------------------------------------------------------------------- resolve
def _age_days(as_of: date | None, d: str | None) -> int | None:
    if as_of is None or not d:
        return None
    return (as_of - date.fromisoformat(d)).days


def resolve(evidence: list[Evidence], as_of: date | None, cfg: DetectorConfig) -> tuple[Signals, list[str]]:
    """Apply recency windows and cross-message conflict rules, then build `Signals`.

    * Evidence older than the signal's lookback window is ignored.
    * A cap request on the same day as or after the latest opt-out turns the opt-out into a
      no-call preference (the merchant later asked for something that needs no call).
    * A cap request strictly after the latest capacity-overload evidence supersedes it.
    """
    warnings: list[str] = []
    live = []
    for e in evidence:
        age = _age_days(as_of, e.quote.date)
        if age is None or age <= cfg.lookback_days.get(e.quote.signal, 365):
            live.append(e)
    by: dict[str, list[Evidence]] = defaultdict(list)
    for e in live:
        by[e.quote.signal].append(e)

    def newest(items: list[Evidence]) -> Evidence:
        return max(items, key=lambda e: (e.quote.date or "", e.order))

    caps = [e for e in by.pop(CAP_REQUEST_SIGNAL, []) if e.qty is not None or e.multiplier is not None]
    latest_cap = newest(caps) if caps else None
    cap_date = (latest_cap.quote.date or "") if latest_cap else ""

    if latest_cap and by.get("merchant_opt_out"):
        opt_date = newest(by["merchant_opt_out"]).quote.date or ""
        if cap_date >= opt_date:
            moved = by.pop("merchant_opt_out")
            for e in moved:
                e.quote.signal = "prefers_no_calls"
            by["prefers_no_calls"].extend(moved)
            warnings.append(f"opt-out ({opt_date or 'undated'}) superseded by cap request ({cap_date or 'undated'}): "
                            "treated as a no-call preference")
    if latest_cap and by.get("capacity_overload"):
        over_date = newest(by["capacity_overload"]).quote.date or ""
        if cap_date > over_date:
            by.pop("capacity_overload")
            warnings.append(f"capacity concern ({over_date or 'undated'}) superseded by newer cap request ({cap_date})")

    sig = Signals()
    for name in BOOL_SIGNALS:
        if by.get(name):
            setattr(sig, name, True)
    quotes: list[Quote] = []
    if latest_cap:
        sig.explicit_cap_request_qty = latest_cap.qty
        sig.explicit_cap_request_multiplier = latest_cap.multiplier if latest_cap.qty is None else None
        others = sorted((e for e in caps if e is not latest_cap), key=lambda e: (e.quote.date or "", e.order), reverse=True)
        quotes += [e.quote for e in [latest_cap, *others][: cfg.max_quotes_per_signal]]
    for name in BOOL_SIGNALS:
        items = sorted(by.get(name, []), key=lambda e: (e.quote.date or "", e.order), reverse=True)
        quotes += [e.quote for e in items[: cfg.max_quotes_per_signal]]
    sig.quotes = quotes
    return sig, warnings


def merge_evidence(rule_ev: list[Evidence], llm_ev: list[Evidence]) -> list[Evidence]:
    """LLM evidence, plus rule evidence for safety signals (OR-ed: be conservative about not calling)."""
    seen = {(e.quote.signal, e.quote.record_id) for e in llm_ev}
    extra = [e for e in rule_ev if e.quote.signal in SAFETY_SIGNALS and (e.quote.signal, e.quote.record_id) not in seen]
    return list(llm_ev) + extra


def select_llm_records(records: list[Record], as_of: date | None, cfg: DetectorConfig) -> list[Record]:
    """Bound the prompt: records within the max age, newest N per source, in input order."""
    keep: set[int] = set()
    for source in SOURCES:
        idx = [i for i, r in enumerate(records) if r.source == source
               and ((a := _age_days(as_of, r.date)) is None or a <= cfg.llm_max_record_age_days)]
        idx.sort(key=lambda i: records[i].date or "", reverse=True)
        keep.update(idx[: cfg.llm_max_records_per_source])
    return [r for i, r in enumerate(records) if i in keep]


# ----------------------------------------------------------------------------- run
def _max_date(prepared: list[PreparedMerchant]) -> date | None:
    ds = [r.date for p in prepared for r in p.records if r.date]
    return date.fromisoformat(max(ds)) if ds else None


def analyse(bundles: list[Mapping[str, Any]], *, mode: str = "offline", as_of: str | date | None = None,
            cfg: DetectorConfig | None = None, money_cfg: money.MoneyConfig = money.DEFAULT_CONFIG,
            llm_client: Any = None, llm_cache: Mapping[str, Any] | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run the detector over merchant bundles. Returns (output document, new LLM cache entries)."""
    if mode not in ("offline", "llm"):
        raise ValueError(f"unknown mode {mode!r}")
    if mode == "llm" and llm_client is None:
        raise ValueError("llm mode needs an llm_client")
    cfg = cfg or DetectorConfig()
    prepared = [prepare_merchant(b) for b in bundles]
    as_of_date = date.fromisoformat(as_of) if isinstance(as_of, str) else as_of
    as_of_source = "given" if as_of_date else "max_record_date"
    if as_of_date is None:
        as_of_date = _max_date(prepared)
    as_of_str = as_of_date.isoformat() if as_of_date else None
    llm_mod = None
    if mode == "llm" or llm_cache:
        from . import llm as llm_mod  # pure module; urllib is only imported inside its transport

    merchants_out, decisions, new_cache = [], [], {}
    for pm in prepared:
        warnings: list[str] = []
        rule_ev = rule_evidence(pm.records, cfg)
        evidence, extraction = rule_ev, {"engine": "rules", "rules_version": RULES_VERSION}
        if llm_mod is not None:
            llm_records = select_llm_records(pm.records, as_of_date, cfg)
            payload = llm_mod.build_records_payload(pm.merchant_id, as_of_str, llm_records)
            digest = llm_mod.payload_sha256(payload)
            data, origin = None, None
            cached = (llm_cache or {}).get(pm.merchant_id)
            if cached and cached.get("input_sha256") == digest:
                data, origin = cached.get("output"), "llm_cache"
            elif cached:
                warnings.append("llm cache entry is stale for this input: not used")
            if data is None and mode == "llm" and llm_records:
                try:
                    data = llm_mod.parse_response(llm_client.create(payload))
                    origin = "llm"
                    new_cache[pm.merchant_id] = {"input_sha256": digest, "model": llm_client.settings.model, "output": data}
                except llm_mod.LLMError as e:
                    warnings.append(f"llm unavailable ({e.code}): rules used for this merchant")
                    extraction["llm_error"] = e.code
            if data is not None:
                try:
                    llm_mod.validate_output(data)
                    llm_ev, rejected, w = llm_mod.verify_llm_output(data, llm_records, origin=origin)
                    evidence = merge_evidence(rule_ev, llm_ev)
                    extraction = {"engine": origin, "rules_version": RULES_VERSION, "rejected_llm_quotes": rejected}
                    warnings += w
                except llm_mod.LLMError as e:
                    warnings.append(f"llm output rejected ({e.code}): rules used for this merchant")
        signals, w = resolve(evidence, as_of_date, cfg)
        warnings += w
        if pm.truncated_note_ids:
            warnings.append(f"{len(pm.truncated_note_ids)} rep note(s) cut at {th.TRUNCATION_LIMIT} chars, text is partial: "
                            + ", ".join(pm.truncated_note_ids))
        merchants_out.append({
            "merchant_id": pm.merchant_id,
            "merchant_name": pm.meta.get("merchant_name"),
            "signals": signals.to_dict(),
            "active_signals": signals.active(),
            "quotes": [q.to_dict() for q in signals.quotes],
            "warnings": warnings,
            "extraction": extraction,
            "hygiene": pm.hygiene,
            "truncated_note_ids": pm.truncated_note_ids,
            "auto_reply_ids_dropped": pm.auto_reply_ids,
        })
        defaults = {k: pm.meta[k] for k in MERCHANT_DEAL_DEFAULTS if k in pm.meta}
        for deal in pm.deals:
            d = {**defaults, **deal}
            d.setdefault("merchant_id", pm.merchant_id)
            res = money.decide(d, signals, money_cfg).to_dict()
            res["merchant_name"] = pm.meta.get("merchant_name")
            decisions.append(res)

    decisions.sort(key=lambda d: (-d["priority_score"], -d["expected_net_gbp"], str(d["deal_id"])))
    by_action: dict[str, int] = defaultdict(int)
    for d in decisions:
        by_action[d["action"]] += 1
    doc = {
        "schema_version": SCHEMA_VERSION,
        "mode": mode,
        "as_of": as_of_str,
        "as_of_source": as_of_source,
        "engine": {
            "rules_version": RULES_VERSION,
            "llm_model": getattr(getattr(llm_client, "settings", None), "model", None),
            "llm_cache_supplied": bool(llm_cache),
            "lookback_days": dict(cfg.lookback_days),
        },
        "summary": {
            "merchants": len(merchants_out),
            "decisions": len(decisions),
            "decisions_by_action": dict(sorted(by_action.items())),
            "merchants_with_signal": {n: sum(1 for m in merchants_out if n in m["active_signals"])
                                      for n in (*BOOL_SIGNALS, CAP_REQUEST_SIGNAL)},
        },
        "merchants": merchants_out,
        "decisions": decisions,
    }
    return doc, new_cache


# ----------------------------------------------------------------------------- CLI
def _read_env_file(path: Path) -> dict[str, str]:
    """Minimal KEY=VALUE reader. Values are returned, never printed."""
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _load_cache(path: Path | None) -> dict[str, Any] | None:
    if path is None:
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    return data.get("entries", data)


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m src.detector", description=__doc__.split("\n\n")[0])
    ap.add_argument("--input", required=True, type=Path, help="input JSON file (or a data-pack CSV directory)")
    ap.add_argument("--output", required=True, type=Path, help="output JSON file")
    ap.add_argument("--offline", action="store_true", help="offline mode with every socket blocked (default mode)")
    ap.add_argument("--mode", choices=("offline", "llm"), default="offline")
    ap.add_argument("--as-of", help="evaluation date YYYY-MM-DD (default: input as_of, else newest record date)")
    ap.add_argument("--llm-cache", type=Path, help="pre-computed LLM cache to merge (re-verified against this input)")
    ap.add_argument("--write-llm-cache", type=Path, help="llm mode: write new LLM outputs here for offline reuse")
    ap.add_argument("--model", help="llm mode: model id (default $LLM_MODEL or claude-sonnet-5-5)")
    ap.add_argument("--max-tokens", type=int, default=4096)
    ap.add_argument("--thinking", choices=("auto", "disabled", "between_tools", "omit"), default="auto",
                    help="auto = the thinking-off setting the model accepts")
    ap.add_argument("--no-server-fallbacks", action="store_true", help="llm mode: do not request server-side refusal fallback")
    ap.add_argument("--max-llm-calls", type=int, default=200)
    ap.add_argument("--max-retries", type=int, default=4)
    ap.add_argument("--budget-usd", type=float, default=5.0)
    ap.add_argument("--rate-per-s", type=float, default=2.0)
    ap.add_argument("--env-file", type=Path, help="llm mode: read GROUPON_API_KEY / LLM_BASE_URL from this file")
    ap.add_argument("--compact", action="store_true", help="write compact JSON")
    return ap


def _make_llm_client(args: argparse.Namespace):
    from . import llm

    env = dict(os.environ)
    if args.env_file:
        env = {**_read_env_file(args.env_file), **{k: v for k, v in os.environ.items() if v}}
    key = env.get("GROUPON_API_KEY")
    base = env.get("LLM_BASE_URL") or (env["SANDBOX_BASE_URL"].rstrip("/") + "/llm" if env.get("SANDBOX_BASE_URL") else None)
    if not key or not base:
        raise SystemExit("llm mode needs GROUPON_API_KEY and LLM_BASE_URL (or SANDBOX_BASE_URL) in the environment or --env-file")
    thinking: Any = {"auto": "auto", "omit": None}.get(args.thinking, {"type": args.thinking})
    settings = llm.LLMSettings(
        base_url=base, api_key=key, model=args.model or env.get("LLM_MODEL") or llm.DEFAULT_MODEL,
        max_tokens=args.max_tokens, thinking=thinking, server_fallbacks=not args.no_server_fallbacks,
        rate_per_s=args.rate_per_s, max_calls=args.max_llm_calls, budget_usd=args.budget_usd,
        max_retries=args.max_retries,
    )
    return llm.LLMClient(settings)


def main(argv: list[str] | None = None) -> int:
    ap = build_arg_parser()
    args = ap.parse_args(argv)
    if args.offline and args.mode == "llm":
        ap.error("--offline cannot be combined with --mode llm")
    mode = "offline" if args.offline else args.mode
    if mode == "offline" and args.write_llm_cache:
        ap.error("--write-llm-cache needs --mode llm")

    def run(client: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        as_of_in, bundles = load_input(args.input)
        return analyse(bundles, mode=mode, as_of=args.as_of or as_of_in, llm_client=client,
                       llm_cache=_load_cache(args.llm_cache))

    if mode == "offline":
        with network_disabled():
            doc, new_cache = run(None)
    else:
        client = _make_llm_client(args)
        doc, new_cache = run(client)
        doc["engine"]["llm_calls"] = client.calls
        doc["engine"]["input_tokens"] = client.input_tokens
        doc["engine"]["output_tokens"] = client.output_tokens
        doc["engine"]["llm_estimated_spend_usd"] = round(client.spent_usd, 4)
        if args.write_llm_cache:
            existing = _load_cache(args.write_llm_cache) if args.write_llm_cache.exists() else {}
            args.write_llm_cache.parent.mkdir(parents=True, exist_ok=True)
            args.write_llm_cache.write_text(json.dumps(
                {"schema_version": SCHEMA_VERSION, "entries": {**(existing or {}), **new_cache}},
                ensure_ascii=False, indent=1), encoding="utf-8")

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(doc, ensure_ascii=False, indent=None if args.compact else 2), encoding="utf-8")
    s = doc["summary"]
    print(f"{mode}: {s['merchants']} merchants, {s['decisions']} decisions {s['decisions_by_action']} "
          f"(as_of {doc['as_of']}) -> {args.output}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
