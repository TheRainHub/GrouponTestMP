"use strict";

const $ = selector => document.querySelector(selector);
const {cards, threshold, as_of} = JSON.parse($("#snapshot").textContent);
const reps = $("#reps"), dialog = $("dialog"), form = $("form");
const submit = $("button[type=submit]");
const actions = {
  CALL: ["Call Now", "phone", "call"],
  CALL_PRICE_CHECK: ["Price Check Call", "phone", "call"],
  FULFIL_CAP_REQUEST: ["Send to Ops (Cap Request)", "send", "ops"],
  HOLD_OVERLOADED: ["Hold — Overloaded", "pause", "hold"],
  SKIP_ALREADY_RESTOCKED: ["Already Restocked", "skip", "skip"],
  SKIP_AUTO_REPLENISH: ["Auto-Replenish Active", "skip", "skip"],
  SKIP_DNC_OR_OPTOUT: ["Do Not Contact", "skip", "skip"],
  SKIP_LOW_EV: ["Low Expected Value", "skip", "skip"]
};
const outcomes = {
  called_raised: "Called — Cap Raised",
  called_no_change: "Called — No Change",
  skipped_auto: "Skipped — Auto Top-Up",
  hold_overloaded: "Hold — Merchant Overloaded",
  ops_fulfilment: "Sent to Ops"
};
const sources = {rep_notes: "Rep note", reviews: "Review", refunds: "Refund", deal_alert_replies: "Deal Alert reply"};
const currency = new Intl.NumberFormat("en-GB", {style: "currency", currency: "GBP"});
const net = value => (value > 0 ? "+" : "") + currency.format(value);
const day = value => new Date(value + "T00:00:00").toLocaleDateString("en-GB",
  {day: "numeric", month: "short", year: "numeric"});
let work = [], selected, busy = false, timer;

function append(parent, tag, text, cls = "") {
  const element = document.createElement(tag);
  element.className = cls;
  element.textContent = text;
  parent.append(element);
  return element;
}

function takeaway(c) {
  switch (c.action) {
    case "CALL":
      if (c.warnings.some(w => w.includes("check capacity"))) return "Check capacity before raising the cap.";
      if (c.evidence.some(q => q.historical)) return "Confirm the earlier top-up request is still valid.";
      return "Potential gain clears the " + currency.format(threshold) + " call minimum.";
    case "CALL_PRICE_CHECK": return "Discuss pricing before raising the cap.";
    case "FULFIL_CAP_REQUEST": return "Route the requested cap change to Ops.";
    case "HOLD_OVERLOADED": return "Keep the cap in place until capacity improves.";
    case "SKIP_ALREADY_RESTOCKED": return c.reason_short;
    case "SKIP_AUTO_REPLENISH": return "A scheduled top-up will restock this deal.";
    case "SKIP_DNC_OR_OPTOUT": return "Leave this deal sold out. Do not call.";
    case "SKIP_LOW_EV": return "Below the " + currency.format(threshold) + " call minimum.";
  }
}

function evidence(container, c) {
  for (const q of c.evidence) {
    const quote = append(container, "blockquote", "");
    append(quote, "p", "“" + q.text + "”");
    const meta = [sources[q.source], q.date && day(q.date), q.context && "Context only"];
    append(quote, "small", meta.filter(Boolean).join(" · "));
    if (q.historical) append(quote, "span", "Historical request · Over 45 days old", "warning");
    if (q.is_truncated) append(quote, "span", "Note cut at 500 characters", "warning");
  }
  // Another note on the account can be partial even if this quote is complete.
  if (c.truncated && !c.evidence.some(q => q.is_truncated)) {
    append(container, "span", "Rep note cut at 500 characters", "warning");
  }
}

function showMark(article, c) {
  article.querySelector(".controls").classList.toggle("logged", !!c.mark);
  article.querySelector(".saved span").textContent = c.mark ? outcomes[c.mark.outcome] : "";
  article.querySelector(".mark span").textContent = c.mark ? "Edit" :
    article.classList.contains("skip") ? "Override / Log" : "Log Outcome";
}

function card(c) {
  const article = $("#card").content.firstElementChild.cloneNode(true);
  const el = selector => article.querySelector(selector);
  const [label, icon, type] = actions[c.action];
  article.className = type;
  el(".badge use").setAttribute("href", "#" + icon);
  el(".badge span").textContent = label;
  el(".net").textContent = type === "skip" ? "Skip" : net(c.expected_net_gbp) + " net";
  el("h3").textContent = c.merchant_name;
  el(".deal").textContent = c.deal_name;
  el(".reason").textContent = takeaway(c);
  evidence(el(".quotes"), c);
  el(".rep b").textContent = c.rep_name.split(" ").map(part => part[0]).join("").slice(0, 2);
  el(".rep span").textContent = c.rep_name;

  const minimum = currency.format(threshold);
  if (c.action === "CALL" || c.action === "SKIP_LOW_EV") {
    el(".breakdown p").textContent = "Current cap " + c.cap + " · Minimum net per call " + minimum;
  } else {
    el(".breakdown p").textContent = c.reason_short;
  }
  const values = [currency.format(c.expected_gross_gp_gbp), currency.format(-c.rep_time_cost_gbp || 0),
    currency.format(-c.expected_late_refund_risk_gbp || 0), net(c.expected_net_gbp), c.size_band];
  article.querySelectorAll("dd").forEach((dd, i) => dd.textContent = values[i]);
  el(".breakdown small").textContent = [c.deal_id, c.category, ...c.schedule_ids].join(" · ");
  for (const warning of c.warnings) append(el(".breakdown"), "p", warning);
  showMark(article, c);
  el(".mark").onclick = () => openSheet(c);
  return article;
}

