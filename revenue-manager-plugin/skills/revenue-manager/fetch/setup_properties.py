#!/usr/bin/env python3
"""First-run setup for the summit Revenue Manager (any of the 8 PMSs, with PriceLabs, Beyond or PMS pricing).

    python3 fetch/setup_properties.py --markup airbnb=16 --markup vrbo=20 --dry-run
    python3 fetch/setup_properties.py --markup airbnb=16 --markup vrbo=20
    python3 fetch/setup_properties.py --markup airbnb=16 --markup vrbo=20 --markup-for "Lake House:vrbo=24"
    python3 fetch/setup_properties.py --markup airbnb=16 --min-price "Lake House=140"
    python3 fetch/setup_properties.py --markup airbnb=16 --pricing beyond   (Beyond users)
    python3 fetch/setup_properties.py --markup airbnb=16 --pricing wheelhouse   (Wheelhouse users)

The 90-day runner will not price a property without one `property_config` row that maps it
to PriceLabs (and RankBreeze, if connected) and carries the operator's channel markups. A
brand-new `str-secrets-summit` project has none. This builds them:

  1. creates the tables (migrations 001-004 from this plugin, verbatim; all idempotent)
  2. lists every listed Hospitable property (Hospitable is the source of truth for what exists)
  3. checks each one really exists in PriceLabs under the same id, PMS `smartbnb`
     (measured 2026-09-24 on 6 of 6 live listings: PriceLabs uses the Hospitable property id),
     else by its booking-site listing ids (a listing PriceLabs still keys by an older PMS id;
     a unique match or nothing, stored as settings.pricelabs_listing_id), or, with Beyond as the pricing tool (--pricing beyond, or auto when only Beyond is
     connected), finds its Beyond listing: the PMS id on a channel listing named for the PMS,
     else the Airbnb room id on an `airbnb` channel listing, else the exact name. A unique match
     or nothing; two candidates is "not guessed". Stored as settings.beyond_listing_id
     (DOCS-ONLY: Beyond's `channel-listings`, references/beyond.md). With --pricing wheelhouse
     the same three tiers find its Wheelhouse listing (a channel named for the PMS, the Airbnb
     room id, the exact title or nickname), stored as settings.wheelhouse_listing_id (the
     channel's listing id) + settings.wheelhouse_channel (DOCS-ONLY: _wheelhouse.py)
  4. finds its RankBreeze listing by Airbnb room id, if RankBreeze is connected
  5. writes one row per property, merged into any row already there

Ask the operator first: which booking sites they list on, and the markup they add on each one.
Every OTA matters equally: a markup is required for every booking site they name AND for every
OTA the PMS says a property is listed on; a missing one stops setup and is named. Hospitable,
Guesty and OwnerRez report every channel a property is on; Hostaway and Hostfully only its Airbnb
listing; Lodgify, Smoobu and Uplisting none, so there the operator's answer is the only source.
No channel is special. A property
whose markup differs from the rest gets --markup-for "<property id or exact name>:<channel>=<pct>".
A calendar-vs-PriceLabs ratio is NOT a markup, so never infer it.

Nothing here changes a price. Reads use the runner's read-only transport. The only writes are
the migration files and the property_config upsert, both to the attendee's own Supabase.

Each row also records who owns the nightly prices, `pricing_tool`: "pricelabs" when the
property maps to a PriceLabs listing, "beyond" when Beyond sets them (--pricing beyond, or
auto with only BEYOND_TOKEN connected; --pricing-tool is the same flag), else null (the PMS owns
them). A Beyond property that cannot be mapped, or a Beyond user with no BEYOND_TOKEN, is still
written as "beyond" with a named pricing_gap, so no PMS price write slips through.
The PMS calendar writer refuses a PMS price write while a pricing tool owns the listing. An
optional operator floor, `min_price` (--min-price "<property id or exact name>=<amount>", repeat
per property), is the floor the calendar writer uses when the PMS reports none; without any
floor it refuses price cuts. A property not named keeps whatever min_price it already has.

PER PROPERTY: with --pricing auto and two or more of PriceLabs, Beyond and Wheelhouse connected,
each property gets the first tool that has it: PriceLabs (its PMS id is a PriceLabs listing), else
Beyond (mapped as above), else Wheelhouse (mapped as above). Its row records that tool, and its
line says which tool prices it. A property none of them has gets no row and one
"NOT IN ANY CONNECTED PRICING TOOL" line naming why for each tool. With one tool connected (or an
explicit --pricing) everything above is unchanged.

Exit 0: rows written (or, with --dry-run, shown). Unmapped properties are listed loudly.
Exit 2: cannot set up (no Supabase connection, no key for the chosen PMS, nothing mapped).
No PriceLabs key is NOT a stop (a Beyond user may have none): rows are written with a named
`pricing_gap`, and the 90-day runner says so instead of pricing.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import http.client
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _mvp_config import SUPABASE_SERVER, Connections, utf8_console  # noqa: E402
from _mvp_pms import normalize_property  # noqa: E402
from _mvp_recommendations import _lit  # noqa: E402
from _mvp_sources import Sources  # noqa: E402
from _mvp_store import CannotAnalyze, ReadClient, Store  # noqa: E402
from _beyond import BeyondSource  # noqa: E402
from _wheelhouse import WheelhouseSource  # noqa: E402

PMS_NAME = "smartbnb"  # PriceLabs' name for Hospitable
MAX_DELTA = 0.15       # PRD D8
MIGRATIONS = Path(__file__).resolve().parents[3] / "migrations"
_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_CHANNEL = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
# PMS and operator spellings of the same booking site, keyed by the name with punctuation removed.
CHANNEL_ALIASES = {"homeaway": "vrbo", "homeaway2": "vrbo", "vrbo": "vrbo", "abritel": "vrbo",
                   "bookingcom": "booking", "booking": "booking", "airbnb": "airbnb", "airbnb2": "airbnb",
                   "airbnbofficial": "airbnb", "expedia": "expedia", "tripadvisor": "tripadvisor", "hometogo": "hometogo",
                   # Google Vacation Rentals sells the direct-booking site's price (Hospitable calls it
                   # gvr), so it needs no markup of its own and uses the direct one (Ryan 2026-09-26).
                   # It is still its own name (S2-040): a host whose Google markup differs from direct
                   # (10% vs 5%) gives --markup google=10, and folding it into direct refused that as
                   # "direct given twice".
                   "gvr": "google", "googlevacationrentals": "google", "google": "google",
                   "googlevr": "google"}
# Channels a PMS reports that are not an OTA, so they carry no markup requirement. Google is here:
# with no google markup stored it uses the direct one.
NOT_OTA = {"direct", "google", "manual", "website", "owner", "block", "blocked", "other", "hospitable",
           "guesty", "ownerrez", "hostaway", "hostfully", "lodgify", "smoobu", "uplisting", "none"}


class SetupError(Exception):
    """Exit 2: setup cannot produce rows it can stand behind."""


# ------------------------------------------------------------------------------ pure parts

def channel_name(raw) -> str:
    """One name per booking site: 'Booking.com', 'booking_com' and 'booking' are the same OTA."""
    text = str(raw or "").strip().lower()
    return CHANNEL_ALIASES.get(re.sub(r"[^a-z0-9]", "", text), text)


def _markup_pair(item, flag="--markup"):
    if "=" not in str(item):
        raise SetupError(f"{flag} takes channel=percent, e.g. vrbo=20 (got {item!r})")
    raw, value = str(item).rsplit("=", 1)
    channel = channel_name(raw)
    if not _CHANNEL.match(channel):
        raise SetupError(f"{raw.strip()!r} is not a channel name")
    try:
        pct = float(value)
    except ValueError:
        raise SetupError(f"{channel} markup {value!r} is not a number") from None
    if not math.isfinite(pct) or not 0 <= pct <= 500:
        raise SetupError(f"{channel} markup must be between 0 and 500 percent")
    return channel, pct


def parse_markups(items) -> dict:
    """{channel: percent}, one per booking site the operator lists on. No channel is special."""
    out = {}
    for item in items or []:
        channel, pct = _markup_pair(item)
        if channel in out:
            raise SetupError(f"{channel} given twice")
        out[channel] = pct
    if not out:
        raise SetupError("A markup is required for every booking site you list on, "
                         "e.g. --markup airbnb=16 --markup vrbo=20")
    return out


def parse_property_markups(items) -> dict:
    """{property id or exact name: {channel: percent}}, from --markup-for "<property>:<channel>=<pct>".
    Overrides the portfolio markup for that property and channel only."""
    out = {}
    for item in items or []:
        if ":" not in str(item):
            raise SetupError(f'--markup-for takes "<property id or exact name>:<channel>=<percent>" (got {item!r})')
        who, pair = str(item).rsplit(":", 1)
        who = who.strip()
        if not who:
            raise SetupError(f"--markup-for {item!r} names no property")
        channel, pct = _markup_pair(pair, "--markup-for")
        key = next((k for k in out if k.casefold() == who.casefold()), who)
        if channel in out.setdefault(key, {}):
            raise SetupError(f"--markup-for gives {who} a {channel} markup twice")
        out[key][channel] = pct
    return out


def one_property(who: str, props: list, flag: str) -> str:
    """The id of the one listed property named `who` (id or exact name). A per-property setting that
    silently lands nowhere is a setting the operator thinks they have and do not."""
    hits = [p for p in props if str(p.get("id")) == who
            or str(p.get("name") or "").casefold() == who.casefold()]
    if len(hits) != 1:
        raise SetupError(f"{flag} {who!r} matches {len(hits)} listed properties; use the exact property id or name")
    return str(hits[0]["id"])


def match_property_markups(per_property: dict, props: list) -> dict:
    """{property id: {channel: percent}}."""
    out = {}
    for who, values in per_property.items():
        out.setdefault(one_property(who, props, "--markup-for"), {}).update(values)
    return out


def listed_channels(prop: dict) -> set:
    """The OTAs the PMS says this property is listed on (empty when the PMS does not report it)."""
    names = {channel_name(x.get("platform")) for x in prop.get("listings") or [] if x.get("platform")}
    return {n for n in names if n and n not in NOT_OTA}


# PMSs measured to report EVERY channel a property is on (Hospitable, live 2026-09-26: airbnb, vrbo,
# booking, gvr). Only for these is a portfolio OTA markup left off a property that is not on that
# OTA; a PMS that reports only some channels keeps every markup the operator gave.
REPORTS_ALL_CHANNELS = {"hospitable"}


def property_markups(prop: dict, markups: dict, overrides: dict, pms: str = None):
    """(the property's markups, the OTAs it is listed on that have none)."""
    listed = listed_channels(prop)
    values = {k: v for k, v in markups.items()
              if not (pms in REPORTS_ALL_CHANNELS and listed and k not in NOT_OTA and k not in listed)}
    values.update(overrides.get(str(prop.get("id")), {}))
    return values, sorted(listed - set(values))


def parse_min_prices(items) -> dict:
    """{property id or exact name: floor in the property's own currency}, from
    --min-price "<property>=<amount>". Never a portfolio-wide number: floors are per property."""
    out = {}
    for item in items or []:
        if "=" not in str(item):
            raise SetupError(f'--min-price takes "<property id or exact name>=<amount>" (got {item!r})')
        who, value = str(item).rsplit("=", 1)
        who = who.strip()
        if not who:
            raise SetupError(f"--min-price {item!r} names no property")
        if who.casefold() in {k.casefold() for k in out}:
            raise SetupError(f"--min-price given twice for {who}")
        try:
            amount = float(value)
        except ValueError:
            raise SetupError(f"--min-price for {who}: {value!r} is not a number") from None
        if not math.isfinite(amount) or amount <= 0:
            raise SetupError(f"--min-price for {who} must be above zero")
        out[who] = amount
    return out


def match_min_prices(min_prices: dict, props: list) -> dict:
    """{property id: floor}. Every name given must match exactly one property: a floor that
    silently lands nowhere is a floor the operator thinks they have and do not."""
    out = {}
    for who, amount in min_prices.items():
        hits = [p for p in props if str(p.get("id")) == who
                or str(p.get("name") or "").casefold() == who.casefold()]
        if len(hits) != 1:
            raise SetupError(f"--min-price {who!r} matches {len(hits)} listed properties; use the exact "
                             "property id or name")
        out[str(hits[0]["id"])] = amount
    return out


def pricing_tool_for(mapped_to_pricelabs: bool, stated: str = "auto"):
    """PriceLabs when the property maps to a PriceLabs listing; Beyond when the operator says so;
    otherwise None (the PMS owns the prices)."""
    if mapped_to_pricelabs:
        return "pricelabs"
    return stated if stated in ("beyond", "wheelhouse") else None


def airbnb_ids(prop: dict) -> list:
    """Every distinct Airbnb listing id the PMS links to this property. Two is normal: a parent
    and child listing, or a second unit (a cottage) rented on its own."""
    out = []
    for x in prop.get("listings") or []:
        pid = str(x.get("platform_id") or "")
        if channel_name(x.get("platform")) == "airbnb" and pid and pid not in out:
            out.append(pid)
    return out


def parse_airbnb_choices(items) -> dict:
    """{property id or exact name: Airbnb room id}, from --airbnb-for "<property>=<room id>"."""
    out = {}
    for item in items or []:
        if "=" not in str(item):
            raise SetupError(f'--airbnb-for takes "<property id or exact name>=<Airbnb room id>" (got {item!r})')
        who, room = (x.strip() for x in str(item).rsplit("=", 1))
        if not who or not room:
            raise SetupError(f"--airbnb-for {item!r} needs a property and an Airbnb room id")
        out[who] = room
    return out


def pick_airbnb(prop: dict, rb_listings: list, chosen: str = None):
    """(the Airbnb id to rank this property by, a note or None). One linked listing is used as is.
    With two or more (parent/child, or a second unit) the one RankBreeze tracks is used when
    exactly one is tracked; otherwise nothing is guessed and the note names the ids to choose from."""
    ids = airbnb_ids(prop)
    if chosen:
        if chosen not in ids:
            raise SetupError(f"--airbnb-for {prop.get('name') or prop.get('id')}: {chosen} is not one of its "
                             f"Airbnb listings ({', '.join(ids) or 'none'})")
        return chosen, "Airbnb listing chosen with --airbnb-for"
    if len(ids) <= 1:
        return (ids[0] if ids else None), None
    tracked = [i for i in ids if rb_listings and match_rankbreeze(i, rb_listings)]
    if len(tracked) == 1:
        return tracked[0], f"{len(ids)} Airbnb listings; ranked by the one RankBreeze tracks ({tracked[0]})"
    return None, (f"{len(ids)} Airbnb listings (a parent/child pair or a second unit): {', '.join(ids)}. "
                  f"Pick the one to rank with --airbnb-for \"{prop.get('name') or prop.get('id')}=<room id>\"")


def airbnb_id(prop: dict):
    ids = [str(x.get("platform_id")) for x in prop.get("listings") or []
           if str(x.get("platform", "")).lower() == "airbnb" and x.get("platform_id")]
    return ids[0] if len(ids) == 1 else None


def match_rankbreeze(room_id, rb_listings):
    if not room_id:
        return None
    hits = [str(x["id"]) for x in rb_listings if str(x.get("room_id")) == str(room_id) and x.get("id") is not None]
    return hits[0] if len(hits) == 1 else None


PRICELABS_GAP = ("No pricing tool (PriceLabs or Beyond) is connected, so this property has no pricing-tool "
                 "mapping; the 90-day runner cannot price it until one is connected and "
                 "setup_properties.py is run again")
BEYOND_UNCONNECTED_GAP = ("Beyond sets this property's prices, but BEYOND_TOKEN is not connected, so the "
                          "90-day runner cannot read Beyond; connect it and run setup_properties.py "
                          "--pricing beyond again")
WHEELHOUSE_UNCONNECTED_GAP = ("Wheelhouse sets this property's prices, but WHEELHOUSE_API_KEY is not connected, "
                              "so the 90-day runner cannot read Wheelhouse; connect it and run "
                              "setup_properties.py --pricing wheelhouse again")


def _name(value) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


def match_beyond(prop: dict, listings: list, pms: str):
    """(Beyond listing id, how it matched) or (None, why not). Tried strongest first; a tier
    with two or more candidates STOPS the search ("not guessed") instead of falling through to
    a weaker one. Listings are BeyondSource.listings() rows (channels = channel-listings)."""
    def on(channel, value):
        return [x for x in listings if value and any(
            str(c.get("channel", "")).lower() == channel and str(c.get("channel_id")) == str(value)
            for c in x.get("channels") or [])]
    names = {_name(prop.get("name")), _name(prop.get("public_name"))} - {""}
    for how, hits in ((f"{PMS_LABEL.get(pms, pms)} id", on(pms, prop.get("id"))),
                      ("Airbnb id", on("airbnb", airbnb_id(prop))),
                      ("exact name", [x for x in listings if _name(x.get("name")) in names])):
        if len(hits) == 1:
            return str(hits[0]["id"]), how
        if hits:
            return None, f"{len(hits)} Beyond listings share its {how}; not guessed"
    return None, "no Beyond listing has its PMS id, Airbnb id or exact name"


def match_wheelhouse(prop: dict, listings: list, pms: str):
    """((channel listing id, channel), how it matched) or (None, why not). Same tiers and the same
    "not guessed" stop as match_beyond. Listings are WheelhouseSource.listings() rows."""
    names = {_name(prop.get("name")), _name(prop.get("public_name"))} - {""}
    ab = airbnb_id(prop)
    for how, hits in ((f"{PMS_LABEL.get(pms, pms)} id",
                       [x for x in listings if x["channel"] == pms and x["id"] == str(prop.get("id"))]),
                      ("Airbnb id", [x for x in listings if ab and ab in (x.get("airbnb_id"),
                                     x["id"] if x["channel"] == "airbnb" else None)]),
                      ("exact name", [x for x in listings if names & {_name(x.get("name")), _name(x.get("nickname"))}])):
        if len(hits) == 1:
            return (hits[0]["id"], hits[0]["channel"]), how
        if hits:
            return None, f"{len(hits)} Wheelhouse listings share its {how}; not guessed"
    return None, "no active Wheelhouse listing has its PMS id, Airbnb id or exact name"


def _ota_ids(pairs) -> dict:
    """{booking site: {listing ids}} from (channel, listing id) pairs; direct, manual and the
    PMS's own channels are left out (their ids say nothing about which home it is)."""
    out = {}
    for channel, lid in pairs:
        channel = channel_name(channel)
        if lid and channel not in NOT_OTA:
            out.setdefault(channel, set()).add(str(lid))
    return out


def match_pricelabs_by_channel(prop: dict, pl_rows: list, pms_ids, allowed_pms=None) -> tuple:
    """(PriceLabs listing id, its pms name, how) or (None, None, why not), for a property no
    PriceLabs listing has under its PMS id. PriceLabs can still key a listing by an older PMS
    id: a Hospitable listing from its Smartbnb days keeps a numeric id in PriceLabs while
    Hospitable now reports a UUID (live 2026-09-29, a parent/child pair). The match is on the
    booking-site listing ids (Airbnb room id, VRBO id, ...): every site both sides report must
    agree, the PriceLabs listing must not be another PMS property's by id, and it must be the
    only one. Two candidates is "not guessed". `allowed_pms` (the PriceLabs PMS names this PMS's
    id-matched listings use) keeps out a listing under another integration, such as a stale copy
    from a previous PMS: writes to it would read back verified and reach no calendar."""
    mine = _ota_ids((x.get("platform"), x.get("platform_id")) for x in prop.get("listings") or [])
    if not mine:
        return None, None, "no PriceLabs listing has this PMS id, and it has no booking-site listing to match by"
    hits, elsewhere = [], []
    for r in pl_rows:
        if not r.get("id") or not r.get("pms") or str(r["id"]) in pms_ids:
            continue
        theirs = _ota_ids((c.get("channel_name"), c.get("channel_listing_id"))
                          for c in r.get("channel_listing_details") or [] if isinstance(c, dict))
        shared = mine.keys() & theirs.keys()
        if shared and all(mine[c] & theirs[c] for c in shared):
            if allowed_pms and r["pms"] not in allowed_pms:
                elsewhere.append(r)
                continue
            hits.append((r, sorted(shared)))
    if len(hits) == 1:
        (r, sites), = hits
        return str(r["id"]), r["pms"], f"by {' and '.join(sites)} listing id, PriceLabs id {r['id']}"
    if hits:
        return None, None, (f"no PriceLabs listing has this PMS id, and {len(hits)} share its booking-site "
                            "listing ids; not guessed")
    if elsewhere:
        names = ", ".join(sorted({f"{r['id']} (PriceLabs PMS {r['pms']!r})" for r in elsewhere}))
        return None, None, (f"no PriceLabs listing has this PMS id; its booking-site ids match {names}, which "
                            f"is not under this PMS's PriceLabs name ({', '.join(sorted(allowed_pms))}), "
                            "so it is not taken")
    return None, None, "no PriceLabs listing has this PMS id or its booking-site listing ids"


def match_all_by_channel(props: list, pl_rows: list, pms_ids, allowed_pms=None) -> dict:
    """{property id: (PriceLabs id, pms, how)} for the properties no PriceLabs listing has by id.
    One PriceLabs listing is never given to two properties (a parent/child pair can share a
    booking-site listing): every property that matched it is left unmapped and says why."""
    out = {str(p["id"]): match_pricelabs_by_channel(p, pl_rows, pms_ids, allowed_pms) for p in props}
    claimed = {}
    for pid, (lid, _, _) in out.items():
        if lid:
            claimed.setdefault(lid, []).append(pid)
    for lid, pids in claimed.items():
        if len(pids) > 1:
            for pid in pids:
                out[pid] = (None, None, f"PriceLabs listing {lid} matches {len(pids)} properties by booking-site "
                                        "listing ids; not guessed")
    return out


def build_settings(property_id, airbnb, rankbreeze, markups, now, pms_name=PMS_NAME, pms_source="hospitable",
                   intellihost=None, pricelabs=True, pricing_tool="auto", min_price=None, beyond=None,
                   gap=None, pricelabs_id=None, wheelhouse=None) -> dict:
    """`beyond` is the mapped Beyond listing id (the runner reads Beyond through it). `gap`
    names why a property the operator prices in Beyond has no mapping yet. `pricelabs_id` is
    the PriceLabs listing id when it is not the PMS property id. `wheelhouse` is the mapped
    (channel listing id, channel) pair."""
    tool = "beyond" if beyond else "wheelhouse" if wheelhouse else pricing_tool_for(pricelabs, pricing_tool)
    settings = {
        "pms_source": pms_source,
        # Always written (null when mapped) so a re-run after connecting a pricing tool clears
        # it: the upsert MERGES settings, it never drops a key.
        "pricing_gap": None if (pricelabs or beyond or wheelhouse) else (
            gap or {"beyond": BEYOND_UNCONNECTED_GAP, "wheelhouse": WHEELHOUSE_UNCONNECTED_GAP}.get(
                tool, PRICELABS_GAP)),
        # Always written for the same reason: the calendar writer reads it to refuse PMS price
        # writes that the pricing tool would overwrite on its next sync. The runner's
        # --pricing auto follows it.
        "pricing_tool": tool,
        "max_delta_pct": MAX_DELTA,
        "channel_markup_pct": dict(markups),
        "channel_markup_source": {
            "source_type": "operator_confirmed",
            "confirmed_at": now.isoformat(timespec="seconds").replace("+00:00", "Z"),
            "note": "Stated by the operator during first-run setup. A calendar sync ratio is not a markup.",
        },
    }
    if pricelabs:
        settings["pms_name"] = pms_name
        settings["pricelabs_listing_id"] = pricelabs_id or property_id
    if airbnb:
        settings["airbnb_listing_id"] = airbnb
    if rankbreeze:
        settings["rankbreeze_listing_id"] = rankbreeze
    if intellihost:
        settings["intellihost_property_id"] = intellihost
    if beyond:
        settings["beyond_listing_id"] = str(beyond)
    if wheelhouse:
        settings["wheelhouse_listing_id"], settings["wheelhouse_channel"] = (str(v) for v in wheelhouse)
    if min_price is not None:
        settings["min_price"] = float(min_price)
    return settings


def upsert_statement(rows) -> str:
    values = []
    for r in rows:
        if not _ID.match(str(r["property_id"])):
            raise SetupError(f"{r['property_id']!r} is not a plain identifier; refusing to build SQL")
        values.append(f"({_lit(r['property_id'])}, {_lit(r['display_name'] or '')}, "
                      f"{_lit(json.dumps(r['settings'], sort_keys=True))}::jsonb)")
    return ("INSERT INTO public.property_config (property_id, display_name, settings) VALUES\n  "
            + ",\n  ".join(values)
            + "\nON CONFLICT (property_id) DO UPDATE SET display_name = EXCLUDED.display_name, "
              "settings = property_config.settings || EXCLUDED.settings, updated_at = now();")


def migration_files():
    files = sorted(MIGRATIONS.glob("0*.sql"))
    if not files:
        raise SetupError(f"No migration files found in {MIGRATIONS}; the bundle is incomplete")
    return files


# ------------------------------------------------------------------------------ I/O

def post_sql(project: str, token: str, sql: str) -> None:
    if not _ID.match(project or ""):
        raise SetupError("The Supabase project ref is unreadable")
    req = urllib.request.Request(
        f"https://api.supabase.com/v1/projects/{project}/database/query",
        data=json.dumps({"query": sql, "read_only": False}).encode(), method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                 "User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read()[:300].decode("utf-8", "replace")
        if exc.code == 401:
            raise SetupError("Supabase HTTP 401: the Supabase access token expired or wrong; "
                             "re-run the connections kit's Supabase step") from None
        raise SetupError(f"Supabase HTTP {exc.code}: {detail}") from None
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError):
        raise SetupError("Supabase is unreachable") from None


def rankbreeze_listings(client: ReadClient, url: str) -> list:
    """Every RankBreeze listing, paged by cursor, through the runner's read-only transport."""
    from _mcp_rpc import McpRpc
    rpc = McpRpc(client, "rankbreeze", url, client_name="revenue-manager-setup", label="RankBreeze")
    out, cursor = [], None
    for _ in range(20):
        args = {"status": "all", "limit": 60, **({"cursor": cursor} if cursor else {})}
        result = rpc.tool("get_user_listings", args)
        texts = [x["text"] for x in result.get("content", []) if x.get("type") == "text"]
        if result.get("isError") or len(texts) != 1:
            raise CannotAnalyze("Unreadable RankBreeze listing inventory")
        raw = json.loads(texts[0])
        if not isinstance(raw.get("listings"), list):
            raise CannotAnalyze("RankBreeze listing inventory has no listings array")
        out.extend(raw["listings"])
        cursor = raw.get("nextCursor")
        if not cursor:
            return out
    raise CannotAnalyze("RankBreeze listing inventory did not finish paging")


PMS_LABEL = {"hospitable": "Hospitable", "guesty": "Guesty", "ownerrez": "OwnerRez"}
PRICE_OWNER = {"pricelabs": "PriceLabs", "beyond": "Beyond", "wheelhouse": "Wheelhouse"}


def main(argv=None) -> int:
    utf8_console()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--markup", action="append", default=[],
                    help="channel=percent for every booking site you list on, e.g. airbnb=16 (repeat)")
    ap.add_argument("--airbnb-for", action="append", default=[],
                    help='the Airbnb listing to rank a property by when it has two: "<property id or exact name>=<room id>"')
    ap.add_argument("--markup-for", action="append", default=[],
                    help='one property\'s markup when it differs: "<property id or exact name>:<channel>=<percent>" (repeat)')
    ap.add_argument("--dry-run", action="store_true", help="show the rows; write nothing")
    ap.add_argument("--list-sites", action="store_true",
                    help="print the booking sites the PMS reports for each property and stop; no markups "
                         "needed, nothing written. Run this first, then ask only for the markup on each site")
    ap.add_argument("--min-price", action="append", default=[],
                    help='operator floor per property: "<property id or exact name>=<amount>" (repeat)')
    ap.add_argument("--pricing", "--pricing-tool", dest="pricing", choices=("auto", "pricelabs", "beyond", "wheelhouse"),
                    default="auto", help="who sets the prices: auto (PriceLabs if connected, else Beyond, else "
                    "Wheelhouse, else the PMS), pricelabs, beyond or wheelhouse (maps each property to its "
                    "listing in that tool)")
    from _pms_registry import SUPPORTED as PMS_SUPPORTED
    ap.add_argument("--pms", default="auto",
                    help="auto (the one connected; required when two PMSs are connected), or one of: "
                         + ", ".join(PMS_SUPPORTED))
    ap.add_argument("--env-file", action="append", default=[])
    from _cache import cache_dir
    # One cache root for the workbench and every reducer's JSON cache (RC_CACHE_DIR, then
    # XDG_CACHE_HOME, then ~/.cache); the two used to disagree when XDG_CACHE_HOME was set.
    ap.add_argument("--db", type=Path, default=Path(cache_dir()) / "workbench.sqlite3")
    args = ap.parse_args(argv)
    store = None
    try:
        markups = {} if args.list_sites else parse_markups(args.markup)
        per_property = parse_property_markups(args.markup_for)
        airbnb_choice = parse_airbnb_choices(args.airbnb_for)
        min_prices = parse_min_prices(args.min_price)
        connections = Connections(env_files=args.env_file)
        supabase = connections.supabase()
        if not supabase:
            raise SetupError(f"No {SUPABASE_SERVER} connection. Run the connections kit's Supabase step first.")
        project, token = supabase
        from _pms_registry import choose
        pms = choose(connections, args.pms)
        label = PMS_LABEL.get(pms, pms)
        # Only the chosen PMS's credentials are required. Guesty may run on the kit's cached
        # token and OwnerRez checks its own pair in the adapter; both name themselves.
        if pms == "hospitable":
            connections.key("hospitable")
        has = {}
        for tool_name in ("pricelabs", "beyond", "wheelhouse"):
            try:
                connections.key(tool_name)
                has[tool_name] = True
            except CannotAnalyze:
                has[tool_name] = False
        pricing = args.pricing
        connected = [t for t in ("pricelabs", "beyond", "wheelhouse") if has[t]]
        # auto with two or more tools: the tool is chosen per property (PER PROPERTY above).
        per_property_tool = pricing == "auto" and len(connected) > 1
        if pricing == "auto":
            pricing = next(iter(connected), None)
        elif pricing == "pricelabs" and not has["pricelabs"]:
            raise SetupError("--pricing pricelabs, but no PRICELABS_API_KEY is set")
        has_pricelabs = pricing == "pricelabs"
        maps_beyond = (pricing == "beyond" or per_property_tool) and has["beyond"]
        maps_wheelhouse = (pricing == "wheelhouse" or per_property_tool) and has["wheelhouse"]
        args.db.parent.mkdir(parents=True, exist_ok=True)
        store = Store(args.db)
        client = ReadClient(store, max_calls=400)
        sources = Sources(client, connections, pms=pms)
        inventory = (sources._pms.inventory() if sources._pms else
                     sources.pages("/properties", {"include": "listings"}, normalize_property))["data"]
        pl_names = sources.pricelabs_inventory() if has_pricelabs else {}
        beyond_rows = BeyondSource(client, connections).listings() if maps_beyond else []
        wheelhouse_rows = WheelhouseSource(client, connections).listings() if maps_wheelhouse else []
        props = [p for p in inventory if p.get("listed") is not False]
        if args.list_sites:
            # The sites are the PMS's to report, not the operator's to remember: with this list
            # the only question left is the markup on each one (direct is always there).
            print(f"{label}: {len(props)} listed propert{'y' if len(props) == 1 else 'ies'}.")
            portfolio = set()
            for p in props:
                sites = listed_channels(p)
                portfolio |= sites
                print(f"  {p.get('name') or p['id']}: {', '.join(sorted(sites)) or 'no sites reported'}")
            if portfolio:
                print(f"Booking sites across the portfolio: {', '.join(sorted(portfolio))}, plus direct "
                      "(every property). Ask for the markup on each of these, nothing else.")
            else:
                print(f"{label} does not report booking sites; ask which ones they list on, and the markup on each.")
            return 0
        floors = match_min_prices(min_prices, props)
        overrides = match_property_markups(per_property, props)
        chosen_airbnb = {one_property(who, props, "--airbnb-for"): room for who, room in airbnb_choice.items()}
        rb, rb_note = [], "RankBreeze not connected (ranking will show as a gap on each card)"
        url = connections.rankbreeze_url()
        if url:
            try:
                rb = rankbreeze_listings(client, url)
                rb_note = f"RankBreeze: {len(rb)} listing(s) found"
            except CannotAnalyze as exc:
                rb_note = f"RankBreeze could not be read ({exc}); ranking will show as a gap"
        ih_map, ih_note = {}, None
        try:
            connections.key("intellihost")
            from _rank_intellihost import IntelliHostSource
            ih_map = IntelliHostSource(client, connections).airbnb_map()
            ih_note = f"IntelliHost: {len(ih_map)} listing(s) found"
        except CannotAnalyze as exc:
            from _rank_intellihost import PREMIUM_GAP
            ih_note = (None if "Missing" in str(exc) else
                       "IntelliHost is connected, but reading it needs IntelliHost Premium; ranking comes from "
                       "RankBreeze or shows as a named gap" if str(exc) == PREMIUM_GAP else f"IntelliHost could not be read ({exc})")
        now = datetime.now(timezone.utc)
        rows, missing, unpriced = [], [], []
        # Full PriceLabs rows, read only when a property is not in PriceLabs under its PMS id (S2-022)
        pms_ids = {str(x.get("id")) for x in inventory}
        by_channel = {}
        if has_pricelabs:
            needing = [p for p in props if not pl_names.get(p["id"])]
            if needing:
                allowed = {pl_names[p["id"]] for p in props if pl_names.get(p["id"])}
                by_channel = match_all_by_channel(needing, sources.pricelabs_listings(), pms_ids, allowed or None)
        for p in props:
            p_markups, no_markup = property_markups(p, markups, overrides, pms)
            if no_markup:
                unpriced.append((p.get("name") or p["id"], no_markup))
            pl_id, pl_pms, bid, how, unmapped, wid = None, None, None, None, None, None
            if per_property_tool:
                if has_pricelabs:
                    pl_id, pl_pms = p["id"], pl_names.get(p["id"])
                    if not pl_pms:
                        pl_id, pl_pms, how = by_channel[str(p["id"])]
                if not pl_id:
                    why = [how or "no PriceLabs listing has this PMS id"] if has_pricelabs else []
                    if maps_beyond:
                        bid, how = match_beyond(p, beyond_rows, pms)
                        why += [] if bid else [f"Beyond: {how}"]
                    if maps_wheelhouse and not bid:
                        wid, how = match_wheelhouse(p, wheelhouse_rows, pms)
                        why += [] if wid else [f"Wheelhouse: {how}"]
                    if not (bid or wid):
                        missing.append((p.get("name") or p["id"], "; ".join(why)))
                        continue
            elif maps_beyond:
                bid, how = match_beyond(p, beyond_rows, pms)
                if not bid:
                    # still written as Beyond-priced (so no PMS price write goes through), with
                    # the reason the runner cannot read it yet
                    unmapped = (f"Beyond sets this property's prices, but it could not be matched to a "
                                f"Beyond listing ({how}); fix the name or channel link in Beyond and "
                                "run setup_properties.py --pricing beyond again")
                    missing.append((p.get("name") or p["id"], how))
            if maps_wheelhouse and not per_property_tool:
                wid, how = match_wheelhouse(p, wheelhouse_rows, pms)
                if not wid:
                    unmapped = (f"Wheelhouse sets this property's prices, but it could not be matched to a "
                                f"Wheelhouse listing ({how}); fix the name or channel link in Wheelhouse and "
                                "run setup_properties.py --pricing wheelhouse again")
                    missing.append((p.get("name") or p["id"], how))
            if has_pricelabs and not (per_property_tool and not pl_id):
                pl_id, pl_pms = p["id"], pl_names.get(p["id"])
                if not pl_pms:
                    pl_id, pl_pms, how = by_channel[str(p["id"])]
                    if not pl_id:
                        missing.append((p.get("name") or p["id"], how))
                        continue
                try:
                    sources.listing(pl_id, pl_pms)
                except CannotAnalyze as exc:
                    missing.append((p.get("name") or p["id"], str(exc)))
                    continue
            ab, ab_note = pick_airbnb(p, rb, chosen_airbnb.get(str(p["id"])))
            rows.append({"property_id": p["id"], "display_name": p.get("name"), "airbnb_note": ab_note,
                         "settings": build_settings(p["id"], ab, match_rankbreeze(ab, rb) if rb else None, p_markups, now,
                                                    pms_name=pl_pms, pms_source=pms, intellihost=ih_map.get(ab or ""),
                                                    pricelabs=has_pricelabs and bool(pl_id),
                                                    pricing_tool=pricing if pricing in ("beyond", "wheelhouse") else "auto",
                                                    min_price=floors.get(str(p["id"])), beyond=bid, gap=unmapped,
                                                    pricelabs_id=pl_id, wheelhouse=wid),
                         "match": how})
        print(f"{label}: {len(props)} listed propert{'y' if len(props) == 1 else 'ies'}. {rb_note}."
              + (f" {ih_note}." if ih_note else ""))
        if per_property_tool:
            print(f"  Pricing tool per property: {', '.join(PRICE_OWNER[t] for t in connected)} are connected; "
                  "each property uses the first of these that has it (its line says which).")
        elif not pricing:
            print("  ⚠️  No pricing tool (PriceLabs or Beyond) is connected: pricing-tool mapping is a named gap "
                  "on every property below (the 90-day runner cannot price until one is connected and setup "
                  "is run again).")
        elif pricing == "beyond" and not maps_beyond:
            print("  ⚠️  Beyond sets the prices but BEYOND_TOKEN is not connected: every property below is marked "
                  "Beyond-priced (no PMS price write goes through) and the 90-day runner cannot read Beyond "
                  "until the token is connected and setup is run again.")
        elif pricing == "pricelabs" and has["beyond"]:
            print("  Beyond is connected too; this setup maps PriceLabs. Run with --pricing beyond to price "
                  "through Beyond instead.")
        elif pricing == "wheelhouse" and not maps_wheelhouse:
            print("  ⚠️  Wheelhouse sets the prices but WHEELHOUSE_API_KEY is not connected: every property below is "
                  "marked Wheelhouse-priced (no PMS price write goes through) and the 90-day runner cannot read "
                  "Wheelhouse until the key is connected and setup is run again.")
        tool_label = PRICE_OWNER.get(pricing, "Pricing tool")
        from _mvp_analysis import OTA_ORDER
        ready = 0
        for r in rows:
            s = r["settings"]
            mapped = ("pricelabs_listing_id" in s if per_property_tool else has_pricelabs) \
                or "beyond_listing_id" in s or "wheelhouse_listing_id" in s
            row_label = PRICE_OWNER.get(s["pricing_tool"], tool_label) if per_property_tool else tool_label
            if not any(c in (s.get("channel_markup_pct") or {}) for c in OTA_ORDER):
                # The market data is Airbnb-facing; with only a direct markup the card has no fair
                # comparison and refuses. Say so here, not on the first run (Codex review 2026-09-28).
                mapped = False
                r["airbnb_note"] = ("Only a direct-booking markup: the market comparison needs the markup "
                                    "on at least one booking site (Airbnb, VRBO, Booking.com), so the runner "
                                    "cannot price it.")
            mark = (f"✅ ({r['match']})" if r.get("match") and mapped else "✅") if mapped else "— (gap)"
            # No PriceLabs or Beyond means the runner cannot price it (pricing_gap): ❌, never ✅.
            ready += bool(mapped)
            print(f"  {'✅' if mapped else '❌'} {r['display_name']}: {row_label} {mark}  "
                  f"RankBreeze {'✅' if 'rankbreeze_listing_id' in s else '—'}  "
                  f"IntelliHost {'✅' if 'intellihost_property_id' in s else '—'}  "
                  f"Airbnb id {'✅' if 'airbnb_listing_id' in s else '—'}  "
                  f"Prices set by {PRICE_OWNER.get(s['pricing_tool'], label)}"
                  + (f"  Min {s['min_price']:g}" if "min_price" in s else "")
                  + "  Markups " + ", ".join(f"{k} {v:g}%" for k, v in s["channel_markup_pct"].items()))
            if r.get("airbnb_note"):
                print(f"      {r['airbnb_note']}")
        for name, why in missing:
            if per_property_tool:
                print(f"  ❌ {name}: NOT IN ANY CONNECTED PRICING TOOL ({why}). The runner cannot price it.")
            elif pricing == "beyond":
                print(f"  ❌ {name}: NOT MAPPED TO BEYOND ({why}). Marked Beyond-priced; the runner cannot "
                      "read it until it is mapped.")
            elif pricing == "wheelhouse":
                print(f"  ❌ {name}: NOT MAPPED TO WHEELHOUSE ({why}). Marked Wheelhouse-priced; the runner "
                      "cannot read it until it is mapped.")
            else:
                print(f"  ❌ {name}: NOT IN PRICELABS under the same {label} id ({why}). The runner cannot price it.")
        if not rows:
            raise SetupError(f"No {label} property maps to a listing in any connected pricing tool, so there is "
                             "nothing to set up" if per_property_tool else
                             f"No {label} property maps to a PriceLabs listing, so there is nothing to set up"
                             if has_pricelabs else f"{label} returned no listed property, so there is nothing to set up")
        print(f"Markups: {', '.join(f'{k} {v:g}%' for k, v in markups.items())}"
              + (f" ({len(overrides)} propert{'y has' if len(overrides) == 1 else 'ies have'} their own)" if overrides else ""))
        if unpriced:
            for name, channels in unpriced:
                print(f"  ❌ {name} is listed on {', '.join(channels)} with no markup for "
                      f"{'it' if len(channels) == 1 else 'them'}.")
            need = sorted({c for _, cs in unpriced for c in cs})
            raise SetupError("Every OTA a property is listed on needs its markup. Ask the operator for "
                             + ", ".join(need) + " and add " + " ".join(f"--markup {c}=<percent>" for c in need)
                             + " (or --markup-for for one property). Nothing was written.")
        if args.dry_run:
            print(f"DRY RUN: nothing written. {len(rows)} row(s) ready for {SUPABASE_SERVER}.")
            return 0
        for f in migration_files():
            post_sql(project, token, f.read_text(encoding="utf-8-sig"))
        print(f"Tables ready ({len(migration_files())} migrations applied, all idempotent).")
        post_sql(project, token, upsert_statement(rows))
        if not ready:
            # Saved, but nothing can be priced: never a green "set up" (Codex second pass).
            print(f"NOTHING TO PRICE: {len(rows)} propert{'y' if len(rows) == 1 else 'ies'} saved, none can be "
                  "priced here (each ❌ line above says why). Fix that, then run setup again.")
            return 3
        print(f"SETUP DONE: {len(rows)} propert{'y' if len(rows) == 1 else 'ies'} configured, {ready} ready to price. "
              f"Next: uv run --with tzdata --python 3.13 python fetch/analyze90.py --property \"Exact Property Name\"")
        return 0
    except (SetupError, CannotAnalyze, OSError) as exc:
        print(f"CANNOT SET UP: {exc}", file=sys.stderr)
        return 2
    finally:
        # Windows cannot delete or move a SQLite file that is still open.
        if store is not None:
            store.close()


if __name__ == "__main__":
    sys.exit(main())
