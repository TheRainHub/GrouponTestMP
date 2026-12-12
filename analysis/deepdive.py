#!/usr/bin/env python3
"""Three micro-mysteries from the data pack (offline, read-only).

    python -I analysis/deepdive.py --data analize/data            # markdown to stdout
    python -I analysis/deepdive.py --data analize/data --out analysis/deepdive_results.md

A  Feb-2026 activity anomaly: why calls x1.82 while median call duration collapsed.
B  Why Called GP is ~2x Left-alone GP when restock rates are ~equal (auto-replenish excluded).
C  Keyword triage of deal_alert_replies.csv.
D  (extra) today's routing input file vs the signals found in A-C.

Bucket definitions match analysis/eda.py §2.6 "cleaned (step 5)" so numbers reconcile with
eda_report.md: sold-outs 2025-10-01..2026-09-30, gp30 not null, DNC merchants dropped, deals with
an active auto-replenish schedule at sold-out dropped, CRM-replay duplicate activities dropped.
Called = >=1 call >=120 s linked by sold_out_id; Attempted = linked call(s), none >=120 s;
Left alone = no linked call.
"""
import argparse
import re
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
WIN = ("2025-10-01", "2026-09-30")
CONNECTED_S = 120
DA_SUBJECT = "Deal Alert sent"
OUT = []


def emit(s=""):
    OUT.append(s)


def md(df, floatfmt=2, index=True):
    """Small markdown table writer (no tabulate dependency)."""
    d = df.reset_index() if index else df.copy()
    cols = [str(c) for c in d.columns]
    lines = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    for row in d.itertuples(index=False):
        cells = []
        for v in row:
            if isinstance(v, (float, np.floating)):
                cells.append("–" if pd.isna(v) else f"{v:,.{floatfmt}f}")
            elif isinstance(v, (int, np.integer)):
                cells.append(f"{v:,}")
            else:
                cells.append(str(v).replace("|", "/").replace("\n", " "))
        lines.append("| " + " | ".join(cells) + " |")
    emit("\n".join(lines))
    emit()


def pct(x):
    return f"{100 * x:.1f}%"


# ----------------------------------------------------------------------------- load
def load(data):
    def rd(name, **kw):
        return pd.read_csv(data / f"{name}.csv", encoding="utf-8", **kw)

    a = rd("activities", dtype=str)
    a["dur"] = pd.to_numeric(a.duration_s, errors="coerce")
    a["month"] = a.activity_date.str[:7]
    nat_key = ["merchant_id", "sold_out_id", "type", "activity_date", "duration_s", "subject"]
    a["is_dup"] = a.duplicated(nat_key, keep="first")

    so = rd("sold_out_deals", dtype={"cap": float, "new_cap": float, "gp_30d_after_gbp": float})
    mer = rd("merchants", dtype=str)
    so = so.merge(mer[["merchant_id", "size_band", "category", "do_not_contact", "rep_id"]],
                  on="merchant_id", how="left")
    so["sd"] = pd.to_datetime(so.sold_out_date)
    so["restocked"] = so.restocked_date.notna()

    ar = rd("auto_replenish_schedules", dtype=str)
    ar["s"], ar["e"] = pd.to_datetime(ar.start_date), pd.to_datetime(ar.end_date)
    j = so[["sold_out_id", "deal_id", "sd"]].merge(ar[["deal_id", "s", "e"]], on="deal_id")
    active = j[(j.s <= j.sd) & (j.e.isna() | (j.sd <= j.e))].sold_out_id.unique()
    so["auto_active"] = so.sold_out_id.isin(active)

    mm = rd("merchant_months")
    mm["month"] = pd.to_datetime(mm.month)
    return dict(a=a, so=so, mer=mer, ar=ar, mm=mm, reps=rd("reps", dtype=str),
                replies=rd("deal_alert_replies", dtype=str), sends=rd("deal_alert_sends", dtype=str))


def bucketise(tasks, acts):
    c = acts[(acts.type == "call") & acts.sold_out_id.notna() & ~acts.is_dup]
    g = c.groupby("sold_out_id").agg(n_calls=("dur", "size"), n_conn=("dur", lambda v: int((v >= CONNECTED_S).sum())))
    t = tasks.merge(g, left_on="sold_out_id", right_index=True, how="left").fillna({"n_calls": 0, "n_conn": 0})
    t["bucket"] = np.select([t.n_conn > 0, t.n_calls > 0], ["Called", "Attempted"], "Left alone")
    return t


