"""The price writer: plan a PriceLabs price change, show it, apply it on a plain yes, prove it.

PRD D1 as amended 2026-09-23: the operator approves with a plain yes in chat, one change or
one batch shown together. No typed codes, no permission-prompt rules (Ryan: "never code a
project with these restrictions ever again"). D8 (15% flag), S2-S4 unchanged. The shape:

  plan      FRESH read (never cache, S2) -> envelope of operations, each with the live
            before-image and the requested after-image -> plain-language warnings (S4, S7)
            -> saved under its plan id, the content hash of what would be written.
  apply     load the plan by id and REFUSE if the file no longer hashes to that id -> fresh
            read again -> REFUSE if anything the plan saw has moved -> write the rollback
            snapshot BEFORE sending (S3) -> send -> re-read -> check every field it wrote
            AND every field it did not.
  rollback  the reverse change, built from the journal, planned and shown like any other.

What the plan id covers. Target (listing, pms, currency) and every operation's before and
after. NOT the reason text, timestamps or warnings: a rebuilt plan keeps its id, one
changed field gets a new one, and a live value that drifted since the plan is refused.

What it will write, and nothing else (WriteClient refuses the rest):
  POST   /v1/customizations/listing        listing-level rules only (rules_set), sent FIRST
  POST   /v1/listings                      min / base / max only, never tags, sync or groups
  POST   /v1/listings/{id}/overrides       with update_children false, always
  DELETE /v1/listings/{id}/overrides       with update_children false, always
Reads it needs: GET /v1/listings/{id}, GET /v1/listings/{id}/overrides, GET
/v1/customizations/listing (always toggled_on=false), POST /v1/listing_prices (a read that
happens to be a POST), and GET /v1/customizations/group and /account (toggled_on=false) to find
the custom seasonal profile a listing inherits: a season sets each night's own min/base/max, so
the floor a date override is checked against is that night's, not the listing-level min (S2-007,
a Summit student report 2026-09-29). Those two are READS only; a group or account write stays refused. Group- and account-level rules are refused by name ("this changes every
listing in the group/account; change it in PriceLabs"); nudge acceptance is not here.

Rules first (Ryan 2026-09-25). A plan may carry rule changes and DSOs; the rule operations are
listed first and sent first, in ONE all-or-nothing POST, and if that POST fails nothing else is
sent. Only the three rules with one signed number the re-read can prove are writable
(last_minute_prices, far_out_premium, day_of_week_adjustment). Each rule write keeps every
guarantee: a fresh GET with toggled_on=false at plan and again at apply, a drift refusal when
ANY of the listing's six rules moved (the rule block hash), customization_write's snapshot on
disk before the send (the exact payload that re-POSTs the prior state), a guarded payload
(merge_dow so omitted days are not zeroed, validate, destructive_warnings), a field-by-field
re-read of every rule (written or not) where an empty or unreadable re-read is NOT success,
the journal always, and a one-step undo that re-POSTs the snapshot.

Measured-behaviour guards, each one a way PriceLabs returns HTTP 200 while doing the wrong
thing: an `errors` array on the listings response, an error envelope in place of the
listing, a POST that silently does nothing, a write that moves a field nobody asked for, an
override POST that replaces the whole date instead of merging. Every one is caught by the
re-read, not by trusting the response.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import time
import http.client
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

from reduce_prices import payload_matches, split_payload
from _calendar import pricelabs_status
import customization_write as cw
from attribution import DOW_KEYS, rule_covers, to_setting, toggle_is_on
import _seasons as S

PL_HOST = "api.pricelabs.co"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
VERSION = 1

LISTING_FIELDS = ("min", "base", "max")
# What a person may ask to set on a date. Everything else on an existing override is
# carried forward untouched (and re-verified), never edited by this writer.
PUT_BACK_ATTEMPTS = 3        # tries to put a deleted override back after a refused re-post
PUT_BACK_WAIT_SECONDS = 2    # 2 s, then 4 s, between tries
PUT_BACK_SLEEP = time.sleep  # tests swap this out

OVERRIDE_SETTABLE = {"price", "price_type", "min_stay"}
# Every field POST /v1/listings/{id}/overrides accepts (customer-api.json, 2026-09-23).
# A GET field outside this set cannot be sent back, so a rollback could not restore it.
OVERRIDE_POSTABLE = {"date", "price", "price_type", "currency", "min_stay", "min_price",
                     "min_price_type", "max_price", "max_price_type", "base_price",
                     "check_in_check_out_enabled", "check_in", "check_out", "reason",
                     "lead_time_expiry"}
OVERRIDE_META = {"created_at", "updated_at"}
PRICE_TYPES = {"fixed", "percent", "percent_stacked"}
NUMERIC = {"price", "min_price", "max_price", "base_price", "min_stay", "lead_time_expiry"}
MAX_DELTA = 0.15            # D8
HORIZON_DAYS = 90           # D6
SEASON_REACH_DAYS = 365     # a listing-level min/base/max change is measured against a year of seasons
PCT_RANGE = (-75.0, 1000.0)
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
TOP_KEYS = {"listing_id", "pms", "reason", "listing_prices", "overrides_set", "overrides_delete",
            "overrides_restore", "rules_set", "rules_restore", "level"}

# The rules the writer may change, and every field each one carries on the wire. Seasonality,
# demand factor and the custom seasonal profile carry a tone or a season set that no re-read can
# prove, so they are refused: "change it in PriceLabs".
RULE_FIELDS = {
    "last_minute_prices": ("last_min_factor_on", "last_min_factor_type", "last_min_factor_value",
                           "last_min_factor_dfd"),
    "far_out_premium": ("far_out_premium_on", "far_out_premium_type", "far_out_premium_value",
                        "far_out_premium_start", "far_out_premium_step"),
    "day_of_week_adjustment": ("dow_factor_on", *DOW_KEYS),
}
# Integer on the wire (customer-api.json); a whole float read back is sent as an int.
RULE_INTS = set(DOW_KEYS) | {"far_out_premium_value", "far_out_premium_start",
                             "far_out_premium_step", "last_min_factor_dfd"}
RULE_TOGGLE = {r: f[0] for r, f in RULE_FIELDS.items()}
RULE_VALUE = {"last_minute_prices": "last_min_factor_value", "far_out_premium": "far_out_premium_value"}
RULE_TYPE = {"last_minute_prices": "last_min_factor_type", "far_out_premium": "far_out_premium_type"}
CONCRETE_TYPES = {"last_minute_prices": {"linear", "linear_gradual"}, "far_out_premium": {"linear", "fix"}}
# Live-tested 2026-09-25 on The Urban Nest: day-of-week Mon -8% -> -7% applied and verified, then
# rolled back (snapshot re-POST) and verified; an independent re-read matched the original rule.
RULE_WRITE_LIVE_TESTED = True
LEVEL_REFUSAL = {"group": "this changes every listing in the group; change it in PriceLabs",
                 "account": "this changes every listing in the account; change it in PriceLabs"}


class CannotWrite(Exception):
    """Exit 2 upstream: the writer cannot produce a change it can stand behind."""


# ------------------------------------------------------------------------------ transport

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # the API key never follows a redirect off its origin


def _allowed(method: str, path: str) -> bool:
    seg = r"[A-Za-z0-9._:-]+"
    reads = {("GET", rf"/v1/listings/{seg}"), ("GET", rf"/v1/listings/{seg}/overrides"),
             ("POST", r"/v1/listing_prices"), ("GET", r"/v1/customizations/listing"),
             # read-only: the seasonal profile a listing inherits sets its nights' min/max
             ("GET", r"/v1/customizations/group"), ("GET", r"/v1/customizations/account")}
    # listing-level rules only: a POST to /v1/customizations/group or /account stays refused
    writes = {("POST", r"/v1/listings"), ("POST", rf"/v1/listings/{seg}/overrides"),
              ("DELETE", rf"/v1/listings/{seg}/overrides"), ("POST", r"/v1/customizations/listing")}
    return any(m == method and re.fullmatch(p, path) for m, p in reads | writes)


class WriteClient:
    """The only transport in this skill that can change a price. It knows exactly eight
    calls and refuses everything else, including every other PriceLabs write. No retries:
    a POST that failed is reported, never resent behind the operator's back."""

    def __init__(self, key: str, opener=None, max_calls: int = 30):
        if not key:
            raise CannotWrite("No PriceLabs API key; put PRICELABS_API_KEY in the connector .env")
        self._key = key
        self.opener = opener or urllib.request.build_opener(_NoRedirect())
        self.max_calls = max_calls
        self.calls = []

    def request(self, method: str, path: str, params=None, body=None):
        if not _allowed(method, path) or ".." in path:
            raise CannotWrite(f"The write transport refuses {method} {path}")
        if len(self.calls) >= self.max_calls:
            raise CannotWrite(f"HTTP call budget ({self.max_calls}) reached")
        url = f"https://{PL_HOST}{path}" + ("?" + urlencode(params) if params else "")
        if urlsplit(url).netloc != PL_HOST:
            raise CannotWrite("The write transport only talks to PriceLabs")
        req = urllib.request.Request(
            url, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"X-API-Key": self._key, "User-Agent": UA, "Accept": "application/json",
                     "Content-Type": "application/json"})
        self.calls.append({"method": method, "path": path})
        try:
            with self.opener.open(req, timeout=60) as resp:
                raw = resp.read()
                status = resp.status
        except urllib.error.HTTPError as exc:
            exc.close()  # the body can echo the request; never surface it
            raise CannotWrite(f"PriceLabs {method} {path}: HTTP {exc.code}") from None
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError):
            raise CannotWrite(f"PriceLabs {method} {path}: no readable response") from None
        self.calls[-1]["status"] = status
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except ValueError:
            raise CannotWrite(f"PriceLabs {method} {path}: response is not JSON") from None


