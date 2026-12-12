"use strict";
const $ = selector => document.querySelector(selector);
const reps = $("#rep"), cards = $("#cards"), dialog = $("dialog");
const actions = {
  CALL: ["Call", "green"], CALL_PRICE_CHECK: ["Call · Price check", "blue"],
  FULFIL_CAP_REQUEST: ["Fulfil cap request", "blue"], HOLD_OVERLOADED: ["Hold · Overloaded", "amber"],
  SKIP_DNC_OR_OPTOUT: ["Skip · Do not contact", "red"],
  SKIP_AUTO_REPLENISH: ["Skip · Auto-replenish", "purple"], SKIP_LOW_EV: ["Skip · Low EV", "grey"]
};
const labels = {
  called_raised: "Called · Cap raised", called_no_change: "Called · No change",
  skipped_auto: "Skipped · Auto-replenish", hold_overloaded: "On hold · Overloaded",
  ops_fulfilment: "Sent to Ops for fulfilment"
};
const sources = {rep_notes: "Rep note", reviews: "Review", refunds: "Refund", deal_alert_replies: "Deal Alert reply"};
const currency = new Intl.NumberFormat("en-GB", {style: "currency", currency: "GBP"});
const day = value => new Date(value + "T00:00:00").toLocaleDateString("en-GB",
  {day: "numeric", month: "short", year: "numeric"});
let deals = [], filter = "all", selected, busy = false, timer, threshold;

function append(parent, tag, text, cls = "") {
  const element = document.createElement(tag);
  element.className = cls;
  element.textContent = text;
  parent.append(element);
  return element;
}

function reason(c) {
  switch (c.action) {
    case "CALL": return "Cap " + c.cap + " · Net meets the " + threshold + " minimum.";
    case "SKIP_LOW_EV": return "Net falls below the " + threshold + " minimum.";
    case "SKIP_AUTO_REPLENISH": return "Auto top-up active · " + c.schedule_ids.join(", ");
    case "SKIP_DNC_OR_OPTOUT": return "Leave sold out. Do not contact.";
    case "CALL_PRICE_CHECK": return "Discuss terms before any increase.";
    default: return c.reason_short;
  }
}

function showMark(article, c) {
  article.querySelector(".saved").textContent = c.mark ? "✓ " + labels[c.mark.outcome] : "";
  article.querySelector(".mark").textContent = c.mark ? "Edit outcome" : "Mark Outcome";
}

function card(c) {
  const article = $("#card").content.firstElementChild.cloneNode(true);
  const el = selector => article.querySelector(selector);
  const [label, colour] = actions[c.action];
  el(".badge").classList.add(colour);
  el(".badge").textContent = label;
  el(".badge").title = c.action;
  el(".rep").textContent = c.rep_name;
  el("h2").textContent = c.merchant_name;
  el(".deal").textContent = c.deal_name;
  el(".meta").textContent = [c.category, "Band " + c.size_band, c.deal_id].join("  ·  ");
  const amounts = [c.expected_gross_gp_gbp, -c.rep_time_cost_gbp,
                   -c.expected_late_refund_risk_gbp, c.expected_net_gbp];
  article.querySelectorAll(".money b").forEach((b, i) => {
    b.textContent = currency.format(amounts[i] || 0);
    if (i === 3 && amounts[i] > 0) b.className = "positive";
  });
  el(".reason").textContent = reason(c);
  for (const q of c.evidence) {
    const block = append(el(".quotes"), "blockquote", "");
    if (q.historical) append(block, "strong", "Historical cap request · Over 45 days old");
    append(block, "div", "“" + q.text + "”");
    append(block, "small", (q.context ? "Context · " : "") + sources[q.source] + " · " + day(q.date));
  }
  for (const warning of c.warnings) append(el(".warnings"), "p", warning);
  if (c.truncated) append(el(".warnings"), "p", "A rep note was cut at 500 characters.");
  showMark(article, c);
  el(".mark").onclick = () => {
    selected = c;
    $("#merchant").textContent = c.merchant_name;
    $("textarea").value = c.mark?.note || "";
    $("#feedback").textContent = "Choose an outcome to save it.";
    dialog.showModal();
  };
  return article;
}

function render() {
  const current = deals.filter(c => !reps.value || c.rep_name === reps.value);
  const marked = current.filter(c => c.mark);
  const work = current.filter(c => !c.mark && ["CALL", "CALL_PRICE_CHECK", "FULFIL_CAP_REQUEST"].includes(c.action));
  const groups = {all: current, work, marked};
  $("#summary").textContent = current.length + " sold out  ·  " + work.length + " to action  ·  " + marked.length + " marked";
  for (const button of document.querySelectorAll("nav button")) {
    const key = button.dataset.filter;
    button.setAttribute("aria-pressed", String(key === filter));
    button.querySelector("span").textContent = groups[key].length;
  }
  cards.replaceChildren(...groups[filter].map(card));
  if (!cards.childElementCount) append(cards, "p", filter === "marked" ? "No outcomes marked yet." : "No actions left for this view.");
}

async function save(outcome) {
  if (busy) return;
  busy = true;
  $("#feedback").textContent = "Saving…";
  const buttons = dialog.querySelectorAll("button");
  buttons.forEach(b => b.disabled = true);
  try {
    const response = await fetch("/api/marks", {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({merchant_id: selected.merchant_id, note: $("textarea").value, outcome})});
    if (!response.ok) throw new Error();
    const result = await response.json();
    selected.mark = result.mark;
    dialog.close();
    render();
    $("#status").textContent = result.synced ? "Saved locally and in Sandbox" : "Saved on this device only";
    clearTimeout(timer);
    timer = setTimeout(() => $("#status").textContent = "", 4000);
  } catch {
    $("#feedback").textContent = "Could not confirm the save. Check the desk and try again.";
  } finally {
    busy = false;
    buttons.forEach(b => b.disabled = false);
  }
}

for (const [code, label] of Object.entries(labels)) {
  const button = append($("#options"), "button", label);
  button.type = "button";
  button.onclick = () => save(code);
}
dialog.oncancel = event => { if (busy) event.preventDefault(); };
$(".close").onclick = () => dialog.close();
reps.onchange = () => { filter = "all"; render(); };
for (const button of document.querySelectorAll("nav button")) {
  button.onclick = () => { filter = button.dataset.filter; render(); };
}

async function load() {
  const response = await fetch("/api/soldouts");
  if (!response.ok) throw new Error();
  const data = await response.json();
  deals = data.cards;
  threshold = currency.format(data.threshold);
  $("#date").textContent = day(data.as_of);
  $("#source").textContent = "Saved snapshot · " + (data.mode === "llm" ? "LLM + safety rules" : "Offline rules") +
    " · Late risk is the estimated cost of refunds after day 30.";
  reps.add(new Option("All " + deals.length + " Today", ""));
  const names = new Set(["Renee Walsh", "Marcus Bell", ...deals.map(c => c.rep_name).sort()]);
  for (const name of names) reps.add(new Option(name, name));
  render();
}
load().catch(() => { $("#summary").textContent = "Could not load the saved deals. Refresh to retry."; });
