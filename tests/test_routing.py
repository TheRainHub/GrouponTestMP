import os
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from routing import plan
from routing.generate_suppressions import generate
from routing.suppressions import load_suppressions
from tests._support import REPO_ROOT

INPUT = plan.ROOT / "input/todays_soldouts.csv"
LEGACY = REPO_ROOT / "analize/routing"
SWITCH = "SUPPRESS_SOLDOUT_TASKS"


class RoutingTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(SWITCH, None)
        self.rows = plan.load_rows(INPUT)

    def cli(self, *args):
        return subprocess.check_output([sys.executable, "-B", *args], cwd=REPO_ROOT)

    def test_golden_bytes_and_instant_rollback(self):
        baseline = self.cli("-m", "routing.plan", INPUT)
        self.assertEqual(baseline, self.cli(plan.ROOT / "plan.py", INPUT))
        golden = (REPO_ROOT / "tests/fixtures/legacy_plan.txt").read_text(encoding="utf-8")
        self.assertEqual(baseline, golden.replace("\n", os.linesep).encode())
        if (LEGACY / "routing/plan.py").is_file():
            self.assertEqual(baseline, self.cli(LEGACY / "routing/plan.py", LEGACY / "input/todays_soldouts.csv"))
        os.environ[SWITCH] = "true"
        self.assertNotEqual(baseline, self.cli("-m", "routing.plan", INPUT))
        os.environ[SWITCH] = "false"
        self.assertEqual(baseline, self.cli("-m", "routing.plan", INPUT))

    def test_default_never_reads_csv_and_enabled_filters_both_lists(self):
        self.assertIs(plan.DEFAULTS["suppress_soldout_tasks"], False)
        self.assertIs(plan.load_config()["suppress_soldout_tasks"], False)
        with patch.object(plan, "load_suppressions", side_effect=AssertionError):
            today, carried = plan.build_plan(self.rows)
        on, rest = plan.build_plan(self.rows, config={"suppress_soldout_tasks": True})
        self.assertEqual(list(map(len, [today, carried, on, rest])), [17, 16, 17, 10])
        self.assertEqual(on[:3], today[:3])
        self.assertEqual(on[2]["task_id"], "T-0010")
        self.assertEqual({x["task_id"] for x in today + carried if x not in on + rest},
                         {"T-0026", "T-0027", "T-0028", "T-0029", "T-0031", "T-0036"})
        self.assertEqual(on[3:], sorted(on[3:], key=lambda x: -x["expected_gp"]))
        self.assertTrue(all(x["task_id"] not in {"T-0006", "T-0011", "T-0035"} for x in on + rest))

    def test_stale_snapshot_fails_open_for_both_lists(self):
        baseline = plan.build_plan(self.rows, config={"suppress_soldout_tasks": False})
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "suppressions.csv"
            path.write_text("# generated_as_of=2026-11-08\ndeal_id,merchant_id\n"
                            "D12664-1,M12664\nD10003-1,M10003\n", encoding="utf-8")
            cfg = {"suppress_soldout_tasks": True, "suppression_file": path}
            with self.assertLogs("routing.suppressions", "WARNING") as logs:
                self.assertEqual(plan.build_plan(self.rows, config=cfg), baseline)
            self.assertRegex(logs.output[0], r"suppressions\.csv is stale .*batch_date=2026-11-10.*failing open")

            # At exactly one day old, the same snapshot still filters both deals.
            today, carried = plan.build_plan(self.rows, config=cfg, as_of=date(2026, 11, 9))
            remaining = {item["deal_id"] for item in today + carried}
            self.assertEqual({item["deal_id"] for group in baseline for item in group} - remaining,
                             {"D12664-1", "D10003-1"})

    def test_missing_generated_as_of_fails_open(self):
        baseline = plan.build_plan(self.rows, config={"suppress_soldout_tasks": False})
        warning = "suppressions.csv is missing generated_as_of header, failing open"
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "suppressions.csv"
            cfg = {"suppress_soldout_tasks": True, "suppression_file": path}
            for content in ("", "deal_id,merchant_id\nD12664-1,M12664\nD10003-1,M10003\n"):
                with self.subTest(content=content):
                    path.write_text(content, encoding="utf-8")
                    with self.assertLogs("routing.suppressions", "WARNING") as logs:
                        self.assertEqual(load_suppressions(path), [])
                        self.assertEqual(plan.build_plan(self.rows, config=cfg), baseline)
                    self.assertEqual([r.getMessage() for r in logs.records], [warning, warning])

    def test_latest_sold_out_date_can_make_snapshot_stale(self):
        rows = [dict(row) for row in self.rows]
        rows[1]["sold_out_date"] = "2026-11-12"
        with self.assertLogs("routing.suppressions", "WARNING"):
            actual = plan.build_plan(iter(rows), config={"suppress_soldout_tasks": True})
        self.assertEqual(actual, plan.build_plan(rows, config={"suppress_soldout_tasks": False}))

    def test_manual_suppressions_and_dnc_veto_callbacks(self):
        for flag in (True, False):
            cfg = {"suppressed_deal_ids": [" extra "], "suppress_soldout_tasks": flag}
            rows = [dict(self.rows[3], deal_id=d) for d in (" D12006-1 ", "extra")]
            rows.append(dict(self.rows[3], do_not_contact="1"))
            self.assertEqual(plan.build_plan(rows, config=cfg), ([], []))

    def test_nested_overrides_and_priors(self):
        overrides = {"routing": {"suppressed_deal_ids": ["test"], "suppress_soldout_tasks": True},
                     "priors": {"restock": {"called": .51}}}
        with patch.object(plan, "load_overrides", return_value=overrides):
            os.environ[SWITCH] = "0"
            self.assertFalse(plan.load_config()["suppress_soldout_tasks"])
            self.assertIn("D12006-1", plan.load_config()["suppressed_deal_ids"])
            self.assertEqual(plan.load_priors()["restock"], {"called": .51, "left_alone": .41})
            for bad in (.41, .40, 1.01, "0.61", float("nan")):
                with self.subTest(called=bad), patch.dict(overrides["priors"]["restock"], called=bad):
                    with self.assertRaises(ValueError):
                        plan.load_priors()
                    with self.assertRaises(ValueError):
                        plan.build_plan(self.rows)
                with self.assertRaises(ValueError):
                    plan.build_plan(self.rows, priors={"restock": {"called": bad}})
        with self.assertRaises(ValueError):
            plan.load_config({"suppress_soldout_tasks": "false"})
        os.environ[SWITCH] = "invalid"
        with self.assertRaises(ValueError):
            plan.load_config()

    def test_bom_spaces_bad_rows_and_missing_files(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "s.csv"
            with self.assertLogs("routing.suppressions", "WARNING"):
                self.assertEqual(load_suppressions(path), [])
                path.write_bytes(b"# generated_as_of=2026-11-10\nbad,header\n")
                self.assertEqual(load_suppressions(path), [])
                path.write_bytes(b"\xff")
                self.assertEqual(load_suppressions(path), [])
            path.write_text('# generated_as_of=2026-11-10\n'
                            ' deal_id ,merchant_id\n ,M1\n"broken\na,b,c\nshort\n  ABC , M1 \n',
                            encoding="utf-8-sig")
            cfg = {"suppress_soldout_tasks": True, "suppression_file": path}
            rows = [dict(self.rows[0], merchant_id="M1", deal_id=d) for d in (" ABC ", "DEF")]
            with self.assertLogs("routing.suppressions", "WARNING") as logs:
                today, _ = plan.build_plan(rows, config=cfg)
            self.assertEqual(len(logs.output), 4)
            self.assertEqual([x["deal_id"] for x in today], ["DEF"])

    def test_inclusive_schedule_dates_unique_and_reproducible(self):
        with tempfile.TemporaryDirectory() as folder:
            src, dst = Path(folder) / "raw.csv", Path(folder) / "out.csv"
            src.write_text("deal_id,merchant_id,start_date,end_date\n"
                           "d,m,2026-11-10,2026-11-10\nd,m,2026-01-01,\n"
                           "e,m,2026-11-11,\nf,m,2026-01-01,2026-11-09\n", encoding="utf-8-sig")
            day = date(2026, 11, 10)
            self.assertEqual(generate(src, dst, day), 1)
            self.assertTrue(dst.read_bytes().startswith(b"# generated_as_of=2026-11-10\n"))
            self.assertEqual(load_suppressions(dst)[0]["deal_id"], "d")
            pack = REPO_ROOT / "analize/data/auto_replenish_schedules.csv"
            if pack.exists():
                generate(pack, dst, day)
                self.assertEqual(load_suppressions(dst), load_suppressions())
            self.assertEqual(len(load_suppressions()), 1536)
