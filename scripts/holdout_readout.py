"""Restock-call holdout: experiment design, sample-size calculator and ITT readout.

Offline and stdlib-only: no network, no numpy/pandas. Run from the repo root.

    python -m scripts.holdout_readout --simulate-demo                 # design + simulated readout
    python -m scripts.holdout_readout --plan                          # design + sample-size calculator
    python -m scripts.holdout_readout --assign merchants.csv --write-assignments assignments.csv
    python -m scripts.holdout_readout --assignments assignments.csv --outcomes outcomes.csv

Question
--------
Does giving a sold-out deal to a rep as a restock call create GP we would not get anyway,
after paying for the rep's time and for refunds that land after the 30-day GP window?
The memo's £11.08 per call (£340k/yr) is observational. analysis/eda_report.md and
analysis/routing_and_deepdive.md show that most of it is selection: reps call bigger deals,
46% of calls go to band A, and "Called" mixes "cap raised" calls (£78.64) with "no change"
calls (£9.12, worse than Left alone). Only a randomised holdout can settle it.

Design (pre-register before launch)
-----------------------------------
Unit of randomisation: the merchant (merchant_id), not the deal.
  * Merchants often have several deals selling out in the same weeks. A call about one deal
    changes what happens to the others (multi-deal spillover).
  * A rep owns the whole book. Telling a rep "call this merchant about deal 1, don't call
    them about deal 2" is confusing and won't be followed.
  * Every sold-out task inherits its merchant's arm, so no merchant is ever split across arms.

Eligibility is fixed BEFORE assignment and uses only information from before launch:
  * do_not_contact merchants are excluded and never assigned.
  * Deals on an auto-replenish schedule that started before launch are excluded. They restock
    95-100% with or without a call (EDA §3.1) and are due to be suppressed anyway. A merchant
    whose every live deal is auto-replenished is not assigned at all.
  * Changes after launch do NOT remove tasks. A schedule set up, or a DNC flag set, after
    launch can be caused by the treatment itself (a call sets up a top-up, or annoys the
    merchant into opting out). Dropping those tasks would bias the comparison, so they stay
    in the intention-to-treat (ITT) analysis.

Stratification: size_band (A-D) × category (3) = 12 strata. Within a stratum, merchants are
ranked by sha256(salt:merchant_id) and the first round(20% × n) go to the holdout. Every
stratum is exactly 80/20, and anyone with the salt can reproduce the draw. A merchant first
seen after launch gets the same hash and goes to the holdout if it falls below 0.20.

Arms
  * treatment (80%): business as usual. Routing creates restock tasks and reps call.
  * holdout (20%): no restock task for any sold-out at the merchant while the test runs.
    Before launch, Ops must expand assigned merchants to all their eligible deal IDs on
    each run. The review planner ignores merchant-only rows and its snapshot generator
    covers auto-replenish only. Deal Alert e-mails, auto-replenish, account reviews and promised
    callbacks carry on in both arms. A connected restock call in the holdout is logged as
    contamination and kept in the holdout (ITT), not removed.

Primary metric: net GP per eligible task, ITT. Every eligible task in an arm counts, whether
or not it was called.
    net = gp_30d_gbp
          - rep minutes over all attempts (connected and failed) × £ per rep-minute
          - refunds on the deal that land on days 31..maturity after the sold-out
  Estimator: stratified difference in means, each stratum weighted by its share of eligible
  tasks. The 95% CI is computed two ways, and both are reported: a cluster-robust
  (by merchant) linearised SE, and a stratified merchant-cluster bootstrap.

Decision rule (two-sided 95% CI; --min-effect defaults to £0.50/task, about £12k/yr on
~24.6k eligible tasks a year)
  INVALID       Cluster integrity fails (a merchant in both arms), or the assigned merchants
                show a sample-ratio mismatch (chi-square p < 0.001). Fix the pipeline and
                don't read the lift.
  GO            CI lower bound > £0 and point estimate ≥ min-effect. Calls pay for the rep time
                and the late refunds. Keep routing them, and re-test by band before expanding.
  NO-GO         CI upper bound < min-effect. Stop routine restock calls, keep the explicit
                asks ("raise it to 30", "call me first"), and move the rep minutes elsewhere.
  INCONCLUSIVE  Anything else, including the two CI methods reaching different verdicts.
                Don't ship on it. Extend the test if the next freeze allows, else decide on
                cost.
  Guardrail: if more than 10% of holdout tasks got a connected restock call (contamination),
  the read is flagged as diluted. A difference in tasks per merchant between arms is also
  flagged: it would mean calls change how often deals sell out, which shifts the
  per-task denominator.

Sizing (constants below come from analize/data: sold-outs 2025-10-01..2026-09-30, cleaned as
in EDA §2.4 step 5, i.e. no DNC, no auto-replenish, no CRM replay duplicates, and the Feb-2026
"Deal Alert sent" rows dropped)
  * About 472 eligible tasks a week (24,639 over 52.1 weeks; monthly rates 434-538 a week),
    from about 2,590 merchants.
  * Net GP per task has a within-stratum SD of £38.90 and a merchant ICC of 0.065. Tasks per
    merchant grow with test length, so the design effect is 1 + 0.35 · weeks · ICC (1.27 at
    12 weeks). Because of that clustering, the minimum detectable effect (MDE) at 80/20 never
    drops below about £1.9 a task, however long the test runs.
  * Pre-period covariates (merchant GP in month t-1, cap) explain only 4% of the variance
    within a stratum, so CUPED isn't worth it. Capping gp_30d at the pre-period p99 (£185)
    cuts the SD 8% (--gp-cap 185). If used, it must be pre-registered.
  * Why 80/20 rather than 50/50: only a fifth of merchants lose their calls, so less GP is at
    risk. The cost is a variance factor of 1/(0.8 × 0.2) = 6.25 instead of 4, i.e. 1.56× the
    tasks for the same MDE.
  * Default target MDE: £3.29 a task. That is the EDA's "realistic" £80,988/yr spread over
    24,639 eligible tasks.

Calendar
  * Peak Change Freeze, 16 Nov - 7 Jan: routing and its config can't change, and switching
    the holdout on or off is a config change. Launch is the Monday after the first Wednesday
    change review after the freeze (18 Jan 2027). Enrollment has to end, and the readout has
    to land with at least 4 weeks left for the decision and change review, before the next
    freeze (16 Nov 2027).
  * Maturity: a task counts only once sold_out_date + maturity_days ≤ as-of. gp_30d needs
    30 days. 43.2% of refund £ lands after day 30, and only 51% of that late tail has landed
    by day 60 (74% by day 90, EDA refund curve). The default maturity is 60 days, and the
    readout also shows the lift with the unobserved part of the tail grossed up from that
    curve.

Rep cost: the data pack has no cost figure. The default £35/h fully loaded (£0.58 a minute, the
same placeholder as src/money.py) is an ASSUMPTION. The readout prints the break-even £ a minute
so Finance can plug in theirs.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import random
import sys
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from statistics import NormalDist

TREATMENT, HOLDOUT = "treatment", "holdout"
ARMS = (TREATMENT, HOLDOUT)

# ----------------------------------------------------------------------------- EDA constants
# All from analize/data, sold-outs 2025-10-01..2026-09-30, cleaned (EDA §2.4 step 5).
WEEKLY_ELIGIBLE = 472.5                 # 24,639 eligible tasks / 52.1 weeks
WEEKLY_ELIGIBLE_RANGE = (434, 538)      # lowest / highest monthly rate, tasks per week
ELIGIBLE_TASKS_PER_YEAR = 24_639
ELIGIBLE_MERCHANTS = 2_590              # merchants with >= 1 eligible task in the year
SD_NET_WITHIN = 38.90                   # SD of net GP per task within size_band x category
ICC_MERCHANT = 0.065                    # one-way ANOVA ICC on within-stratum residuals
CLUSTER_GROWTH_PER_WEEK = 0.35          # size-weighted tasks/merchant = 1 + 0.35 * weeks
CALL_RATE_BAU = 0.330                   # share of eligible tasks with a connected >= 2 min call
REP_MIN_PER_TASK_BAU = 3.19             # rep minutes over all attempts / eligible task
MEMO_LIFT_PER_CALL = 11.08              # the memo's £ per connected call
EDA_REALISTIC_GBP_YR = 80_988           # EDA §2.4 step 6 "realistic £/yr"
TARGET_MDE = round(EDA_REALISTIC_GBP_YR / ELIGIBLE_TASKS_PER_YEAR, 2)   # £3.29 per task
LATE_REFUND_SHARE_AFTER_D30 = 0.432     # refund £ landing after day 30 (EDA §4.1)
LATE_REFUND_RATE_31_180 = 0.070         # late refunds (days 31-180) as a share of gp_30d
# Share of the day 31-180 late-refund £ that has landed by day N (refunds.csv, same deal_id).
LATE_REFUND_COVERAGE = ((30, 0.0), (45, 0.345), (60, 0.510), (75, 0.633), (90, 0.744),
                        (120, 0.874), (180, 1.0))

# ----------------------------------------------------------------------------- design defaults
HOLDOUT_SHARE = 0.20
MIN_MATURITY_DAYS = 30                  # gp_30d needs a full 30 days after sold_out_date
DEFAULT_MATURITY_DAYS = 60
DATA_LAG_DAYS = 7                       # CRM + refund sync before the readout query
DECISION_BUFFER_DAYS = 28               # readout -> decision -> Wednesday change review
REP_COST_PER_MIN = 35.0 / 60            # ASSUMPTION: £35/h fully loaded, the same placeholder as
                                        # src/money.py MoneyConfig.rep_hourly_cost_gbp (pending Dan's number)
MIN_EFFECT = 0.50                       # £/task worth keeping a routing rule for
CONTAMINATION_WARN = 0.10
SRM_ALPHA = 0.001
FREEZE_START = (11, 16)                 # Peak Change Freeze: 16 Nov ..
FREEZE_END = (1, 7)                     # .. 7 Jan (routing/README.md)
CHANGE_REVIEW_WEEKDAY = 2               # Wednesday
DEFAULT_SALT = "restock-holdout-2027"

# ----------------------------------------------------------------------------- simulation inputs
# Merchants with >= 1 eligible task in the year, per stratum.
STRATUM_MERCHANTS = {
    ("A", "Food & Drink"): 111, ("A", "Health & Beauty"): 136, ("A", "Things to Do"): 56,
    ("B", "Food & Drink"): 223, ("B", "Health & Beauty"): 239, ("B", "Things to Do"): 115,
    ("C", "Food & Drink"): 291, ("C", "Health & Beauty"): 363, ("C", "Things to Do"): 150,
    ("D", "Food & Drink"): 324, ("D", "Health & Beauty"): 411, ("D", "Things to Do"): 171,
}
# rate: eligible tasks per merchant-week; p_called / p_attempt: business-as-usual call outcome;
# p_pos: share of tasks with gp_30d > 0; gp_left: mean gp_30d with no call (Left alone);
# cv_pos: CV of positive gp_30d; restock: restock rate; auto: share of sold-outs on auto-replenish.
BAND_SIM = {
    "A": dict(rate=0.540, p_called=0.440, p_attempt=0.082, p_pos=0.581, gp_left=30.54, cv_pos=1.05, restock=0.700, auto=0.071),
    "B": dict(rate=0.247, p_called=0.383, p_attempt=0.078, p_pos=0.501, gp_left=18.73, cv_pos=0.85, restock=0.557, auto=0.180),
    "C": dict(rate=0.122, p_called=0.229, p_attempt=0.080, p_pos=0.483, gp_left=12.55, cv_pos=0.85, restock=0.495, auto=0.274),
    "D": dict(rate=0.075, p_called=0.104, p_attempt=0.079, p_pos=0.438, gp_left=6.21, cv_pos=0.80, restock=0.443, auto=0.286),
}
# Causal £ per connected call, by band (the simulation's ground truth, not an estimate):
#   eda:  only the cap-raise share of the within-band Called/Left-alone ratio
#         (deep-dive Mystery B2: 23% of band A's log-ratio, 10% of band B's, ~0 in C and D)
#   memo: the memo's within-band Called - Left alone gap, read as fully causal (EDA §2.2)
#   null: calls do nothing
SCENARIOS = {
    "eda": {"A": 4.20, "B": 0.80, "C": 0.0, "D": 0.0},
    "memo": {"A": 17.43, "B": 7.95, "C": 3.48, "D": 1.86},
    "null": {"A": 0.0, "B": 0.0, "C": 0.0, "D": 0.0},
}
SIM_MINUTES_PER_CALLED_TASK = 9.45
SIM_MINUTES_PER_ATTEMPT_ONLY = 0.80
SIM_CONTAMINATION = 0.03                # holdout tasks that still get a connected call
SIM_MERCHANT_SIGMA = 0.42               # lognormal merchant GP multiplier -> ICC ~0.065
SIM_RATE_GAMMA_SHAPE = 5.7              # within-band spread of task rates
SIM_POST_LAUNCH_SCHEDULE = 0.01         # eligible tasks whose schedule started after launch

Z95 = NormalDist().inv_cdf(0.975)


class ClusterIntegrityError(ValueError):
    """A merchant appears in both arms, or a task's reported arm contradicts the assignment."""