# ----------------------------------------------------------------------------- A
def mystery_a(D):
    a, sends, reps = D["a"], D["sends"], D["reps"]
    emit("## Mystery A — Feb-2026 activity anomaly")
    emit()
    months = ["2025-12", "2026-01", "2026-02", "2026-03"]
    rows = []
    for m in months:
        x = a[a.month == m]
        c = x[x.type == "call"]
        cn = c[c.subject != DA_SUBJECT]
        rows.append({
            "month": m, "activities": len(x), "calls": len(c),
            "median call s (all)": c.dur.median(), "median call s (excl. 0 s)": c.dur[c.dur > 0].median(),
            f"'{DA_SUBJECT}' calls": int((c.subject == DA_SUBJECT).sum()),
            "calls excl. alerts": len(cn), "median s excl. alerts": cn.dur.median(),
            "sold_out_id null % (all)": 100 * x.sold_out_id.isna().mean(),
            "sold_out_id null % (calls)": 100 * c.sold_out_id.isna().mean(),
            "CRM dup rows": int(x.is_dup.sum()),
        })
    md(pd.DataFrame(rows).set_index("month"), 1)

    f = a[a.month == "2026-02"]
    emit("**Feb-2026 by type** (Jan / Mar for comparison):")
    emit()
    md(pd.DataFrame({m: a[a.month == m].type.value_counts() for m in ["2026-01", "2026-02", "2026-03"]}).fillna(0).astype(int))

    emit("**Feb-2026 calls by subject** — share of each subject that is <10 s, owner R16, sold_out_id null:")
    emit()
    fc = f[f.type == "call"]
    s = fc.groupby("subject").agg(n=("dur", "size"), median_s=("dur", "median"),
                                  pct_lt10s=("dur", lambda v: 100 * (v < 10).mean()),
                                  pct_R16=("owner_id", lambda v: 100 * (v == "R16").mean()),
                                  so_null_pct=("sold_out_id", lambda v: 100 * v.isna().mean()))
    md(s.sort_values("n", ascending=False), 1)

    emit("**Duration buckets, calls** (Jan / Feb / Mar):")
    emit()
    bins = [-1, 0, 10, 30, 60, 119, 300, 600, np.inf]
    labels = ["0 s", "1–10 s", "11–30 s", "31–60 s", "61–119 s", "2–5 min", "5–10 min", ">10 min"]
    dd = {m: pd.cut(a[(a.month == m) & (a.type == "call")].dur, bins, labels=labels).value_counts().reindex(labels)
          for m in ["2026-01", "2026-02", "2026-03"]}
    dd["Feb excl. alerts"] = pd.cut(fc[fc.subject != DA_SUBJECT].dur, bins, labels=labels).value_counts().reindex(labels)
    md(pd.DataFrame(dd))

    emit("**Feb-2026 calls by owner_id** (top 6):")
    emit()
    rn = reps.set_index("rep_id").rep_name
    o = fc.owner_id.value_counts().head(6).rename("calls").to_frame()
    o["rep"] = o.index.map(rn)
    o["of which alerts"] = fc[fc.subject == DA_SUBJECT].owner_id.value_counts().reindex(o.index).fillna(0).astype(int)
    o["Jan calls"] = a[(a.month == "2026-01") & (a.type == "call")].owner_id.value_counts().reindex(o.index).fillna(0).astype(int)
    md(o)

    da = a[a.subject == DA_SUBJECT].merge(D["so"][["sold_out_id", "deal_id", "sold_out_date", "rep_id"]],
                                          on="sold_out_id", how="left")
    k = da.merge(sends, left_on=["deal_id", "activity_date"], right_on=["deal_id", "sent_date"], how="left")
    lag = (pd.to_datetime(da.activity_date) - pd.to_datetime(da.sold_out_date)).dt.days
    emit("**Fingerprint of the alert rows:** "
         f"{len(da):,} rows, all `type=call`, all `owner_id=R16` ({rn.get('R16')}), duration {int(da.dur.min())}–{int(da.dur.max())} s, "
         f"{da.activity_date.min()} → {da.activity_date.max()} ({da.activity_date.nunique()} distinct days), "
         f"0 outside Feb-2026; sold_out_id null {pct(da.sold_out_id.isna().mean())}; "
         f"{pct(k.alert_id.notna().mean())} match a `deal_alert_sends` row on the same deal_id and date; "
         f"activity date = sold-out date for {pct((lag == 0).mean())}; "
         f"{da.sold_out_id.nunique():,} distinct sold-outs; the merchants belong to {da.rep_id.nunique()} different reps' books "
         f"(R16 owns {int((da.rep_id == 'R16').sum())} of them).")
    emit()

    # bucket impact on Feb sold-outs
    so = D["so"]
    feb = so[(so.sold_out_date.str[:7] == "2026-02") & so.gp_30d_after_gbp.notna()]
    b1 = bucketise(feb, a).bucket.value_counts()
    b2 = bucketise(feb, a[a.subject != DA_SUBJECT]).bucket.value_counts()
    md(pd.DataFrame({"with alert rows": b1, "alert rows removed": b2, "Δ": b2 - b1}).rename_axis("Feb-26 sold-outs"))
    return da


