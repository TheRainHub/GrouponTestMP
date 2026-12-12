"""Read the deal-level list once per enabled run. Never infer merchant-wide blocks."""
import csv
import logging
from datetime import date
from pathlib import Path

# Production keeps config/, priors.json and input/ one level above the package.
PACKAGE_DIR = Path(__file__).resolve().parent
ROOT = PACKAGE_DIR if (PACKAGE_DIR / "config/routing.json").is_file() else PACKAGE_DIR.parent
COLUMNS = ["deal_id", "merchant_id", "reason", "source", "added_on"]
DATE_PREFIX = "# generated_as_of="
log = logging.getLogger(__name__)


def load_suppressions(path=None, *, as_of=None):
    """Require a dated snapshot and check its freshness when a batch date is provided."""
    path = Path(path) if path else ROOT / "input/suppressions.csv"
    if isinstance(as_of, str):
        as_of = date.fromisoformat(as_of)
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
        if not lines or not lines[0].startswith(DATE_PREFIX):
            log.warning("%s is missing generated_as_of header, failing open", path.name)
            return []
        stamp = lines[0].removeprefix(DATE_PREFIX).strip()
        try:
            generated_as_of = date.fromisoformat(stamp)
        except ValueError:
            log.warning("Invalid generated_as_of in %s, failing open", path.name)
            return []
        if as_of is not None and (as_of - generated_as_of).days > 1:
            log.warning("%s is stale (generated_as_of=%s, batch_date=%s), failing open",
                        path.name, generated_as_of, as_of)
            return []
        header = [s.strip() for s in next(csv.reader(lines[1:2], strict=True), [])]
    except (OSError, UnicodeError, csv.Error) as exc:
        log.warning("Cannot read %s (%s), failing open", path.name, type(exc).__name__)
        return []
    if not {"deal_id", "merchant_id"} <= set(header) or len(set(header)) != len(header):
        log.warning("Invalid headers in %s, ignoring file", path.name)
        return []

    rows = []
    # One physical line per suppression so a stray quote cannot consume the next deal.
    for number, line in enumerate(lines[2:], 3):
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
