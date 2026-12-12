# Routing review for Hana

Run from the repository root with Python 3.10+.

```powershell
python -m routing.plan routing/input/todays_soldouts.csv
python -m unittest tests.test_routing -v
python -m routing.generate_suppressions --as-of 2026-11-10
```

The last command rebuilds the checked-in CSV from the ignored schedule pack. It uses inclusive start and end dates, allows open ends and emits one sorted row per active deal. Refresh it for the actual run date before enabling in a reviewed environment.

- `plan.py` applies DNC and manual deal exclusions first, including callbacks. When enabled it also excludes matching scheduled deals from both lists, except promised callbacks. Failed-attempt pauses, callback order, ranking and the 210-minute budget stay unchanged.
- `suppressions.py` trims IDs and accepts a UTF-8 BOM. Each record occupies one line. Missing files, invalid headers, bad rows and merchant-only entries warn and leave the affected deals eligible. Merchant IDs are for audit only.
- `config/routing.json` defaults off. JSON precedence is defaults, routing and priors files, then `config/env_overrides.json`. Nested keys merge, manual IDs accumulate and restock probabilities must satisfy `called > left_alone`. The process variable `SUPPRESS_SOLDOUT_TASKS` wins for the CLI. Set it to `false` or `0` and rerun for rollback. The planner never reads the Desk switch or local secrets.
- The 36-row fixture yields 17 today and 16 carried off, 17 and 10 on. T-0010 remains a callback. T-0031, T-0029 and T-0026 release 36 scheduled minutes, filled by T-0020, T-0022 and T-0018. T-0027, T-0028 and T-0036 also leave carry-over. T-0011 was already paused.

The golden test checks stdout against a tracked legacy capture and, when available, directly against the original planner in the ignored pack. It flips the flag on and off and checks identical bytes again. This is a review copy. No deployment or switch change has been made.
