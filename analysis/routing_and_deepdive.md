# Routing audit, three micro-mysteries, Sandbox API read-out

Run locally on 2026-12-12 in `D:\GrouponTestMP`. Nothing is committed. Only GET requests went to the Sandbox API (each was audited at the `http.client` layer, see §3). Data pack: `analize/data` (11 CSVs).

Reproduce:

```powershell
cd analize/routing; py -3.12 -m pytest -p no:cacheprovider -v; cd ../..
```
```powershell
.venv/Scripts/python.exe -I analysis/deepdive.py --data analize/data
```
```powershell
.venv/Scripts/python.exe -I analysis/inspect_api.py --data-pack analize/data --dry-run
```
```powershell
.venv/Scripts/python.exe -I analysis/inspect_api.py --data-pack analize/data
```

## TL;DR

1. **The routing tests pass (11/11), but that says little.** The suppression test passes by default because none of the 3 suppressed deal ids appear in the fixture. The priors test passes on a 3-point margin. The plan and config tests read the repo's *prod* `env_overrides.json`.
2. **The "temporary" prod priors override (2026-03) cannot change the ranking.** For any positive uplift, the restock order is simply `value_30d_gbp` descending. The override only shrinks the displayed expected GP 7× (T-0034: £112.33 → £16.05). If an override ever sets `called < left_alone`, the ranking silently inverts.
3. **Routing can't see auto-replenish schedules or what merchants have told us.** 8 of today's 36 input tasks are on an active auto-replenish schedule, 4 of them inside the 17 slots. T-0005 (slot 5, £257.67) is a merchant who replied "already on auto top-up, don't raise, stop". T-0007 (a promised callback, slot 2) said "don't call".
4. **Mystery A:** the Feb-2026 spike is **1,430 Deal Alert emails written into the CRM as `type=call`** under owner R16, each lasting 0–4 s. Without them, February looks like January: 1,227 calls, median 450 s.
5. **Mystery B:** the 2× is mostly *who* gets called, not what the call does. Size-band mix and within-band selection of bigger deals and merchants explain about a third of the £19.30 gap. A cap-raise effect a call could plausibly cause shows up **only in band A**. "Called" is really two populations: "cap raised" calls (£78.64, 100% restock) and "no change" calls (£9.12, 32% restock), and the second group does *worse* than Left alone (£18.04).
6. **Mystery C:** 267 replies (241 merchants) ask for a specific new cap. 72 report a broken link or login, and 16 are both. 52 merchants said "don't call", and **none of them is flagged `do_not_contact`**. 160 merchants say they're already on auto top-up, and 131 of those really do have an open schedule.
7. **API:** the team clock reads **2026-11-10 10:10 (world day d1)**. LLM budget is **$20, $0 spent**. The `/routing/switch` is **off and has never been set**, and there are **no marks**. `/soldouts/today` has **18 sold-outs** (one page). **5** are on active auto-replenish, **0** are DNC, and **0** have a high refund rate (max 8.0% of merchant GP).

---

## 1. `analize/routing/` audit

### 1.1 Test suite: passes

| runner | interpreter | result |
|---|---|---|
| `pytest -p no:cacheprovider -v` (pytest 8.4.1) | system Python 3.12.6 (the project `.venv` 3.13.5 has no pytest; I installed nothing) | **11 passed in 0.05 s** |
| `python -m unittest discover -s tests -v` | `.venv` Python 3.13.5 | **Ran 11, OK** |

What the tests do **not** prove:

- `test_suppressed_deals_get_no_task` (`tests/test_plan.py:33`) passes by default: `D12006-1`, `D12863-5` and `D12942-1` are not in `input/todays_soldouts.csv`.
- `test_restock_priors_present` (`tests/test_plan.py:42`) checks the *merged* priors (0.46 > 0.43). It's the only thing that would catch an inverted ranking, and it has a 3-point margin.
- `test_suppress_switch_is_off_by_default` (`tests/test_config.py:10`) checks the merged config, i.e. the prod values in `env_overrides.json`, not `DEFAULTS`.
- `ROWS` is loaded at import time from the one 36-row fixture (`tests/test_plan.py:6`). There is no golden-output test, even though the README says "with the switch off, output must stay exactly as it is today".
- Nothing covers carry-over contents, paused merchants, malformed CSV, BOM/encoding, override merge semantics or type errors.

### 1.2 How it works

**Config** (`routing/plan.py:21-25`): `DEFAULTS` → `config/routing.json` → `env_overrides.json["routing"]`, each step a shallow `dict.update`. `DEFAULTS` only covers the three suppression keys (`plan.py:10-14`).
**Priors** (`plan.py:28-31`): `priors.json` → `env_overrides.json["priors"]`, shallow per top-level key, so an override of `restock` replaces the whole `restock` dict.

The effective values today:

| key | value | from |
|---|---|---|
| minutes_per_day / minutes_per_task | 210 / 12 → **17 tasks/day** (204 min) | routing.json |
| max_failed_attempts | 3 | routing.json |
| suppressed_deal_ids | D12006-1, D12863-5, D12942-1 | routing.json |
| suppress_soldout_tasks | false | routing.json (env has no `routing` block) |
| priors.restock | **called 0.46 / left_alone 0.43** (uplift 0.03) | env_overrides.json overrides priors.json's 0.62 / 0.41 (uplift 0.21) |
| priors.account_review | 0.14 / 0.09 | priors.json, never used by plan.py |

**Routing decision** (`build_plan`, `plan.py:52-74`):

1. `is_active` (`plan.py:44-49`) drops a row if `do_not_contact == "1"` or its `deal_id` is in `suppressed_deal_ids`.
2. **Promised callbacks** (`callback_promised == "1"`) go first, in file order. They skip both the failed-attempts pause and the ranking.
3. The **rest** keep only rows with `int(failed_attempts) < 3`, then sort by `expected_gp = (called − left_alone) × value_30d_gbp` descending (Python's sort is stable).
4. Tasks fill 12-minute slots until 210 minutes are used. The remainder goes to `carried`, which is only returned and printed as a count.

**Suppressions** (`routing/suppressions.py`): `load_suppressions(path=None)` reads `input/suppressions.csv` (header only, as shipped). It needs `deal_id` and `merchant_id` columns, and each row needs one of the two. A missing file returns `[]`. `plan.py` never calls it, and nothing reads `suppress_soldout_tasks` yet.

**Today's run** (`python -m routing.plan input/todays_soldouts.csv`):

- **17 on today's list:** callbacks T-0004, T-0007, T-0010, then 14 restocks led by T-0034 (£534.92 value).
- **16 carried over.**
- **3 silently dropped:** T-0006 (DNC), and T-0011 and T-0035 (3 failed attempts; T-0035 is band A with £135.10 value).

### 1.3 Traps and landmines

**Config and overrides**

| # | trap | where | consequence |
|---|---|---|---|
| 1 | **The priors override can't change the ranking.** expected_gp is one constant times `value_30d_gbp`, so any positive uplift gives the same order. I checked: priors.json and the override give identical lists. | `plan.py:39-41,60` | The "temporary, set 2026-03 while the ranking was noisy" override has only shrunk the reported £ 7×. Whatever was "noisy" can't have been the ranking. It has stayed in place for 9 months. |
| 2 | **An uplift of zero or less silently breaks the ranking.** At `called < left_alone` the order inverts (D-band T-0015 at £22.19 moves to slot 4). At equality it falls back to file order. | `plan.py:60` | One mistyped override changes every rep's day. The only guard is the 3-point test margin. |
| 3 | **The merge is shallow.** An env `routing.suppressed_deal_ids` *replaces* Ops' list instead of adding to it. An env `priors.restock` with only `called` → `KeyError: 'left_alone'`. | `plan.py:24,30` | The dispute and manual-arrangement deals would get tasks again, or the overnight run would crash before 07:00. |
| 4 | **The switch is defined in up to five places:** `DEFAULTS`, `routing.json`, `env_overrides.routing` (wins, currently absent), the `.env` var `SUPPRESS_SOLDOUT_TASKS` (plan.py never reads it), and the Desk `PUT /routing/switch` (off, never set). | `plan.py:10-25`, `.env.example` | "Rolling back means switching it off" only works if you switch it off in the place that actually won. Setting `routing.json` does nothing if env sets the key. |
| 5 | **No type checks.** `"suppress_soldout_tasks": "false"` (a string) is truthy. `"minutes_per_day": "210"` → `TypeError` at `plan.py:69`. | `plan.py:21-25` | Config typos either flip behaviour or crash the run. |
| 6 | **Missing files fail inconsistently.** A missing `env_overrides.json` or `routing.json`, or a missing `minutes_*`/`max_failed_attempts` key, crashes the run with `FileNotFoundError`/`KeyError`. A missing `suppressions.csv` silently suppresses nothing. | `plan.py:17-25`, `suppressions.py:20-21` | Suppression fails open, silently. |
| 7 | **`priors or load_priors()` / `config or load_config()`:** passing `{}` silently reloads from disk. | `plan.py:54-55` | Tests can't inject an empty or minimal config, so they always run on whatever is in the repo. |

**Planning logic**

| # | trap | where | consequence |
|---|---|---|---|
| 8 | **DNC and callback flags are exact-string `"1"` checks.** `"1.0"`, `" 1"`, `"TRUE"`, `"true"` and `"yes"` all count as *contactable* (I checked each). | `plan.py:45,57` | The most sensitive guard fails open on any exporter change. |
| 9 | **DNC comes only from the input row.** The merchant record and merchant replies are never consulted. | `plan.py:45` | 52 merchants replied "don't call / don't ring", and 0 of them are flagged DNC (§2C). T-0007 is one of them and sits in slot 2 as a *promised callback*. |
| 10 | **Callbacks have no cap and no ranking.** They skip the pause, ignore value, keep file order, and more than 17 would fill the day. | `plan.py:57,63` | T-0010 is a callback on a deal with an active monthly auto-replenish. |
| 11 | **"Paused" tasks are deleted.** Rows with 3+ failed attempts end up in neither `today` nor `carried`, and nothing is logged. | `plan.py:58-59` | Nobody can resume or audit them (T-0011, T-0035). The README says "pauses". |
| 12 | **`value_30d_gbp` is merchant-level but repeated on every deal.** All 4 multi-deal merchants have identical values across their deals. | input file | Merchants get double weight and two calls on the same day. Fern Beauty Rooms (T-0008, T-0033) and Fern Hair & Beauty (T-0009, T-0017) take **4 of the 14 restock slots**. |
| 13 | **Suppression is deal-level only.** `D12863-5` is suppressed, but sibling `D12863-1` (T-0013, same merchant) still gets a task. | `plan.py:47` | A merchant in dispute still gets a sales call about another deal. |
| 14 | **The input isn't only yesterday's sold-outs.** The fixture's `sold_out_date` runs from 2026-10-05 to 2026-10-27, with no recency weighting. | input file | A 3-week-old sold-out ranks the same as yesterday's. |
| 15 | **Carry-over isn't stored anywhere.** `carried` is only counted. "Shows as overdue" depends on tomorrow's input file re-including those tasks. | `plan.py:72-81` | There's no de-duplication when a carried task's deal sells out again. |
| 16 | **Routing can't see automation.** 8 of 36 tasks have an active auto-replenish schedule at sold-out: T-0010 (slot 3), T-0031, T-0029, T-0026 (slots 10–12), plus T-0011, T-0027, T-0028, T-0036. | design (README §2) | Auto-replenished deals restock 95–100% with or without a call (eda_report §3.1). Today that wastes about 48 of 204 rep-minutes. |
| 17 | **`int()` and `float()` with no guard.** A blank `failed_attempts` or `value_30d_gbp` raises `ValueError`. | `plan.py:41,59` | One bad row stops lists for everyone. |
| 18 | **CSV is opened with no `encoding`.** On Windows the locale is cp1252. A UTF-8 BOM (Excel save) turns the first header into `ï»¿task_id`/`\ufeffdeal_id` → `KeyError 'task_id'` in plan, or "missing column deal_id" in suppressions. | `plan.py:35`, `suppressions.py:22` | Any Ops hand-edit in Excel can crash the run on any OS. Non-ASCII names come out garbled on Windows. |

**`suppressions.py` (for whoever wires it)**

| # | trap | where |
|---|---|---|
| 19 | **The default path ignores `config["suppression_file"]`.** Passing the configured *relative* path resolves against the current directory, not `ROOT`. A cron started elsewhere then sees "file missing" → nothing suppressed, silently. | `suppressions.py:19-21` |
| 20 | **One row with no id raises `ValueError`** and the whole overnight run fails for all reps. A truly empty (0-byte) file also raises, because `fieldnames` is `None`. Only a header-only file is fine. | `suppressions.py:24-30` |
| 21 | **No normalisation.** `" "` passes the id guard, `"D123 "` never matches, duplicates aren't removed, and ids aren't checked against anything. | `suppressions.py:29` |
| 22 | **A row with both `deal_id` and `merchant_id` has no defined meaning** (this deal only, or the whole merchant?). | docstring |
| 23 | **Suppressions never expire.** `added_on` is never parsed, `reason`/`source` are optional, and `COLUMNS` is defined but unused. | `suppressions.py:10` |
| 24 | **There are two suppression lists with different semantics.** `suppressed_deal_ids` is deal-level and always on. The CSV is deal- or merchant-level and only applies when the switch is on. Union? Precedence? Does a merchant row also suppress *callbacks*? | README §Config |

**Process**: we are **inside the peak change freeze until 7 January**, and "config changes count as changes". Removing the temporary override, wiring the switch, or flipping it in prod all have to wait for Wednesday change review after the freeze. The Desk API's spec also says Merchant Ops switch changes need Greg's written OK.

### 1.4 Questions for Hana and Greg

1. **(Hana)** The prod `env_overrides.json` (restock 0.46/0.43, "temporary, 2026-03") can't change the restock order: ranking is just `value_30d_gbp` descending for any positive uplift. What was "noisy" in March, and what downstream uses the `expected_gp` number? Is the prod file identical to the repo copy? In particular, does it have a `routing` block? One would silently *replace* `suppressed_deal_ids` or set its own `suppress_soldout_tasks`.
2. **(Hana)** Where does the switch actually live in prod: `routing.json`, `env_overrides.routing`, the `SUPPRESS_SOLDOUT_TASKS` env var (plan.py never reads it), or the Desk `/routing/switch` (off, `updated_by: null`)? When it's on:
   - how should the CSV combine with `suppressed_deal_ids`?
   - does a merchant-wide row also suppress promised callbacks (T-0010 is a callback on an auto-replenished deal)?
   - should one bad row fail the whole 07:00 run, or be skipped and logged?
3. **(Greg)** During the freeze, is there an exception path for a change that ships *off*? That would mean the code is wired, the switch stays false, and a new golden-output test proves today's lists are byte-identical. What written evidence do you need before it's flipped, and who flips it in prod versus the sandbox?
4. **(Hana + Greg)** What goes in the suppression file first, and who keeps it current?
   - **Active auto-replenish deals:** 18.6% of sold-outs; 8/36 tasks today, 5/18 sold-outs on the Desk today.
   - **Merchants who replied "don't call" or "leave it sold out":** 52 and 102 merchants, none DNC-flagged.
   - **The flags themselves:** should DNC come from the merchant record instead of the row flag? Should paused tasks show up instead of vanishing? Is `value_30d_gbp` meant to be merchant-level? It currently doubles the weight of multi-deal merchants, who then get two calls on the same day.

---

## 2. Micro-mysteries (`analysis/deepdive.py`)

The buckets match `eda_report.md` §2.6 "cleaned (step 5)" and reproduce it exactly: 8,141 / 2,675 / 13,823 tasks, restock 59.5% / 56.2% / 57.0%. The rules:

- **Window:** sold-outs from 2025-10-01 to 2026-09-30, gp30 not null.
- **Excluded:** DNC merchants, deals on an active auto-replenish schedule, and CRM-replay duplicate activities.
- **Called:** at least one call of 120 s or more linked by `sold_out_id`.
- **Attempted:** linked calls, none of them 120 s or more.
- **Left alone:** no linked call.

### Mystery A: Feb-2026: calls ×1.82, median duration 447 s → 14 s

| month | activities | calls | median call s (all / excl. 0 s) | 'Deal Alert sent' calls | calls excl. alerts | median s excl. alerts | sold_out_id null % (all / calls) | CRM dup rows |
|---|---|---|---|---|---|---|---|---|
| 2025-12 | 2,273 | 1,563 | 447 / 447 | 0 | 1,563 | 447 | 33.9 / 19.7 | 25 |
| 2026-01 | 1,964 | 1,300 | 475 / 475 | 0 | 1,300 | 475 | 40.7 / 25.6 | 25 |
| **2026-02** | **3,246** | **2,657** | **4 / 14** | **1,430** | **1,227** | **450** | **22.2 / 10.7** | 51 |
| 2026-03 | 2,166 | 1,454 | 462 / 462 | 0 | 1,454 | 462 | 37.6 / 22.8 | 36 |

Feb-2026 calls by subject:

| subject | n | median s | % < 10 s | % owner R16 | sold_out_id null % |
|---|---|---|---|---|---|
| **Deal Alert sent** | **1,430** | **2** | **100** | **100** | **0** |
| Restock call - no change | 359 | 569 | 0 | 5.0 | 0 |
| No answer | 310 | 46 | 6.5 | 5.8 | 0 |
| Restock call - cap raised | 273 | 524 | 0 | 7.7 | 0 |
| New deal discussion | 145 | 776 | 0 | 5.5 | 100 |
| Account review | 140 | 788 | 0 | 7.1 | 100 |

Call durations: Feb has **282 calls at 0 s and 1,172 at 1–10 s**. Jan has 0 and 26, Mar has 0 and 23. Remove the alerts and Feb's buckets line up with Jan and Mar. Emails (404) and notes (185) were normal.

Owners: **R16 (Ravi Chauhan, F&D Midlands) logged 1,505 calls in February versus 70 in January**, and 1,430 of those are the alerts. Every other rep looks normal (R13 99 vs 82, R04 98 vs 94, …).

**Answer.** The 1,430 extra rows are automated Deal Alert emails written into the CRM as phone calls:

- every row is `type=call`, `owner_id=R16`, 0–4 s long;
- they fall on 24 days between 2026-02-04 and 2026-02-27, and the subject never appears outside February;
- **100% match a `deal_alert_sends` row on the same deal_id and date**, and the activity date equals the sold-out date;
- they cover 1,400 sold-outs whose merchants belong to **all 24 reps' books** (R16 owns only 73 of them).

R16 looks like the default owner in an integration or CRM-migration mapping; that is an inference, so confirm it with whoever ran the Q1 migration. The sold_out_id null rate "improved" (40.7% → 22.2%) only because every alert row has one. The real February picture is 1,227 calls with a 450 s median, in line with January's 1,300 and 475 s.

**Why it matters.** Because these rows are under 120 s, they turn tasks into "Attempted":

- **915 of February's sold-outs move from Left alone to Attempted** (Attempted 1,097 → 182 once removed).
- In the cleaned memo set that is 704 tasks, so the EDA's "Attempted 56.2%" is contaminated.
- R16's effort metrics are inflated about 20×.

### Mystery B: Called GP ≈ 2× Left alone while restock rates look equal

With the Feb alert rows removed: Called **£37.34**, Left alone **£18.04** (2.07×), restock 59.5% vs 57.0%. The 704 reclassified tasks only shift Attempted and Left alone. Called is unchanged.

**B1. Within each size band.** `cap` is set *before* the sold-out, so a call can't change it. `new_cap`, Δ cap, new/cap, % raised and GP/restocked are over restocked tasks only (new_cap is null otherwise). Merchant GP and vouchers are for the month before the sold-out. Deal velocity is cap ÷ days since that deal's previous restock (median; available for 57% of tasks).

| band | bucket | n | restock % | GP/task | cap (pre) | merch GP t−1 | merch vouchers t−1 | deal vel/day | new_cap | Δ cap | new/cap | % raised | GP/restocked |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| A | Called | 3,754 | 63.8 | 53.38 | **43.4** | 551 | 84.5 | 1.67 | **53.7** | **+10.5** | **1.22** | **63%** | 83.71 |
| A | Attempted | 699 | 67.2 | 32.83 | 36.7 | 531 | 78.1 | 1.94 | 39.2 | +4.7 | 1.11 | 37% | 48.83 |
| A | Left alone | 4,082 | **76.3** | 30.54 | **33.4** | 507 | 69.9 | 2.50 | **34.3** | **+2.8** | **1.07** | **22%** | 40.04 |
| B | Called | 2,851 | 57.4 | 28.29 | 21.4 | 189 | 28.0 | 0.67 | 25.5 | +5.0 | 1.23 | 70% | 49.34 |
| B | Attempted | 584 | 53.4 | 18.77 | 20.3 | 188 | 27.3 | 0.62 | 22.8 | +3.8 | 1.18 | 59% | 35.13 |
| B | Left alone | 4,011 | 54.8 | 18.73 | 19.8 | 184 | 26.8 | 0.79 | 22.2 | +3.6 | 1.17 | 56% | 34.18 |
| C | Called | 1,168 | 54.0 | 16.98 | 16.3 | 74 | 10.6 | 0.35 | 20.8 | +4.2 | 1.25 | 80% | 31.42 |
| C | Attempted | 408 | 46.6 | 11.21 | 16.3 | 75 | 10.5 | 0.37 | 20.1 | +4.2 | 1.23 | 75% | 24.06 |
| C | Left alone | 3,531 | 48.3 | 12.55 | 15.7 | 75 | 10.5 | 0.36 | 19.5 | +3.8 | 1.24 | 79% | 25.96 |
| D | Called | 368 | 50.5 | 8.40 | 14.3 | 23 | 3.0 | 0.29 | 17.9 | +3.4 | 1.23 | 80% | 16.62 |
| D | Attempted | 280 | 45.0 | 6.98 | 14.5 | 25 | 3.4 | 0.29 | 18.4 | +3.6 | 1.25 | 86% | 15.52 |
| D | Left alone | 2,903 | 43.5 | 6.21 | 14.0 | 25 | 3.2 | 0.26 | 17.4 | +3.5 | 1.25 | 83% | 14.28 |

**B2. Where the within-band ratio comes from.** GP/task = P(restock) × cap × (new_cap ÷ cap) × (GP ÷ new_cap), with the last three over restocked tasks. The table shows Called ÷ Left alone for each factor, with its share of the log ratio in brackets.

| band | GP ratio | restock | cap: selection, set before the call | new/cap: what a call could cause | GP per unit of new cap: deal price/demand |
|---|---|---|---|---|---|
| A | 1.75 | 0.84 (−32%) | 1.38 (**57%**) | 1.14 (**23%**) | 1.33 (51%) |
| B | 1.51 | 1.05 (11%) | 1.10 (24%) | 1.04 (10%) | 1.26 (55%) |
| C | 1.35 | 1.12 (37%) | 1.06 (19%) | 1.01 (2%) | 1.14 (42%) |
| D | 1.35 | 1.16 (50%) | 1.05 (16%) | 0.98 (−5%) | 1.13 (40%) |

**B3. Re-weighting Left alone to match Called's mix.**

| matched on | Called GP | Left alone GP | gap £ | ratio | % of raw gap left |
|---|---|---|---|---|---|
| nothing (raw) | 37.34 | 18.04 | 19.30 | 2.07 | 100% |
| size band | 37.34 | 22.72 | 14.62 | 1.64 | 76% |
| band × cap quintile | 37.34 | 24.15 | 13.18 | 1.55 | 68% |
| band × prior-GP quintile | 37.34 | 23.71 | 13.63 | 1.58 | 71% |
| band × cap q × prior-GP q | 37.34 | 24.51 | 12.83 | 1.52 | 66% |

Band mix: **46% of Called tasks are band A**, against 28% of Left alone. Only 4.5% of Called are band D, against 20% of Left alone.

**B4. "Called" is two populations** (by subject on the connected call):

| subject | n | restock % | % raised (of restocked) | mean Δ cap | cap (pre) | GP | median days call → restock |
|---|---|---|---|---|---|---|---|
| Restock call - cap raised | 3,304 | **100.0** | 98.0 | +11.0 | 32.6 | **£78.64** | 5 |
| Restock call - no change | 4,836 | **31.9** | 4.5 | +0.1 | 29.0 | **£9.12** | 21 |
| (Left alone, for reference) | 14,527 | 57.0 | 51.9 | +3.3 | 21.5 | £18.04 | – |

379 Called tasks (4.7%) restocked *before* their first connected call, so the call can't have caused those.

**Answer: mostly cherry-picking, plus a real-looking cap-raise effect that only shows up in band A.**

1. **Mix.** Reps call band A far more. Matching on band alone removes 24% of the gap (2.07× → 1.64×).
2. **Within-band selection.** Even inside a band, reps call deals that were already bigger before any call:
   - pre-call cap is +30% in A and +8% in B, with C and D roughly flat;
   - those merchants had more GP the month before (+9% in A) and sold more vouchers (+21% in A).

   Matching on band × cap × prior GP removes another 9% (→ 1.52×).
3. **Calls go with bigger cap raises only in band A** (+10.5 vs +2.8 units, ×1.22 vs ×1.07, 63% vs 22% raised), and a little in B (×1.23 vs ×1.17). In C and D there's no difference (×1.25 vs ×1.24; ×1.23 vs ×1.25). This is the only component a call could plausibly cause, and it accounts for about 23% of band A's ratio.
4. **GP per unit of new cap is 13–33% higher for Called in every band.** That's price and demand of the deal, which a call doesn't change, so there's likely more selection on things we can't see.
5. **The "almost equal" restock rates are a mix illusion.** Within band A, Called restock 63.8% against Left alone's **76.3%**. In C and D, Called restock 5.7 and 7.0 points *more*. The 59.5% vs 57.0% headline averages these out.
6. **The whole premium comes from "cap raised" calls.** The subject is logged on the call date (about 3 days after the sold-out), yet it predicts the restock perfectly: 100% for "cap raised" against 32% for "no change". Either the call books the raise, or the label is filled in after the outcome is known. "No change" calls earn half of Left alone (£9.12 vs £18.04). Calling a reluctant merchant isn't free.

Only a randomised hold-out of call-eligible tasks (same band and cap) would settle causality. The observational ceiling is the band-A cap-raise effect, not the 2× gap.

### Mystery C: what's actionable in `deal_alert_replies.csv`

2,840 replies from 1,420 merchants (2025-08-12 → 2026-11-03). 80 replies have mojibake apostrophes (`â€™`), so text is normalised first; otherwise `don't raise` misses them.

**C1. Literal seed keywords** (case-insensitive substring, as requested):

| category | keyword | replies | merchants |
|---|---|---|---|
| (i) cap raise request | raise to / top it up / make it | 11 / 63 / 36 | 11 / 62 / 36 |
| | **any** | **110** | **108** |
| (ii) broken link / login | blank screen / logged me out / link / error | 2 / 2 / 255 / 8 | 2 / 2 / 242 / 8 |
| | **any** | **258** | **244** |
| (iii) opt-out / stop / full | stop / don't raise / can't cope / fully booked | 104 / 8 / 0 / 23 | 99 / 8 / 0 / 21 |
| | **any** | **135** | **126** |

The seed keywords are noisy:

- **`link`** hits 255 replies, but 78 of them are *successes* ("done, clicked the link").
- **`stop`** includes "the phone hasn't stopped ringing".
- **`fully booked`** includes "we're fully booked every night so… take the cap up to 45".
- **`can't cope`** only matches as `cant cope` (no apostrophe).
- **`top it up`** includes "no need to top it up" and "full until April, will top it up after".

**C2. Guarded categories.** These use negation and false-positive guards, and exclude the 146 out-of-office and auto-replies. I spot-checked 12 random distinct replies per category and found no false positives in those samples. This is a keyword triage, not a validated classifier.

| category | replies | % of non-auto | merchants |
|---|---|---|---|
| **(i) explicit cap-raise request with a number** ("raise it to 35", "make it 20", "double it") | **267** | 9.9% | **241** |
| **(ii) broken link / login / error** (timeouts, "asks me to log in, no password", "no permission", 404, "expired") | **72** | 2.7% | **69** |
| (iii-a) stop sending alerts / unsubscribe | 152 | 5.6% | 140 |
| (iii-b) don't raise / at capacity / fully booked (in the negative sense) | 186 | 6.9% | 102 |
| (iii-c) don't call / don't ring | 56 | 2.1% | 52 |
| (extra) asks for a call first (price or deal change, "not yet, call me") | 153 | 5.7% | 139 |
| (extra) already on auto top-up | 172 | 6.4% | 160 |
| (extra) thinks the alert is phishing / spam | 39 | 1.4% | 39 |
| (info) self-served via the link, no problem | 96 | 3.6% | 94 |

Overlaps: **16 replies are a cap request *and* a broken link** ("r u able to make it 25, link keeps timing out"; "can't get the link to open so please just make it 20"). The merchant has already said yes, and only the one-click flow failed. 12 "don't raise yet, call me first" replies were moved from (iii-b) to "asks for a call".

**C3. Checked against the CRM flags:**

| reply category | merchants | flagged `do_not_contact=1` | schedule open on/after 2026-11-01 |
|---|---|---|---|
| don't call | 52 | **0** | 17 |
| stop alerts | 140 | 1 | 29 |
| don't raise / full | 102 | 1 | 11 |
| already on auto top-up | 160 | 3 | **131** |

**What to do with them:**

1. **(i) and the 16 overlaps:** a fulfilment task (set the cap to N), not a sales call.
2. **(ii):** fix the one-click flow. The failures are login for owners without a password, "no permission" for the owner, timeouts, 404 and expired links. The phishing worries (39) point the same way.
3. **(iii-b)/(iii-c):** candidates for the suppression file, or for DNC, with `source=alert_reply` and an expiry date. None of these merchants are DNC today.
4. **"Already on auto top-up":** confirmed by schedules for 82% of those merchants (131 of 160). This is the cleanest suppression rule.
5. **"Asks for a call":** these are the calls actually worth a rep's slot.

`deepdive.py` section D lists which of today's routing tasks carry these flags (§1.3 #9, #16).

---

## 3. Sandbox API: read-only check (`analysis/inspect_api.py`)

`analysis/inspect_api.py` didn't exist (not on disk, not in git history), so I wrote it. It uses only the stdlib (`urllib`).

**How I verified it only makes GETs:**

- **Static scan.** The only network call is `urllib.request.urlopen` inside `_get()`, which builds `Request(method="GET")` with no body and asserts both. No other HTTP verb appears in the file.
- **Path allowlist.** `_get()` only accepts `/me`, `/routing/switch`, `/marks` and `/soldouts/today`, plus `/` and `/openapi.json` with `--discover`. It refuses query strings and anything else; I tested `/routing/switch?on=1`, `/marks/submit` and `/llm/chat` and all three were refused.
- **`--dry-run` makes zero requests.** I ran it with `socket.connect` and `http.client.HTTPConnection.request` patched to raise. Result: 0 requests attempted. It printed the 6 planned GETs with `Authorization: Bearer ***`.
- **Live runs were audited.** Both live runs went through an `http.client` hook that rejects any non-GET or any body. Run 1 (with `--discover`) made 7 requests, all GET (one was the redirect `/v1/` → `/v1`). Run 2 made 4 requests, all GET.
- **The key never appears.** It's read from `.env` and every echoed string passes through `_redact()`. The saved raw responses contain no key.
- **Write endpoints in the spec, never called:** `PUT /routing/switch`, `PUT` and `DELETE /merchants/{id}/mark`, and `POST /llm/v1/messages`. The spec says every call is logged (method, path, status, time), so the Desk will show the 11 GETs above.

### `/me`: team clock and LLM budget

| field | value |
|---|---|
| team_time | **2026-11-10T10:10:33Z** (first run: 10:09:44Z). The team clock is about a month behind the wall clock (2026-12-12). |
| world_day | d1 (from `/soldouts/today`) |
| llm_budget_usd / llm_spent_usd | **$20 / $0** spent ($20 left) |
| rate_limit_per_s | 10 |

The response also has a `candidate` field identifying the key holder; I left it out of this report.

### `/routing/switch` and `/marks`

- `/routing/switch` → `{"suppress_soldout_tasks": false, "updated_at": null, "updated_by": null}`. It's **off and has never been set** in this sandbox.
- `/marks` → `{"data": []}`. **No merchant marks** have been set.

### `/soldouts/today`

The envelope reads `date: 2026-11-10`, `team_time: 10:10`, **`total: 18`**, `next_cursor: null`, so the single page is complete. `sold_out_at` runs from 07:00 to 10:07 team time.

| breakdown | counts |
|---|---|
| **size band** | A 6 · B 6 · C 3 · D 3 |
| **category** | Food & Drink 10 · Things to Do 5 · Health & Beauty 3 |
| **region** | North 6 · London 5 · North East 3 · South East 2 · Scotland 1 · South West 1 |
| **rep** (13 reps) | R24 Adeel Hussain 3 · R19 Zoe Atkinson 2 · R21 Steph Lowe 2 · R14 Owen Parry 2 · 1 each: R17 Megan Shaw, R18 Dylan Hughes, R08 Jamie Cole, R10 Renee Walsh, R20 Ben Thornton, R01 Aisha Rahman, R13 Lucy Grant, R15 Hannah Brooks, R12 Marcus Bell |
| **cap** | min 12 · median 48 · max 232, none null |
| **posted_in_channel** | True 2 · False 16 |

| flag | count | how determined |
|---|---|---|
| **active auto-replenish** | **5 / 18** | The API has no such field. I joined `deal_id` to the pack's `auto_replenish_schedules` as of the team-clock date 2026-11-10. The five: D10011-1 weekly, D10016-3, D10703-1, D11433-1 and D12747-3 monthly, all `created_by=merchant_ops`, all open-ended. |
| **do_not_contact** | **0 / 18** | API boolean. It agrees with `merchants.csv`. |
| **high refund rate** | **0 / 18** above 10% | The API has no refund field. I used the pack's `merchant_months` refunds ÷ GP for Aug–Oct 2026. Today's maximum is **8.0%** (M10011), then 7.4% (M11571, M11287). Across the pack the median is 6.5%, p90 8.0%, and only 1.4% of merchants exceed 10%. Deal-level refunds on these 18 deals are small (7 deals with 1–3 refunds each). |

What the rest of the pack says about these 18:

- **Both channel posts are auto-replenish deals.** The two Bot posts (`posted_in_channel=true`: M10016 Dough & Co Pizza Kitchen and M10011 Clay & Cuppa) are on active schedules. M10011 had even replied "our monthly top-up is already scheduled".
- **M10240 Serene Aesthetics (R08) should be left alone.** Its replies say "leave it sold out" and "stop emailing me", and the latest rep note says "Leave it alone, no chasing".
- **M12300 Ember Tavern Hackney (R12) and M11571 Fig Grill Bradford (R18)** said "don't raise yet, call me about the price". They're worth a call, but not about the cap.
- **M10048 Summit Cookery School and M10658 The Thyme Grill** asked for a specific cap raise before ("double it", "raise it to 30"). They're quick fulfilment targets.
- **Data quirk:** M10703 is "The Skyline Pottery Studio" but its deal is "Climbing Taster for Two".

The first 3 records, exactly as returned:

```json
[
  {
    "sold_out_id": "SO-D1-001",
    "restock_task_id": "RT-D1-001",
    "deal_id": "D11395-2",
    "deal_name": "Pasta + Wine for Two",
    "merchant_id": "M11395",
    "merchant_name": "Rye Brunch Club York",
    "category": "Food & Drink",
    "region": "North",
    "city": "York",
    "size_band": "B",
    "rep_id": "R17",
    "rep_name": "Megan Shaw",
    "do_not_contact": false,
    "cap": 32,
    "sold_out_at": "2026-11-10T07:00:00.000Z",
    "team_time": "07:00",
    "world_day": "d1",
    "posted_in_channel": false
  },
  {
    "sold_out_id": "SO-D1-002",
    "restock_task_id": "RT-D1-002",
    "deal_id": "D11571-5",
    "deal_name": "Afternoon Tea for Two",
    "merchant_id": "M11571",
    "merchant_name": "Fig Grill Bradford",
    "category": "Food & Drink",
    "region": "North",
    "city": "Bradford",
    "size_band": "A",
    "rep_id": "R18",
    "rep_name": "Dylan Hughes",
    "do_not_contact": false,
    "cap": 82,
    "sold_out_at": "2026-11-10T07:28:00.000Z",
    "team_time": "07:28",
    "world_day": "d1",
    "posted_in_channel": false
  },
  {
    "sold_out_id": "SO-D1-003",
    "restock_task_id": "RT-D1-003",
    "deal_id": "D10703-1",
    "deal_name": "Climbing Taster for Two",
    "merchant_id": "M10703",
    "merchant_name": "The Skyline Pottery Studio",
    "category": "Things to Do",
    "region": "North",
    "city": "York",
    "size_band": "C",
    "rep_id": "R24",
    "rep_name": "Adeel Hussain",
    "do_not_contact": false,
    "cap": 48,
    "sold_out_at": "2026-11-10T07:31:00.000Z",
    "team_time": "07:31",
    "world_day": "d1",
    "posted_in_channel": false
  }
]
```

---

### Files

- `analysis/routing_and_deepdive.md` (this report)
- `analysis/deepdive.py`: Mysteries A–C plus the routing-input cross-check (section D). Prints markdown; `--out` also writes it to a file.
- `analysis/inspect_api.py`: GET-only Sandbox inspector. Takes `--data-pack` as a folder or a zip, plus `--dry-run`, `--discover`, `--save-raw` and `--high-refund`.

Nothing is committed.
