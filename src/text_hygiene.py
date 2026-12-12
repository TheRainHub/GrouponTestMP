"""Deterministic cleaning for data-pack and API free text.

Known messes (see analysis/eda_report.md §5):
  * Windows-1252-decoded UTF-8 ("mojibake"): ``theyâ€™d``, ``Â£35``, ``â€œ…â€`` — 1.7% of rep notes, 2.9% of replies.
  * CRM sync replays: the same note written twice with a new ``note_id`` (380 extra notes).
  * Rep notes cut at the CRM's 500-character field limit (2.4%); the ending is lost, so it is *partial*.
  * Blank ``rep_id`` on every note before 2025 (21.2%).
  * Out-of-office / auto-replies to Deal Alerts (7.6% of replies).

Every function is pure and stdlib-only.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Iterable

from . import lexicon

TRUNCATION_LIMIT = 500

# ----------------------------------------------------------------------------- mojibake
def _cp1252_char(b: int) -> str:
    try:
        return bytes([b]).decode("cp1252")
    except UnicodeDecodeError:  # 0x81, 0x8D, 0x8F, 0x90, 0x9D are undefined in cp1252 -> C1 control
        return chr(b)


# char -> original byte, for both the cp1252 rendering and the latin-1 (C1 control) rendering
_CHAR_TO_BYTE: dict[str, int] = {}
for _b in range(256):
    _CHAR_TO_BYTE.setdefault(chr(_b), _b)
for _b in range(256):
    _CHAR_TO_BYTE[_cp1252_char(_b)] = _b

_CONT_CHARS = sorted({_cp1252_char(b) for b in range(0x80, 0xC0)} | {chr(b) for b in range(0x80, 0xC0)})
_CONT = "[" + "".join(re.escape(c) for c in _CONT_CHARS) + "]"
# A UTF-8 lead byte (as cp1252/latin-1 text) followed by the right number of continuation bytes.
_MOJIBAKE_RUN = re.compile(
    rf"(?:[Â-ß]{_CONT}|[à-ï]{_CONT}{{2}}|[ð-ô]{_CONT}{{3}})"
)
# "â€" whose third byte (0x9D, undefined in cp1252) was dropped by an exporter: it was a right double quote.
_ORPHAN_RDQ = re.compile("â€(?!" + _CONT + ")")


def _redecode(m: re.Match[str]) -> str:
    s = m.group(0)
    try:
        return bytes(_CHAR_TO_BYTE[c] for c in s).decode("utf-8")
    except (KeyError, UnicodeDecodeError):
        return s  # not a valid UTF-8 sequence -> leave it, never guess


def fix_mojibake(text: str) -> str:
    """Repair UTF-8 that was decoded as Windows-1252 (or latin-1). Valid UTF-8 text is unchanged.

    Only sequences that re-encode to a *valid* UTF-8 multi-byte character are replaced, so real
    accented words ("café", "pâté", "naïve"), "£" and emoji survive. Runs up to 3 passes for
    double-encoded text.
    """
    if not text:
        return text
    for _ in range(3):
        fixed = _MOJIBAKE_RUN.sub(_redecode, text)
        fixed = _ORPHAN_RDQ.sub("”", fixed)
        if fixed == text:
            break
        text = fixed
    return text


def has_mojibake(text: str | None) -> bool:
    return bool(text) and fix_mojibake(text) != text


# ----------------------------------------------------------------------------- punctuation & whitespace
_PUNCT = str.maketrans({
    "‘": "'", "’": "'", "‚": "'", "‛": "'", "′": "'", "´": "'",
    "“": '"', "”": '"', "„": '"', "‟": '"', "″": '"', "«": '"', "»": '"',
    "‐": "-", "‑": "-", "‒": "-", "–": "-", "—": "-", "―": "-", "−": "-",
    "…": "...",
    " ": " ", " ": " ", " ": " ", " ": " ", " ": " ",
    "​": "", "﻿": "",
})
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_WS = re.compile(r"\s+")


def normalize_punctuation(text: str) -> str:
    """Fold typographic quotes/dashes/ellipsis/odd spaces to ASCII so "don’t" == "don't"."""
    return text.translate(_PUNCT)


def clean_text(text: Any) -> str:
    """Canonical cleaned text: mojibake repaired, punctuation folded, controls removed, whitespace collapsed.

    This is the text the detectors read and the text every quote must be an exact substring of.
    """
    if text is None:
        return ""
    s = str(text)
    s = fix_mojibake(s)
    s = normalize_punctuation(s)
    s = _CONTROL.sub(" ", s)
    return _WS.sub(" ", s).strip()


def normalize_for_match(text: Any) -> str:
    """Case- and whitespace-insensitive form, for quote verification and dedup keys."""
    return clean_text(text).casefold()


def quote_in_text(quote: str, text: str) -> bool:
    """True if `quote` is an exact (case-insensitive, whitespace-normalized) substring of `text`."""
    q = normalize_for_match(quote)
    return bool(q) and q in normalize_for_match(text)


# ----------------------------------------------------------------------------- truncation
def is_truncated(raw_text: Any, limit: int = TRUNCATION_LIMIT) -> bool:
    """Rep notes stored at exactly the CRM field limit were cut off; the ending is lost.

    Measured on the *raw* stored text (before cleaning), because that is what the CRM limited.
    """
    return raw_text is not None and len(str(raw_text)) == limit


# ----------------------------------------------------------------------------- timestamps
def parse_timestamp(ts: Any) -> datetime | None:
    """Parse ISO-ish timestamps ('2026-10-09 13:21:05', '...T13:21:05.120Z', '2026-10-09') to naive UTC."""
    if ts is None:
        return None
    s = str(ts).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        try:
            dt = datetime.fromisoformat(s[:19])
        except ValueError:
            return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def parse_date(ts: Any) -> date | None:
    dt = parse_timestamp(ts)
    return dt.date() if dt else None


def to_second(ts: Any) -> str:
    """Timestamp truncated to the second (the CRM replay key ignores sub-second jitter)."""
    dt = parse_timestamp(ts)
    if dt is None:
        return str(ts or "").strip()[:19].replace("T", " ")
    return dt.replace(microsecond=0).isoformat(sep=" ")


# ----------------------------------------------------------------------------- rep_id fallback
def _blank(v: Any) -> bool:
    return v is None or str(v).strip().lower() in ("", "nan", "none", "null")


def backfill_rep_id(note: dict[str, Any], merchant_rep_id: str | None = None) -> dict[str, Any]:
    """Return a copy of `note` with `rep_id` filled from the merchant's owner when blank.

    `rep_id_source` records where the value came from: 'note', 'merchant_owner_fallback'
    (an inference: the merchant's *current* owner may not have written a pre-2025 note) or 'unknown'.
    """
    out = dict(note)
    if not _blank(note.get("rep_id")):
        out["rep_id"] = str(note["rep_id"]).strip()
        out["rep_id_source"] = "note"
    elif not _blank(merchant_rep_id):
        out["rep_id"] = str(merchant_rep_id).strip()
        out["rep_id_source"] = "merchant_owner_fallback"
    else:
        out["rep_id"] = None
        out["rep_id_source"] = "unknown"
    return out


# ----------------------------------------------------------------------------- CRM replay dedup
def note_dedup_key(note: dict[str, Any]) -> tuple[str, str, str]:
    """Natural key: (merchant_id, created_at to the second, normalized text). `note_id` is ignored."""
    return (
        str(note.get("merchant_id", "")).strip(),
        to_second(note.get("created_at")),
        normalize_for_match(note.get("text")),
    )


def dedupe_rep_notes(notes: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop CRM sync replays. Keeps one row per natural key, preferring a non-blank `rep_id`
    (then the earliest row). Kept rows carry `replay_duplicate_ids` (note_ids dropped). Order of
    first appearance is preserved."""
    groups: dict[tuple[str, str, str], list[tuple[int, dict[str, Any]]]] = {}
    order: list[tuple[str, str, str]] = []
    for i, n in enumerate(notes):
        k = note_dedup_key(n)
        if k not in groups:
            groups[k] = []
            order.append(k)
        groups[k].append((i, n))
    out = []
    for k in order:
        rows = groups[k]
        best_i, best = min(rows, key=lambda r: (_blank(r[1].get("rep_id")), r[0]))
        kept = dict(best)
        kept["replay_duplicate_ids"] = [str(r.get("note_id")) for i, r in rows if i != best_i]
        out.append(kept)
    return out


# ----------------------------------------------------------------------------- auto-replies
_OOO_STRONG = re.compile(
    r"\bout of (?:the )?office\b|\bauto(?:matic|mated)?[- ]?(?:reply|response|responder|message)\b|"
    r"\bautoreply\b|\bon annual leave\b|\baway from (?:my )?(?:e-?mails?|desk|the office)\b|"
    r"\blimited access to (?:my )?e-?mails?\b|\bthis (?:inbox|mailbox) is not monitored\b|"
    r"\b(?:will|shall) (?:reply|respond|get back to you) (?:on|upon|when) (?:my |i )?return\b",
    re.IGNORECASE,
)
_OOO_WEAK = re.compile(
    r"\bon holiday\b|\b(?:i'?m|i am|we'?re|we are) (?:currently )?away\b|\bcurrently (?:away|out)\b|"
    r"\bon (?:maternity|paternity|parental|sick) leave\b|\bback (?:in the office )?on (?:mon|tues|wednes|thurs|fri|satur|sun)day\b",
    re.IGNORECASE,
)
# A real merchant instruction inside an OOO-looking message keeps it. Strong (machine) phrasing
# is only overridden by a merchant decision; weak phrasing by any actionable signal.
_OVERRIDES_STRONG = frozenset({"explicit_cap_request", "merchant_opt_out", "prefers_no_calls"})
_OVERRIDES_WEAK = _OVERRIDES_STRONG | {"wants_price_call", "capacity_overload", "positive_volume", "broken_link", "alerts_opt_out"}


def is_auto_reply(text: Any) -> bool:
    """Out-of-office / auto-reply detection for deal_alert_replies, guarded against real messages.

    "Out of office until Thursday, please email Paige"    -> True
    "I'm away this weekend but make it 20"                -> False (real cap request)
    """
    t = clean_text(text)
    strong = bool(_OOO_STRONG.search(t))
    weak = bool(_OOO_WEAK.search(t))
    if not (strong or weak):
        return False
    found = lexicon.signals_in(t, "deal_alert_replies")
    return not (found & (_OVERRIDES_STRONG if strong else _OVERRIDES_WEAK))


def filter_auto_replies(replies: Iterable[dict[str, Any]], text_key: str = "text") -> tuple[list[dict], list[dict]]:
    """Split replies into (kept, dropped_auto_replies). Each row gets an `is_auto_reply` tag."""
    kept, dropped = [], []
    for r in replies:
        row = dict(r)
        row["is_auto_reply"] = is_auto_reply(r.get(text_key))
        (dropped if row["is_auto_reply"] else kept).append(row)
    return kept, dropped


# ----------------------------------------------------------------------------- pipelines
@dataclass
class HygieneStats:
    rows_in: int = 0
    rows_out: int = 0
    replay_duplicates_dropped: int = 0
    mojibake_fixed: int = 0
    truncated: int = 0
    rep_id_backfilled: int = 0
    auto_replies_dropped: int = 0

    def to_dict(self) -> dict[str, int]:
        return dict(self.__dict__)

    def add(self, other: "HygieneStats") -> "HygieneStats":
        for k, v in other.__dict__.items():
            setattr(self, k, getattr(self, k) + v)
        return self


def prepare_rep_notes(notes: Iterable[dict[str, Any]], merchant_rep_id: str | None = None) -> tuple[list[dict], HygieneStats]:
    """Flag truncation and mojibake on the raw text, dedupe replays, backfill blank rep_id, clean text.

    Output rows keep the raw text in `raw_text` and the cleaned text in `text`.
    """
    notes = list(notes)
    st = HygieneStats(rows_in=len(notes))
    deduped = dedupe_rep_notes(notes)
    st.replay_duplicates_dropped = len(notes) - len(deduped)
    out = []
    for n in deduped:
        raw = "" if n.get("text") is None else str(n.get("text"))
        row = backfill_rep_id(n, merchant_rep_id)
        row["raw_text"] = raw
        row["is_truncated"] = is_truncated(raw)
        row["had_mojibake"] = has_mojibake(raw)
        row["text"] = clean_text(raw)
        st.truncated += row["is_truncated"]
        st.mojibake_fixed += row["had_mojibake"]
        st.rep_id_backfilled += row["rep_id_source"] == "merchant_owner_fallback"
        out.append(row)
    st.rows_out = len(out)
    return out, st


def prepare_replies(replies: Iterable[dict[str, Any]]) -> tuple[list[dict], list[dict], HygieneStats]:
    """Clean deal_alert_replies and drop OOO/auto-replies. Returns (kept, dropped, stats)."""
    replies = list(replies)
    st = HygieneStats(rows_in=len(replies))
    kept, dropped = filter_auto_replies(replies)
    for row in kept + dropped:
        raw = "" if row.get("text") is None else str(row.get("text"))
        row["raw_text"] = raw
        row["had_mojibake"] = has_mojibake(raw)
        row["text"] = clean_text(raw)
    st.mojibake_fixed = sum(r["had_mojibake"] for r in kept)
    st.auto_replies_dropped = len(dropped)
    st.rows_out = len(kept)
    return kept, dropped, st


def prepare_generic(rows: Iterable[dict[str, Any]], text_key: str = "text") -> tuple[list[dict], HygieneStats]:
    """Clean reviews / refunds text (into `text`); raw text kept in `raw_text`."""
    rows = list(rows)
    st = HygieneStats(rows_in=len(rows))
    out = []
    for r in rows:
        raw = "" if r.get(text_key) is None else str(r.get(text_key))
        row = dict(r)
        row["raw_text"] = raw
        row["had_mojibake"] = has_mojibake(raw)
        row["text"] = clean_text(raw)
        st.mojibake_fixed += row["had_mojibake"]
        out.append(row)
    st.rows_out = len(out)
    return out, st