# ------------------------------------------------------------------------------ live reads

def _num(value, what: str) -> float:
    if isinstance(value, bool) or value is None:
        raise CannotWrite(f"{what} is not a number: {value!r}")
    try:
        out = float(value)
    except (TypeError, ValueError):
        raise CannotWrite(f"{what} is not a number: {value!r}") from None
    if not math.isfinite(out):
        raise CannotWrite(f"{what} is not a finite number: {value!r}")
    return out


class Live:
    """Fresh reads for one listing. Nothing here is cached, by construction (S2)."""

    def __init__(self, client: WriteClient, listing_id: str, pms: str):
        for value, what in ((listing_id, "listing_id"), (pms, "pms")):
            if not isinstance(value, str) or not _ID.match(value):
                raise CannotWrite(f"{what} {value!r} is not a plain identifier")
        self.client, self.lid, self.pms = client, listing_id, pms

    def listing(self) -> dict:
        raw = self.client.request("GET", "/v1/listings/" + quote(self.lid), {"pms": self.pms})
        rows = raw.get("listings") if isinstance(raw, dict) else None
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            raise CannotWrite("PriceLabs did not return exactly this listing")
        item = rows[0]
        if str(item.get("id")) == self.lid and item.get("pms") and item.get("pms") != self.pms:
            # Live 2026-09-25: a change file copied from --help ("pms": "hospitable") hit the
            # bare message below, which never said the fix. Same refusal, named.
            raise CannotWrite(f"PriceLabs knows this listing under pms {item.get('pms')!r}, not "
                              f"{self.pms!r}; set \"pms\": \"{item.get('pms')}\" in the change file "
                              "(PriceLabs' name for the PMS, e.g. smartbnb for Hospitable)")
        if str(item.get("id")) != self.lid or item.get("pms") != self.pms:
            raise CannotWrite("PriceLabs returned a different listing or PMS")
        out = {"name": item.get("name"), "currency": item.get("currency") or None,
               # which group's seasonal profile this listing can inherit (seasons())
               "group_id": item.get("group_id"), "subgroup_id": item.get("subgroup_id")}
        for f in LISTING_FIELDS:
            if item.get(f) is None and f in ("min", "max"):
                # The analysis runs without a min or a max; a price change does not. The checks
                # that keep a change inside min <= base <= max need all three to be real.
                word = {"min": "minimum", "max": "maximum"}[f]
                raise CannotWrite(f"This listing has no {word} price in PriceLabs. A price change "
                                  f"from here is checked against the minimum and the maximum, so it "
                                  f"needs both. Set a {word} price on the listing in PriceLabs, then "
                                  "plan the change again. Nothing was sent.")
            v = _num(item.get(f), f"live {f}")
            if v <= 0:
                raise CannotWrite(f"live {f} is {v}; refusing to plan against it")
            out[f] = v
        return out

    def overrides(self) -> dict:
        raw = self.client.request("GET", f"/v1/listings/{quote(self.lid)}/overrides",
                                  {"pms": self.pms, "start_date": "2000-01-01"})
        rows = raw.get("overrides") if isinstance(raw, dict) else None
        if not isinstance(rows, list):
            raise CannotWrite("Unreadable overrides; absence cannot be assumed")
        out = {}
        for r in rows:
            if not isinstance(r, dict) or not isinstance(r.get("date"), str):
                raise CannotWrite("An override row has no date")
            if r["date"] in out:
                raise CannotWrite(f"PriceLabs returned two overrides for {r['date']}")
            extra = set(r) - OVERRIDE_POSTABLE - OVERRIDE_META
            if extra:
                raise CannotWrite(f"Override {r['date']} carries {sorted(extra)}, which cannot be "
                                  "written back; a rollback could not restore it")
            out[r["date"]] = {k: v for k, v in r.items() if k not in OVERRIDE_META and v is not None}
        return out

    def rules(self) -> dict:
        """The listing's OWN six rules, fresh, with toggled_on=false (the default hides every OFF
        rule, and an OFF rule is not a no-op). An unreadable answer is refused, never read as
        "no rules"."""
        raw = self.client.request("GET", "/v1/customizations/listing",
                                  {"listing_id": self.lid, "pms_name": self.pms, "toggled_on": "false"})
        block = raw.get("customizations") if isinstance(raw, dict) else None
        if not isinstance(block, dict) or raw.get("error") or raw.get("error_code"):
            raise CannotWrite("PriceLabs did not return this listing's rules (no customizations map); "
                              "absence cannot be assumed")
        return block

    def seasons(self, listing: dict | None = None) -> dict:
        """The custom seasonal profile this listing uses, fresh: its own, else its group's, else the
        account's (rules_first.resolve_stack's order). Every read is toggled_on=false, and an
        unreadable level is refused, never read as "no seasons": a season can lift a night's min
        above the listing's, and a floor check on a guessed min is no check (S2-007).

        Returns {"profile": _seasons.Profile or None, "level", "fingerprint", "gaps"}."""
        def read(path, params, what):
            raw = self.client.request("GET", path, {**params, "toggled_on": "false"})
            block = raw.get("customizations") if isinstance(raw, dict) else None
            if not isinstance(block, dict) or raw.get("error") or raw.get("error_code"):
                raise CannotWrite(f"PriceLabs did not return the {what} rules, so the custom seasonal "
                                  "profile that may set each night's min and max is unknown. Nothing "
                                  "was planned; try again in a minute.")
            return block

        listing = listing if listing is not None else self.listing()
        levels = {"listing": read("/v1/customizations/listing",
                                  {"listing_id": self.lid, "pms_name": self.pms}, "listing's")}
        gaps = []
        own = levels["listing"].get("custom_seasonal_profile")
        if not (isinstance(own, dict) and S.toggle_is_on(own.get("custom_seasonal_profile_on"))):
            group_id = listing.get("group_id")
            if group_id not in (None, "", 0):
                levels["group"] = read("/v1/customizations/group", {"group_id": group_id},
                                       f"group {group_id}")
            if listing.get("subgroup_id") not in (None, "", 0):
                gaps.append(f"SUBGROUP SEASONS NOT READ (subgroup {listing.get('subgroup_id')}): "
                            "PriceLabs documents no subgroup read, so a subgroup's seasonal profile, "
                            "if it has one, is not part of the min checks below.")
            levels["account"] = read("/v1/customizations/account", {"pms_name": self.pms}, "account")
        level, cfg = None, None
        for name in ("listing", "group", "account"):
            c = (levels.get(name) or {}).get("custom_seasonal_profile")
            if isinstance(c, dict) and S.toggle_is_on(c.get("custom_seasonal_profile_on")):
                level, cfg = name, c
                break
        try:
            profile = S.from_rule(cfg, level) if cfg else None
        except S.SeasonUnreadable as exc:
            raise CannotWrite(f"Your PriceLabs custom seasonal profile ({level} level) cannot be read "
                              f"({exc}), so each night's min and max are unknown. Nothing was planned; "
                              "check the seasons in PriceLabs.") from None
        return {"profile": profile, "level": level, "fingerprint": S.fingerprint(cfg, level),
                "gaps": gaps}

    def prices(self, start: date, days: int, currency, status: dict | None = None) -> dict:
        """Nightly prices by date. Pass a dict as `status` to also get PriceLabs' reading of
        each night (RESERVED / BLOCKED / AVAILABLE / UNKNOWN) from the same response."""
        end = start + timedelta(days=days - 1)
        raw = self.client.request("POST", "/v1/listing_prices", body={"listings": [
            {"id": self.lid, "pms": self.pms, "dateFrom": start.isoformat(), "dateTo": end.isoformat()}]})
        if not payload_matches(raw, [(self.lid, self.pms)]):
            raise CannotWrite("PriceLabs price response belongs to another listing")
        env = raw[0] if isinstance(raw, list) else raw
        by_id, errors = split_payload(raw)
        if errors or self.lid not in by_id:
            # checked BEFORE the currency: an error envelope carries no currency, and "currency
            # does not match" hid PriceLabs' own reason (listing not found, sync off)
            why = "; ".join(e for _, e in errors) or "no rows for this listing"
            raise CannotWrite(f"PriceLabs did not return a price calendar ({why})")
        if currency and env.get("currency") != currency:
            raise CannotWrite("PriceLabs price currency does not match the listing")
        out = {}
        for r in by_id[self.lid]:
            try:
                out[str(r["date"])] = _num(r.get("price"), "calendar price")
            except (CannotWrite, KeyError):
                continue
            if status is not None:
                status[str(r["date"])] = pricelabs_status(r)
        return out


# ------------------------------------------------------------------------------ hashing

def canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def content_hash(envelope: dict) -> str:
    """What the envelope would write: target plus every operation, sorted. Nothing else."""
    t = envelope.get("target") or {}
    ops = sorted(canonical(o).decode() for o in envelope.get("operations") or [])
    return hashlib.sha256(canonical({
        "v": envelope.get("version"),
        "target": {k: t.get(k) for k in ("listing_id", "pms", "currency")},
        "operations": ops})).hexdigest()


def plan_id(envelope: dict) -> str:
    return content_hash(envelope)[:12]


# ------------------------------------------------------------------------------ rules

def block_hash(block: dict) -> str:
    """What the listing's six rules were when the plan was made. Apply refuses if it moved."""
    return hashlib.sha256(canonical(block if isinstance(block, dict) else {})).hexdigest()[:16]


