"""Offline tests for scripts/holdout_readout.py (stdlib unittest; pytest collects them too)."""
from __future__ import annotations

import contextlib
import csv
import io
import json
import math
import socket
import sys
import tempfile
import unittest
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import holdout_readout as h  # noqa: E402

LAUNCH = date(2027, 1, 18)


@contextlib.contextmanager
def no_network():
    """Fail the test if anything opens a socket or resolves a host."""
    def boom(*a, **k):
        raise AssertionError("network access attempted in an offline test")

    class GuardSocket(socket.socket):
        def __init__(self, *a, **k):
            boom()

    with mock.patch.object(socket, "socket", GuardSocket), mock.patch.object(socket, "create_connection", boom), \
            mock.patch.object(socket, "getaddrinfo", boom):
        yield


def run_cli(argv: list[str]) -> tuple[int, str]:
    buf = io.StringIO()
    with no_network(), contextlib.redirect_stdout(buf):
        code = h.main(argv)
    return code, buf.getvalue()


def merchants(n_per_stratum: int = 40) -> list[dict]:
    out, i = [], 0
    for band in "ABCD":
        for cat in ("Food & Drink", "Health & Beauty", "Things to Do"):
            for _ in range(n_per_stratum):
                out.append(dict(merchant_id=f"M{20000 + i}", size_band=band, category=cat, do_not_contact="0"))
                i += 1
    out.append(dict(merchant_id="M_DNC", size_band="A", category="Food & Drink", do_not_contact="1"))
    out.append(dict(merchant_id="M_DNC2", size_band="B", category="Food & Drink", do_not_contact="TRUE"))
    out.append(dict(merchant_id="M_AUTO", size_band="C", category="Things to Do", do_not_contact="0",
                    all_deals_auto_replenished="1"))
    return out


def task(tid, mid, sold, gp=10.0, minutes=0.0, late=0.0, **kw) -> h.Task:
    return h.Task(tid, mid, sold, gp, minutes, late, **kw)