# ============================================================================= calendar
def freeze_containing(d: date) -> tuple[date, date] | None:
    for y in (d.year - 1, d.year):
        start, end = date(y, *FREEZE_START), date(y + 1, *FREEZE_END)
        if start <= d <= end:
            return start, end
    return None


def next_freeze_start(d: date) -> date:
    start = date(d.year, *FREEZE_START)
    return start if d < start else date(d.year + 1, *FREEZE_START)


def earliest_launch(today: date) -> tuple[date, date]:
    """(change review, launch Monday) for the first launch on or after ``today`` outside a freeze."""
    d = today
    while True:
        fr = freeze_containing(d)
        if fr:
            d = fr[1] + timedelta(days=1)
        review = d + timedelta(days=(CHANGE_REVIEW_WEEKDAY - d.weekday()) % 7)
        launch = review + timedelta(days=(0 - review.weekday()) % 7 or 7)
        if not (freeze_containing(review) or freeze_containing(launch)):
            return review, launch
        d = launch


def coverage_at(day: int) -> float:
    """Share of the day 31-180 late-refund £ that has landed by ``day`` (EDA refund curve)."""
    pts = LATE_REFUND_COVERAGE
    if day <= pts[0][0]:
        return 0.0
    for (d0, c0), (d1, c1) in zip(pts, pts[1:]):
        if day <= d1:
            return c0 + (c1 - c0) * (day - d0) / (d1 - d0)
    return 1.0


# ============================================================================= sample size
def design_effect(weeks: float, icc: float = ICC_MERCHANT, growth: float = CLUSTER_GROWTH_PER_WEEK) -> float:
    return 1.0 + growth * weeks * icc


def z_mde(alpha: float = 0.05, power: float = 0.80) -> float:
    nd = NormalDist()
    return nd.inv_cdf(1 - alpha / 2) + nd.inv_cdf(power)


def se_for(weeks: float, holdout_share: float = HOLDOUT_SHARE, weekly: float = WEEKLY_ELIGIBLE,
           sd: float = SD_NET_WITHIN, icc: float = ICC_MERCHANT) -> float:
    n = weekly * weeks
    return sd * math.sqrt(design_effect(weeks, icc) * (1 / ((1 - holdout_share) * n) + 1 / (holdout_share * n)))


def mde_for(weeks: float, holdout_share: float = HOLDOUT_SHARE, weekly: float = WEEKLY_ELIGIBLE,
            sd: float = SD_NET_WITHIN, icc: float = ICC_MERCHANT, alpha: float = 0.05, power: float = 0.80) -> float:
    return z_mde(alpha, power) * se_for(weeks, holdout_share, weekly, sd, icc)


def mde_floor(holdout_share: float = HOLDOUT_SHARE, weekly: float = WEEKLY_ELIGIBLE, sd: float = SD_NET_WITHIN,
              icc: float = ICC_MERCHANT, alpha: float = 0.05, power: float = 0.80) -> float:
    """MDE as weeks -> infinity: merchant clustering caps what a longer test can buy."""
    k = 1 / (1 - holdout_share) + 1 / holdout_share
    return z_mde(alpha, power) * sd * math.sqrt(CLUSTER_GROWTH_PER_WEEK * icc * k / weekly)


def merchants_reached(weeks: float) -> int:
    rate = {b: p["rate"] for b, p in BAND_SIM.items()}
    return round(sum(n * (1 - math.exp(-rate[b] * weeks)) for (b, _), n in STRATUM_MERCHANTS.items()))


@dataclass
class PlanRow:
    weeks: int
    tasks: int
    merchants: int
    deff: float
    se: float
    mde: float
    mde_5050: float
    enrollment_end: date
    readout: date
    feasible: bool


@dataclass
class Plan:
    today: date
    change_review: date
    launch: date
    next_freeze: date
    maturity_days: int
    holdout_share: float
    target_mde: float
    rows: list[PlanRow]
    recommended: PlanRow
    target_met: bool
    max_feasible_weeks: int


def validate_maturity_days(maturity_days: int) -> None:
    if maturity_days < MIN_MATURITY_DAYS:
        raise ValueError(
            f"maturity_days must be >= {MIN_MATURITY_DAYS} (gp_30d is incomplete under {MIN_MATURITY_DAYS} days), "
            f"got {maturity_days}"
        )


def validate_launch(launch: date, *, allow_freeze: bool = False) -> None:
    fr = freeze_containing(launch)
    if fr and not allow_freeze:
        raise ValueError(
            f"launch {launch} falls inside the Peak Change Freeze ({fr[0]}..{fr[1]}); "
            "pick a date outside the freeze or pass --allow-freeze"
        )