def _blank(v) -> bool:
    return v is None or v == ""


def _wire(field: str, value):
    """A config value as it goes on the wire: whole numbers on integer fields as ints."""
    if isinstance(value, bool) or value is None:
        return value
    if field in RULE_INTS:
        number = to_setting(value)
        if number is None or number != int(number):
            raise CannotWrite(f"{field} must be a whole number, got {value!r}")
        return int(number)
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def rule_payload(rule: str, cfg: dict) -> dict:
    """The exact object POSTed for one rule. Blank fields are left out (a market-driven type has
    no value to send). A last-minute or far-out rule switched OFF is sent as its toggle alone:
    PriceLabs resets their stored config on toggle-off anyway (measured), so sending the stale
    numbers alongside would only invite a validation refusal."""
    out = {k: _wire(k, cfg[k]) for k in RULE_FIELDS[rule] if k in cfg and not _blank(cfg[k])}
    toggle = RULE_TOGGLE[rule]
    if toggle in out:
        out[toggle] = toggle_is_on(out[toggle])
    if rule in RULE_TYPE and toggle in out and not out[toggle]:
        return {toggle: False}
    return out


def _expected(rule: str, want: dict) -> dict:
    """What a correct re-read shows for `want`: a `fix` far-out reads back as linear, step 1;
    a market-driven or `none` type and a toggled-off last-minute/far-out carry no provable
    numbers, so only their toggle (and type) are compared."""
    exp = dict(want)
    if rule in RULE_TYPE:
        toggle, kind = RULE_TOGGLE[rule], exp.get(RULE_TYPE[rule])
        if not toggle_is_on(exp.get(toggle)):
            return {toggle: False}
        if rule == "far_out_premium" and kind == "fix":
            exp.update({"far_out_premium_type": "linear", "far_out_premium_step": 1})
        if kind not in CONCRETE_TYPES[rule]:
            return {k: exp[k] for k in (toggle, RULE_TYPE[rule]) if k in exp}
    return exp


def _same_setting(field: str, a, b) -> bool:
    if _blank(a) and _blank(b):  # blank == blank, the same convention as _same
        return True
    if field.endswith("_on"):
        return toggle_is_on(a) == toggle_is_on(b)
    x, y = to_setting(a), to_setting(b)
    if x is not None and y is not None and not isinstance(a, bool) and not isinstance(b, bool):
        return abs(x - y) < 0.005
    return a == b


def rule_diff(rule: str, want: dict, got) -> list:
    """The fields on which a re-read of a WRITTEN rule differs from what was sent (as PriceLabs
    stores it: see _expected). Rules the write did not touch go through _unchanged_diff."""
    if not isinstance(got, dict):
        return ["<missing from the re-read>"]
    exp = _expected(rule, want)
    keys = set(exp)
    if rule == "day_of_week_adjustment":
        keys |= set(DOW_KEYS)
    out = []
    for k in sorted(keys):
        a, b = exp.get(k), got.get(k)
        if rule == "day_of_week_adjustment" and k in DOW_KEYS:
            a, b = (0 if _blank(a) else a), (0 if _blank(b) else b)  # an unset day is 0
        if isinstance(a, (dict, list)) or isinstance(b, (dict, list)):
            if canonical(a) != canonical(b):
                out.append(k)
        elif not _same_setting(k, a, b):
            out.append(k)
    return out


def _echo(rule: str, want: dict, got: dict) -> list:
    """customization_write.echo_diff on each signed number this write set: the sign is the
    failure that returns 200 (a discount stored as a premium)."""
    if not toggle_is_on(want.get(RULE_TOGGLE[rule])):
        return []
    if rule in RULE_TYPE and want.get(RULE_TYPE[rule]) not in CONCRETE_TYPES[rule]:
        return []
    probs = []
    if rule == "day_of_week_adjustment":
        for key in DOW_KEYS:
            v = to_setting(want.get(key)) or 0
            intent = {"rule": rule, "direction": "down" if v < 0 else "up" if v > 0 else "none",
                      "day": key.rsplit("_", 1)[-1]}
            if v:
                intent["magnitude"] = abs(v)
            probs += cw.echo_diff(intent, got)
    else:
        v = to_setting(want.get(RULE_VALUE[rule])) or 0
        intent = {"rule": rule, "direction": "down" if v < 0 else "up" if v > 0 else "none"}
        if v:
            intent["magnitude"] = abs(v)
        probs += cw.echo_diff(intent, got)
    return probs


def show_rule(rule: str, cfg) -> str:
    """A rule's setting in words, for the card."""
    if not isinstance(cfg, dict) or not cfg:
        return "not set on this listing"
    if not toggle_is_on(cfg.get(RULE_TOGGLE.get(rule, ""))):
        return "OFF"
    if rule == "day_of_week_adjustment":
        days = [f"{k.rsplit('_', 1)[-1].title()} {to_setting(cfg.get(k)) or 0:+g}%" for k in DOW_KEYS]
        return "on: " + ", ".join(days)
    kind = cfg.get(RULE_TYPE[rule])
    if kind not in CONCRETE_TYPES[rule]:
        return f"on, {kind}"
    v = to_setting(cfg.get(RULE_VALUE[rule])) or 0
    if rule == "last_minute_prices":
        return f"on, {kind} {v:+g}% over 0-{int(to_setting(cfg.get('last_min_factor_dfd')) or 0)} days out"
    return f"on, {kind} {v:+g}% from {int(to_setting(cfg.get('far_out_premium_start')) or 0)} days out"


def _rule_moves(rule: str, before: dict, after: dict):
    """(label, old %, new %) for every signed number the write changes."""
    keys = DOW_KEYS if rule == "day_of_week_adjustment" else [RULE_VALUE[rule]]
    for k in keys:
        old = to_setting(before.get(k)) or 0.0
        new = to_setting(after.get(k)) if k in after else old
        new = old if new is None else new
        if abs(new - old) >= 0.005:
            yield k.rsplit("_", 1)[-1].title() if rule == "day_of_week_adjustment" else rule, old, new


def _unchanged_diff(before, after) -> list:
    """Every field of a rule this write did not touch, compared exactly (blank == blank)."""
    if not isinstance(after, dict):
        return ["<missing from the re-read>"]
    out = []
    for k in sorted(set(before) | set(after)):
        a, b = before.get(k), after.get(k)
        if isinstance(a, (dict, list)) or isinstance(b, (dict, list)):
            if canonical(a) != canonical(b):
                out.append(k)
        elif not _same_setting(k, a, b):
            out.append(k)
    return out


def _level_refusal(change: dict) -> None:
    """Group and account rules are read and shown, never written from here."""
    level = change.get("level")
    if "group_id" in change or "subgroup_id" in change or level in ("group", "subgroup"):
        raise CannotWrite(LEVEL_REFUSAL["group"])
    if level == "account" or "pms_name" in change and "listing_id" not in change:
        raise CannotWrite(LEVEL_REFUSAL["account"])
    if level not in (None, "listing"):
        raise CannotWrite(f"level {level!r} is not something this writer changes (listing only)")


def plan_rules(change: dict, live: "Live", rollback: bool, warnings: list) -> tuple[list, int]:
    """The rule operations of a plan, built on a FRESH read with toggled_on=false."""
    r_set = change.get("rules_set") or {}
    r_res = change.get("rules_restore") or {}
    if not isinstance(r_set, dict) or not isinstance(r_res, dict):
        raise CannotWrite("rules_set is an object of rule name -> the fields to change")
    if not (r_set or r_res):
        return [], 0
    for rule in list(r_set) + list(r_res):
        if rule not in RULE_FIELDS:
            raise CannotWrite(f"{rule}: the writer changes {', '.join(RULE_FIELDS)} only (one signed "
                              "number a re-read can prove); change it in PriceLabs")
    block = live.rules()
    bh = block_hash(block)
    ops, already = [], 0
    for rule, changes in r_set.items():
        if not isinstance(changes, dict) or not changes:
            raise CannotWrite(f"rules_set.{rule} must name at least one field to change")
        unknown = sorted(set(changes) - set(RULE_FIELDS[rule]))
        if unknown:
            raise CannotWrite(f"{rule}: {unknown} is not a field of this rule (fields: "
                              f"{', '.join(RULE_FIELDS[rule])})")
        before = block.get(rule)
        if not isinstance(before, dict) or not before:
            raise CannotWrite(f"This listing does not set {rule} itself (it may inherit it from a group "
                              "or the account); a listing write could not be undone back to that, so "
                              "change it in PriceLabs")
        extra = sorted(set(before) - set(RULE_FIELDS[rule]))
        if extra:
            raise CannotWrite(f"{rule} carries {extra}, which this writer cannot send back; a rollback "
                              "could not restore it")
        if rule == "day_of_week_adjustment":
            try:
                after = cw.merge_dow(before, {k: v for k, v in changes.items() if k in DOW_KEYS})
            except ValueError as exc:
                raise CannotWrite(str(exc)) from None
            if "dow_factor_on" in changes:
                if not isinstance(changes["dow_factor_on"], bool):
                    raise CannotWrite("dow_factor_on must be true or false")
                after["dow_factor_on"] = changes["dow_factor_on"]
        else:
            after = {k: v for k, v in before.items() if not _blank(v)}
            after.update(changes)
        payload = rule_payload(rule, after)
        toggle = RULE_TOGGLE[rule]
        if not toggle_is_on(payload.get(toggle)) and set(changes) - {toggle}:
            raise CannotWrite(f"{rule} is OFF on this listing, so {sorted(set(changes) - {toggle})} would "
                              f"not take effect; add \"{toggle}\": true (and the type) to turn it on")
        errors = cw.validate({rule: payload})
        if errors:
            raise CannotWrite("PriceLabs would reject the whole write: " + "; ".join(errors))
        if not rule_diff(rule, payload, before) and not rule_diff(rule, rule_payload(rule, before), after):
            raise CannotWrite(f"{rule} is already set that way")
        ops.append({"kind": "rule_set", "field": rule, "rule": rule, "before": before,
                    "after": payload, "block": bh})
        warnings.extend(cw.destructive_warnings({rule: payload}))
        was_on, now_on = toggle_is_on(before.get(RULE_TOGGLE[rule])), toggle_is_on(payload.get(RULE_TOGGLE[rule]))
        if was_on and not now_on:
            warnings.append(f"{rule}: OFF is not none. Switching it off hands these dates to PriceLabs' "
                            "market-driven default; to suppress it, send type none with the toggle ON.")
        if now_on and not was_on:
            warnings.append(f"{rule}: this listing's own rule was OFF, so today its group or account rule "
                            "(if any) or PriceLabs' market default runs these dates; this write makes the "
                            "listing's own rule take over.")
    for rule, cfg in r_res.items():
        if not rollback:
            raise CannotWrite("rules_restore is only built by the undo command (apply_change.py rollback "
                              "--journal <journal or snapshot>); use rules_set for a change")
        before = block.get(rule)
        if not isinstance(before, dict) or not isinstance(cfg, dict):
            raise CannotWrite(f"{rule} cannot be put back: PriceLabs no longer returns it for this listing")
        if rule == "day_of_week_adjustment":
            # A live read omits unset days, so the saved rule can carry fewer than seven and
            # validate() below wants all seven. Fill the absent days with 0 exactly as the set
            # path does, or the whole rollback (DSOs included) is refused over a day nobody set.
            try:
                cfg = cw.merge_dow(cfg, {})
            except ValueError as exc:
                raise CannotWrite(f"{rule} cannot be put back: {exc}") from None
        payload = rule_payload(rule, cfg)
        if not rule_diff(rule, payload, before):
            already += 1
            continue
        errors = cw.validate({rule: payload})
        if errors:
            raise CannotWrite(f"{rule}: the saved rule would be rejected: " + "; ".join(errors))
        ops.append({"kind": "rule_set", "field": rule, "rule": rule, "before": before,
                    "after": payload, "block": bh})
        warnings.append(f"RESTORES {rule} exactly as it was before.")
    return ops, already


