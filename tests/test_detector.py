import csv
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from src import detector, llm
from src import text_hygiene as th
from src.signals import Record

from tests._support import FIXTURE, REPO_ROOT, load_fixture, no_network

EXPECTED_ACTIONS = {
    "DT-101-1": "HOLD_OVERLOADED",      # mojibake "don't raise / can't cope" note; replay dup; truncated note
    "DT-102-1": "FULFIL_CAP_REQUEST",   # "make it 30" + link timing out; OOO reply dropped
    "DT-103-1": "SKIP_DNC_OR_OPTOUT",   # "don't ring me ... leave it sold out"
    "DT-104-1": "CALL",                 # upside, band A, big cap
    "DT-105-1": "CALL_PRICE_CHECK",     # "don't raise it yet ... speak to someone about the price"
    "DT-106-1": "SKIP_AUTO_REPLENISH",
    "DT-107-1": "SKIP_LOW_EV",
    "DT-108-1": "HOLD_OVERLOADED",      # H&B customers can't get slots
    "DT-109-1": "SKIP_DNC_OR_OPTOUT",   # DNC flag beats a cap request
    "DT-110-1": "SKIP_LOW_EV",          # negations: "no need to top it up to 40", "not fully booked"
    "DT-111-1": "FULFIL_CAP_REQUEST",   # "don't call ... just make it 25"
    "DT-112-1": "HOLD_OVERLOADED",      # 16% refund rate; stale cap request ignored
    "DT-113-1": "FULFIL_CAP_REQUEST",   # old "stop calling me" superseded by a newer request
}
EXPECTED_SIGNALS = {
    "MT-101": {"capacity_overload", "positive_volume"},
    "MT-102": {"explicit_cap_request", "broken_link"},
    "MT-103": {"merchant_opt_out"},
    "MT-104": {"positive_volume"},
    "MT-105": {"wants_price_call"},
    "MT-106": {"already_auto_topup"},
    "MT-107": set(),
    "MT-108": {"customer_capacity_pain"},
    "MT-109": {"explicit_cap_request"},
    "MT-110": set(),
    "MT-111": {"explicit_cap_request", "prefers_no_calls"},
    "MT-112": {"phishing_concern"},
    "MT-113": {"explicit_cap_request", "prefers_no_calls"},
    "MT-114": {"alerts_opt_out"},
}


def run_cli(args):
    err = io.StringIO()
    with redirect_stderr(err):
        rc = detector.main([str(a) for a in args])
    return rc, err.getvalue()


class OfflineCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name) / "out.json"

    def tearDown(self):
        self.tmp.cleanup()

    def run_fixture(self, *extra):
        with no_network() as attempts:
            rc, _ = run_cli(["--input", FIXTURE, "--output", self.out, "--offline", *extra])
        self.assertEqual(rc, 0)
        self.assertEqual(attempts, [], "offline run attempted network access")
        return json.loads(self.out.read_text(encoding="utf-8"))

    def test_offline_fixture_actions(self):
        doc = self.run_fixture()
        self.assertEqual(doc["schema_version"], "1.0")
        self.assertEqual(doc["mode"], "offline")
        self.assertEqual(doc["as_of"], "2026-11-10")
        got = {d["deal_id"]: d["action"] for d in doc["decisions"]}
        self.assertEqual(got, EXPECTED_ACTIONS)
        prios = [d["priority_score"] for d in doc["decisions"]]
        self.assertEqual(prios, sorted(prios, reverse=True))

    def test_offline_fixture_signals(self):
        doc = self.run_fixture()
        got = {m["merchant_id"]: set(m["active_signals"]) for m in doc["merchants"]}
        self.assertEqual(got, EXPECTED_SIGNALS)
        by_id = {m["merchant_id"]: m for m in doc["merchants"]}
        self.assertEqual(by_id["MT-102"]["signals"]["explicit_cap_request_qty"], 30)
        self.assertEqual(by_id["MT-111"]["signals"]["explicit_cap_request_qty"], 25)
        self.assertEqual(by_id["MT-113"]["signals"]["explicit_cap_request_qty"], 35)
        self.assertTrue(any("superseded" in w for w in by_id["MT-113"]["warnings"]))

    def test_hygiene_is_reported(self):
        doc = self.run_fixture()
        m101 = next(m for m in doc["merchants"] if m["merchant_id"] == "MT-101")
        notes = m101["hygiene"]["rep_notes"]
        self.assertEqual(notes["replay_duplicates_dropped"], 1)
        self.assertEqual(notes["truncated"], 1)
        self.assertEqual(notes["mojibake_fixed"], 2)
        self.assertEqual(notes["rep_id_backfilled"], 1)
        self.assertEqual(m101["truncated_note_ids"], ["NT-1013"])
        self.assertTrue(any("partial" in w for w in m101["warnings"]))
        trunc_quotes = [q for q in m101["quotes"] if q["record_id"] == "NT-1013"]
        self.assertTrue(trunc_quotes and all(q["is_truncated"] for q in trunc_quotes))
        m102 = next(m for m in doc["merchants"] if m["merchant_id"] == "MT-102")
        self.assertEqual(m102["auto_reply_ids_dropped"], ["DRT-1021"])
        # the mojibake is repaired in the quote the rep will read
        self.assertIn("She's fully booked till January and said don't raise the cap", m101["quotes"][0]["text"])

    def test_every_quote_is_an_exact_substring_of_its_cleaned_source(self):
        doc = self.run_fixture()
        texts = {}
        for m in load_fixture()["merchants"]:
            for src, (id_key, _, text_key) in detector.SOURCE_FIELDS.items():
                for r in m.get(src, []):
                    texts[r[id_key]] = th.clean_text(r[text_key])
        n = 0
        for m in doc["merchants"]:
            for q in m["quotes"]:
                n += 1
                self.assertIn(q["text"], texts[q["record_id"]])
        for d in doc["decisions"]:
            for q in d["supporting_quotes"]:
                self.assertIn(q["text"], texts[q["record_id"]])
        self.assertGreater(n, 10)

    def test_output_is_deterministic(self):
        a = self.run_fixture()
        b = self.run_fixture()
        self.assertEqual(a, b)

    def test_as_of_override_changes_recency(self):
        doc = self.run_fixture("--as-of", "2026-06-05")  # the "make it 60" reply is fresh at this date
        m112 = next(m for m in doc["merchants"] if m["merchant_id"] == "MT-112")
        self.assertEqual(m112["signals"]["explicit_cap_request_qty"], 60)

    def test_flag_conflicts_exit_2(self):
        for argv in (["--offline", "--mode", "llm"], ["--write-llm-cache", "x.json"]):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
                detector.main(["--input", str(FIXTURE), "--output", str(self.out), *argv])
            self.assertEqual(cm.exception.code, 2)

    def test_llm_mode_without_key_refuses_before_any_network(self):
        env = {k: v for k, v in os.environ.items() if k not in ("GROUPON_API_KEY", "LLM_BASE_URL", "SANDBOX_BASE_URL")}
        with mock.patch.dict(os.environ, env, clear=True), no_network() as attempts, self.assertRaises(SystemExit) as cm:
            detector.main(["--input", str(FIXTURE), "--output", str(self.out), "--mode", "llm"])
        self.assertIn("GROUPON_API_KEY", str(cm.exception.code))
        self.assertEqual(attempts, [])
        self.assertFalse(self.out.exists())


class NetworkKillSwitchTests(unittest.TestCase):
    def test_sockets_blocked_inside_and_restored_after(self):
        before = socket.socket
        with detector.network_disabled():
            with self.assertRaises(detector.NetworkBlockedError):
                socket.socket()
            with self.assertRaises(detector.NetworkBlockedError):
                socket.create_connection(("example.com", 443))
            with self.assertRaises(detector.NetworkBlockedError):
                socket.getaddrinfo("example.com", 443)
        self.assertIs(socket.socket, before)

    def test_offline_mode_blocks_a_transport_that_tries_the_network(self):
        # Even if something in the offline path tried to open a connection, the kill-switch stops it
        # before any packet is sent, and loudly: NetworkBlockedError is not an OSError, so neither
        # urllib nor the LLM fallback can swallow it as an ordinary network failure.
        with detector.network_disabled(), self.assertRaises(detector.NetworkBlockedError):
            llm.urllib_transport("POST", "http://127.0.0.1:9/v1/messages", {}, b"{}", 1.0)
        self.assertFalse(issubclass(detector.NetworkBlockedError, OSError))


