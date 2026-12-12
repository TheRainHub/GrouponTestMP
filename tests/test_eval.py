import io
import unittest
from contextlib import redirect_stdout
from datetime import date

from eval.run_eval import ROOT, evaluate, main, read
from src.detector import DEFAULT_LOOKBACK_DAYS, DetectorConfig, prepare_merchant, select_llm_records
from src.signals import QUOTE_SIGNALS, Signals
from tests._support import no_network


class BenchmarkTests(unittest.TestCase):
    def test_confirmed_merchant_opt_outs_match_scored_signals(self):
        labels = read(ROOT / "eval/ground_truth.json")["merchants"]
        for mid, opted_out in {"M10001": True, "M10766": True, "M12909": False}.items():
            with self.subTest(merchant_id=mid):
                self.assertIs(labels[mid]["merchant_opt_out"], opted_out)
                self.assertEqual("merchant_opt_out" in labels[mid]["positive"], opted_out)

    def test_micro_scores_and_mistakes(self):
        truth = {"as_of": "day", "merchants": {
            "a": {"positive": ["broken_link", "explicit_cap_request"]}, "b": {"positive": []}}}
        rows = [{"merchant_id": "a", "active_signals": ["broken_link", "merchant_opt_out"]},
                {"merchant_id": "b", "active_signals": []}]
        doc = {"as_of": "day", "merchants": rows}
        score = evaluate(truth, doc)
        self.assertEqual(score["fp"], [("a", "merchant_opt_out")])
        self.assertEqual(score["fn"], [("a", "explicit_cap_request")])
        self.assertEqual((score["precision"], score["recall"], score["exact"]), (.5, .5, 1))
        self.assertAlmostEqual(score["agreement"], 1 - 2 / (2 * len(QUOTE_SIGNALS)))
        for bad in (rows[:1], rows + rows, [dict(rows[0], active_signals=["typo"]), rows[1]]):
            with self.assertRaises(ValueError):
                evaluate(truth, dict(doc, merchants=bad))
        with self.assertRaises(ValueError):
            evaluate(truth, dict(doc, as_of="yesterday"))

    def test_snapshot_coverage_and_provenance(self):
        bundle = read(ROOT / "data/today_and_eval_bundle.json")
        truth = read(ROOT / "eval/ground_truth.json")
        self.assertEqual(set(truth["merchants"]), set(bundle["sets"]["benchmark"]))
        self.assertEqual(len(truth["merchants"]), 10)
        accounts = {m["merchant_id"]: prepare_merchant(m) for m in bundle["merchants"]}
        self.assertEqual(len(accounts), 26)
        as_of = date.fromisoformat(bundle["as_of"])
        for mid, label in truth["merchants"].items():
            records = {r.record_id: r for r in accounts[mid].records}
            for signal, rid in label["positive"].items():
                age = (as_of - date.fromisoformat(records[rid].date)).days
                self.assertTrue(0 <= age <= DEFAULT_LOOKBACK_DAYS[signal], (mid, signal))
        for mode in ("llm", "offline"):
            doc = read(ROOT / f"data/{mode}_detector_results.json")
            self.assertEqual((doc["mode"], doc["as_of"]), (mode, bundle["as_of"]))
            self.assertCountEqual([m["merchant_id"] for m in doc["merchants"]], list(accounts))
            for row in doc["merchants"]:
                records = accounts[row["merchant_id"]].records
                if mode == "llm" and select_llm_records(records, as_of, DetectorConfig()):
                    self.assertEqual(row["extraction"]["engine"], "llm")
                self.assertEqual(Signals.from_dict(row["signals"]).active(), row["active_signals"])
                self.assertEqual(set(row["active_signals"]), {q["signal"] for q in row["quotes"]})
                for q in row["quotes"]:
                    self.assertTrue(any(q["record_id"] == r.record_id and q["date"] == r.date
                                        and q["source"] == r.source and q["text"] in r.text for r in records))

    def test_cli_offline(self):
        with no_network() as calls, redirect_stdout(io.StringIO()) as output:
            main()
        self.assertEqual(calls, [])
        for word in ("llm", "offline", "Precision", "Recall", "Agreement", "FP", "FN"):
            self.assertIn(word, output.getvalue())