def rule_warnings(ops: list, calendar: dict, night_status: dict, today: date, delta: float) -> list:
    """Blast radius, sign flips and the D8 move flag for each rule operation."""
    out = []
    over = _over(delta)
    for op in ops:
        rule, before, after = op["rule"], op["before"], op["after"]
        merged_after = {**before, **after}
        reach, open_n = 0, 0
        for d, _ in sorted(calendar.items()):
            when = date.fromisoformat(d)
            row = {"date": d, "dow": when.weekday(), "days_out": (when - today).days}
            if rule_covers(rule, merged_after, row) or rule_covers(rule, before, row):
                if rule == "day_of_week_adjustment":
                    key = DOW_KEYS[when.weekday()]
                    if _same_setting(key, before.get(key) or 0, merged_after.get(key) or 0) and \
                            toggle_is_on(before.get("dow_factor_on")) == toggle_is_on(merged_after.get("dow_factor_on")):
                        continue
                reach += 1
                open_n += night_status.get(d) not in ("RESERVED", "BLOCKED")
        out.append(f"BLAST RADIUS: {rule} reaches {reach} of the next {HORIZON_DAYS} nights ({open_n} open), "
                   "and every later date in its window until it is changed. A rule is not a date: "
                   "it keeps pricing forward.")
        for label, old, new in _rule_moves(rule, before, after):
            if old < 0 < new or new < 0 < old:
                out.append(f"SIGN FLIP: {label} goes from {old:+g}% to {new:+g}%, a "
                           f"{'discount into a premium' if old < 0 else 'premium into a discount'}.")
            move = (1 + new / 100) / (1 + old / 100) - 1 if old > -100 else 0
            if abs(move) > delta + 1e-9:
                out.append(f"{over}: {label} {old:+g}% -> {new:+g}% moves those nights about "
                           f"{move:+.1%}. Extra scrutiny (D8).")
    return out


# ------------------------------------------------------------------------------ plan

def _parse_date(value) -> date:
    if not isinstance(value, str) or not _DATE.match(value):
        raise CannotWrite(f"{value!r} is not a YYYY-MM-DD date")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise CannotWrite(f"{value!r} is not a real date") from None


def _date(value, today: date) -> str:
    if _parse_date(value) < today:
        raise CannotWrite(f"{value} is in the past")
    return value


def _price_str(value) -> str:
    v = _num(value, "override price")
    return str(int(v)) if v == int(v) else repr(round(v, 2))


def _same(field: str, a, b) -> bool:
    # PriceLabs stores an override written without a note as reason "" (live 2026-09-25, the
    # first real write); "no value" and "empty" are the same thing on a text field.
    if a in (None, "") and b in (None, ""):
        return True
    if field in NUMERIC or field in LISTING_FIELDS:
        try:
            return abs(float(a) - float(b)) < 0.005
        except (TypeError, ValueError):
            return a == b
    return a == b


def _refused(reply) -> bool:
    """A PriceLabs reply that refuses the write even with HTTP 200: an `error`, an `error_code`,
    or a non-empty `errors` list (Codex second pass, 2026-09-28)."""
    return isinstance(reply, dict) and bool(reply.get("error") or reply.get("error_code") or reply.get("errors"))


def _needs_currency(override: dict) -> bool:
    """PriceLabs refuses an override (HTTP 400) that carries any FIXED amount without a currency:
    a fixed price, or a min/max/base price whose type is fixed (absent type means fixed). Live
    2026-09-28: a percent price on an override that kept a fixed min_price lost its currency,
    and the re-POST was refused after the DELETE had gone through."""
    if override.get("price_type") == "fixed" and "price" in override:
        return True
    return any(override.get(k) is not None
               and not str(override.get(k + "_type") or "fixed").lower().startswith("percent")
               for k in ("min_price", "max_price", "base_price"))


def _same_override(a, b) -> list:
    """The fields on which two override objects differ (None = no override)."""
    if a is None or b is None:
        return [] if a is b else ["<presence>"]
    return sorted(k for k in set(a) | set(b) if not _same(k, a.get(k), b.get(k)))


def _pct(before: float, after: float) -> float:
    if before <= 0:
        raise CannotWrite("a move from $0 cannot be measured as a percent")
    return abs(after - before) / before


def _money(v) -> str:
    return f"{float(v):,.2f}"


def max_delta_fraction(value=None) -> float:
    """property_config.settings.max_delta_pct, written either as 15 or as 0.15 (D8)."""
    if value is None:
        return MAX_DELTA
    v = _num(value, "max_delta_pct")
    if v > 1:
        v = v / 100
    if not 0 < v <= 1:
        raise CannotWrite(f"max_delta_pct {value!r} must be above zero, written as 15 or 0.15")
    return v


def _over(delta: float) -> str:
    return f"OVER {delta * 100:g}%"


def _show(o) -> str:
    """An override in words. Real overrides can carry no price at all (min-stay only)."""
    if o is None:
        return "no override"
    parts = [f"{k}={o[k]}" for k in sorted(o) if k not in ("date", "reason")]
    if "price" not in o:
        parts.insert(0, "no price set")
    return " ".join(parts) + (f' (note: "{o["reason"]}")' if o.get("reason") else "")


def _price_changes(op) -> bool:
    b, a = op["before"] or {}, op["after"] or {}
    return "price" in a and (not _same("price", a.get("price"), b.get("price"))
                             or a.get("price_type") != b.get("price_type"))