# ----------------------------------------------------------------------------- B
def mystery_b(D):
    so, a, mm = D["so"], D["a"], D["mm"]
    emit("## Mystery B — Called GP ≈ 2× Left alone with ~equal restock rates")
    emit()
    w = so[(so.sd >= WIN[0]) & (so.sd <= WIN[1]) & so.gp_30d_after_gbp.notna()
           & (so.do_not_contact != "1") & ~so.auto_active].copy()

    t_eda = bucketise(w, a)
    t = bucketise(w, a[a.subject != DA_SUBJECT])
    rec = pd.DataFrame({
        "n (eda def.)": t_eda.bucket.value_counts(),
        "restock (eda def.)": t_eda.groupby("bucket").restocked.mean() * 100,
        "GP (eda def.)": t_eda.groupby("bucket").gp_30d_after_gbp.mean(),
        "n (alerts removed)": t.bucket.value_counts(),
        "restock (alerts removed)": t.groupby("bucket").restocked.mean() * 100,
        "GP (alerts removed)": t.groupby("bucket").gp_30d_after_gbp.mean(),
    }).loc[["Called", "Attempted", "Left alone"]]
    emit(f"Reconciliation with eda_report §2.6 (n={len(w):,}). Everything below uses the 'alerts removed' set "
         "(Mystery A's 1,430 fake calls otherwise turn 704 Left-alone tasks into 'Attempted').")
    emit()
    md(rec, 1)

    # features
    t["delta"] = t.new_cap - t.cap
    t["ratio"] = t.new_cap / t.cap
    t["m_prev"] = (t.sd.dt.to_period("M") - 1).dt.to_timestamp()
    prev = mm.rename(columns={"month": "m_prev", "gp_gbp": "gp_prev", "vouchers_sold": "vouchers_prev"})
    t = t.merge(prev[["merchant_id", "m_prev", "gp_prev", "vouchers_prev"]], on=["merchant_id", "m_prev"], how="left")
    hist = so.sort_values(["deal_id", "sd"]).copy()
    hist["prev_restock"] = pd.to_datetime(hist.groupby("deal_id").restocked_date.shift())
    hist["deal_vel"] = hist.cap / (hist.sd - hist.prev_restock).dt.days.clip(lower=1)
    t = t.merge(hist[["sold_out_id", "deal_vel"]], on="sold_out_id", how="left")

    emit("### B1. Within size band: what each bucket looked like *before* the call, and what happened after")
    emit()
    emit("`cap` is set before the sold-out, so a call cannot have changed it. `new_cap`, `Δ cap`, `new/cap` are over restocked tasks only "
         "(new_cap is null when not restocked). Merchant GP / vouchers are the merchant's month *before* the sold-out "
         "(merchant_months). Deal velocity = cap ÷ days since that deal's previous restock (median; "
         f"available for {pct(t.deal_vel.notna().mean())} of tasks).")
    emit()
    g = t.groupby(["size_band", "bucket"])
    r = t[t.restocked].groupby(["size_band", "bucket"])
    tab = pd.DataFrame({
        "n": g.size(), "restock %": g.restocked.mean() * 100, "GP/task": g.gp_30d_after_gbp.mean(),
        "cap (pre)": g.cap.mean(), "merch GP t−1": g.gp_prev.mean(), "merch vouchers t−1": g.vouchers_prev.mean(),
        "deal vel/day": g.deal_vel.median(),
        "new_cap": r.new_cap.mean(), "Δ cap": r.delta.mean(), "new/cap": r.ratio.mean(),
        "% raised": r.delta.apply(lambda v: 100 * (v > 0).mean()), "GP/restocked": r.gp_30d_after_gbp.mean(),
    })
    md(tab, 2)

    emit("### B2. Where the within-band GP ratio comes from")
    emit()
    emit("GP/task = P(restock) × cap × (new_cap ÷ cap) × (GP ÷ new_cap), each over restocked tasks. "
         "Called ÷ Left-alone ratio per factor, and its share of the log GP ratio. "
         "**cap** = pre-call selection; **new/cap** = the bit a call could plausibly cause; "
         "**GP per unit** = price/demand of the deal (mostly not something a call changes).")
    emit()
    rows = []
    for band in "ABCD":
        def parts(X):
            R = X[X.restocked]
            return dict(p=X.restocked.mean(), cap=R.cap.mean(), lift=R.new_cap.mean() / R.cap.mean(),
                        yld=R.gp_30d_after_gbp.mean() / R.new_cap.mean(), gp=X.gp_30d_after_gbp.mean())
        pc = parts(t[(t.size_band == band) & (t.bucket == "Called")])
        pl = parts(t[(t.size_band == band) & (t.bucket == "Left alone")])
        rat = {k: pc[k] / pl[k] for k in pc}
        tot = np.log(rat["gp"])
        row = {"band": band, "GP ratio": rat["gp"]}
        for k, lab in [("p", "restock"), ("cap", "cap (selection)"), ("lift", "new/cap (call?)"), ("yld", "GP per unit")]:
            row[f"{lab} ×"] = rat[k]
            row[f"{lab} share"] = f"{100 * np.log(rat[k]) / tot:.0f}%"
        rows.append(row)
    md(pd.DataFrame(rows).set_index("band"), 2)

    emit("### B3. Re-weighting Left alone to look like Called")
    emit()
    t["cap_q"] = t.groupby("size_band").cap.transform(lambda v: pd.qcut(v.rank(method="first"), 5, labels=False))
    t["gp_q"] = t.groupby("size_band").gp_prev.transform(lambda v: pd.qcut(v.rank(method="first"), 5, labels=False))
    C, L = t[t.bucket == "Called"], t[t.bucket == "Left alone"]
    rows = [{"matched on": "nothing (raw)", "Called GP": C.gp_30d_after_gbp.mean(), "Left alone GP": L.gp_30d_after_gbp.mean()}]
    for keys, lab in [(["size_band"], "size band"), (["size_band", "cap_q"], "band × cap quintile"),
                      (["size_band", "gp_q"], "band × prior-GP quintile"),
                      (["size_band", "cap_q", "gp_q"], "band × cap q × prior-GP q")]:
        wts = C.groupby(keys).size().rename("w")
        jj = pd.concat([wts, L.groupby(keys).gp_30d_after_gbp.mean().rename("gl"),
                        C.groupby(keys).gp_30d_after_gbp.mean().rename("gc")], axis=1).dropna()
        rows.append({"matched on": lab, "Called GP": (jj.w * jj.gc).sum() / jj.w.sum(),
                     "Left alone GP": (jj.w * jj.gl).sum() / jj.w.sum(), "Called coverage": jj.w.sum() / len(C)})
    m = pd.DataFrame(rows).set_index("matched on")
    m["gap £"] = m["Called GP"] - m["Left alone GP"]
    m["ratio"] = m["Called GP"] / m["Left alone GP"]
    m["% of raw gap left"] = 100 * m["gap £"] / m["gap £"].iloc[0]
    md(m, 2)
    mix = t.groupby("bucket").size_band.value_counts(normalize=True).unstack().mul(100).loc[["Called", "Attempted", "Left alone"]]
    emit("Band mix (% of bucket):")
    emit()
    md(mix, 1)

    emit("### B4. Called is two populations")
    emit()
    c = a[(a.type == "call") & (a.dur >= CONNECTED_S) & ~a.is_dup]
    sub = c.groupby("sold_out_id").subject.agg(
        lambda v: "Restock call - cap raised" if (v == "Restock call - cap raised").any()
        else ("Restock call - no change" if (v == "Restock call - no change").any() else "other"))
    first_call = c.groupby("sold_out_id").activity_date.min().rename("first_call")
    k = t[t.bucket == "Called"].merge(sub.rename("subject"), left_on="sold_out_id", right_index=True, how="left")
    k = k.merge(first_call, left_on="sold_out_id", right_index=True, how="left")
    k["days_call_to_restock"] = (pd.to_datetime(k.restocked_date) - pd.to_datetime(k.first_call)).dt.days
    s = k.groupby("subject").agg(n=("subject", "size"), restock_pct=("restocked", lambda v: 100 * v.mean()),
                                 pct_raised_of_restocked=("delta", lambda v: 100 * (v > 0).sum() / max(v.notna().sum(), 1)), mean_delta=("delta", "mean"),
                                 cap_pre=("cap", "mean"), GP=("gp_30d_after_gbp", "mean"),
                                 med_days_call_to_restock=("days_call_to_restock", "median"))
    L_ = t[t.bucket == "Left alone"]
    s.loc["(Left alone, for reference)"] = [len(L_), 100 * L_.restocked.mean(), 100 * (L_.delta > 0).sum() / L_.restocked.sum(),
                                            L_.delta.mean(), L_.cap.mean(), L_.gp_30d_after_gbp.mean(), np.nan]
    md(s, 2)
    n_before = int((k.days_call_to_restock < 0).sum())
    emit(f"Restocked before the first connected call: {n_before:,} tasks ({pct(n_before / len(k))} of Called, "
         f"{pct(n_before / k.restocked.sum())} of restocked Called) - the call cannot have caused those.")
    emit()
    return t


