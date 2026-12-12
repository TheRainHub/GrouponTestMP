# Groupon UK sold-out detector & rep desk

**Use the desk for review. Keep production routing unchanged.** The 10 November 2026 Sandbox snapshot has 18 sold-outs. Two clear the call threshold, five have active top-ups, one has an opt-out and ten fall below £2 expected net. Fig Grill Bradford needs a capacity check before any increase. These are estimates for prioritisation.

## Audit of the £340k memo

- **Wrong population.** Multiplying £11.08 by all 30,534 sold-outs counts 8,628 already called. Reps selected bigger accounts and deals even within bands. The observed called-weighted gap is a poor proxy for the effect on called merchants (ATT) and cannot establish the effect on uncalled merchants (ATU).
- **Logging and automation.** In February 2026, 1,430 Deal Alert emails were logged as calls under R16. Of 16,231 left-alone tasks, 13,665 (84.2%) had an active schedule or a Deal Alert from day −1 through +7. Active schedules alone cover 4,081 (25.1%). An alert does not prove a restock.
- **Mechanism.** Only Band A shows convincing evidence of larger caps after calls. A cap increase could unlock GP. Calls without a change averaged £9.12 versus £18.04 left alone. Calling can also add cost when customers cannot book.
- **Realistic planning ceiling of about £81k/year.** After cleaning, excluding DNC and active schedules and charging days 31–90 refunds, 11,951 left-alone tasks × observed connection yield × £10.56 unworked-weighted gap gives £80,988 before rep time and residual selection. 43.2% of observed refund pounds through day 180 arrive after day 30. A causal estimate needs a holdout.

See the [memo reconstruction](analysis/eda_report.md) and [routing audit and evidence](analysis/routing_and_deepdive.md).

## Quickstart

Python 3.10+ and the standard library suffice for the desk, detector, routing and experiment. Run from the repository root. The tracked snapshots work without credentials or raw exports.

```powershell
python -m unittest discover -s tests -v
py -3.12 -m pytest -q  # optional second runner
python -m src.detector --input data/today_and_eval_bundle.json --output out/decisions.json --offline
python -m eval.run_eval
python -m scripts.holdout_readout --simulate-demo
python -m routing.plan routing/input/todays_soldouts.csv
python -m app
```

Open the [rep desk](http://127.0.0.1:8000). To keep even manual outcomes local, start with `python -m app --offline`. Select a rep and tap **Log Outcome** or **Override / Log** for a skipped deal. Choose an outcome, add an optional note and tap **Save Outcome**. Use **Edit** to correct a saved outcome. Keep personal information out of notes.

## Renee Walsh’s field review

- **Persistent opt-outs** — Keep Tasha at Bright Skin & Spa (`M10001`) and Fern Hair & Beauty (`M10766`) off the weekly call list. A new sell-out does not reopen either request.
- **Warm follow-ups** — Call Saffron Beauty Rooms Leeds (`M12909`) to check current interest. At The Aster Nail Studio (`M10444`), ask Sophie what she decided about the top-up. The 8 December 2025 rep note (`N-008570`) reads “Sophie will have a think over the weekend”. Neither merchant opted out.

**Today** shows 18 sold-out deals ranked on the server. [Full Book](http://127.0.0.1:8000/?scope=book) shows all 26 merchants once each and applies the [reviewed follow-ups and opt-outs](eval/ground_truth.json). Select Renee Walsh to see both warm follow-ups and both opt-outs. Aster moves from **No Call Needed** in Today to **Needs Action** in Full Book. Outcomes are shared across views. Automatic routing stays unchanged.

## Architecture and safeguards

- **`src/`** cleans text, filters auto-replies, checks quotes against source records and combines LLM evidence with safety rules. `money.py` applies DNC, auto, fulfilment, capacity and call rules. Estimated net equals incremental GP less rep time and expected late refunds. The model never sets the money values.
- **`data/`** includes both result sets. The single live run covered 26 merchants (18 today plus ten benchmarks with two overlaps). M10168 had no records within 365 days. The other 25 requests used 96,510 input and 6,693 output tokens. Sandbox spend rose from $0 to $0.26 of $20. Reuse the results.
- **`eval/`** scores 11 active signals per benchmark merchant. Precision and recall pool positive labels. Agreement counts all 110 binary decisions, including true negatives. LLM plus safety rules scored 86.4% precision, 82.6% recall and 93.6% agreement. Offline rules scored 88.2%, 65.2% and 90.9%. Both missed opt-outs for M10766 and M12414. Check direct instructions before outreach. The ten selected accounts have no active numeric cap or broken-link positives. Offline fixtures exercise those paths.
- **`app/`** binds to loopback, reads the saved LLM snapshot with automatic rules fallback and re-scores today's deals. Quotes marked as context or historical are background only. Requests over 45 days old never authorise fulfilment. Only human outcome submissions can trigger a Sandbox mark. The server appends to ignored `out/local_marks.jsonl` first, then uses local credentials if configured. Failed sync stays local with no automatic replay.
- **`routing/`** ships with `suppress_soldout_tasks=false`. Manual exclusions and DNC always apply. [Hana’s review notes](routing/README.md) cover the 1,536-deal CSV, byte comparison, callback exemption and rollback. No Desk switch writes.
- **`scripts/`** plans, assigns and reads out the experiment offline. The demo is simulated. The launch guard covers 16 November through 7 January inclusive. `--allow-freeze` is a planning override only. Maturity below 30 days is rejected.

## Pre-freeze review and post-freeze holdout

Prepare a shadow comparison for Hana, then a one-page change request for Greg with exceptions, rollback and monitoring. The freeze is already in force. Keep routing and its configuration unchanged through **7 January 2027**. Target Wednesday review on **13 January** and a Friday go/no-go gate on **15 January**. Refresh schedules and verify that every eligible deal inherits the merchant assignment before launch. The shipped CSV covers automation only.

Randomise merchants within band × category on **18 January 2027**. Assign 80% to usual routing and 20% to no routine restock tasks. Exclude DNC and pre-existing scheduled deals before assignment, honour callbacks in both arms and retain crossovers in intention-to-treat. Enrol for 22 weeks through the 21 June boundary. Allow 60 days for maturity and seven days for data lag. Read out **27 August 2027** using net GP per eligible task and merchant-cluster intervals. The £3.27/task detectable effect leaves smaller gains uncertain.

## Cut list

- Defer automatic outreach, cap changes and live routing until the review and experiment resolve safety and value.
- Defer merchant-wide suppression to an audited assignment-to-deal join. Blank deal IDs cannot silently suppress entire books.
- Defer a hosted service, automatic mark retries and daily inference. The snapshot keeps review reproducible, avoids duplicate writes and limits spend.