def plan_change(change: dict, live: Live, *, today: date | None = None,
                now: datetime | None = None, max_delta=None, rollback: bool = False) -> dict:
    """rollback=True is set ONLY by the undo path (apply_change.py rollback), which builds the
    change from a journal or snapshot this writer saved. It is the only way overrides_restore
    is accepted, and it builds the undo from live state: items already back are skipped and
    dates now in the past are dropped, both said out loud on the card."""
    today = today or date.today()
    now = now or datetime.now(timezone.utc)
    delta = max_delta_fraction(max_delta)
    over = _over(delta)
    if not isinstance(change, dict):
        raise CannotWrite("The change must be a JSON object")
    _level_refusal(change)  # before anything is read: a group/account rule is never written here
    unknown = set(change) - TOP_KEYS
    if unknown:
        raise CannotWrite(f"Unsupported change keys {sorted(unknown)}: this writer does listing "
                          "rules (rules_set), min/base/max and date overrides only")
    if change.get("rules_restore") and not rollback:
        raise CannotWrite("rules_restore is only built by the undo command (apply_change.py rollback "
                          "--journal <journal or snapshot>). A change file cannot carry it; use "
                          "rules_set for the fields you want.")
    if change.get("overrides_restore") and not rollback:
        raise CannotWrite("overrides_restore is only built by the undo command (apply_change.py "
                          "rollback --journal <journal or snapshot>). A change file cannot carry it; "
                          "use overrides_set for the fields you want on a date.")
    if change.get("listing_id") != live.lid or change.get("pms") != live.pms:
        raise CannotWrite("The change names a different listing than the one being read")
    reason = change.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise CannotWrite("Every change needs a reason; it goes in the audit trail")
    prices = change.get("listing_prices") or {}
    o_set = change.get("overrides_set") or []
    o_del = change.get("overrides_delete") or []
    o_res = change.get("overrides_restore") or []
    if not isinstance(prices, dict) or not all(isinstance(x, list) for x in (o_set, o_del, o_res)):
        raise CannotWrite("listing_prices is an object; the overrides_* keys are lists")
    if not (prices or o_set or o_del or o_res or change.get("rules_set") or change.get("rules_restore")):
        raise CannotWrite("The change has nothing to write")

    listing = live.listing()
    currency = listing["currency"]
    ops, warnings = [], []
    already, past = 0, []

    # rules FIRST: listed first on the card and sent first on apply
    rule_ops, rules_back = plan_rules(change, live, rollback, warnings)
    ops.extend(rule_ops)
    already += rules_back

    # listing min / base / max
    merged = {f: listing[f] for f in LISTING_FIELDS}
    for field, value in prices.items():
        if field not in LISTING_FIELDS:
            raise CannotWrite(f"{field!r} is not a field this writer sets (min, base, max only)")
        after = round(_num(value, field), 2)
        if after <= 0:  # checked AFTER rounding: 0.004 would otherwise be sent as 0.00
            raise CannotWrite(f"{field} must be above zero (it would be sent as {_money(after)})")
        if _same(field, after, listing[field]):
            if rollback:
                already += 1
                continue
            raise CannotWrite(f"{field} is already {_money(after)}")
        merged[field] = after
        ops.append({"kind": "listing_price", "field": field, "before": listing[field], "after": after})
        if _pct(listing[field], after) > delta + 1e-9:
            warnings.append(f"{over}: {field} {_money(listing[field])} -> {_money(after)} "
                            f"({(after - listing[field]) / listing[field]:+.1%}). Extra scrutiny (D8).")
    if not merged["min"] <= merged["base"] <= merged["max"]:
        raise CannotWrite(f"After this change min <= base <= max would not hold "
                          f"({merged['min']}, {merged['base']}, {merged['max']})")
    min_raised = any(op.get("field") == "min" and op["after"] > op["before"] for op in ops)
    max_cut = any(op.get("field") == "max" and op["after"] < op["before"] for op in ops)

    def undo_date(value):
        """In an undo a past date is dropped, never a reason to refuse the whole undo."""
        if rollback and _parse_date(value) < today:
            past.append(value)
            return None
        return _date(value, today)

    # overrides
    seen = set()
    existing = live.overrides() if (o_set or o_del or o_res) else {}
    for item in o_set:
        if not isinstance(item, dict):
            raise CannotWrite("Each overrides_set entry is an object")
        bad = set(item) - OVERRIDE_SETTABLE - {"date"}
        if bad:
            raise CannotWrite(f"{sorted(bad)} is not a field this writer sets on a date "
                              "(price, price_type, min_stay)")
        d = _date(item.get("date"), today)
        if d in seen:
            raise CannotWrite(f"{d} appears twice in one change")
        seen.add(d)
        before = existing.get(d)
        after = {k: v for k, v in (before or {}).items()}
        after["date"] = d
        if "price" in item or "price_type" in item:
            ptype = item.get("price_type")
            if ptype not in PRICE_TYPES:
                raise CannotWrite(f"price_type must be one of {sorted(PRICE_TYPES)}")
            price = _num(item.get("price"), f"{d} price")
            if ptype == "fixed":
                if not currency:
                    raise CannotWrite("The listing has no currency; a fixed override needs one "
                                      "that exactly matches the PMS")
                after["currency"] = currency
            else:
                if not PCT_RANGE[0] <= price <= PCT_RANGE[1]:
                    raise CannotWrite(f"{d} percent must be between -75 and 1000")
            after["price"], after["price_type"] = _price_str(price), ptype
            # The currency goes only when nothing fixed is left on the override; a fixed
            # min/max/base price still needs it, or PriceLabs refuses the whole POST.
            if _needs_currency(after):
                if not currency:
                    raise CannotWrite("The listing has no currency; this override keeps a fixed "
                                      "amount, which needs one that exactly matches the PMS")
                after["currency"] = currency
            else:
                after.pop("currency", None)
            if ptype == "fixed" and float(after["price"]) <= 0:  # after rounding, like the listing
                raise CannotWrite(f"{d} fixed price must be above zero")
        if "min_stay" in item:
            ms = item["min_stay"]
            if isinstance(ms, bool) or not isinstance(ms, int) or ms < 1:
                raise CannotWrite(f"{d} min_stay must be a whole number of nights, 1 or more")
            after["min_stay"] = ms
        if not _same_override(before, after):
            raise CannotWrite(f"{d} already has exactly this override")
        ops.append({"kind": "override", "date": d, "before": before, "after": after})
        if before:
            warnings.append(f"REPLACES the existing override on {d} (was {_show(before)}); "
                            "fields not mentioned are carried forward and re-checked.")
    for item in o_res:
        # Undo only: put back a whole override exactly as a journal/snapshot recorded it.
        if not isinstance(item, dict):
            raise CannotWrite("Each overrides_restore entry is an object")
        bad = set(item) - OVERRIDE_POSTABLE
        if bad:
            raise CannotWrite(f"{sorted(bad)} is not a field PriceLabs accepts on an override")
        d = undo_date(item.get("date"))
        if d is None:
            continue
        if d in seen:
            raise CannotWrite(f"{d} appears twice in one change")
        seen.add(d)
        before, after = existing.get(d), {k: v for k, v in item.items() if v is not None}
        if after.get("price_type") == "fixed" and after.get("currency") != currency:
            raise CannotWrite(f"{d}: the saved override's currency is {after.get('currency')!r} but "
                              f"the listing's is {currency!r}; it cannot be put back as it was")
        if not _same_override(before, after):
            already += 1
            continue
        ops.append({"kind": "override", "date": d, "before": before, "after": after})
        warnings.append(f"RESTORES the override on {d} exactly as it was before.")
    for d in o_del:
        d = undo_date(d) if rollback else _date(d, today)
        if d is None:
            continue
        if d in seen:
            raise CannotWrite(f"{d} appears twice in one change")
        seen.add(d)
        if d not in existing:
            if rollback:
                already += 1
                continue
            raise CannotWrite(f"{d} has no override to delete")
        before = existing[d]
        ops.append({"kind": "override", "date": d, "before": before, "after": None})
        warnings.append(f"REMOVES the override on {d} (was {_show(before)}); that night goes "
                        "back to PriceLabs' own price and settings.")

    if rollback:
        if past:
            warnings.append(f"{len(past)} date(s) are in the past now and were left out of the undo: "
                            f"{', '.join(sorted(past))}.")
        if already:
            warnings.append(f"{already} item{'s' if already != 1 else ''} already back to before; "
                            "left out of the undo.")
        if not ops:
            raise CannotWrite(f"Nothing to undo: {already} item(s) already back to before"
                              + (f", {len(past)} date(s) in the past" if past else "") + ".")

    for op in ops:
        if op["kind"] == "override" and op["before"] and op["after"]:
            dropped = sorted(set(op["before"]) - set(op["after"]))
            if dropped:
                # A merging POST cannot remove a field, so this date is deleted and re-posted.
                op["replace"] = True
                warnings.append(f"{op['date']}: {', '.join(dropped)} is removed, so the override is "
                                "deleted and written fresh in the same step.")

    priced = [op for op in ops if op["kind"] == "override" and op["after"] and _price_changes(op)]

    # S2-007 (a Summit student report, 2026-09-29): a custom seasonal profile sets each night's own min / base /
    # max. With full-year seasons the listing-level values price no night at all, yet the floor
    # check used them (too strict below a lower season, too loose under a higher one) and a
    # listing-level change read back "applied and verified" while nothing moved. Read the profile
    # whenever a floor is checked or a listing bound changes; never assume there is none.
    listing_ops = [op for op in ops if op["kind"] == "listing_price"]
    floor_checked = [op for op in ops if op["kind"] == "override" and op["after"] and "price" in op["after"]]
    season = live.seasons(listing) if (listing_ops or floor_checked) else None
    profile = season["profile"] if season else None
    if season:
        warnings.extend(season["gaps"])

    def bounds_on(d, values):
        """The min / base / max in force on date `d` with these listing-level values."""
        if profile is None:
            return {**{f: values[f] for f in LISTING_FIELDS}, "set_by": dict.fromkeys(LISTING_FIELDS)}
        return profile.night(_parse_date(d), values)

    def bound_words(nb, field):
        where = nb["set_by"].get(field)
        return (f"that night's {field} of ${_money(nb[field])} (your custom seasonal profile, {where})"
                if where else f"your {field} of ${_money(nb[field])}")

    season_scope = {}
    for op in listing_ops:
        field = op["field"]
        if profile is None:
            continue
        reach = season_scope[field] = profile.reach(field, today, SEASON_REACH_DAYS)
        if not reach["season_set"]:
            continue
        kept = "; ".join(f"{k['season']}: {field} {_money(k['value'])} ({k['nights']} nights)"
                         for k in reach["seasons"][:4]) + (" ..." if len(reach["seasons"]) > 4 else "")
        whose = f"your PriceLabs custom seasonal profile ({season['level']} level)"
        if reach["moves"] == 0:
            if not rollback:
                raise CannotWrite(f"NO NIGHT uses the listing-level {field}: {whose} sets its own fixed "
                                  f"{field} on all of the next {SEASON_REACH_DAYS} nights ({kept}). Changing "
                                  f"it would move no price, though a re-read would show the new value. "
                                  f"Change the season's {field} in PriceLabs instead. Nothing was planned.")
            warnings.append(f"THIS UNDO PUTS BACK A LISTING-LEVEL {field.upper()} NO NIGHT USES: {whose} "
                            f"sets its own fixed {field} on all of the next {SEASON_REACH_DAYS} nights "
                            f"({kept}), so no price moves. It goes ahead so the listing is exactly as it was.")
        else:
            warnings.append(f"SEASONAL PROFILE: the listing-level {field} prices {reach['moves']} of the "
                            f"next {SEASON_REACH_DAYS} nights. On the other {reach['season_set']}, {whose} "
                            f"sets its own fixed {field}, so those nights do not move: {kept}.")

    night_status = {}
    calendar = (live.prices(today, HORIZON_DAYS, currency, status=night_status)
                if (min_raised or max_cut or priced or rule_ops) else {})
    warnings.extend(rule_warnings(rule_ops, calendar, night_status, today, delta))

    # A listing min/max never moves a booked or blocked night, and a date override that sets its
    # own fixed min_price / max_price outranks the listing bound. Live 2026-09-25 (Olde Town
    # Ambler, min 180 -> 189): 21 overrides with min_price 160 and 5 booked nights were counted
    # as "31 of the next 90 nights ... will be lifted to it", and a 160 -> 189 night the raise
    # never reaches raised a false OVER 15% flag.
    dso = {}
    if min_raised or max_cut:
        try:
            dso = existing if (o_set or o_del or o_res) else live.overrides()
        except CannotWrite as exc:
            warnings.append(f"Date overrides could not be read ({exc}), so a night whose override "
                            "sets its own min or max is counted below as if the new bound reaches it.")

    def own_bound(d, key):
        o = dso.get(d) or {}
        return (o.get(key) not in (None, "")
                and not str(o.get(key + "_type") or "fixed").lower().startswith("percent"))

    # a min raise / max cut moves real nights; flag the biggest single-night move (D8). Each night
    # is measured against ITS bound: a night a fixed season prices keeps its own and is not moved.
    for moved, below, field, word, pick in (
            (min_raised, True, "min", "below the new min", "lifted to"),
            (max_cut, False, "max", "above the new max", "cut to")):
        if not moved:
            continue
        key = "min_price" if below else "max_price"
        bound_of = {d: bounds_on(d, merged)[field] for d in calendar}
        reached = {d for d in calendar
                   if abs(bound_of[d] - bounds_on(d, listing)[field]) > 0.005}
        beyond_bound = {d: p for d, p in calendar.items() if d in reached
                        and (p < bound_of[d] if below else p > bound_of[d])}
        levels_hit = {round(bound_of[d], 2) for d in beyond_bound}
        bound_txt = (f"{word} {_money(next(iter(levels_hit)))}" if len(levels_hit) == 1
                     else f"{word.replace('the new', 'their new')}")
        pinned = sorted(d for d in beyond_bound
                        if own_bound(d, key) and night_status.get(d) not in ("RESERVED", "BLOCKED"))
        if pinned:
            warnings.append(f"{len(pinned)} unbooked night(s) are priced {bound_txt} but carry a "
                            f"date override with its own {key.replace('_', ' ')}, which outranks the "
                            f"listing's, so they are NOT {pick} it: {', '.join(pinned[:8])}"
                            f"{' ...' if len(pinned) > 8 else ''}.")
        hit = {d: p for d, p in beyond_bound.items()
               if night_status.get(d) not in ("RESERVED", "BLOCKED") and not own_bound(d, key)}
        if not hit:
            continue
        booked = sum(1 for d in beyond_bound if night_status.get(d) in ("RESERVED", "BLOCKED"))
        line = (f"{len(hit)} of the next {HORIZON_DAYS} nights are priced {bound_txt} "
                f"today and will be {pick} it."
                + (f" {booked} booked or blocked night(s) are left out: a listing bound never "
                   "moves them." if booked else ""))
        zero = sorted(d for d, p in hit.items() if p <= 0)
        moves = sorted(((bound_of[d] - p) / p, d, p) for d, p in hit.items() if p > 0)
        if moves:
            m, d, p = max(moves, key=lambda x: abs(x[0]))
            biggest = f"{d} {_money(p)} -> {_money(bound_of[d])} ({m:+.1%})"
            if abs(m) > delta + 1e-9:
                warnings.append(line)
                warnings.append(f"{over}: the biggest single-night move is {biggest}. "
                                "Extra scrutiny (D8).")
            else:
                warnings.append(line + f" Biggest single-night move: {biggest}.")
        else:
            warnings.append(line)
        if zero:
            warnings.append(f"{len(zero)} of those nights show $0 in PriceLabs, so their move "
                            f"could not be measured ({', '.join(zero[:5])}).")

    # every price that changes on a date: bounds (never below min) and the 15% flag, once each
    for op in ops:
        if op["kind"] != "override" or not op["after"]:
            continue
        d, a, prev = op["date"], op["after"], op["before"] or {}
        if "price" not in a:
            continue
        nb = bounds_on(d, merged)  # that night's own min / max (a season may set them)
        if not _price_changes(op):
            if a.get("price_type") == "fixed" and float(a["price"]) < nb["min"] - 0.005:
                warnings.append(f"{d}: the fixed {_money(a['price'])} carried forward is below "
                                f"{bound_words(nb, 'min')}.")
            continue
        cal = calendar.get(d)
        if cal is not None and cal <= 0:
            raise CannotWrite(f"{d}: PriceLabs shows $0 for that night, so this change cannot be "
                              "measured against it. Nothing was planned; check that date in "
                              "PriceLabs first.")
        p = float(a["price"])
        if a["price_type"] == "fixed":
            night = p
            ref = float(prev["price"]) if prev.get("price_type") == "fixed" and "price" in prev else cal
            if ref is not None and ref <= 0:
                raise CannotWrite(f"{d}: the current fixed price is $0, so the move cannot be "
                                  "measured. Nothing was planned.")
        else:
            ref = cal
            if "price" not in prev:
                underlying = cal
            elif prev.get("price_type") in ("percent", "percent_stacked"):
                q = float(prev["price"])
                underlying = cal / (1 + q / 100) if cal is not None and q > -100 else None
            else:
                underlying = None  # a fixed price hides PriceLabs' own number for that night
            night = underlying * (1 + p / 100) if underlying is not None else None
        if night is None:
            warnings.append(f"{d}: no current price for that night, so the {a['price']}% could not "
                            "check it against your min and max.")
        elif night < nb["min"] - 0.005 and rollback:
            # An undo puts back exactly what the operator had. Refusing it would leave the change
            # it undoes stuck in place, so the undo says it loudly instead (as the Beyond writer does).
            warnings.append(f"UNDO RESTORES A NIGHT BELOW YOUR MIN: {d} goes back to "
                            f"${_money(night)} (min ${_money(nb['min'])}), exactly as it was before.")
        elif night < nb["min"] - 0.005:
            raise CannotWrite(f"{d}: that night would be ${_money(night)}, below "
                              f"{bound_words(nb, 'min')}. Nothing was planned.")
        elif night > nb["max"] + 0.005:
            warnings.append(f"ABOVE YOUR MAX: {d} would be ${_money(night)}, above "
                            f"{bound_words(nb, 'max')}. A fixed price is charged as written.")
        if ref is None or night is None:
            if a["price_type"] == "fixed":
                warnings.append(f"{d}: no current price to compare against; the 15% check "
                                "could not run.")
            elif abs(p) > delta * 100 + 1e-9:
                warnings.append(f"{over}: {d} override is {a['price']}% on PriceLabs' price (D8).")
        elif _pct(ref, night) > delta + 1e-9:
            warnings.append(f"{over}: {d} {a['price_type']} {_money(night)} vs {_money(ref)} now "
                            f"({(night - ref) / ref:+.1%}). Extra scrutiny (D8).")

    envelope = {
        "version": VERSION,
        "target": {"listing_id": live.lid, "pms": live.pms, "currency": currency},
        "listing_name": listing["name"],
        "reason": reason.strip(),
        "operations": ops,
        "warnings": warnings,
        "read_at": now.isoformat(timespec="seconds"),
        "created_at": now.isoformat(timespec="seconds"),
    }
    if season:
        # what the floor checks rested on; apply refuses if it moved (not part of the plan id)
        envelope["season_basis"] = {"level": season["level"], "fingerprint": season["fingerprint"]}
    if season_scope:
        envelope["season_scope"] = season_scope
    return envelope


