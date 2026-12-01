"""A PriceLabs listing with no max, or no min, is still analysed.

Live 2026-11-30: a host with 22 of 23 PriceLabs listings carrying `max: null` (PriceLabs
prices and pushes those listings normally) got "Listing min/base/max are missing or
inconsistent" on every run. A blank max means the host set no ceiling; a blank min means
the host set no floor. Neither is a reason to refuse the analysis.
"""

import math
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _mvp_analysis import render  # noqa: E402
from _mvp_store import CannotAnalyze  # noqa: E402
import setup_properties  # noqa: E402
from _mvp_write import CannotWrite  # noqa: E402
from test_mvp_analysis import METRICS, compute, synthetic_bundle  # noqa: E402
import test_mvp_write  # noqa: E402


def bundle_with(**listing):
    bundle = synthetic_bundle()
    bundle["inputs"]["listing"].update(listing)
    return bundle


class BlankMax(unittest.TestCase):
    def test_a_blank_max_is_analysed_with_no_ceiling(self):
        result = compute(bundle_with(max=None))
        self.assertIn(result["status"], ("analysable", "degraded"))
        self.assertIsNone(result["bounds"]["max"])
        self.assertTrue(result["candidates"])
        self.assertFalse(any(r["at_ceiling"] for r in result["daily"]))

    def test_a_blank_max_gives_the_same_candidates_as_a_far_away_max(self):
        blank = compute(bundle_with(max=None))
        far = compute(bundle_with(max=100000))
        self.assertEqual([(c["date"], c["review_net_range"]) for c in blank["candidates"]],
                         [(c["date"], c["review_net_range"]) for c in far["candidates"]])

    def test_a_raise_range_with_no_ceiling_still_stops_at_the_move_limit(self):
        # Market well above the 144 Airbnb price, so open nights get raise scenarios; with no
        # max, only the 15% move limit holds them (net 120 -> 138, never more).
        bundle = bundle_with(max=None)
        for row in bundle["inputs"]["market"]["data"]:
            row.update(p25=200, p50=220, p75=240, p90=260)
        result = compute(bundle)
        raises = [c for c in result["candidates"] if c.get("direction") == "raise"]
        self.assertTrue(raises)
        for row in raises:
            self.assertEqual(row["review_net_range"][1], math.floor(row["net"] * 1.15))

    def test_the_card_says_there_is_no_ceiling(self):
        result = compute(bundle_with(max=None))
        text = render(result, "run-1", METRICS)
        self.assertIn("120/none", text)
        self.assertTrue(any("no maximum price" in n for n in result["notes"]), result["notes"])


class BlankMin(unittest.TestCase):
    def test_a_blank_min_is_analysed(self):
        result = compute(bundle_with(min=None))
        self.assertIn(result["status"], ("analysable", "degraded"))
        self.assertIsNone(result["bounds"]["min"])
        self.assertFalse(any(r["at_floor"] for r in result["daily"]))

    def test_no_review_range_goes_below_the_comp_lower_quartile(self):
        # Open nights sit at 120 net, 144 on Airbnb. With the market just under that (p25 130,
        # p90 140) a cut is on the table, and a 15% cut (102) would pass the lower quartile
        # (130 / 1.2 = 108.33 net) if nothing held it.
        bundle = bundle_with(min=None)
        for row in bundle["inputs"]["market"]["data"]:
            row.update(p25=130, p50=135, p75=138, p90=140)
        result = compute(bundle)
        cuts = [c for c in result["candidates"] if c.get("direction") != "raise"]
        self.assertTrue(cuts)
        for row in cuts:
            self.assertEqual(row["review_net_range"][0], 109)

    def test_the_min_recommendation_is_to_set_one_at_the_comp_lower_quartile(self):
        result = compute(bundle_with(min=None))
        mp = result["min_price"]
        self.assertEqual(mp["action"], "set")
        self.assertIsNone(mp["current"])
        self.assertEqual(mp["recommended"], 63)
        self.assertIn("no minimum price", mp["reason"])

    def test_a_recommended_min_never_passes_the_base(self):
        bundle = bundle_with(min=None, base=50)
        result = compute(bundle)
        self.assertLessEqual(result["min_price"]["recommended"], 50)

    def test_the_card_tells_the_host_what_min_to_set(self):
        result = compute(bundle_with(min=None))
        text = render(result, "run-1", METRICS)
        self.assertIn("none/120/200", text)
        self.assertIn("Recommended min price: set to 63 net", text)
        self.assertTrue(any("no minimum price" in n for n in result["notes"]), result["notes"])

    def test_blank_min_and_max_together_are_analysed(self):
        result = compute(bundle_with(min=None, max=None))
        self.assertIn(result["status"], ("analysable", "degraded"))
        self.assertIn("none/120/none", render(result, "run-1", METRICS))