# ============================================================================= calendar & sizing
class CalendarTests(unittest.TestCase):
    def test_launch_waits_for_change_review_after_peak_freeze(self):
        review, launch = h.earliest_launch(date(2026, 12, 12))
        self.assertEqual(review, date(2027, 1, 13))            # first Wednesday after 7 Jan
        self.assertEqual(review.weekday(), 2)
        self.assertEqual(launch, date(2027, 1, 18))            # the Monday after
        self.assertIsNone(h.freeze_containing(launch))

    def test_launch_outside_freeze_and_never_inside_one(self):
        self.assertEqual(h.earliest_launch(date(2027, 3, 1)), (date(2027, 3, 3), date(2027, 3, 8)))
        review, launch = h.earliest_launch(date(2027, 11, 12))  # the review would fall in the freeze
        self.assertGreater(review, date(2028, 1, 7))
        self.assertIsNone(h.freeze_containing(review))
        self.assertIsNone(h.freeze_containing(launch))

    def test_freeze_window(self):
        self.assertEqual(h.freeze_containing(date(2026, 11, 16)), (date(2026, 11, 16), date(2027, 1, 7)))
        self.assertEqual(h.freeze_containing(date(2027, 1, 7)), (date(2026, 11, 16), date(2027, 1, 7)))
        self.assertIsNone(h.freeze_containing(date(2027, 1, 8)))
        self.assertEqual(h.next_freeze_start(LAUNCH), date(2027, 11, 16))

    def test_late_refund_coverage_curve(self):
        self.assertEqual(h.coverage_at(30), 0.0)
        self.assertAlmostEqual(h.coverage_at(60), 0.51)
        self.assertAlmostEqual(h.coverage_at(90), 0.744)
        self.assertEqual(h.coverage_at(400), 1.0)
        vals = [h.coverage_at(d) for d in range(0, 200, 5)]
        self.assertEqual(vals, sorted(vals))


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.plan = h.build_plan(date(2026, 12, 12))

    def test_weekly_volume_matches_eda(self):
        self.assertTrue(450 <= h.WEEKLY_ELIGIBLE <= 480)
        self.assertAlmostEqual(h.WEEKLY_ELIGIBLE * 52.1, h.ELIGIBLE_TASKS_PER_YEAR, delta=30)

    def test_recommendation_is_80_20_meets_target_and_fits_before_next_freeze(self):
        p, rec = self.plan, self.plan.recommended
        self.assertEqual(p.holdout_share, 0.20)
        self.assertEqual(p.launch, date(2027, 1, 18))
        self.assertTrue(p.target_met)
        self.assertLessEqual(rec.mde, p.target_mde)
        self.assertGreater(p.rows[rec.weeks - 2].mde, p.target_mde)     # one week shorter misses it
        self.assertLessEqual(rec.readout + timedelta(days=h.DECISION_BUFFER_DAYS), p.next_freeze)
        self.assertEqual(rec.readout, rec.enrollment_end + timedelta(days=60 + h.DATA_LAG_DAYS))

    def test_mde_falls_with_weeks_but_not_below_the_cluster_floor(self):
        mdes = [r.mde for r in self.plan.rows]
        self.assertEqual(mdes, sorted(mdes, reverse=True))
        self.assertTrue(all(m > h.mde_floor() for m in mdes))
        self.assertTrue(all(r.mde_5050 < r.mde for r in self.plan.rows))
        self.assertAlmostEqual(h.design_effect(12), 1.273, places=3)

    def test_unreachable_target_falls_back_to_longest_feasible_test(self):
        p = h.build_plan(date(2026, 12, 12), target_mde=1.0)
        self.assertFalse(p.target_met)
        self.assertEqual(p.recommended.weeks, p.max_feasible_weeks)
        self.assertFalse(p.rows[p.max_feasible_weeks].feasible)

    def test_longer_maturity_shortens_the_feasible_window(self):
        p90 = h.build_plan(date(2026, 12, 12), maturity_days=90)
        self.assertLess(p90.max_feasible_weeks, self.plan.max_feasible_weeks)

    def test_launch_inside_freeze_rejected_unless_allowed(self):
        for bad in (date(2026, 11, 16), date(2026, 12, 14), date(2027, 1, 7)):
            with self.subTest(launch=bad):
                with self.assertRaisesRegex(ValueError, "Peak Change Freeze"):
                    h.build_plan(date(2026, 12, 12), launch=bad)
        allowed = h.build_plan(date(2026, 12, 12), launch=date(2026, 12, 14), allow_freeze=True)
        self.assertEqual(allowed.launch, date(2026, 12, 14))
        self.assertEqual(allowed.next_freeze, date(2027, 11, 16))
        outside = h.build_plan(date(2026, 12, 12), launch=date(2027, 1, 8))
        self.assertEqual(outside.launch, date(2027, 1, 8))

    def test_maturity_days_under_30_rejected(self):
        for bad in (-5, 0, 14, 29):
            with self.subTest(maturity_days=bad):
                with self.assertRaisesRegex(ValueError, "maturity_days must be >= 30"):
                    h.build_plan(date(2026, 12, 12), maturity_days=bad)
                with self.assertRaisesRegex(ValueError, "maturity_days must be >= 30"):
                    h.Config(as_of=date(2027, 6, 1), maturity_days=bad)
                with self.assertRaisesRegex(ValueError, "maturity_days must be >= 30"):
                    h.prepare({}, [], as_of=date(2027, 6, 1), maturity_days=bad)
                with self.assertRaisesRegex(ValueError, "maturity_days must be >= 30"):
                    h.simulate(scenario="eda", weeks=4, launch=LAUNCH, maturity_days=bad)
        p30 = h.build_plan(date(2026, 12, 12), maturity_days=30)
        self.assertEqual(p30.maturity_days, 30)


