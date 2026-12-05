"""Wheelhouse (Revenue Management API) as a pricing-tool source. Read-only. DOCS-ONLY.

Every endpoint and field here is from Wheelhouse's RM API reference
(docs.usewheelhouse.com/rm/openapi.yaml, read 2026-12-05; the API itself is marked beta).
There is no Wheelhouse test account, so none of this has been run against a live account.

What the docs pin down, and this module relies on:
  - Base https://api.usewheelhouse.com/ss_api/v1, auth header `X-Integration-Api-Key` (one key
    per user, made in Wheelhouse under "Api Key"; WHEELHOUSE_API_KEY here). Plain JSON.
  - A listing is named by the CHANNEL's listing id plus `channel` (both from GET /listings).
    A channel id with the wrong channel is a 404. Every per-listing call takes ?channel=.
  - GET /listings: a bare array, `per_page` up to 100, `page` 1-based; "iterate by incrementing
    page until a response returns fewer items than per_page". Inactive listings are left out
    by default; a per-listing call on an inactive one is a 406 ("retrying does not help").
  - GET /listings/{id}/price_recommendations: `data` per stay date (stay_date, price, currency,
    min_stay, min_price, custom_type null|fixed|adjusted), top-level `base_price` (never null).
    Starts today in the listing's time zone; a Free listing only reaches 30 days.
  - GET /listings/{id}/price_calendar?start_date&end_date: a bare array per stay date with the
    live price, is_available and is_booked (available / booked / blocked), one row per unit.
  - GET /listings/{id}/custom_rates: active and upcoming custom rate periods, a value per
    weekday (null = that day unset); `fixed` is a price, `adjustment` a percentage.
  - 60 requests a minute per key (rolling); a 429 carries Retry-After. The metered ReadClient
    already waits out a 429 (Retry-After first); this module also spaces its own requests.
"""

from __future__ import annotations

import math
import re
import threading
import time
from datetime import date, timedelta
from urllib.parse import quote, urlencode

from _mvp_store import CannotAnalyze, utc_now

HOST = "api.usewheelhouse.com"
BASE = f"https://{HOST}/ss_api/v1"
UA = "RevenueManager/1.0"
PMS_NAME = "wheelhouse"
LISTINGS_PAGE = 100   # documented maximum per_page
MIN_GAP_SECONDS = 1.0  # 60 requests a minute per key, documented
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CHANNEL = re.compile(r"^[a-z0-9_.-]{1,40}$")
_LID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")

# The three stop lines a caller (our backend's wrapper) matches on. Keep the prefixes stable.
NOT_MAPPED = "NOT MAPPED TO WHEELHOUSE"
KEY_REFUSED = "WHEELHOUSE KEY REFUSED"
INACTIVE = "WHEELHOUSE LISTING INACTIVE"


class WheelhouseError(CannotAnalyze):
    """A Wheelhouse response this code will not stand behind."""


def listing_ref(lid, channel):
    """(channel listing id, channel) as the path and ?channel= take them."""
    lid = str(lid).strip() if lid is not None and not isinstance(lid, bool) else ""
    channel = str(channel or "").strip().lower()
    if not _LID.match(lid) or not _CHANNEL.match(channel):
        raise WheelhouseError(f"{NOT_MAPPED}: {lid!r} on channel {channel!r} is not a Wheelhouse listing "
                              "reference; run setup_properties.py --pricing wheelhouse again")
    return lid, channel


def number(value, what, *, nullable=False):
    if value is None and nullable:
        return None
    if isinstance(value, bool) or value is None:
        raise WheelhouseError(f"Wheelhouse {what} is not a number: {value!r}")
    try:
        out = float(value)
    except (TypeError, ValueError):
        raise WheelhouseError(f"Wheelhouse {what} is not a number: {value!r}") from None
    if not math.isfinite(out):
        raise WheelhouseError(f"Wheelhouse {what} is not a finite number")
    return out


def whole(value, what, *, nullable=False):
    if value is None and nullable:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != int(value):
        raise WheelhouseError(f"Wheelhouse {what} is not a whole number: {value!r}")
    return int(value)


def _currency(value, what):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Z]{3}", value):
        raise WheelhouseError(f"Wheelhouse {what} has no ISO currency")
    return value


def _window(start: date, end: date):
    return [(start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1)]


