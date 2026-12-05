"""Offline contracts for the Wheelhouse reader (_wheelhouse, _wheelhouse_runner), DOCS-ONLY.

Reads go through the real metered ReadClient; only the network is replaced by FakeWheelhouse,
our reading of docs.usewheelhouse.com/rm/openapi.yaml (not a recording of a live account).
The card tests drive the real analyze90.main end to end, like test_beyond_runner.
"""

from __future__ import annotations

import copy
import io
import json
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date, timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import _wheelhouse as W
import _wheelhouse_runner as WR
import analyze90
from _mvp_store import CannotAnalyze, ReadClient, Store
from test_beyond_runner import AIRROI_KEY, AS_OF, PID, PROP, FakeAirROI, FixedDateTime

KEY = "wh_synthetic"   # short on purpose: the prepublish scan flags real-length keys
LID, CHANNEL = "555", "airbnb"
TODAY = date(2026, 10, 1)


class Response:
    def __init__(self, body, status=200):
        self.body = json.dumps(body).encode()
        self.status = status
        self.headers = {"Content-Type": "application/json"}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self):
        return self.body


def http_error(url, code, headers=None):
    return HTTPError(url, code, "x", headers or {}, io.BytesIO(json.dumps({"error": "x"}).encode()))


class FakeWheelhouse:
    """One account: `n` listings (the first is LID on airbnb), recommendations from TODAY for
    `horizon` nights, a price calendar that agrees with them, custom rates."""

    def __init__(self, *, n=1, horizon=545, currency="USD", max_price=None, booked=("2026-10-01", "2026-10-02")):
        self.requests = []
        self.n, self.horizon, self.currency = n, horizon, currency
        self.max_price, self.booked = max_price, set(booked)
        self.floor_nights = {(TODAY + timedelta(days=i)).isoformat() for i in range(3, 30, 2)}
        self.rates = [{"id": 1, "listing_id": 9001, "rate_type": "fixed", "currency": "USD",
                       "start_date": "2026-10-10", "end_date": "2026-10-10", "valid_until": None,
                       **{d: 260 for d in W.WEEKDAYS}}]
        self.fail = {}        # path suffix -> HTTP status
        self.throttle = 0     # how many 429s to send before answering
        self.retry_after = "7"
        self.rec_currency = None

    def price(self, d):
        return 150 if d in self.floor_nights else 200

    def listing_doc(self, lid=LID, channel=CHANNEL, title="Wheelhouse Test Cabin"):
        prefs = {"min_price": 150, "automatic_rate_posting_enabled": True}
        if self.max_price is not None:
            prefs["max_price"] = self.max_price
        return {"id": lid, "channel": channel, "wheelhouse_id": 9001, "title": title, "nickname": None,
                "currency": self.currency, "is_active": True, "num_bedrooms": 2,
                "location": {"latitude": 39.5, "longitude": -106.0},
                "channel_ids": {"airbnb": lid if channel == "airbnb" else None},
                "listing_preferences": prefs}

    def open(self, req, timeout):
        url = urlsplit(req.full_url)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        self.requests.append((req.get_method(), url.path, q))
        assert url.netloc == W.HOST and req.get_header("X-integration-api-key") == KEY
        if req.get_method() != "GET":
            raise AssertionError("the reader sent a write")
        if self.throttle:
            self.throttle -= 1
            raise http_error(req.full_url, 429, {"Retry-After": self.retry_after})
        for suffix, code in self.fail.items():
            if url.path.endswith(suffix):
                raise http_error(req.full_url, code)
        base = "/ss_api/v1/listings"
        if url.path == base:
            page, per = int(q["page"]), int(q["per_page"])
            ids = [LID] + [str(1000 + i) for i in range(1, self.n)]
            return Response([self.listing_doc(i, title=f"Listing {i}") for i in ids[(page - 1) * per:page * per]])
        m = re.fullmatch(base + r"/([^/]+)(/[a-z_]+)?", url.path)
        if not m or (m[1], q.get("channel")) != (LID, CHANNEL):
            raise http_error(req.full_url, 404)   # documented: a wrong channel is a 404
        tail = m[2]
        days = [(TODAY + timedelta(days=i)).isoformat() for i in range(self.horizon)]
        if tail is None:
            return Response(self.listing_doc())
        if tail == "/price_recommendations":
            return Response({"base_price": 200, "automatic_rate_posting_enabled": True, "data": [
                {"stay_date": d, "price": 260 if d == "2026-10-10" else self.price(d),
                 "currency": self.rec_currency or self.currency, "min_stay": 2, "min_price": 150,
                 "custom_type": "fixed" if d == "2026-10-10" else None} for d in days]})
        if tail == "/price_calendar":
            span = [d for d in days if q["start_date"] <= d <= q["end_date"]]
            return Response([{"stay_date": d, "price": 260 if d == "2026-10-10" else self.price(d),
                              "currency": self.currency, "is_available": d not in self.booked,
                              "is_booked": d in self.booked, "unit_number": 0} for d in span])
        if tail == "/custom_rates":
            return Response(self.rates)
        raise http_error(req.full_url, 404)


