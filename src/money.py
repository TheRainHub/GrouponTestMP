"""Deterministic money model for a sold-out deal: hard rules first, then expected value.

The LLM never does arithmetic. The detector supplies text *signals* (booleans, a requested cap,
exact quotes); this module turns them plus deal/merchant metadata into an action and pounds.

Every business assumption lives in `MoneyConfig` (frozen). Values marked PLACEHOLDER are
judgment calls awaiting confirmation from VP Dan; the rest are measured on the data pack and
cite the table they come from (analysis/eda_report.md, analysis/routing_and_deepdive.md).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, fields
from decimal import ROUND_HALF_UP, Decimal
from types import MappingProxyType
from typing import Any, Mapping

from .signals import Quote, Signals

# ----------------------------------------------------------------------------- actions
CALL = "CALL"
CALL_PRICE_CHECK = "CALL_PRICE_CHECK"
FULFIL_CAP_REQUEST = "FULFIL_CAP_REQUEST"
SKIP_ALREADY_RESTOCKED = "SKIP_ALREADY_RESTOCKED"
SKIP_AUTO_REPLENISH = "SKIP_AUTO_REPLENISH"
SKIP_DNC_OR_OPTOUT = "SKIP_DNC_OR_OPTOUT"
HOLD_OVERLOADED = "HOLD_OVERLOADED"
SKIP_LOW_EV = "SKIP_LOW_EV"
ACTIONS = (CALL, CALL_PRICE_CHECK, FULFIL_CAP_REQUEST, SKIP_ALREADY_RESTOCKED, SKIP_AUTO_REPLENISH,
           SKIP_DNC_OR_OPTOUT, HOLD_OVERLOADED, SKIP_LOW_EV)

# priority tier per action: sort the rep's list by priority_score descending
_TIER = {FULFIL_CAP_REQUEST: 3, CALL_PRICE_CHECK: 2, CALL: 1}


# ----------------------------------------------------------------------------- derived priors
def cap_raise_prior(gp_per_called_task: float, newcap_ratio_called_vs_left: float) -> float:
    """Incremental GP of one connected call attributable to a bigger cap raise.

    analysis/routing_and_deepdive.md §2 Mystery B: within a size band, Called earns more GP than
    Left alone mostly through *selection* (bigger deals and merchants get called). The only factor
    a call could plausibly cause is the size of the cap raise (new_cap / cap). If Called had Left
    alone's raise ratio, its GP would be GP_called / R, so the call is worth GP_called * (1 - 1/R).
    R <= 1 (no bigger raise) means no causal uplift -> 0. This is an observational *ceiling*.
    """
    if newcap_ratio_called_vs_left <= 1.0:
        return 0.0
    return gp_per_called_task * (1.0 - 1.0 / newcap_ratio_called_vs_left)


# Inputs from routing_and_deepdive.md, cleaned set (window 2025-10-01..2026-09-30, gp30 not null,
# DNC merchants, active auto-replenish deals and Feb-2026 R16 'Deal Alert sent' fake calls excluded):
#   B1 "GP/task" for Called, and B2 "new/cap" ratio Called ÷ Left alone.
_B1_GP_CALLED = {"A": 53.38, "B": 28.29, "C": 16.98, "D": 8.40}
_B2_NEWCAP_RATIO = {"A": 1.14, "B": 1.04, "C": 1.01, "D": 0.98}
# -> A 6.56, B 1.09, C 0.17, D 0.00 per connected call (only band A shows a real cap-raise effect)
_DEFAULT_BAND_PRIOR = {b: round(cap_raise_prior(_B1_GP_CALLED[b], _B2_NEWCAP_RATIO[b]), 2) for b in "ABCD"}


def _ro(d: Mapping[str, float]) -> Mapping[str, float]:
    return MappingProxyType(dict(d))


@dataclass(frozen=True)
class MoneyConfig:
    # --- rep time ---------------------------------------------------------------------------
    rep_hourly_cost_gbp: float = 35.0  # PLACEHOLDER: fully loaded rep cost per hour, pending Dan's number
    # eda_report §2.6 "cleaned": 78,521 rep-minutes over all attempts (incl. failed) / 8,141 connected
    # >=2-min calls = 9.65 min per connected call (1.58 attempts per connected call).
    minutes_per_connected_call: float = 9.65
    # eda_report §2.4: Called / (Called + Attempted) = 8,628 / 14,303 = 60.3% (memo definition).
    # Cleaned-definition yields are higher (75-80%); 0.603 is the conservative choice.
    connect_probability: float = 0.603
    # PLACEHOLDER: ops minutes to apply a merchant-requested cap change (no sales call).
    ops_minutes_per_cap_update: float = 3.0

    # --- refunds ----------------------------------------------------------------------------
    # PLACEHOLDER: GP lost per £1 refunded. 1.0 = the whole refund is lost GP (conservative).
    # Set to the take rate once Dan confirms the merchant share is clawed back on refund.
    refund_gp_multiplier: float = 1.0
    # eda_report §4.1: refund £ on sold-out deals by days after sold-out: 0-30d £69,453,
    # 31-90d £39,323, 91-180d £13,531 -> 43.2% lands after gp_30d's window (not yet netted).
    late_refund_share_post_30d: float = 0.432
    # Refund/GP fallback when the merchant's own 90-day rate is unknown: eda_report §4
    # "refund/GP t+1..t+2" by category; 13+ sold-outs/yr merchants run 13.9%.
    category_refund_rate_prior: Mapping[str, float] = field(
        default_factory=lambda: _ro({"Health & Beauty": 0.168, "Things to Do": 0.127, "Food & Drink": 0.076}),
        hash=False,
    )
    unknown_category_refund_rate: float = 0.118  # eda_report §4 by bucket: Called 11.8%
    repeat_soldout_refund_rate: float = 0.139
    repeat_soldout_threshold: int = 13

    # --- cap-raise value --------------------------------------------------------------------
    band_cap_raise_gp_per_connected_call: Mapping[str, float] = field(
        default_factory=lambda: _ro(_DEFAULT_BAND_PRIOR), hash=False
    )
    # Pre-call cap of Called tasks per band (routing_and_deepdive B1 "cap (pre)"): the band prior
    # applies at this cap and scales linearly with the deal's cap, clamped to cap_scale_bounds.
    band_reference_cap: Mapping[str, float] = field(
        default_factory=lambda: _ro({"A": 43.4, "B": 21.4, "C": 16.3, "D": 14.3}), hash=False
    )
    cap_scale_bounds: tuple[float, float] = (0.5, 2.5)
    # GP per unit of new cap, Left-alone restocked deals (B1 "GP/restocked" / "new_cap"):
    # A 40.04/34.3, B 34.18/22.2, C 25.96/19.5, D 14.28/17.4. Left alone (not Called) because
    # Called's per-unit GP is inflated 13-33% by selection (B2). Used to value a fulfilled request.
    band_gp_per_extra_cap_unit: Mapping[str, float] = field(
        default_factory=lambda: _ro({"A": 1.17, "B": 1.54, "C": 1.33, "D": 0.82}), hash=False
    )
    # PLACEHOLDER: uplift on the cap-raise prior when the merchant has said they want more volume.
    positive_volume_multiplier: float = 1.5

    # --- thresholds -------------------------------------------------------------------------
    min_net_gbp_to_call: float = 2.00
    overload_refund_rate_threshold: float = 0.15
    # Health & Beauty is the one category whose gp30 is already negative after late refunds
    # (eda_report §4: -£0.16), so customer-side "no slots" evidence alone holds the cap there.
    hb_customer_pain_holds: bool = True

    def __post_init__(self) -> None:
        for name in ("connect_probability", "late_refund_share_post_30d"):
            v = getattr(self, name)
            if not 0.0 <= v <= 1.0:
                raise ValueError(f"{name} must be in [0, 1], got {v}")
        for name in ("rep_hourly_cost_gbp", "minutes_per_connected_call", "ops_minutes_per_cap_update",
                     "refund_gp_multiplier", "min_net_gbp_to_call", "positive_volume_multiplier"):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} must be >= 0")
        lo, hi = self.cap_scale_bounds
        if not 0 < lo <= hi:
            raise ValueError("cap_scale_bounds must satisfy 0 < lo <= hi")

    @property
    def rep_cost_per_minute_gbp(self) -> float:
        return self.rep_hourly_cost_gbp / 60.0


DEFAULT_CONFIG = MoneyConfig()


# ----------------------------------------------------------------------------- inputs
_TRUE = {"1", "1.0", "true", "t", "yes", "y"}
_FALSE = {"", "0", "0.0", "false", "f", "no", "n", "none", "null", "nan"}


def parse_flag(value: Any, *, fail_closed: bool = True) -> tuple[bool, bool]:
    """Parse a 0/1-ish flag robustly. Returns (value, was_ambiguous).

    routing trap #8: '1.0', ' 1', 'TRUE', 'yes' all mean set. An unparseable value fails *closed*
    (treated as set) for safety flags such as do_not_contact.
    """
    if isinstance(value, bool):
        return value, False
    if value is None:
        return False, False
    if isinstance(value, (int, float)):
        if isinstance(value, float) and math.isnan(value):
            return False, False
        return value != 0, False
    s = str(value).strip().lower()
    if s in _TRUE:
        return True, False
    if s in _FALSE:
        return False, False
    return fail_closed, True


def _opt_float(v: Any) -> float | None:
    if v is None or (isinstance(v, str) and v.strip() == ""):
        return None
    f = float(v)
    return None if math.isnan(f) else f


def _opt_int(v: Any) -> int | None:
    f = _opt_float(v)
    return None if f is None else int(round(f))


@dataclass(frozen=True)
class DealInput:
    deal_id: str
    merchant_id: str
    size_band: str
    category: str
    cap: int | None
    do_not_contact: Any = False
    has_active_auto_replenish: Any = False
    merchant_gp_30d: float | None = None
    merchant_refund_rate_90d: float | None = None  # refund £ / GP £ over 90 days, as a fraction (0.08 = 8%)
    repeat_soldouts_12m: int | None = None
    sold_out_id: str | None = None
    already_restocked: bool = False

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "DealInput":
        names = {f.name for f in fields(cls)}
        kw = {k: v for k, v in d.items() if k in names}
        kw["deal_id"] = str(kw.get("deal_id", ""))
        kw["merchant_id"] = str(kw.get("merchant_id", ""))
        kw["size_band"] = str(kw.get("size_band", "") or "").strip().upper()
        kw["category"] = str(kw.get("category", "") or "").strip()
        kw["cap"] = _opt_int(kw.get("cap"))
        kw["merchant_gp_30d"] = _opt_float(kw.get("merchant_gp_30d"))
        kw["merchant_refund_rate_90d"] = _opt_float(kw.get("merchant_refund_rate_90d"))
        kw["repeat_soldouts_12m"] = _opt_int(kw.get("repeat_soldouts_12m"))
        return cls(**kw)


@dataclass
class DecisionResult:
    deal_id: str
    merchant_id: str
    action: str
    rule: str
    expected_gross_gp_gbp: float
    rep_time_cost_gbp: float
    expected_late_refund_risk_gbp: float
    expected_net_gbp: float
    priority_score: float
    reason_short: str
    supporting_quotes: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    sold_out_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "deal_id": self.deal_id,
            "sold_out_id": self.sold_out_id,
            "merchant_id": self.merchant_id,
            "action": self.action,
            "rule": self.rule,
            "expected_gross_gp_gbp": self.expected_gross_gp_gbp,
            "rep_time_cost_gbp": self.rep_time_cost_gbp,
            "expected_late_refund_risk_gbp": self.expected_late_refund_risk_gbp,
            "expected_net_gbp": self.expected_net_gbp,
            "priority_score": self.priority_score,
            "reason_short": self.reason_short,
            "supporting_quotes": self.supporting_quotes,
            "warnings": self.warnings,
        }


# ----------------------------------------------------------------------------- arithmetic
def money(x: float) -> float:
    """Round half-up to pennies (not banker's rounding)."""
    return float(Decimal(repr(float(x))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _gbp(x: float) -> str:
    return f"-£{abs(x):.2f}" if x < 0 else f"£{x:.2f}"


def refund_rate_for(deal: DealInput, cfg: MoneyConfig) -> tuple[float, str]:
    """Merchant's own 90-day refund/GP rate, else the higher of the category and repeat-tier priors."""
    if deal.merchant_refund_rate_90d is not None:
        if deal.merchant_refund_rate_90d < 0:
            raise ValueError("merchant_refund_rate_90d must be >= 0")
        return deal.merchant_refund_rate_90d, "merchant"
    prior = cfg.category_refund_rate_prior.get(deal.category, cfg.unknown_category_refund_rate)
    if deal.repeat_soldouts_12m is not None and deal.repeat_soldouts_12m >= cfg.repeat_soldout_threshold:
        prior = max(prior, cfg.repeat_soldout_refund_rate)
    return prior, "prior"


def late_refund_risk(gross_gp: float, refund_rate: float, cfg: MoneyConfig) -> float:
    """Refunds on the incremental sales that land after the 30-day GP window (so are not yet netted)."""
    return max(gross_gp, 0.0) * refund_rate * cfg.late_refund_share_post_30d * cfg.refund_gp_multiplier


def call_economics(deal: DealInput, signals: Signals, cfg: MoneyConfig, warnings: list[str]) -> tuple[float, float, float]:
    """(gross GP, rep time cost, late refund risk) of putting this deal on a rep's call list, unrounded."""
    prior = cfg.band_cap_raise_gp_per_connected_call.get(deal.size_band)
    if prior is None:
        warnings.append(f"unknown size_band {deal.size_band!r}: cap-raise prior set to £0")
        prior = 0.0
    ref = cfg.band_reference_cap.get(deal.size_band)
    if deal.cap is None or not ref:
        if deal.cap is None:
            warnings.append("cap missing: band-average cap assumed")
        scale = 1.0
    else:
        lo, hi = cfg.cap_scale_bounds
        scale = min(max(deal.cap / ref, lo), hi)
    per_connect = prior * scale * (cfg.positive_volume_multiplier if signals.positive_volume else 1.0)
    gross = cfg.connect_probability * per_connect
    # 9.65 min is fully loaded per *connected* call (failed attempts included), so the expected
    # minutes per task worked = p(connect) x 9.65 = total minutes / tasks worked.
    cost = cfg.connect_probability * cfg.minutes_per_connected_call * cfg.rep_cost_per_minute_gbp
    rate, _ = refund_rate_for(deal, cfg)
    return gross, cost, late_refund_risk(gross, rate, cfg)


def fulfil_economics(deal: DealInput, qty: int | None, cfg: MoneyConfig, warnings: list[str]) -> tuple[float, float, float]:
    per_unit = cfg.band_gp_per_extra_cap_unit.get(deal.size_band, 0.0)
    if deal.cap is None or qty is None:
        warnings.append("cap or requested qty missing: GP of the request not valued")
        extra = 0
    else:
        extra = max(qty - deal.cap, 0)
        if qty <= deal.cap:
            warnings.append(f"requested cap {qty} <= current cap {deal.cap}: confirm whether it is a total or an increment")
    gross = extra * per_unit
    cost = cfg.ops_minutes_per_cap_update * cfg.rep_cost_per_minute_gbp
    rate, _ = refund_rate_for(deal, cfg)
    return gross, cost, late_refund_risk(gross, rate, cfg)


def _resolve_requested_qty(deal: DealInput, signals: Signals) -> int | None:
    if signals.explicit_cap_request_qty is not None:
        return signals.explicit_cap_request_qty
    if signals.explicit_cap_request_multiplier is not None and deal.cap is not None:
        return int(round(deal.cap * signals.explicit_cap_request_multiplier))
    return None


def _quote_dicts(signals: Signals, *names: str, limit: int = 3) -> list[dict[str, Any]]:
    qs: list[Quote] = sorted(signals.quotes_for(*names), key=lambda q: q.date or "", reverse=True)
    return [q.to_dict() for q in qs[:limit]]


def _latest_date(signals: Signals, *names: str) -> str:
    ds = sorted((q.date for q in signals.quotes_for(*names) if q.date), reverse=True)
    return f" ({ds[0]})" if ds else ""


# ----------------------------------------------------------------------------- decision
def decide(deal: DealInput | Mapping[str, Any], signals: Signals | Mapping[str, Any] | None = None,
           config: MoneyConfig = DEFAULT_CONFIG) -> DecisionResult:
    """Decide what to do with one sold-out deal. Pure and deterministic."""
    if not isinstance(deal, DealInput):
        deal = DealInput.from_dict(deal)
    if signals is None:
        signals = Signals()
    elif not isinstance(signals, Signals):
        signals = Signals.from_dict(signals, quotes=signals.get("quotes", ()))
    cfg = config
    warnings: list[str] = []

    dnc, dnc_ambiguous = parse_flag(deal.do_not_contact, fail_closed=True)
    auto, auto_ambiguous = parse_flag(deal.has_active_auto_replenish, fail_closed=True)
    if dnc_ambiguous:
        warnings.append(f"do_not_contact={deal.do_not_contact!r} unparseable: treated as set (fail closed)")
    if auto_ambiguous:
        warnings.append(f"has_active_auto_replenish={deal.has_active_auto_replenish!r} unparseable: treated as set")
    if signals.broken_link:
        warnings.append("merchant reported the one-click alert link failing: flag to the Deal Alert flow owners")
    if signals.already_auto_topup and not auto:
        warnings.append("merchant says they are on auto top-up but no active schedule is on file: check schedules")
    if signals.customer_capacity_pain and deal.category != "Health & Beauty":
        warnings.append("customers report no availability: check capacity before raising the cap")
    if signals.phishing_concern:
        warnings.append("merchant thinks the alert email is phishing/spam")

    qty = _resolve_requested_qty(deal, signals)

    def result(action: str, rule: str, reason: str, gross=0.0, cost=0.0, risk=0.0, quotes=(), value_for_priority=None):
        g, c, r = money(gross), money(cost), money(risk)
        net = money(g - c - r)
        tier = _TIER.get(action, 0)
        if tier:
            v = net if value_for_priority is None else value_for_priority
            priority = money(tier * 1000 + min(max(v, 0.0), 999.99))
        else:
            priority = 0.0
        if any(q.get("is_truncated") for q in quotes):
            warnings.append("a supporting rep note was cut at 500 chars: the quoted text is partial")
        return DecisionResult(
            deal_id=deal.deal_id, merchant_id=deal.merchant_id, sold_out_id=deal.sold_out_id,
            action=action, rule=rule, expected_gross_gp_gbp=g, rep_time_cost_gbp=c,
            expected_late_refund_risk_gbp=r, expected_net_gbp=net, priority_score=priority,
            reason_short=reason, supporting_quotes=list(quotes), warnings=warnings,
        )

    # R1: do-not-contact flag or the merchant told us not to call / to leave it sold out
    if dnc:
        return result(SKIP_DNC_OR_OPTOUT, "R1_dnc", "Do-not-contact flag set: no call, leave sold out.")
    if signals.merchant_opt_out:
        return result(SKIP_DNC_OR_OPTOUT, "R1_opt_out",
                      f"Merchant opted out{_latest_date(signals, 'merchant_opt_out')}: no call, leave sold out.",
                      quotes=_quote_dicts(signals, "merchant_opt_out"))

    restocked, _ = parse_flag(deal.already_restocked, fail_closed=False)
    if restocked:
        return result(SKIP_ALREADY_RESTOCKED, "R2_already_restocked",
                      "Already self-restocked via Deal Alert — no call needed")

    # R2: an active auto-replenish schedule restocks 96-100% with or without a call (eda_report §3.1)
    if auto:
        extra = f" Merchant also asked for cap {qty}: check the schedule's top-up." if qty is not None else ""
        return result(SKIP_AUTO_REPLENISH, "R2_auto_replenish",
                      f"Auto top-up schedule active: restocks itself, no call.{extra}",
                      quotes=_quote_dicts(signals, "explicit_cap_request", "already_auto_topup"))

    overload_reason = None
    if signals.capacity_overload:
        overload_reason = f"Capacity problem reported{_latest_date(signals, 'capacity_overload')}. Don't push the cap."
    elif deal.merchant_refund_rate_90d is not None and deal.merchant_refund_rate_90d >= cfg.overload_refund_rate_threshold:
        overload_reason = (f"Refunds are {deal.merchant_refund_rate_90d:.0%} of GP "
                           f"(>= {cfg.overload_refund_rate_threshold:.0%}): fix capacity before raising the cap.")
    elif cfg.hb_customer_pain_holds and deal.category == "Health & Beauty" and signals.customer_capacity_pain:
        overload_reason = "Customers can't get appointments (H&B, late refunds wipe out GP): hold the cap."

    # R3: the merchant asked for a specific cap -> an Ops cap update, not a sales call
    if signals.has_cap_request and overload_reason is None:
        gross, cost, risk = fulfil_economics(deal, qty, cfg, warnings)
        now = f" (now {deal.cap})" if deal.cap is not None else ""
        pref = " Merchant prefers no calls." if signals.prefers_no_calls else ""
        link = " Link failed for them." if signals.broken_link else ""
        return result(FULFIL_CAP_REQUEST, "R3_cap_request",
                      f"Merchant asked for cap {qty if qty is not None else '?'}{now}: Ops cap update, no sales call.{link}{pref}",
                      gross, cost, risk,
                      quotes=_quote_dicts(signals, "explicit_cap_request", "broken_link", "prefers_no_calls"))

    # R4: capacity overload / very high refunds / H&B with customers unable to book
    if overload_reason is not None:
        if signals.has_cap_request:
            overload_reason += f" (A cap of {qty} was requested: confirm capacity first.)"
        return result(HOLD_OVERLOADED, "R4_overloaded", overload_reason,
                      quotes=_quote_dicts(signals, "capacity_overload", "customer_capacity_pain", "explicit_cap_request"))

    gross, cost, risk = call_economics(deal, signals, cfg, warnings)

    # R5: the merchant asked for a call about price / terms -> call, but don't push the cap blindly
    if signals.wants_price_call:
        return result(CALL_PRICE_CHECK, "R5_price_call",
                      f"Merchant asked for a call{_latest_date(signals, 'wants_price_call')} about price/terms: call, don't push the cap.",
                      gross, cost, risk, quotes=_quote_dicts(signals, "wants_price_call"),
                      value_for_priority=deal.merchant_gp_30d or 0.0)

    # R6: expected value
    g, c, r = money(gross), money(cost), money(risk)
    net = money(g - c - r)
    breakdown = f"GP {_gbp(g)} - time {_gbp(c)} - refunds {_gbp(r)}"
    if net >= cfg.min_net_gbp_to_call:
        upside = ", merchant wants volume" if signals.positive_volume else ""
        return result(CALL, "R6_ev_call",
                      f"Band {deal.size_band}, cap {deal.cap}{upside}: est. net {_gbp(net)} ({breakdown}).",
                      gross, cost, risk, quotes=_quote_dicts(signals, "positive_volume"))
    return result(SKIP_LOW_EV, "R6_ev_skip",
                  f"Est. net {_gbp(net)} < {_gbp(cfg.min_net_gbp_to_call)} min ({breakdown}): leave alone.",
                  gross, cost, risk)


def rank(decisions: list[DecisionResult]) -> list[DecisionResult]:
    """Phone-list order: priority desc, then net desc, then deal_id for determinism."""
    return sorted(decisions, key=lambda d: (-d.priority_score, -d.expected_net_gbp, d.deal_id))