# ============================================================================= cluster integrity
class AssignmentTests(unittest.TestCase):
    def test_every_merchant_in_exactly_one_arm_and_strata_exactly_80_20(self):
        ms = merchants(41)
        assigned, excluded = h.assign_merchants(ms, assigned_at=LAUNCH)
        ids = [a.merchant_id for a in assigned]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(ids), 12 * 41)
        self.assertEqual({a.arm for a in assigned}, set(h.ARMS))
        per = defaultdict(Counter)
        for a in assigned:
            per[a.stratum][a.arm] += 1
        self.assertEqual(len(per), 12)
        for s, c in per.items():
            self.assertEqual(c[h.HOLDOUT], round(0.2 * 41), s)

    def test_dnc_and_all_auto_merchants_are_excluded_before_assignment(self):
        assigned, excluded = h.assign_merchants(merchants(), assigned_at=LAUNCH)
        ids = {a.merchant_id for a in assigned}
        self.assertFalse({"M_DNC", "M_DNC2", "M_AUTO"} & ids)
        self.assertEqual(dict(excluded), {"M_DNC": "do_not_contact", "M_DNC2": "do_not_contact",
                                          "M_AUTO": "all live deals on auto-replenish"})

    def test_assignment_is_reproducible_from_the_salt(self):
        a1, _ = h.assign_merchants(merchants(), assigned_at=LAUNCH, salt="s1")
        a2, _ = h.assign_merchants(list(reversed(merchants())), assigned_at=LAUNCH, salt="s1")
        a3, _ = h.assign_merchants(merchants(), assigned_at=LAUNCH, salt="s2")
        arms = lambda xs: {a.merchant_id: a.arm for a in xs}  # noqa: E731
        self.assertEqual(arms(a1), arms(a2))
        self.assertNotEqual(arms(a1), arms(a3))

    def test_late_joiners_use_the_same_hash_at_about_20_percent(self):
        arms = [h.assign_late_joiner(f"NEW{i}", "B", "Food & Drink", assigned_at=LAUNCH).arm for i in range(5000)]
        self.assertAlmostEqual(arms.count(h.HOLDOUT) / 5000, 0.20, delta=0.02)
        self.assertEqual(h.assign_late_joiner("NEW7", "B", "Food & Drink", assigned_at=LAUNCH).arm, arms[7])

    def test_duplicate_or_conflicting_rows_raise(self):
        with self.assertRaises(h.ClusterIntegrityError):
            h.assign_merchants(merchants() + [merchants()[0]], assigned_at=LAUNCH)
        rows = [dict(merchant_id="M1", arm="treatment", size_band="A", category="Food & Drink", assigned_at="2027-01-18"),
                dict(merchant_id="M1", arm="holdout", size_band="A", category="Food & Drink", assigned_at="2027-01-18")]
        with self.assertRaises(h.ClusterIntegrityError):
            h.assignments_from_rows(rows)
        with self.assertRaises(ValueError):
            h.assignments_from_rows([dict(rows[0], arm="control")])

    def test_tasks_inherit_the_merchant_arm_and_no_merchant_is_split(self):
        sim = h.simulate(scenario="eda", weeks=8, launch=LAUNCH, seed=3)
        arm_of = {a.merchant_id: a.arm for a in sim.assignments}
        arms_seen = defaultdict(set)
        for t in sim.tasks:
            arms_seen[t.merchant_id].add(t.arm_reported)
        multi = [m for m, s in arms_seen.items() if len(s) > 1]
        self.assertEqual(multi, [])
        for mid, s in arms_seen.items():
            self.assertEqual(s, {arm_of.get(mid)})
        h.check_cluster_integrity({a.merchant_id: a for a in sim.assignments}, sim.tasks)   # does not raise

    def test_integrity_check_catches_split_or_misrouted_merchants(self):
        a = h.assignments_from_rows([dict(merchant_id="M1", arm="treatment", size_band="A", category="Food & Drink",
                                          assigned_at="2027-01-18")])
        split = [task("t1", "M1", LAUNCH, arm_reported="treatment"), task("t2", "M1", LAUNCH, arm_reported="holdout")]
        with self.assertRaises(h.ClusterIntegrityError):
            h.check_cluster_integrity(a, split)
        with self.assertRaises(h.ClusterIntegrityError):
            h.check_cluster_integrity(a, [task("t3", "M1", LAUNCH, arm_reported="holdout")])

    def test_flag_parsing_is_exporter_proof(self):
        for v in ("1", "1.0", " TRUE", "yes", "y", True, 1):
            self.assertTrue(h.parse_bool(v), v)
        for v in ("0", "", None, "false", "No", 0):
            self.assertFalse(h.parse_bool(v), v)
        with self.assertRaises(ValueError):
            h.parse_bool("maybe")


