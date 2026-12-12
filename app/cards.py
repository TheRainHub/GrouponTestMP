"""Join the saved evidence with the rep roster and re-score each deal locally."""
import json
from datetime import date
from pathlib import Path

from src import money
from src.detector import DEFAULT_LOOKBACK_DAYS, DetectorConfig, prepare_merchant, rule_evidence
from src.llm import validate_output, LLMError
from src.lexicon import sentence_spans
from src.signals import CAP_REQUEST_SIGNAL, Signals

ROOT = Path(__file__).resolve().parents[1]
CAP_DAYS = DEFAULT_LOOKBACK_DAYS[CAP_REQUEST_SIGNAL]


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def evidence(merchant, decision, row, as_of):
    records = prepare_merchant(merchant).records
    # Expired requests are context only. Never feed them back into the decision.
    historical = [e.quote for e in rule_evidence(records, DetectorConfig())
                  if e.quote.signal == CAP_REQUEST_SIGNAL and e.quote.date
                  and (as_of - date.fromisoformat(e.quote.date)).days > CAP_DAYS]
    quotes = decision.supporting_quotes or row["quotes"]
    result = []
    if quotes:
        result.append(dict(quotes[0], context=not decision.supporting_quotes))
    if historical:
        result.append(dict(max(historical, key=lambda q: q.date).to_dict(), historical=True))
    if not result:
        notes = [r for r in records if r.source in ("rep_notes", "deal_alert_replies")]
        if notes:
            r = max(notes, key=lambda r: r.date or "")
            start, end = sentence_spans(r.text)[0]
            result.append(dict(text=r.text[start:end], date=r.date, source=r.source,
                               record_id=r.record_id, is_truncated=r.is_truncated, context=True))
    return result


def build_cards(bundle, snapshot, results):
    if results["as_of"] != bundle["as_of"] or snapshot["date"] != bundle["as_of"]:
        raise ValueError("Mismatched snapshot dates")
    rows = {r["merchant_id"]: r for r in results["merchants"]}
    if len(rows) != len(results["merchants"]) or set(rows) != {m["merchant_id"] for m in bundle["merchants"]}:
        raise ValueError("Incomplete results")
    soldouts = {r["sold_out_id"]: r for r in snapshot["data"]}
    cards = []
    for m in bundle["merchants"]:
        row = rows[m["merchant_id"]]
        validate_output(row)
        signals = Signals.from_dict(row["signals"], row["quotes"])
        if (signals.active() != row["active_signals"]
                or set(signals.active()) != {q.signal for q in signals.quotes}
                or "llm_error" in row["extraction"]):
            raise ValueError("Inconsistent signals")
        for deal in m["sold_out_deals"]:
            row_snapshot = soldouts[deal["sold_out_id"]]
            restocked = row_snapshot.get("already_restocked", deal.get("already_restocked", False))
            decision = money.decide({**m, **deal, "already_restocked": restocked}, signals)
            cards.append(dict(decision.to_dict(), merchant_name=m["merchant_name"],
                              category=m["category"], size_band=m["size_band"], cap=deal["cap"],
                              deal_name=deal["deal_name"], rep_name=row_snapshot["rep_name"],
                              schedule_ids=deal["active_schedule_ids"],
                              truncated=bool(row["truncated_note_ids"]),
                              evidence=evidence(m, decision, row, date.fromisoformat(bundle["as_of"]))))
    if {r["sold_out_id"] for r in cards} != set(soldouts):
        raise ValueError("Incomplete deal list")
    return sorted(cards, key=lambda c: (-c["priority_score"], -c["expected_net_gbp"], c["deal_id"]))


def load_cards(root=ROOT):
    bundle = read(root / "data/today_and_eval_bundle.json")
    snapshot = read(root / "analysis/today_soldouts_snapshot.json")
    for mode in ("llm", "offline"):
        try:
            doc = read(root / f"data/{mode}_detector_results.json")
            if doc["mode"] != mode:
                raise ValueError("Wrong detector mode")
            cards = build_cards(bundle, snapshot, doc)
            return dict(as_of=bundle["as_of"], mode=mode, cards=cards,
                        threshold=money.DEFAULT_CONFIG.min_net_gbp_to_call)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, LLMError):
            if mode == "offline":
                raise


def rep_queues(today, root=ROOT):
    """Keep deal ranking on the server. Full Book has one entry per merchant."""
    bundle = read(root / "data/today_and_eval_bundle.json")
    snapshot = read(root / "analysis/today_soldouts_snapshot.json")
    reviews = read(root / "eval/ground_truth.json")
    if reviews["as_of"] != today["as_of"]:
        raise ValueError("Field reviews are from a different snapshot")
    # These two owners appear only in the benchmark (analysis/eda_report.md, top ten).
    owners = {"R03": "Kerry Doyle", "R09": "Nadia Osei"}
    owners.update({row["rep_id"]: row["rep_name"] for row in snapshot["data"]})
    labels = {**reviews["merchants"], **reviews["field_reviews"]}
    fields = ("merchant_id", "merchant_name", "deal_name", "rep_name", "action",
              "evidence", "truncated", "warnings")
    deals = []
    book = {}
    for card in sorted(today["cards"], key=lambda c: -c["expected_net_gbp"]):
        item = {key: card[key] for key in fields}
        if card["action"] == "SKIP_ALREADY_RESTOCKED":
            item["reason_short"] = card["reason_short"]
        deals.append(item)
        book.setdefault(item["merchant_id"], item.copy())

    for merchant in bundle["merchants"]:
        mid = merchant["merchant_id"]
        review = labels.get(mid, {})
        signals = review.get("positive", {})
        # A book-only account has no current deal to score. Use reviewed evidence
        # and category/location instead of inventing a sale or a cap.
        if mid not in book:
            action = "SKIP_NO_ACTION"
            if "capacity_overload" in signals:
                action = "HOLD_OVERLOADED"
            elif "wants_price_call" in signals:
                action = "CALL_PRICE_CHECK"
            elif "positive_volume" in signals:
                action = "FOLLOW_UP"
            book[mid] = dict(merchant_id=mid, merchant_name=merchant["merchant_name"],
                             rep_name=owners[merchant["merchant_rep_id"]], action=action,
                             deal_name=merchant["category"] + " · " + merchant["city"],
                             evidence=[], truncated=False, warnings=[])
        item = book[mid]
        if merchant["do_not_contact"] or review.get("merchant_opt_out") or "merchant_opt_out" in signals:
            item["action"] = "SKIP_DNC_OR_OPTOUT"
        elif review.get("should_call") and item["action"] in ("SKIP_LOW_EV", "SKIP_NO_ACTION"):
            item["action"] = "FOLLOW_UP"
        if "rep_guidance" in review and (item["action"] == "FOLLOW_UP" or review.get("merchant_opt_out")):
            item["guidance"] = review["rep_guidance"]

        rid = signals.get("merchant_opt_out") or review.get("record_id")
        if not rid and not item["evidence"]:
            rid = next((signals[s] for s in ("capacity_overload", "wants_price_call", "positive_volume")
                        if s in signals), None)
        if rid:
            record = next(r for r in prepare_merchant(merchant).records if r.record_id == rid)
            item["evidence"] = [dict(text=record.text, source=record.source, date=record.date,
                                     record_id=rid, is_truncated=record.is_truncated)]
    return {"today": deals, "book": list(book.values())}
