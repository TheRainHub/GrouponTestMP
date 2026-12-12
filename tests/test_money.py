import dataclasses
import unittest

from src import money
from src.money import (CALL, CALL_PRICE_CHECK, FULFIL_CAP_REQUEST, HOLD_OVERLOADED, SKIP_AUTO_REPLENISH,
                       SKIP_DNC_OR_OPTOUT, SKIP_LOW_EV, MoneyConfig, decide)
from src.signals import Quote, Signals


def deal(**kw):
    d = dict(deal_id="D1", merchant_id="M1", size_band="A", category="Food & Drink", cap=90,
             merchant_refund_rate_90d=0.07, merchant_gp_30d=900.0, do_not_contact="0", has_active_auto_replenish=False)
    d.update(kw)
    return d


def q(signal, text="quoted text", date="2026-11-01", truncated=False):
    return Quote(text=text, source="deal_alert_replies", record_id="R1", date=date, signal=signal, is_truncated=truncated)


ZERO = (0.0, 0.0, 0.0, 0.0)


def pounds(r):
    return (r.expected_gross_gp_gbp, r.rep_time_cost_gbp, r.expected_late_refund_risk_gbp, r.expected_net_gbp)


class DerivedPriorTests(unittest.TestCase):
    def test_band_priors_from_deepdive(self):
        self.assertEqual(dict(money.DEFAULT_CONFIG.band_cap_raise_gp_per_connected_call),
                         {"A": 6.56, "B": 1.09, "C": 0.17, "D": 0.0})

    def test_cap_raise_prior_formula(self):
        self.assertAlmostEqual(money.cap_raise_prior(53.38, 1.14), 53.38 * (1 - 1 / 1.14))
        self.assertEqual(money.cap_raise_prior(10.0, 1.0), 0.0)
        self.assertEqual(money.cap_raise_prior(10.0, 0.9), 0.0)