# ============================================================================= eligibility & ITT
class PrepareTests(unittest.TestCase):
    def test_exclusions_use_pre_launch_information_only(self):
        a = h.assignments_from_rows([dict(merchant_id=m, arm=arm, size_band="A", category="Food & Drink",
                                          assigned_at="2027-01-18") for m, arm in (("M1", "treatment"), ("M2", "holdout"))])
        d = LAUNCH + timedelta(days=5)
        tasks = [
            task("ok", "M1", d),
            task("dup", "M1", d), task("dup", "M1", d),
            task("unassigned", "M9", d),
            task("before", "M1", LAUNCH - timedelta(days=1)),
            task("auto_pre", "M2", d, auto_start=LAUNCH - timedelta(days=200)),
            task("auto_post", "M2", d, auto_start=LAUNCH + timedelta(days=2)),   # treatment-caused: kept
            task("immature", "M1", date(2027, 3, 1)),
            task("no_gp", "M2", d, gp=None),
        ]
        p = h.prepare(a, tasks, as_of=d + timedelta(days=60), maturity_days=60)
        self.assertEqual(sorted(t.task_id for _, _, t in p.rows), ["auto_post", "dup", "ok"])
        self.assertEqual(p.excluded["duplicate task_id"], {"any": 1})
        self.assertEqual(p.excluded["merchant not assigned (DNC / all-auto / new)"], {"unassigned": 1})
        self.assertEqual(p.excluded["sold out before assignment"], {"treatment": 1})
        self.assertEqual(p.excluded["auto-replenish schedule started before launch"], {"holdout": 1})
        self.assertEqual(p.excluded["gp_30d missing"], {"holdout": 1})
        self.assertEqual(p.immature, {"treatment": 1})


class ITTTests(unittest.TestCase):
    def test_net_gp_subtracts_rep_time_on_all_attempts_and_late_refunds(self):
        t = task("t", "M", LAUNCH, gp=40.0, minutes=10.0, late=3.0)
        self.assertAlmostEqual(h.net_gp(t, 0.5), 40 - 5 - 3)
        self.assertAlmostEqual(h.net_gp(t, 0.5, gp_cap=30), 30 - 5 - 3)
        self.assertAlmostEqual(h.net_gp(t, 0.5, late_multiplier=2), 40 - 5 - 6)

    # S1: T = m1 {10, 20}, m2 {30} -> 20; H = m3 {5}, m4 {15, 10} -> 10; 6 tasks
    # S2: T = m5 {4}, m6 {6} -> 5;        H = m7 {1}, m8 {3} -> 2;        4 tasks
    ROWS = [("S1", "treatment", "m1", 10), ("S1", "treatment", "m1", 20), ("S1", "treatment", "m2", 30),
            ("S1", "holdout", "m3", 5), ("S1", "holdout", "m4", 15), ("S1", "holdout", "m4", 10),
            ("S2", "treatment", "m5", 4), ("S2", "treatment", "m6", 6),
            ("S2", "holdout", "m7", 1), ("S2", "holdout", "m8", 3)]

    def test_stratified_itt_matches_hand_calculation(self):
        e = h.stratified_itt(self.ROWS)
        self.assertAlmostEqual(e.point, 0.6 * (20 - 10) + 0.4 * (5 - 2))          # 7.2
        self.assertAlmostEqual(e.arm_means["treatment"], 14.0)
        self.assertAlmostEqual(e.arm_means["holdout"], 6.8)
        # cluster-robust variances: S1 T 2*200/9, S1 H 2*50/9, S2 T 1, S2 H 1
        self.assertAlmostEqual(e.se, math.sqrt(0.36 * (400 / 9 + 100 / 9) + 0.16 * 2))
        self.assertAlmostEqual(e.ci_low, e.point - h.Z95 * e.se)
        self.assertEqual(e.tasks, {"treatment": 5, "holdout": 5})
        self.assertEqual(e.merchants, {"treatment": 4, "holdout": 4})

    def test_strata_without_two_merchants_per_arm_are_dropped(self):
        e = h.stratified_itt(self.ROWS + [("S3", "treatment", "m9", 100), ("S3", "holdout", "m10", 0),
                                          ("S3", "holdout", "m11", 0)])
        self.assertEqual(e.strata_dropped, ["S3"])
        self.assertAlmostEqual(e.point, 7.2)
        with self.assertRaises(ValueError):
            h.stratified_itt([("S", "treatment", "a", 1), ("S", "holdout", "b", 1)])

    def test_stratification_removes_band_mix_bias(self):
        # Treatment is band-A heavy by chance; within each band the effect is +1.
        rows = []
        for i in range(30):
            rows.append(("A", "treatment", f"a{i}", 51.0))
        for i in range(3):
            rows.append(("A", "holdout", f"ah{i}", 50.0))
            rows.append(("D", "treatment", f"d{i}", 6.0))
        for i in range(30):
            rows.append(("D", "holdout", f"dh{i}", 5.0))
        e = h.stratified_itt(rows)
        self.assertAlmostEqual(e.point, 1.0)
        self.assertGreater(e.naive_diff, 30)

    def test_bootstrap_is_seeded_and_brackets_the_estimate(self):
        sim = h.simulate(scenario="memo", weeks=12, launch=LAUNCH, seed=11)
        prep = h.prepare({a.merchant_id: a for a in sim.assignments}, sim.tasks, as_of=sim.as_of)
        rows = [(s, a, t.merchant_id, h.net_gp(t, 0.5)) for s, a, t in prep.rows]
        e = h.stratified_itt(rows)
        b1 = h.cluster_bootstrap(rows, n_boot=300, seed=5)
        self.assertEqual(b1, h.cluster_bootstrap(rows, n_boot=300, seed=5))
        self.assertLess(b1[0], e.point)
        self.assertGreater(b1[1], e.point)
        self.assertAlmostEqual((b1[1] - b1[0]) / (e.ci_high - e.ci_low), 1.0, delta=0.3)

    def test_srm(self):
        self.assertEqual(h.srm_pvalue({"treatment": 800, "holdout": 200}, 0.2), (0.0, 1.0))
        self.assertLess(h.srm_pvalue({"treatment": 700, "holdout": 300}, 0.2)[1], h.SRM_ALPHA)

    def test_decision_rule(self):
        self.assertEqual(h.decide((0.2, 2.0), None, 1.1)[0], "GO")
        self.assertEqual(h.decide((0.1, 0.9), None, 0.3)[0], "INCONCLUSIVE")     # positive but below min-effect
        self.assertEqual(h.decide((0.1, 0.4), None, 0.25)[0], "NO-GO")           # rules out anything worth having
        self.assertEqual(h.decide((-3.0, -0.5), None, -1.7)[0], "NO-GO")
        self.assertEqual(h.decide((-1.0, 2.0), None, 0.5)[0], "INCONCLUSIVE")
        self.assertEqual(h.decide((0.2, 2.0), (-0.1, 2.1), 1.1)[0], "INCONCLUSIVE")  # methods disagree
        self.assertEqual(h.decide((0.2, 2.0), None, 1.1, srm_ok=False)[0], "INVALID")
        self.assertEqual(h.decide((0.2, 2.0), None, 1.1, integrity_ok=False)[0], "INVALID")