def describe(envelope: dict) -> str:
    """The plain-language card the operator says yes or no to."""
    t = envelope["target"]
    lines = [f"PROPOSED CHANGE for {envelope.get('listing_name') or t['listing_id']} "
             f"({t['pms']}, {t.get('currency') or 'no currency'})",
             f"Reason: {envelope['reason']}", ""]
    for op in envelope["operations"]:
        if op["kind"] == "rule_set":
            lines.append(f"  rule {op['rule']} (listing level, applied first): "
                         f"{show_rule(op['rule'], op['before'])}  ->  "
                         f"{show_rule(op['rule'], {**op['before'], **op['after']})}")
        elif op["kind"] == "listing_price":
            lines.append(f"  {op['field']:>4}: {_money(op['before'])} -> {_money(op['after'])}")
        else:
            lines.append(f"  {op['date']}: {_show(op['before'])}  ->  {_show(op['after'])}")
    if envelope["warnings"]:
        lines += ["", "READ BEFORE SAYING YES:"] + [f"  ! {w}" for w in envelope["warnings"]]
    if not RULE_WRITE_LIVE_TESTED and any(op["kind"] == "rule_set" for op in envelope["operations"]):
        lines += ["", "first live write for PriceLabs rules: read the after-values carefully."]
    lines += ["", f"Plan {plan_id(envelope)}"]
    return "\n".join(lines)


