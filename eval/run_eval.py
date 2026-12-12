"""Compare active signals in both saved snapshots. No inference or network access."""
import json
from pathlib import Path

from src.signals import QUOTE_SIGNALS

ROOT = Path(__file__).resolve().parents[1]


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def evaluate(truth, results):
    if truth["as_of"] != results["as_of"]:
        raise ValueError("snapshot dates differ")
    rows = {r["merchant_id"]: r for r in results["merchants"]}
    if len(rows) != len(results["merchants"]):
        raise ValueError("duplicate merchant")
    tp = exact = 0
    fp, fn = [], []
    for mid, label in truth["merchants"].items():
        if mid not in rows:
            raise ValueError(f"missing merchant {mid}")
        expected = set(label["positive"])
        actual = set(rows[mid]["active_signals"])
        if (expected | actual).difference(QUOTE_SIGNALS):
            raise ValueError(f"unknown signal for {mid}")
        tp += len(expected & actual)
        exact += expected == actual
        fp.extend((mid, s) for s in sorted(actual - expected))
        fn.extend((mid, s) for s in sorted(expected - actual))
    n = len(truth["merchants"])
    return dict(tp=tp, fp=fp, fn=fn, exact=exact, merchants=n,
                precision=tp / (tp + len(fp)) if tp or fp else None,
                recall=tp / (tp + len(fn)) if tp or fn else None,
                agreement=1 - (len(fp) + len(fn)) / (n * len(QUOTE_SIGNALS)))


def percent(value):
    return "n/a" if value is None else f"{value:.1%}"


def main():
    truth = read(ROOT / "eval/ground_truth.json")
    print(f"{truth['as_of']} | {len(truth['merchants'])} merchants x {len(QUOTE_SIGNALS)} signals")
    print("Mode      TP  FP  FN  Precision  Recall  Agreement  Exact sets")
    scores = {}
    for mode in ("llm", "offline"):
        doc = read(ROOT / f"data/{mode}_detector_results.json")
        s = scores[mode] = evaluate(truth, doc)
        print(f"{mode:<8} {s['tp']:3} {len(s['fp']):3} {len(s['fn']):3}  "
              f"{percent(s['precision']):>9} {percent(s['recall']):>7} {percent(s['agreement']):>10}  "
              f"{s['exact']}/{s['merchants']}")
    for mode, s in scores.items():
        for key in ("fp", "fn"):
            details = ", ".join(f"{mid} {signal}" for mid, signal in s[key])
            print(f"{mode} {key.upper()}  {details or 'none'}")


if __name__ == "__main__":
    main()