class ActionBranchTests(unittest.TestCase):
    def test_call_band_a_large_cap(self):
        r = decide(deal(), Signals())
        # gross = 0.603 * 6.56 * (90/43.4); cost = 0.603 * 9.65 * 35/60; risk = gross * 0.07 * 0.432
        self.assertEqual(r.action, CALL)
        self.assertEqual(r.rule, "R6_ev_call")
        self.assertEqual(pounds(r), (8.20, 3.39, 0.25, 4.56))
        self.assertEqual(r.priority_score, 1004.56)
        self.assertIn("£4.56", r.reason_short)

    def test_call_with_positive_volume_uplift(self):
        sig = Signals(positive_volume=True, quotes=[q("positive_volume", "wants more vouchers ASAP")])
        r = decide(deal(), sig)
        self.assertEqual(r.action, CALL)
        self.assertEqual(pounds(r), (12.30, 3.39, 0.37, 8.54))
        self.assertEqual(r.supporting_quotes[0]["text"], "wants more vouchers ASAP")

    def test_negative_ev_skips(self):
        r = decide(deal(size_band="D", cap=14, category="Things to Do"), Signals())
        self.assertEqual(r.action, SKIP_LOW_EV)
        self.assertEqual(pounds(r), (0.0, 3.39, 0.0, -3.39))
        self.assertEqual(r.priority_score, 0.0)
        self.assertIn("-£3.39", r.reason_short)

    def test_positive_but_below_threshold_skips(self):
        r = decide(deal(cap=43), Signals())
        self.assertGreater(r.expected_net_gbp, 0)
        self.assertLess(r.expected_net_gbp, 2.0)
        self.assertEqual(r.action, SKIP_LOW_EV)

    def test_price_check(self):
        sig = Signals(wants_price_call=True, quotes=[q("wants_price_call", "can I speak to someone first about the price?")])
        r = decide(deal(cap=50), sig)
        self.assertEqual(r.action, CALL_PRICE_CHECK)
        self.assertEqual(r.rule, "R5_price_call")
        self.assertEqual(r.priority_score, 2900.0)  # tier 2 + merchant GP at stake
        self.assertEqual(r.supporting_quotes[0]["signal"], "wants_price_call")

    def test_fulfil_cap_request(self):
        sig = Signals(explicit_cap_request_qty=30, quotes=[q("explicit_cap_request", "can you just make it 30 please")])
        r = decide(deal(size_band="B", cap=20, merchant_refund_rate_90d=0.06), sig)
        # gross = (30-20) * 1.54 ; cost = 3 min * 35/60 ; risk = 15.40 * 0.06 * 0.432
        self.assertEqual(r.action, FULFIL_CAP_REQUEST)
        self.assertEqual(pounds(r), (15.40, 1.75, 0.40, 13.25))
        self.assertEqual(r.priority_score, 3013.25)
        self.assertIn("cap 30 (now 20)", r.reason_short)

    def test_fulfil_multiplier(self):
        r = decide(deal(size_band="B", cap=20), Signals(explicit_cap_request_multiplier=2.0))
        self.assertEqual(r.action, FULFIL_CAP_REQUEST)
        self.assertIn("cap 40", r.reason_short)
        self.assertEqual(r.expected_gross_gp_gbp, 30.80)

    def test_fulfil_request_not_above_cap_warns(self):
        r = decide(deal(cap=40), Signals(explicit_cap_request_qty=20))
        self.assertEqual(r.action, FULFIL_CAP_REQUEST)
        self.assertEqual(r.expected_gross_gp_gbp, 0.0)
        self.assertTrue(any("confirm whether" in w for w in r.warnings))

    def test_auto_replenish(self):
        r = decide(deal(has_active_auto_replenish=True), Signals())
        self.assertEqual(r.action, SKIP_AUTO_REPLENISH)
        self.assertEqual(pounds(r), ZERO)

    def test_already_restocked_skips_even_with_a_cap_request(self):
        r = decide(deal(already_restocked=True), Signals(explicit_cap_request_qty=120))
        self.assertEqual(r.action, money.SKIP_ALREADY_RESTOCKED)
        self.assertEqual(r.reason_short, "Already self-restocked via Deal Alert — no call needed")
        self.assertEqual(pounds(r), ZERO)
        self.assertEqual(r.priority_score, 0)
        self.assertEqual(decide(deal(already_restocked=False)), decide(deal()))
        self.assertEqual(decide(deal(already_restocked=True, do_not_contact=True)).action, SKIP_DNC_OR_OPTOUT)

    def test_dnc_flag_variants(self):
        for v in ("1", "1.0", " TRUE", "yes", "Y", 1, 1.0, True):
            with self.subTest(v=v):
                self.assertEqual(decide(deal(do_not_contact=v)).action, SKIP_DNC_OR_OPTOUT)
        for v in ("0", "", None, False, 0, "false", "no"):
            with self.subTest(v=v):
                self.assertNotEqual(decide(deal(do_not_contact=v)).action, SKIP_DNC_OR_OPTOUT)

    def test_dnc_unparseable_fails_closed(self):
        r = decide(deal(do_not_contact="maybe"))
        self.assertEqual(r.action, SKIP_DNC_OR_OPTOUT)
        self.assertTrue(any("fail closed" in w for w in r.warnings))

    def test_merchant_opt_out(self):
        sig = Signals(merchant_opt_out=True, quotes=[q("merchant_opt_out", "Please don't ring me", "2026-10-28")])
        r = decide(deal(), sig)
        self.assertEqual((r.action, r.rule), (SKIP_DNC_OR_OPTOUT, "R1_opt_out"))
        self.assertEqual(pounds(r), ZERO)
        self.assertIn("2026-10-28", r.reason_short)
        self.assertEqual(r.supporting_quotes[0]["text"], "Please don't ring me")

    def test_capacity_overload_signal(self):
        r = decide(deal(), Signals(capacity_overload=True))
        self.assertEqual((r.action, r.rule), (HOLD_OVERLOADED, "R4_overloaded"))
        self.assertEqual(pounds(r), ZERO)

    def test_refund_rate_threshold(self):
        self.assertEqual(decide(deal(merchant_refund_rate_90d=0.15)).action, HOLD_OVERLOADED)
        self.assertEqual(decide(deal(merchant_refund_rate_90d=0.1499)).action, CALL)

    def test_health_beauty_customer_pain_holds(self):
        r = decide(deal(category="Health & Beauty"), Signals(customer_capacity_pain=True))
        self.assertEqual(r.action, HOLD_OVERLOADED)
        r = decide(deal(category="Food & Drink"), Signals(customer_capacity_pain=True))
        self.assertEqual(r.action, CALL)
        self.assertTrue(any("no availability" in w for w in r.warnings))