def stop_line(exc, lid, channel):
    """The plain reason for a refused read, by HTTP status (the ReadClient's message carries it)."""
    m = re.search(r"HTTP (\d{3})", str(exc))
    code = int(m[1]) if m else None
    where = f"listing {lid} on channel {channel}"
    if code == 401:
        return (f"{KEY_REFUSED}: Wheelhouse refused the API key (HTTP 401). Make a new key in Wheelhouse "
                "(Api Key page) and reconnect WHEELHOUSE_API_KEY.")
    if code == 403:
        return (f"{KEY_REFUSED}: this Wheelhouse key may not read {where} (HTTP 403). Use a key from the "
                "Wheelhouse account that owns or manages it.")
    if code == 404:
        return (f"{NOT_MAPPED}: Wheelhouse has no {where} (HTTP 404). Run setup_properties.py "
                "--pricing wheelhouse again.")
    if code == 406:
        return (f"{INACTIVE}: Wheelhouse no longer syncs {where} (HTTP 406). Reconnect its channel in "
                "Wheelhouse; rerunning does not help until it is active again.")
    if code == 422:
        return f"Wheelhouse has no market for {where} (HTTP 422), so it gives no price recommendations."
    if code == 423:
        return f"Wheelhouse is still generating prices for {where} (HTTP 423); run again in a few minutes."
    return None


# ------------------------------------------------------------------------------ pure parsers

def listing_row(a) -> dict:
    """One GET /listings item (or GET /listings/{id}) -> the normalized listing."""
    if not isinstance(a, dict):
        raise WheelhouseError("A Wheelhouse listing is not an object")
    lid, channel = listing_ref(a.get("id"), a.get("channel"))
    prefs = a.get("listing_preferences") if isinstance(a.get("listing_preferences"), dict) else {}
    loc = a.get("location") if isinstance(a.get("location"), dict) else {}
    ids = a.get("channel_ids") if isinstance(a.get("channel_ids"), dict) else {}
    return {
        "id": lid, "channel": channel, "wheelhouse_id": a.get("wheelhouse_id"), "pms": PMS_NAME,
        "name": a.get("title"), "nickname": a.get("nickname"),
        # null when Wheelhouse has none recorded; a run refuses that, setup only lists it
        "currency": a.get("currency"),
        "is_active": a.get("is_active") if isinstance(a.get("is_active"), bool) else None,
        "units": a.get("number_of_active_units"),
        # "only present when configured": absence is no min / no max, never zero
        "min": number(prefs.get("min_price"), "min_price", nullable=True),
        "max": number(prefs.get("max_price"), "max_price", nullable=True),
        "auto_posting": prefs.get("automatic_rate_posting_enabled")
        if isinstance(prefs.get("automatic_rate_posting_enabled"), bool) else None,
        "no_of_bedrooms": a.get("num_bedrooms"),
        "latitude": loc.get("latitude"), "longitude": loc.get("longitude"),
        "airbnb_id": str(ids["airbnb"]) if ids.get("airbnb") else None,
    }


def parse_recommendations(raw, start: date, end: date, currency: str) -> dict:
    """price_recommendations -> {"base", "auto_posting", "data": {date: row}} for exactly
    [start, end]. Every row must be in the listing's currency: nothing is converted."""
    if not isinstance(raw, dict) or not isinstance(raw.get("data"), list):
        raise WheelhouseError("Wheelhouse price recommendations have no data list")
    out = {}
    for r in raw["data"]:
        if not isinstance(r, dict) or not isinstance(r.get("stay_date"), str) or not _DATE.match(r["stay_date"]):
            raise WheelhouseError("A Wheelhouse price recommendation is unreadable")
        d = r["stay_date"]
        if d in out:
            raise WheelhouseError(f"Wheelhouse price recommendations repeat {d}")
        if not start.isoformat() <= d <= end.isoformat():
            continue
        if _currency(r.get("currency"), f"price on {d}") != currency:
            raise WheelhouseError(f"Wheelhouse priced {d} in {r['currency']}, the listing is in {currency}; "
                                  "nothing was converted")
        ct = r.get("custom_type")
        if ct not in (None, "fixed", "adjusted"):
            raise WheelhouseError(f"Wheelhouse custom_type {ct!r} on {d} is undocumented")
        out[d] = {"date": d, "price": number(r.get("price"), f"price on {d}"),
                  "min_stay": whole(r.get("min_stay"), f"min_stay on {d}", nullable=True),
                  "min_price": number(r.get("min_price"), f"min_price on {d}", nullable=True),
                  "custom_type": ct}
    want = _window(start, end)
    if sorted(out) != want:
        raise WheelhouseError(f"Wheelhouse price recommendations cover {len(out)} of the {len(want)} nights "
                              f"{start} to {end} (a Free Wheelhouse listing only gets 30 days)")
    return {"base": number(raw.get("base_price"), "base_price"),
            "auto_posting": raw.get("automatic_rate_posting_enabled")
            if isinstance(raw.get("automatic_rate_posting_enabled"), bool) else None,
            "data": out}


