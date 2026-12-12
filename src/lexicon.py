"""Guarded rule lexicon for merchant free text (offline detector + auto-reply guard).

Ported from `analysis/deepdive.py` (Mystery C, "guarded categories", spot-checked on the pack)
and extended with: per-match negation handling, same-message conflict guards, source scoping
and quantity extraction. Input text must already be cleaned by `text_hygiene.clean_text`
(mojibake repaired, smart punctuation folded to ASCII, whitespace collapsed).

This is a deterministic heuristic, not a validated classifier: it is the offline fallback and
the safety net for the LLM extractor, and every hit is returned with its exact character span
so a human can read the quote before acting.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_I = re.IGNORECASE

# ----------------------------------------------------------------------------- sentence / negation
_SENT_BREAK = re.compile(r"[.!?]+(?=\s|$)|\n")
_NEGATOR = re.compile(
    r"\b(?:not|no|never|don'?t|doesn'?t|didn'?t|isn'?t|aren'?t|wasn'?t|won'?t|wouldn'?t|without|nothing|hardly|neither|nor)\b",
    _I,
)
_CLAUSE_BREAK = re.compile(r"[.!?;:,()\n]|\b(?:but|however|though|although|so|and|then)\b", _I)


def sentence_spans(text: str) -> list[tuple[int, int]]:
    """(start, end) spans of sentences in `text`, trimmed of surrounding whitespace."""
    spans: list[tuple[int, int]] = []
    start = 0
    for m in _SENT_BREAK.finditer(text):
        spans.append((start, m.end()))
        start = m.end()
    spans.append((start, len(text)))
    out = []
    for a, b in spans:
        while a < b and text[a].isspace():
            a += 1
        while b > a and text[b - 1].isspace():
            b -= 1
        if b > a:
            out.append((a, b))
    return out


def sentence_of(text: str, pos: int) -> tuple[int, int]:
    for a, b in sentence_spans(text):
        if a <= pos < b:
            return a, b
    return 0, len(text)


def is_negated(text: str, start: int, window_words: int = 4) -> bool:
    """True if a negator sits in the same clause within `window_words` words before `start`.

    "no need to top it up to 30" -> the cap request is negated;
    "we're not fully booked"     -> the capacity claim is negated.
    """
    prefix = text[max(0, start - 100):start]
    last = None
    for m in _CLAUSE_BREAK.finditer(prefix):
        last = m
    if last is not None:
        prefix = prefix[last.end():]
    words = prefix.split()[-window_words:]
    return bool(_NEGATOR.search(" ".join(words)))


# ----------------------------------------------------------------------------- patterns
_NUM = r"(?P<n>\d{1,4})"
# a number followed by one of these is a time/size/price, not a voucher cap
_NOT_UNIT = (
    r"(?!\s*(?:%|per\b|people|persons|guests|covers|pax\b|mins?\b|minutes|hours?\b|hrs?\b|pm\b|am\b|"
    r"weeks?\b|wks?\b|days?\b|months?\b|years?\b|sessions?\b|kids|children|adults|tables?\b|seats?\b|"
    r"o'?clock|th\b|st\b|nd\b|rd\b|:\d|\.\d))"
)


def _c(*patterns: str) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(p, _I) for p in patterns)


CAP_REQUEST = _c(
    rf"\byes please to a top[ -]?up,?\s+{_NUM}\b{_NOT_UNIT}",
    rf"\b(?:raise|up|increase|bump|take|put|move|lift|set|top|push|go|bring)"
    rf"(?: it| the cap| the limit| that| this| them| it up| up)?(?: up)? to {_NUM}\b{_NOT_UNIT}",
    rf"\bmake it (?:up to )?{_NUM}\b{_NOT_UNIT}",
    rf"\bcap (?:it )?(?:at|to|of) {_NUM}\b{_NOT_UNIT}(?! for now)",
    rf"\b(?:increase|raise|up|lift|bump|extend)\s+(?:the\s+|our\s+)?(?:limit|cap|number|allocation|vouchers?|quantity)\b"
    rf"[^.?!]{{0,40}}?\bto {_NUM}\b{_NOT_UNIT}",
)
CAP_MULTIPLIER = _c(
    r"\b(?:could you |can you |please |pls |just )?(?P<m>double|triple) (?:it|the cap|the limit|the vouchers)\b",
)
CAP_NEG = _c(
    r"keeping the cap at|leave the cap at|\bstay(?:ing)? at\b|\bkeep it at\b|moving from|no need to top|"
    r"not raising|don'?t raise|on its own|already (?:at|set to|on)\b"
)

OPT_OUT_HARD = _c(
    r"\b(?:don'?t|do not|never)\s+(?:call|ring|phone|contact)\b"
    r"(?!\s+(?:me\s+)?(?:before|after|until|till|between|at|on|during|in the|this (?:morning|afternoon|evening)))",
    r"\bno (?:more )?(?:phone )?calls\b",
    r"\bstop (?:calling|ringing|phoning|chasing)\b",
    r"\bleave (?:me|us) (?:alone|be)\b",
    r"\bno chasing\b|\bdon'?t chase\b",
)
OPT_OUT_SOFT = _c(
    r"\bleave (?:it|the deal|the voucher|them) (?:alone|be|sold out|as (?:it is|it stands|is))\b",
    r"\bkeep (?:it|the deal|them) sold out\b",
    r"\bnot interested\b",
    r"\bhappy to leave\b[^.!?]{0,60}\bas it (?:is|stands)\b",
)

NO_RAISE = _c(
    r"\b(?:don'?t|do not|pls don'?t|please don'?t)\s+(?:raise|rasie|increase|lift|up)\b",
    r"\bnot (?:raising|increasing|lifting)\b",
    r"\bpass on raising\b|\bnot interested in a higher cap\b",
    r"\bleave (?:the )?cap\b",
    r"\bnot taking (?:any )?more\b",
)
EXPLICIT_OVERLOAD = _c(
    r"\bfully booked\b",
    r"\bbooked (?:up|out|solid)\b",
    r"\bturn(?:ed|ing|s)? (?:customers? |cust |people |us |me |them )?away\b",
    r"\boverwhelmed\b",
    r"\bstop sending\b(?=$|[.,!?:;]|\s+(?:more )?(?:customers|bookings|vouchers|people)\b)",
)
CAPACITY_AFFIRM = EXPLICIT_OVERLOAD + _c(
    r"\bat (?:full )?capacity\b",
    r"\bswamped\b",
    r"\bfull (?:until|till|this week|this month|for (?:the )?(?:next|rest))\b",
    r"\btoo many (?:for (?:us|me|them|her|him)|vouchers|bookings|customers|to (?:cope|handle|manage))\b",
)
# The same words in a UK rep's shorthand describe demand unless the note reports overload.
REPLY_CAPACITY = CAPACITY_AFFIRM + _c(
    r"\brammed\b|\brushed off (?:our|my) feet\b",
    r"\b(?:we are|we're|i'm|i am|we were|they're|she's|he's) (?:completely |totally |absolutely )?full\b",
)
REP_DEMAND = _c(
    r"\brammed\b",
    r"\bfull\b(?=\s*(?:$|[.,!?:;-]|(?:and|but|so|again|today|tonight|on|at|every|send|raise)\b))",
)
# Already negative in form ("can't cope"), so a preceding negator ("Dont raise it we cant cope")
# must not cancel them: these are not negation-checked.
CANNOT_FULFIL = _c(
    r"\b(?:can'?t|cannot|unable to|struggling to) (?:cope|keep up|fit (?:any|more|them|anyone)|"
    r"(?:take|accept) (?:any )?(?:more|extra)|fulfill? bookings)\b",
)
CAPACITY_NEGFORM = CANNOT_FULFIL + _c(
    r"\bno (?:more )?(?:space|room|availability|slots)\b",
    r"\b(?:doesn'?t|does not|don'?t|do not) want (?:any )?more (?:bookings|vouchers|customers|people)\b",
)
_FULL_KIND = re.compile(r"full|booked", _I)
_POSITIVE_TAIL = re.compile(r"\b(?:so|happy|yes|raise|more|bring)\b", _I)
_NEG_TAIL = re.compile(r"\b(?:don'?t|can'?t|cannot|cant|no|not|never)\b", _I)

CUSTOMER_PAIN = _c(
    r"\bno (?:slots?|availability|appointments?|appts?|dates|tables|spaces)\b(?! (?:issues?|problems?))",
    r"\b(?:couldn'?t|could not|can'?t|cannot|cant|never) (?:get|got|find|found|book) (?:a |an |any |one )?(?:single )?"
    r"(?:slot|date|booking|appointment|appt|table|space|session)s?\b",
    r"\bfully booked\b|\bbooked (?:up|solid|out)\b|\bswamped\b",
    r"\btook (?:\d+|two|three|four|five|six|seven|eight|nine|ten) (?:weeks|months) to (?:arrange|book|get)\b",
    r"\b(?:\d+|six|eight|ten) ?(?:weeks?|wks?) (?:wait|of messaging|to arrange)\b",
    r"\bearliest\b[^.]{0,20}?\b(?:\d+|six|eight) ?(?:weeks?|wks?)\b",
    r"\bwaiting (?:\d+|six|eight|ten|several) weeks\b",
)

WANTS_CALL = _c(
    r"\b(?:call|ring|phone) (?:me|us)\b(?!\s+(?:if|whenever|anytime|any time|back if)\b)",
    r"\bgive (?:me|us) a (?:call|ring|bell)\b",
    r"\bspeak (?:to|with) (?:someone|somebody|a person|you|my rep)\b",
    r"\b(?:can|could|would) (?:someone|somebody|you) (?:please )?(?:call|ring|phone)\b",
    r"\b(?:love|like|want|need) (?:a |to have a )?(?:call|chat|word)\b",
    r"\b(?:a call|a chat|a word) (?:would be|first|please)\b",
    r"\bchat about\b",
    r"\btalk (?:to someone |to you )?about (?:the )?(?:price|pricing|deal|offer|terms)\b",
)

BROKEN_LINK_STRONG = _c(
    r"\bblank screen\b|\blogged me out\b|\btim(?:ing|ed|es) out\b|\bkeeps? crashing\b|\bpage not found\b",
    r"\b(?:asks?|asked|wants?) me to (?:log|sign) ?in\b|\bnever set up a password\b|\bno password\b|\bpassword\b",
    r"\b(?:404|403|500|502|503)\b(?!\s*(?:vouchers|covers|people))",
    r"\blink (?:has |had )?expired\b|\bexpired link\b|\bno permission\b|\bnot authori[sz]ed\b|\baccess denied\b",
    r"\bnot gone through\b|\bjust spins\b|\bkeeps? spinning\b",
)
BROKEN_LINK_CONTEXTUAL = _c(
    r"\berror\b|\bnot working\b|\b(?:doesn'?t|didn'?t|won'?t|wouldn'?t) (?:work|open|load|let me)\b|"
    r"\bcan'?t get (?:the |it )?(?:link )?to (?:open|load|work)\b|\bnothing happen(?:s|ed)?\b|\bbroken\b|\bfailed\b|\binvalid\b",
)
_LINK_CONTEXT = re.compile(r"\b(?:link|button|page|site|website|log ?in|sign ?in|password|click(?:ed)?|screen|app|portal)\b", _I)

POSITIVE_VOLUME = _c(
    r"\bwants? (?:loads |lots |a lot |many |heaps )?more (?:vouchers|bookings|customers|sales|covers|volume|people|business)\b",
    r"\bmore vouchers\b",
    r"\bas many as (?:you )?(?:like|can|want|possible)\b",
    r"\bas high as (?:you )?(?:can|like|want|possible)\b",
    r"\bhappy to (?:go|raise|increase|lift|push|take) (?:it |the cap )?(?:higher|bigger|up|more)\b",
    r"\bkeen to (?:keep (?:the )?momentum|keep going|do more|go bigger|grow|push|sell more)\b",
    r"\bcan (?:take|handle|fit|do) (?:a lot |loads |plenty |lots |way )?more\b",
    r"\b(?:plenty of|lots of|loads of) (?:room|space|capacity|availability|slots)\b",
    r"\broom for (?:a lot |loads |plenty )?more\b",
    r"\bcould do with (?:more|the business|some more)\b",
    r"\bbring (?:it|them) on\b",
    r"\b(?:quiet|slow) (?:week|month|spell|patch|period|at the moment|this (?:week|month))\b",
)

ALREADY_AUTO = _c(
    r"\bauto(?:matic)?[ -]?top[ -]?ups?\b|\btops? itself up\b|\b(?:weekly|monthly) top-?up\b|"
    r"\btop-?up is (?:on|already|scheduled)\b|\breplenish(?:es)? (?:by|on) its\b|\brefills? itself\b|"
    r"\btops? up automatically\b|\bauto[- ]?replenish\w*\b",
)
ALERTS_OPT_OUT = _c(
    r"\bstop (?:sending|emailing|these|the emails|messaging|texting)\b|\bplease stop\b(?!\s+(?:calling|ringing))|"
    r"\bunsubscribe\b|\btake (?:us|me) off\b|\bturn (?:these|them) off\b|\bno more (?:emails|alerts|of these)\b|"
    r"\bopt (?:me |us )?out\b",
)
PHISHING = _c(
    r"\bphishing\b|\bscam\b|\bfake\b|\bspam\b|\bjunk folder\b|\blook(?:s|ed)? dodgy\b|\bis this (?:real|genuine|legit)\b",
)

# Which signals may be read from which source. Rep notes are the rep's account of a past call,
# so they never create a cap request or a call request (the merchant's own words must).
SOURCE_SIGNALS: dict[str, frozenset[str]] = {
    "deal_alert_replies": frozenset({
        "explicit_cap_request", "merchant_opt_out", "prefers_no_calls", "capacity_overload", "wants_price_call",
        "broken_link", "positive_volume", "alerts_opt_out", "already_auto_topup", "phishing_concern",
    }),
    "rep_notes": frozenset({"merchant_opt_out", "capacity_overload", "positive_volume", "already_auto_topup"}),
    "reviews": frozenset({"customer_capacity_pain", "capacity_overload"}),
    "refunds": frozenset({"customer_capacity_pain"}),
}


@dataclass(frozen=True)
class Hit:
    signal: str
    start: int
    end: int
    family: str
    qty: int | None = None
    multiplier: float | None = None


def _iter(patterns, text, signal, family, negation_checked):
    for pat in patterns:
        for m in pat.finditer(text):
            if negation_checked and is_negated(text, m.start()):
                continue
            yield m, Hit(signal, m.start(), m.end(), family)


def scan_message(text: str, source: str) -> list[Hit]:
    """All guarded signal hits in one cleaned message, with exact spans into `text`."""
    allowed = SOURCE_SIGNALS.get(source, frozenset())
    if not text or not allowed:
        return []
    hits: list[Hit] = []

    def want(sig: str) -> bool:
        return sig in allowed

    # --- explicit cap request (qty) -------------------------------------------------------
    caps: list[Hit] = []
    if want("explicit_cap_request"):
        for pat in CAP_REQUEST:
            for m in pat.finditer(text):
                if is_negated(text, m.start()):
                    continue
                n = int(m.group("n"))
                if not 1 <= n <= 5000:
                    continue
                caps.append(Hit("explicit_cap_request", m.start(), m.end(), "cap_qty", qty=n))
        for pat in CAP_MULTIPLIER:
            for m in pat.finditer(text):
                if is_negated(text, m.start()):
                    continue
                mult = 2.0 if m.group("m").lower() == "double" else 3.0
                caps.append(Hit("explicit_cap_request", m.start(), m.end(), "cap_mult", multiplier=mult))
        # sentence-level negative guard ("keeping the cap at 20", "no need to top it up to 30")
        kept = []
        for h in caps:
            a, b = sentence_of(text, h.start)
            if any(p.search(text[a:b]) for p in CAP_NEG):
                continue
            kept.append(h)
        caps = kept

    auto = [h for _, h in _iter(ALREADY_AUTO, text, "already_auto_topup", "auto", True)] if want("already_auto_topup") else []
    if auto:
        caps = []  # "already on auto top-up ... to 30" describes the schedule, not a request (deepdive guard)
    hits += caps + auto

    calls = [h for _, h in _iter(WANTS_CALL, text, "wants_price_call", "wants_call", True)] if want("wants_price_call") else []
    hits += calls

    # --- opt-outs -------------------------------------------------------------------------
    if want("merchant_opt_out"):
        for _, h in _iter(OPT_OUT_HARD, text, "merchant_opt_out", "opt_out_hard", False):
            if caps:  # "don't call, just make it 20": a no-call preference next to an explicit request
                hits.append(Hit("prefers_no_calls", h.start, h.end, "opt_out_hard"))
            else:
                hits.append(h)
        if not calls:  # "not interested in a higher cap, but call me about a new deal" is not an opt-out
            hits += [h for _, h in _iter(OPT_OUT_SOFT, text, "merchant_opt_out", "opt_out_soft", False)]

    # --- capacity overload ----------------------------------------------------------------
    if source == "reviews":
        hits += [h for _, h in _iter(EXPLICIT_OVERLOAD, text, "capacity_overload", "capacity", True)]
        hits += [h for _, h in _iter(CANNOT_FULFIL, text, "capacity_overload", "capacity", False)]
    elif want("capacity_overload") and not caps:  # an explicit request in the same message wins
        if not calls:  # "don't raise it yet, can someone call me about the price" -> a call ask
            hits += [h for _, h in _iter(NO_RAISE, text, "capacity_overload", "no_raise", False)]
        patterns = REPLY_CAPACITY if source == "deal_alert_replies" else CAPACITY_AFFIRM
        for m, h in _iter(patterns, text, "capacity_overload", "capacity", True):
            if _FULL_KIND.search(m.group(0)):
                _, b = sentence_of(text, m.start())
                tail = text[m.end():b]
                if _POSITIVE_TAIL.search(tail) and not _NEG_TAIL.search(tail):
                    continue  # "fully booked every night so take the cap up to 45"
            hits.append(h)
        hits += [h for _, h in _iter(CAPACITY_NEGFORM, text, "capacity_overload", "capacity", False)]

    if want("customer_capacity_pain"):
        hits += [h for _, h in _iter(CUSTOMER_PAIN, text, "customer_capacity_pain", "customer_pain", True)]

    if want("broken_link"):
        hits += [h for _, h in _iter(BROKEN_LINK_STRONG, text, "broken_link", "link_strong", True)]
        for m, h in _iter(BROKEN_LINK_CONTEXTUAL, text, "broken_link", "link_ctx", True):
            a, b = sentence_of(text, m.start())
            if _LINK_CONTEXT.search(text[a:b]):
                hits.append(h)

    if want("positive_volume"):
        hits += [h for _, h in _iter(POSITIVE_VOLUME, text, "positive_volume", "positive", True)]
        if source == "rep_notes" and not any(h.signal == "capacity_overload" for h in hits):
            hits += [h for _, h in _iter(REP_DEMAND, text, "positive_volume", "positive", True)]
    if want("alerts_opt_out"):
        hits += [h for _, h in _iter(ALERTS_OPT_OUT, text, "alerts_opt_out", "alerts_opt_out", False)]
    if want("phishing_concern"):
        hits += [h for _, h in _iter(PHISHING, text, "phishing_concern", "phishing", True)]

    hits.sort(key=lambda h: (h.start, h.signal))
    return hits


def signals_in(text: str, source: str) -> set[str]:
    return {h.signal for h in scan_message(text, source)}