class PrecedenceTests(unittest.TestCase):
    EVERYTHING = dict(merchant_opt_out=True, capacity_overload=True, wants_price_call=True, explicit_cap_request_qty=50)

    def test_dnc_beats_everything(self):
        r = decide(deal(do_not_contact="1", has_active_auto_replenish=True), Signals(**self.EVERYTHING))
        self.assertEqual((r.action, r.rule), (SKIP_DNC_OR_OPTOUT, "R1_dnc"))

    def test_opt_out_beats_auto_and_requests(self):
        r = decide(deal(has_active_auto_replenish=True), Signals(**self.EVERYTHING))
        self.assertEqual((r.action, r.rule), (SKIP_DNC_OR_OPTOUT, "R1_opt_out"))

    def test_auto_beats_cap_request_and_mentions_it(self):
        r = decide(deal(has_active_auto_replenish=True), Signals(explicit_cap_request_qty=50, wants_price_call=True))
        self.assertEqual(r.action, SKIP_AUTO_REPLENISH)
        self.assertIn("cap 50", r.reason_short)

    def test_overload_blocks_cap_request(self):
        r = decide(deal(), Signals(explicit_cap_request_qty=120, capacity_overload=True))
        self.assertEqual(r.action, HOLD_OVERLOADED)
        self.assertIn("120", r.reason_short)
        r = decide(deal(merchant_refund_rate_90d=0.2), Signals(explicit_cap_request_qty=120))
        self.assertEqual(r.action, HOLD_OVERLOADED)

    def test_cap_request_beats_price_call(self):
        r = decide(deal(), Signals(explicit_cap_request_qty=120, wants_price_call=True))
        self.assertEqual(r.action, FULFIL_CAP_REQUEST)

    def test_overload_beats_price_call(self):
        self.assertEqual(decide(deal(), Signals(capacity_overload=True, wants_price_call=True)).action, HOLD_OVERLOADED)

    def test_price_call_beats_low_ev(self):
        r = decide(deal(size_band="D", cap=14), Signals(wants_price_call=True))
        self.assertLess(r.expected_net_gbp, 0)
        self.assertEqual(r.action, CALL_PRICE_CHECK)


class ConfigSensitivityTests(unittest.TestCase):
    def test_rep_cost_change(self):
        base = decide(deal())
        dear = decide(deal(), config=dataclasses.replace(money.DEFAULT_CONFIG, rep_hourly_cost_gbp=50.0))
        self.assertEqual(dear.rep_time_cost_gbp, 4.85)  # 0.603 * 9.65 * 50/60
        self.assertEqual(dear.expected_gross_gp_gbp, base.expected_gross_gp_gbp)
        self.assertAlmostEqual(base.expected_net_gbp - dear.expected_net_gbp, 4.85 - 3.39, places=2)
        very_dear = decide(deal(), config=dataclasses.replace(money.DEFAULT_CONFIG, rep_hourly_cost_gbp=80.0))
        self.assertEqual(very_dear.action, SKIP_LOW_EV)

    def test_refund_multiplier_change(self):
        base = decide(deal(merchant_refund_rate_90d=0.12))
        take_rate = decide(deal(merchant_refund_rate_90d=0.12),
                           config=dataclasses.replace(money.DEFAULT_CONFIG, refund_gp_multiplier=0.3))
        self.assertEqual(base.expected_late_refund_risk_gbp, 0.43)  # 8.203 * 0.12 * 0.432
        self.assertEqual(take_rate.expected_late_refund_risk_gbp, 0.13)
        self.assertGreater(take_rate.expected_net_gbp, base.expected_net_gbp)

    def test_connect_probability_and_threshold(self):
        low = decide(deal(), config=dataclasses.replace(money.DEFAULT_CONFIG, connect_probability=0.3))
        self.assertLess(low.expected_gross_gp_gbp, decide(deal()).expected_gross_gp_gbp)
        strict = decide(deal(), config=dataclasses.replace(money.DEFAULT_CONFIG, min_net_gbp_to_call=5.0))
        self.assertEqual(strict.action, SKIP_LOW_EV)

    def test_refund_rate_prior_used_when_missing(self):
        r = decide(deal(merchant_refund_rate_90d=None, category="Health & Beauty"))
        self.assertEqual(r.expected_late_refund_risk_gbp, money.money(8.2030 * 0.168 * 0.432))
        rate, src = money.refund_rate_for(money.DealInput.from_dict(deal(merchant_refund_rate_90d=None, repeat_soldouts_12m=20)),
                                          money.DEFAULT_CONFIG)
        self.assertEqual((rate, src), (0.139, "prior"))

    def test_config_is_frozen_and_validated(self):
        cfg = MoneyConfig()
        with self.assertRaises(dataclasses.FrozenInstanceError):
            cfg.rep_hourly_cost_gbp = 1.0  # type: ignore[misc]
        with self.assertRaises(TypeError):
            cfg.band_cap_raise_gp_per_connected_call["A"] = 99.0  # type: ignore[index]
        with self.assertRaises(ValueError):
            MoneyConfig(connect_probability=1.5)
        with self.assertRaises(ValueError):
            MoneyConfig(rep_hourly_cost_gbp=-1)