const articles = new Map(cards.map(c => [c, card(c)]));

function updateSummary() {
  const remaining = work.filter(c => !c.mark);
  const callsOnly = remaining.every(c => c.action === "CALL" || c.action === "CALL_PRICE_CHECK");
  const count = remaining.length;
  const total = remaining.reduce((sum, c) => sum + c.expected_net_gbp, 0);
  $("#summary span").textContent = count + (callsOnly ? " Call" : " Action") +
    (count === 1 ? "" : "s") + " · " + net(total) + " est.";
}

function render(rep) {
  const current = cards.filter(c => !rep || c.rep_name === rep);
  const skipped = current.filter(c => c.action.startsWith("SKIP_"));
  work = current.filter(c => !c.action.startsWith("SKIP_"))
    .sort((a, b) => b.expected_net_gbp - a.expected_net_gbp);
  updateSummary();
  $("#work").hidden = !work.length;
  $("#work .list").replaceChildren(...work.map(c => articles.get(c)));
  $("#skips").hidden = !skipped.length;
  $("#skips").open = !work.length;
  $("#skips summary span").textContent = "No Call Needed (" + skipped.length + ")";
  $("#skips .list").replaceChildren(...skipped.map(c => articles.get(c)));
}

function showArrows() {
  $(".prev").hidden = reps.scrollLeft < 1;
  $(".next").hidden = reps.scrollLeft + reps.clientWidth >= reps.scrollWidth - 1;
}

const names = new Set(["Renee Walsh", "Marcus Bell", ...cards.map(c => c.rep_name).sort()]);
for (const name of ["", ...names]) {
  const chip = append(reps, "button", name || "All (" + cards.length + ")");
  chip.setAttribute("aria-pressed", String(!name));
  chip.onclick = () => {
    for (const button of reps.children) button.setAttribute("aria-pressed", String(button === chip));
    chip.scrollIntoView({block: "nearest", inline: "nearest"});
    window.scrollTo(0, 0);
    render(name);
  };
}
reps.onscroll = showArrows;
window.addEventListener("resize", showArrows);
$(".prev").onclick = () => reps.scrollBy({left: -reps.clientWidth * 0.7});
$(".next").onclick = () => reps.scrollBy({left: reps.clientWidth * 0.7});
showArrows();
$("footer").textContent = "Saved snapshot · " + day(as_of);
render("");

for (const [code, label] of Object.entries(outcomes)) {
  const option = append($("#options"), "label", "");
  const radio = append(option, "input", "");
  radio.type = "radio";
  radio.name = "outcome";
  radio.value = code;
  radio.required = true;
  option.append(label);
}

function openSheet(c) {
  selected = c;
  form.reset();
  form.elements.note.value = c.mark?.note || "";
  if (c.mark) form.elements.outcome.value = c.mark.outcome;
  submit.disabled = !form.elements.outcome.value;
  $("#feedback").textContent = "";
  $("#merchant").textContent = c.merchant_name;
  dialog.showModal();
  dialog.scrollTop = 0;
}

$("#options").onchange = () => submit.disabled = false;
dialog.oncancel = event => { if (busy) event.preventDefault(); };
dialog.onclick = event => { if (event.target === dialog && !busy) dialog.close(); };
$(".close").onclick = () => dialog.close();

const handle = $(".handle");
handle.onpointerdown = event => {
  if (busy || !event.isPrimary || event.button !== 0) return;
  const start = event.clientY;
  handle.setPointerCapture(event.pointerId);
  handle.onpointermove = move => {
    dialog.style.transform = "translateY(" + Math.max(0, move.clientY - start) + "px)";
  };
  handle.onpointerup = end => {
    if (!busy && end.clientY - start > 80) dialog.close();
  };
  handle.onlostpointercapture = () => {
    dialog.style.transform = "";
    handle.onpointermove = handle.onpointerup = null;
  };
};

form.onsubmit = async event => {
  event.preventDefault();
  if (busy || !form.elements.outcome.value) return;
  const data = {merchant_id: selected.merchant_id, note: form.elements.note.value,
    outcome: form.elements.outcome.value};
  busy = true;
  for (const control of form.elements) control.disabled = true;
  submit.textContent = "Saving…";
  $("#feedback").textContent = "";
  try {
    const response = await fetch("/api/marks", {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify(data)});
    if (!response.ok) throw new Error();
    const result = await response.json();
    // Marks are merchant-wide, even when a rep is viewing just one deal.
    for (const [deal, article] of articles) {
      if (deal.merchant_id === data.merchant_id) {
        deal.mark = result.mark;
        showMark(article, deal);
      }
    }
    updateSummary();
    dialog.close();
    $("#status").textContent = result.synced ? "Saved" : "Saved locally";
    clearTimeout(timer);
    timer = setTimeout(() => $("#status").textContent = "", 2200);
  } catch {
    $("#feedback").textContent = "Could not confirm the save. Check the queue and try again.";
  } finally {
    busy = false;
    for (const control of form.elements) control.disabled = false;
    submit.textContent = "Save Outcome";
  }
};