class SubprocessCliTests(unittest.TestCase):
    """The exact command the reviewers run, in a fresh interpreter."""

    def test_python_dash_m_offline_with_socket_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out.json"
            prelude = (
                "import os, socket, sys\n"
                "class _G(socket.socket):\n"
                "    def __init__(self, *a, **k): os._exit(97)\n"
                "def _g(*a, **k): os._exit(97)\n"
                "socket.socket = _G; socket.create_connection = _g; socket.getaddrinfo = _g\n"
                f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
                f"sys.argv = ['src.detector', '--input', {str(FIXTURE)!r}, '--output', {str(out)!r}, '--offline']\n"
                "import runpy\n"
                "runpy.run_module('src.detector', run_name='__main__', alter_sys=True)\n"
            )
            env = {k: v for k, v in os.environ.items() if k != "GROUPON_API_KEY"}
            p = subprocess.run([sys.executable, "-c", prelude], cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=120)
            self.assertNotEqual(p.returncode, 97, "network access attempted")
            self.assertEqual(p.returncode, 0, p.stderr)
            doc = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual({d["deal_id"]: d["action"] for d in doc["decisions"]}, EXPECTED_ACTIONS)

    def test_python_dash_m_plain(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out.json"
            env = {k: v for k, v in os.environ.items() if k != "GROUPON_API_KEY"}
            p = subprocess.run([sys.executable, "-m", "src.detector", "--input", str(FIXTURE), "--output", str(out), "--offline"],
                               cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("offline: 14 merchants, 13 decisions", p.stderr)


class DemandSignalTests(unittest.TestCase):
    def signals(self, text, source="rep_notes"):
        doc, _ = detector.analyse([{"merchant_id": "M1", source: [{"text": text}]}])
        return doc["merchants"][0]["signals"]

    def test_busy_rep_notes_mean_demand(self):
        for text in ("rammed", "merchant rammed", "full", "place is full", "they're absolutely full"):
            with self.subTest(text=text):
                signals = self.signals(text)
                self.assertTrue(signals["positive_volume"])
                self.assertFalse(signals["capacity_overload"])

    def test_explicit_capacity_problem_wins_over_demand_shorthand(self):
        for text in ("cust tried 3 times, fully booked", "rammed, can't cope", "stop sending",
                     "overwhelmed", "place is full, turning customers away", "full till January"):
            with self.subTest(text=text):
                signals = self.signals(text)
                self.assertTrue(signals["capacity_overload"])
                self.assertFalse(signals["positive_volume"])

    def test_negation_and_unrelated_uses(self):
        for text in ("not rammed", "not full", "full refund", "stop sending emails", "stop sending more emails"):
            with self.subTest(text=text):
                signals = self.signals(text)
                self.assertFalse(signals["positive_volume"])
                self.assertFalse(signals["capacity_overload"])

    def test_review_needs_explicit_booking_failure(self):
        signals = self.signals("Place was rammed", "reviews")
        self.assertFalse(signals["positive_volume"])
        self.assertFalse(signals["capacity_overload"])
        for text in ("Tried 3 times, fully booked", "They can't cope", "They turned us away"):
            with self.subTest(text=text):
                self.assertTrue(self.signals(text, "reviews")["capacity_overload"])


class UnseenInputTests(unittest.TestCase):
    """Inputs the detector has never seen, in the other supported shapes."""

    FLAT = {
        "as_of": "2026-12-01",
        "merchants": [
            {"merchant_id": "MZ-1", "merchant_name": "Unseen Cafe", "category": "Food & Drink", "size_band": "A", "rep_id": "R1", "do_not_contact": 0},
            {"merchant_id": "MZ-2", "merchant_name": "Unseen Spa", "category": "Health & Beauty", "size_band": "B", "rep_id": "R2", "do_not_contact": "1.0"},
        ],
        "deal_alert_replies": [
            {"reply_id": "X1", "merchant_id": "MZ-1", "received_at": "2026-11-28T09:00:00Z", "text": "Bump the cap up to 80 pls, weekends are rammed but we've hired more staff"},
            {"reply_id": "X2", "merchant_id": "MZ-1", "received_at": "2026-11-29T09:00:00Z", "text": "Auto-reply: I am on annual leave until 3 December."},
            {"reply_id": "X3", "merchant_id": "MZ-2", "received_at": "2026-11-20T09:00:00Z", "text": "We canâ€™t fit anyone else in before Christmas, sorry"},
        ],
        "rep_notes": [
            {"note_id": "Y1", "merchant_id": "MZ-2", "rep_id": "", "created_at": "2024-02-02 10:00:00", "text": "Owner keen to do more, lovely chat."},
        ],
        "reviews": [{"review_id": "Z1", "merchant_id": "MZ-2", "created_at": "2026-11-15", "rating": 1, "text": "Never got a slot, total waste."}],
        "refunds": [],
        "sold_out_deals": [
            {"deal_id": "DZ-1", "merchant_id": "MZ-1", "cap": 50, "merchant_refund_rate_90d": 0.05, "has_active_auto_replenish": "0"},
            {"deal_id": "DZ-2", "merchant_id": "MZ-2", "cap": 25, "has_active_auto_replenish": "0"},
        ],
    }

    def test_flat_tables_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            inp, out = Path(tmp) / "in.json", Path(tmp) / "out.json"
            inp.write_text("﻿" + json.dumps(self.FLAT, ensure_ascii=False), encoding="utf-8")  # with a BOM
            with no_network() as attempts:
                rc, _ = run_cli(["--input", inp, "--output", out, "--offline"])
            self.assertEqual((rc, attempts), (0, []))
            doc = json.loads(out.read_text(encoding="utf-8"))
        m = {x["merchant_id"]: x for x in doc["merchants"]}
        self.assertEqual(m["MZ-1"]["signals"]["explicit_cap_request_qty"], 80)
        self.assertFalse(m["MZ-1"]["signals"]["capacity_overload"])  # request in the same message wins
        self.assertEqual(m["MZ-1"]["auto_reply_ids_dropped"], ["X2"])
        self.assertTrue(m["MZ-2"]["signals"]["capacity_overload"])
        self.assertTrue(m["MZ-2"]["signals"]["customer_capacity_pain"])
        self.assertEqual(m["MZ-2"]["hygiene"]["rep_notes"]["rep_id_backfilled"], 1)
        actions = {d["deal_id"]: d["action"] for d in doc["decisions"]}
        self.assertEqual(actions, {"DZ-1": "FULFIL_CAP_REQUEST", "DZ-2": "SKIP_DNC_OR_OPTOUT"})

    def test_csv_directory_with_bom(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "pack"
            d.mkdir()
            tables = {
                "merchants": [{"merchant_id": "MC-1", "merchant_name": "CSV Bistro", "category": "Food & Drink",
                               "region": "North", "city": "York", "size_band": "B", "rep_id": "R5", "joined": "2020-01-01", "do_not_contact": "0"}],
                "deal_alert_replies": [{"reply_id": "C1", "merchant_id": "MC-1", "received_at": "2026-11-01 10:00:00",
                                        "text": "Not bothered about the link, just make it 20 pls"}],
                "rep_notes": [{"note_id": "C2", "merchant_id": "MC-1", "rep_id": "", "created_at": "2024-05-05 10:00:00",
                               "text": "theyâ€™re keen, wants more bookings"}],
            }
            for name, rows in tables.items():
                with open(d / f"{name}.csv", "w", encoding="utf-8-sig", newline="") as f:
                    w = csv.DictWriter(f, fieldnames=list(rows[0]))
                    w.writeheader()
                    w.writerows(rows)
            out = Path(tmp) / "out.json"
            with no_network() as attempts:
                rc, _ = run_cli(["--input", d, "--output", out, "--offline", "--as-of", "2026-11-10"])
            self.assertEqual((rc, attempts), (0, []))
            doc = json.loads(out.read_text(encoding="utf-8"))
        m = doc["merchants"][0]
        self.assertEqual(m["merchant_id"], "MC-1")
        self.assertEqual(m["signals"]["explicit_cap_request_qty"], 20)
        self.assertFalse(m["signals"]["broken_link"])
        self.assertEqual(m["hygiene"]["rep_notes"]["rep_id_backfilled"], 1)


# ----------------------------------------------------------------------------- LLM mode (mocked)
def records_for(text, source="deal_alert_replies", rid="R1", date="2026-11-05", truncated=False):
    return [Record(source=source, record_id=rid, merchant_id="M1", date=date, text=th.clean_text(text), is_truncated=truncated)]


def llm_output(quotes=(), **signals):
    sig = {n: False for n in llm.BOOL_SIGNALS}
    sig.update({"explicit_cap_request_qty": None, "explicit_cap_request_multiplier": None})
    sig.update(signals)
    return {"signals": sig, "quotes": list(quotes)}


def api_response(data, stop_reason="end_turn", extra_blocks=()):
    return {"id": "msg_test", "type": "message", "role": "assistant", "model": "claude-sonnet-5-5",
            "content": [*extra_blocks, {"type": "text", "text": json.dumps(data)}], "stop_reason": stop_reason,
            "usage": {"input_tokens": 1000, "output_tokens": 200}}


class FakeTransport:
    """Scripted HTTP transport: records requests, never touches the network."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def __call__(self, method, url, headers, body, timeout):
        self.requests.append({"method": method, "url": url, "headers": dict(headers), "body": json.loads(body)})
        status, hdrs, payload = self.responses.pop(0)
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        return status, hdrs, raw


def client(transport, **kw):
    settings = llm.LLMSettings(base_url="https://gateway.invalid/api/sandbox/v1/llm", api_key="sk-test-not-real", **kw)
    sleeps = []
    c = llm.LLMClient(settings, transport=transport, sleep=sleeps.append, clock=lambda: 0.0)
    return c, sleeps


class LlmRequestTests(unittest.TestCase):
    def test_request_shape_sonnet(self):
        headers, body = llm.build_request(llm.LLMSettings(base_url="x", api_key="k"), {"merchant_id": "M1", "records": []})
        self.assertEqual(body["model"], "claude-sonnet-5-5")
        self.assertEqual(body["thinking"], {"type": "between_tools"})  # sonnet-5-5 rejects {"type": "disabled"}
        self.assertEqual(body["output_config"]["format"]["type"], "json_schema")
        self.assertEqual(body["output_config"]["format"]["schema"], llm.OUTPUT_SCHEMA)
        self.assertEqual(body["fallbacks"], "default")
        self.assertEqual(headers["anthropic-beta"], llm.FALLBACK_BETA)
        self.assertEqual(headers["anthropic-version"], "2026-10-21")
        self.assertNotIn("temperature", body)

    def test_request_shape_haiku_disables_thinking(self):
        headers, body = llm.build_request(llm.LLMSettings(base_url="x", api_key="k", model="claude-haiku-5-5"), {})
        self.assertEqual(body["thinking"], {"type": "disabled"})
        self.assertNotIn("fallbacks", body)
        self.assertNotIn("anthropic-beta", headers)

    def test_thinking_override_and_key_never_in_repr(self):
        s = llm.LLMSettings(base_url="x", api_key="sk-secret-123", thinking={"type": "disabled"})
        self.assertEqual(llm.build_request(s, {})[1]["thinking"], {"type": "disabled"})
        self.assertNotIn("sk-secret-123", repr(s))
        self.assertNotIn("sk-secret-123", json.dumps(llm.build_request(s, {})[1]))

    def test_url(self):
        c, _ = client(FakeTransport([]))
        self.assertEqual(c.url, "https://gateway.invalid/api/sandbox/v1/llm/v1/messages")


class LlmParserTests(unittest.TestCase):
    def test_valid_end_turn(self):
        data = llm_output([{"signal": "wants_price_call", "record_id": "R1", "text": "call me"}], wants_price_call=True)
        resp = api_response(data, extra_blocks=[{"type": "thinking", "thinking": ""}])
        self.assertEqual(llm.parse_response(resp), data)

    def test_max_tokens_is_not_parsed(self):
        data = llm_output()  # even a complete-looking JSON body must not be trusted
        with self.assertRaises(llm.LLMStopReasonError) as cm:
            llm.parse_response(api_response(data, stop_reason="max_tokens"))
        self.assertEqual(cm.exception.stop_reason, "max_tokens")
        self.assertEqual(cm.exception.code, "stop_reason_max_tokens")

    def test_refusal_and_unknown_stop_reasons(self):
        for stop in ("refusal", "pause_turn", None):
            with self.subTest(stop=stop), self.assertRaises(llm.LLMStopReasonError):
                llm.parse_response(api_response(llm_output(), stop_reason=stop))

    def test_invalid_json_and_schema(self):
        bad = {"stop_reason": "end_turn", "content": [{"type": "text", "text": '{"signals": {'}]}
        with self.assertRaises(llm.LLMError) as cm:
            llm.parse_response(bad)
        self.assertEqual(cm.exception.code, "invalid_json")
        wrong = llm_output()
        wrong["signals"]["merchant_opt_out"] = "yes"
        with self.assertRaises(llm.LLMError) as cm:
            llm.parse_response(api_response(wrong))
        self.assertEqual(cm.exception.code, "schema")
        with self.assertRaises(llm.LLMError):
            llm.parse_response({"stop_reason": "end_turn", "content": []})


class QuoteVerificationTests(unittest.TestCase):
    TEXT = "Link keeps timing out on my phone, can you just make it 30 please. Weâ€™re rammed on Fridays though!"

    def test_hallucinated_quote_rejected_and_signal_dropped(self):
        data = llm_output([{"signal": "explicit_cap_request", "record_id": "R1", "text": "please raise it to 50"}],
                          explicit_cap_request_qty=50)
        ev, rejected, warnings = llm.verify_llm_output(data, records_for(self.TEXT))
        self.assertEqual(ev, [])
        self.assertEqual(rejected[0]["reason"], "not_found_in_source")
        self.assertTrue(any("not found in any verified quote" in w for w in warnings))

    def test_case_whitespace_and_curly_quote_variants_verify_to_source_text(self):
        data = llm_output([
            {"signal": "explicit_cap_request", "record_id": "R1", "text": "CAN YOU JUST   make it 30"},
            {"signal": "capacity_overload", "record_id": "R1", "text": "We’re rammed on Fridays"},
        ], explicit_cap_request_qty=30, capacity_overload=True)
        ev, rejected, _ = llm.verify_llm_output(data, records_for(self.TEXT))
        self.assertEqual(rejected, [])
        texts = {e.quote.signal: e.quote.text for e in ev}
        self.assertEqual(texts["explicit_cap_request"], "can you just make it 30")  # the source's own characters
        self.assertEqual(texts["capacity_overload"], "We're rammed on Fridays")
        self.assertEqual([e.qty for e in ev if e.quote.signal == "explicit_cap_request"], [30])

    def test_qty_must_appear_in_a_verified_quote(self):
        data = llm_output([{"signal": "explicit_cap_request", "record_id": "R1", "text": "can you just make it 30"}],
                          explicit_cap_request_qty=45)
        ev, _, warnings = llm.verify_llm_output(data, records_for(self.TEXT))
        self.assertEqual(ev, [])
        self.assertTrue(any("45" in w for w in warnings))

    def test_wrong_record_id_corrected_when_unambiguous(self):
        data = llm_output([{"signal": "broken_link", "record_id": "nope", "text": "Link keeps timing out"}], broken_link=True)
        ev, rejected, warnings = llm.verify_llm_output(data, records_for(self.TEXT))
        self.assertEqual((len(ev), rejected), (1, []))
        self.assertEqual(ev[0].quote.record_id, "R1")
        self.assertTrue(any("corrected" in w for w in warnings))

    def test_signal_true_without_quote_and_quote_for_false_signal(self):
        data = llm_output([{"signal": "phishing_concern", "record_id": "R1", "text": "Link keeps timing out"}],
                          merchant_opt_out=True)
        ev, rejected, warnings = llm.verify_llm_output(data, records_for(self.TEXT))
        self.assertEqual(ev, [])
        self.assertEqual(rejected[0]["reason"], "signal_not_set")
        self.assertTrue(any("merchant_opt_out=true without a verifiable quote" in w for w in warnings))

    def test_source_scoping(self):
        data = llm_output([{"signal": "explicit_cap_request", "record_id": "N1", "text": "make it 30"}], explicit_cap_request_qty=30)
        ev, rejected, _ = llm.verify_llm_output(data, records_for("Owner said make it 30 next time", source="rep_notes", rid="N1"))
        self.assertEqual(ev, [])
        self.assertEqual(rejected[0]["reason"], "signal_not_allowed_from_rep_notes")

    def test_ellipsis_and_quote_marks_stripped_but_mid_ellipsis_rejected(self):
        ok = llm_output([{"signal": "broken_link", "record_id": "R1", "text": '"...keeps timing out on my phone..."'}], broken_link=True)
        self.assertEqual(len(llm.verify_llm_output(ok, records_for(self.TEXT))[0]), 1)
        bad = llm_output([{"signal": "broken_link", "record_id": "R1", "text": "Link keeps ... my phone"}], broken_link=True)
        self.assertEqual(llm.verify_llm_output(bad, records_for(self.TEXT))[0], [])


class LlmClientTests(unittest.TestCase):
    OK = (200, {}, api_response(llm_output()))

    def test_429_honours_retry_after(self):
        t = FakeTransport([(429, {"retry-after": "3"}, {"error": {"type": "rate_limit_error"}}), self.OK])
        c, sleeps = client(t, rate_per_s=0)
        resp = c.create({"merchant_id": "M1"})
        self.assertEqual(resp["stop_reason"], "end_turn")
        self.assertEqual(sleeps, [3.0])
        self.assertEqual(c.calls, 2)
        self.assertEqual((c.input_tokens, c.output_tokens), (1000, 200))

    def test_retry_cannot_bypass_call_limit(self):
        c, _ = client(FakeTransport([(503, {}, b""), self.OK]), max_calls=1)
        with self.assertRaises(llm.LLMBudgetExceeded):
            c.create({})
        self.assertEqual(c.calls, 1)

    def test_529_and_5xx_backoff_without_header(self):
        t = FakeTransport([(529, {}, b""), (503, {}, b""), self.OK])
        c, sleeps = client(t, rate_per_s=0)
        c.create({})
        self.assertEqual(sleeps, [1.0, 2.0])

    def test_retry_after_too_long_gives_up(self):
        t = FakeTransport([(429, {"retry-after": "600"}, b"")])
        c, _ = client(t, rate_per_s=0)
        with self.assertRaises(llm.LLMError) as cm:
            c.create({})
        self.assertEqual(cm.exception.code, "http_429")

    def test_non_retryable_error(self):
        t = FakeTransport([(400, {}, {"error": {"type": "invalid_request_error", "message": "bad thinking"}})])
        c, sleeps = client(t)
        with self.assertRaises(llm.LLMError) as cm:
            c.create({})
        self.assertEqual(cm.exception.code, "http_400")
        self.assertIn("bad thinking", str(cm.exception))
        self.assertEqual(sleeps, [])

    def test_retry_after_parsing(self):
        self.assertEqual(llm.parse_retry_after("2.5"), 2.5)
        self.assertIsNone(llm.parse_retry_after(None))
        self.assertIsNone(llm.parse_retry_after("soon"))
        self.assertAlmostEqual(llm.parse_retry_after("Thu, 01 Jan 1970 00:00:10 GMT", now=4.0), 6.0)

    def test_budget_guards(self):
        c, _ = client(FakeTransport([self.OK, self.OK]), max_calls=1, rate_per_s=0)
        c.create({})
        with self.assertRaises(llm.LLMBudgetExceeded):
            c.create({})
        c, _ = client(FakeTransport([self.OK, self.OK]), budget_usd=0.001, rate_per_s=0)
        c.create({})  # 1000 in + 200 out on sonnet-5-5 = $0.004
        self.assertAlmostEqual(c.spent_usd, 0.004)
        with self.assertRaises(llm.LLMBudgetExceeded):
            c.create({})

    def test_rate_limiter(self):
        now = [0.0]
        sleeps = []
        c = llm.LLMClient(llm.LLMSettings(base_url="x", api_key="k", rate_per_s=2.0), transport=FakeTransport([self.OK, self.OK]),
                          sleep=sleeps.append, clock=lambda: now[0])
        c.create({})
        now[0] = 0.1
        c.create({})
        self.assertEqual(len(sleeps), 1)
        self.assertAlmostEqual(sleeps[0], 0.4)


class LlmModeEndToEndTests(unittest.TestCase):
    """analyse(mode='llm') with a scripted transport: no network, full parse/verify/merge path."""

    def scripted(self, payload):
        mid = payload["merchant_id"]
        if mid == "MT-102":  # good output with a cap request
            text = next(r["text"] for r in payload["records"] if r["record_id"] == "DRT-1022")
            assert "make it 30" in text
            return api_response(llm_output([{"signal": "explicit_cap_request", "record_id": "DRT-1022", "text": "make it 30"}],
                                           explicit_cap_request_qty=30))
        if mid == "MT-104":  # truncated by max_tokens -> rules fallback
            return api_response(llm_output(), stop_reason="max_tokens")
        if mid == "MT-107":  # hallucinated upside quote -> rejected
            return api_response(llm_output([{"signal": "positive_volume", "record_id": "RVT-1071", "text": "we want loads more vouchers"}],
                                           positive_volume=True))
        if mid == "MT-103":  # model misses the opt-out: rules OR it back in (safety signal)
            return api_response(llm_output())
        return api_response(llm_output())

    def run_llm(self):
        def transport(method, url, headers, body, timeout):
            payload_text = json.loads(body)["messages"][0]["content"]
            payload = json.loads(payload_text.split("<records>\n", 1)[1].rsplit("\n</records>", 1)[0])
            self.bodies.append(json.loads(body))
            return 200, {}, json.dumps(self.scripted(payload)).encode()

        self.bodies = []
        c, _ = client(transport, rate_per_s=0)
        _, bundles = detector.load_input(FIXTURE)
        with no_network() as attempts:
            doc, cache = detector.analyse(bundles, mode="llm", as_of="2026-11-10", llm_client=c)
        self.assertEqual(attempts, [])
        return doc, cache, c

    def test_llm_mode_paths(self):
        doc, cache, c = self.run_llm()
        m = {x["merchant_id"]: x for x in doc["merchants"]}
        self.assertEqual(m["MT-102"]["extraction"]["engine"], "llm")
        self.assertEqual(m["MT-102"]["signals"]["explicit_cap_request_qty"], 30)
        self.assertEqual(m["MT-104"]["extraction"]["llm_error"], "stop_reason_max_tokens")
        self.assertTrue(m["MT-104"]["signals"]["positive_volume"])  # rules result kept
        self.assertFalse(m["MT-107"]["signals"]["positive_volume"])
        self.assertEqual(m["MT-107"]["extraction"]["rejected_llm_quotes"][0]["reason"], "not_found_in_source")
        self.assertTrue(m["MT-103"]["signals"]["merchant_opt_out"])
        actions = {d["deal_id"]: d["action"] for d in doc["decisions"]}
        self.assertEqual(actions["DT-102-1"], "FULFIL_CAP_REQUEST")
        self.assertEqual(actions["DT-103-1"], "SKIP_DNC_OR_OPTOUT")
        # every request disabled thinking the way sonnet-5-5 accepts and asked for JSON-schema output
        self.assertTrue(self.bodies and all(b["thinking"] == {"type": "between_tools"} for b in self.bodies))
        self.assertTrue(all(b["output_config"]["format"]["type"] == "json_schema" for b in self.bodies))
        self.assertNotIn("MT-104", cache)
        self.assertIn("MT-102", cache)
        # OOO reply never reaches the model
        self.assertFalse(any("Out of office" in b["messages"][0]["content"] for b in self.bodies))

    def test_offline_replay_of_llm_cache(self):
        _, cache, _ = self.run_llm()
        with tempfile.TemporaryDirectory() as tmp:
            cache_path, out = Path(tmp) / "c.llm_cache.json", Path(tmp) / "out.json"
            cache_path.write_text(json.dumps({"schema_version": "1.0", "entries": cache}), encoding="utf-8")
            with no_network() as attempts:
                rc, _ = run_cli(["--input", FIXTURE, "--output", out, "--offline", "--llm-cache", cache_path])
            self.assertEqual((rc, attempts), (0, []))
            doc = json.loads(out.read_text(encoding="utf-8"))
            m = {x["merchant_id"]: x for x in doc["merchants"]}
            self.assertEqual(m["MT-102"]["extraction"]["engine"], "llm_cache")
            self.assertEqual(m["MT-104"]["extraction"]["engine"], "rules")
            # a stale cache entry (input changed) is ignored, not trusted
            stale = {k: {**v, "input_sha256": "0" * 64} for k, v in cache.items()}
            cache_path.write_text(json.dumps({"entries": stale}), encoding="utf-8")
            with no_network():
                run_cli(["--input", FIXTURE, "--output", out, "--offline", "--llm-cache", cache_path])
            m = {x["merchant_id"]: x for x in json.loads(out.read_text(encoding="utf-8"))["merchants"]}
            self.assertEqual(m["MT-102"]["extraction"]["engine"], "rules")
            self.assertTrue(any("stale" in w for w in m["MT-102"]["warnings"]))


if __name__ == "__main__":
    unittest.main()