class BeyondBlankMin(unittest.TestCase):
    """Beyond with no listing min AND no per-night effective min crashed (None + 0.005) where
    it used to be refused. It is analysed by the same rule: AirROI's ADR p25 is the floor."""

    def test_no_min_anywhere_is_analysed_with_the_comp_quartile_floor(self):
        import test_beyond_runner as T
        card = T.Card("test_full_beyond_card_prices_and_names_every_gap")
        card.setUp()
        self.addCleanup(card.tearDown)
        fake = T.beyond_fake()
        fake.cust["min-max-prices"].update({"min-price": None, "seasonal-prices": []})
        code, brief, run = card.run_card(fake)
        facts = run["facts"]
        self.assertEqual((code, facts["status"], facts["blockers"]), (0, "degraded", []), brief)
        self.assertIn("Bounds min/base/max: none/200/none", brief)
        self.assertFalse(any(r["at_floor"] for r in facts["daily"]))
        floor = math.ceil(facts["comp_reference"]["adr_p25"] / 1.15 - 1e-9)  # 200 / 1.15 -> 174
        self.assertEqual((facts["min_price"]["action"], facts["min_price"]["recommended"]), ("set", floor))
        self.assertIn(f"Recommended min price: set to {floor} net", brief)
        self.assertTrue(facts["candidates"])
        for row in facts["candidates"]:
            self.assertGreaterEqual(row["review_net_range"][0], floor)
        # a 160 night's +5% raise (168) is lifted to the floor
        self.assertIn([floor, 184], [c["review_net_range"] for c in facts["candidates"]])


class StillRefused(unittest.TestCase):
    def test_a_blank_base_is_refused_in_plain_words(self):
        with self.assertRaises(CannotAnalyze) as caught:
            compute(bundle_with(base=None))
        self.assertIn("no base price", str(caught.exception))

    def test_a_min_above_the_base_is_refused_and_names_both(self):
        with self.assertRaises(CannotAnalyze) as caught:
            compute(bundle_with(min=150))
        message = str(caught.exception)
        self.assertIn("150", message)
        self.assertIn("120", message)

    def test_a_base_above_the_max_is_refused_and_names_both(self):
        with self.assertRaises(CannotAnalyze) as caught:
            compute(bundle_with(max=100))
        message = str(caught.exception)
        self.assertIn("120", message)
        self.assertIn("100", message)

    def test_a_zero_or_negative_bound_is_refused(self):
        for field in ("min", "base", "max"):
            with self.subTest(field=field), self.assertRaises(CannotAnalyze):
                compute(bundle_with(**{field: 0}))


class SetupSaysWhatTheRunWillSay(unittest.TestCase):
    """Setup called a listing ready and the first analysis then refused it."""

    def test_a_listing_the_analysis_would_refuse_is_not_ready(self):
        why = setup_properties.listing_gap({"min": 150, "base": 120, "max": 200}, "PriceLabs")
        self.assertIn("minimum price (150) is above its base price (120)", why)

    def test_a_listing_with_no_base_price_is_not_ready(self):
        why = setup_properties.listing_gap({"min": None, "base": None, "max": None}, "PriceLabs")
        self.assertIn("no base price", why)

    def test_a_blank_min_or_max_is_ready(self):
        for listing in ({"min": 80, "base": 120, "max": None}, {"min": None, "base": 120, "max": 200},
                        {"min": None, "base": 120, "max": None}, {"min": 80, "base": 120, "max": 200}):
            with self.subTest(listing=listing):
                self.assertIsNone(setup_properties.listing_gap(listing, "PriceLabs"))

    def test_the_setup_line_for_it_is_its_own_line_not_a_missing_listing(self):
        line = setup_properties.cannot_price_line("Cabin 2", "This listing has no base price in PriceLabs.")
        self.assertEqual(line, "  ❌ Cabin 2: CANNOT BE PRICED YET (This listing has no base price in "
                               "PriceLabs.)")
        self.assertNotIn("NOT IN PRICELABS", line)


class PriceChangeOnABlankBound(unittest.TestCase):
    """The writer checks min <= base <= max before it sends anything, so it needs all three.
    It refuses, and says so in words, not "live max is not a number: None"."""

    def test_a_blank_max_is_refused_in_plain_words(self):
        fake = test_mvp_write.FakePriceLabs()
        fake.listing["max"] = None
        with self.assertRaises(CannotWrite) as caught:
            test_mvp_write.live_for(fake).listing()
        message = str(caught.exception)
        self.assertIn("no maximum price", message)
        self.assertIn("Nothing was sent", message)
        self.assertEqual(fake.writes(), [])

    def test_a_blank_min_is_refused_in_plain_words(self):
        fake = test_mvp_write.FakePriceLabs()
        fake.listing["min"] = None
        with self.assertRaises(CannotWrite) as caught:
            test_mvp_write.live_for(fake).listing()
        self.assertIn("no minimum price", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
