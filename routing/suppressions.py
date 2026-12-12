"""Read the deal-level list once per enabled run. Never infer merchant-wide blocks."""
import csv
import logging
from pathlib import Path

ROOT = Path(__file__).resolve().parent
COLUMNS = ["deal_id", "merchant_id", "reason", "source", "added_on"]
log = logging.getLogger(__name__)


def load_suppressions(path=None):
    path = Path(path) if path else ROOT / "input/suppressions.csv"
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
        header = [s.strip() for s in next(csv.reader(lines[:1], strict=True), [])]
    except (OSError, UnicodeError, csv.Error) as exc:
        log.warning("Cannot read %s (%s), ignoring file", path.name, type(exc).__name__)
        return []
    if not {"deal_id", "merchant_id"} <= set(header) or len(set(header)) != len(header):
        log.warning("Invalid headers in %s, ignoring file", path.name)
        return []

    rows = []
    # One physical line per suppression so a stray quote cannot consume the next deal.
    for number, line in enumerate(lines[1:], 2):
        try:
            values = next(csv.reader([line], strict=True))
            row = dict(zip(header, (v.strip() for v in values), strict=True))
            if not row["deal_id"]:
                raise ValueError("missing deal_id")
        except (csv.Error, ValueError):
            log.warning("Skipping malformed deal in %s line %d", path.name, number)
            continue
        rows.append(row)
    return rows
