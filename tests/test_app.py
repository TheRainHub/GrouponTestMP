import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.cards import ROOT, build_cards, load_cards, read
from app.server import Desk, Handler, OUTCOMES, Sandbox
from tests._support import no_network


class AppTests(unittest.TestCase):
    def setUp(self):
        guard = no_network()
        self.attempts = guard.__enter__()
        self.addCleanup(guard.__exit__, None, None, None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "local_marks.jsonl"
        self.client = Mock(spec=Sandbox)
        self.client.mark.return_value = True
        self.desk = Desk(self.client, self.path)

    def tearDown(self):
        self.assertEqual(self.attempts, [])

    def request(self, method, path, data=None, origin="http://127.0.0.1:8000", mime="application/json"):
        # Run the real HTTP parser and dispatcher on in-memory streams, even for GET.
        body = json.dumps(data).encode() if data is not None else b""
        raw = (f"{method} {path} HTTP/1.0\r\nHost: 127.0.0.1:8000\r\nOrigin: {origin}\r\n"
               f"Content-Type: {mime}\r\nContent-Length: {len(body)}\r\n\r\n").encode() + body
        sock = Mock()
        sock.makefile.return_value = io.BytesIO(raw)
        output = io.BytesIO()
        sock.sendall.side_effect = output.write
        Handler(sock, ("127.0.0.1", 1), SimpleNamespace(desk=self.desk))
        headers, body = output.getvalue().split(b"\r\n\r\n", 1)
        return int(headers.split()[1]), json.loads(body) if b"application/json" in headers else body.decode()

    def test_assets_and_snapshot_only(self):
        for path, snippet in [("/", "Sold-Out Queue"), ("/desk.js", "Renee Walsh"), ("/style.css", "@media")]:
            status, text = self.request("GET", path)
            self.assertEqual(status, 200)
            self.assertIn(snippet, text)
        for path in ("/.env", "/../.env", "/api/marks", "/out/local_marks.jsonl"):
            self.assertEqual(self.request("GET", path)[0], 404)
        status, doc = self.request("GET", "/api/soldouts")
        self.assertEqual((status, doc["mode"], len(doc["cards"])), (200, "llm", 18))
        saved = read(ROOT / "data/llm_detector_results.json")
        self.assertEqual([x["deal_id"] for x in doc["cards"]], [x["deal_id"] for x in saved["decisions"]])
        self.assertTrue({"Renee Walsh", "Marcus Bell"} <= {x["rep_name"] for x in doc["cards"]})
        for card, expected in zip(doc["cards"], saved["decisions"]):
            self.assertTrue(all(card[key] == value for key, value in expected.items()))
            self.assertTrue(card["evidence"])
            self.assertTrue(all(q["source"] and q["date"] and q["text"] for q in card["evidence"]))
        self.assertEqual({c["merchant_id"] for c in doc["cards"] if any(q.get("historical") for q in c["evidence"])},
                         {"M10048", "M10658", "M11287"})
        self.assertEqual(sum(c["truncated"] for c in doc["cards"]), 2)
        self.client.mark.assert_not_called()

    def test_already_restocked_moves_only_flagged_deal_to_skips(self):
        bundle = read(ROOT / "data/today_and_eval_bundle.json")
        snapshot = read(ROOT / "analysis/today_soldouts_snapshot.json")
        results = read(ROOT / "data/llm_detector_results.json")
        before = {c["sold_out_id"]: c["action"] for c in self.desk.data["cards"]}
        sid = next(k for k, action in before.items() if action == "CALL")
        deal = next(d for m in bundle["merchants"] for d in m["sold_out_deals"] if d["sold_out_id"] == sid)
        row = next(r for r in snapshot["data"] if r["sold_out_id"] == sid)
        for record in (deal, row):
            record["already_restocked"] = True
            cards = build_cards(bundle, snapshot, results)
            del record["already_restocked"]
            actions = {c["sold_out_id"]: c["action"] for c in cards}
            self.assertEqual(actions, {**before, sid: "SKIP_ALREADY_RESTOCKED"})
            card = next(c for c in cards if c["sold_out_id"] == sid)
            self.assertEqual(card["reason_short"], "Already self-restocked via Deal Alert — no call needed")

    def test_self_contained_queue_escapes_saved_text(self):
        note = '</script><img src="https://example.test/"> £5 & café'
        self.desk.client = None
        self.desk.submit(dict(merchant_id="M11287", outcome="called_raised", note=note))
        status, page = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertNotIn("GROUPON_API_KEY", page)
        self.assertNotIn(note, page)
        self.assertNotIn('rel="stylesheet"', page)
        self.assertNotIn("<script src=", page)
        self.assertIn("Save Outcome", page)
        for filename in ("desk.js", "style.css"):
            self.assertIn((ROOT / "app" / filename).read_text(encoding="utf-8"), page)
        data = page.split('id="snapshot">', 1)[1].split("</script>", 1)[0]
        embedded = json.loads(data)
        api = self.request("GET", "/api/soldouts")[1]
        self.assertEqual(embedded["as_of"], api["as_of"])
        self.assertEqual(len(embedded["cards"]), len(api["cards"]))
        ranked = sorted(api["cards"], key=lambda c: -c["expected_net_gbp"])
        for card, original in zip(embedded["cards"], ranked):
            for key in ("merchant_id", "merchant_name", "deal_name", "rep_name", "action",
                        "evidence", "truncated", "warnings", "mark"):
                self.assertEqual(card[key], original[key])
        for internal in ('class="math"', "£ math", "Rep time", "Refund risk", "Band ",
                         "rep_time_cost_gbp", "expected_late_refund_risk_gbp", "expected_gross_gp_gbp",
                         "size_band", "expected_net_gbp", "Highest net first", "£3.84", "£6.54"):
            self.assertNotIn(internal, page)
        self.client.mark.assert_not_called()

    def test_book_includes_reviewed_follow_ups_and_respects_opt_outs(self):
        status, page = self.request("GET", "/?scope=book")
        self.assertEqual(status, 200)
        embedded = json.loads(page.split('id="snapshot">', 1)[1].split("</script>", 1)[0])
        status, book = self.request("GET", "/api/soldouts?scope=book")
        self.assertEqual(status, 200)
        self.assertEqual(book["cards"], embedded["book"])
        self.assertEqual(len(book["cards"]), 26)
        bundle = read(ROOT / "data/today_and_eval_bundle.json")
        self.assertCountEqual([c["merchant_id"] for c in book["cards"]],
                              [m["merchant_id"] for m in bundle["merchants"]])
        renee = {c["merchant_id"]: c for c in book["cards"] if c["rep_name"] == "Renee Walsh"}
        self.assertEqual({mid: c["action"] for mid, c in renee.items()}, {
            "M12909": "FOLLOW_UP", "M10444": "FOLLOW_UP",
            "M10001": "SKIP_DNC_OR_OPTOUT", "M10766": "SKIP_DNC_OR_OPTOUT"})
        self.assertIn("Tasha", renee["M10001"]["guidance"])
        self.assertEqual(renee["M10444"]["evidence"][0]["text"], "Sophie will have a think over the weekend")
        self.assertEqual([c["action"] for c in embedded["cards"] if c["rep_name"] == "Renee Walsh"],
                         ["SKIP_LOW_EV"])
        self.client.mark.assert_not_called()

    def test_book_outcomes_persist_across_scopes_without_expanding_today(self):
        self.desk.client = None
        for mid in ("M12909", "M10444"):
            data = dict(scope="book", merchant_id=mid, outcome="called_no_change")
            self.assertEqual(self.request("POST", "/api/marks", data)[0], 200)
        self.desk = Desk(None, self.path)
        today = self.request("GET", "/api/soldouts")[1]["cards"]
        book = self.request("GET", "/api/soldouts?scope=book")[1]["cards"]
        self.assertEqual(len(today), 18)
        self.assertEqual({c["merchant_id"] for c in today if c["mark"]}, {"M10444"})
        self.assertEqual({c["merchant_id"] for c in book if c["mark"]}, {"M10444", "M12909"})
        self.client.mark.assert_not_called()

    def test_missing_corrupt_or_partial_llm_file_falls_back(self):
        folder = self.path.parent
        for filename in ("analysis/today_soldouts_snapshot.json", "data/today_and_eval_bundle.json",
                         "data/offline_detector_results.json"):
            (folder / filename).parent.mkdir(exist_ok=True)
            shutil.copyfile(ROOT / filename, folder / filename)
        llm = Path("data/llm_detector_results.json")
        partial = read(ROOT / llm)
        partial["merchants"].pop()
        corrupt = read(ROOT / llm)
        corrupt["merchants"][0]["signals"] = {}
        for content in (None, "{", json.dumps(partial), json.dumps(corrupt)):
            if content:
                (folder / llm).write_text(content, encoding="utf-8")
            doc = load_cards(folder)
            self.assertEqual((doc["mode"], len(doc["cards"])), ("offline", 18))

    def test_mark_each_outcome_and_reload_latest(self):
        for outcome in OUTCOMES:
            data = dict(merchant_id="M11287", outcome=outcome, note=" café ")
            status, result = self.request("POST", "/api/marks", data)
            self.assertEqual(status, 200)
            self.assertTrue(result["synced"])
            self.client.mark.assert_called_with("M11287", outcome, "café")
        self.assertEqual(len(self.path.read_text().splitlines()), len(OUTCOMES))
        self.desk = Desk(None, self.path)
        _, doc = self.request("GET", "/api/soldouts")
        self.assertEqual([c["mark"] for c in doc["cards"] if c["mark"]], [result["mark"]])

    def test_unavailable_sandbox_still_records_locally(self):
        self.client.mark.side_effect = TimeoutError
        data = dict(merchant_id="M11287", outcome="called_raised")
        for client in (self.client, None):
            self.desk.client = client
            status, result = self.request("POST", "/api/marks", data)
            self.assertEqual((status, result["synced"]), (200, False))
            self.assertEqual(self.desk.latest["M11287"], result["mark"])
        with patch.object(Path, "open", side_effect=PermissionError):
            self.desk.client = self.client
            self.assertEqual(self.request("POST", "/api/marks", data)[0], 500)
        self.client.mark.assert_called_once()

    def test_bad_requests_have_no_effects(self):
        data = dict(merchant_id="M11287", outcome="called_raised")
        for bad in ([], {}, dict(data, merchant_id="M10001"), dict(data, outcome="other"),
                    dict(data, note=42), dict(data, note="x" * 241)):
            self.assertEqual(self.request("POST", "/api/marks", bad)[0], 400)
        for options, status in [({"origin": "http://example.test"}, 403), ({"mime": "text/plain"}, 415)]:
            self.assertEqual(self.request("POST", "/api/marks", data, **options)[0], status)
        self.assertFalse(self.path.exists())
        self.client.mark.assert_not_called()