def build_plan(today: date, *, launch: date | None = None, maturity_days: int = DEFAULT_MATURITY_DAYS,
               holdout_share: float = HOLDOUT_SHARE, target_mde: float = TARGET_MDE, max_weeks: int = 52,
               allow_freeze: bool = False) -> Plan:
    validate_maturity_days(maturity_days)
    review, auto_launch = earliest_launch(today)
    if launch is not None:
        validate_launch(launch, allow_freeze=allow_freeze)
    launch = launch or auto_launch
    freeze = next_freeze_start(launch)
    rows = []
    for w in range(1, max_weeks + 1):
        end = launch + timedelta(weeks=w)
        readout = end + timedelta(days=maturity_days + DATA_LAG_DAYS)
        rows.append(PlanRow(
            weeks=w, tasks=round(WEEKLY_ELIGIBLE * w), merchants=merchants_reached(w), deff=design_effect(w),
            se=se_for(w, holdout_share), mde=mde_for(w, holdout_share), mde_5050=mde_for(w, 0.5),
            enrollment_end=end, readout=readout, feasible=readout + timedelta(days=DECISION_BUFFER_DAYS) <= freeze))
    feasible = [r for r in rows if r.feasible]
    if not feasible:
        raise ValueError(f"no test length fits between launch {launch} and the next freeze {freeze}")
    hits = [r for r in feasible if r.mde <= target_mde]
    rec = hits[0] if hits else feasible[-1]
    return Plan(today, review, launch, freeze, maturity_days, holdout_share, target_mde, rows, rec,
                bool(hits), feasible[-1].weeks)


# ============================================================================= assignment
def stratum_of(size_band: str, category: str) -> str:
    return f"{size_band.strip().upper()}|{category.strip()}"


def hash_unit(salt: str, merchant_id: str) -> float:
    """Deterministic U(0,1) draw for a merchant."""
    h = hashlib.sha256(f"{salt}:{merchant_id.strip()}".encode("utf-8")).hexdigest()
    return int(h[:15], 16) / 16 ** 15


def parse_bool(v) -> bool:
    """Exporter-proof flag parsing ("1", "1.0", " TRUE", "yes" are all true)."""
    s = str(v if v is not None else "").strip().lower()
    if s in ("", "0", "0.0", "false", "f", "no", "n", "none", "nan"):
        return False
    if s in ("1", "1.0", "true", "t", "yes", "y"):
        return True
    raise ValueError(f"not a boolean flag: {v!r}")


@dataclass
class Assignment:
    merchant_id: str
    arm: str
    size_band: str
    category: str
    assigned_at: date

    @property
    def stratum(self) -> str:
        return stratum_of(self.size_band, self.category)


def assign_merchants(merchants: list[dict], *, salt: str = DEFAULT_SALT, holdout_share: float = HOLDOUT_SHARE,
                     assigned_at: date) -> tuple[list[Assignment], list[tuple[str, str]]]:
    """Stratified merchant-cluster randomisation.

    ``merchants``: dicts with merchant_id, size_band, category, do_not_contact and, optionally,
    all_deals_auto_replenished. Returns (assignments, excluded) where excluded is (merchant_id, reason).
    """
    seen: set[str] = set()
    excluded: list[tuple[str, str]] = []
    by_stratum: dict[str, list[dict]] = defaultdict(list)
    for m in merchants:
        mid = str(m["merchant_id"]).strip()
        if not mid:
            raise ValueError("merchant row with blank merchant_id")
        if mid in seen:
            raise ClusterIntegrityError(f"merchant {mid} listed twice in the assignment input")
        seen.add(mid)
        if parse_bool(m.get("do_not_contact")):
            excluded.append((mid, "do_not_contact"))
            continue
        if parse_bool(m.get("all_deals_auto_replenished")):
            excluded.append((mid, "all live deals on auto-replenish"))
            continue
        by_stratum[stratum_of(m["size_band"], m["category"])].append({**m, "merchant_id": mid})
    out: list[Assignment] = []
    for s in sorted(by_stratum):
        ms = sorted(by_stratum[s], key=lambda m: (hash_unit(salt, m["merchant_id"]), m["merchant_id"]))
        k = round(holdout_share * len(ms))
        for i, m in enumerate(ms):
            out.append(Assignment(m["merchant_id"], HOLDOUT if i < k else TREATMENT,
                                  m["size_band"].strip().upper(), m["category"].strip(), assigned_at))
    return out, excluded


def assign_late_joiner(merchant_id: str, size_band: str, category: str, *, assigned_at: date,
                       salt: str = DEFAULT_SALT, holdout_share: float = HOLDOUT_SHARE) -> Assignment:
    arm = HOLDOUT if hash_unit(salt, merchant_id) < holdout_share else TREATMENT
    return Assignment(merchant_id.strip(), arm, size_band.strip().upper(), category.strip(), assigned_at)


# ============================================================================= I/O
def _date(v: str) -> date:
    return date.fromisoformat(str(v).strip()[:10])


def _read_csv(path: Path) -> list[dict]:
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    return [{(k or "").strip(): (v.strip() if isinstance(v, str) else v) for k, v in r.items()} for r in rows]


def _require(rows: list[dict], cols: tuple[str, ...], what: str) -> None:
    have = set(rows[0]) if rows else set()
    missing = [c for c in cols if c not in have]
    if rows and missing:
        raise ValueError(f"{what}: missing column(s) {', '.join(missing)}")


def load_assignments(path: Path) -> dict[str, Assignment]:
    rows = _read_csv(path)
    _require(rows, ("merchant_id", "arm", "size_band", "category", "assigned_at"), str(path))
    return assignments_from_rows(rows)


def assignments_from_rows(rows: list[dict]) -> dict[str, Assignment]:
    out: dict[str, Assignment] = {}
    for r in rows:
        arm = r["arm"].strip().lower()
        if arm not in ARMS:
            raise ValueError(f"merchant {r['merchant_id']}: unknown arm {r['arm']!r}")
        a = Assignment(r["merchant_id"].strip(), arm, r["size_band"].strip().upper(), r["category"].strip(),
                       _date(r["assigned_at"]))
        prev = out.get(a.merchant_id)
        if prev and prev.arm != a.arm:
            raise ClusterIntegrityError(f"merchant {a.merchant_id} is assigned to both arms")
        if prev and prev.stratum != a.stratum:
            raise ClusterIntegrityError(f"merchant {a.merchant_id} is listed in two strata")
        out[a.merchant_id] = a
    return out


def write_assignments(path: Path, assignments: list[Assignment], salt: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["merchant_id", "arm", "size_band", "category", "stratum", "assigned_at", "salt"])
        for a in assignments:
            w.writerow([a.merchant_id, a.arm, a.size_band, a.category, a.stratum, a.assigned_at.isoformat(), salt])


@dataclass
class Task:
    task_id: str
    merchant_id: str
    sold_out: date
    gp: float | None
    minutes: float
    late: float
    connected: bool | None = None
    restocked: bool | None = None
    auto_start: date | None = None
    arm_reported: str | None = None


OUTCOME_COLUMNS = ("task_id", "merchant_id", "sold_out_date", "gp_30d_gbp", "rep_minutes", "late_refunds_gbp")
OPTIONAL_OUTCOME_COLUMNS = ("connected_call", "restocked", "auto_replenish_start", "arm")


def load_outcomes(path: Path) -> list[Task]:
    rows = _read_csv(path)
    _require(rows, OUTCOME_COLUMNS, str(path))
    return tasks_from_rows(rows)


def tasks_from_rows(rows: list[dict]) -> list[Task]:
    out = []
    for r in rows:
        gp = r.get("gp_30d_gbp", "")
        flag = lambda c: parse_bool(r[c]) if r.get(c, "") not in ("", None) else None  # noqa: E731
        out.append(Task(
            task_id=r["task_id"], merchant_id=r["merchant_id"].strip(), sold_out=_date(r["sold_out_date"]),
            gp=float(gp) if gp not in ("", None) else None,
            minutes=float(r.get("rep_minutes") or 0), late=float(r.get("late_refunds_gbp") or 0),
            connected=flag("connected_call"), restocked=flag("restocked"),
            auto_start=_date(r["auto_replenish_start"]) if r.get("auto_replenish_start") else None,
            arm_reported=(r.get("arm") or "").strip().lower() or None))
    return out