# ============================================================================= demo simulation
class SimulationTests(unittest.TestCase):
    def test_estimate_recovers_the_known_simulated_effect(self):
        for scenario, seed in (("memo", 21), ("eda", 22), ("null", 23)):
            with self.subTest(scenario=scenario):
                sim = h.simulate(scenario=scenario, weeks=22, launch=LAUNCH, seed=seed)
                r = h.readout({a.merchant_id: a for a in sim.assignments}, sim.tasks,
                              h.Config(as_of=sim.as_of, n_boot=0))
                e = r["estimate"]
                self.assertLess(abs(e.point - sim.true_itt), 3 * e.se)
                self.assertTrue(e.ci_low <= sim.true_itt <= e.ci_high)
                self.assertGreater(r["srm"][1], h.SRM_ALPHA)
                self.assertLess(r["contamination"], h.CONTAMINATION_WARN)

    def test_true_effect_reflects_scenario_and_rep_cost(self):
        kw = dict(weeks=16, launch=LAUNCH, seed=4)
        memo, eda, null = (h.simulate(scenario=s, **kw).true_itt for s in ("memo", "eda", "null"))
        self.assertGreater(memo, eda)
        self.assertGreater(eda, null)
        self.assertLess(null, 0)               # no GP effect: only the rep-time difference is left
        holdout_minutes = h.SIM_CONTAMINATION * h.SIM_MINUTES_PER_CALLED_TASK
        self.assertAlmostEqual(null, -(h.REP_MIN_PER_TASK_BAU - holdout_minutes) * h.REP_COST_PER_MIN, delta=0.15)

    def test_simulated_volume_and_exclusions_look_like_the_eda(self):
        sim = h.simulate(scenario="eda", weeks=22, launch=LAUNCH, seed=8)
        prep = h.prepare({a.merchant_id: a for a in sim.assignments}, sim.tasks, as_of=sim.as_of)
        self.assertAlmostEqual(len(prep.rows) / 22, h.WEEKLY_ELIGIBLE, delta=50)
        self.assertEqual(len(sim.excluded), 90)
        self.assertTrue(all(t.sold_out + timedelta(days=60) <= sim.as_of for t in sim.tasks))


