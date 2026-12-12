"""Create a deterministic, deal-level snapshot from inclusive schedule dates."""
import argparse
import csv
from datetime import date
from pathlib import Path

from .suppressions import COLUMNS, DATE_PREFIX, ROOT


def generate(source, output, as_of):
    active = {}
    with source.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            start = date.fromisoformat(row["start_date"].strip())
            end = date.fromisoformat(row["end_date"].strip() or "9999-12-31")
            if start <= as_of <= end:
                deal = row["deal_id"].strip()
                if not deal:
                    raise ValueError("Active schedule without a deal_id")
                active[deal] = row["merchant_id"].strip()
    with output.open("w", encoding="utf-8", newline="") as stream:
        stream.write(f"{DATE_PREFIX}{as_of.isoformat()}\n")
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(COLUMNS)
        for deal, merchant in sorted(active.items()):
            writer.writerow([deal, merchant, "auto_replenish", "auto_replenish_schedules.csv", as_of])
    return len(active)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT.parent / "analize/data/auto_replenish_schedules.csv")
    parser.add_argument("--output", type=Path, default=ROOT / "input/suppressions.csv")
    parser.add_argument("--as-of", type=date.fromisoformat, default=date(2026, 11, 10))
    args = parser.parse_args()
    count = generate(args.source, args.output, args.as_of)
    print(f"{count} active deals on {args.as_of} -> {args.output}")


if __name__ == "__main__":
    main()