def write_outcomes(path: Path, tasks: list[Task]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(OUTCOME_COLUMNS + OPTIONAL_OUTCOME_COLUMNS)
        b = lambda v: "" if v is None else int(v)  # noqa: E731
        for t in tasks:
            w.writerow([t.task_id, t.merchant_id, t.sold_out.isoformat(), "" if t.gp is None else f"{t.gp:.2f}",
                        f"{t.minutes:.2f}", f"{t.late:.2f}", b(t.connected), b(t.restocked),
                        t.auto_start.isoformat() if t.auto_start else "", t.arm_reported or ""])


# ============================================================================= preparation
@dataclass
class Prepared:
    rows: list[tuple[str, str, Task]]          # (stratum, arm, task) for eligible, mature tasks
    excluded: dict[str, dict[str, int]]        # reason -> arm (or "unassigned") -> tasks
    immature: dict[str, int]


def check_cluster_integrity(assignments: dict[str, Assignment], tasks: list[Task]) -> None:
    """Raise if any merchant's tasks carry more than one arm, or an arm other than the assigned one."""
    reported: dict[str, set[str]] = defaultdict(set)
    for t in tasks:
        if t.arm_reported:
            reported[t.merchant_id].add(t.arm_reported)
    for mid, arms in reported.items():
        if len(arms) > 1:
            raise ClusterIntegrityError(f"merchant {mid} has tasks in both arms: {sorted(arms)}")
        a = assignments.get(mid)
        if a and a.arm not in arms:
            raise ClusterIntegrityError(f"merchant {mid}: tasks say {next(iter(arms))}, assignment says {a.arm}")


def prepare(assignments: dict[str, Assignment], tasks: list[Task], *, as_of: date,
            maturity_days: int = DEFAULT_MATURITY_DAYS) -> Prepared:
    validate_maturity_days(maturity_days)
    check_cluster_integrity(assignments, tasks)
    seen_ids: set[str] = set()
    excluded: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    immature: dict[str, int] = defaultdict(int)
    rows = []
    for t in tasks:
        if t.task_id in seen_ids:
            excluded["duplicate task_id"]["any"] += 1
            continue
        seen_ids.add(t.task_id)
        a = assignments.get(t.merchant_id)
        if a is None:
            excluded["merchant not assigned (DNC / all-auto / new)"]["unassigned"] += 1
            continue
        if t.sold_out < a.assigned_at:
            excluded["sold out before assignment"][a.arm] += 1
            continue
        if t.auto_start is not None and t.auto_start <= a.assigned_at:
            excluded["auto-replenish schedule started before launch"][a.arm] += 1
            continue
        if t.sold_out + timedelta(days=maturity_days) > as_of:
            immature[a.arm] += 1
            continue
        if t.gp is None:
            excluded["gp_30d missing"][a.arm] += 1
            continue
        rows.append((a.stratum, a.arm, t))
    return Prepared(rows, {k: dict(v) for k, v in excluded.items()}, dict(immature))


def net_gp(t: Task, cost_per_min: float, gp_cap: float | None = None, late_multiplier: float = 1.0) -> float:
    gp = min(t.gp, gp_cap) if gp_cap is not None else t.gp
    return gp - t.minutes * cost_per_min - t.late * late_multiplier


# ============================================================================= estimators
@dataclass
class Estimate:
    point: float
    se: float
    ci_low: float
    ci_high: float
    arm_means: dict[str, float]
    tasks: dict[str, int]
    merchants: dict[str, int]
    strata_used: list[str]
    strata_dropped: list[str]
    naive_diff: float


def _cells(rows) -> dict[tuple[str, str], list[list[float]]]:
    """(stratum, arm) -> per-merchant [sum of values, task count]."""
    acc: dict[tuple[str, str], dict[str, list[float]]] = defaultdict(lambda: defaultdict(lambda: [0.0, 0]))
    for stratum, arm, mid, y in rows:
        c = acc[(stratum, arm)][mid]
        c[0] += y
        c[1] += 1
    return {k: list(v.values()) for k, v in acc.items()}


def _ratio_mean_var(clusters: list[list[float]]) -> tuple[float, float, float]:
    """Mean per task, its cluster-robust (linearised) variance, and the task count."""
    y = sum(c[0] for c in clusters)
    m = sum(c[1] for c in clusters)
    k = len(clusters)
    mean = y / m
    var = k / (k - 1) * sum((cy - mean * cm) ** 2 for cy, cm in clusters) / m ** 2 if k > 1 else float("nan")
    return mean, var, m


def _usable(cells) -> tuple[list[str], list[str]]:
    strata = sorted({s for s, _ in cells})
    used = [s for s in strata if all(len(cells.get((s, a), [])) >= 2 for a in ARMS)]
    return used, [s for s in strata if s not in used]


def stratified_itt(rows) -> Estimate:
    """Stratified ITT difference (treatment - holdout) of the per-task mean.

    ``rows``: iterable of (stratum, arm, merchant_id, value). Strata without >= 2 merchants in
    both arms are dropped (reported in ``strata_dropped``).
    """
    rows = list(rows)
    cells = _cells(rows)
    used, dropped = _usable(cells)
    if not used:
        raise ValueError("no stratum has at least 2 merchants in both arms")
    stats = {(s, a): _ratio_mean_var(cells[(s, a)]) for s in used for a in ARMS}
    total = sum(stats[k][2] for k in stats)
    point = var = 0.0
    arm_means = {a: 0.0 for a in ARMS}
    for s in used:
        w = (stats[(s, TREATMENT)][2] + stats[(s, HOLDOUT)][2]) / total
        point += w * (stats[(s, TREATMENT)][0] - stats[(s, HOLDOUT)][0])
        var += w * w * (stats[(s, TREATMENT)][1] + stats[(s, HOLDOUT)][1])
        for a in ARMS:
            arm_means[a] += w * stats[(s, a)][0]
    se = math.sqrt(var)
    naive = {}
    for a in ARMS:
        vals = [r[3] for r in rows if r[1] == a and r[0] in used]
        naive[a] = sum(vals) / len(vals)
    return Estimate(point, se, point - Z95 * se, point + Z95 * se, arm_means,
                    tasks={a: int(sum(stats[(s, a)][2] for s in used)) for a in ARMS},
                    merchants={a: sum(len(cells[(s, a)]) for s in used) for a in ARMS},
                    strata_used=used, strata_dropped=dropped, naive_diff=naive[TREATMENT] - naive[HOLDOUT])


def _quantile(sorted_vals: list[float], q: float) -> float:
    pos = q * (len(sorted_vals) - 1)
    lo = math.floor(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def cluster_bootstrap(rows, n_boot: int = 2000, seed: int = 7, alpha: float = 0.05) -> tuple[float, float]:
    """Percentile CI from resampling merchants with replacement within each stratum x arm."""
    cells = _cells(list(rows))
    used, _ = _usable(cells)
    tasks = {s: sum(c[1] for a in ARMS for c in cells[(s, a)]) for s in used}
    total = sum(tasks.values())
    weights = {s: tasks[s] / total for s in used}
    rng = random.Random(seed)
    draws = []
    for _ in range(n_boot):
        d = 0.0
        for s in used:
            for a, sign in ((TREATMENT, 1.0), (HOLDOUT, -1.0)):
                cl = cells[(s, a)]
                pick = rng.choices(cl, k=len(cl))
                d += sign * weights[s] * sum(p[0] for p in pick) / sum(p[1] for p in pick)
        draws.append(d)
    draws.sort()
    return _quantile(draws, alpha / 2), _quantile(draws, 1 - alpha / 2)


def srm_pvalue(observed: dict[str, int], holdout_share: float) -> tuple[float, float]:
    """Chi-square (1 df) sample-ratio-mismatch test. Returns (chi2, p)."""
    n = sum(observed.values())
    exp = {TREATMENT: n * (1 - holdout_share), HOLDOUT: n * holdout_share}
    chi2 = sum((observed.get(a, 0) - exp[a]) ** 2 / exp[a] for a in ARMS if exp[a] > 0)
    return chi2, math.erfc(math.sqrt(chi2 / 2))


def verdict_for(ci_low: float, ci_high: float, point: float, min_effect: float) -> str:
    if ci_low > 0 and point >= min_effect:
        return "GO"
    if ci_high < min_effect:
        return "NO-GO"
    return "INCONCLUSIVE"


def decide(analytic: tuple[float, float], bootstrap: tuple[float, float] | None, point: float, *,
           min_effect: float = MIN_EFFECT, integrity_ok: bool = True, srm_ok: bool = True) -> tuple[str, list[str]]:
    if not integrity_ok:
        return "INVALID", ["cluster integrity failed"]
    if not srm_ok:
        return "INVALID", [f"sample-ratio mismatch on assigned merchants (p < {SRM_ALPHA})"]
    va = verdict_for(*analytic, point, min_effect)
    reasons = [f"analytical CI -> {va}"]
    if bootstrap is not None:
        vb = verdict_for(*bootstrap, point, min_effect)
        reasons.append(f"bootstrap CI -> {vb}")
        if vb != va:
            return "INCONCLUSIVE", reasons + ["the two CI methods disagree"]
    return va, reasons


# ============================================================================= readout
@dataclass
class Config:
    as_of: date
    maturity_days: int = DEFAULT_MATURITY_DAYS
    cost_per_min: float = REP_COST_PER_MIN
    gp_cap: float | None = None
    n_boot: int = 2000
    seed: int = 7
    min_effect: float = MIN_EFFECT
    holdout_share: float = HOLDOUT_SHARE   # the pre-registered share the SRM test checks against

    def __post_init__(self) -> None:
        validate_maturity_days(self.maturity_days)


def readout(assignments: dict[str, Assignment], tasks: list[Task], cfg: Config) -> dict:
    prep = prepare(assignments, tasks, as_of=cfg.as_of, maturity_days=cfg.maturity_days)
    if not prep.rows:
        raise ValueError("no eligible, mature tasks to analyse")
    assigned = {a: sum(1 for x in assignments.values() if x.arm == a) for a in ARMS}
    share = cfg.holdout_share

    def rows_of(fn, keep=lambda s: True):
        return [(s, a, t.merchant_id, fn(t)) for s, a, t in prep.rows if keep(s)]

    primary = rows_of(lambda t: net_gp(t, cfg.cost_per_min, cfg.gp_cap))
    est = stratified_itt(primary)
    boot = cluster_bootstrap(primary, cfg.n_boot, cfg.seed) if cfg.n_boot > 0 else None

    comp = {
        "gross GP £": stratified_itt(rows_of(lambda t: min(t.gp, cfg.gp_cap) if cfg.gp_cap else t.gp)),
        "rep minutes": stratified_itt(rows_of(lambda t: t.minutes)),
        "rep cost £": stratified_itt(rows_of(lambda t: t.minutes * cfg.cost_per_min)),
        f"late refunds d31-{cfg.maturity_days} £": stratified_itt(rows_of(lambda t: t.late)),
    }
    has_conn = any(t.connected is not None for _, _, t in prep.rows)
    has_restock = any(t.restocked is not None for _, _, t in prep.rows)
    if has_conn:
        comp["connected-call rate"] = stratified_itt(rows_of(lambda t: float(bool(t.connected))))
    if has_restock:
        comp["restock rate"] = stratified_itt(rows_of(lambda t: float(bool(t.restocked))))

    cov = coverage_at(cfg.maturity_days)
    # At coverage 0 (maturity 30) no late refund has been observed, so there is nothing to gross up:
    # report n/a rather than repeat the unadjusted lift under a "grossed up" label.
    tail = stratified_itt(rows_of(lambda t: net_gp(t, cfg.cost_per_min, cfg.gp_cap, 1 / cov))) if cov > 0 else None
    d_gross, d_min, d_late = comp["gross GP £"].point, comp["rep minutes"].point, comp[f"late refunds d31-{cfg.maturity_days} £"].point
    breakeven = (d_gross - d_late) / d_min if d_min > 1e-9 else None
    bands = {}
    for band in sorted({s.split("|")[0] for s in est.strata_used}):
        try:
            bands[band] = stratified_itt(rows_of(lambda t: net_gp(t, cfg.cost_per_min, cfg.gp_cap),
                                                 keep=lambda s, b=band: s.startswith(b + "|")))
        except ValueError:
            pass

    # Guardrails
    chi2, p_srm = srm_pvalue(assigned, share)
    holdout_tasks = [t for _, a, t in prep.rows if a == HOLDOUT]
    contamination = (sum(1 for t in holdout_tasks if t.connected) / len(holdout_tasks)) if has_conn and holdout_tasks else None
    per_merchant = _per_merchant_check(assignments, prep, cfg)

    memo = None
    if has_conn:
        d_call = comp["connected-call rate"].point
        memo_net = d_call * MEMO_LIFT_PER_CALL - comp["rep cost £"].point
        memo = {"connected_call_rate_diff": d_call, "memo_implied_itt_net": memo_net,
                "ruled_out": est.ci_high < memo_net,
                "cace_per_connected_call": est.point / d_call if d_call > 0.05 else None}

    verdict, reasons = decide((est.ci_low, est.ci_high), boot, est.point, min_effect=cfg.min_effect,
                              srm_ok=p_srm >= SRM_ALPHA)
    if contamination is not None and contamination > CONTAMINATION_WARN:
        reasons.append(f"holdout contamination {contamination:.1%} > {CONTAMINATION_WARN:.0%}: the lift is diluted")
    if abs(per_merchant["tasks_z"]) > 3:
        reasons.append("tasks per merchant differ by arm (|z| > 3): calls change sell-out frequency; "
                       "read the per-merchant estimate alongside the per-task one")
    weeks = max(1.0, (max(t.sold_out for _, _, t in prep.rows) - min(t.sold_out for _, _, t in prep.rows)).days / 7)
    tasks_per_year = len(prep.rows) / weeks * 52
    return {
        "config": cfg, "prepared": prep, "assigned": assigned, "holdout_share": share,
        "estimate": est, "bootstrap_ci": boot, "components": comp, "tail_adjusted": tail, "tail_coverage": cov,
        "breakeven_cost_per_min": breakeven, "bands": bands, "srm": (chi2, p_srm), "contamination": contamination,
        "per_merchant": per_merchant, "memo": memo, "verdict": verdict, "reasons": reasons,
        "achieved_mde": z_mde() * est.se, "tasks_per_year": tasks_per_year,
    }


def _per_merchant_check(assignments: dict[str, Assignment], prep: Prepared, cfg: Config) -> dict:
    """Net GP and tasks per ASSIGNED merchant (zero-task merchants count as 0), stratified by merchant share."""
    tot: dict[str, list[float]] = {mid: [0.0, 0] for mid in assignments}
    for _, _, t in prep.rows:
        tot[t.merchant_id][0] += net_gp(t, cfg.cost_per_min, cfg.gp_cap)
        tot[t.merchant_id][1] += 1
    groups: dict[tuple[str, str], list[list[float]]] = defaultdict(list)
    for mid, a in assignments.items():
        groups[(a.stratum, a.arm)].append(tot[mid])
    strata = [s for s in sorted({s for s, _ in groups}) if all(len(groups.get((s, a), [])) >= 2 for a in ARMS)]
    n_all = sum(len(groups[(s, a)]) for s in strata for a in ARMS)
    out = {}
    for idx, key in ((0, "net"), (1, "tasks")):
        d = v = 0.0
        means = {a: 0.0 for a in ARMS}
        for s in strata:
            w = (len(groups[(s, TREATMENT)]) + len(groups[(s, HOLDOUT)])) / n_all
            for a, sign in ((TREATMENT, 1), (HOLDOUT, -1)):
                xs = [g[idx] for g in groups[(s, a)]]
                m = sum(xs) / len(xs)
                var = sum((x - m) ** 2 for x in xs) / (len(xs) - 1)
                d += sign * w * m
                v += w * w * var / len(xs)
                means[a] += w * m
        se = math.sqrt(v)
        out[f"{key}_diff"], out[f"{key}_se"], out[f"{key}_means"] = d, se, means
        out[f"{key}_z"] = d / se if se > 0 else 0.0
    return out


# ============================================================================= simulation
def _poisson(rng: random.Random, lam: float) -> int:
    if lam <= 0:
        return 0
    if lam > 50:
        return max(0, round(rng.gauss(lam, math.sqrt(lam))))
    k, p, lim = 0, 1.0, math.exp(-lam)
    while True:
        p *= rng.random()
        if p <= lim:
            return k
        k += 1


@dataclass
class Simulation:
    scenario: str
    weeks: int
    launch: date
    as_of: date
    merchants: list[dict]
    assignments: list[Assignment]
    excluded: list[tuple[str, str]]
    tasks: list[Task]
    true_itt: float
    salt: str


def simulate(*, scenario: str = "eda", weeks: int, launch: date, seed: int = 20270118,
             cost_per_min: float = REP_COST_PER_MIN, maturity_days: int = DEFAULT_MATURITY_DAYS,
             holdout_share: float = HOLDOUT_SHARE, salt: str = DEFAULT_SALT,
             effect_per_call: dict[str, float] | None = None) -> Simulation:
    """Synthetic merchants and tasks calibrated to the EDA, with known per-task treatment effects.

    Each task gets both potential outcomes from the same random draws. The returned ``true_itt`` is
    the stratified average of (net if treated - net if held out) over the tasks the readout keeps,
    so it is exactly the quantity the estimator targets.
    """
    if scenario not in SCENARIOS and effect_per_call is None:
        raise ValueError(f"unknown scenario {scenario!r}; pick one of {sorted(SCENARIOS)}")
    validate_maturity_days(maturity_days)
    effect = effect_per_call or SCENARIOS[scenario]
    rng = random.Random(seed)
    late_rate = LATE_REFUND_RATE_31_180 * coverage_at(maturity_days)
    sig_m = SIM_MERCHANT_SIGMA

    merchants, idx = [], 10001
    for (band, cat), n in STRATUM_MERCHANTS.items():
        for _ in range(n):
            merchants.append(dict(merchant_id=f"SIM{idx}", size_band=band, category=cat,
                                  do_not_contact=0, all_deals_auto_replenished=0))
            idx += 1
    strata = list(STRATUM_MERCHANTS)
    for i in range(30):          # do_not_contact merchants: never assigned
        band, cat = strata[i % len(strata)]
        merchants.append(dict(merchant_id=f"SIM{idx}", size_band=band, category=cat, do_not_contact=1,
                              all_deals_auto_replenished=0))
        idx += 1
    for i in range(60):          # merchants whose every deal is auto-replenished: never assigned
        band, cat = strata[6 + i % 6]
        merchants.append(dict(merchant_id=f"SIM{idx}", size_band=band, category=cat, do_not_contact=0,
                              all_deals_auto_replenished=1))
        idx += 1

    assignments, excluded = assign_merchants(merchants, salt=salt, holdout_share=holdout_share, assigned_at=launch)
    arm_of = {a.merchant_id: a.arm for a in assignments}
    days = weeks * 7
    tasks: list[Task] = []
    diffs: dict[str, list[float]] = defaultdict(list)
    tid = 0

    def new_id() -> str:
        nonlocal tid
        tid += 1
        return f"SIMT-{tid:06d}"

    for m in merchants:
        p = BAND_SIM[m["size_band"]]
        lam = p["rate"] * rng.gammavariate(SIM_RATE_GAMMA_SHAPE, 1 / SIM_RATE_GAMMA_SHAPE)
        mult = rng.lognormvariate(-sig_m ** 2 / 2, sig_m)
        mid, arm = m["merchant_id"], arm_of.get(m["merchant_id"])
        all_auto = bool(m["all_deals_auto_replenished"])
        n_elig = 0 if all_auto else _poisson(rng, lam * weeks)
        n_auto = _poisson(rng, lam * weeks * (p["auto"] / (1 - p["auto"]) if not all_auto else 1.0))
        for _ in range(n_auto):  # pre-launch schedules: dropped by the readout
            sold = launch + timedelta(days=rng.randrange(days))
            gp = p["gp_left"] / p["p_pos"] * mult * rng.lognormvariate(-0.3, 0.77) if rng.random() < 0.9 else 0.0
            tasks.append(Task(new_id(), mid, sold, round(gp, 2), 0.0, round(gp * late_rate, 2), False, True,
                              launch - timedelta(days=rng.randrange(30, 600)), arm))
        sl = math.sqrt(math.log(1 + p["cv_pos"] ** 2))
        for _ in range(n_elig):
            sold = launch + timedelta(days=rng.randrange(days))
            y0 = p["gp_left"] / p["p_pos"] * mult * rng.lognormvariate(-sl ** 2 / 2, sl) if rng.random() < p["p_pos"] else 0.0
            u = rng.random()
            called = u < p["p_called"]
            attempted = not called and u < p["p_called"] + p["p_attempt"]
            contaminated = rng.random() < SIM_CONTAMINATION
            call_min = rng.gammavariate(2.5, SIM_MINUTES_PER_CALLED_TASK / 2.5)
            attempt_min = rng.gammavariate(1.5, SIM_MINUTES_PER_ATTEMPT_ONLY / 1.5)
            # A call lifts GP on deals that restock anyway (bigger cap), not restock itself; the mean
            # effect per connected call stays effect[band].
            eff = effect[m["size_band"]] / p["p_pos"] * rng.expovariate(1.0) if y0 > 0 else 0.0
            late_u = rng.gammavariate(0.5, 2.0)
            restock_extra = rng.random() < max(0.0, (p["restock"] - p["p_pos"]) / (1 - p["p_pos"]))
            pot = {}
            for a, gets_call, mins in ((TREATMENT, called, call_min if called else attempt_min if attempted else 0.0),
                                       (HOLDOUT, contaminated, call_min if contaminated else 0.0)):
                gp = y0 + (eff if gets_call else 0.0)
                pot[a] = dict(gp=gp, minutes=mins, late=gp * late_rate * late_u, connected=gets_call,
                              restocked=gp > 0 or restock_extra)
            auto_start = None
            if rng.random() < SIM_POST_LAUNCH_SCHEDULE:   # schedule set up after launch: stays in ITT
                auto_start = launch + timedelta(days=rng.randrange(1, max(2, (sold - launch).days + 1)))
            if arm is None:     # DNC merchant: routing never sees it, but the export might
                o = pot[HOLDOUT]
            else:
                o = pot[arm]
                net = {a: pot[a]["gp"] - pot[a]["minutes"] * cost_per_min - pot[a]["late"] for a in ARMS}
                if auto_start is None or auto_start > launch:
                    diffs[stratum_of(m["size_band"], m["category"])].append(net[TREATMENT] - net[HOLDOUT])
            tasks.append(Task(new_id(), mid, sold, round(o["gp"], 2), round(o["minutes"], 2), round(o["late"], 2),
                              o["connected"], o["restocked"], auto_start, arm))
    n = sum(len(v) for v in diffs.values())
    true_itt = sum(len(v) / n * (sum(v) / len(v)) for v in diffs.values())
    as_of = launch + timedelta(days=days + maturity_days + DATA_LAG_DAYS)
    tasks.sort(key=lambda t: (t.sold_out, t.task_id))
    return Simulation(scenario, weeks, launch, as_of, merchants, assignments, excluded, tasks, true_itt, salt)


# ============================================================================= formatting
def gbp(x: float | None, dp: int = 2) -> str:
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return "n/a"
    return f"{'-' if x < 0 else ''}£{abs(x):,.{dp}f}"


def _ci(lo: float, hi: float) -> str:
    return f"[{gbp(lo)}, {gbp(hi)}]"


def format_plan(plan: Plan, cost_per_min: float = REP_COST_PER_MIN) -> str:
    rec = plan.recommended
    k = 1 / (1 - plan.holdout_share) + 1 / plan.holdout_share
    rep_cost = REP_MIN_PER_TASK_BAU * cost_per_min
    memo_gross = CALL_RATE_BAU * MEMO_LIFT_PER_CALL
    L = [
        "## Holdout design & sample size",
        "",
        f"- **Unit:** merchant cluster, stratified by size_band × category (12 strata), "
        f"{1 - plan.holdout_share:.0%}/{plan.holdout_share:.0%} treatment/holdout. "
        f"DNC merchants and deals on auto-replenish from before launch are excluded before assignment.",
        f"- **Eligible volume:** ~{WEEKLY_ELIGIBLE:.0f} tasks/week (monthly {WEEKLY_ELIGIBLE_RANGE[0]}–"
        f"{WEEKLY_ELIGIBLE_RANGE[1]}/wk), {ELIGIBLE_MERCHANTS:,} merchants a year.",
        f"- **Variance inputs:** within-stratum SD of net GP {gbp(SD_NET_WITHIN)}, merchant ICC {ICC_MERCHANT}, "
        f"design effect 1 + {CLUSTER_GROWTH_PER_WEEK}·weeks·ICC. Split factor 1/p_T + 1/p_H = {k:.2f} "
        f"(50/50 would be 4.00).",
        f"- **Freeze:** today {plan.today}"
        + (" is inside the Peak Change Freeze." if freeze_containing(plan.today) else ".")
        + f" First change review {plan.change_review} (Wed), launch **{plan.launch} (Mon)**. "
          f"Next freeze starts {plan.next_freeze}. Enrollment and readout must finish "
          f"≥{DECISION_BUFFER_DAYS} days before it.",
        f"- **Maturity:** {plan.maturity_days} days after the last sold-out (+{DATA_LAG_DAYS} days data lag). "
        f"gp_30d needs 30 days. {LATE_REFUND_SHARE_AFTER_D30:.1%} of refund £ lands after day 30, and only "
        f"{coverage_at(plan.maturity_days):.0%} of that tail has landed by day {plan.maturity_days} "
        f"({coverage_at(90):.0%} by day 90).",
        "",
        "| weeks | eligible tasks | merchants reached | DEFF | SE £/task | MDE 80/20 | MDE 50/50 | enrollment ends | readout | fits before freeze |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    show = sorted({w for w in (4, 8, 12, 16, 20, 24, 28, 32, 36) if w <= plan.max_feasible_weeks + 4}
                  | {rec.weeks, plan.max_feasible_weeks})
    for r in plan.rows:
        if r.weeks in show:
            mark = "**" if r.weeks == rec.weeks else ""
            L.append(f"| {mark}{r.weeks}{mark} | {r.tasks:,} | {r.merchants:,} | {r.deff:.2f} | {gbp(r.se)} | "
                     f"{mark}{gbp(r.mde)}{mark} | {gbp(r.mde_5050)} | {r.enrollment_end} | {r.readout} | "
                     f"{'yes' if r.feasible else 'NO'} |")
    L += [
        "",
        "MDE = smallest true ITT net lift per eligible task detected with 80% power at two-sided α = 0.05. "
        f"Clustering sets a floor of {gbp(mde_floor(plan.holdout_share))}/task at "
        f"{1 - plan.holdout_share:.0%}/{plan.holdout_share:.0%} ({gbp(mde_floor(0.5))} at 50/50), however long the test runs.",
        "",
        "Effect sizes to compare against (per eligible task):",
        f"- the memo's claim: {CALL_RATE_BAU:.0%} call rate × {gbp(MEMO_LIFT_PER_CALL)}/call = **{gbp(memo_gross)} gross**, "
        f"{gbp(memo_gross - rep_cost)} net of rep time;",
        f"- the EDA's 'realistic' {gbp(EDA_REALISTIC_GBP_YR, 0)}/yr ÷ {ELIGIBLE_TASKS_PER_YEAR:,} tasks = {gbp(TARGET_MDE)} (default target MDE);",
        f"- rep time in business as usual: {REP_MIN_PER_TASK_BAU} min × {gbp(cost_per_min)}/min = {gbp(rep_cost)} "
        f"(the GP the calls must create just to break even).",
        "",
        f"**Recommendation:** {1 - plan.holdout_share:.0%}/{plan.holdout_share:.0%} for **{rec.weeks} weeks** "
        f"({plan.launch} → {rec.enrollment_end}), readout {rec.readout}, MDE {gbp(rec.mde)}/task "
        f"(≈ {gbp(rec.mde * ELIGIBLE_TASKS_PER_YEAR, 0)}/yr). "
        + ("This meets the target MDE." if plan.target_met else
           f"The target MDE of {gbp(plan.target_mde)} can't be reached before the next freeze, so this is the longest test that fits."),
        f"A net effect as small as the memo's ({gbp(memo_gross - rep_cost)}) is below this MDE: the test can catch "
        f"a memo-sized gross effect, but on the net question it can only rule things out, not confirm a small win.",
    ]
    return "\n".join(L)


def format_readout(r: dict, title: str = "Readout") -> str:
    cfg: Config = r["config"]
    est: Estimate = r["estimate"]
    prep: Prepared = r["prepared"]
    L = [f"## {title}", "",
         f"As of {cfg.as_of}; maturity {cfg.maturity_days} d; rep cost {gbp(cfg.cost_per_min)}/min (assumption); "
         f"gp cap {gbp(cfg.gp_cap) if cfg.gp_cap else 'none'}; bootstrap {cfg.n_boot} draws (seed {cfg.seed}).", "",
         "**Sample**", "",
         "| | treatment | holdout |", "|---|---|---|",
         f"| merchants assigned | {r['assigned'][TREATMENT]:,} | {r['assigned'][HOLDOUT]:,} |",
         f"| merchants with eligible mature tasks | {est.merchants[TREATMENT]:,} | {est.merchants[HOLDOUT]:,} |",
         f"| eligible mature tasks | {est.tasks[TREATMENT]:,} | {est.tasks[HOLDOUT]:,} |",
         f"| tasks not yet mature | {prep.immature.get(TREATMENT, 0):,} | {prep.immature.get(HOLDOUT, 0):,} |"]
    for reason, by in sorted(prep.excluded.items()):
        if "unassigned" in by or "any" in by:
            L.append(f"| excluded: {reason} | {by.get('unassigned', by.get('any', 0)):,} (no arm) | |")
        else:
            L.append(f"| excluded: {reason} | {by.get(TREATMENT, 0):,} | {by.get(HOLDOUT, 0):,} |")
    if est.strata_dropped:
        L.append(f"\nStrata dropped (fewer than 2 merchants in an arm): {', '.join(est.strata_dropped)}")
    chi2, p = r["srm"]
    pm = r["per_merchant"]
    L += ["", "**Guardrails**", "",
          "- Cluster integrity: OK (every merchant in exactly one arm, task arms match the assignment).",
          f"- Sample ratio, assigned merchants: χ² {chi2:.2f}, p {p:.3f} "
          f"(expected holdout share {r['holdout_share']:.1%}) → {'OK' if p >= SRM_ALPHA else 'MISMATCH'}.",
          f"- Holdout contamination (connected restock calls): "
          + (f"{r['contamination']:.1%} → {'OK' if r['contamination'] <= CONTAMINATION_WARN else 'TOO HIGH'}."
             if r["contamination"] is not None else "n/a (no connected_call column)."),
          f"- Tasks per assigned merchant: treatment {pm['tasks_means'][TREATMENT]:.2f} vs holdout "
          f"{pm['tasks_means'][HOLDOUT]:.2f} (z {pm['tasks_z']:+.1f}); net GP per assigned merchant "
          f"Δ {gbp(pm['net_diff'])} ± {gbp(Z95 * pm['net_se'])}.",
          "", "**Primary: ITT net GP per eligible task (treatment − holdout)**", "",
          "| | treatment | holdout | Δ (ITT) | 95% CI analytical | 95% CI bootstrap |",
          "|---|---|---|---|---|---|",
          f"| **net GP £/task** | {gbp(est.arm_means[TREATMENT])} | {gbp(est.arm_means[HOLDOUT])} | **{gbp(est.point)}** | "
          f"{_ci(est.ci_low, est.ci_high)} | {_ci(*r['bootstrap_ci']) if r['bootstrap_ci'] else 'skipped'} |"]
    for name, e in r["components"].items():
        rate = "rate" in name
        f = (lambda x: f"{x:.1%}") if rate else (lambda x: f"{x:.2f}") if name == "rep minutes" else gbp
        fd = (lambda x: f"{x * 100:+.1f} pp") if rate else (lambda x: f"{x:+.2f}") if name == "rep minutes" else gbp
        L.append(f"| {name} | {f(e.arm_means[TREATMENT])} | {f(e.arm_means[HOLDOUT])} | {fd(e.point)} | "
                 f"[{fd(e.ci_low)}, {fd(e.ci_high)}] | |")
    L += ["", f"Unstratified difference in means: {gbp(est.naive_diff)}. Achieved MDE (80% power): "
              f"{gbp(r['achieved_mde'])}/task. Annualised at {r['tasks_per_year']:,.0f} eligible tasks/yr: "
              f"{gbp(est.point * r['tasks_per_year'], 0)} [{gbp(est.ci_low * r['tasks_per_year'], 0)}, "
              f"{gbp(est.ci_high * r['tasks_per_year'], 0)}].", "", "**Sensitivities**", "",
          (f"- Late-refund tail grossed up to day 180 (only {r['tail_coverage']:.0%} landed by day {cfg.maturity_days}): "
           f"Δ {gbp(r['tail_adjusted'].point)} {_ci(r['tail_adjusted'].ci_low, r['tail_adjusted'].ci_high)}."
           if r["tail_adjusted"] is not None else
           f"- Late-refund tail: n/a. None of it has landed by day {cfg.maturity_days}, so the lift above "
           "excludes all late refunds; use --maturity-days 60 or more for this sensitivity."),
          _breakeven_line(r['breakeven_cost_per_min'])]
    if r["memo"]:
        m = r["memo"]
        L.append(f"- Memo check: Δ connected-call rate {m['connected_call_rate_diff'] * 100:+.1f} pp × "
                 f"{gbp(MEMO_LIFT_PER_CALL)} − Δ rep cost ⇒ memo-implied ITT {gbp(m['memo_implied_itt_net'])}/task; "
                 f"the CI {'**rules it out**' if m['ruled_out'] else 'does not rule it out'}.")
        if m["cace_per_connected_call"] is not None:
            L.append(f"- Per connected call (Wald/CACE, exploratory): {gbp(m['cace_per_connected_call'])} net.")
    if r["bands"]:
        L += ["", "Per band (exploratory, not for the decision):", "",
              "| band | treatment tasks | holdout tasks | Δ net £/task | 95% CI |", "|---|---|---|---|---|"]
        for b, e in r["bands"].items():
            L.append(f"| {b} | {e.tasks[TREATMENT]:,} | {e.tasks[HOLDOUT]:,} | {gbp(e.point)} | {_ci(e.ci_low, e.ci_high)} |")
    action = {
        "GO": "Keep routing restock calls; re-test by band before expanding.",
        "NO-GO": "Stop routine restock calls; keep explicit cap requests and 'call me' replies; move the rep minutes.",
        "INCONCLUSIVE": "Do not ship on this; extend if the next freeze allows, otherwise decide on cost.",
        "INVALID": "Fix the assignment/logging pipeline before reading any lift.",
    }[r["verdict"]]
    L += ["", f"### Verdict: {r['verdict']} (min effect {gbp(cfg.min_effect)}/task)", "",
          f"{action} Basis: {'; '.join(r['reasons'])}."]
    return "\n".join(L)


def _breakeven_line(c: float | None) -> str:
    if c is None:
        return "- Break-even rep cost: n/a (treatment used no more rep minutes than the holdout)."
    if c <= 0:
        return ("- Break-even rep cost: none. At the point estimate the calls add no GP net of late refunds, "
                "so they lose money at any rep cost.")
    return (f"- Break-even rep cost: {gbp(c)}/min ({gbp(c * 60)}/h). Above this, calls lose money at the "
            "point estimate.")


def readout_json(r: dict) -> dict:
    est: Estimate = r["estimate"]
    e = lambda x: {"point": x.point, "se": x.se, "ci95": [x.ci_low, x.ci_high],  # noqa: E731
                   "arm_means": x.arm_means, "tasks": x.tasks, "merchants": x.merchants}
    return {
        "verdict": r["verdict"], "reasons": r["reasons"],
        "config": {k: (v.isoformat() if isinstance(v, date) else v) for k, v in vars(r["config"]).items()},
        "primary_itt_net_gp_per_task": {**e(est), "bootstrap_ci95": list(r["bootstrap_ci"]) if r["bootstrap_ci"] else None,
                                        "naive_diff": est.naive_diff, "strata_dropped": est.strata_dropped},
        "components": {k: e(v) for k, v in r["components"].items()},
        "tail_adjusted": e(r["tail_adjusted"]) if r["tail_adjusted"] is not None else None,
        "breakeven_cost_per_min": r["breakeven_cost_per_min"],
        "bands": {k: e(v) for k, v in r["bands"].items()},
        "srm": {"chi2": r["srm"][0], "p": r["srm"][1]}, "contamination": r["contamination"],
        "per_merchant": r["per_merchant"], "memo": r["memo"], "achieved_mde": r["achieved_mde"],
        "excluded": r["prepared"].excluded, "immature": r["prepared"].immature,
    }


# ============================================================================= CLI
def _utf8_stdout() -> None:
    try:
        if not sys.stdout.isatty():
            sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m scripts.holdout_readout",
                                description="Restock-call holdout: design, assignment and ITT readout (offline).")
    mode = p.add_argument_group("mode (pick one)")
    mode.add_argument("--simulate-demo", action="store_true", help="print the design, simulate a test from EDA parameters and read it out")
    mode.add_argument("--plan", action="store_true", help="print the design and the sample-size / duration calculator")
    mode.add_argument("--assign", type=Path, metavar="MERCHANTS_CSV",
                      help="stratified merchant assignment (merchant_id, size_band, category, do_not_contact[, all_deals_auto_replenished])")
    mode.add_argument("--assignments", type=Path, help="assignment CSV (merchant_id, arm, size_band, category, assigned_at)")
    mode.add_argument("--outcomes", type=Path, help="per-task outcomes CSV: " + ", ".join(OUTCOME_COLUMNS)
                      + " [+ " + ", ".join(OPTIONAL_OUTCOME_COLUMNS) + "]")
    d = p.add_argument_group("design")
    d.add_argument("--today", type=date.fromisoformat, default=None, help="planning date (default: today)")
    d.add_argument("--launch", type=date.fromisoformat, default=None, help="override the launch Monday")
    d.add_argument("--allow-freeze", action="store_true",
                   help="allow --launch inside the Peak Change Freeze (16 Nov - 7 Jan)")
    d.add_argument("--holdout-share", type=float, default=HOLDOUT_SHARE)
    d.add_argument("--target-mde", type=float, default=TARGET_MDE, help="£ per eligible task (default %(default)s)")
    d.add_argument("--salt", default=DEFAULT_SALT)
    d.add_argument("--write-assignments", type=Path, help="where --assign writes the assignment CSV")
    a = p.add_argument_group("readout")
    a.add_argument("--as-of", type=date.fromisoformat, default=None, help="data cut-off (default: today; demo: its readout date)")
    a.add_argument("--maturity-days", type=int, default=DEFAULT_MATURITY_DAYS)
    a.add_argument("--rep-cost-per-min", type=float, default=REP_COST_PER_MIN, help="£ per rep-minute (ASSUMPTION, default %(default)s)")
    a.add_argument("--gp-cap", type=float, default=None, help="winsorise gp_30d at this £ (pre-register it)")
    a.add_argument("--min-effect", type=float, default=MIN_EFFECT)
    a.add_argument("--bootstrap", type=int, default=2000, help="cluster-bootstrap draws (0 = skip)")
    a.add_argument("--seed", type=int, default=7)
    a.add_argument("--json-out", type=Path, help="also write the readout as JSON")
    s = p.add_argument_group("demo")
    s.add_argument("--demo-scenario", choices=sorted(SCENARIOS), default="eda")
    s.add_argument("--weeks", type=int, default=None, help="demo test length (default: the recommended one)")
    s.add_argument("--demo-seed", type=int, default=20270118)
    s.add_argument("--demo-out", type=Path, help="keep the simulated CSVs here (default: a temp dir)")
    return p


def main(argv: list[str] | None = None) -> int:
    _utf8_stdout()
    p = _parser()
    args = p.parse_args(argv)
    today = args.today or date.today()
    if sum(bool(x) for x in (args.simulate_demo, args.plan, args.assign, args.assignments or args.outcomes)) != 1:
        p.error("pick exactly one of --simulate-demo, --plan, --assign, or --assignments + --outcomes")
    try:
        validate_maturity_days(args.maturity_days)
        if args.launch is not None:
            validate_launch(args.launch, allow_freeze=args.allow_freeze)
    except ValueError as e:
        p.error(str(e))

    if args.plan or args.simulate_demo:
        plan = build_plan(today, launch=args.launch, maturity_days=args.maturity_days,
                          holdout_share=args.holdout_share, target_mde=args.target_mde,
                          allow_freeze=args.allow_freeze)
        print(format_plan(plan, args.rep_cost_per_min))
        if args.plan:
            return 0
        weeks = args.weeks or plan.recommended.weeks
        sim = simulate(scenario=args.demo_scenario, weeks=weeks, launch=plan.launch, seed=args.demo_seed,
                       cost_per_min=args.rep_cost_per_min, maturity_days=args.maturity_days,
                       holdout_share=args.holdout_share, salt=args.salt)
        with tempfile.TemporaryDirectory(prefix="holdout_demo_") as tmp:
            out = args.demo_out or Path(tmp)
            write_assignments(out / "assignments.csv", sim.assignments, sim.salt)
            write_outcomes(out / "outcomes.csv", sim.tasks)
            assignments, tasks = load_assignments(out / "assignments.csv"), load_outcomes(out / "outcomes.csv")
        cfg = Config(as_of=args.as_of or sim.as_of, maturity_days=args.maturity_days, cost_per_min=args.rep_cost_per_min,
                     gp_cap=args.gp_cap, n_boot=args.bootstrap, seed=args.seed, min_effect=args.min_effect,
                     holdout_share=args.holdout_share)
        r = readout(assignments, tasks, cfg)
        print()
        print(f"## Simulated test: scenario '{sim.scenario}', {sim.weeks} weeks from {sim.launch}")
        print()
        print(f"Causal £ per connected call by band (the simulation's ground truth): "
              + ", ".join(f"{b} {gbp(v)}" for b, v in SCENARIOS[sim.scenario].items())
              + f". {len(sim.tasks):,} sold-out rows exported, {len(sim.excluded)} merchants excluded before assignment."
              + (f" CSVs kept in {args.demo_out}." if args.demo_out else ""))
        print()
        est = r["estimate"]
        covered = est.ci_low <= sim.true_itt <= est.ci_high
        print(f"**True ITT net GP per task (known in simulation): {gbp(sim.true_itt)}**; estimate {gbp(est.point)}, "
              f"95% CI {_ci(est.ci_low, est.ci_high)} → {'covers' if covered else 'MISSES'} the truth.")
        print()
        print(format_readout(r, title="Readout of the simulated test"))
        if args.json_out:
            _write_json(args.json_out, {**readout_json(r), "simulation": {"scenario": sim.scenario, "weeks": sim.weeks,
                                                                          "true_itt": sim.true_itt}})
        return 0

    if args.assign:
        if not args.write_assignments:
            _parser().error("--assign needs --write-assignments PATH")
        launch = args.launch or earliest_launch(today)[1]
        merchants = _read_csv(args.assign)
        _require(merchants, ("merchant_id", "size_band", "category", "do_not_contact"), str(args.assign))
        assignments, excluded = assign_merchants(merchants, salt=args.salt, holdout_share=args.holdout_share,
                                                 assigned_at=launch)
        write_assignments(args.write_assignments, assignments, args.salt)
        n_h = sum(a.arm == HOLDOUT for a in assignments)
        print(f"Assigned {len(assignments):,} merchants ({len(assignments) - n_h:,} treatment / {n_h:,} holdout), "
              f"assigned_at {launch}, salt {args.salt!r}. Excluded {len(excluded):,}: "
              + ", ".join(f"{k} {v}" for k, v in sorted(_count(r for _, r in excluded).items()))
              + f". Written to {args.write_assignments}.")
        if merchants and "all_deals_auto_replenished" not in merchants[0]:
            print("Note: no all_deals_auto_replenished column, so no merchant was excluded for auto-replenish; "
                  "auto-replenished deals are still dropped task by task at readout.")
        return 0

    if not (args.assignments and args.outcomes):
        _parser().error("a readout needs both --assignments and --outcomes")
    cfg = Config(as_of=args.as_of or today, maturity_days=args.maturity_days, cost_per_min=args.rep_cost_per_min,
                 gp_cap=args.gp_cap, n_boot=args.bootstrap, seed=args.seed, min_effect=args.min_effect,
                     holdout_share=args.holdout_share)
    try:
        r = readout(load_assignments(args.assignments), load_outcomes(args.outcomes), cfg)
    except ClusterIntegrityError as e:
        print(f"### Verdict: INVALID\n\nCluster integrity failed: {e}")
        return 2
    print(format_readout(r))
    if args.json_out:
        _write_json(args.json_out, readout_json(r))
    return 0


def _count(items) -> dict:
    c: dict = defaultdict(int)
    for x in items:
        c[x] += 1
    return dict(c)


def _write_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2, default=str), encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