def parse_calendar(raw, start: date, end: date, currency: str) -> dict:
    """price_calendar -> {date: {"date", "price", "availability"}} for exactly [start, end].
    A multi-unit listing (unit_number above 0) is refused: one night, one price, here."""
    if not isinstance(raw, list):
        raise WheelhouseError("Wheelhouse price calendar is not a list")
    out = {}
    for r in raw:
        if not isinstance(r, dict) or not isinstance(r.get("stay_date"), str):
            raise WheelhouseError("A Wheelhouse calendar day is unreadable")
        d = r["stay_date"]
        if r.get("unit_number") not in (0, None):
            raise WheelhouseError("This Wheelhouse listing has several units; a multi-unit listing is not "
                                  "priced here")
        if d in out:
            raise WheelhouseError(f"Wheelhouse price calendar repeats {d}")
        if r.get("price") is not None and r.get("currency") not in (None, currency):
            raise WheelhouseError(f"Wheelhouse calendar shows {d} in {r.get('currency')}, the listing is in "
                                  f"{currency}; nothing was converted")
        avail, booked = r.get("is_available"), r.get("is_booked")
        if not isinstance(avail, bool) or not isinstance(booked, bool) or (avail and booked):
            raise WheelhouseError(f"Wheelhouse calendar state on {d} is unreadable or contradictory")
        out[d] = {"date": d, "price": number(r.get("price"), f"calendar price on {d}", nullable=True),
                  "availability": "available" if avail else "booked" if booked else "blocked"}
    want = _window(start, end)
    if sorted(out) != want:
        raise WheelhouseError(f"Wheelhouse price calendar does not cover exactly {start} to {end}")
    return out


def parse_custom_rates(raw, start: date, end: date) -> list:
    """custom_rates periods -> one row per dated night in [start, end] that a rate sets:
    {"date", "price"} (fixed) or {"date", "percentage_adjustment"}. Two rates on one night
    is refused: the docs say an overlap splits the older one, so a read never has two."""
    if not isinstance(raw, list):
        raise WheelhouseError("Wheelhouse custom rates are not a list")
    out = {}
    for r in raw:
        if not isinstance(r, dict) or r.get("rate_type") not in ("fixed", "adjustment"):
            raise WheelhouseError("A Wheelhouse custom rate is unreadable or of an undocumented type")
        if r.get("valid_until") is not None:
            continue  # archived (replaced or deleted); the docs say null means active
        try:
            first, last = date.fromisoformat(r["start_date"]), date.fromisoformat(r["end_date"])
        except (KeyError, TypeError, ValueError):
            raise WheelhouseError("A Wheelhouse custom rate has unreadable dates") from None
        day = max(first, start)
        while day <= min(last, end):
            value = r.get(WEEKDAYS[day.weekday()])
            if value is not None:
                d = day.isoformat()
                if d in out:
                    raise WheelhouseError(f"Two Wheelhouse custom rates set {d}")
                if r["rate_type"] == "fixed":
                    out[d] = {"date": d, "price": number(value, f"custom rate on {d}")}
                else:
                    out[d] = {"date": d, "percentage_adjustment": number(value, f"custom adjustment on {d}")}
            day += timedelta(days=1)
    return [out[d] for d in sorted(out)]


# ------------------------------------------------------------------------------ reader

_PACE_LOCK = threading.Lock()
_LAST = [0.0]


def _pace():
    """At most one Wheelhouse request a second from this process.
    shortcut: per process only; two runs at once on one key lean on the 429 + Retry-After wait,
    so space them out (or share a pacer) before running a whole portfolio in parallel."""
    with _PACE_LOCK:
        wait = _LAST[0] + MIN_GAP_SECONDS - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _LAST[0] = time.monotonic()


