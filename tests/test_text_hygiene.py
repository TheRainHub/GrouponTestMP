import unittest

from src import text_hygiene as th


class MojibakeTests(unittest.TestCase):
    def test_right_single_quote(self):
        self.assertEqual(th.fix_mojibake("theyâ€™d"), "they’d")
        self.assertEqual(th.clean_text("Quiet in January so theyâ€™d do 2-for-1"), "Quiet in January so they'd do 2-for-1")
        self.assertEqual(th.clean_text("donâ€™t raise"), "don't raise")

    def test_pound_sign(self):
        self.assertEqual(th.fix_mojibake("Â£45 a head"), "£45 a head")
        self.assertEqual(th.clean_text("We charge Â£45 now"), "We charge £45 now")

    def test_double_quotes_including_dropped_third_byte(self):
        self.assertEqual(th.clean_text("â€œHelloâ€\x9d there"), '"Hello" there')
        # exporters often drop the undefined 0x9D byte, leaving a bare "â€"
        self.assertEqual(th.clean_text("â€œHelloâ€ there"), '"Hello" there')

    def test_dashes_and_ellipsis(self):
        self.assertEqual(th.clean_text("en â€“ dash â€” em"), "en - dash - em")
        self.assertEqual(th.clean_text("wait for itâ€¦"), "wait for it...")

    def test_emoji_and_accents(self):
        self.assertEqual(th.fix_mojibake("ðŸ˜‚ lol"), "😂 lol")
        self.assertEqual(th.fix_mojibake("cafÃ©"), "café")

    def test_double_encoded(self):
        self.assertEqual(th.fix_mojibake("itÃ¢â‚¬â„¢s"), "it’s")

    def test_valid_utf8_is_untouched(self):
        for s in ["café", "pâté and naïve", "£5 off", "😂 ok", "Zoë", "don’t", "Ångström", "100% sure", "â la carte"]:
            with self.subTest(s=s):
                self.assertEqual(th.fix_mojibake(s), s)
                self.assertFalse(th.has_mojibake(s))

    def test_has_mojibake(self):
        self.assertTrue(th.has_mojibake("theyâ€™d"))
        self.assertTrue(th.has_mojibake("Â£10"))
        self.assertFalse(th.has_mojibake(""))
        self.assertFalse(th.has_mojibake(None))

    def test_clean_text_whitespace_controls_and_none(self):
        self.assertEqual(th.clean_text("  a\n\tb  c\x07 "), "a b c")
        self.assertEqual(th.clean_text("﻿hello​"), "hello")
        self.assertEqual(th.clean_text(None), "")
        self.assertEqual(th.clean_text(42), "42")


class QuoteMatchTests(unittest.TestCase):
    def test_case_whitespace_and_punctuation_insensitive(self):
        src = th.clean_text("Dont raise it   we canâ€™t cope.")
        self.assertTrue(th.quote_in_text("we CAN’T  cope", src))
        self.assertTrue(th.quote_in_text("dont raise it we can't cope.", src))
        self.assertFalse(th.quote_in_text("we cannot cope", src))
        self.assertFalse(th.quote_in_text("", src))


class TruncationTests(unittest.TestCase):
    def test_exactly_500_is_truncated(self):
        self.assertTrue(th.is_truncated("x" * 500))
        self.assertFalse(th.is_truncated("x" * 499))
        self.assertFalse(th.is_truncated("x" * 501))
        self.assertFalse(th.is_truncated(None))
        self.assertFalse(th.is_truncated(""))

    def test_measured_on_raw_text_not_cleaned(self):
        raw = ("theyâ€™d " * 100)[:500]  # 500 raw chars; much shorter once repaired
        self.assertTrue(th.is_truncated(raw))
        self.assertLess(len(th.clean_text(raw)), 500)

    def test_prepare_rep_notes_flags_partial_notes(self):
        notes = [
            {"note_id": "N1", "merchant_id": "M1", "rep_id": "R1", "created_at": "2026-01-01 10:00:00", "text": "a" * 500},
            {"note_id": "N2", "merchant_id": "M1", "rep_id": "R1", "created_at": "2026-01-02 10:00:00", "text": "short"},
        ]
        out, st = th.prepare_rep_notes(notes)
        self.assertEqual([n["is_truncated"] for n in out], [True, False])
        self.assertEqual(st.truncated, 1)
        self.assertEqual(out[0]["raw_text"], "a" * 500)