class Conn:
    def key(self, provider):
        assert provider == "wheelhouse"
        return KEY

    def account(self, provider):
        return "acct-" + provider


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        pace = patch.object(W, "MIN_GAP_SECONDS", 0)
        pace.start()
        self.addCleanup(pace.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def source(self, fake):
        store = Store(self.dir / "wb.sqlite3")
        self.addCleanup(store.close)
        return W.WheelhouseSource(ReadClient(store, 40, opener=fake), Conn())


class Reads(Base):
    def test_listings_page_until_a_short_page(self):
        fake = FakeWheelhouse(n=150)
        rows = self.source(fake).listings()
        self.assertEqual(len(rows), 150)
        self.assertEqual([r[2]["page"] for r in fake.requests], ["1", "2"])
        self.assertEqual({r[2]["per_page"] for r in fake.requests}, {"100"})
        self.assertEqual((rows[0]["id"], rows[0]["channel"], rows[0]["min"], rows[0]["max"]), (LID, CHANNEL, 150.0, None))

    def test_a_429_waits_the_stated_retry_after_then_reads(self):
        fake = FakeWheelhouse()
        fake.throttle = 1
        with patch("_mvp_store.time.sleep") as sleep:
            row = self.source(fake).listing(LID, CHANNEL)
        self.assertEqual(row["id"], LID)
        self.assertEqual(sleep.call_args_list[0].args[0], 7.0)
        self.assertEqual(len(fake.requests), 2)

    def test_requests_are_spaced_a_second_apart(self):
        fake = FakeWheelhouse()
        clock = [100.0]
        waits = []
        with patch.object(W, "MIN_GAP_SECONDS", 1.0), patch.object(W, "_LAST", [0.0]), \
                patch("_wheelhouse.time.monotonic", lambda: clock[0]), \
                patch("_wheelhouse.time.sleep", lambda s: waits.append(s)):
            src = self.source(fake)
            src.listing(LID, CHANNEL)
            clock[0] += 0.25
            src.custom_rates(LID, CHANNEL, TODAY, 30)
        self.assertEqual(waits, [0.75])

    def test_the_wrong_channel_is_not_mapped(self):
        with self.assertRaises(CannotAnalyze) as ctx:
            self.source(FakeWheelhouse()).listing(LID, "vrbo")
        self.assertTrue(str(ctx.exception).startswith(
            "NOT MAPPED TO WHEELHOUSE: Wheelhouse has no listing 555 on channel vrbo (HTTP 404)."), ctx.exception)

    def test_refused_key_and_inactive_listing_are_named(self):
        for code, words in ((401, "WHEELHOUSE KEY REFUSED: Wheelhouse refused the API key (HTTP 401)"),
                            (403, "WHEELHOUSE KEY REFUSED: this Wheelhouse key may not read listing 555"),
                            (406, "WHEELHOUSE LISTING INACTIVE: Wheelhouse no longer syncs listing 555 on channel airbnb")):
            fake = FakeWheelhouse()
            fake.fail = {"/listings/555": code}
            with self.assertRaises(CannotAnalyze) as ctx:
                self.source(fake).listing(LID, CHANNEL)
            self.assertIn(words, str(ctx.exception))

    def test_empty_recommendations_are_refused_not_read_as_no_prices(self):
        fake = FakeWheelhouse(horizon=0)
        with self.assertRaisesRegex(CannotAnalyze, "cover 0 of the 90 nights"):
            self.source(fake).recommendations(LID, CHANNEL, TODAY, 90)

    def test_a_free_listing_30_day_horizon_is_named(self):
        with self.assertRaisesRegex(CannotAnalyze, "a Free Wheelhouse listing only gets 30 days"):
            self.source(FakeWheelhouse(horizon=30)).recommendations(LID, CHANNEL, TODAY, 90)

    def test_prices_in_another_currency_are_refused_not_converted(self):
        fake = FakeWheelhouse()
        fake.rec_currency = "EUR"
        with self.assertRaisesRegex(CannotAnalyze, "the listing is in USD; nothing was converted"):
            self.source(fake).recommendations(LID, CHANNEL, TODAY, 30)
        self.assertNotIn("currency", fake.requests[-1][2])   # never asks Wheelhouse to convert

    def test_custom_rates_expand_by_weekday_and_skip_archived(self):
        rates = [{"rate_type": "adjustment", "start_date": "2026-09-28", "end_date": "2026-10-05",
                  "valid_until": None, **{d: None for d in W.WEEKDAYS}, "saturday": 15},
                 {"rate_type": "fixed", "start_date": "2026-10-01", "end_date": "2026-10-01",
                  "valid_until": "2026-09-01T00:00:00Z", **{d: 99 for d in W.WEEKDAYS}}]
        got = W.parse_custom_rates(rates, TODAY, TODAY + timedelta(days=9))
        self.assertEqual(got, [{"date": "2026-10-03", "percentage_adjustment": 15.0}])
        self.assertEqual(WR.runner_overrides(got), [{"date": "2026-10-03", "price": 15.0, "price_type": "percent"}])

    def test_contradictory_calendar_state_is_refused(self):
        raw = [{"stay_date": "2026-10-01", "price": 100, "currency": "USD", "is_available": True,
                "is_booked": True, "unit_number": 0}]
        with self.assertRaisesRegex(CannotAnalyze, "contradictory"):
            W.parse_calendar(raw, TODAY, TODAY, "USD")


def pms_stub(fake, price_off=()):
    class Stub:
        def __init__(self, client, connections, pms="hospitable"):
            self.pms = pms

        def __getattr__(self, name):
            def refuse(*a, **k):
                raise analyze90.CannotAnalyze(f"PriceLabs is not connected ({name})")
            return refuse

        def property(self, selector):
            return copy.deepcopy({**PROP, "name": "Wheelhouse Test Cabin"})

        def calendar(self, pid, start, days):
            rows = []
            for i in range(days):
                d = (start + timedelta(days=i)).isoformat()
                price = (260 if d == "2026-10-10" else fake.price(d)) + (7 if d in price_off else 0)
                booked = d in fake.booked
                rows.append({"date": d, "price_cents": price * 100, "currency": "USD", "min_stay": 2,
                             "available": not booked, "status_reason": "RESERVED" if booked else "AVAILABLE",
                             "closed_for_checkin": False, "closed_for_checkout": False})
            return rows

        def reservations(self, pid, start, days):
            booked = (AS_OF - timedelta(days=3)).isoformat()
            return {"data": [{"id": "res-1", "platform": "airbnb", "status": "accepted", "property_ids": [PID],
                              "booking_date": booked, "check_in": "2026-10-01T16:00:00+00:00",
                              "check_out": "2026-10-03T10:00:00+00:00", "nights": 2,
                              "reservation_status": {"current": {"category": "accepted"},
                                                     "history": [{"category": "accepted", "changed_at": booked}]},
                              "financials": {"currency": "USD", "host_accommodation_cents": 44000,
                                             "host_discounts": [], "host_accommodation_breakdown": []}}],
                    "total": 1, "complete": True, "pages": 1}

        def reviews(self, pid):
            return {"data": [{"id": "rev-1", "platform": "airbnb", "rating": 4.9,
                              "reviewed_at": (AS_OF - timedelta(days=5)).isoformat()}],
                    "total": 1, "complete": True, "pages": 1}
    return Stub


class Router:
    def __init__(self, wheelhouse, airroi):
        self.wheelhouse, self.airroi = wheelhouse, airroi

    def open(self, req, timeout):
        host = urlsplit(req.full_url).netloc
        if host == W.HOST:
            return self.wheelhouse.open(req, timeout)
        if host == "api.airroi.com":
            return self.airroi.open(req, timeout)
        raise AssertionError(f"unexpected network call to {host}")


class Card(Base):
    def run_card(self, fake, *, settings=None, args=(), pms=None, airroi=True):
        env = self.dir / "keys.env"
        env.write_text(f"WHEELHOUSE_API_KEY={KEY}\n" + (f"AIRROI_API_KEY={AIRROI_KEY}\n" if airroi else ""))
        cfg = self.dir / "claude.json"
        cfg.write_text("{}")
        s = {"pms_source": "hospitable", "pricing_tool": "wheelhouse", "wheelhouse_listing_id": LID,
             "wheelhouse_channel": CHANNEL, "airbnb_listing_id": "777", "max_delta_pct": 0.15,
             "pricing_gap": None, "channel_markup_pct": {"airbnb": 15},
             "channel_markup_source": {"source_type": "operator_confirmed", "confirmed_at": "2026-09-30T12:00:00Z"}}
        s.update(settings or {})
        sfile = self.dir / "settings.json"
        sfile.write_text(json.dumps({"property_id": PID, "settings": s}))
        out = StringIO()
        with patch("analyze90.Sources", pms or pms_stub(fake)), \
                patch("analyze90.datetime", FixedDateTime), \
                patch("_wheelhouse.utc_now", lambda: AS_OF.isoformat(timespec="seconds")), \
                patch("_mvp_store.urllib.request.build_opener", lambda *h: Router(fake, FakeAirROI())), \
                redirect_stdout(out):
            code = analyze90.main(["--property", "Wheelhouse Test Cabin", "--pms", "hospitable", "--settings",
                                   str(sfile), "--db", str(self.dir / "wb.sqlite3"), "--env-file", str(env),
                                   "--connection-config", str(cfg), *args])
        brief = out.getvalue()
        run_id = re.search(r"(?:Run |analysis )([0-9a-f-]{12})", brief).group(1)
        store = Store(self.dir / "wb.sqlite3")
        try:
            return code, brief, store.get_run(run_id)
        finally:
            store.close()

    def test_full_wheelhouse_card_is_degraded_and_names_every_gap(self):
        fake = FakeWheelhouse()
        code, brief, run = self.run_card(fake)
        facts = run["facts"]
        self.assertEqual((code, facts["status"], facts["blockers"]), (0, "degraded", []), brief)
        top = brief.split("days | confirmed")[0]
        for words in ("GAPS (priced without these", WR.GAP_NO_MARKET, "Comp source: AirROI trailing-12-month ADR",
                      WR.GAP_RULES, WR.GAP_MIN_STAY, "Freshness: Wheelhouse gives no price-calculation time",
                      WR.GAP_CEILING, WR.GAP_PILE, "Pricing tool Wheelhouse: calendar read at"):
            self.assertIn(words, top)
        self.assertNotIn("Beyond", brief)
        self.assertIn("Bounds min/base/max: 150/200/none", brief)
        self.assertIn("Recommended min price:", brief)
        self.assertEqual({o["date"]: o["price_type"] for o in run["inputs"]["overrides"]}, {"2026-10-10": "fixed"})
        # read-only: GETs only, to Wheelhouse and AirROI only; one read per endpoint, never doubled
        self.assertEqual({r[0] for r in fake.requests}, {"GET"})
        self.assertEqual(set(run["metrics"]["by_provider"]), {"wheelhouse", "airroi"})
        self.assertEqual(run["metrics"]["by_provider"]["wheelhouse"], 4)
        self.assertEqual(facts["pricing_tool"], "wheelhouse")

    def test_a_price_mismatch_is_scoped_to_its_date(self):
        fake = FakeWheelhouse()
        code, brief, run = self.run_card(fake, pms=pms_stub(fake, price_off={"2026-10-05"}))
        self.assertEqual((code, run["facts"]["status"]), (0, "degraded"))
        self.assertIn("2026-10-05: PMS and Wheelhouse disagree on price; fix the sync", brief)

    def test_a_ceiling_when_wheelhouse_has_one_is_shown_not_gapped(self):
        code, brief, _ = self.run_card(FakeWheelhouse(max_price=400))
        self.assertIn("Bounds min/base/max: 150/200/400", brief)
        self.assertNotIn(WR.GAP_CEILING, brief)

    def test_no_mapping_blocks_with_the_stop_line(self):
        code, brief, _ = self.run_card(FakeWheelhouse(), settings={"wheelhouse_listing_id": None})
        self.assertEqual(code, 2)
        self.assertIn("NOT MAPPED TO WHEELHOUSE: this property has no Wheelhouse listing on record", brief)

    def test_a_listing_wheelhouse_no_longer_has_blocks_with_the_stop_line(self):
        code, brief, _ = self.run_card(FakeWheelhouse(), settings={"wheelhouse_channel": "vrbo"})
        self.assertEqual(code, 2)
        self.assertIn("NOT MAPPED TO WHEELHOUSE: Wheelhouse has no listing 555 on channel vrbo (HTTP 404)", brief)

    def test_an_inactive_listing_blocks_with_the_stop_line(self):
        fake = FakeWheelhouse()
        fake.fail = {"/listings/555": 406}
        code, brief, _ = self.run_card(fake)
        self.assertEqual(code, 2)
        self.assertIn("WHEELHOUSE LISTING INACTIVE", brief)

    def test_explicit_pricelabs_never_touches_wheelhouse(self):
        fake = FakeWheelhouse()
        code, _, _ = self.run_card(fake, args=("--pricing", "pricelabs"))
        self.assertEqual((code, fake.requests), (2, []))


class SetupMapping(unittest.TestCase):
    def rows(self, *items):
        return [{"id": i, "channel": c, "name": n, "nickname": None, "airbnb_id": ab} for i, c, n, ab in items]

    def test_pms_id_then_airbnb_id_then_exact_name(self):
        from setup_properties import match_wheelhouse
        prop = {"id": "pms-1", "name": "Lake  House", "listings": [{"platform": "airbnb", "platform_id": "777"}]}
        rows = self.rows(("pms-1", "hospitable", "Other", None), ("777", "airbnb", "Other", "777"),
                         ("9", "vrbo", "lake house", None))
        self.assertEqual(match_wheelhouse(prop, rows, "hospitable"), (("pms-1", "hospitable"), "Hospitable id"))
        self.assertEqual(match_wheelhouse(prop, rows[1:], "hospitable"), (("777", "airbnb"), "Airbnb id"))
        self.assertEqual(match_wheelhouse(prop, rows[2:], "hospitable"), (("9", "vrbo"), "exact name"))
        self.assertIsNone(match_wheelhouse(prop, [], "hospitable")[0])

    def test_two_candidates_are_not_guessed(self):
        from setup_properties import match_wheelhouse
        prop = {"id": "pms-1", "name": "Lake House", "listings": [{"platform": "airbnb", "platform_id": "777"}]}
        got = match_wheelhouse(prop, self.rows(("777", "airbnb", "A", "777"), ("v1", "vrbo", "B", "777")), "hospitable")
        self.assertEqual(got, (None, "2 Wheelhouse listings share its Airbnb id; not guessed"))

    def test_settings_store_listing_and_channel(self):
        from datetime import datetime, timezone
        from _mvp_config import normalized_context
        from setup_properties import build_settings
        now = datetime(2026, 12, 5, tzinfo=timezone.utc)
        s = build_settings("pms-1", "777", None, {"airbnb": 15.0}, now, pricelabs=False, wheelhouse=("777", "airbnb"))
        self.assertEqual((s["pricing_tool"], s["wheelhouse_listing_id"], s["wheelhouse_channel"], s["pricing_gap"]),
                         ("wheelhouse", "777", "airbnb", None))
        stated = build_settings("pms-1", None, None, {"airbnb": 1.0}, now, pricelabs=False, pricing_tool="wheelhouse")
        self.assertEqual(stated["pricing_tool"], "wheelhouse")
        self.assertIn("WHEELHOUSE_API_KEY is not connected", stated["pricing_gap"])
        ctx = normalized_context({"config": [{"property_id": "p", "settings": s}]}, "p")
        self.assertEqual((ctx["settings"]["wheelhouse_listing_id"], ctx["settings"]["wheelhouse_channel"]),
                         ("777", "airbnb"))


if __name__ == "__main__":
    unittest.main()
