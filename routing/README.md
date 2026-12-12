# routing — Routing Review for Hana (v2.15.0)

Builds each rep's morning task list from yesterday's sold-outs. Owned by Merchant Ops (Hana day to day). Runs overnight; lists are ready by about 07:00.
Run from the repository root with Python 3.10+:

```powershell
python -m routing.plan routing/input/todays_soldouts.csv
python -m unittest tests.test_routing -v
python -m routing.generate_suppressions --as-of 2026-11-10