# ------------------------------------------------------------------------------ files

def _write_new(path: Path, data) -> Path:
    """Atomic create that never overwrites: temp file, fsync, then link into place."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{os.urandom(4).hex()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.link(tmp, path)  # fails if the destination exists
    finally:
        tmp.unlink(missing_ok=True)
    return path


def save_envelope(envelope: dict, state_dir) -> str:
    h = content_hash(envelope)[:12]
    path = Path(state_dir) / "plans" / f"{h}.json"
    if path.exists():
        path.unlink()  # same hash = same operations; the newer read_at replaces it
    return str(_write_new(path, envelope))


def load_envelope(path) -> dict:
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        raise CannotWrite(f"Cannot read the saved plan {Path(path).name}") from None


def load_plan(state_dir, pid: str) -> dict:
    """The saved plan with this id, refused if its contents no longer hash to the id: what
    gets applied is exactly what was shown."""
    pid = str(pid or "").strip()
    if not re.fullmatch(r"[0-9a-f]{12}", pid):
        raise CannotWrite(f"{pid!r} is not a plan id (12 hex characters)")
    path = Path(state_dir) / "plans" / f"{pid}.json"
    if not path.is_file():
        raise CannotWrite(f"There is no saved plan {pid}; run plan again")
    env = load_envelope(path)
    if plan_id(env) != pid:
        raise CannotWrite(f"Saved plan {pid} was edited after it was shown. Nothing was sent; "
                          "plan again.")
    return env


# ------------------------------------------------------------------------------ apply

def rollback_change(journal_or_envelope: dict) -> dict:
    """The change that puts every field back to its before-image. Accepts a journal, an
    envelope, or a rollback snapshot (which is already this change). Plan the result with
    plan_change(..., rollback=True): that is what lets overrides_restore through."""
    if not isinstance(journal_or_envelope, dict):
        raise CannotWrite("That is not a journal or snapshot this writer saved")
    if (set(journal_or_envelope) == {"listing_id", "pms_name", "customizations"}
            and isinstance(journal_or_envelope.get("customizations"), dict)):
        # customization_write's rule snapshot: the exact rules to re-POST
        snap = journal_or_envelope
        return {"listing_id": snap["listing_id"], "pms": snap["pms_name"],
                "reason": "ROLLBACK from the rule snapshot",
                "rules_restore": copy.deepcopy(snap["customizations"])}
    if "envelope" not in journal_or_envelope and "operations" not in journal_or_envelope:
        snap = copy.deepcopy(journal_or_envelope)
        if not snap.get("listing_id") or set(snap) - TOP_KEYS:
            raise CannotWrite("That is not a journal or snapshot this writer saved")
        return snap
    env = journal_or_envelope.get("envelope", journal_or_envelope)
    t = env["target"]
    out = {"listing_id": t["listing_id"], "pms": t["pms"],
           "reason": f"ROLLBACK of plan {plan_id(env)}: {env.get('reason', '')}".strip()}
    prices = {op["field"]: op["before"] for op in env["operations"] if op["kind"] == "listing_price"}
    rules = {op["rule"]: copy.deepcopy(op["before"]) for op in env["operations"] if op["kind"] == "rule_set"}
    if rules:
        out["rules_restore"] = rules
    restore, delete = [], []
    for op in env["operations"]:
        if op["kind"] != "override":
            continue
        if op["before"] is None:
            delete.append(op["date"])
        else:
            restore.append(copy.deepcopy(op["before"]))
    if prices:
        out["listing_prices"] = prices
    if restore:
        out["overrides_restore"] = restore
    if delete:
        out["overrides_delete"] = delete
    return out


PLAN_MAX_AGE = timedelta(hours=24)


def _check_fresh(envelope: dict, now: datetime, today: date) -> None:
    """A plan is a picture of prices at one moment: older than a day, or with a date that has
    since passed, it is refused rather than applied on stale numbers."""
    try:
        created = datetime.fromisoformat(str(envelope.get("created_at")))
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
    except ValueError:
        raise CannotWrite("The plan has no readable creation time. Nothing was sent; plan again "
                          "for fresh numbers.") from None
    age = now - created
    if age > PLAN_MAX_AGE or age < -timedelta(hours=1):
        raise CannotWrite(f"This plan was made {created.isoformat(timespec='minutes')}, more than 24 "
                          "hours ago. Nothing was sent; plan again for fresh numbers.")
    for op in envelope["operations"]:
        if op["kind"] == "override" and _parse_date(op["date"]) < today:
            raise CannotWrite(f"{op['date']} is in the past now. Nothing was sent; plan again for "
                              "fresh numbers.")


def _check_bounds(listing: dict, envelopes: list) -> None:
    """min <= base <= max on the live values with every planned after-value laid on top, in
    order, across the whole batch for this listing."""
    merged = {f: listing[f] for f in LISTING_FIELDS}
    for env in envelopes:
        for op in env["operations"]:
            if op["kind"] == "listing_price":
                merged[op["field"]] = op["after"]
    if not merged["min"] <= merged["base"] <= merged["max"]:
        raise CannotWrite(f"Live values plus the approved change(s) would leave min <= base <= max "
                          f"broken (min {_money(merged['min'])}, base {_money(merged['base'])}, max "
                          f"{_money(merged['max'])}). Nothing was sent; plan again.")


def apply_envelope(envelope: dict, live: Live, *, state_dir, today: date | None = None,
                   now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    today = today or date.today()
    t = envelope["target"]
    if (t["listing_id"], t["pms"]) != (live.lid, live.pms):
        raise CannotWrite("The plan is for a different listing than the one connected")
    _check_fresh(envelope, now, today)
    h12 = content_hash(envelope)[:12]
    state = Path(state_dir)

    # 1. fresh read; everything the plan saw must still be true
    listing = live.listing()
    touches_overrides = any(op["kind"] == "override" for op in envelope["operations"])
    overrides = live.overrides() if touches_overrides else {}
    rule_ops = [op for op in envelope["operations"] if op["kind"] == "rule_set"]
    rules_now = live.rules() if rule_ops else {}
    if (listing["currency"] or None) != t.get("currency"):
        raise CannotWrite("The listing currency changed since the plan. Nothing was sent; plan again.")
    if rule_ops and any(op.get("block") != block_hash(rules_now) for op in rule_ops):
        moved = [op["rule"] for op in rule_ops
                 if canonical(op["before"]) != canonical(rules_now.get(op["rule"]))]
        raise CannotWrite("This listing's PriceLabs rules changed since the plan"
                          + (f" ({', '.join(moved)})" if moved else " (a rule the plan does not touch)")
                          + ". Nothing was sent; plan again.")
    for op in envelope["operations"]:
        if op["kind"] == "rule_set":
            continue
        if op["kind"] == "listing_price":
            if not _same(op["field"], listing[op["field"]], op["before"]):
                raise CannotWrite(f"{op['field']} changed since the plan ({_money(op['before'])} -> "
                                  f"{_money(listing[op['field']])} live). Nothing was sent; plan again.")
        elif _same_override(overrides.get(op["date"]), op["before"]):
            raise CannotWrite(f"The override on {op['date']} changed since the plan. Nothing was "
                              "sent; plan again.")
    _check_bounds(listing, [envelope])
    basis = envelope.get("season_basis")
    if basis:
        now_seasons = live.seasons(listing)
        if (now_seasons["level"], now_seasons["fingerprint"]) != (basis.get("level"), basis.get("fingerprint")):
            raise CannotWrite("Your PriceLabs custom seasonal profile changed since the plan, so its "
                              "min and max checks are stale. Nothing was sent; plan again.")

    # 2. rollback snapshot, on disk before anything leaves the machine (S3)
    stamp = now.strftime("%Y%m%dT%H%M%S%fZ") + "-" + os.urandom(3).hex()
    snap = _write_new(state / "snapshots" / f"{stamp}-{h12}.json", rollback_change(envelope))
    journal = {"envelope": envelope, "plan_id": plan_id(envelope), "status": "failed-before-send",
               "snapshot_path": str(snap), "sent": [], "verification": [], "applied_at": None}
    jpath = state / "journal" / f"{stamp}-{h12}.json"
    undo = f"apply_change.py rollback --journal {jpath.name}"
    # A hard kill between the send and finish() would leave no journal at all; this marker
    # records that a send was attempted, and finish() removes it once the real journal is down.
    sending_marker = jpath.with_name(f"{stamp}-{h12}.sending.json")
    _write_new(sending_marker, {"plan_id": journal["plan_id"], "snapshot_path": str(snap),
                                "started_at": now.isoformat()})
    written = False

    def finish(status, problem=None):
        nonlocal written
        journal["status"] = status
        journal["journal_path"] = str(jpath)
        if problem:
            journal["problem"] = problem
        if not written:
            _write_new(jpath, journal)
            written = True
            sending_marker.unlink(missing_ok=True)
        return journal

    try:
        # 3. send. Every call is journalled BEFORE it goes out: a write that errored may
        #    still have landed, so anything attempted is re-read, never assumed.
        send_error = None
        prices = {op["field"]: op["after"] for op in envelope["operations"] if op["kind"] == "listing_price"}
        try:
            if rule_ops:
                # the rule kill switch, on disk before the send: the exact payload that re-POSTs
                # the prior state (customization_write). A failure here sends nothing.
                journal["rule_snapshot_path"] = cw.write_snapshot(
                    cw.snapshot_payload(live.lid, live.pms, {op["rule"]: op["before"] for op in rule_ops}),
                    str(state / "snapshots"))
                # RULES FIRST, in one all-or-nothing POST. If it fails nothing else is sent.
                body = {"listing_id": live.lid, "pms_name": live.pms,
                        "customizations": {op["rule"]: op["after"] for op in rule_ops}}
                journal["sent"].append({"call": "POST /v1/customizations/listing",
                                        "rules": sorted(body["customizations"])})
                resp = live.client.request("POST", "/v1/customizations/listing", body=body)
                if not isinstance(resp, dict) or resp.get("error") or resp.get("error_code"):
                    code = resp.get("error_code") if isinstance(resp, dict) else None
                    code = code if isinstance(code, str) and re.fullmatch(r"ERR-[A-Z-]{1,60}", code) else None
                    raise CannotWrite("PriceLabs refused the rule write" + (f" ({code})" if code else "")
                                      + "; nothing after it was sent")
            if prices:
                body = {"listings": [{"id": live.lid, "pms": live.pms, **prices}]}
                journal["sent"].append({"call": "POST /v1/listings", "fields": sorted(prices)})
                resp = live.client.request("POST", "/v1/listings", body=body)
                rows = resp.get("listings") if isinstance(resp, dict) else None
                row = rows[0] if isinstance(rows, list) and len(rows) == 1 else None
                if not isinstance(row, dict):
                    # Unreadable reply: not trusted either way. Stop sending; the re-read decides.
                    journal["response_note"] = "PriceLabs' reply to the listing update was unreadable"
                    raise CannotWrite("PriceLabs' reply to the listing update was unreadable")
                if row.get("errors"):
                    raise CannotWrite("PriceLabs reported errors on the listing update: "
                                      + "; ".join(map(str, row["errors"]))[:300])
            over_ops = [op for op in envelope["operations"] if op["kind"] == "override"]
            dels = [op["date"] for op in over_ops if op["after"] is None or op.get("replace")]
            if dels:
                journal["sent"].append({"call": "DELETE overrides", "dates": dels})
                live.client.request("DELETE", f"/v1/listings/{quote(live.lid)}/overrides",
                                    body={"pms": live.pms, "update_children": False,
                                          "overrides": [{"date": d} for d in dels]})
            sets = [op["after"] for op in over_ops if op["after"]]
            if sets:
                journal["sent"].append({"call": "POST overrides", "dates": [o["date"] for o in sets]})
                try:
                    resp = live.client.request("POST", f"/v1/listings/{quote(live.lid)}/overrides",
                                               body={"pms": live.pms, "update_children": False,
                                                     "overrides": sets})
                    # PriceLabs can refuse with HTTP 200 and an error body; that is a refusal too.
                    if _refused(resp):
                        raise CannotWrite("PriceLabs refused the override write")
                except Exception:
                    # A replace is DELETE then POST. If the POST is refused, the dates it deleted
                    # must not stay wiped: put each back exactly as it was, then report the failure.
                    back = [op["before"] for op in over_ops if op.get("replace") and op["before"]]
                    if back:
                        journal["sent"].append({"call": "POST overrides (put back after a refused write)",
                                                "dates": [o["date"] for o in back]})
                        # Re-posting the same override is harmless (it sets the same values), so the
                        # put-back is retried: a dropped connection must not leave dates wiped.
                        payload = {"pms": live.pms, "update_children": False,
                                   "overrides": [{k: v for k, v in o.items() if k in OVERRIDE_POSTABLE}
                                                 for o in back]}
                        journal["put_back"] = "failed"
                        for attempt in range(PUT_BACK_ATTEMPTS):
                            try:
                                reply = live.client.request(
                                    "POST", f"/v1/listings/{quote(live.lid)}/overrides", body=payload)
                                if _refused(reply):
                                    raise CannotWrite("PriceLabs refused the put-back")
                                journal["put_back"] = "ok"
                                break
                            except Exception:  # noqa: BLE001 - retried, then reported below
                                if attempt + 1 < PUT_BACK_ATTEMPTS:
                                    PUT_BACK_SLEEP(PUT_BACK_WAIT_SECONDS * (attempt + 1))
                                    journal["sent"].append({"call": "POST overrides (put back, retry)",
                                                            "attempt": attempt + 2})
                        if journal["put_back"] == "failed":
                            raise CannotWrite(
                                "PriceLabs refused the override write AND the put-back of the deleted "
                                f"override(s) on {', '.join(o['date'] for o in back)} failed. Those dates "
                                "have NO override now. Undo this change right away with its journal "
                                "(apply_change.py rollback); it puts them back from the saved copy") from None
                    raise
        except CannotWrite as exc:
            send_error = str(exc)
        except Exception as exc:  # noqa: BLE001 - after a send nothing may escape unjournalled
            send_error = f"unexpected {type(exc).__name__} while sending"
        if not journal["sent"]:
            finish("failed-before-send", send_error)
            raise CannotWrite(f"{send_error}. Status: failed-before-send; nothing left this machine. "
                              f"The rollback snapshot is {snap.name}.")
        journal["applied_at"] = now.isoformat(timespec="seconds")

        # 4. re-read and prove it, field by field, including every field that should NOT move
        problems, reread_error = [], None
        try:
            after_listing = live.listing()
            for f in LISTING_FIELDS:
                want = prices.get(f, listing[f])
                ok = _same(f, after_listing[f], want)
                journal["verification"].append({"field": f, "want": want, "live": after_listing[f],
                                                "ok": ok})
                if not ok:
                    problems.append(f"{f} is {_money(after_listing[f])} live, expected {_money(want)}")
            if touches_overrides:
                after_over = live.overrides()
                wanted = dict(overrides)
                for op in envelope["operations"]:
                    if op["kind"] == "override":
                        if op["after"] is None:
                            wanted.pop(op["date"], None)
                        else:
                            wanted[op["date"]] = op["after"]
                for d in sorted(set(wanted) | set(after_over)):
                    diff = _same_override(after_over.get(d), wanted.get(d))
                    journal["verification"].append({"date": d, "ok": not diff, "differs_on": diff})
                    if diff:
                        problems.append(f"override {d} differs on {', '.join(diff)}")
            if rule_ops:
                # every rule, written or not, field by field. An empty re-read is NOT success.
                after_rules = live.rules()
                if not after_rules:
                    problems.append("the rule re-read came back empty; the write cannot be confirmed")
                wanted_rules = {op["rule"]: op["after"] for op in rule_ops}
                for rule in sorted(set(rules_now) | set(after_rules) | set(wanted_rules)):
                    if rule in wanted_rules:
                        diff = rule_diff(rule, wanted_rules[rule], after_rules.get(rule))
                        if diff and isinstance(after_rules.get(rule), dict):
                            # say it in words: a sign stored the wrong way reads SIGN INVERTED
                            problems.extend(f"{rule}: {e}" for e in
                                            _echo(rule, wanted_rules[rule], after_rules[rule]))
                    elif isinstance(rules_now.get(rule), dict):
                        diff = _unchanged_diff(rules_now[rule], after_rules.get(rule))
                    else:
                        diff = ["<appeared after the write>"]
                    journal["verification"].append({"field": rule, "ok": not diff, "differs_on": diff})
                    if diff:
                        problems.append(f"rule {rule} differs on {', '.join(diff)}")
        except CannotWrite as exc:
            reread_error = f"the re-read after the write failed ({exc})"
        except Exception as exc:  # noqa: BLE001
            reread_error = f"the re-read after the write failed (unexpected {type(exc).__name__})"
        errors = ([send_error] if send_error and not journal.get("response_note") else []) \
            + ([reread_error] if reread_error else [])
        if errors or problems:
            finish("sent-unverified", "; ".join(errors + problems))
            what = "could not be verified" if reread_error else "did not take as approved"
            raise CannotWrite(f"The write was SENT but {what}: " + "; ".join(errors + problems)
                              + f". Read the live listing. Journal: {jpath}. "
                              f"Undo with: {undo}")
        return finish("verified")
    finally:
        if not written:  # any other way out (a crash, an interrupt) still leaves the journal
            finish("sent-unverified" if journal["sent"] else "failed-before-send",
                   journal.get("problem") or "stopped before the result was known")


def apply_batch(envelopes: list, live_for, *, state_dir, on_verified=None, today=None, now=None) -> list:
    """Apply plans in order, stopping at the first one that is not verified. One yes can
    cover a batch, but a failure never lets the rest ride on it: later plans are reported
    as not attempted, and the caller decides again with the facts in front of them.
    Before anything is sent, every listing's live min/base/max is re-read and the whole
    batch's after-values laid on top: plans that are fine alone but not together send nothing."""
    groups = {}
    for env in envelopes:
        t = env.get("target") or {}
        groups.setdefault((t.get("listing_id"), t.get("pms")), []).append(env)
    for (lid, pms), envs in groups.items():
        if len(envs) > 1 and any(op["kind"] == "listing_price" for e in envs for op in e["operations"]):
            _check_bounds(live_for(lid, pms).listing(), envs)
    journals = []
    for i, env in enumerate(envelopes):
        t = env.get("target") or {}
        try:
            journal = apply_envelope(env, live_for(t.get("listing_id"), t.get("pms")),
                                     state_dir=state_dir, today=today, now=now)
        except CannotWrite as exc:
            rest = [plan_id(e) for e in envelopes[i + 1:]]
            raise CannotWrite(f"plan {plan_id(env)} ({env.get('listing_name') or t.get('listing_id')}): "
                              f"{exc}" + (f" NOT ATTEMPTED: {', '.join(rest)}." if rest else "")) from None
        journals.append(journal)
        if on_verified:
            on_verified(journal)
    return journals
