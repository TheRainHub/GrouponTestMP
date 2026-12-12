"""Build the morning task list for one rep."""
import csv
import json
import os
import sys
from datetime import date
from pathlib import Path

if __package__:
    from .suppressions import load_suppressions
else:  # Preserve the legacy "python routing/plan.py <csv>" invocation.
    from suppressions import load_suppressions

ROOT = Path(__file__).resolve().parent

# Used when a key is missing from config/routing.json.
DEFAULTS = {
    "suppressed_deal_ids": [],
    "suppress_soldout_tasks": False,
    "suppression_file": "input/suppressions.csv",
}


def load_overrides():
    return json.loads((ROOT / "config" / "env_overrides.json").read_text())


def merge(base, overrides):
    result = dict(base)
    for key, value in overrides.items():
        if key == "suppressed_deal_ids":
            if not isinstance(value, list) or not all(isinstance(s, str) and s.strip() for s in value):
                raise ValueError("suppressed_deal_ids must be a list of non-empty strings")
            value = list(dict.fromkeys([*result.get(key, []), *(s.strip() for s in value)]))
        elif isinstance(result.get(key), dict):
            if not isinstance(value, dict):
                raise ValueError(f"{key} must be an object")
            value = merge(result[key], value)
        result[key] = value
    return result


def load_config(overrides=None):
    config = merge(DEFAULTS, json.loads((ROOT / "config" / "routing.json").read_text()))
    config = merge(config, load_overrides().get("routing", {}))
    switch = os.getenv("SUPPRESS_SOLDOUT_TASKS")
    if switch is not None:
        values = {"true": True, "1": True, "false": False, "0": False}
        if switch.strip().lower() not in values:
            raise ValueError("SUPPRESS_SOLDOUT_TASKS must be true, false, 1 or 0")
        config["suppress_soldout_tasks"] = values[switch.strip().lower()]
    config = merge(config, overrides or {})
    if not isinstance(config["suppress_soldout_tasks"], bool):
        raise ValueError("suppress_soldout_tasks must be a boolean")
    return config


def load_priors(overrides=None):
    priors = json.loads((ROOT / "priors.json").read_text())
    priors = merge(merge(priors, load_overrides().get("priors", {})), overrides or {})
    p = priors["restock"]
    if not (all(type(p[k]) in (int, float) for k in ("called", "left_alone"))
            and 0 <= p["left_alone"] < p["called"] <= 1):
        raise ValueError("restock probabilities must satisfy 1 >= called > left_alone >= 0")
    return priors


def load_rows(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def expected_gp(row, priors):
    p = priors["restock"]
    return (p["called"] - p["left_alone"]) * float(row["value_30d_gbp"])


def is_active(row, config, scheduled=()):
    deal = row["deal_id"].strip()
    if row["do_not_contact"] == "1" or deal in config["suppressed_deal_ids"]:
        return False
    return row["callback_promised"] == "1" or deal not in scheduled


def _batch_date(rows):
    dates = []
    for row in rows:
        for field in ("task_date", "sold_out_date"):
            value = row.get(field)
            if value:
                try:
                    dates.append(date.fromisoformat(value.strip()))
                except ValueError:
                    continue
    return max(dates) if dates else date.today()


def build_plan(rows, priors=None, config=None, *, as_of=None):
    """Return (today's list, carried over). Each item is a dict with task and rank details."""
    priors = load_priors(priors)
    config = load_config(config)
    scheduled = set()
    if config["suppress_soldout_tasks"]:
        if as_of is None:
            rows = list(rows)
            as_of = _batch_date(rows)
        deals = load_suppressions(ROOT / config["suppression_file"], as_of=as_of)
        scheduled = {r["deal_id"] for r in deals}
    active = [r for r in rows if is_active(r, config, scheduled)]
    promised = [r for r in active if r["callback_promised"] == "1"]
    rest = [r for r in active
            if r["callback_promised"] != "1" and int(r["failed_attempts"]) < config["max_failed_attempts"]]
    rest.sort(key=lambda r: expected_gp(r, priors), reverse=True)

    today, carried, minutes = [], [], 0
    for r in promised + rest:
        item = {
            "task_id": r["task_id"], "merchant_id": r["merchant_id"], "merchant_name": r["merchant_name"],
            "deal_id": r["deal_id"], "reason": "callback" if r in promised else "restock",
            "expected_gp": round(expected_gp(r, priors), 2),
        }
        if minutes + config["minutes_per_task"] <= config["minutes_per_day"]:
            today.append(item)
            minutes += config["minutes_per_task"]
        else:
            carried.append(item)
    return today, carried


if __name__ == "__main__":
    today, carried = build_plan(load_rows(sys.argv[1]))
    for item in today:
        print(item["task_id"], item["merchant_name"], item["reason"], item["expected_gp"])
    print(f"carried over: {len(carried)}")
