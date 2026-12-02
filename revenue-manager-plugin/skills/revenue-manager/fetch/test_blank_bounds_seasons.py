"""A blank listing min or max together with a PriceLabs custom seasonal profile (S2-007).

The hosted line (5.0.11) made a blank max "no ceiling" and a blank min "no floor". This line also
reads each night's bounds from the seasonal profile, so the two have to agree: a fixed season still
sets the night's own min and max when the listing has none, and a night no season covers has none.
"""

from __future__ import annotations

import unittest

from _mvp_analysis import render
from test_mvp_analysis import METRICS, compute
from test_seasonal_analysis import AT_CEILING, AT_FLOOR, SEASONS, day, seasonal_bundle
from test_seasonal_write import profile, season

SUMMER_ONLY = profile([season("Summer", 6, 1, 8, 31, 100, 120, 130)])


class FixedSeasonsOnAListingWithNoMinOrMax(unittest.TestCase):
    def setUp(self):
        self.result = compute(seasonal_bundle(listing=(None, 180, None)))

    def test_it_is_analysed(self):
        self.assertIn(self.result["status"], ("analysable", "degraded"))
        self.assertIsNone(self.result["bounds"]["min"])
        self.assertIsNone(self.result["bounds"]["max"])

    def test_the_season_still_sets_each_nights_floor_and_ceiling(self):
        rows = {r["date"]: r for r in self.result["daily"]}
        self.assertEqual(rows[day(7)]["night_min"], 100)
        self.assertTrue(all(rows[day(i)]["at_floor"] for i in AT_FLOOR if i != 10))
        self.assertTrue(all(rows[day(i)]["at_ceiling"] for i in AT_CEILING))

    def test_no_review_range_leaves_the_seasons_bounds(self):
        for c in self.result["candidates"]:
            lower, upper = c["review_net_range"]
            self.assertGreaterEqual(lower, c["night_min"])
            self.assertLessEqual(upper, c["night_max"])

    def test_the_card_renders(self):
        self.assertIn("none/180/none", render(self.result, "run-1", METRICS))


class ASeasonThatCoversOnlyPartOfTheWindow(unittest.TestCase):
    """June to August has a fixed season; September has none, and the listing has no min or max."""

    def setUp(self):
        self.result = compute(seasonal_bundle(csp=SUMMER_ONLY, listing=(None, 180, None)))
        self.rows = {r["date"]: r for r in self.result["daily"]}

    def test_it_is_analysed(self):
        self.assertIn(self.result["status"], ("analysable", "degraded"))

    def test_an_uncovered_night_has_no_floor_and_no_ceiling(self):
        uncovered = self.rows[day(85)]
        self.assertFalse(uncovered["at_floor"])
        self.assertFalse(uncovered["at_ceiling"])

    def test_a_covered_night_keeps_the_seasons(self):
        self.assertTrue(self.rows[day(7)]["at_floor"])

    def test_the_card_renders(self):
        render(self.result, "run-1", METRICS)


if __name__ == "__main__":
    unittest.main()