class InvariantTests(unittest.TestCase):
    CASES = [
        (deal(), Signals()),
        (deal(cap=43), Signals()),
        (deal(size_band="C", cap=200), Signals(positive_volume=True)),
        (deal(size_band="B", cap=20), Signals(explicit_cap_request_qty=33)),
        (deal(size_band="D", cap=5), Signals(wants_price_call=True)),
        (deal(do_not_contact="1"), Signals()),
    ]

    def test_net_is_sum_of_rounded_parts(self):
        for d, s in self.CASES:
            r = decide(d, s)
            with self.subTest(action=r.action):
                self.assertAlmostEqual(r.expected_net_gbp,
                                       r.expected_gross_gp_gbp - r.rep_time_cost_gbp - r.expected_late_refund_risk_gbp, places=9)
                for v in pounds(r):
                    self.assertEqual(v, round(v, 2))
                self.assertIn(r.action, money.ACTIONS)
                self.assertTrue(r.reason_short and len(r.reason_short) <= 140)

    def test_deterministic(self):
        for d, s in self.CASES:
            self.assertEqual(decide(d, s).to_dict(), decide(d, s).to_dict())

    def test_half_up_rounding(self):
        self.assertEqual(money.money(0.125), 0.13)
        self.assertEqual(money.money(2.675), 2.68)
        self.assertEqual(money.money(-1.005), -1.01)

    def test_string_inputs_and_dict_signals(self):
        r = decide({"deal_id": "D9", "merchant_id": "M9", "size_band": "a", "category": "Food & Drink", "cap": "90",
                    "merchant_refund_rate_90d": "0.07", "do_not_contact": "0", "has_active_auto_replenish": ""},
                   {"positive_volume": True, "quotes": [q("positive_volume").to_dict()]})
        self.assertEqual((r.action, r.expected_net_gbp), (CALL, 8.54))

    def test_unknown_band_and_missing_cap_warn(self):
        r = decide(deal(size_band="Z"))
        self.assertEqual(r.expected_gross_gp_gbp, 0.0)
        self.assertTrue(any("unknown size_band" in w for w in r.warnings))
        r = decide(deal(cap=None))
        self.assertTrue(any("cap missing" in w for w in r.warnings))
        self.assertEqual(r.expected_gross_gp_gbp, money.money(0.603 * 6.56))

    def test_truncated_supporting_quote_warns(self):
        r = decide(deal(), Signals(capacity_overload=True, quotes=[q("capacity_overload", truncated=True)]))
        self.assertTrue(any("cut at 500" in w for w in r.warnings))

    def test_rank(self):
        rs = [decide(deal(deal_id="a")), decide(deal(deal_id="b", do_not_contact="1")),
              decide(deal(deal_id="c", cap=20), Signals(explicit_cap_request_qty=40)), decide(deal(deal_id="d"), Signals(wants_price_call=True))]
        self.assertEqual([r.deal_id for r in money.rank(rs)], ["c", "d", "a", "b"])


if __name__ == "__main__":
    unittest.main()