class CLITests(unittest.TestCase):
    def test_demo_runs_offline_and_its_csvs_read_back_identically(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            code, text = run_cli(["--simulate-demo", "--today", "2026-12-12", "--bootstrap", "200",
                                  "--demo-out", str(out / "demo"), "--json-out", str(out / "demo.json")])
            self.assertEqual(code, 0)
            self.assertIn("Recommendation:", text)
            self.assertIn("### Verdict:", text)
            self.assertIn("2027-01-18", text)
            j = json.loads((out / "demo.json").read_text(encoding="utf-8"))
            self.assertIn(j["verdict"], {"GO", "NO-GO", "INCONCLUSIVE"})
            as_of = j["config"]["as_of"]
            code2, text2 = run_cli(["--assignments", str(out / "demo" / "assignments.csv"),
                                    "--outcomes", str(out / "demo" / "outcomes.csv"), "--as-of", as_of,
                                    "--bootstrap", "200", "--json-out", str(out / "re.json")])
            self.assertEqual(code2, 0)
            j2 = json.loads((out / "re.json").read_text(encoding="utf-8"))
            self.assertAlmostEqual(j2["primary_itt_net_gp_per_task"]["point"], j["primary_itt_net_gp_per_task"]["point"])
            self.assertEqual(j2["verdict"], j["verdict"])

    def test_plan_mode(self):
        code, text = run_cli(["--plan", "--today", "2026-12-12"])
        self.assertEqual(code, 0)
        self.assertIn("Peak Change Freeze", text)
        self.assertIn("80%/20%", text)

    def test_assign_mode_writes_one_row_per_eligible_merchant(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = Path(tmp) / "merchants.csv", Path(tmp) / "assignments.csv"
            ms = merchants(10)
            with open(src, "w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=["merchant_id", "size_band", "category", "do_not_contact",
                                                  "all_deals_auto_replenished"])
                w.writeheader()
                for m in ms:
                    w.writerow({"all_deals_auto_replenished": "0", **m})
            code, text = run_cli(["--assign", str(src), "--write-assignments", str(dst), "--today", "2026-12-12"])
            self.assertEqual(code, 0)
            a = h.load_assignments(dst)
            self.assertEqual(len(a), 120)
            self.assertEqual(Counter(x.arm for x in a.values())["holdout"], 12 * round(0.2 * 10))
            self.assertEqual({x.assigned_at for x in a.values()}, {LAUNCH})

    def test_readout_refuses_a_split_merchant(self):
        with tempfile.TemporaryDirectory() as tmp:
            sim = h.simulate(scenario="eda", weeks=4, launch=LAUNCH, seed=9)
            first = next(t for t in sim.tasks if t.arm_reported)
            first.arm_reported = h.HOLDOUT if first.arm_reported == h.TREATMENT else h.TREATMENT
            h.write_assignments(Path(tmp) / "a.csv", sim.assignments, sim.salt)
            h.write_outcomes(Path(tmp) / "o.csv", sim.tasks)
            code, text = run_cli(["--assignments", str(Path(tmp) / "a.csv"), "--outcomes", str(Path(tmp) / "o.csv"),
                                  "--as-of", sim.as_of.isoformat(), "--bootstrap", "0"])
            self.assertEqual(code, 2)
            self.assertIn("INVALID", text)

    def test_exactly_one_mode(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                h.main([])
            with self.assertRaises(SystemExit):
                h.main(["--plan", "--simulate-demo"])

    def test_cli_guards_freeze_and_maturity_days(self):
        err = io.StringIO()
        with no_network(), contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as cm:
                h.main(["--plan", "--today", "2026-12-12", "--launch", "2026-12-14"])
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("Peak Change Freeze", err.getvalue())

        code, text = run_cli(["--plan", "--today", "2026-12-12", "--launch", "2026-12-14", "--allow-freeze"])
        self.assertEqual(code, 0)
        self.assertIn("2026-12-14", text)

        err2 = io.StringIO()
        with no_network(), contextlib.redirect_stderr(err2):
            with self.assertRaises(SystemExit) as cm2:
                h.main(["--plan", "--today", "2026-12-12", "--maturity-days", "29"])
        self.assertEqual(cm2.exception.code, 2)
        self.assertIn("maturity_days", err2.getvalue())

        code3, _ = run_cli(["--plan", "--today", "2026-12-12", "--maturity-days", "30"])
        self.assertEqual(code3, 0)


# ============================================================================= audit follow-ups
class AuditTests(unittest.TestCase):
    """Edge cases from the review of the design rules (freeze, maturity, ITT, no network)."""

    def test_module_never_imports_a_network_stack(self):
        import subprocess
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import scripts.holdout_readout; "
                "print(','.join(m for m in ('socket', 'ssl', 'urllib.request', 'http.client', 'requests') "
                "if m in sys.modules))")
        out = subprocess.run([sys.executable, "-I", "-c", code, str(REPO_ROOT)], capture_output=True,
                             text=True, check=True, timeout=60)
        self.assertEqual(out.stdout.strip(), "")

    def test_freeze_edges(self):
        self.assertIsNone(h.freeze_containing(date(2026, 11, 15)))
        self.assertIsNotNone(h.freeze_containing(date(2026, 11, 16)))
        self.assertIsNotNone(h.freeze_containing(date(2027, 1, 7)))
        self.assertIsNone(h.freeze_containing(date(2027, 1, 8)))
        # Planning from inside any part of the freeze always lands on the same post-freeze launch.
        for today in (date(2026, 11, 16), date(2026, 12, 25), date(2027, 1, 7)):
            self.assertEqual(h.earliest_launch(today), (date(2027, 1, 13), date(2027, 1, 18)))

    def test_maturity_boundary_is_inclusive(self):
        a = h.assignments_from_rows([dict(merchant_id="M1", arm="treatment", size_band="A", category="Food & Drink",
                                          assigned_at="2027-01-18")])
        sold = LAUNCH + timedelta(days=3)
        ts = [task("ready", "M1", sold), task("not_yet", "M1", sold + timedelta(days=1))]
        p = h.prepare(a, ts, as_of=sold + timedelta(days=60), maturity_days=60)
        self.assertEqual([t.task_id for _, _, t in p.rows], ["ready"])
        self.assertEqual(p.immature, {"treatment": 1})

    def _sim_readout(self, maturity_days: int) -> tuple[h.Simulation, dict]:
        sim = h.simulate(scenario="eda", weeks=10, launch=LAUNCH, seed=31, maturity_days=maturity_days)
        r = h.readout({a.merchant_id: a for a in sim.assignments}, sim.tasks,
                      h.Config(as_of=sim.as_of, maturity_days=maturity_days, n_boot=0))
        return sim, r

    def test_tail_gross_up_uses_the_refund_curve(self):
        sim, r = self._sim_readout(60)
        prep = r["prepared"]
        cov = h.coverage_at(60)
        rows = [(s, a, t.merchant_id, h.net_gp(t, h.REP_COST_PER_MIN, None, 1 / cov)) for s, a, t in prep.rows]
        self.assertAlmostEqual(r["tail_adjusted"].point, h.stratified_itt(rows).point)
        self.assertAlmostEqual(r["tail_coverage"], 0.51)

    def test_tail_is_not_applicable_when_no_late_refunds_have_landed(self):
        _, r = self._sim_readout(30)
        self.assertEqual(r["tail_coverage"], 0.0)
        self.assertIsNone(r["tail_adjusted"])
        self.assertIn("Late-refund tail: n/a", h.format_readout(r))
        self.assertIsNone(h.readout_json(r)["tail_adjusted"])

    def test_ci_is_symmetric_95_percent_normal_interval(self):
        _, r = self._sim_readout(60)
        e = r["estimate"]
        self.assertAlmostEqual(h.Z95, 1.959964, places=5)
        self.assertAlmostEqual(e.ci_high - e.point, e.point - e.ci_low)
        self.assertAlmostEqual((e.ci_high - e.ci_low) / 2, h.Z95 * e.se)


if __name__ == "__main__":
    unittest.main()