# ----------------------------------------------------------------------------- C
def norm(s):
    s = str(s)
    for bad, good in [("â€™", "'"), ("’", "'"), ("â€˜", "'"), ("‘", "'"), ("â€œ", '"'), ("â€\x9d", '"'), ("â€“", "-"), ("–", "-")]:
        s = s.replace(bad, good)
    return re.sub(r"\s+", " ", s.lower()).strip()


SEEDS = {
    "(i) cap raise request": ["raise to", "top it up", "make it"],
    "(ii) broken link / login": ["blank screen", "logged me out", "link", "error"],
    "(iii) opt-out / stop / full": ["stop", "don't raise", "can't cope", "fully booked"],
}
NUM = r"(?:\d+|double|triple)"
RX = {
    "auto_reply": r"out of (?:the )?office|automatic reply|auto-?reply:|on annual leave|i'?m away|i am away|on holiday|will reply when|currently away|limited access to (?:my )?email|gone to the",
    "cap_request": (r"\b(?:raise|up|increase|bump|take|put|move|lift|set|top)(?: it| the cap| that| this| it up| up)?(?: up)? to " + NUM +
                    r"|\bmake it (?:up to )?" + NUM + r"|\btop (?:it )?up to " + NUM +
                    r"|\b(?:could|can) you double it|\bdouble (?:it|the cap)\b|\bcap (?:at|to) " + NUM + r"\b(?! for now)"),
    "cap_neg": r"keeping the cap at|leave the cap at|stay(?:ing)? at|keep it at|moving from|no need to top|not raising|don'?t raise|on its own",
    "link_broken": (r"blank screen|logged me out|log ?in|sign ?in|password|\berror\b|not working|doesn'?t work|didn'?t work|"
                    r"won'?t (?:open|load|let|work)|wouldn'?t (?:let|open|load|work)|can'?t get (?:the )?link|timing out|timed out|times out|"
                    r"nothing happen|and nothing|expired|broken|\b40[34]\b|\b50[03]\b|not gone through|spinning|keeps? crashing"),
    "link_done": r"link clicked|clicked the link just now|did the link|link done|done it, link|clicked it\b|clicked the button|tapped the link from|topped it up myself",
    "stop_messages": r"stop (?:sending|emailing|these|the emails|messaging|texting)|please stop|unsubscribe|take (?:us|me) off|turn (?:these|them) off|no more (?:emails|alerts|of these)|opt (?:me )?out",
    "no_raise_capacity": (r"don'?t (?:raise|rasie|up|increase)|not (?:raising|increasing)|can'?t cope|cant cope|no space|can'?t fit|cannot fit|cant fit|"
                          r"leave it sold out|keep(?:ing)? it (?:that way|sold out)|rooms are full|(?:we are|we're) full\b|full until|full this month|"
                          r"at capacity|not interested in a higher cap|pass on raising|not taking (?:any )?more|rammed|booked out|not lifting the cap"),
    "fully_booked": r"fully booked",
    "fully_booked_positive": r"fully booked[^.!?]*(?:so|happy|yes|raise|more)|yes please! we're fully booked|don't need to ask me twice",
    "dont_call": r"don'?t (?:call|ring|phone)|do not (?:call|ring|phone)|no (?:more )?calls|stop (?:calling|ringing)",
    "already_auto": r"auto(?:matic)?[ -]?top[ -]?up|tops? itself up|weekly top-?up|monthly top-?up|top-?up is (?:on|already|scheduled)|replenish(?:es)? (?:by|on) its|refills? itself|tops? up automatically",
    "phishing_trust": r"phishing|scam|fake|spam|junk folder|looks? dodgy|is this real|is this genuine|legit",
    "wants_call": (r"call me|ring me|give me a (?:call|ring)|speak to someone|a call would|love a call|like a chat|a chat about|"
                   r"want a call|can someone call|want a word"),
}


