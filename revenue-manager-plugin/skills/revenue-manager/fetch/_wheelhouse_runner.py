"""Wheelhouse as the 90-day runner's pricing tool: the same DEGRADED mode as Beyond
(_beyond_runner), with every input Wheelhouse's API does not give named on the card.

The analysis is Beyond's degraded path unchanged (_mvp_analysis, pricing="wheelhouse"): the
same min-price rule, the same review scenarios against AirROI's ADR quartiles, the same sync
check. This module only turns Wheelhouse reads into the runner's shapes and names the gaps:

  market percentiles  none read from Wheelhouse here: "market comparison unavailable"; AirROI
                      comps, when connected, are the only market reference.
  rule attribution    PriceLabs-only; Wheelhouse's rules are not graded.
  per-night min stay  Wheelhouse gives one; the PMS sync check does not compare it yet.
  calculation time    none: freshness is the time the calendar was READ.
  max price           may be unset: treated as no ceiling, never invented.
  suggestions pile    none: skipped.

Quoted price = the live price Wheelhouse sees on the channel (price_calendar), else its
recommendation; the recommendation is kept as `suggested` for floor pinning.
"""

from __future__ import annotations

from datetime import date, timedelta

from _beyond_runner import GAP_NO_RAISE, comp_reference
from _calendar import pricelabs_status, validate_calendar
from _mvp_store import CannotAnalyze
from _wheelhouse import NOT_MAPPED, WheelhouseSource

TOOL = "wheelhouse"
STATUS = {"available": "", "booked": "booked", "blocked": "blocked"}

GAP_RULES = "Rule check is PriceLabs-only; Wheelhouse rules not graded."
GAP_MIN_STAY = ("Wheelhouse's per-night min stay is read but not compared with the PMS yet: the PMS sync "
                "check compared prices and bookings only.")
GAP_PILE = "Wheelhouse has no suggestions list like PriceLabs' actions and nudges; skipped."
GAP_CEILING = "No max price is set in Wheelhouse: treated as no ceiling. None was invented."
GAP_NO_MARKET = "market comparison unavailable: this runner reads no market data from Wheelhouse"
GAP_POSTING_OFF = ("Automatic rate posting is OFF for this listing in Wheelhouse: its recommendations are not "
                   "reaching the channel, so the quoted price may not be Wheelhouse's.")


def runner_listing(row: dict, recs: dict) -> dict:
    """The runner's listing shape. min/max from the listing's preferences (absent = none);
    base is the base price the recommendations are computed from (never null, documented)."""
    return {"id": row["id"], "pms": TOOL, "name": row.get("name"), "currency": row["currency"],
            "min": row.get("min"), "base": recs["base"], "max": row.get("max"),
            "no_of_bedrooms": row.get("no_of_bedrooms"), "latitude": row.get("latitude"),
            "longitude": row.get("longitude"),
            "enabled": recs["auto_posting"] if recs.get("auto_posting") is not None else row.get("auto_posting")}


def runner_prices(recs: dict, cal: dict, start: date, days: int) -> dict:
    by_date = {r["date"]: r for r in cal["data"]}
    rows = []
    for r in recs["data"]:
        live = by_date.get(r["date"]) or {}
        rows.append({
            "date": r["date"],
            "price": live["price"] if live.get("price") is not None else r["price"],
            "suggested": r["price"],
            "min_stay": r.get("min_stay"),
            "booking_status": STATUS.get(live.get("availability"), f"undocumented:{live.get('availability')}"),
            "unbookable": 0,
            "effective_min_price": r.get("min_price"),
            "effective_max_price": None,
            "override_type": {"fixed": "fixed", "adjusted": "percentage"}.get(r.get("custom_type")),
        })
    end = start + timedelta(days=days - 1)
    validate_calendar(rows, "Wheelhouse", pricelabs_status, start.isoformat(), end.isoformat())
    return {"read_at": cal["read_at"], "data": rows}


def runner_overrides(rows: list) -> list:
    out = []
    for r in rows:
        if "price" in r:
            out.append({"date": r["date"], "price": r["price"], "price_type": "fixed"})
        else:
            out.append({"date": r["date"], "price": r["percentage_adjustment"], "price_type": "percent"})
    return out


def gaps(market, listing, prices, comps) -> list:
    """Every input the Wheelhouse card priced without, in plain words, for the top of the card."""
    out = [f"Market percentiles: {market.get('reason') or GAP_NO_MARKET}."]
    ref = comp_reference(comps)
    if ref:
        out.append(f"Comp source: {ref['source']} (historical booked rates, not forward asks) is the only "
                   "market reference on this card.")
    else:
        out.append("No comp source: AirROI is not connected or returned no usable comps, so no night is "
                   "compared with a market and no dated price review is emitted.")
    if not (ref and ref.get("adr_p25") is not None):
        out.append(GAP_NO_RAISE)
    out.append(GAP_RULES)
    out.append(GAP_MIN_STAY)
    out.append(f"Freshness: Wheelhouse gives no price-calculation time; prices are as read at "
               f"{prices.get('read_at')}.")
    if listing.get("max") is None:
        out.append(GAP_CEILING)
    out.append(GAP_PILE)
    if listing.get("enabled") is False:
        out.append(GAP_POSTING_OFF)
    return out


def wheelhouse_jobs(settings, client, connections, start: date, days: int) -> dict:
    """The Wheelhouse reads for one run, by the channel listing id + channel setup stored."""
    lid, channel = settings.get("wheelhouse_listing_id"), settings.get("wheelhouse_channel")
    if not lid or not channel:
        raise CannotAnalyze(f"{NOT_MAPPED}: this property has no Wheelhouse listing on record; run "
                            "setup_properties.py --pricing wheelhouse first")
    src = WheelhouseSource(client, connections)
    return {
        "listing": lambda: runner_listing(src.listing(lid, channel), src.recommendations(lid, channel, start, days)),
        "prices": lambda: runner_prices(src.recommendations(lid, channel, start, days),
                                        src.calendar(lid, channel, start, days), start, days),
        "overrides": lambda: runner_overrides(src.custom_rates(lid, channel, start, days)),
        "market": lambda: {"status": "unavailable", "reason": GAP_NO_MARKET},
    }