class ReplayDedupTests(unittest.TestCase):
    def base(self, **kw):
        n = {"note_id": "N1", "merchant_id": "M1", "rep_id": "R1", "created_at": "2026-10-20 14:05:11",
             "text": "Owner says they're fully booked."}
        n.update(kw)
        return n

    def test_replay_with_new_note_id_is_dropped_preferring_rep_id(self):
        notes = [
            self.base(note_id="N1", rep_id=""),  # first copy has no rep_id
            self.base(note_id="N2", rep_id="R7", created_at="2026-10-20T14:05:11.400Z",
                      text="Owner says  theyâ€™re fully booked."),  # sub-second jitter, mojibake, extra space
        ]
        out = th.dedupe_rep_notes(notes)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["note_id"], "N2")
        self.assertEqual(out[0]["rep_id"], "R7")
        self.assertEqual(out[0]["replay_duplicate_ids"], ["N1"])

    def test_earliest_kept_when_rep_ids_tie(self):
        out = th.dedupe_rep_notes([self.base(note_id="A"), self.base(note_id="B"), self.base(note_id="C")])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["note_id"], "A")
        self.assertEqual(out[0]["replay_duplicate_ids"], ["B", "C"])

    def test_not_duplicates(self):
        notes = [
            self.base(note_id="A"),
            self.base(note_id="B", created_at="2026-10-20 14:05:12"),  # different second
            self.base(note_id="C", merchant_id="M2"),                  # different merchant
            self.base(note_id="D", text="Owner says they're quiet."),  # different text
        ]
        out = th.dedupe_rep_notes(notes)
        self.assertEqual([n["note_id"] for n in out], ["A", "B", "C", "D"])
        self.assertTrue(all(n["replay_duplicate_ids"] == [] for n in out))

    def test_case_insensitive_text_key(self):
        out = th.dedupe_rep_notes([self.base(note_id="A"), self.base(note_id="B", text="OWNER SAYS THEY'RE FULLY BOOKED.")])
        self.assertEqual(len(out), 1)

    def test_prepare_counts_replays(self):
        out, st = th.prepare_rep_notes([self.base(note_id="A"), self.base(note_id="B")])
        self.assertEqual((st.rows_in, st.rows_out, st.replay_duplicates_dropped), (2, 1, 1))


class RepIdFallbackTests(unittest.TestCase):
    def test_blank_rep_id_backfilled_from_merchant_owner(self):
        for blank in ("", "  ", None, "nan", "NaN"):
            with self.subTest(blank=blank):
                out = th.backfill_rep_id({"note_id": "N1", "rep_id": blank}, "R10")
                self.assertEqual(out["rep_id"], "R10")
                self.assertEqual(out["rep_id_source"], "merchant_owner_fallback")

    def test_existing_rep_id_kept(self):
        out = th.backfill_rep_id({"rep_id": " R03 "}, "R10")
        self.assertEqual((out["rep_id"], out["rep_id_source"]), ("R03", "note"))

    def test_no_fallback_available(self):
        out = th.backfill_rep_id({"rep_id": ""}, None)
        self.assertEqual((out["rep_id"], out["rep_id_source"]), (None, "unknown"))

    def test_input_not_mutated_and_stats(self):
        note = {"note_id": "N1", "merchant_id": "M1", "rep_id": "", "created_at": "2024-03-01 09:00:00", "text": "hi"}
        out, st = th.prepare_rep_notes([note], merchant_rep_id="R10")
        self.assertEqual(note["rep_id"], "")
        self.assertEqual(out[0]["rep_id"], "R10")
        self.assertEqual(st.rep_id_backfilled, 1)


class AutoReplyTests(unittest.TestCase):
    AUTO = [
        "Out of office until Thursday. For anything about the massage vouchers, please email Paige, who is covering for me.",
        "Away from email until Monday, thank you. Just Kerry in the building so please be patient with the phones!",
        "Automatic reply: I am on annual leave until 14 November.",
        "This is an auto-reply. I have limited access to email this week.",
        "I'm on annual leave until the 3rd. For urgent queries call me on the shop number.",
        "On holiday till the 5th, thanks",
        "Out of office â€“ back Monday",
    ]
    REAL = [
        "Yes top up. Thank you.",
        "I'm away this weekend but make it 20",
        "On holiday till the 5th but call me about the price",
        "Out of office tomorrow, so please raise it to 30 today",
        "Please don't ring me about this, leave it sold out.",
        "so i clicked it and got a blank screen then it logged me out, whats going on",
        "We were out of stock last month but go ahead",
    ]

    def test_auto_replies_detected(self):
        for t in self.AUTO:
            with self.subTest(t=t):
                self.assertTrue(th.is_auto_reply(t))

    def test_real_messages_kept(self):
        for t in self.REAL:
            with self.subTest(t=t):
                self.assertFalse(th.is_auto_reply(t))

    def test_filter_and_prepare(self):
        replies = [{"reply_id": "A", "text": self.AUTO[0]}, {"reply_id": "B", "text": "make it 30 pls"}]
        kept, dropped = th.filter_auto_replies(replies)
        self.assertEqual([r["reply_id"] for r in kept], ["B"])
        self.assertEqual([r["reply_id"] for r in dropped], ["A"])
        self.assertTrue(dropped[0]["is_auto_reply"])
        kept, dropped, st = th.prepare_replies(replies)
        self.assertEqual((st.rows_in, st.rows_out, st.auto_replies_dropped), (2, 1, 1))


class TimestampTests(unittest.TestCase):
    def test_to_second_normalises_formats(self):
        a = th.to_second("2026-10-20 14:05:11")
        self.assertEqual(a, th.to_second("2026-10-20T14:05:11.400Z"))
        self.assertEqual(a, th.to_second("2026-10-20T15:05:11+01:00"))
        self.assertEqual(a, "2026-10-20 14:05:11")

    def test_parse_date(self):
        self.assertEqual(th.parse_date("2026-10-20").isoformat(), "2026-10-20")
        self.assertEqual(th.parse_date("2026-11-10T07:00:00.000Z").isoformat(), "2026-11-10")
        self.assertIsNone(th.parse_date("not a date"))
        self.assertIsNone(th.parse_date(None))


if __name__ == "__main__":
    unittest.main()