def classify(replies):
    r = replies.copy()
    r["t"] = r.text.map(norm)
    f = {k: r.t.str.contains(v, regex=True) for k, v in RX.items()}
    r["auto_reply"] = f["auto_reply"]
    r["already_auto"] = f["already_auto"]
    r["cap_request"] = f["cap_request"] & ~f["cap_neg"] & ~f["already_auto"]
    r["link_broken"] = f["link_broken"]
    r["link_done_ok"] = f["link_done"] & ~f["link_broken"]
    r["stop_messages"] = f["stop_messages"]
    r["dont_call"] = f["dont_call"]
    r["wants_call"] = f["wants_call"] & ~f["dont_call"]
    r["no_raise_capacity"] = (f["no_raise_capacity"] | (f["fully_booked"] & ~f["fully_booked_positive"])) & ~r["wants_call"]
    r["phishing_trust"] = f["phishing_trust"]
    return r


def mystery_c(D):
    replies = D["replies"]
    emit("## Mystery C — what's actionable in deal_alert_replies.csv")
    emit()
    r = classify(replies)
    emit(f"{len(r):,} replies from {r.merchant_id.nunique():,} merchants, {r.received_at.min()[:10]} → {r.received_at.max()[:10]}. "
         f"{int(replies.text.str.contains('â€').sum())} replies carry mojibake apostrophes (`â€™`), so text is normalised first "
         "(otherwise `don't raise` misses them).")
    emit()
    emit("### C1. Literal seed keywords (case-insensitive substring, as requested)")
    emit()
    rows = []
    for cat, kws in SEEDS.items():
        anym = pd.Series(False, index=r.index)
        for kw in kws:
            m = r.t.str.contains(re.escape(kw), regex=True)
            anym |= m
            rows.append({"category": cat, "keyword": kw, "replies": int(m.sum()), "merchants": r.merchant_id[m].nunique()})
        rows.append({"category": cat, "keyword": "**any**", "replies": int(anym.sum()), "merchants": r.merchant_id[anym].nunique()})
    md(pd.DataFrame(rows), index=False)
    link = r.t.str.contains("link")
    emit(f"Seed-keyword caveats: `link` hits {int(link.sum())} replies but {int((link & r.link_done_ok).sum())} of them are *successes* "
         f"(\"done, clicked the link\"); `stop` includes \"the phone hasn't stopped ringing\"; `fully booked` includes "
         f"\"we're fully booked every night so yes please raise\"; `make it` overlaps with link failures (\"make it 25, link keeps timing out\").")
    emit()

    emit("### C2. Guarded categories (negation / false-positive guards; auto-replies excluded)")
    emit()
    live = r[~r.auto_reply]
    cats = [("cap_request", "(i) explicit cap-raise request with a number (\"raise it to 35\", \"make it 20\", \"double it\")"),
            ("link_broken", "(ii) broken link / login / error"),
            ("stop_messages", "(iii-a) stop sending alerts / unsubscribe"),
            ("no_raise_capacity", "(iii-b) don't raise / at capacity / fully booked (negative sense)"),
            ("dont_call", "(iii-c) don't call / don't ring"),
            ("wants_call", "(extra) asks for a call first (price / deal change / \"not yet, call me\")"),
            ("already_auto", "(extra) already on auto top-up"),
            ("phishing_trust", "(extra) thinks the alert is phishing / spam"),
            ("link_done_ok", "(info) self-served via the link, no problem")]
    rows = []
    for k, lab in cats:
        m = live[k]
        rows.append({"category": lab, "replies": int(m.sum()), "% of non-auto replies": 100 * m.mean(),
                     "merchants": live.merchant_id[m].nunique()})
    rows.append({"category": "(excluded) out-of-office / auto-reply", "replies": int(r.auto_reply.sum()),
                 "% of non-auto replies": np.nan, "merchants": r.merchant_id[r.auto_reply].nunique()})
    md(pd.DataFrame(rows), 1, index=False)
    emit(f"Overlaps: cap request AND broken link {int((live.cap_request & live.link_broken).sum())} "
         f"(merchant wanted the raise, the one-click flow failed — highest-value fix); "
         f"don't-call AND already-auto {int((live.dont_call & live.already_auto).sum())}; "
         f"\"don't raise yet - call me first\" replies moved out of (iii-b) into 'asks for a call': "
         f"{int((live.wants_call & live.t.str.contains(RX['no_raise_capacity'], regex=True)).sum())}.")
    emit()

    emit("### C3. Cross-check against the CRM flags")
    emit()
    mer, ar = D["mer"], D["ar"]
    dnc = set(mer.merchant_id[mer.do_not_contact == "1"])
    auto_m = set(ar.merchant_id[ar.end_date.isna() | (ar.end_date >= "2026-11-01")])
    rows = []
    for k, lab in [("dont_call", "don't call"), ("stop_messages", "stop alerts"), ("no_raise_capacity", "don't raise / full"),
                   ("already_auto", "already on auto top-up")]:
        ms = set(live.merchant_id[live[k]])
        rows.append({"reply category": lab, "merchants": len(ms), "flagged do_not_contact=1": len(ms & dnc),
                     "have a schedule open on/after 2026-11-01": len(ms & auto_m)})
    md(pd.DataFrame(rows), index=False)

    emit("### C4. Examples (verbatim, first distinct per category)")
    emit()
    for k, lab in cats[:8]:
        ex = live.text[live[k]].drop_duplicates().head(2).tolist()
        for e in ex:
            emit(f"- `{k}` — “{e.strip()[:180]}”")
    emit()
    return r