class WheelhouseSource:
    """GET-only reads through the metered ReadClient (which refuses any non-GET for this
    provider). Each read is normalized and validated before it is stored."""

    def __init__(self, client, connections):
        self.client = client
        self.connections = connections
        # The runner's jobs run in parallel and share the listing and recommendation reads: one
        # lock makes the second job reuse the first one's read instead of racing it (and the
        # requests are paced one a second anyway).
        self._lock = threading.RLock()

    def _fetch(self, *args):
        with self._lock:
            return self.client.fetch(*args)

    def _get(self, operation, path, params, ref=None):
        _pace()
        try:
            body, _ = self.client.request(
                "wheelhouse", operation, BASE + path + "?" + urlencode(params),
                headers={"X-Integration-Api-Key": self.connections.key("wheelhouse"),
                         "Accept": "application/json", "User-Agent": UA})
        except WheelhouseError:
            raise
        except CannotAnalyze as exc:
            why = stop_line(exc, *(ref or ("(all)", "(all)")))
            if why:
                raise WheelhouseError(why) from None
            raise
        return body

    def _account(self):
        return self.connections.account("wheelhouse")

    def listings(self) -> list:
        """Every ACTIVE listing the key can see (owned and managed), paged to the end."""
        def load():
            rows, seen = [], set()
            for n in range(1, 101):
                page = self._get("listings", "/listings", {"page": n, "per_page": LISTINGS_PAGE})
                if not isinstance(page, list):
                    raise WheelhouseError("Wheelhouse listings response is not a list")
                for item in page:
                    row = listing_row(item)
                    key = (row["id"], row["channel"])
                    if key in seen:
                        raise WheelhouseError("Wheelhouse listings repeat a listing across pages")
                    seen.add(key)
                    rows.append(row)
                if len(page) < LISTINGS_PAGE:
                    return rows
            raise WheelhouseError("Wheelhouse listings pagination exceeds the safety limit")

        return self._fetch("prices.wheelhouse.listings", [self._account()], load)

    def listing(self, lid, channel) -> dict:
        lid, channel = listing_ref(lid, channel)

        def load():
            row = listing_row(self._get("listing", f"/listings/{quote(lid, safe='')}", {"channel": channel},
                                        (lid, channel)))
            if (row["id"], row["channel"]) != (lid, channel):
                raise WheelhouseError("Wheelhouse returned another listing")
            if row["is_active"] is False:
                raise WheelhouseError(f"{INACTIVE}: Wheelhouse no longer syncs listing {lid} on channel "
                                      f"{channel}. Reconnect its channel in Wheelhouse.")
            _currency(row["currency"], "listing")
            return row

        return self._fetch("prices.wheelhouse.listing", [self._account(), lid, channel], load)

    def recommendations(self, lid, channel, start: date, days: int) -> dict:
        lid, channel = listing_ref(lid, channel)
        end = start + timedelta(days=days - 1)
        currency = self.listing(lid, channel)["currency"]

        def load():
            got = parse_recommendations(self._get(
                "price_recommendations", f"/listings/{quote(lid, safe='')}/price_recommendations",
                {"channel": channel}, (lid, channel)), start, end, currency)
            return {**got, "data": [got["data"][d] for d in sorted(got["data"])]}

        return self._fetch("prices.wheelhouse.recommendations",
                                 [self._account(), lid, channel, start.isoformat(), days], load)

    def calendar(self, lid, channel, start: date, days: int) -> dict:
        lid, channel = listing_ref(lid, channel)
        end = start + timedelta(days=days - 1)
        currency = self.listing(lid, channel)["currency"]

        def load():
            cal = parse_calendar(self._get(
                "price_calendar", f"/listings/{quote(lid, safe='')}/price_calendar",
                {"channel": channel, "start_date": start.isoformat(), "end_date": end.isoformat()},
                (lid, channel)), start, end, currency)
            # Wheelhouse gives no price-calculation time; the read time is the only honest stamp.
            return {"read_at": utc_now(), "data": [cal[d] for d in sorted(cal)]}

        return self._fetch("prices.wheelhouse.calendar",
                                 [self._account(), lid, channel, start.isoformat(), days], load)

    def custom_rates(self, lid, channel, start: date, days: int) -> list:
        lid, channel = listing_ref(lid, channel)
        end = start + timedelta(days=days - 1)
        return self._fetch(
            "overrides.wheelhouse", [self._account(), lid, channel, start.isoformat(), days],
            lambda: parse_custom_rates(self._get(
                "custom_rates", f"/listings/{quote(lid, safe='')}/custom_rates", {"channel": channel},
                (lid, channel)), start, end))
