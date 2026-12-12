# routing

Builds each rep's morning task list from yesterday's sold-outs. Owned by Merchant Ops (Hana day to day). Runs overnight; lists are ready by about 07:00.

> **Current behaviour.** Scheduled-deal suppression is wired into `routing/plan.py` and defaults to off. The original 2.15.0 notes below describe the earlier, empty file and unwired switch. See [Current sold-out suppression](#current-sold-out-suppression) for the active rules and commands from the repository root.

```
python3 -m routing.plan input/todays_soldouts.csv
python3 -m unittest discover -s tests     # or: python3 -m pytest
```

## What it does

1. Takes the sold-outs for one rep (`input/todays_soldouts.csv` is yesterday's file for one rep).
2. Creates one restock task per sold-out. It works from that file only. It has no view of anything else that may be happening to the deal.
3. Drops do-not-contact merchants and anything in `suppressed_deal_ids`. Pauses merchants after too many failed attempts.
4. Promised callbacks go first, whatever they are worth. Someone told the merchant we would ring.
5. The rest are ranked by expected GP: `(called - left_alone) x value_30d_gbp`, using the restock priors.
6. Fills the rep's day. Whatever doesn't fit carries over to tomorrow and shows as overdue.

## Config

| File | What's in it |
|---|---|
| `config/routing.json` | Minutes per day, minutes per task, pause threshold, `suppressed_deal_ids`, `suppress_soldout_tasks`, `suppression_file` |
| `priors.json` | Restock priors used for ranking; also the priors for other task types |
| `config/env_overrides.json` | Environment values. Loaded last, on top of the above, and takes precedence (`priors` over `priors.json`, `routing` over `config/routing.json`) |
| `input/suppressions.csv` | Sold-out suppression list: `deal_id`, `merchant_id`, `reason`, `source`, `added_on`. Ships empty |

Notes for anyone changing things:

- All values are read at start of run. There is no hot reload.
- `suppressed_deal_ids` is a plain list of deal ids. A suppressed deal gets no task. Ops use it for deals in dispute or under a manual arrangement.
- Value per task comes from the input file; routing does not compute it.
- The input file's column order matters to the importer, so add columns at the end.

## Sold-out suppression (not wired yet)

Agreed in October so reps stop getting tasks that don't need them. Only the plumbing exists:

- `suppress_soldout_tasks` in `config/routing.json`. Default `false`. This is the one switch.
- `input/suppressions.csv`, read by `routing/suppressions.py` (`load_suppressions()`). A row needs a `deal_id`, or a `merchant_id` for the whole merchant.
- `plan.py` doesn't use either yet. With the switch off, output must stay exactly as it is today.

Whoever picks it up: decide what goes in the file and why, wire it into `plan.py` behind the switch, add tests, and remember `env_overrides.json` wins over `routing.json`. Rolling back means switching it off, nothing else.

## Ops

- Changes go to Wednesday change review, then Merchant Ops deploys. Config changes count as changes.
- Peak change freeze: nothing touches routing or its config until 7 January.
- Version: 2.15.0 (2.15.0 added the suppression switch and file, unused)

## Current sold-out suppression

`suppress_soldout_tasks` defaults to `false`. With the switch off, the planner skips the CSV and produces the original output byte for byte. With it on, `routing/plan.py` reads `routing/input/suppressions.csv` once per run and removes matching deals from both today's list and carry-over.

Do-not-contact and manual `suppressed_deal_ids` exclusions always apply. A promised callback (`callback_promised == "1"`) bypasses only the scheduled-deal filter. Callback order, failed-attempt pauses, GP ranking and the 210-minute budget stay the same.

### Open items (before enabling `suppress_soldout_tasks`)

`routing/input/suppressions.csv` is a static point-in-time snapshot from `2026-11-10`. The automated nightly refresh is unscheduled. Before setting `suppress_soldout_tasks` to `true`, agree on ownership and timing with Merchant Ops and schedule the refresh to finish before the planner runs.

### Configuration and rollback

The planner and suppression reader share one root for `config/`, `priors.json` and `input/`. In this checkout it is the directory containing `plan.py`. In the production layout shown in `analize/routing/`, it is the parent of the Python package.

The planner applies settings in this order, with later values taking precedence.

1. Start with the planner defaults.
2. Load `config/routing.json` and `priors.json` from that root.
3. Merge `config/env_overrides.json` by nested key. It currently overrides only `priors.restock` (`called` 0.46, `left_alone` 0.43) and contains no `suppressed_deal_ids`. Manual deal IDs accumulate across files.
4. For CLI runs, the process environment variable `SUPPRESS_SOLDOUT_TASKS` overrides the JSON switch. Use `true` or `1` to enable it. To roll back, set it to `false` or `0` and rerun the planner.

**Even with suppression off by default (`suppress_soldout_tasks = false`)**, the planner deep-merges `config/env_overrides.json` by nested key. Overriding only `priors.restock.called` preserves `priors.restock.left_alone` from `priors.json`.

`load_priors()` and `build_plan()` both raise `ValueError` immediately if either restock probability is nonnumeric or outside [0, 1], or if `called <= left_alone`. Turning suppression off does not bypass this check.

### Suppression file

The checked-in CSV contains 1,536 distinct deals with active `auto_replenish` schedules on 2026-11-10. Run `routing/generate_suppressions.py` as a module from the repository root to reproduce it from `analize/data/auto_replenish_schedules.csv`.

```powershell
python -m routing.generate_suppressions --as-of 2026-11-10
```

The generator includes both schedule boundary dates, accepts open-ended schedules and writes one row per deal in ID order. Refresh the snapshot for the intended run date before enabling suppression.

The reader accepts a UTF-8 BOM and trims whitespace from headers and values. It logs a warning and skips each malformed or merchant-only row. Only `deal_id` can suppress a task. A missing or unreadable file or invalid header produces a warning and leaves the scheduled-deal filter empty.

### Check the 36-row fixture

Run from the repository root with Python 3.10 or later.

```powershell
python -m routing.plan routing/input/todays_soldouts.csv
python -m unittest tests.test_routing -v
```

| Switch | Today | Carried over |
|---|---:|---:|
| Off (default) | 17 | 16 |
| On | 17 | 10 |

Removing T-0031, T-0029 and T-0026 frees **36 minutes** today (3 × 12 minutes). T-0020, T-0022 and T-0018 move up from carry-over to fill those slots. Three more scheduled tasks leave carry-over directly. T-0010 stays on the list as a promised callback. The rollback test checks that switching off again restores the original CLI output byte for byte.