# ----------------------------------------------------------------------------- D
def routing_crosscheck(D, r):
    path = ROOT / "analize" / "routing" / "input" / "todays_soldouts.csv"
    if not path.exists():
        return
    emit("## D. (extra) Today's routing input vs these signals")
    emit()
    df = pd.read_csv(path, dtype=str, encoding="utf-8")
    ar = D["ar"]
    j = df.merge(ar, on="deal_id", how="left")
    j = j[(j.start_date <= j.sold_out_date) & (j.end_date.isna() | (j.sold_out_date <= j.end_date))]
    auto_tasks = set(j.task_id)
    live = r[~r.auto_reply]
    flags = {}
    for k in ["dont_call", "no_raise_capacity", "stop_messages", "already_auto", "wants_call"]:
        for mid in live.merchant_id[live[k]]:
            flags.setdefault(mid, set()).add(k)
    df["auto_replenish_active"] = np.where(df.task_id.isin(auto_tasks), "yes", "")
    df["reply_flags"] = df.merchant_id.map(lambda m: ", ".join(sorted(flags.get(m, []))))
    df["same merchant, n tasks"] = df.groupby("merchant_id").task_id.transform("size")
    show = df[(df.auto_replenish_active == "yes") | (df.reply_flags != "") | (df["same merchant, n tasks"] > 1)]
    md(show[["task_id", "merchant_id", "merchant_name", "deal_id", "size_band", "value_30d_gbp", "callback_promised",
             "auto_replenish_active", "reply_flags", "same merchant, n tasks"]], index=False)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", type=Path, default=ROOT / "analize" / "data", help="folder of the data-pack CSVs")
    ap.add_argument("--out", type=Path, help="also write the markdown here")
    args = ap.parse_args()
    D = load(args.data)
    emit(f"<!-- generated by analysis/deepdive.py --data {args.data.as_posix()} -->")
    emit()
    mystery_a(D)
    mystery_b(D)
    r = mystery_c(D)
    routing_crosscheck(D, r)
    text = "\n".join(OUT)
    sys.stdout.reconfigure(encoding="utf-8")
    print(text)
    if args.out:
        args.out.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
