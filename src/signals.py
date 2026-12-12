"""Shared signal schema used by the detector (rules + LLM), the money model and the output JSON.

One schema for both detector modes: the offline rule extractor and the LLM extractor both
produce a `Signals` object, and `Signals.to_dict()` is the per-merchant JSON written to disk.
"""
from __future__ import annotations

from dataclasses import dataclass, field, fields
from typing import Any, Iterable

SCHEMA_VERSION = "1.0"

# Boolean signals. Comments say what each means and which decision rule consumes it.
BOOL_SIGNALS: tuple[str, ...] = (
    "merchant_opt_out",        # "don't call", "leave it sold out", "no chasing"   -> SKIP_DNC_OR_OPTOUT
    "capacity_overload",       # merchant: full / can't cope / don't raise          -> HOLD_OVERLOADED
    "customer_capacity_pain",  # customers can't get slots (reviews, refunds)       -> HOLD if Health & Beauty
    "wants_price_call",        # merchant asks for a call (price / deal terms)      -> CALL_PRICE_CHECK
    "broken_link",             # one-click alert link / login failed                -> warning (fix the flow)
    "positive_volume",         # merchant wants more volume                         -> EV uplift multiplier
    "alerts_opt_out",          # "stop sending these emails" (not a call opt-out)   -> warning
    "already_auto_topup",      # merchant says they are on auto top-up              -> warning if no schedule
    "phishing_concern",        # merchant thinks the alert is spam / phishing       -> warning
    "prefers_no_calls",        # "don't call, just make it 20": no-call preference next to a request
)
CAP_REQUEST_SIGNAL = "explicit_cap_request"
QUOTE_SIGNALS: tuple[str, ...] = BOOL_SIGNALS + (CAP_REQUEST_SIGNAL,)
SOURCES: tuple[str, ...] = ("rep_notes", "deal_alert_replies", "reviews", "refunds")


@dataclass
class Quote:
    """An exact quote: `text` is a verbatim substring of the cleaned record text."""

    text: str
    source: str
    record_id: str
    date: str | None
    signal: str
    is_truncated: bool = False
    origin: str = "rules"  # rules | llm | llm_cache

    def to_dict(self) -> dict[str, Any]:
        return {
            "signal": self.signal,
            "text": self.text,
            "source": self.source,
            "record_id": self.record_id,
            "date": self.date,
            "is_truncated": self.is_truncated,
            "origin": self.origin,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Quote":
        return cls(
            text=str(d["text"]),
            source=str(d.get("source", "")),
            record_id=str(d.get("record_id", "")),
            date=d.get("date"),
            signal=str(d.get("signal", "")),
            is_truncated=bool(d.get("is_truncated", False)),
            origin=str(d.get("origin", "rules")),
        )


@dataclass(frozen=True)
class Record:
    """One cleaned free-text record, the unit both detector modes read and quote from."""

    source: str
    record_id: str
    merchant_id: str
    date: str | None  # ISO date (YYYY-MM-DD) or None if unparseable
    text: str  # cleaned text (text_hygiene.clean_text): every quote is a substring of this
    is_truncated: bool = False


@dataclass
class Evidence:
    """A quote supporting one signal, plus a parsed cap quantity for cap requests."""

    quote: Quote
    qty: int | None = None
    multiplier: float | None = None
    order: int = 0  # tie-breaker for records with the same date (input order)


@dataclass
class Signals:
    merchant_opt_out: bool = False
    capacity_overload: bool = False
    customer_capacity_pain: bool = False
    wants_price_call: bool = False
    broken_link: bool = False
    positive_volume: bool = False
    alerts_opt_out: bool = False
    already_auto_topup: bool = False
    phishing_concern: bool = False
    prefers_no_calls: bool = False
    explicit_cap_request_qty: int | None = None
    explicit_cap_request_multiplier: float | None = None  # "double it" -> 2.0 (resolved against cap later)
    quotes: list[Quote] = field(default_factory=list)

    # ------------------------------------------------------------------ helpers
    @property
    def has_cap_request(self) -> bool:
        return self.explicit_cap_request_qty is not None or self.explicit_cap_request_multiplier is not None

    def quotes_for(self, *signal_names: str) -> list[Quote]:
        wanted = set(signal_names)
        return [q for q in self.quotes if q.signal in wanted]

    def active(self) -> list[str]:
        out = [n for n in BOOL_SIGNALS if getattr(self, n)]
        if self.has_cap_request:
            out.append(CAP_REQUEST_SIGNAL)
        return out

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {n: bool(getattr(self, n)) for n in BOOL_SIGNALS}
        d["explicit_cap_request_qty"] = self.explicit_cap_request_qty
        d["explicit_cap_request_multiplier"] = self.explicit_cap_request_multiplier
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None, quotes: Iterable[dict[str, Any] | Quote] = ()) -> "Signals":
        d = d or {}
        known = {f.name for f in fields(cls)} - {"quotes"}
        kwargs: dict[str, Any] = {}
        for name in BOOL_SIGNALS:
            if name in d:
                kwargs[name] = bool(d[name])
        qty = d.get("explicit_cap_request_qty")
        kwargs["explicit_cap_request_qty"] = int(qty) if qty not in (None, "") else None
        mult = d.get("explicit_cap_request_multiplier")
        kwargs["explicit_cap_request_multiplier"] = float(mult) if mult not in (None, "") else None
        unknown = set(d) - known - {"quotes"}
        if unknown:
            raise ValueError(f"unknown signal field(s): {sorted(unknown)}")
        sig = cls(**kwargs)
        raw_quotes = list(quotes) or list(d.get("quotes") or [])
        sig.quotes = [q if isinstance(q, Quote) else Quote.from_dict(q) for q in raw_quotes]
        return sig
