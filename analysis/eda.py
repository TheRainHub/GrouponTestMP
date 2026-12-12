#!/usr/bin/env python3
"""EDA / audit of the UK Local Groupon restock-call data pack.

Reproduces and stress-tests the Sales Analytics memo ("connected restock calls
>= 2 min are worth ~GBP 11.08 GP per call, ~GBP 340k/yr") and writes a
Markdown report.

    python -I analysis/eda.py --data analize/data          # unzipped folder
    python -I analysis/eda.py --data data-pack.zip         # zip, read in place
    python -I analysis/eda.py                              # auto-detect

Design rules
  * Schema first: every CSV is read as plain text and profiled. Each concept
    the analysis needs (sold-out date, GP, call duration, ...) is then mapped
    to a column by name candidates. The mapping is printed in the report, so a
    wrong guess is visible, never silent.
  * Deterministic: sampling is seeded (42); sorts are stable; no clock or
    randomness in the numbers.
  * Fault isolated: a section that fails writes its traceback into the report
    and the run continues.
  * Offline: pandas + numpy only. No network, no external APIs.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import re
import sys
import traceback
import zipfile
from pathlib import Path

import numpy as np
import pandas as pd

# --------------------------------------------------------------------------
# constants
# --------------------------------------------------------------------------
SEED = 42
ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SOURCES = [
    ROOT / "analize" / "data", ROOT / "analysis" / "data", ROOT / "data",
    ROOT / "analize" / "data-pack.zip", ROOT / "data-pack.zip",
    ]
PRIYA = {"n": 30534, "Called": 36.53, "Attempted": 20.29, "Left alone": 18.98,
         "lift": 11.08, "annual": 340_000, "weekly": 600}
WIN_START, WIN_END = pd.Timestamp("2025-10-01"), pd.Timestamp("2026-10-01")  # [start, end)
MIG_MONTHS = pd.period_range("2025-05", "2026-10", freq="M")
PRE_END = pd.Period("2025-12", "M")
BUCKETS = ["Called", "Attempted", "Left alone"]
CONNECT_SEC = 120
MAX_SANE_CALL_SEC = 4 * 3600
TARGET_REPS = ["Renee Walsh", "Marcus Bell"]
NULL_TOKENS = {"", "null", "none", "nan", "nat", "n/a", "na", "#n/a", "nil", "-", "--", "undefined", "<na>"}
TRUE_TOKENS = {"true", "t", "yes", "y", "1", "1.0"}
FALSE_TOKENS = {"false", "f", "no", "n", "0", "0.0"}
def _nc(p: str) -> str:
    """Turn capturing groups into non-capturing ones (pandas warns on capture groups in str.contains)."""
    return re.sub(r"\((?!\?)", "(?:", p)


BOT_RE = re.compile(r"sys|bot|auto|integr|sync|api|admin|migrat|import|etl|service|batch|script|"
                    r"test|dummy|unknown|unassigned|crm|^0+$|^-|^none$", re.I)
MOJIBAKE_RE = re.compile(r"â€|Ã[\u0080-\u00bf]|Â[\u0080-\u00bf\u00a0 ]|ï»¿|\ufffd")
OOO_RE = re.compile(
    r"(?:out of (the )?office|\booo\b|auto[- ]?reply|automatic reply|autoreply|away (from|until|on)|"
    r"on (annual |maternity |paternity )?leave|currently away|limited access to (my )?e-?mail|"
    r"will (respond|reply|get back) (to you )?(on|when|upon) (my )?return|do not reply|no-?reply|"
    r"this (mailbox|inbox) is (not )?monitored|thank you for your (e-?mail|message)[.,!]? (i|we) (am|are|will))",
    re.I)
OOO_RE = re.compile(_nc(OOO_RE.pattern), re.I)

NEG_LEX = {
    "capacity_overload": r"\b(at|over|beyond|no|full) capacity\b|\bcan'?t cope\b|\bcannot cope\b|\bcouldn'?t cope\b|"
                         r"\boverwhelm\w*|\bswamped\b|\bfully booked\b|\bbooked (up|solid)\b|\btoo (many|busy)\b|"
                         r"\bno (availability|slots|appointments)\b|\bshort[- ]staffed\b|\bstaff(ing)? shortage|"
                         r"\bwaiting list\b|\bbacklog\b|\bstretched\b|\brun off (our|their) feet\b",
    "do_not_push": r"\bdon'?t (raise|increase|push|up|call)\b|\bdo not (raise|increase|push|call|contact)\b|"
                   r"\bno more (vouchers|deals|sales|customers)\b|\bstop (selling|the deal|calling|contacting)\b|"
                   r"\bpause (the |our )?(deal|campaign)\b|\b(lower|reduce|cut) (the |our )?cap\b|\bremove us\b|"
                   r"\btake (us|the deal|it) (off|down)\b|\bnot (raise|increase) the cap\b|\bkeep (the )?cap\b",
    "hates_groupon": r"\bhate(s|d)? groupon\b|\bnever again\b|\brip[- ]?off\b|\bwaste of (time|money)\b|"
                     r"\b(losing|lose|lost) money\b|\bnot worth (it|the hassle)\b|\bregret\w*\b|\bfurious\b|"
                     r"\bdisgusted\b|\btrading standards\b|\bsolicitor\b|\blegal action\b|\bchargebacks?\b|"
                     r"\bcommission\b.{0,40}\b(too high|ridiculous|steep|daylight robbery|killing)",
    "closing": r"\bclos(ing|ed) (down|for good|permanently|the business|our doors)\b|\bshutting (down|up)\b|"
               r"\bgoing (out of business|bust|into administration)\b|\bceased trading\b|"
               r"\bselling (the|my|our) business\b|\bretir(e|ing)\b|\bliquidat\w*|\bin administration\b|"
               r"\bpermanently closed\b|\bno longer (trading|in business|operating)\b|\bwinding (up|down)\b",
    "customer_capacity_pain": r"\bcouldn'?t (get|book|find) (an? )?(appointment|booking|slot|table|date)\b|"
                              r"\bno (appointments?|availability|dates) (available|for (weeks|months))\b|"
                              r"\bwaited (weeks|months)\b|\bcancel+ed (my|our) (booking|appointment)\b|"
                              r"\bnot honou?red\b|\brefused (my|the|our) voucher\b|\bvoucher (wasn'?t|not) accepted\b|"
                              r"\bfully booked for\b|\bimpossible to book\b",
}
POS_LEX = {
    "wants_volume": r"\bmore (volume|vouchers|customers|sales|bookings|covers)\b|"
                    r"\b(raise|increase|lift|up|double|bump) (the |our |my )?cap\b|"
                    r"\bhappy (for you )?to (raise|increase|take more|go again)\b|\bcan (take|handle) (a lot |many |far )?more\b|"
                    r"\bspare capacity\b|\bquiet (period|season|month|week|patch)s?\b|"
                    r"\bfill (the |our )?(slots|gaps|diary|tables|chairs|rooms)\b|\bwants? (more|another|to run again|to extend)\b|"
                    r"\bextend (the )?(deal|campaign)\b|\brelaunch\w*|\brun (it )?again\b|\bplenty of (room|space|capacity)\b",
    "expanding": r"\bnew (site|location|branch|premises|clinic|salon|venue|studio)\b|\bsecond (site|location|branch|venue)\b|"
                 r"\bexpand(ing|ed)?\b|\bopening (a|another|our)\b|\bhired (more|new|extra)\b|\b(extra|more) staff\b",
    "positive": r"\b(love|loves|loving) groupon\b|\bgreat results\b|\bdelighted\b|\bbest (month|deal|quarter) (ever|we'?ve had)\b|"
                r"\bthrilled\b|\bfantastic (results|response)\b",
}
NEG_RE = {k: re.compile(_nc(v), re.I) for k, v in NEG_LEX.items()}
POS_RE = {k: re.compile(_nc(v), re.I) for k, v in POS_LEX.items()}
NEGATION_RE = re.compile(r"\b(?:don'?t|do not|not|never|no|can'?t|cannot|won'?t|wouldn'?t|shouldn'?t|stop|without|refuse[sd]?)\b"
                         r"[^.!?;,]{0,25}$", re.I)


def pos_hit(text: str, rx: re.Pattern) -> bool:
    """Positive-lexicon match that is not negated just before it ("don't raise the cap" is not upside)."""
    for m in rx.finditer(text):
        if not NEGATION_RE.search(text[max(0, m.start() - 40):m.start()]):
            return True
    return False

TABLE_KEYS = {
    "sold_outs": ["sold_out_deals", "sold_outs", "soldouts", "sold_out_tasks", "sold_out"],
    "activities": ["activities", "crm_activities", "activity"],
    "reps": ["reps", "sales_reps", "rep", "users", "employees"],
    "merchants": ["merchants", "merchant", "merchant_dim", "dim_merchants", "merchant_accounts"],
    "deals": ["deals", "deal_dim", "dim_deals"],
    "mm": ["merchant_months", "merchant_monthly", "merchant_month"],
    "auto": ["auto_replenish_schedules", "auto_replenish", "replenish_schedules"],
    "alerts": ["deal_alert_sends", "alert_sends", "deal_alerts"],
    "replies": ["deal_alert_replies", "alert_replies"],
    "notes": ["rep_notes", "notes"],
    "reviews": ["reviews", "customer_reviews"],
    "refunds": ["refunds", "refund_requests"],
}


# --------------------------------------------------------------------------
# formatting helpers
# --------------------------------------------------------------------------
def _isna(x) -> bool:
    try:
        return x is None or bool(pd.isna(x))
    except (TypeError, ValueError):
        return False


def fmt(x, dp=2):
    if _isna(x):
        return "–"
    if isinstance(x, (bool, np.bool_)):
        return "Y" if x else "N"
    if isinstance(x, (int, np.integer)):
        return f"{int(x):,}"
    if isinstance(x, (float, np.floating)):
        if float(x).is_integer() and abs(x) >= 1000:
            return f"{int(x):,}"
        return f"{x:,.{dp}f}"
    if isinstance(x, pd.Timestamp):
        return x.strftime("%Y-%m-%d") if x == x.normalize() else x.strftime("%Y-%m-%d %H:%M:%S")
    return str(x)


def esc(s: str) -> str:
    return str(s).replace("|", "\\|").replace("\r", " ").replace("\n", " ⏎ ")


def md_table(df: pd.DataFrame | None, index=True, dp=2, max_rows=80) -> str:
    if df is None or len(df) == 0:
        return "_(no rows)_\n"
    d = df.copy()
    if index:
        d = d.reset_index()
    note = ""
    if len(d) > max_rows:
        note = f"_({len(d) - max_rows:,} more rows not shown)_\n"
        d = d.head(max_rows)
    cols = [esc(c) for c in d.columns]
    out = ["| " + " | ".join(cols) + " |", "|" + "|".join(["---"] * len(cols)) + "|"]
    for row in d.itertuples(index=False):
        out.append("| " + " | ".join(esc(fmt(v, dp)) for v in row) + " |")
    return "\n".join(out) + "\n" + note


def is_target(name: str, target: str) -> bool:
    """'Walsh, Renee' / 'renee.walsh' / 'Renee Walsh' all match 'Renee Walsh'."""
    toks = re.findall(r"[a-z]+", str(name).lower())
    return all(t in toks for t in re.findall(r"[a-z]+", target.lower()))


def pct(x, dp=1):
    return "–" if _isna(x) else f"{100 * x:.{dp}f}%"


def gbp(x, dp=2):
    if _isna(x):
        return "–"
    return f"-£{abs(x):,.{dp}f}" if x < 0 else f"£{x:,.{dp}f}"


def bar(v, vmax, width=24):
    if _isna(v) or not vmax:
        return ""
    return "█" * int(round(width * v / vmax))


class Report:
    def __init__(self):
        self.body: list[str] = []
        self.findings: list[tuple[int, int, str]] = []

    def h(self, n, t):
        self.body.append(f"\n{'#' * n} {t}\n")

    def p(self, t=""):
        self.body.append(t + "\n")

    def t(self, df, **kw):
        self.body.append(md_table(df, **kw))

    def f(self, prio: int, text: str):
        """Executive finding; lower prio = higher in the list."""
        self.findings.append((prio, len(self.findings), text))


# --------------------------------------------------------------------------
# parsing helpers
# --------------------------------------------------------------------------
def nullish(s: pd.Series) -> pd.Series:
    v = s.astype(str).str.strip().str.lower()
    return (v.isin(NULL_TOKENS) | s.isna()).astype(bool)


ISO_RE = r"^\d{4}-\d{2}-\d{2}(?:[ T]\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?)?(?:Z|[+-]\d{2}:?\d{2})?$"
SLASH_RE = r"^\d{1,2}/\d{1,2}/\d{2,4}(?:[ T]\d{1,2}:\d{2}(?::\d{2})?)?$"
YM_RE = r"^\d{4}-\d{2}$"
EPOCH_RE = r"^\d{9,13}(?:\.\d+)?$"
DATE_VAL_RE = re.compile(r"^\d{4}-\d{2}(-\d{2})?([ T]\d{1,2}:\d{2}.*)?$|^\d{1,2}/\d{1,2}/\d{2,4}( .*)?$|"
                         r"^\d{1,2} [A-Za-z]{3,9} \d{4}")
DATE_NAME_RE = re.compile(r"(_at|_ts|date|time|timestamp|month|_on|start|end|since|until)$|date|^ts$", re.I)


def dt_format_class(raw: pd.Series) -> pd.Series:
    r = raw.astype(str).str.strip()
    out = pd.Series("other", index=raw.index, dtype=object)
    out[r.str.match(EPOCH_RE)] = "epoch"
    out[r.str.match(SLASH_RE)] = "dd/mm or mm/dd"
    out[r.str.match(YM_RE)] = "yyyy-mm"
    out[r.str.match(r"^\d{4}-\d{2}-\d{2}$")] = "yyyy-mm-dd"
    out[r.str.match(r"^\d{4}-\d{2}-\d{2}[ T]")] = "iso datetime"
    out[r.str.match(r".*(Z|[+-]\d{2}:?\d{2})$") & r.str.match(r"^\d{4}-")] = "iso+tz"
    out[nullish(raw)] = "null"
    return out


def parse_dt(s: pd.Series):
    """Parse mixed-format timestamps to naive UTC. Returns (series, format_counts)."""
    raw = s.astype(str).str.strip()
    nl = nullish(raw)
    out = pd.Series(pd.NaT, index=s.index, dtype="datetime64[ns]")
    fm: dict[str, int] = {}

    def put(mask, parsed, label):
        if not mask.any():
            return
        v = parsed
        if getattr(v.dt, "tz", None) is not None:
            v = v.dt.tz_convert(None)
        out.loc[mask] = v.astype("datetime64[ns]").to_numpy()
        fm[label] = int(mask.sum())

    m_iso = ~nl & raw.str.match(ISO_RE)
    m_ym = ~nl & raw.str.match(YM_RE)
    m_sl = ~nl & raw.str.match(SLASH_RE)
    m_ep = ~nl & raw.str.match(EPOCH_RE)
    m_ot = ~nl & ~(m_iso | m_ym | m_sl | m_ep)
    if m_iso.any():
        put(m_iso, pd.to_datetime(raw[m_iso], format="ISO8601", utc=True, errors="coerce"), "ISO")
    if m_ym.any():
        put(m_ym, pd.to_datetime(raw[m_ym] + "-01", format="%Y-%m-%d", errors="coerce"), "YYYY-MM")
    if m_sl.any():
        parts = raw[m_sl].str.extract(r"^(\d{1,2})/(\d{1,2})/").astype(int)
        monthfirst = bool((parts[1] > 12).any() and not (parts[0] > 12).any())
        put(m_sl, pd.to_datetime(raw[m_sl], dayfirst=not monthfirst, format="mixed", errors="coerce"),
            "mm/dd/yyyy" if monthfirst else "dd/mm/yyyy")
    if m_ep.any():
        n = pd.to_numeric(raw[m_ep], errors="coerce")
        unit = "ms" if n.median() > 1e11 else "s"
        put(m_ep, pd.to_datetime(n, unit=unit, errors="coerce"), f"epoch-{unit}")
    if m_ot.any():
        put(m_ot, pd.to_datetime(raw[m_ot], format="mixed", dayfirst=True, errors="coerce", utc=True), "other")
    bad = int((~nl & out.isna()).sum())
    if bad:
        fm["unparsed"] = bad
    return out, fm


def to_num(s: pd.Series):
    raw = s.astype(str).str.strip()
    nl = nullish(raw)
    cleaned = (raw.str.replace(r"(?i)gbp", "", regex=True)
               .str.replace(r"[£$€,\s]", "", regex=True)
               .str.replace(r"^\((.+)\)$", r"-\1", regex=True))
    x = pd.to_numeric(cleaned.where(~nl), errors="coerce").astype(float)
    plain = pd.to_numeric(raw.where(~nl), errors="coerce")
    info = {"needed_cleaning": int((plain.isna() & x.notna()).sum()),
            "unparseable": int((~nl & x.isna()).sum())}
    return x, info


def to_bool(s: pd.Series) -> pd.Series:
    v = s.astype(str).str.strip().str.lower()
    out = pd.Series(np.nan, index=s.index, dtype=float)
    out[v.isin(TRUE_TOKENS)] = 1.0
    out[v.isin(FALSE_TOKENS)] = 0.0
    return out


def clean_str(s: pd.Series, is_id: bool = False) -> pd.Series:
    v = s.astype(str).str.strip()
    if is_id:
        v = v.str.replace(r"^(-?\d+)\.0+$", r"\1", regex=True)
    return v.where(~nullish(v), None).astype(object)


def infer_kind(name: str, s: pd.Series) -> str:
    nn = s[~nullish(s)].astype(str).str.strip()
    if len(nn) == 0:
        return "empty"
    smp = nn.sample(3000, random_state=SEED) if len(nn) > 3000 else nn
    if smp.str.match(DATE_VAL_RE).mean() >= 0.8:
        return "datetime"
    if DATE_NAME_RE.search(name) and smp.str.fullmatch(r"\d{9,13}(\.\d+)?").mean() >= 0.8:
        return "datetime"
    low = smp.str.lower()
    if low.isin(TRUE_TOKENS | FALSE_TOKENS).mean() >= 0.98 and low.nunique() <= 4:
        return "bool"
    num = pd.to_numeric(smp.str.replace(r"(?i)gbp|[£$€,\s]", "", regex=True), errors="coerce").notna().mean()
    if num >= 0.95:
        return "id" if re.search(r"(^|_)id$", name, re.I) else "numeric"
    if smp.str.len().mean() >= 40:
        return "text"
    return "categorical"


MOJI_MAP = [("â€™", "’"), ("â€˜", "‘"), ("â€œ", "“"), ("â€\x9d", "”"), ("â€", "”"), ("â€“", "–"), ("â€”", "—"),
            ("â€¦", "…"), ("Ã©", "é"), ("Ã¨", "è"), ("Ã¶", "ö"), ("Ã¼", "ü"), ("Â£", "£"), ("Â ", " "), ("Â", "")]


def fix_mojibake(t: str) -> str:
    if not isinstance(t, str) or not MOJIBAKE_RE.search(t):
        return t
    try:
        return t.encode("cp1252").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        for a, b in sorted(MOJI_MAP, key=lambda x: -len(x[0])):
            t = t.replace(a, b)
        return t


def norm_text(t: str) -> str:
    t = fix_mojibake(t) if isinstance(t, str) else ""
    t = t.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    return re.sub(r"\s+", " ", t).strip()


# --------------------------------------------------------------------------
# loading
# --------------------------------------------------------------------------
def _read_csv_bytes(b: bytes):
    info = {"bytes": len(b), "sha256": hashlib.sha256(b).hexdigest()[:16], "bom": b.startswith(b"\xef\xbb\xbf")}
    try:
        text = b.decode("utf-8-sig")
        info["encoding"] = "utf-8"
    except UnicodeDecodeError:
        text = b.decode("utf-8-sig", errors="replace")
        info["encoding"] = f"utf-8 with {text.count(chr(0xFFFD)):,} invalid bytes replaced"
    info["crlf"] = "\r\n" in text[:200_000]
    try:
        df = pd.read_csv(io.StringIO(text), dtype=str, keep_default_na=False, na_filter=False)
        info["bad_lines"] = 0
    except pd.errors.ParserError:
        df = pd.read_csv(io.StringIO(text), dtype=str, keep_default_na=False, na_filter=False,
                         engine="python", on_bad_lines="skip")
        info["bad_lines"] = "some skipped (ParserError)"
    df.columns = [str(c).strip() for c in df.columns]
    return df, info


def load_pack(src: Path):
    tables, info = {}, {}

    def add(name, b, path):
        key = Path(name).stem.lower().strip()
        df, inf = _read_csv_bytes(b)
        inf["path"] = path
        if key in tables:
            inf["note"] = f"duplicate stem; replaced {info[key]['path']}"
        tables[key], info[key] = df, inf

    def from_zip(zp: Path):
        with zipfile.ZipFile(zp) as z:
            for zi in sorted(z.infolist(), key=lambda i: i.filename):
                fn = zi.filename
                if zi.is_dir() or not fn.lower().endswith(".csv") or "__MACOSX" in fn or Path(fn).name.startswith("._"):
                    continue
                add(fn, z.read(zi), f"{zp.name}:{fn}")

    if src.is_file() and zipfile.is_zipfile(src):
        from_zip(src)
    elif src.is_dir():
        for p in sorted(src.rglob("*.csv")):
            add(p.name, p.read_bytes(), str(p.relative_to(src)))
        if not tables:
            for zp in sorted(src.rglob("*.zip")):
                from_zip(zp)
    else:
        raise SystemExit(f"Not a directory or zip: {src}")
    if not tables:
        raise SystemExit(f"No CSV files found in {src}")
    return tables, info


def pick(df: pd.DataFrame, cands, regex=None, exclude=()):
    cols = [c for c in df.columns if c not in exclude]
    low = {c.lower().strip(): c for c in cols}
    for c in cands:
        if c.lower() in low:
            return low[c.lower()]
    if regex:
        for c in cols:
            if re.search(regex, c, re.I):
                return c
    return None


# --------------------------------------------------------------------------
# context + preparation
# --------------------------------------------------------------------------
class Ctx:
    def __init__(self, raw, info):
        self.raw: dict[str, pd.DataFrame] = raw
        self.info = info
        self.tk: dict[str, str] = {}
        for k, names in TABLE_KEYS.items():
            for n in names:
                if n in raw:
                    self.tk[k] = n
                    break
        self.mapping: list[dict] = []
        self.parse_notes: list[str] = []
        self.kinds: dict[tuple[str, str], str] = {}
        self.SO = self.ACT = self.REPS = self.MER = self.NOTES = self.MM = None
        self.AUTO = self.ALERTS = self.REPLIES = self.REVIEWS = self.REFUNDS = None
        self.links: dict[str, pd.DataFrame] = {}
        self.priya = None
        self.SOw = None
        self.clean = None
        self.flags: dict = {}

    def T(self, key):
        k = self.tk.get(key)
        return None if k is None else self.raw[k]

    def m(self, table, concept, col, note=""):
        self.mapping.append({"table": table, "concept": concept, "column": col or "— not found —", "parse notes": note})


def _dt(C, tname, df, col, concept):
    if col is None:
        C.m(tname, concept, None)
        return pd.Series(pd.NaT, index=df.index, dtype="datetime64[ns]")
    s, fm = parse_dt(df[col])
    C.m(tname, concept, col, ", ".join(f"{k}:{v:,}" for k, v in fm.items()))
    return s


def _num(C, tname, df, col, concept):
    if col is None:
        C.m(tname, concept, None)
        return pd.Series(np.nan, index=df.index, dtype=float)
    x, inf = to_num(df[col])
    note = []
    if inf["needed_cleaning"]:
        note.append(f"{inf['needed_cleaning']:,} values needed £/comma stripping")
    if inf["unparseable"]:
        note.append(f"{inf['unparseable']:,} unparseable")
    C.m(tname, concept, col, "; ".join(note))
    return x


def _str(C, tname, df, col, concept):
    C.m(tname, concept, col)
    if col is None:
        return pd.Series(None, index=df.index, dtype=object)
    return clean_str(df[col], is_id=bool(re.search(r"(_id$|^id$|owner)", concept)))


def _bool(C, tname, df, col, concept):
    if col is None:
        C.m(tname, concept, None)
        return pd.Series(np.nan, index=df.index, dtype=float)
    b = to_bool(df[col])
    unk = int((b.isna() & ~nullish(df[col])).sum())
    C.m(tname, concept, col, f"{unk:,} non-boolean values" if unk else "")
    return b


def prep_reps(C):
    r = C.T("reps")
    if r is None:
        C.REPS = pd.DataFrame(columns=["rep_id", "name", "team"])
        return
    tn = C.tk["reps"]
    rid = pick(r, ["rep_id", "id", "user_id", "owner_id", "employee_id"], r"id$")
    name = pick(r, ["rep_name", "name", "full_name", "display_name", "owner_name"], r"name")
    df = pd.DataFrame(index=r.index)
    df["rep_id"] = _str(C, tn, r, rid, "rep_id")
    if name:
        df["name"] = _str(C, tn, r, name, "rep name")
    else:
        fn = pick(r, ["first_name", "firstname", "given_name"])
        ln = pick(r, ["last_name", "lastname", "surname", "family_name"])
        C.m(tn, "rep name", f"{fn} + {ln}")
        df["name"] = (r[fn].astype(str).str.strip() + " " + r[ln].astype(str).str.strip()) if fn and ln else None
    df["team"] = _str(C, tn, r, pick(r, ["team", "team_name", "squad", "pod", "group", "sales_team"], r"team"), "team")
    df["rep_region"] = _str(C, tn, r, pick(r, ["region", "territory", "patch"], r"region"), "rep region")
    C.REPS = df.drop_duplicates("rep_id")


def prep_merchants(C):
    mr = C.T("merchants")
    if mr is None:
        C.MER = None
        return
    tn = C.tk["merchants"]
    df = pd.DataFrame(index=mr.index)
    df["merchant_id"] = _str(C, tn, mr, pick(mr, ["merchant_id", "id"], r"merchant.*id"), "merchant_id")
    df["merchant_name"] = _str(C, tn, mr, pick(mr, ["merchant_name", "name", "business_name", "trading_name"], r"name"), "merchant name")
    for concept, cands, rx in [
        ("category", ["category", "merchant_category", "primary_category", "vertical"], r"categ"),
        ("size_band", ["size_band", "merchant_size_band", "band", "size_tier", "tier", "size"], r"band"),
        ("region", ["region", "merchant_region", "area", "territory"], r"region"),
        ("owner", ["owner_id", "account_owner_id", "owner_rep_id", "rep_id", "account_manager_id", "am_id", "assigned_rep_id"],
         r"(owner|rep|manager).*id"),
    ]:
        df[concept] = _str(C, tn, mr, pick(mr, cands, rx), concept)
    dnc_since = pick(mr, ["do_not_contact_since", "dnc_since", "dnc_date", "do_not_contact_at", "dnc_at"],
                     r"(dnc|do.?not).*(since|date|_at)")
    dnc = pick(mr, ["do_not_contact", "dnc", "do_not_call", "is_dnc", "dnc_flag"], r"do.?not|dnc", exclude=(dnc_since,))
    df["dnc"] = _bool(C, tn, mr, dnc, "do_not_contact")
    df["dnc_since"] = _dt(C, tn, mr, dnc_since, "do_not_contact since") if dnc_since else pd.NaT
    C.MER = df.drop_duplicates("merchant_id")


def prep_sold_outs(C):
    so = C.T("sold_outs")
    tn = C.tk["sold_outs"]
    df = pd.DataFrame(index=so.index)
    sid = pick(so, ["sold_out_id", "soldout_id", "sold_out_task_id", "task_id", "so_id", "id"], r"sold.?out.*id")
    df["so_id"] = _str(C, tn, so, sid, "sold_out_id") if sid else ("SO" + so.index.astype(str))
    if not sid:
        C.m(tn, "sold_out_id", None, "synthesised from row number")
    df["deal_id"] = _str(C, tn, so, pick(so, ["deal_id", "deal_uuid", "deal"], r"deal.*id"), "deal_id")
    df["merchant_id"] = _str(C, tn, so, pick(so, ["merchant_id", "merchant_uuid", "merchant"], r"merchant.*id"), "merchant_id")
    ts_col = pick(so, ["sold_out_at", "sold_out_ts", "sold_out_date", "soldout_at", "sold_out_time", "sold_out_on",
                       "event_ts", "event_at", "created_at", "date"], r"sold.?out.*(at|date|ts|time)")
    df["ts"] = _dt(C, tn, so, ts_col, "sold-out timestamp")
    for concept, cands, rx in [
        ("category", ["category", "deal_category", "merchant_category", "vertical", "category_name"], r"categ"),
        ("size_band", ["size_band", "merchant_size_band", "band", "size_tier", "tier"], r"band"),
        ("region", ["region", "merchant_region", "area", "territory"], r"region"),
        ("owner", ["owner_id", "account_owner_id", "owner_rep_id", "rep_id", "assigned_rep_id", "account_manager_id"],
         r"(owner|rep).*id"),
    ]:
        df[concept] = _str(C, tn, so, pick(so, cands, rx), concept)
    df["gp30"] = _num(C, tn, so, pick(so, ["gp_30d_after_gbp", "gp_30d_gbp", "gp_30d_after"], r"gp.*30|30d.*gp"), "gp_30d_after_gbp")

    rcols = [c for c in so.columns if re.search("restock", c, re.I)]
    r_ts = r_flag = r_lag = None
    for c in rcols:
        k = infer_kind(c, so[c])
        if k == "datetime" and r_ts is None:
            r_ts = c
        elif k == "bool" and r_flag is None:
            r_flag = c
        elif k == "numeric" and r_lag is None and re.search(r"day|hour|lag|time", c, re.I):
            r_lag = c
    df["restock_ts"] = _dt(C, tn, so, r_ts, "restock timestamp")
    if r_flag:
        df["restocked"] = _bool(C, tn, so, r_flag, "restocked flag")
    elif r_ts:
        df["restocked"] = df["restock_ts"].notna().astype(float)
        C.m(tn, "restocked flag", f"derived: {r_ts} not null")
    else:
        df["restocked"] = np.nan
        C.m(tn, "restocked flag", None)
    df["restock_lag"] = _num(C, tn, so, r_lag, "time-to-restock (numeric)") if r_lag else np.nan
    cap = pick(so, ["cap_raised", "cap_raise", "cap_increased", "cap_increase", "raised_cap"], r"cap.*(rais|incr)")
    df["cap_raised"] = _bool(C, tn, so, cap, "cap raised flag") if cap else np.nan
    dnc = pick(so, ["do_not_contact", "dnc", "do_not_call", "is_dnc"], r"do.?not|dnc")
    df["dnc"] = _bool(C, tn, so, dnc, "do_not_contact (on sold-out row)") if dnc else np.nan
    df["_src_row"] = np.arange(len(df))

    # enrichment from merchants for missing concepts
    if C.MER is not None:
        mer = C.MER.set_index("merchant_id")
        for concept in ["category", "size_band", "region", "owner", "dnc"]:
            if concept in mer and mer[concept].notna().any():
                mapped = df["merchant_id"].map(mer[concept])
                if df[concept].isna().mean() > 0.5:
                    df[concept] = mapped
                    C.m(tn, concept, f"← {C.tk['merchants']}.{concept}", "enriched via merchant_id")
                elif concept in ("category", "size_band", "region", "owner"):
                    both = df[concept].notna() & mapped.notna()
                    if both.any():
                        agree = (df.loc[both, concept] == mapped[both]).mean()
                        C.parse_notes.append(f"sold_outs.{concept} agrees with merchants.{concept} on {agree:.1%} of rows")
        df["book_owner"] = df["merchant_id"].map(mer["owner"]) if "owner" in mer else None
        df["merchant_name"] = df["merchant_id"].map(mer["merchant_name"])
        df["dnc_since"] = df["merchant_id"].map(mer["dnc_since"]) if "dnc_since" in mer else pd.NaT
    else:
        df["book_owner"] = df["owner"]
        df["merchant_name"] = None
        df["dnc_since"] = pd.NaT
    df["book_owner"] = df["book_owner"].where(df["book_owner"].notna(), df["owner"])
    df["dnc"] = df["dnc"].fillna(0.0)
    df["month"] = df["ts"].dt.to_period("M")
    df["size_band"] = df["size_band"].fillna("(blank)")
    df["category"] = df["category"].fillna("(blank)")
    df["region"] = df["region"].fillna("(blank)")
    dupid = df["so_id"].duplicated()
    if dupid.any():
        C.flags["so_id_dups"] = int(dupid.sum())
        C.parse_notes.append(f"sold_out_deals: {int(dupid.sum()):,} repeated sold_out_id values; repeats suffixed '#n' "
                             "(task-id links attach to the first copy only)")
        df["so_id"] = df["so_id"].astype(str) + np.where(dupid, "#" + df.groupby("so_id").cumcount().astype(str), "")
    C.SO = df.reset_index(drop=True)


def prep_activities(C):
    a = C.T("activities")
    tn = C.tk["activities"]
    df = pd.DataFrame(index=a.index)
    df["act_id"] = _str(C, tn, a, pick(a, ["activity_id", "id", "act_id"], r"activit.*id"), "activity_id")
    df["merchant_id"] = _str(C, tn, a, pick(a, ["merchant_id"], r"merchant.*id"), "merchant_id")
    df["so_id"] = _str(C, tn, a, pick(a, ["sold_out_id", "soldout_id", "sold_out_task_id", "task_id", "so_id"], r"sold.?out.*id"), "sold_out_id")
    df["deal_id"] = _str(C, tn, a, pick(a, ["deal_id"], r"deal.*id"), "deal_id")
    df["owner"] = _str(C, tn, a, pick(a, ["owner_id", "rep_id", "user_id", "created_by", "owner"], r"owner|rep.*id"), "owner_id")
    type_col = pick(a, ["activity_type", "type", "channel", "kind", "activity_kind", "medium"], r"type|channel")
    df["type_raw"] = _str(C, tn, a, type_col, "activity type")
    df["ts"] = _dt(C, tn, a, pick(a, ["activity_at", "activity_ts", "occurred_at", "created_at", "timestamp", "ts",
                                      "activity_date", "date", "start_time", "started_at", "call_start"],
                                  r"(_at|_ts|date|time)$"), "activity timestamp")
    dur_col = pick(a, ["duration_sec", "duration_seconds", "call_duration_sec", "duration_secs", "duration_s",
                       "duration_min", "duration_mins", "duration_minutes", "duration", "call_duration", "talk_time"],
                   r"dur|talk")
    df["dur_raw"] = _num(C, tn, a, dur_col, "duration")
    out_col = pick(a, ["outcome", "result", "call_outcome", "call_result", "disposition", "status", "call_status"],
                   r"outcome|result|disposition|status")
    df["outcome_raw"] = _str(C, tn, a, out_col, "call outcome")

    t = df["type_raw"].fillna("").str.lower()
    df["is_call"] = t.str.contains(r"call|phone|dial|tel", regex=True).to_numpy()
    if not df["is_call"].any() and dur_col:
        df["is_call"] = df["dur_raw"].notna().to_numpy()
        C.parse_notes.append("no call-like activity type values; every row with a duration treated as a call")
    # duration unit
    unit, why = 1.0, ""
    if dur_col and re.search(r"min", dur_col, re.I):
        unit, why = 60.0, "column name says minutes"
    elif dur_col and re.search(r"(^|_)ms$|millis", dur_col, re.I):
        unit, why = 0.001, "column name says milliseconds"
    elif dur_col and re.search(r"sec|_s$", dur_col, re.I):
        unit, why = 1.0, "column name says seconds"
    elif dur_col:
        med = df.loc[df["is_call"] & (df["dur_raw"] > 0), "dur_raw"].median()
        unit, why = (1.0, f"median call duration {med:.1f} -> seconds") if med and med > 20 else (60.0, f"median {med} -> minutes")
    C.flags["dur_unit"] = (unit, why, dur_col)
    df["dur_sec"] = df["dur_raw"] * unit
    df["month"] = df["ts"].dt.to_period("M")

    # per-month unit-shift detection (e.g. seconds -> minutes after a migration)
    calls_pos = df[df["is_call"] & (df["dur_sec"] > 0)]
    med_m = calls_pos.groupby("month")["dur_sec"].median()
    base_m = med_m[med_m.index <= PRE_END]
    base = base_m.median() if len(base_m) else med_m.median()
    factors = {}
    if base and not np.isnan(base):
        for mth, v in med_m.items():
            r = v / base
            for f in (60.0, 1 / 60.0, 1000.0, 0.001):
                if abs(np.log(r * f)) < np.log(1.6):
                    factors[mth] = f
                    break
    C.flags["dur_month_factors"] = factors
    C.flags["dur_month_median"] = med_m
    fac = df["month"].map(factors).astype(float).fillna(1.0)
    df["dur_sec_norm"] = df["dur_sec"] * fac.to_numpy()

    o = df["outcome_raw"].fillna("").str.lower()
    conn_like = o.str.contains(r"connect|answer|spoke|reached|convers|talk|success|completed|live", regex=True)
    neg_like = o.str.contains(r"not|no[_ -]|^no$|^un|fail|miss|voicemail|vm|busy|dis|wrong|left|bounce|declin", regex=True)
    df["out_conn"] = (conn_like & ~neg_like).to_numpy() if out_col else np.zeros(len(df), bool)
    df["has_outcome"] = bool(out_col)

    known = set(C.REPS["rep_id"].dropna()) if C.REPS is not None else set()
    df["owner_blank"] = df["owner"].isna()
    df["owner_known"] = df["owner"].isin(known)
    df["owner_botlike"] = df["owner"].fillna("").str.contains(BOT_RE)
    df["dur_bad"] = (df["dur_sec"] < 0) | (df["dur_sec"] > MAX_SANE_CALL_SEC) | (df["out_conn"] & (df["dur_sec"] == 0))

    # replay duplicates: every raw column except the row id and the owner, with timestamp / duration /
    # type / outcome replaced by their parsed values (so a replay that re-formats a field still matches)
    pk = [c for c in a.columns if re.fullmatch(r"(activity_)?id|act_id|activityid", c, re.I)]
    own = pick(a, ["owner_id", "rep_id", "user_id", "created_by", "owner"], r"owner|rep.*id")
    rest = [c for c in a.columns if c not in pk]
    loose_cols = [c for c in rest if c != own]
    norm_cols = {"ts": df["ts"].dt.floor("s").astype(str), "dur": df["dur_sec"].round(0).astype(str), "t": t, "o": o,
                 "m": df["merchant_id"].astype(str), "s": df["so_id"].astype(str), "d": df["deal_id"].astype(str)}
    parsed_src = {c for c in (type_col, dur_col, out_col) if c}
    ts_src = next((r["column"] for r in C.mapping if r["table"] == tn and r["concept"] == "activity timestamp"), None)
    id_src = {pick(a, ["merchant_id"], r"merchant.*id"), pick(a, ["sold_out_id", "soldout_id", "sold_out_task_id", "task_id", "so_id"], r"sold.?out.*id"),
              pick(a, ["deal_id"], r"deal.*id")}
    other = [c for c in loose_cols if c not in parsed_src | id_src | {ts_src}]
    key = pd.DataFrame(norm_cols)
    for c in other:
        key[c] = a[c].astype(str).str.strip().to_numpy()
    order = np.lexsort((np.arange(len(df)), ~df["owner_known"].to_numpy()))  # keep a known-owner copy if any
    dup_sorted = key.iloc[order].duplicated(keep="first").to_numpy()
    dup = np.empty(len(df), bool)
    dup[order] = dup_sorted
    df["is_dup"] = dup
    C.flags["act_dup_exact"] = int(a[rest].duplicated().sum()) if rest else 0
    C.flags["act_dup_loose"] = int(a[loose_cols].duplicated().sum()) if loose_cols else 0
    C.flags["act_dup_key"] = ("parsed merchant_id, sold_out_id, deal_id, type, timestamp (to the second), duration (s), outcome"
                              + (f" + raw {', '.join(other)}" if other else "") + f"; ignores {', '.join(pk + [own] if own else pk) or 'nothing'}")

    # bulk timestamps (many rows at exactly the same second)
    ts_counts = df["ts"].dt.floor("s").map(df["ts"].dt.floor("s").value_counts())
    df["bulk_ts"] = (ts_counts >= 20).to_numpy()
    df["midnight"] = (df["ts"].notna() & (df["ts"] == df["ts"].dt.normalize())).to_numpy()
    C.ACT = df.reset_index(drop=True)


def prep_notes(C):
    n = C.T("notes")
    if n is None:
        return
    tn = C.tk["notes"]
    df = pd.DataFrame(index=n.index)
    df["note_id"] = _str(C, tn, n, pick(n, ["note_id", "id"], r"note.*id"), "note_id")
    df["merchant_id"] = _str(C, tn, n, pick(n, ["merchant_id"], r"merchant.*id"), "merchant_id")
    df["so_id"] = _str(C, tn, n, pick(n, ["sold_out_id", "soldout_id", "task_id", "so_id"], r"sold.?out.*id"), "sold_out_id")
    rep_col = pick(n, ["rep_id", "owner_id", "author_id", "user_id", "created_by"], r"rep|owner|author")
    df["rep_id"] = _str(C, tn, n, rep_col, "rep_id")
    df["ts"] = _dt(C, tn, n, pick(n, ["created_at", "note_at", "note_ts", "timestamp", "ts", "date", "note_date"],
                                  r"(_at|_ts|date|time)$"), "note timestamp")
    tcol = pick(n, ["note_text", "text", "note", "body", "content", "notes", "comment"], r"text|note|body")
    if tcol is None or infer_kind(tcol, n[tcol]) not in ("text", "categorical"):
        tcol = _longest_text_col(n)
    df["text"] = n[tcol].astype(str) if tcol else ""
    C.m(tn, "note text", tcol)
    df["month"] = df["ts"].dt.to_period("M")
    pk = [c for c in n.columns if re.fullmatch(r"(note_)?id", c, re.I)]
    rest = [c for c in n.columns if c not in pk]
    C.flags["note_dup_exact"] = int(n[rest].duplicated().sum()) if rest else 0
    C.flags["note_dup_loose"] = int(n[[c for c in rest if c != rep_col]].duplicated().sum()) if rest else 0
    key = pd.DataFrame({"m": df["merchant_id"].astype(str), "s": df["so_id"].astype(str),
                        "ts": df["ts"].dt.floor("s").astype(str), "x": df["text"].map(norm_text)})
    used = {tcol, rep_col} | set(pk) | {r["column"] for r in C.mapping if r["table"] == tn}
    for c in [c for c in n.columns if c not in used]:
        key[c] = n[c].astype(str).str.strip().to_numpy()
    df["is_dup"] = key.duplicated(keep="first").to_numpy()
    C.NOTES = df.reset_index(drop=True)


def _longest_text_col(df):
    best, bl = None, 0
    for c in df.columns:
        L = df[c].astype(str).str.len().mean()
        if L > bl and not re.search(r"(^|_)id$", c, re.I) and infer_kind(c, df[c]) in ("text", "categorical"):
            best, bl = c, L
    return best


def prep_text_table(C, key, concept, extra=()):
    d = C.T(key)
    if d is None:
        return None
    tn = C.tk[key]
    df = pd.DataFrame(index=d.index)
    df["merchant_id"] = _str(C, tn, d, pick(d, ["merchant_id"], r"merchant.*id"), "merchant_id")
    df["deal_id"] = _str(C, tn, d, pick(d, ["deal_id"], r"deal.*id"), "deal_id")
    df["ts"] = _dt(C, tn, d, pick(d, ["created_at", "received_at", "replied_at", "review_date", "refund_date",
                                      "refunded_at", "requested_at", "submitted_at", "sent_at", "timestamp", "ts", "date"],
                                  r"(_at|_ts|date|time)$"), "timestamp")
    tcol = pick(d, ["reply_text", "review_text", "reason_text", "refund_reason", "text", "body", "message", "comment",
                    "reason", "content", "reply", "review"], r"text|body|message|comment|reason")
    if tcol is None or infer_kind(tcol, d[tcol]) != "text":
        tcol = _longest_text_col(d) or tcol
    df["text"] = d[tcol].astype(str) if tcol else ""
    C.m(tn, f"{concept} text", tcol)
    for concept2, cands, rx, kind in extra:
        col = pick(d, cands, rx)
        if kind == "num":
            df[concept2] = _num(C, tn, d, col, concept2)
        else:
            df[concept2] = _str(C, tn, d, col, concept2)
    df["month"] = df["ts"].dt.to_period("M")
    return df.reset_index(drop=True)


def prep_mm(C):
    d = C.T("mm")
    if d is None:
        return
    tn = C.tk["mm"]
    df = pd.DataFrame(index=d.index)
    df["merchant_id"] = _str(C, tn, d, pick(d, ["merchant_id"], r"merchant.*id"), "merchant_id")
    mon = _dt(C, tn, d, pick(d, ["month", "month_start", "period", "yyyymm", "month_date"], r"month|period"), "month")
    df["month"] = mon.dt.to_period("M")
    df["gp"] = _num(C, tn, d, pick(d, ["gp_gbp", "gp", "gross_profit_gbp"], r"^gp|gross"), "gp_gbp")
    df["refunds"] = _num(C, tn, d, pick(d, ["refunds_gbp", "refunds", "refund_gbp"], r"refund"), "refunds_gbp")
    dup = df.duplicated(["merchant_id", "month"]).sum()
    if dup:
        C.parse_notes.append(f"merchant_months: {dup:,} duplicate (merchant, month) rows -> summed")
    C.MM = df.groupby(["merchant_id", "month"], as_index=False)[["gp", "refunds"]].sum(min_count=1)


def prep_auto(C):
    d = C.T("auto")
    if d is None:
        return
    tn = C.tk["auto"]
    df = pd.DataFrame(index=d.index)
    df["deal_id"] = _str(C, tn, d, pick(d, ["deal_id"], r"deal.*id"), "deal_id")
    df["merchant_id"] = _str(C, tn, d, pick(d, ["merchant_id"], r"merchant.*id"), "merchant_id")
    df["start"] = _dt(C, tn, d, pick(d, ["start", "start_date", "starts_at", "start_at", "valid_from", "from"], r"start|from"), "schedule start")
    df["end"] = _dt(C, tn, d, pick(d, ["end", "end_date", "ends_at", "end_at", "valid_to", "to", "until"], r"end|until|to$"), "schedule end")
    C.AUTO = df.reset_index(drop=True)


def prep_alerts(C):
    d = C.T("alerts")
    if d is None:
        return
    tn = C.tk["alerts"]
    df = pd.DataFrame(index=d.index)
    df["send_id"] = _str(C, tn, d, pick(d, ["send_id", "alert_send_id", "alert_id", "id"], r"send.*id|alert.*id"), "send_id")
    df["deal_id"] = _str(C, tn, d, pick(d, ["deal_id"], r"deal.*id"), "deal_id")
    df["merchant_id"] = _str(C, tn, d, pick(d, ["merchant_id"], r"merchant.*id"), "merchant_id")
    df["ts"] = _dt(C, tn, d, pick(d, ["sent_at", "send_at", "sent_ts", "created_at", "timestamp", "ts", "date"],
                                  r"(_at|_ts|date|time)$"), "sent timestamp")
    df["alert_type"] = _str(C, tn, d, pick(d, ["alert_type", "type", "template", "reminder_type", "kind", "channel"],
                                           r"type|template|kind"), "alert type")
    C.ALERTS = df.reset_index(drop=True)


def prepare(C, R):
    prep_reps(C)
    prep_merchants(C)
    prep_sold_outs(C)
    prep_activities(C)
    prep_notes(C)
    prep_mm(C)
    prep_auto(C)
    prep_alerts(C)
    C.REPLIES = prep_text_table(C, "replies", "reply", extra=[
        ("send_id", ["send_id", "alert_send_id", "alert_id"], r"send.*id|alert.*id", "str")])
    C.REVIEWS = prep_text_table(C, "reviews", "review", extra=[
        ("rating", ["rating", "stars", "score", "star_rating"], r"rating|star", "num")])
    C.REFUNDS = prep_text_table(C, "refunds", "refund reason", extra=[
        ("amount", ["amount_gbp", "refund_amount_gbp", "refund_gbp", "amount", "refund_amount", "value_gbp"],
         r"amount|gbp|value", "num")])
    attach_flags(C)
    build_links(C)


def attach_flags(C):
    SO = C.SO
    # auto-replenish active at sold-out
    SO["auto_active"] = 0.0
    SO["auto_started_after"] = 0.0
    if C.AUTO is not None:
        A = C.AUTO
        key = "deal_id" if A["deal_id"].notna().mean() > 0.5 else "merchant_id"
        j = SO[["so_id", key, "ts"]].merge(A[[key, "start", "end"]].dropna(subset=[key]), on=key)
        d = j["ts"].dt.normalize()
        act = (j["start"].dt.normalize() <= d) & (j["end"].isna() | (d <= j["end"].dt.normalize()))
        later = (j["start"].dt.normalize() > d) & (j["start"] - j["ts"] <= pd.Timedelta(days=30))
        SO.loc[SO["so_id"].isin(j.loc[act, "so_id"]), "auto_active"] = 1.0
        SO.loc[SO["so_id"].isin(j.loc[later, "so_id"]) & (SO["auto_active"] == 0), "auto_started_after"] = 1.0
        C.flags["auto_key"] = key
        C.flags["auto_bad_ranges"] = int((A["end"].notna() & (A["end"] < A["start"])).sum())
        C.flags["auto_open"] = int(A["end"].isna().sum())
    # alerts within [-1d, +7d] of sold-out
    SO["alert_ts"] = pd.NaT
    if C.ALERTS is not None:
        A = C.ALERTS
        key = "deal_id" if A["deal_id"].notna().mean() > 0.5 else "merchant_id"
        j = SO[["so_id", key, "ts"]].merge(A[[key, "ts", "alert_type"]].rename(columns={"ts": "ats"}).dropna(subset=[key]), on=key)
        dd = (j["ats"] - j["ts"]).dt.total_seconds() / 86400
        j = j[(dd >= -1) & (dd <= 7)]
        first = j.sort_values("ats").drop_duplicates("so_id")
        SO["alert_ts"] = SO["so_id"].map(first.set_index("so_id")["ats"])
        SO["alert_type"] = SO["so_id"].map(first.set_index("so_id")["alert_type"])
        C.flags["alert_key"] = key
    # merchant-month economics around the sold-out month
    if C.MM is not None:
        mm = C.MM.set_index(["merchant_id", "month"])
        for k in (-1, 0, 1, 2, 3):
            idx = pd.MultiIndex.from_arrays([SO["merchant_id"], SO["month"] + k])
            SO[f"mm_gp_{k}"] = mm["gp"].reindex(idx).to_numpy()
            SO[f"mm_ref_{k}"] = mm["refunds"].reindex(idx).to_numpy()
        # share of the merchant's sold-outs that month -> allocate merchant refunds to this sold-out
        n_m = SO.groupby(["merchant_id", "month"])["so_id"].transform("count")
        SO["late_ref_mm_alloc"] = (SO["mm_ref_1"].fillna(0) + SO["mm_ref_2"].fillna(0)) / n_m
    # deal-level refunds from refunds.csv, by days after sold-out
    if C.REFUNDS is not None and C.REFUNDS["amount"].notna().any():
        Rf = C.REFUNDS
        key = "deal_id" if Rf["deal_id"].notna().mean() > 0.5 else "merchant_id"
        # each refund is attributed to the most recent sold-out of the same deal at or before the refund date,
        # so a deal that sells out repeatedly does not have one refund counted against several sold-outs
        r_ = Rf[[key, "ts", "amount"]].rename(columns={"ts": "rts"}).dropna(subset=[key, "rts"]).sort_values("rts")
        s_ = SO[["so_id", key, "ts"]].dropna(subset=[key, "ts"]).sort_values("ts")
        j = pd.merge_asof(r_, s_, left_on="rts", right_on="ts", by=key, direction="backward")
        dd = (j["rts"] - j["ts"]).dt.total_seconds() / 86400
        for lab, lo, hi in [("ref_0_30", -1, 30), ("ref_31_90", 30, 90), ("ref_91_180", 90, 180)]:
            sm = j[(dd > lo) & (dd <= hi)].groupby("so_id")["amount"].sum()
            SO[lab] = SO["so_id"].map(sm).fillna(0.0)
        C.flags["refund_key"] = key
        C.flags["refund_unattributed"] = int(j["so_id"].isna().sum())
    C.SO = SO


def window_links(SO, ACT, key, lo, hi):
    s = SO[["so_id", key, "ts"]].dropna(subset=[key, "ts"]).rename(columns={"ts": "sts"})
    a = ACT[[key, "ts"]].dropna(subset=[key, "ts"]).rename(columns={"ts": "ats"})
    a = a.assign(aidx=a.index.to_numpy())
    sc = s[key].value_counts()
    ac = a[key].value_counts()
    pairs = (sc * ac.reindex(sc.index).fillna(0)).sort_index()
    chunk = (pairs.cumsum() // 3_000_000).astype(int)
    s = s.assign(_c=s[key].map(chunk))
    a = a.assign(_c=a[key].map(chunk)).dropna(subset=["_c"])
    out = []
    a["_c"] = a["_c"].astype(int)
    for c, sg in s.groupby("_c"):
        m = sg.merge(a[a["_c"] == c], on=[key, "_c"])
        d = (m["ats"] - m["sts"]).dt.total_seconds() / 86400
        keep = ((d >= lo) & (d <= hi)).to_numpy()
        out.append(pd.DataFrame({"so_id": m["so_id"].to_numpy()[keep], "aidx": m["aidx"].to_numpy()[keep],
                                 "dt": d.to_numpy()[keep]}))
    return pd.concat(out, ignore_index=True) if out else pd.DataFrame(columns=["so_id", "aidx", "dt"])


def build_links(C):
    SO, ACT = C.SO, C.ACT
    if ACT["so_id"].notna().mean() > 0.3:
        a = ACT[["so_id", "ts"]].assign(aidx=ACT.index.to_numpy()).dropna(subset=["so_id"])
        m = a.merge(SO[["so_id", "ts"]].rename(columns={"ts": "sts"}), on="so_id")
        m["dt"] = (m["ts"] - m["sts"]).dt.total_seconds() / 86400
        C.links["task_id"] = m[["so_id", "aidx", "dt"]]
        C.flags["link_id_match"] = (len(m), int(ACT["so_id"].notna().sum()))
    key = "deal_id" if ACT["deal_id"].notna().mean() > 0.5 and SO["deal_id"].notna().mean() > 0.5 else "merchant_id"
    C.flags["window_key"] = key
    base = window_links(SO, ACT, key, -3, 45)
    for name, lo, hi in [("+0..7d", 0, 7), ("+0..14d", 0, 14), ("+0..30d", 0, 30)]:
        C.links[f"{key}{name}"] = base[(base["dt"] >= lo) & (base["dt"] <= hi)]


def buckets_for(so_ids: pd.Series, L: pd.DataFrame, act_mask: np.ndarray, conn: np.ndarray, attempt: np.ndarray):
    a = L["aidx"].to_numpy().astype(int)
    keep = attempt[a] & act_mask[a]
    Lk = L.loc[keep]
    ak = Lk["aidx"].to_numpy().astype(int)
    att = pd.Index(Lk["so_id"].unique())
    cal = pd.Index(Lk.loc[conn[ak], "so_id"].unique())
    return pd.Series(np.where(so_ids.isin(cal), "Called", np.where(so_ids.isin(att), "Attempted", "Left alone")),
                     index=so_ids.index)


def conn_rules(ACT):
    is_call = ACT["is_call"].to_numpy()
    rules = {
        "call & dur>=2m": is_call & (ACT["dur_sec"] >= CONNECT_SEC).to_numpy(),
    }
    if ACT["has_outcome"].iloc[0] if len(ACT) else False:
        rules["call & outcome=connected & dur>=2m"] = is_call & ACT["out_conn"].to_numpy() & (ACT["dur_sec"] >= CONNECT_SEC).to_numpy()
        rules["call & outcome=connected"] = is_call & ACT["out_conn"].to_numpy()
    rules["call & dur>=2m (unit-normalised)"] = is_call & (ACT["dur_sec_norm"] >= CONNECT_SEC).to_numpy()
    return rules


def window_mask(SO):
    return (SO["ts"] >= WIN_START) & (SO["ts"] < WIN_END)


def band_lift(df, b, gp, comparator="Left alone", weight="Called"):
    d = pd.DataFrame({"band": df["size_band"].to_numpy(), "b": b.to_numpy(), "gp": gp.to_numpy()})
    rows = []
    for band, g in d.groupby("band", sort=True):
        mC = g.loc[g.b == "Called", "gp"].mean()
        comp = g.loc[g.b.isin(["Attempted", "Left alone"]) if comparator == "Not called" else g.b == comparator, "gp"].mean()
        n = g.b.value_counts()
        rows.append({"band": band, "diff": mC - comp, "Called": n.get("Called", 0), "Attempted": n.get("Attempted", 0),
                     "Left alone": n.get("Left alone", 0), "All": len(g)})
    t = pd.DataFrame(rows).dropna(subset=["diff"])
    if t.empty:
        return np.nan
    if isinstance(weight, (dict, pd.Series)):
        w = t["band"].map(weight).fillna(0)
    else:
        w = t["Called"] if weight == "Called" else (t["Attempted"] + t["Left alone"]) if weight == "Unworked" else \
            t["Left alone"] if weight == "Left alone" else t["All"]
    return float((t["diff"] * w).sum() / w.sum()) if w.sum() else np.nan


def scen(df, b, gp, label):
    d = pd.DataFrame({"b": b.to_numpy(), "gp": gp.to_numpy()})
    n = d["b"].value_counts()
    mean = d.groupby("b")["gp"].mean()
    nC, nA, nL = n.get("Called", 0), n.get("Attempted", 0), n.get("Left alone", 0)
    p_conn = nC / (nC + nA) if (nC + nA) else np.nan
    lw_c = band_lift(df, b, gp, "Left alone", "Called")
    lw_u = band_lift(df, b, gp, "Left alone", "Unworked")
    return {"step": label, "n": len(d), "Called": nC, "Attempted": nA, "Left alone": nL,
            "GP Called": mean.get("Called"), "GP Attempted": mean.get("Attempted"), "GP Left alone": mean.get("Left alone"),
            "raw lift C−L": mean.get("Called", np.nan) - mean.get("Left alone", np.nan),
            "band lift (call-wtd)": lw_c, "band lift (unworked-wtd)": lw_u,
            "memo-style £/yr": len(d) * lw_c,
            "ceiling £/yr": (nA + nL) * lw_u,
            "realistic £/yr": nL * p_conn * lw_u,
            "p_conn": p_conn}


# --------------------------------------------------------------------------
# section 0: header + schema
# --------------------------------------------------------------------------
def sec_schema(C, R):
    R.h(2, "1. Schema & data hygiene")
    R.h(3, "1.1 Files, row counts, date ranges")
    rows = []
    for k in sorted(C.raw):
        df, inf = C.raw[k], C.info[k]
        dcols = []
        for c in df.columns:
            kind = infer_kind(c, df[c])
            C.kinds[(k, c)] = kind
            if kind == "datetime":
                s, _ = parse_dt(df[c])
                if s.notna().any():
                    dcols.append(f"{c}: {s.min():%Y-%m-%d}→{s.max():%Y-%m-%d}")
        rows.append({"file": inf["path"], "rows": len(df), "cols": df.shape[1], "encoding": inf["encoding"],
                     "BOM": inf["bom"], "sha256[:16]": inf["sha256"], "date ranges": "; ".join(dcols) or "–"})
    R.t(pd.DataFrame(rows), index=False)
    unmatched = sorted(set(TABLE_KEYS) - set(C.tk))
    if unmatched:
        R.p(f"Expected tables not found: {', '.join(unmatched)}. Extra files: "
            f"{', '.join(sorted(set(C.raw) - set(C.tk.values()))) or 'none'}.")

    R.h(3, "1.2 Columns, inferred type, null rate (null = blank/NULL/None/NaN/N/A/-)")
    for k in sorted(C.raw):
        df = C.raw[k]
        rows = []
        for c in df.columns:
            s = df[c]
            nl = nullish(s)
            nn = s[~nl]
            kind = C.kinds.get((k, c)) or infer_kind(c, s)
            rng = ""
            if kind == "datetime":
                d, fm = parse_dt(s)
                rng = f"{d.min():%Y-%m-%d} → {d.max():%Y-%m-%d}" if d.notna().any() else ""
                if len(fm) > 1:
                    rng += " | formats " + ", ".join(f"{a}:{b:,}" for a, b in fm.items())
            elif kind == "numeric":
                x, inf = to_num(s)
                rng = f"{x.min():,.4g} … {x.max():,.4g} (median {x.median():,.4g})"
                if inf["needed_cleaning"]:
                    rng += f" | {inf['needed_cleaning']:,} '£'/','-formatted"
            elif kind == "text":
                L = nn.astype(str).str.len()
                rng = f"len {L.min()}–{L.max()}, mean {L.mean():.0f}"
            elif kind in ("categorical", "bool") and nn.nunique() <= 12:
                vc = nn.value_counts()
                rng = ", ".join(f"{v}:{n:,}" for v, n in vc.items())
            ex = ", ".join(str(x)[:28] for x in nn.drop_duplicates().head(3)) if kind != "text" else ""
            rows.append({"column": c, "type": kind, "null %": f"{nl.mean() * 100:.2f}", "distinct": nn.nunique(),
                         "range / values": rng, "examples": ex})
        R.p(f"**{C.info[k]['path']}** — {len(df):,} rows")
        R.t(pd.DataFrame(rows), index=False, max_rows=60)

    R.h(3, "1.3 Field mapping used by this script (check this first if numbers look off)")
    R.t(pd.DataFrame(C.mapping), index=False, max_rows=200)
    u, why, col = C.flags.get("dur_unit", (None, "", None))
    R.p(f"Duration unit: `{col}` × {u} → seconds ({why}). Connected threshold = {CONNECT_SEC}s.")
    for n in C.parse_notes:
        R.p(f"- {n}")


def sec_dups(C, R):
    R.h(3, "1.4 CRM sync replay duplicates")
    ACT, N = C.ACT, C.NOTES
    rows = [{"file": "activities", "rows": len(ACT),
             "exact dup rows (all cols but PK)": C.flags["act_dup_exact"],
             "dup rows ignoring PK+owner": C.flags["act_dup_loose"],
             "dup rows on parsed natural key": int(ACT["is_dup"].sum()),
             "% rows": pct(ACT["is_dup"].mean(), 2)}]
    if N is not None:
        rows.append({"file": "rep_notes", "rows": len(N), "exact dup rows (all cols but PK)": C.flags["note_dup_exact"],
                     "dup rows ignoring PK+owner": C.flags["note_dup_loose"],
                     "dup rows on parsed natural key": int(N["is_dup"].sum()), "% rows": pct(N["is_dup"].mean(), 2)})
    R.t(pd.DataFrame(rows), index=False)
    R.p(f"Natural key (activities): {C.flags['act_dup_key']}. Notes: merchant, sold_out_id, timestamp, "
        "whitespace/mojibake-normalised text. Extra copies are flagged; the copy with a known rep owner is kept.")
    d = ACT[ACT["is_dup"]]
    if len(d):
        prof = pd.DataFrame({
            "dup rows": [len(d)],
            "of which calls": [int(d["is_call"].sum())],
            "calls ≥2m": [int((d["is_call"] & (d["dur_sec"] >= CONNECT_SEC)).sum())],
            "owner unknown/blank": [pct((~d["owner_known"]).mean())],
            "owner unknown in non-dups": [pct((~ACT.loc[~ACT["is_dup"], "owner_known"]).mean())],
            "first dup ts": [d["ts"].min()], "last dup ts": [d["ts"].max()],
        })
        R.t(prof, index=False)
        bym = d.groupby("month").size().rename("dup activity rows").to_frame()
        bym["% of month"] = (bym["dup activity rows"] / ACT.groupby("month").size().reindex(bym.index)).map(pct)
        top_months = bym.sort_values("dup activity rows", ascending=False).head(6)
        R.p("Months with the most duplicate activity rows:")
        R.t(top_months.rename(index=str))
        top_own = d["owner"].fillna("(blank)").value_counts().head(5)
        R.p("Owner ids on duplicate copies: " + ", ".join(f"`{k}` {v:,}" for k, v in top_own.items()))
        R.f(20, f"**CRM replay duplicates:** {int(ACT['is_dup'].sum()):,} activity rows ({pct(ACT['is_dup'].mean(), 2)}) "
                f"are extra copies on the natural key, {int((d['is_call'] & (d['dur_sec'] >= CONNECT_SEC)).sum()):,} of them "
                f"'connected ≥2m' calls; rep_notes has {int(N['is_dup'].sum()) if N is not None else 0:,} duplicate notes.")


def sec_migration(C, R):
    R.h(3, "1.5 Early-2026 CRM migration: monthly series May 2025 – Oct 2026")
    SO, ACT = C.SO, C.ACT
    idx = MIG_MONTHS
    T = pd.DataFrame(index=idx)
    T["sold-outs"] = SO.groupby("month").size().reindex(idx)
    T["restock %"] = (SO.groupby("month")["restocked"].mean() * 100).reindex(idx)
    T["gp30 mean £"] = SO.groupby("month")["gp30"].mean().reindex(idx)
    T["gp30 null %"] = (SO["gp30"].isna().groupby(SO["month"]).mean() * 100).reindex(idx)
    T["activities"] = ACT.groupby("month").size().reindex(idx)
    T["calls"] = ACT[ACT["is_call"]].groupby("month").size().reindex(idx)
    rules = conn_rules(ACT)
    T["calls ≥2m"] = ACT[rules["call & dur>=2m"]].groupby("month").size().reindex(idx)
    if "call & outcome=connected" in rules:
        T["outcome=connected"] = ACT[rules["call & outcome=connected"]].groupby("month").size().reindex(idx)
    T["median call dur (raw)"] = C.flags["dur_month_median"].reindex(idx) / C.flags["dur_unit"][0]
    calls = ACT[ACT["is_call"]]
    T["call dur null %"] = (calls["dur_raw"].isna().groupby(calls["month"]).mean() * 100).reindex(idx)
    T["outcome null %"] = (calls["outcome_raw"].isna().groupby(calls["month"]).mean() * 100).reindex(idx)
    T["owner ∉ reps %"] = ((~ACT["owner_known"]).groupby(ACT["month"]).mean() * 100).reindex(idx)
    T["so_id null %"] = (ACT["so_id"].isna().groupby(ACT["month"]).mean() * 100).reindex(idx)
    T["dup rows"] = ACT[ACT["is_dup"]].groupby("month").size().reindex(idx)
    if C.NOTES is not None:
        T["notes"] = C.NOTES.groupby("month").size().reindex(idx)
    for c in ["sold-outs", "activities", "calls", "calls ≥2m", "outcome=connected", "dup rows", "notes"]:
        if c in T:
            T[c] = T[c].fillna(0).astype(int)
    T["sold-outs bar"] = T["sold-outs"].map(lambda v: bar(v, T["sold-outs"].max(), 16))
    R.t(T.rename(index=str), dp=1)

    R.p("Activity type labels by month (raw values, exposes relabelling):")
    ty = ACT.assign(type_raw=ACT["type_raw"].fillna("(blank)")).groupby(["month", "type_raw"]).size().unstack(fill_value=0)
    ty = ty.reindex(idx).fillna(0).astype(int)
    ty = ty[ty.sum().sort_values(ascending=False).index[:10]]
    R.t(ty.rename(index=str))
    if ACT["has_outcome"].iloc[0]:
        oc = calls.assign(o=calls["outcome_raw"].fillna("(blank)"))
        pre, post = oc[oc["month"] <= PRE_END]["o"].value_counts(normalize=True), oc[oc["month"] > PRE_END]["o"].value_counts(normalize=True)
        oct_ = pd.DataFrame({"share of calls ≤Dec-2025": pre.map(pct), "share of calls ≥Jan-2026": post.map(pct)}).fillna("–")
        R.p("Call outcome labels before vs after 1 Jan 2026:")
        R.t(oct_.head(15))

    # break detection vs trailing 3-month median
    breaks = []
    for c in [c for c in T.columns if c not in ("sold-outs bar",)]:
        s = T[c].astype(float)
        for i in range(3, len(s)):
            prev = s.iloc[i - 3:i].median()
            v = s.iloc[i]
            if np.isnan(v) and not np.isnan(prev) and prev > 0:
                breaks.append((str(idx[i]), c, f"{prev:,.1f} → missing"))
                continue
            if np.isnan(v) or np.isnan(prev):
                continue
            if "%" in c:
                if abs(v - prev) >= 15:
                    breaks.append((str(idx[i]), c, f"{prev:,.1f} → {v:,.1f} pp"))
            elif prev >= 10 and (v / prev >= 1.6 or v / prev <= 1 / 1.6):
                breaks.append((str(idx[i]), c, f"{prev:,.1f} → {v:,.1f} (×{v / prev:.2f})"))
    if breaks:
        R.p("**Flagged breaks** (value vs median of prior 3 months; ≥×1.6 or ≥15pp):")
        R.t(pd.DataFrame(breaks, columns=["month", "metric", "change"]), index=False, max_rows=40)
        early = [b for b in breaks if b[0] in ("2025-12", "2026-01", "2026-02", "2026-03")]
        if early:
            R.f(15, "**Migration break (Dec-2025→Mar-2026):** " + "; ".join(f"{m} {c}: {ch}" for m, c, ch in early[:6]))
    fac = C.flags.get("dur_month_factors", {})
    if fac:
        R.p("**Duration unit shift detected** (monthly median call duration vs 2025 baseline): " +
            ", ".join(f"{m}: ×{f:g}" for m, f in sorted(fac.items())) + ". `dur_sec_norm` rescales those months.")
        R.f(5, f"**Duration units change mid-series:** call durations in {', '.join(str(m) for m in sorted(fac))} "
               f"are off by ×{list(fac.values())[0]:g} vs 2025, so a fixed '≥120' threshold silently re-buckets those calls.")
    schema_shift(C, R)


def schema_shift(C, R):
    R.p("**Schema-shift scan** (each column, rows dated ≤Dec-2025 vs ≥Jan-2026 within the window above):")
    jobs = [("sold_outs", C.SO["ts"]), ("activities", C.ACT["ts"])]
    for k, df in [("notes", C.NOTES), ("alerts", C.ALERTS), ("replies", C.REPLIES), ("reviews", C.REVIEWS), ("refunds", C.REFUNDS)]:
        if df is not None:
            jobs.append((k, df["ts"]))
    if C.MM is not None and C.tk.get("mm"):
        raw = C.raw[C.tk["mm"]]
        mc = pick(raw, ["month", "month_start", "period", "yyyymm", "month_date"], r"month|period")
        if mc:
            jobs.append(("mm", parse_dt(raw[mc])[0]))
    rows = []
    for key, ts in jobs:
        raw = C.T(key)
        if raw is None or len(raw) != len(ts):
            continue
        per = ts.dt.to_period("M")
        pre = ((per >= MIG_MONTHS[0]) & (per <= PRE_END)).to_numpy()
        post = ((per > PRE_END) & (per <= MIG_MONTHS[-1])).to_numpy()
        if pre.sum() < 20 or post.sum() < 20:
            continue
        for c in raw.columns:
            s = raw[c]
            nl = nullish(s).to_numpy()
            npre, npost = nl[pre].mean(), nl[post].mean()
            kind = C.kinds.get((C.tk[key], c), "categorical")
            flags = []
            if abs(npost - npre) >= 0.05:
                flags.append(f"null {npre:.1%} → {npost:.1%}")
            if kind == "numeric":
                x, _ = to_num(s)
                a, b = x[pre].median(), x[post].median()
                if a and b and not np.isnan(a) and not np.isnan(b) and (b / a > 3 or b / a < 1 / 3):
                    flags.append(f"median {a:,.4g} → {b:,.4g}")
                fmt_pre = s[pre].astype(str).str.contains(r"[£,]").mean()
                fmt_post = s[post].astype(str).str.contains(r"[£,]").mean()
                if abs(fmt_post - fmt_pre) > 0.01:
                    flags.append(f"'£'/',' formatting {fmt_pre:.1%} → {fmt_post:.1%}")
            elif kind == "datetime":
                fc = dt_format_class(s)
                fpre = fc[pre].value_counts(normalize=True)
                fpost = fc[post].value_counts(normalize=True)
                fpre, fpost = fpre.drop("null", errors="ignore"), fpost.drop("null", errors="ignore")
                if len(fpre) and len(fpost) and fpre.idxmax() != fpost.idxmax():
                    flags.append(f"format {fpre.idxmax()} → {fpost.idxmax()} ({fpost.max():.0%})")
            elif kind in ("categorical", "bool"):
                vpre = set(s[pre & ~nl].astype(str).str.strip())
                sp = s[post & ~nl].astype(str).str.strip()
                if 0 < len(vpre) <= 80 and len(sp):
                    new = sp[~sp.isin(vpre)]
                    if len(new) / len(sp) >= 0.05:
                        top = new.value_counts().head(4)
                        flags.append(f"{len(new) / len(sp):.0%} of post values unseen pre: " +
                                     ", ".join(f"'{v}'" for v in top.index))
            if flags:
                rows.append({"table": key, "column": c, "pre rows": int(pre.sum()), "post rows": int(post.sum()),
                             "shift": "; ".join(flags)})
    if rows:
        R.t(pd.DataFrame(rows), index=False, max_rows=60)
        R.f(16, f"**Schema shifts at the 2026 migration:** {len(rows)} column-level changes, e.g. " +
            "; ".join(f"{r['table']}.{r['column']} ({r['shift'][:80]})" for r in rows[:4]))
    else:
        R.p("_No column-level null/format/value-set shifts ≥ thresholds._")


def sec_owners(C, R):
    R.h(3, "1.6 Anomalous owner_id values in activities")
    ACT = C.ACT
    rep_ids = set(C.REPS["rep_id"].dropna())
    g = ACT.assign(owner=ACT["owner"].fillna("(blank)")).groupby("owner")
    t = pd.DataFrame({
        "rows": g.size(),
        "in reps.csv": g["owner_known"].first(),
        "bot-like id": g["owner_botlike"].first(),
        "% calls": g["is_call"].mean().map(pct),
        "median dur s": g["dur_sec"].median(),
        "% dur impossible": g["dur_bad"].mean().map(pct),
        "% bulk-ts": g["bulk_ts"].mean().map(pct),
        "% midnight": g["midnight"].mean().map(pct),
        "% dup copies": g["is_dup"].mean().map(pct),
        "first": g["ts"].min(), "last": g["ts"].max(),
    })
    bad = t[(~t["in reps.csv"].astype(bool)) | t["bot-like id"].astype(bool)].sort_values("rows", ascending=False)
    R.p(f"{len(rep_ids):,} rep ids in reps.csv; {ACT['owner'].nunique():,} distinct activity owners; "
        f"{(~ACT['owner_known']).sum():,} activity rows ({pct((~ACT['owner_known']).mean())}) have an owner not in reps.csv "
        f"({ACT['owner_blank'].sum():,} blank).")
    R.t(bad.head(20))
    other = pd.DataFrame({
        "check": ["duration < 0", f"duration > {MAX_SANE_CALL_SEC // 3600}h", "outcome connected but duration 0",
                  "rows at a timestamp shared by ≥20 rows", "rows stamped exactly 00:00:00", "call before its sold-out (task-id link)"],
        "rows": [int((ACT["dur_sec"] < 0).sum()), int((ACT["dur_sec"] > MAX_SANE_CALL_SEC).sum()),
                 int((ACT["out_conn"] & (ACT["dur_sec"] == 0)).sum()), int(ACT["bulk_ts"].sum()), int(ACT["midnight"].sum()),
                 int((C.links["task_id"]["dt"] < -0.01).sum()) if "task_id" in C.links else np.nan],
    })
    R.t(other, index=False)
    bulk = ACT[ACT["bulk_ts"]].groupby(ACT["ts"].dt.floor("s")).agg(rows=("is_call", "size"), owners=("owner", "nunique"),
                                                                    top_owner=("owner", lambda s: s.mode().iloc[0] if s.notna().any() else None))
    if len(bulk):
        R.p("Largest bulk timestamps:")
        R.t(bulk.sort_values("rows", ascending=False).head(8))
    C.flags["bad_owner_rows"] = int((~ACT["owner_known"]).sum())
    low = {str(x).lower().strip() for x in rep_ids}
    unk = ACT.loc[~ACT["owner_known"] & ACT["owner"].notna(), "owner"]
    ci = unk.str.lower().str.strip().isin(low)
    if ci.any():
        R.p(f"{int(ci.sum()):,} unknown-owner rows match a reps.csv id only case-insensitively (e.g. "
            f"{', '.join(unk[ci].drop_duplicates().head(3))}).")
    if C.priya:
        P, SO = C.priya, C.SO
        rules = conn_rules(ACT)
        L = C.links[P["link"]]
        att = ACT["is_call"].to_numpy() if P["att"] == "calls" else np.ones(len(ACT), bool)
        m0 = np.ones(len(ACT), bool) if P["mask"] == "raw" else ~ACT["is_dup"].to_numpy()
        b0 = buckets_for(SO["so_id"], L, m0, rules[P["rule"]], att)
        b1 = buckets_for(SO["so_id"], L, m0 & ACT["owner_known"].to_numpy(), rules[P["rule"]], att)
        b2 = buckets_for(SO["so_id"], L, m0 & ACT["owner_known"].to_numpy() & ~ACT["dur_bad"].to_numpy(), rules[P["rule"]], att)
        w = C.so_filters[P["filter"]]
        R.p("Effect on the memo buckets (window, memo definition): rows = bucket with all activities; "
            "columns = bucket after dropping activities whose owner is not in reps.csv and those with impossible durations.")
        ct = pd.crosstab(b0[w].rename("memo bucket"), b2[w].rename("after drop")).reindex(index=BUCKETS, columns=BUCKETS).fillna(0).astype(int)
        R.t(ct)
        moved = int((b0[w] != b2[w]).sum())
        gpw = C.SOw.set_index("so_id")["gp"]
        def means(b):
            x = pd.Series(b[w].to_numpy(), index=SO.loc[w, "so_id"].to_numpy())
            return gpw.groupby(x.reindex(gpw.index)).mean()
        m_a, m_b = means(b0), means(b2)
        R.p("GP by bucket before → after: " + ", ".join(f"{k} {gbp(m_a.get(k))} → {gbp(m_b.get(k))}" for k in BUCKETS) +
            f". Unknown-owner rows alone move {int((b0[w] != b1[w]).sum()):,} tasks.")
        if moved:
            R.f(17, f"**Unknown / bot owner_ids:** {int((~ACT['owner_known']).sum()):,} activity rows "
                    f"({pct((~ACT['owner_known']).mean())}) carry owner_ids not in reps.csv; dropping them plus impossible "
                    f"durations re-buckets {moved:,} window tasks ({pct(moved / max(int(w.sum()), 1))}); Called GP "
                    f"{gbp(m_a.get('Called'))} → {gbp(m_b.get('Called'))}.")


def sec_dnc(C, R):
    R.h(3, "1.7 do_not_contact merchants")
    SO = C.SO
    w = window_mask(SO)
    if SO["dnc"].sum() == 0:
        R.p("_No do_not_contact flag found or none set._")
        return
    rules = conn_rules(C.ACT)
    L = C.links[C.priya["link"]] if C.priya else next(iter(C.links.values()))
    # buckets here use raw activities and 'call & dur>=2m' so DNC contact is counted whatever the memo definition
    b = buckets_for(SO["so_id"], L, np.ones(len(C.ACT), bool), rules["call & dur>=2m"], C.ACT["is_call"].to_numpy())
    d = SO.assign(b=b)
    rows = []
    for lab, m in [("all months", np.ones(len(SO), bool)), ("Priya window Oct-25–Sep-26", w.to_numpy())]:
        x = d[m]
        dn = x[x["dnc"] == 1]
        rows.append({"scope": lab, "sold-out tasks": len(x), "DNC tasks": len(dn), "% DNC": pct(len(dn) / max(len(x), 1)),
                     "DNC called ≥2m": int((dn["b"] == "Called").sum()), "DNC attempted only": int((dn["b"] == "Attempted").sum()),
                     "% DNC with any call": pct((dn["b"] != "Left alone").mean()),
                     "% non-DNC with any call": pct((x[x["dnc"] == 0]["b"] != "Left alone").mean()),
                     "DNC mean gp30": dn["gp30"].mean(), "DNC distinct merchants": dn["merchant_id"].nunique()})
    R.t(pd.DataFrame(rows), index=False)
    dm = set(SO.loc[SO["dnc"] == 1, "merchant_id"])
    calls_dnc = C.ACT[C.ACT["is_call"] & C.ACT["merchant_id"].isin(dm)]
    msg = f"{len(calls_dnc):,} call activities logged against DNC merchants ({calls_dnc['owner'].nunique():,} distinct owners)."
    if SO["dnc_since"].notna().any():
        since = calls_dnc["merchant_id"].map(SO.drop_duplicates("merchant_id").set_index("merchant_id")["dnc_since"])
        after = (calls_dnc["ts"] >= since).sum()
        msg += f" {after:,} of them were placed after the merchant's DNC date."
    R.p(msg)
    x = d[w & (d["dnc"] == 1)]
    R.f(18, f"**do_not_contact:** {len(x):,} of {int(w.sum()):,} sold-out tasks in Priya's window "
            f"({pct(len(x) / max(int(w.sum()), 1))}) belong to DNC merchants; reps still placed calls on "
            f"{pct((x['b'] != 'Left alone').mean())} of them ({int((x['b'] == 'Called').sum()):,} connected ≥2m). "
            f"{msg} A routing filter must hard-exclude these before any lift maths.")


# --------------------------------------------------------------------------
# section 2: replicate Priya
# --------------------------------------------------------------------------
def run_grid(C):
    SO, ACT = C.SO, C.ACT
    w = window_mask(SO)
    rules = conn_rules(ACT)
    masks = {"raw": np.ones(len(ACT), bool), "deduped": ~ACT["is_dup"].to_numpy()}
    attempts = {"calls": ACT["is_call"].to_numpy(), "any activity": np.ones(len(ACT), bool)}
    so_dup = SO.duplicated(["deal_id", "ts"], keep="first") if SO["deal_id"].notna().any() else SO.duplicated(["merchant_id", "ts"])
    C.flags["so_dups"] = int(so_dup.sum())
    so_filters = {"all": w, "excl. DNC": w & (SO["dnc"] == 0), "dedup sold-outs": w & ~so_dup}
    rows, store = [], {}
    for ln, L in C.links.items():
        for mn, mk in masks.items():
            for rn, conn in rules.items():
                for an, att in attempts.items():
                    b = buckets_for(SO["so_id"], L, mk, conn, att)
                    store[(ln, mn, rn, an)] = b
                    for fn, fm in so_filters.items():
                        for gn in ("drop", "zero"):
                            gp = SO.loc[fm, "gp30"]
                            if gn == "zero":
                                gp = gp.fillna(0)
                            bb = b[fm]
                            means = gp.groupby(bb).mean()
                            r = {"link": ln, "activities": mn, "connected rule": rn, "attempt =": an, "sold-outs": fn,
                                 "gp30 null": gn, "n": int(fm.sum())}
                            for k in BUCKETS:
                                r[k] = means.get(k, np.nan)
                            r["score"] = (100 * abs(r["n"] - PRIYA["n"]) / PRIYA["n"] +
                                          sum(abs((r[k] if not _isna(r[k]) else 1e3) - PRIYA[k]) for k in BUCKETS))
                            rows.append(r)
    G = pd.DataFrame(rows)
    pref = {"link": lambda v: 0 if v == "task_id" else 1 + ["+0..7d", "+0..14d", "+0..30d"].index(v[v.index("+"):]),
            "activities": ["raw", "deduped"].index,
            "connected rule": lambda v: ["call & dur>=2m", "call & outcome=connected & dur>=2m", "call & outcome=connected",
                                         "call & dur>=2m (unit-normalised)"].index(v),
            "attempt =": ["calls", "any activity"].index, "sold-outs": ["all", "excl. DNC", "dedup sold-outs"].index,
            "gp30 null": ["drop", "zero"].index}
    G["_pref"] = sum(G[c].map(f) * 10 ** i for i, (c, f) in enumerate(reversed(list(pref.items()))))
    G["score"] = G["score"].round(4)
    G = G.sort_values(["score", "_pref"], kind="stable").reset_index(drop=True)
    sig = G[["n"] + BUCKETS].round(4).astype(str).agg("|".join, axis=1)
    G["equivalent variants"] = sig.map(sig.value_counts())
    G["_first"] = ~sig.duplicated()
    best = G.iloc[0]
    C.priya = {"link": best["link"], "mask": best["activities"], "rule": best["connected rule"], "att": best["attempt ="],
               "filter": best["sold-outs"], "gpnull": best["gp30 null"], "score": best["score"]}
    C.store = store
    C.so_filters = so_filters
    C.grid = G
    P = C.priya
    fm = so_filters[P["filter"]]
    b = store[(P["link"], P["mask"], P["rule"], P["att"])]
    SOw = SO[fm].copy()
    SOw["b"] = b[fm]
    SOw["gp"] = SOw["gp30"].fillna(0) if P["gpnull"] == "zero" else SOw["gp30"]
    C.SOw = SOw
    # connected-call ROWS per band (the memo says "per call": rows, not tasks, may be the weights)
    L = C.links[P["link"]]
    L = L[L["so_id"].isin(SOw["so_id"])]
    a = L["aidx"].to_numpy().astype(int)
    band = L["so_id"].map(SOw.set_index("so_id")["size_band"])
    conn = rules[P["rule"]][a]
    C.flags["conn_rows_band_raw"] = band[conn].value_counts()
    C.flags["conn_rows_band_dedup"] = band[conn & ~ACT["is_dup"].to_numpy()[a]].value_counts()
    return G


def sec_replicate(C, R):
    R.h(2, "2. Replicating & stress-testing the memo (sold-outs Oct 2025 – Sep 2026)")
    G, P, SOw = C.grid, C.priya, C.SOw

    R.h(3, "2.1 Definition search")
    R.p(f"Every combination of activity→task link ({', '.join(C.links)}), raw vs de-duplicated activities, "
        f"'connected' rule, what counts as an attempt, sold-out filter and gp30-null handling was scored against the memo "
        f"(score = 100·|Δn|/n + Σ|Δ£ per bucket|). Top 10 distinct results of {len(G):,} variants:")
    show = G[G["_first"]].head(10).drop(columns=["_pref", "_first"]).copy()
    for k in BUCKETS:
        show[k] = show[k].map(lambda v: gbp(v))
    R.t(show, index=False, dp=3)
    R.p("Rows with identical results are collapsed ('equivalent variants'); among ties the most literal reading of the memo "
        "is shown (task-id link, raw activities, 'call & dur ≥ 2m', attempts = calls, all sold-outs, nulls dropped).")
    exact = abs(int(SOw.shape[0]) - PRIYA["n"]) == 0 and all(
        abs(SOw.loc[SOw.b == k, "gp"].mean() - PRIYA[k]) < 0.006 for k in BUCKETS)
    mC, mA, mL = (SOw.loc[SOw.b == k, "gp"].mean() for k in BUCKETS)
    R.p(f"**Best match:** link=`{P['link']}`, activities=`{P['mask']}`, connected=`{P['rule']}`, attempt=`{P['att']}`, "
        f"sold-outs=`{P['filter']}`, gp30 nulls=`{P['gpnull']}` → n={len(SOw):,}, Called {gbp(mC)}, Attempted {gbp(mA)}, "
        f"Left alone {gbp(mL)} ({'exact reproduction' if exact else 'NOT an exact reproduction'}; memo: "
        f"n=30,534, £36.53 / £20.29 / £18.98).")
    if C.flags.get("so_dups"):
        R.p(f"sold_out_deals has {C.flags['so_dups']:,} rows duplicated on (deal_id, sold-out timestamp).")

    R.h(3, "2.2 Band A–D differences and the £11.08")
    rows = []
    for band, g in SOw.groupby("size_band"):
        m = g.groupby("b")["gp"].mean()
        n = g["b"].value_counts()
        rows.append({"band": band, "n": len(g), "n Called": n.get("Called", 0), "n Attempted": n.get("Attempted", 0),
                     "n Left alone": n.get("Left alone", 0), "% Called": pct(n.get("Called", 0) / len(g)),
                     "GP Called": m.get("Called"), "GP Attempted": m.get("Attempted"), "GP Left alone": m.get("Left alone"),
                     "C − L": m.get("Called", np.nan) - m.get("Left alone", np.nan),
                     "C − (A+L)": m.get("Called", np.nan) - g.loc[g.b != "Called", "gp"].mean()})
    R.t(pd.DataFrame(rows), index=False)
    combos = []
    wts = {"Called tasks": "Called", "All tasks": "All", "Unworked tasks (A+L)": "Unworked", "Left-alone tasks": "Left alone",
           "Connected-call rows (raw)": C.flags["conn_rows_band_raw"],
           "Connected-call rows (deduped)": C.flags["conn_rows_band_dedup"]}
    for comp in ("Left alone", "Not called", "Attempted"):
        for wn, wt in wts.items():
            v = band_lift(SOw, SOw["b"], SOw["gp"], comp, wt)
            combos.append({"comparator": comp, "weights": wn, "lift £": v, "Δ vs £11.08": v - PRIYA["lift"]})
    CB = pd.DataFrame(combos)
    R.t(CB, index=False)
    hit = CB.iloc[(CB["lift £"] - PRIYA["lift"]).abs().argsort()].iloc[0]
    C.flags["memo_lift_def"] = (hit["comparator"], hit["weights"], hit["lift £"])
    R.p(f"Closest to £11.08: comparator **{hit['comparator']}**, weights **{hit['weights']}** → {gbp(hit['lift £'])}.")

    R.h(3, "2.3 Weighting & sizing")
    n = len(SOw)
    nC, nA, nL = (int((SOw.b == k).sum()) for k in BUCKETS)
    lw = {wt: band_lift(SOw, SOw["b"], SOw["gp"], "Left alone", wt) for wt in ("Called", "All", "Unworked", "Left alone")}
    p_conn = nC / (nC + nA) if nC + nA else np.nan
    weeks = (WIN_END - WIN_START).days / 7
    sizing = pd.DataFrame([
        {"basis": "Memo: £11.08 × all sold-outs", "tasks/yr": n, "lift £": PRIYA["lift"], "£/yr": n * PRIYA["lift"]},
        {"basis": "Memo: £11.08 × 600/wk × 52", "tasks/yr": 600 * 52, "lift £": PRIYA["lift"], "£/yr": 600 * 52 * PRIYA["lift"]},
        {"basis": "Band lift weighted by CALLED tasks × all tasks", "tasks/yr": n, "lift £": lw["Called"], "£/yr": n * lw["Called"]},
        {"basis": "Band lift weighted by ALL tasks × all tasks", "tasks/yr": n, "lift £": lw["All"], "£/yr": n * lw["All"]},
        {"basis": "Band lift weighted by UNWORKED (A+L) × unworked tasks (ceiling: every one connects)", "tasks/yr": nA + nL,
         "lift £": lw["Unworked"], "£/yr": (nA + nL) * lw["Unworked"]},
        {"basis": f"Left-alone tasks × observed connect yield {pct(p_conn)} × unworked-wtd lift", "tasks/yr": nL,
         "lift £": lw["Unworked"], "£/yr": nL * p_conn * lw["Unworked"]},
    ])
    R.t(sizing, index=False)
    R.p(f"Window = {weeks:.1f} weeks → {n / weeks:,.0f} sold-outs/week. Called {nC:,} ({pct(nC / n)}), Attempted {nA:,} "
        f"({pct(nA / n)}), Left alone {nL:,} ({pct(nL / n)}). The memo's £340k multiplies the lift by every sold-out, "
        f"including the {nC:,} already called — those cannot generate incremental GP.")
    R.f(3, f"**Sizing error:** £340k ≈ {n:,} × £11.08 = {gbp(n * PRIYA['lift'], 0)} applies the lift to all sold-outs, "
           f"incl. {nC:,} ({pct(nC / n)}) already called. Only {nA + nL:,} tasks are unworked; their band mix gives "
           f"{gbp(lw['Unworked'])}/call (vs {gbp(lw['Called'])} call-weighted). Ceiling (every unworked task connects) = "
           f"{gbp((nA + nL) * lw['Unworked'], 0)}/yr; at today's connect yield ({pct(p_conn)}) on left-alone tasks = "
           f"{gbp(nL * p_conn * lw['Unworked'], 0)}/yr — before any correction for selection, duplicates or automation.")



def sec_waterfall(C, R):
    R.h(3, "2.4 Lift waterfall: memo definition → cleaned")
    SO, ACT, P = C.SO, C.ACT, C.priya
    rules = conn_rules(ACT)
    L = C.links[P["link"]]
    att = ACT["is_call"].to_numpy() if P["att"] == "calls" else np.ones(len(ACT), bool)
    fm = C.so_filters[P["filter"]].to_numpy()
    base_mask = np.ones(len(ACT), bool) if P["mask"] == "raw" else ~ACT["is_dup"].to_numpy()
    gpcol = SO["gp30"].fillna(0) if P["gpnull"] == "zero" else SO["gp30"]
    steps = []

    def add(label, mask, rule, filt, gp):
        b = buckets_for(SO["so_id"], L, mask, rules[rule], att)
        steps.append(scen(SO[filt], b[filt], gp[filt], label))
        return b

    add("0 memo definition (replicated)", base_mask, P["rule"], fm, gpcol)
    m1 = base_mask & ~ACT["is_dup"].to_numpy()
    add("1 + drop CRM replay duplicates", m1, P["rule"], fm, gpcol)
    m2 = m1 & ACT["owner_known"].to_numpy() & ~ACT["dur_bad"].to_numpy()
    add("2 + drop unknown/bot owners & impossible durations", m2, P["rule"], fm, gpcol)
    r3 = "call & dur>=2m (unit-normalised)" if P["rule"] == "call & dur>=2m" else P["rule"]
    if C.flags.get("dur_month_factors") and "outcome" not in P["rule"]:
        add("3 + normalise duration units per month", m2, r3, fm, gpcol)
    else:
        r3 = P["rule"]
    f4 = fm & (SO["dnc"] == 0).to_numpy()
    add("4 + exclude do_not_contact merchants", m2, r3, f4, gpcol)
    f5 = f4 & (SO["auto_active"] == 0).to_numpy()
    b5 = add("5 + exclude deals with active auto-replenish", m2, r3, f5, gpcol)
    if "ref_31_90" in SO:
        add("6 + net of deal refunds 31–90d after sold-out", m2, r3, f5, gpcol - SO["ref_31_90"])
    elif "late_ref_mm_alloc" in SO:
        add("6 + net of merchant refunds t+1,t+2 (allocated)", m2, r3, f5, gpcol - SO["late_ref_mm_alloc"])
    W = pd.DataFrame(steps).set_index("step")
    R.t(W.drop(columns=["p_conn"]), dp=2)
    R.p("band lift = Σ_band w·(GP Called − GP Left alone)/Σw. memo-style £/yr = n × call-weighted lift (the memo's method). "
        "ceiling = unworked tasks × unworked-weighted lift (every unworked task converts to a connected call). "
        "realistic = left-alone tasks × observed connect yield (Called ÷ (Called+Attempted)) × unworked-weighted lift. "
        "Window = 12 months, so n is per year. Replay duplicates repeat a call already on the same task, so step 1 changes "
        "call counts (§2.6) but cannot change bucket membership.")
    C.clean = {"mask": m2, "rule": r3, "filter": f5, "bucket": b5}
    first, last = W.iloc[0], W.iloc[-1]
    R.f(2, f"**Lift collapses under cleaning:** call-weighted band lift {gbp(first['band lift (call-wtd)'])} (memo def.) → "
           f"{gbp(last['band lift (call-wtd)'])} after removing duplicates, unknown owners, DNC, auto-replenished deals"
           f"{' and late refunds' if len(W) > 6 else ''}; unworked-weighted {gbp(last['band lift (unworked-wtd)'])}; "
           f"realistic annual value {gbp(last['realistic £/yr'], 0)} vs memo £340k. "
           f"Each step's numbers are in §2.4.")


def dim_table(d, dim, gpcol="gp", min_called=1):
    rows = []
    for k, g in d.groupby(dim, dropna=False):
        adj = band_lift(g, g["b"], g[gpcol]) if dim != "size_band" else np.nan
        m = g.groupby("b")[gpcol].mean()
        r = g.groupby("b")["restocked"].mean()
        n = g["b"].value_counts()
        rows.append({dim: k if not _isna(k) else "(blank)", "n": len(g),
                     "%C": pct(n.get("Called", 0) / len(g)), "%A": pct(n.get("Attempted", 0) / len(g)),
                     "%L": pct(n.get("Left alone", 0) / len(g)),
                     "GP C": m.get("Called"), "GP A": m.get("Attempted"), "GP L": m.get("Left alone"),
                     "lift C−L": m.get("Called", np.nan) - m.get("Left alone", np.nan), "band-adj lift": adj,
                     "restock C": pct(r.get("Called")), "restock A": pct(r.get("Attempted")), "restock L": pct(r.get("Left alone")),
                     "nC": n.get("Called", 0), "nL": n.get("Left alone", 0)})
    return pd.DataFrame(rows).sort_values("n", ascending=False)


def sec_breakdowns(C, R):
    R.h(3, "2.5 Breakdowns (memo definition) — where calls do / don't pay")
    d = C.SOw.copy()
    reps = C.REPS.set_index("rep_id")
    d["rep"] = d["book_owner"].map(reps["name"]).fillna(d["book_owner"]).fillna("(unowned)")
    d["team"] = d["book_owner"].map(reps["team"]).fillna("(no team)")
    pooled = d.loc[d.b == "Called", "gp"].mean() - d.loc[d.b == "Left alone", "gp"].mean()
    simpson = []
    for dim in ["category", "size_band", "region", "team"]:
        t = dim_table(d, dim)
        R.p(f"**By {dim}**")
        R.t(t, index=False, max_rows=30)
        ok = t[(t["nC"] >= 30) & (t["nL"] >= 30)]
        wl = (ok["lift C−L"] * ok["nC"]).sum() / ok["nC"].sum() if len(ok) else np.nan
        lift_col = "lift C−L" if dim == "size_band" else "band-adj lift"
        neg = ok[ok[lift_col] <= 0]
        simpson.append({"dimension": dim, "pooled lift C−L": pooled, "within-stratum lift (call-wtd)": wl,
                        "strata with nC,nL≥30": len(ok), "strata where lift ≤ 0": len(neg),
                        "those strata": ", ".join(f"{r[dim]} ({gbp(r[lift_col])})" for _, r in neg.iterrows())[:200]})
    R.p("**Simpson check** (pooled vs within-stratum; 'strata where lift ≤ 0' uses the band-adjusted lift, "
        "i.e. call-weighted C−L within size band inside the stratum):")
    R.t(pd.DataFrame(simpson), index=False)
    neg_all = [s for s in simpson if s["strata where lift ≤ 0"]]
    if neg_all:
        R.f(8, "**Calls don't pay everywhere:** lift C−L ≤ 0 in " + "; ".join(f"{s['dimension']}: {s['those strata']}" for s in neg_all))
    sh = [s for s in simpson if not _isna(s["within-stratum lift (call-wtd)"]) and
          abs(s["within-stratum lift (call-wtd)"]) < 0.6 * abs(s["pooled lift C−L"])]
    if sh:
        R.f(9, "**Composition (Simpson-type) effect:** pooled C−L lift " + gbp(pooled) + " shrinks within strata: " +
            "; ".join(f"{s['dimension']} → {gbp(s['within-stratum lift (call-wtd)'])}" for s in sh))

    cb = d.groupby(["category", "size_band"]).apply(
        lambda g: g.loc[g.b == "Called", "gp"].mean() - g.loc[g.b == "Left alone", "gp"].mean(), include_groups=False).unstack()
    nc = d[d.b == "Called"].groupby(["category", "size_band"]).size().unstack()
    R.p("Lift C−L by category × band (cells with <20 Called tasks blanked):")
    R.t(cb.where(nc.reindex_like(cb).fillna(0) >= 20))

    R.p("**By rep book of business** (merchant owner; Renee Walsh & Marcus Bell first, then the 12 largest books):")
    t = dim_table(d, "rep")
    tgt = t[t["rep"].astype(str).map(lambda x: any(is_target(x, n) for n in TARGET_REPS))]
    rest = t[~t.index.isin(tgt.index)].head(12)
    R.t(pd.concat([tgt, rest]), index=False)
    allrep = t[(t["nC"] >= 30) & (t["nL"] >= 30)]
    if len(allrep):
        R.p(f"Band-adjusted rep lift across {len(allrep)} reps with ≥30 Called and ≥30 Left-alone: "
            f"min {gbp(allrep['band-adj lift'].min())}, median {gbp(allrep['band-adj lift'].median())}, "
            f"max {gbp(allrep['band-adj lift'].max())}; {(allrep['band-adj lift'] <= 0).sum()} reps ≤ £0.")
    for _, r in tgt.iterrows():
        R.f(10, f"**{r['rep']}** book: {r['n']:,} sold-outs, {r['%C']} called, GP C/A/L {gbp(r['GP C'])} / {gbp(r['GP A'])} / "
                f"{gbp(r['GP L'])}, raw lift {gbp(r['lift C−L'])}, band-adjusted {gbp(r['band-adj lift'])}, "
                f"restock C/L {r['restock C']} / {r['restock L']}.")
    C.rep_d = d


def sec_effort(C, R):
    R.h(3, "2.6 Effort & connect rate")
    SO, ACT, P = C.SO, C.ACT, C.priya
    rules = conn_rules(ACT)
    L = C.links[P["link"]]
    is_call = ACT["is_call"].to_numpy()
    restock_map = SO.set_index("so_id")["restocked"]
    out = []
    for lab, mask, rule, filt in [
        ("memo definition", np.ones(len(ACT), bool) if P["mask"] == "raw" else ~ACT["is_dup"].to_numpy(), P["rule"],
         C.so_filters[P["filter"]].to_numpy()),
        ("cleaned (§2.4 step 5)", C.clean["mask"], C.clean["rule"], C.clean["filter"]),
    ]:
        b = buckets_for(SO["so_id"], L, mask, rules[rule], is_call)
        bmap = pd.Series(b.to_numpy(), index=SO["so_id"].to_numpy())
        ids = SO.loc[filt, "so_id"].to_numpy()
        sb = bmap.loc[ids]
        Lk = L[L["so_id"].isin(ids)]
        a = Lk["aidx"].to_numpy().astype(int)
        keep = is_call[a] & mask[a]
        Lk = Lk[keep]
        a = Lk["aidx"].to_numpy().astype(int)
        x = pd.DataFrame({"so_id": Lk["so_id"].to_numpy(), "conn": rules[rule][a],
                          "min": np.clip(np.nan_to_num(ACT["dur_sec_norm"].to_numpy()[a]), 0, MAX_SANE_CALL_SEC) / 60})
        x["b"] = x["so_id"].map(bmap)
        for k in BUCKETS + ["All"]:
            sel = sb.index if k == "All" else sb.index[sb.to_numpy() == k]
            xs = x if k == "All" else x[x["b"] == k]
            tasks, conn = len(sel), int(xs["conn"].sum())
            out.append({"definition": lab, "bucket": k, "tasks": tasks, "call attempts": len(xs), "connected ≥2m calls": conn,
                        "attempts / task": len(xs) / tasks if tasks else np.nan,
                        "attempts / connected call": len(xs) / conn if conn else np.nan,
                        "rep minutes (all attempts)": xs["min"].sum(),
                        "minutes / connected call": xs["min"].sum() / conn if conn else np.nan,
                        "restock rate": pct(restock_map.loc[sel].mean())})
    tot = pd.DataFrame(out)
    R.t(tot, index=False)
    R.p("A task linked to activities of the same merchant by time window can share an activity with another task of that "
        "merchant; the per-bucket rows count such an activity once per task.")
    t = tot[tot["definition"] == "cleaned (§2.4 step 5)"].set_index("bucket")
    if {"All", "Called", "Attempted", "Left alone"} <= set(t.index):
        allm, nC = t.loc["All", "rep minutes (all attempts)"], t.loc["Called", "tasks"]
        R.p(f"Fully loaded: {allm:,.0f} rep minutes across all attempts ÷ {nC:,} Called tasks = "
            f"{allm / nC if nC else np.nan:,.1f} min per Called task (cleaned).")
        m = tot[tot["definition"] == "memo definition"].set_index("bucket")
        R.f(12, f"**Effort:** {t.loc['All', 'attempts / connected call']:.2f} call attempts and "
                f"{t.loc['All', 'minutes / connected call']:.1f} rep-minutes per connected ≥2m call (cleaned, incl. failed attempts; "
                f"memo definition: {m.loc['All', 'attempts / connected call']:.2f} attempts). Restock rate Called "
                f"{t.loc['Called', 'restock rate']} vs Attempted {t.loc['Attempted', 'restock rate']} vs Left alone "
                f"{t.loc['Left alone', 'restock rate']}.")


def sec_selection(C, R):
    R.h(3, "2.7 Selection & timing checks (is 'Called' causal?)")
    SOw = C.SOw
    if "mm_gp_-1" in SOw:
        rows = []
        for band, g in SOw.groupby("size_band"):
            m = g.groupby("b")[["mm_gp_-1", "mm_gp_1", "gp"]].mean()
            for k in BUCKETS:
                if k in m.index:
                    rows.append({"band": band, "bucket": k, "n": int((g.b == k).sum()),
                                 "merchant GP month t−1 (pre)": m.loc[k, "mm_gp_-1"],
                                 "merchant GP month t+1": m.loc[k, "mm_gp_1"],
                                 "Δ t+1 − t−1": m.loc[k, "mm_gp_1"] - m.loc[k, "mm_gp_-1"],
                                 "gp30": m.loc[k, "gp"]})
        S = pd.DataFrame(rows)
        R.p("Merchant-level GP from merchant_months, before (t−1) and after (t+1) the sold-out month, by bucket within band. "
            "If Called merchants were already bigger before any call, the raw lift is selection, not causation.")
        R.t(S, index=False)
        piv = S.pivot(index="band", columns="bucket", values="merchant GP month t−1 (pre)")
        if {"Called", "Left alone"} <= set(piv.columns):
            gap = (piv["Called"] - piv["Left alone"]).mean()
            did = S.pivot(index="band", columns="bucket", values="Δ t+1 − t−1")
            dd = (did["Called"] - did["Left alone"]).mean() if {"Called", "Left alone"} <= set(did.columns) else np.nan
            rel = piv["Called"] / piv["Left alone"] - 1
            verdict = ("Called merchants were already bigger before any call → the raw lift is partly selection"
                       if gap > 0 else "no pre-period size gap in favour of Called merchants")
            R.f(4, f"**Selection check:** within size band, merchant GP in the month BEFORE the sold-out, Called − Left alone = "
                   f"{gbp(gap)} ({rel.mean():+.1%}, mean over bands) — {verdict}. "
                   f"Diff-in-diff on merchant GP (t+1 − t−1, Called − Left alone) = {gbp(dd)} vs a gp30 gap of "
                   f"{gbp((S.pivot(index='band', columns='bucket', values='gp30')['Called'] - S.pivot(index='band', columns='bucket', values='gp30')['Left alone']).mean())}.")
    if SOw["restock_ts"].notna().any():
        rules = conn_rules(C.ACT)
        P = C.priya
        L = C.links[P["link"]]
        conn = rules[P["rule"]]
        a = L["aidx"].to_numpy().astype(int)
        Lc = L[conn[a]].copy()
        Lc["ats"] = C.ACT["ts"].to_numpy()[Lc["aidx"].to_numpy().astype(int)]
        first = Lc.groupby("so_id")["ats"].min()
        c = SOw[SOw.b == "Called"].copy()
        c["first_conn"] = c["so_id"].map(first)
        has_time = (c["restock_ts"].dropna() != c["restock_ts"].dropna().dt.normalize()).mean() > 0.5
        if has_time:
            before = (c["restock_ts"] <= c["first_conn"]) & c["restock_ts"].notna()
        else:  # date-only restock stamps: count only restocks on an earlier calendar day
            before = (c["restock_ts"].dt.normalize() < c["first_conn"].dt.normalize()) & c["restock_ts"].notna()
        R.p(f"Of {len(c):,} Called tasks, {before.sum():,} ({pct(before.mean())}) were already restocked BEFORE the first "
            f"connected ≥2m call — the call cannot have caused those restocks.")
        if before.mean() > 0.05:
            R.f(6, f"**Reverse timing:** {pct(before.mean())} of 'Called' tasks restocked before the first connected call "
                   f"({before.sum():,} tasks); their GP is credited to calls that came after the restock.")


# --------------------------------------------------------------------------
# section 3: automations
# --------------------------------------------------------------------------
def sec_automation(C, R):
    R.h(2, "3. Automation confounding")
    SO, SOw = C.SO, C.SOw
    R.h(3, "3.1 Active auto-replenish schedule at sold-out")
    if C.AUTO is None:
        R.p("_auto_replenish_schedules.csv not found._")
    else:
        R.p(f"Join on `{C.flags.get('auto_key')}`; active = start ≤ sold-out date ≤ end (blank end = running). "
            f"{len(C.AUTO):,} schedules, {C.flags.get('auto_open', 0):,} open-ended, {C.flags.get('auto_bad_ranges', 0):,} with end < start.")
        w = window_mask(SO)
        rows = [{"scope": "all sold-outs", "n": len(SO), "% auto-active": pct(SO["auto_active"].mean()),
                 "% schedule starts ≤30d after": pct(SO["auto_started_after"].mean())},
                {"scope": "Priya window", "n": int(w.sum()), "% auto-active": pct(SO.loc[w, "auto_active"].mean()),
                 "% schedule starts ≤30d after": pct(SO.loc[w, "auto_started_after"].mean())}]
        R.t(pd.DataFrame(rows), index=False)
        for dim in ["size_band", "category"]:
            t = SOw.groupby(dim).agg(n=("so_id", "size"), auto=("auto_active", "sum"), share=("auto_active", "mean"),
                                     called=("b", lambda s: (s == "Called").mean()))
            t["auto"] = t["auto"].astype(int)
            t["share"] = t["share"].map(pct)
            t["called"] = t["called"].map(pct)
            R.p(f"By {dim} (window):")
            R.t(t.rename(columns={"auto": "auto-active", "share": "% auto-active", "called": "% Called"})
                .sort_values("n", ascending=False).head(20))
        x = SOw.groupby(["b", "auto_active"]).agg(n=("so_id", "size"), gp=("gp", "mean"), restock=("restocked", "mean")).reset_index()
        x["auto_active"] = x["auto_active"].map({1.0: "auto ON", 0.0: "auto off"})
        x["restock"] = x["restock"].map(pct)
        R.p("Memo buckets × auto-replenish:")
        R.t(x, index=False)
        sh = SOw.groupby("b")["auto_active"].mean()
        lift_all = SOw.loc[SOw.b == "Called", "gp"].mean() - SOw.loc[SOw.b == "Left alone", "gp"].mean()
        nx = SOw[SOw["auto_active"] == 0]
        lift_nx = nx.loc[nx.b == "Called", "gp"].mean() - nx.loc[nx.b == "Left alone", "gp"].mean()
        lw_all = band_lift(SOw, SOw["b"], SOw["gp"])
        lw_nx = band_lift(nx, nx["b"], nx["gp"])
        R.t(pd.DataFrame([{"set": "all", "n": len(SOw), "raw C−L": lift_all, "band call-wtd": lw_all},
                          {"set": "excluding auto-active", "n": len(nx), "raw C−L": lift_nx, "band call-wtd": lw_nx}]), index=False)
        R.f(7, f"**Auto-replenish confound:** {pct(SOw['auto_active'].mean())} of window sold-outs already had an active schedule "
               f"(Called {pct(sh.get('Called'))}, Attempted {pct(sh.get('Attempted'))}, Left alone {pct(sh.get('Left alone'))}). "
               f"Excluding them moves call-weighted band lift {gbp(lw_all)} → {gbp(lw_nx)}.")

    R.h(3, "3.2 Deal alerts / reminders and self-restock")
    if C.ALERTS is None:
        R.p("_deal_alert_sends.csv not found._")
        return
    d = SOw.copy()
    d["alert"] = d["alert_ts"].notna()
    R.p(f"Alert = first send on the same `{C.flags.get('alert_key')}` from 1 day before to 7 days after the sold-out. "
        f"{len(C.ALERTS):,} sends; {pct(d['alert'].mean())} of window sold-outs received one.")
    t = d.groupby(["b", "alert"]).agg(n=("so_id", "size"), restock=("restocked", "mean"), gp=("gp", "mean")).reset_index()
    t["restock"] = t["restock"].map(pct)
    R.t(t, index=False)
    if "alert_type" in d:
        at = d[d["alert"]].groupby("alert_type").agg(n=("so_id", "size"), restock=("restocked", "mean"))
        at["restock"] = at["restock"].map(pct)
        R.t(at.sort_values("n", ascending=False).head(10))
    la = d[(d.b == "Left alone") & d["alert"]]
    if la["restock_ts"].notna().any():
        h = (la["restock_ts"] - la["alert_ts"]).dt.total_seconds() / 3600
        hpos = h[h >= 0]
        R.p(f"Left-alone + alert ({len(la):,} tasks, zero rep calls): restocked {pct(la['restocked'].mean())}; "
            f"{pct((h < 0).mean())} restocked before the alert; of those restocking after it, median "
            f"{hpos.median():.1f} h (p25 {hpos.quantile(.25):.1f} h, p75 {hpos.quantile(.75):.1f} h); "
            f"{pct((hpos <= 24).sum() / max(len(la), 1))} within 24 h, {pct((hpos <= 72).sum() / max(len(la), 1))} within 72 h.")
        la0 = d[(d.b == "Left alone") & ~d["alert"]]
        R.f(11, f"**Alerts do the work for free:** left-alone tasks with an alert restock {pct(la['restocked'].mean())} "
                f"(median {hpos.median():.1f} h after the alert, no call) vs {pct(la0['restocked'].mean())} for left-alone without alert.")
    else:
        la0 = d[(d.b == "Left alone") & ~d["alert"]]
        R.p(f"Left-alone + alert restock {pct(la['restocked'].mean())} vs left-alone no alert {pct(la0['restocked'].mean())} "
            f"(no restock timestamp available for timing).")
    if C.REPLIES is not None:
        rp = C.REPLIES
        R.p(f"deal_alert_replies: {len(rp):,} replies to {len(C.ALERTS):,} sends.")


# --------------------------------------------------------------------------
# section 4: refunds
# --------------------------------------------------------------------------
def sec_refunds(C, R):
    R.h(2, "4. Late refunds & net economics")
    SOw = C.SOw
    if C.MM is None:
        R.p("_merchant_months.csv not found._")
        return
    d = SOw.copy()
    d["late_ref"] = d["mm_ref_1"].fillna(0) + d["mm_ref_2"].fillna(0)
    d["gp_t_t1"] = d["mm_gp_0"].fillna(0) + d["mm_gp_1"].fillna(0)
    cov = d["mm_gp_0"].notna().mean()
    R.p(f"Each sold-out is matched to its merchant's merchant_months row for month t (sold-out month) and t+1..t+3 "
        f"(coverage of month t: {pct(cov)}). Merchant-level refunds are allocated evenly across that merchant's sold-outs "
        f"in month t. gp30 is deal-level; merchant_months is merchant-level.")
    incons = (d["gp30"] > d["gp_t_t1"] + 1) & d["mm_gp_0"].notna()
    R.p(f"Consistency: {incons.sum():,} sold-outs ({pct(incons.mean())}) report gp30 larger than the merchant's whole GP in months t+t+1.")

    def summ(g):
        return pd.Series({"n": len(g), "gp30 mean": g["gp"].mean(), "merchant GP t": g["mm_gp_0"].mean(),
                          "refunds t": g["mm_ref_0"].mean(), "refunds t+1": g["mm_ref_1"].mean(), "refunds t+2": g["mm_ref_2"].mean(),
                          "refund/GP t+1..t+2": (g["mm_ref_1"].sum() + g["mm_ref_2"].sum()) /
                                                max(g["mm_gp_1"].sum() + g["mm_gp_2"].sum(), 1e-9),
                          "net gp30 − alloc. late refunds": (g["gp"] - g["late_ref_mm_alloc"]).mean(),
                          "% where alloc. late refunds > gp30": (g["late_ref_mm_alloc"] > g["gp"]).mean()})
    for dim in ["category", "size_band", "b"]:
        t = d.groupby(dim).apply(summ, include_groups=False)
        t["n"] = t["n"].astype(int)
        t["refund/GP t+1..t+2"] = t["refund/GP t+1..t+2"].map(pct)
        t["% where alloc. late refunds > gp30"] = t["% where alloc. late refunds > gp30"].map(pct)
        R.p(f"**By {dim if dim != 'b' else 'memo bucket'}**")
        R.t(t.sort_values("n", ascending=False), max_rows=25)
    cnt = d.groupby("merchant_id")["so_id"].transform("count")
    d["repeat tier"] = pd.cut(cnt, [0, 1, 3, 6, 12, 10_000], labels=["1", "2–3", "4–6", "7–12", "13+"])
    t = d.groupby("repeat tier", observed=True).apply(summ, include_groups=False)
    t["merchants"] = d.groupby("repeat tier", observed=True)["merchant_id"].nunique()
    t["n"] = t["n"].astype(int)
    t["refund/GP t+1..t+2"] = t["refund/GP t+1..t+2"].map(pct)
    t["% where alloc. late refunds > gp30"] = t["% where alloc. late refunds > gp30"].map(pct)
    R.p("**By number of sold-outs the merchant had in the window (repeat sold-outs)**")
    R.t(t)

    if "ref_0_30" in d:
        R.h(3, f"4.1 Deal-level refund timing (refunds.csv on the same {C.flags.get('refund_key')}, attributed to its latest prior sold-out)")
        tot = d[["ref_0_30", "ref_31_90", "ref_91_180"]].sum()
        R.p(f"Refund £ on window sold-out deals by days after sold-out: 0–30d {gbp(tot['ref_0_30'], 0)}, "
            f"31–90d {gbp(tot['ref_31_90'], 0)}, 91–180d {gbp(tot['ref_91_180'], 0)} → "
            f"{pct((tot['ref_31_90'] + tot['ref_91_180']) / max(tot.sum(), 1e-9))} lands after gp_30d's window.")
        g = d.groupby(["category"]).agg(n=("so_id", "size"), gp30=("gp", "sum"), late=("ref_31_90", "sum"))
        g["late as % gp30"] = (g["late"] / g["gp30"].where(g["gp30"] > 0)).map(pct)
        R.t(g.sort_values("late", ascending=False).head(15))
        cg = d.groupby("b").agg(gp30=("gp", "mean"), late=("ref_31_90", "mean"))
        cg["net"] = cg["gp30"] - cg["late"]
        R.t(cg)
    cap_src = "sold_out_deals cap flag"
    if not d["cap_raised"].notna().any():
        # fall back to activities whose type/outcome mentions a cap raise, linked to the task by the memo link
        A = C.ACT
        txt = (A["type_raw"].fillna("") + " " + A["outcome_raw"].fillna("")).str.lower()
        capm = txt.str.contains(r"cap.?(?:rais|increas|up|lift|chang)|(?:rais|increas|lift)\w*.?cap", regex=True).to_numpy()
        if capm.any():
            L = C.links[C.priya["link"]]
            a = L["aidx"].to_numpy().astype(int)
            ids = set(L.loc[capm[a], "so_id"])
            d["cap_raised"] = d["so_id"].isin(ids).astype(float)
            cap_src = f"activities with cap-raise type/outcome ({int(capm.sum()):,} rows)"
    if d["cap_raised"].notna().any() and d["cap_raised"].sum() > 0:
        R.h(3, "4.2 Cap raises")
        R.p(f"Cap raise source: {cap_src}. {int(d['cap_raised'].sum()):,} window sold-outs ({pct(d['cap_raised'].mean())}).")
        t = d.groupby(["size_band", "cap_raised"]).apply(summ, include_groups=False)
        t["refund/GP t+1..t+2"] = t["refund/GP t+1..t+2"].map(pct)
        t["% where alloc. late refunds > gp30"] = t["% where alloc. late refunds > gp30"].map(pct)
        R.t(t)
        t2 = d.groupby(["category", "cap_raised"]).apply(lambda g: (g["gp"] - g["late_ref_mm_alloc"]).mean(),
                                                         include_groups=False).unstack()
        neg = t2[t2.get(1.0, pd.Series(dtype=float)) < 0] if 1.0 in t2 else t2.iloc[0:0]
        R.p("Net gp30 − allocated late refunds, by category × cap raised:")
        R.t(t2.rename(columns={0.0: "no cap raise", 1.0: "cap raised"}))
        if len(neg):
            R.f(13, f"**Cap raises net-negative:** after allocated t+1/t+2 refunds, cap-raised sold-outs lose money in "
                    f"{', '.join(f'{k} ({gbp(v)})' for k, v in neg[1.0].items())}.")
    else:
        R.p("_No cap-raise field in sold_out_deals and no cap-raise activity type/outcome found._")
    worst = d.groupby("category").apply(lambda g: (g["gp"] - g["late_ref_mm_alloc"]).mean(), include_groups=False).sort_values()
    neg = worst[worst < 0]
    rr = d.groupby("category").apply(lambda g: (g["mm_ref_1"].sum() + g["mm_ref_2"].sum()) /
                                               max(g["mm_gp_1"].sum() + g["mm_gp_2"].sum(), 1e-9), include_groups=False).sort_values(ascending=False)
    R.f(13, "**Late refunds:** highest merchant refund/GP ratio in months t+1..t+2: " +
        ", ".join(f"{k} {pct(v)}" for k, v in rr.head(3).items()) +
        (f". Net gp30 after allocated late refunds is NEGATIVE for: {', '.join(f'{k} ({gbp(v)})' for k, v in neg.items())}." if len(neg) else "."))
    rt = d.groupby("repeat tier", observed=True).apply(
        lambda g: (g["mm_ref_1"].sum() + g["mm_ref_2"].sum()) / max(g["mm_gp_1"].sum() + g["mm_gp_2"].sum(), 1e-9), include_groups=False)
    if len(rt) >= 2:
        R.f(14, "**Repeat sold-out merchants:** refund/GP t+1..t+2 by merchant sold-out count: " +
            ", ".join(f"{k}: {pct(v)}" for k, v in rt.items()))


# --------------------------------------------------------------------------
# section 5: free text
# --------------------------------------------------------------------------
def sentence_with(text: str, rx: re.Pattern):
    m = rx.search(text)
    if not m:
        return None
    starts = [0] + [x.end() for x in re.finditer(r"(?<=[.!?])\s+", text)]
    st = max(s for s in starts if s <= m.start())
    en = min([x.start() + 1 for x in re.finditer(r"[.!?](\s|$)", text) if x.start() >= m.end() - 1] + [len(text)])
    s = text[st:en].strip()
    if len(s) > 260:
        a = max(0, m.start() - st - 110)
        s = ("…" if a else "") + s[a:a + 240].strip() + "…"
    return s


def sec_text(C, R):
    R.h(2, "5. Free-text corpus audit")
    srcs = []
    if C.NOTES is not None:
        srcs.append(("rep_notes", C.NOTES))
    for k, df in [("deal_alert_replies", C.REPLIES), ("reviews", C.REVIEWS), ("refunds", C.REFUNDS)]:
        if df is not None:
            srcs.append((k, df))
    rows = []
    for k, df in srcs:
        t = df["text"].astype(str)
        blank = nullish(t)
        L = t[~blank].str.len()
        r = {"file": k, "rows": len(df), "blank text": pct(blank.mean()), "first": df["ts"].min(), "last": df["ts"].max(),
             "merchants": df["merchant_id"].nunique(), "len median": L.median(), "len max": L.max(),
             "% len == max": pct((L == L.max()).mean()), "% len ≥ 500": pct((L >= 500).mean()),
             "% mojibake": pct(t.str.contains(MOJIBAKE_RE).mean(), 2),
             "% exact dup text": pct(t[~blank].duplicated().mean())}
        if k == "rep_notes":
            r["% blank rep_id"] = pct(df["rep_id"].isna().mean())
            r["% dup notes"] = pct(df["is_dup"].mean())
        if k == "deal_alert_replies":
            r["% OOO/auto-reply"] = pct(t.str.contains(OOO_RE).mean())
        rows.append(r)
    R.t(pd.DataFrame(rows).set_index("file").T)
    if C.NOTES is not None:
        n = C.NOTES
        L = n["text"].astype(str).str.len()
        trunc = (L == 500).mean()
        R.p(f"rep_notes length histogram tail: =500 chars {(L == 500).sum():,}, 490–499 {((L >= 490) & (L < 500)).sum():,}, "
            f">500 {(L > 500).sum():,}. Notes ending mid-word at 500: "
            f"{(n.loc[L == 500, 'text'].astype(str).str.match(r'.*[A-Za-z]$')).sum():,}.")
        bm = n.groupby("month").agg(notes=("text", "size"), blank_rep=("rep_id", lambda s: s.isna().mean()),
                                    moj=("text", lambda s: s.astype(str).str.contains(MOJIBAKE_RE).mean()),
                                    trunc=("text", lambda s: (s.astype(str).str.len() >= 500).mean()))
        bm = bm.reindex(MIG_MONTHS)
        for c in ["blank_rep", "moj", "trunc"]:
            bm[c] = bm[c].map(pct)
        R.p("rep_notes quality by month:")
        R.t(bm.rename(index=str).rename(columns={"blank_rep": "% blank rep_id", "moj": "% mojibake", "trunc": "% ≥500 chars"}))
        R.f(17, f"**Text hygiene:** rep_notes {pct(trunc)} truncated at exactly 500 chars, "
                f"{pct(n['text'].astype(str).str.contains(MOJIBAKE_RE).mean())} mojibake, {pct(n['rep_id'].isna().mean())} blank rep_id"
            + (f"; deal_alert_replies {pct(C.REPLIES['text'].astype(str).str.contains(OOO_RE).mean())} out-of-office/auto-replies"
               if C.REPLIES is not None else "") + ". An LLM pipeline must repair encoding, drop auto-replies and treat "
                                                   "500-char notes as partial before classifying.")

    R.h(3, "5.1 Samples (seeded, stratified by month and length)")
    for k, df in srcs:
        d = df[~nullish(df["text"].astype(str))].copy()
        d = d[~d["text"].map(norm_text).duplicated()]
        if d.empty:
            continue
        d["lq"] = pd.qcut(d["text"].astype(str).str.len().rank(method="first"), 4, labels=False, duplicates="drop")
        d["mq"] = d["ts"].dt.to_period("Q").astype(str)
        smp = d.groupby(["mq", "lq"]).sample(1, random_state=SEED)
        smp = smp.sample(min(18, len(smp)), random_state=SEED).sort_values("ts")
        if k == "deal_alert_replies":
            ooo = d[d["text"].astype(str).str.contains(OOO_RE)]
            if len(ooo) and not smp["text"].astype(str).str.contains(OOO_RE).any():
                smp = pd.concat([smp.head(16), ooo.sample(min(2, len(ooo)), random_state=SEED)])
        if k == "rep_notes":
            moj = d[d["text"].astype(str).str.contains(MOJIBAKE_RE)]
            if len(moj) and not smp["text"].astype(str).str.contains(MOJIBAKE_RE).any():
                smp = pd.concat([smp.head(17), moj.sample(1, random_state=SEED)])
        cols = ["ts", "merchant_id"] + [c for c in ("rep_id", "rating", "amount") if c in smp] + ["text"]
        out = smp[cols].copy()
        out["text"] = out["text"].astype(str).map(lambda s: s if len(s) <= 320 else s[:320] + f"…[{len(s)} chars]")
        out["ts"] = out["ts"].dt.strftime("%Y-%m-%d")
        if "rating" in out and out["rating"].dropna().mod(1).eq(0).all():
            out["rating"] = out["rating"].astype("Int64")
        R.p(f"**{k}** ({len(out)} of {len(d):,} distinct texts; {len(df):,} rows)")
        R.t(out, index=False)

    R.h(3, "5.2 High-signal merchants (lexicon scan over all four text sources)")
    corp = []
    for k, df in srcs:
        x = df[["merchant_id", "ts", "text"]].copy()
        x["source"] = k
        corp.append(x)
    corp = pd.concat(corp, ignore_index=True).dropna(subset=["merchant_id"])
    corp = corp[~((corp["source"] == "deal_alert_replies") & corp["text"].astype(str).str.contains(OOO_RE))]
    corp["norm"] = corp["text"].map(norm_text)
    for lab, rx in NEG_RE.items():
        corp[lab] = corp["norm"].str.contains(rx)
    for lab, rx in POS_RE.items():
        corp[lab] = corp["norm"].map(lambda t, rx=rx: pos_hit(t, rx))
    corp["neg"] = corp[list(NEG_RE)].any(axis=1)
    corp["pos"] = corp[list(POS_RE)].any(axis=1)
    hits = corp[corp["neg"] | corp["pos"]]
    R.p(f"Records with a negative hit: {int(corp['neg'].sum()):,}; positive hit: {int(corp['pos'].sum()):,} "
        f"(of {len(corp):,}). Lexicon hits by source:")
    R.t(corp.groupby("source")[list(NEG_RE) + list(POS_RE)].sum())

    SO = C.SO
    reps = C.REPS.set_index("rep_id")
    w = window_mask(SO)
    sow = SO[w]
    bk = getattr(C, "SOw", None)
    econ = pd.DataFrame({
        "sold-outs": sow.groupby("merchant_id").size(),
        "gp30 £": sow.groupby("merchant_id")["gp30"].sum(),
        "category": SO.groupby("merchant_id")["category"].first(),
        "band": SO.groupby("merchant_id")["size_band"].first(),
        "owner": SO.groupby("merchant_id")["book_owner"].first(),
        "dnc": SO.groupby("merchant_id")["dnc"].max(),
        "name": SO.groupby("merchant_id")["merchant_name"].first(),
    })
    if bk is not None:
        econ["% called"] = bk.groupby("merchant_id")["b"].apply(lambda s: (s == "Called").mean())
    if C.MM is not None:
        mm = C.MM[(C.MM["month"] >= pd.Period("2025-10", "M")) & (C.MM["month"] <= pd.Period("2026-10", "M"))]
        econ["merchant GP £ (Oct25–Oct26)"] = mm.groupby("merchant_id")["gp"].sum()
        econ["merchant refunds £"] = mm.groupby("merchant_id")["refunds"].sum()
        econ["refund/GP"] = econ["merchant refunds £"] / econ["merchant GP £ (Oct25–Oct26)"].where(econ["merchant GP £ (Oct25–Oct26)"] > 0)
    if C.REFUNDS is not None and "amount" in C.REFUNDS:
        econ["refunds.csv £"] = C.REFUNDS.groupby("merchant_id")["amount"].sum()
        econ["refunds.csv n"] = C.REFUNDS.groupby("merchant_id").size()
    econ["rep"] = econ["owner"].map(reps["name"]).fillna(econ["owner"])

    def labels(g, lex):
        return sorted({lab for lab in lex if g[lab].any()})

    if hits.empty:
        R.p("_No lexicon hits._")
        return
    ms = hits.groupby("merchant_id").agg(neg_records=("neg", "sum"), pos_records=("pos", "sum"), sources=("source", "nunique"))
    ms["neg_labels"] = hits.groupby("merchant_id").apply(lambda g: labels(g, NEG_RE), include_groups=False)
    ms["pos_labels"] = hits.groupby("merchant_id").apply(lambda g: labels(g, POS_RE), include_groups=False)
    ms = ms.join(econ, how="left")
    ms["neg_score"] = ms["neg_records"] + 2 * ms["neg_labels"].map(len) + ms["sources"] - 2 * ms["pos_records"]
    ms["pos_score"] = ms["pos_records"] + 2 * ms["pos_labels"].map(len) - 3 * ms["neg_records"]
    ms["rep_l"] = ms["rep"].astype(str).str.lower()
    chosen = []

    for rn in TARGET_REPS:
        mine = ms[ms["rep_l"].map(lambda x: is_target(x, rn))]
        neg = mine[(mine["neg_records"] > 0)].sort_values(["neg_score", "sold-outs"], ascending=False)
        pos = mine[(mine["pos_records"] > 0) & (mine["neg_records"] == 0)].sort_values(["pos_score", "sold-outs"], ascending=False)
        before = len(chosen)
        for mid in neg.index[:2]:
            chosen.append((mid, "DO NOT PUSH"))
        for mid in pos.index[:1]:
            chosen.append((mid, "UPSIDE"))
        if len(chosen) - before < 3:
            for mid in neg.index[2:]:
                if len(chosen) - before >= 3:
                    break
                chosen.append((mid, "DO NOT PUSH"))
    rest_neg = ms[(ms["neg_records"] > 0) & ~ms.index.isin([c[0] for c in chosen])].sort_values(["neg_score", "sold-outs"], ascending=False)
    rest_pos = ms[(ms["pos_records"] > 0) & (ms["neg_records"] == 0) & ~ms.index.isin([c[0] for c in chosen])].sort_values(
        ["pos_score", "sold-outs"], ascending=False)
    i = j = 0
    while len(chosen) < 10 and (i < len(rest_neg) or j < len(rest_pos)):
        want_pos = sum(1 for c in chosen if c[1] == "UPSIDE") < 3
        if want_pos and j < len(rest_pos):
            chosen.append((rest_pos.index[j], "UPSIDE"))
            j += 1
        elif i < len(rest_neg):
            chosen.append((rest_neg.index[i], "DO NOT PUSH"))
            i += 1
        else:
            chosen.append((rest_pos.index[j], "UPSIDE"))
            j += 1
    if not chosen:
        R.p("_No lexicon hits._")
        return
    tab, quotes = [], []
    for n_, (mid, direction) in enumerate(chosen, 1):
        r = ms.loc[mid]
        tab.append({"#": n_, "merchant": mid, "name": r.get("name"), "rep (book)": r.get("rep"), "category": r.get("category"),
                    "band": r.get("band"), "signal": direction,
                    "labels": ", ".join(r["neg_labels"] if direction != "UPSIDE" else r["pos_labels"]),
                    "sold-outs (win)": r.get("sold-outs"), "% called": pct(r.get("% called")), "gp30 £ (win)": r.get("gp30 £"),
                    "merchant GP £": r.get("merchant GP £ (Oct25–Oct26)"), "merchant refunds £": r.get("merchant refunds £"),
                    "refund/GP": pct(r.get("refund/GP")), "refunds.csv £": r.get("refunds.csv £"),
                    "DNC": "Y" if r.get("dnc") == 1 else "N"})
        h = hits[hits["merchant_id"] == mid]
        h = h[h["neg"]] if direction != "UPSIDE" else h[h["pos"]]
        h = h.sort_values("ts", ascending=False)
        lex = NEG_RE if direction != "UPSIDE" else POS_RE
        cands = []
        for _, x in h.iterrows():
            labs = [l for l in lex if x[l]]
            if not labs:
                continue
            raw = str(x["text"])
            fixed = fix_mojibake(raw)
            q = sentence_with(fixed, lex[labs[0]]) or sentence_with(norm_text(raw), lex[labs[0]])
            if q:
                cands.append((x["source"], x["ts"], q, fixed != raw))
        picked, seen_txt, seen_src = [], set(), set()
        for pass_ in (0, 1):
            for src_, ts_, q, moj in cands:
                if len(picked) >= 2 or q in seen_txt or (pass_ == 0 and src_ in seen_src):
                    continue
                picked.append((src_, ts_, q, moj))
                seen_txt.add(q)
                seen_src.add(src_)
        for src_, ts_, q, moj in picked:
            when = f" · {ts_:%Y-%m-%d}" if not _isna(ts_) else ""
            quotes.append(f"- **#{n_} {mid}** · {src_}{when} · “{esc(q)}”" + (" _(mojibake repaired)_" if moj else ""))
    R.t(pd.DataFrame(tab), index=False)
    R.p("Exact quotes (sentence containing the match; most recent first; '…' marks trimming):")
    R.p("\n".join(quotes))
    R.p("_Lexicon matching is a heuristic seed for the LLM pipeline (no negation handling); "
        "every quote above should be read in full before acting._")
    tab_df = pd.DataFrame(tab)
    tgt = tab_df[tab_df["rep (book)"].astype(str).map(lambda x: any(is_target(x, n) for n in TARGET_REPS))]
    if len(tgt):
        R.f(19, f"**Free-text red flags in target books:** {len(tgt)} of the 10 high-signal merchants are Renee Walsh / Marcus Bell "
                f"accounts (" + ", ".join(f"{r['merchant']} {r['signal']} [{r['labels']}]" for _, r in tgt.iterrows())[:400] + ").")


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------
def run(R, title, fn, *args):
    try:
        fn(*args)
    except Exception:  # noqa: BLE001 — report and continue
        tb = traceback.format_exc()
        print(f"[eda] section '{title}' failed:\n{tb}", file=sys.stderr)
        R.p(f"\n> **Section '{title}' failed** — traceback below; fix the field mapping in §1.3 and re-run.\n")
        R.p("```\n" + tb[-3000:] + "\n```")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", type=Path, help="folder of CSVs or data-pack.zip")
    ap.add_argument("--out", type=Path, default=ROOT / "analysis" / "eda_report.md")
    ap.add_argument("--banner", default="", help="line printed under the title (e.g. 'SYNTHETIC FIXTURE')")
    args = ap.parse_args(argv)
    src = args.data or next((p for p in DEFAULT_SOURCES if p.exists()), None)
    if src is None:
        raise SystemExit("No data found. Pass --data <folder or data-pack.zip>. Looked in: " +
                         ", ".join(str(p) for p in DEFAULT_SOURCES))
    raw, info = load_pack(src)

    print(f"[eda] source: {src}")
    for k in sorted(raw):
        df = raw[k]
        print(f"[eda] {info[k]['path']}: {len(df):,} rows × {df.shape[1]} cols")
        for c in df.columns:
            print(f"        - {c}  [{infer_kind(c, df[c])}]  null={nullish(df[c]).mean():.2%}")

    C = Ctx(raw, info)
    R = Report()
    missing = [k for k in ("sold_outs", "activities") if k not in C.tk]
    if missing:
        raise SystemExit(f"Required tables not found: {missing}. Files: {sorted(raw)}")
    run(R, "prepare", prepare, C, R)
    run(R, "definition search", run_grid, C)          # compute only; rendered in section 2
    run(R, "schema", sec_schema, C, R)
    ok = C.ACT is not None and bool(C.links)
    for title, fn in [("duplicates", sec_dups), ("migration", sec_migration), ("owners", sec_owners),
                      ("do_not_contact", sec_dnc), ("replicate", sec_replicate)]:
        if ok:
            run(R, title, fn, C, R)
    if getattr(C, "SOw", None) is not None:
        for sub in (sec_waterfall, sec_breakdowns, sec_effort, sec_selection):
            run(R, sub.__name__, sub, C, R)
        run(R, "automation", sec_automation, C, R)
        run(R, "refunds", sec_refunds, C, R)
    run(R, "text", sec_text, C, R)
    body = R.body

    head = ["# EDA report — UK Local restock calls: audit of the Sales Analytics memo", ""]
    if args.banner:
        head += [f"> **{args.banner}**", ""]
    head += [f"Source: `{src.name}` · {len(raw)} CSVs · generated by `analysis/eda.py` (pandas {pd.__version__}, "
             f"numpy {np.__version__}). Memo window: sold-outs {WIN_START:%d %b %Y} – {(WIN_END - pd.Timedelta(days=1)):%d %b %Y}. "
             f"'Called' = ≥1 connected call ≥{CONNECT_SEC // 60} min; 'Attempted' = call activity but none qualifying; "
             f"'Left alone' = no call activity. Lift = GP Called − GP Left alone (gp_30d_after_gbp).", "",
             "## Executive findings", ""]
    for _, _, txt in sorted(R.findings):
        head.append(f"1. {txt}")
    if not R.findings:
        head.append("_No findings generated — see section errors below._")
    text = "\n".join(head) + "\n" + "".join(body)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(text, encoding="utf-8")
    print(f"[eda] wrote {args.out} ({len(text):,} chars, {len(R.findings)} findings)")


if __name__ == "__main__":
    main()
