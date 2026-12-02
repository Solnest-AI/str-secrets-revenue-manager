# Changelog

## 5.2.1

A listing with no max, or no min, in PriceLabs is analysed. (The same fix as 5.0.11 on the hosted line, now on this one, and working with custom seasonal profiles.) Before, every such listing was refused
with "Listing min/base/max are missing or inconsistent" (live 2026-11-30: 22 of one host's 23
listings, and most listings in several other accounts, have no max).

- **A blank max means no ceiling.** Raises are still held to the move limit, no night counts as
  "at the ceiling", and the card says so. Beyond already worked this way.
- **A blank min means no floor.** Nothing is suggested below the comp set's lower quartile, no
  night counts as "at the floor", and the card says what min to set
  (`Recommended min price: set to ...`). The host is never told to set one to get an analysis.
- **A custom seasonal profile still sets each night's own min and max** when the listing has none.
  A night no season covers has no floor or ceiling of its own. The min line on the card no longer
  breaks when a season sets the min and the listing has none.
- **A refusal says what is wrong and where to fix it.** No base price, a min above the base, a
  base above the max, or a price of zero each get their own sentence with the numbers in it.
- **Setup runs the same check**, so it no longer calls a listing ready that the first run then
  refuses. Such a listing prints `CANNOT BE PRICED YET (why)`, not `NOT IN PRICELABS`.
- **Beyond with no min anywhere is analysed too.** A Beyond listing with no min and no per-night
  effective min crashed (`None + 0.005`) instead of being refused. It is now analysed by the same
  rule: AirROI's ADR lower quartile is the floor, and the card says what min to set.
- **A price change on a listing with no min or no max is refused in plain words.** The writer
  checks every change against min, base and max, so it needs all three. It always refused; it
  used to say `live max is not a number: None`.
## 5.2.0

Updates install themselves, in plain English.

**You never have to say "update" again**

- Once a day, when Claude Code starts, the Revenue Manager checks for a new version in the
  background, installs it, and reinstalls the plugin. It loads the next time you open Claude
  Code. You don't see any of it.
- It only installs published releases, never work in progress.
- Your keys (every `.env` here and in `mcp-servers/`), connector logins, installed tools and
  caches are never touched. Your markups, min prices and history live in your database, so an
  update can't reach them either.
- If a new version fails to install, it puts the old one back by itself.
- Want the Revenue Manager to work differently for you (wording, branding on owner reports,
  what a card includes)? Just ask. Your changes are saved in `~/.solnest/revenue-manager/`,
  outside this folder, so updates keep them.
- Saying **update the revenue manager** still works and gets the latest release right away.
  It keeps a backup, so it can go back one step.

## 5.1.1

A fix for OwnerRez, in plain English.

**OwnerRez nights with a 1-night minimum get a pricing verdict again**

- OwnerRez only sends a night's minimum stay when it is 2 nights or more. On a 1-night minimum it
  sends nothing, so the card read those nights as "no min-stay rule in the PMS" and held back its
  pricing opinion on every one of them (27 to 30 open nights a run on one property).
- The card now reads a priced OwnerRez night with no minimum stay as a 1-night minimum, the same
  way PriceLabs does, and prices it like any other night.
- A minimum stay OwnerRez does send is used exactly as sent. A night with no price is still
  refused. Every other PMS is unchanged: a night that comes with a price and no minimum stay
  still has its pricing held back and named at the top of the card.
- Thanks to Amanda Daigle for the report (October 22, on 5.0.10).

## 5.1.0

Fixes from the Summit 2.0 student reports, in plain English.

**If your PriceLabs listing uses a custom seasonal profile** (S2-007)

- The card now reads each night's real min and max from your seasons. "Nights at your min",
  "nights at your max" and the suggested price ranges use them. When your seasons set the min on
  most of the next 30 nights, the min price line is about that season's min, not the listing-level
  min that no night uses.
- Every date change is checked against that night's own min. An override below a season's min is
  stopped. One that is below your listing-level min but above the season's min now goes through.
- Changing your listing-level min, base or max when seasons cover every night is stopped with
  "NO NIGHT uses the listing-level min", because it would change nothing. When seasons cover some
  nights, the change card and the "applied and verified" line say how many nights it reaches.
- Seasons are still changed in PriceLabs. This tool never writes them.

**Your copy is yours** (S2-002)

- Setup downloads the Revenue Manager instead of linking it to our GitHub, and unlinks a copy that
  was cloned. Saying "save" never tries to send anything to GitHub.
- When a new version is out, the last line of your pricing card says so. Say **update the revenue
  manager** and Claude updates your folder and reinstalls the plugin. Your keys, markups and
  history stay as they are.

**Hostfully** (S2-023, S2-024)

- Reviews are read again: Hostfully dates a review as a plain day, and those were being thrown out.
- If Hostfully holds none of your Airbnb reviews, the card says so instead of treating Hostfully's
  count as your listing's.
- Pacing against last year works where Hostfully's booking times prove it. Where they cannot, it
  still says NO DATA instead of guessing.

**Setup** (S2-022, S2-040)

- A property PriceLabs still knows by an older PMS id (common for Hospitable listings from the
  Smartbnb days) is matched by its Airbnb or VRBO listing id. Thanks to the student who sent the
  fix.
- Google Vacation Rentals can have its own markup (`google=10`) when it differs from your direct
  one. Without one, Google still uses your direct markup.

**How to get it**

- Already set up? Paste the GitHub link into Claude Code and say **set this up**. This one time it
  brings your folder up to date and unlinks it from GitHub. From then on, the card tells you when
  there is an update.

## 5.0.10

Setup, found in the night-before audit (nothing in the plugin changed):

- **A Mac without Apple's command line tools no longer gets a false ✅ for Git.** On a Mac
  `/usr/bin/git` is always there, a stub until those tools are installed, so the old
  `command -v git` passed with a blank version. Git now counts only when `git --version` answers.
  A Mac without it gets a ⚠️ line and Apple's installer window, and setup carries on: nothing here
  needs Git once the folder is downloaded. Windows without Git is still a stop.
- **A Mac with no Git can still get the folder.** README and SETUP give a curl and tar download
  for when `git` fails with `xcrun: error`.
- **Windows: winget installs Node from the winget source only** (`--source winget`), so an
  unreachable Microsoft Store no longer aborts it, and a failure prints winget's own last line.

## 5.0.9

From a full bug review:

- **An undo is never refused because your min went up.** Putting back a price that is now below
  the min says so loudly (`UNDO RESTORES A NIGHT BELOW YOUR MIN`) and goes ahead, on PriceLabs and
  on a PMS calendar, as Beyond already did. A normal plan below the min is still refused.
- **A dateless inquiry, declined request or cancellation no longer blocks the whole property**
  (Hostaway sends no dates for a dateless inquiry). A booked stay with bad dates still does.
- **Smoobu: a long-stay discount or coupon makes that booking's revenue unknown** instead of
  counting the full base price as paid.
- **A connection cut mid-response is a plain "no readable response"**, not a traceback, on every
  read, write and setup call.
- **Migration 001 gives the tables to the service role only**, so running it alone never opens
  them to the anon key.
- **The PriceLabs MCP write tools are guarded.** `pricelabs_set_overrides` and
  `pricelabs_update_listings` need `confirm: true`, a price type, the listing's currency, a fixed
  night at or above the min, and min <= base <= max; a value 5x off live is refused. The Revenue
  Manager still writes only through `apply_change.py`.
- `reduce_prices.py` reuses a cached price pull for 15 minutes, not the whole day.

## 5.0.8

From a second Codex review:

- **A deleted override is put back after any refusal**: an HTTP error, an `error` or
  `error_code` body, or an `errors` list. The put-back is retried three times (2 s, then 4 s)
  before the card says the dates have no override and to undo right away.
- **Setup never shows a green check when nothing can be priced.** It ends `NOTHING TO PRICE` with
  the reason for each property; otherwise `SETUP DONE` says how many are ready to price.
- **A property setup marked ❌ is never priced by hand**; the reason and the fix are said instead.
- **Pickup says "at least"** when some bookings carry no creation time.
- The Claude desktop app is found on Windows even when `%APPDATA%` is a Windows-style path.

## 5.0.7

From a Codex review:

- **An override write refused with HTTP 200 and an error body now also puts the deleted override
  back**, like a 400 already did. If the put-back itself fails, the message says the dates have no
  override and to undo the change right away.
- **Pacing never prints a count it cannot trust.** When bookings in the PMS carry no status history
  (some Guesty bookings), the row says so instead of showing 0 beside real bookings.
- **Beyond uses the listing's own date for what is past**, not the later of two clocks; a computer a
  day ahead of the listing refused valid nights.
- **Setup says up front what cannot be priced**: a property with no PriceLabs or Beyond listing, or
  with only a direct-booking markup, shows ❌ with the reason, and is never offered for the first run.

## 5.0.6

- **A percent date override no longer wipes the date.** Changing an override to a percent price
  dropped its currency even when it kept a fixed min price; PriceLabs refused the re-post (HTTP 400)
  after the old override had been deleted, and the date was left with none (live 2026-09-28, two
  dates). The currency now stays while any fixed amount stays, and if PriceLabs ever refuses the
  re-post, the writer puts every deleted override back exactly as it was before reporting the failure.

## 5.0.5

- **Every card opens with the flywheel, in plain English.** Six rows (Visibility, Views,
  Bookings, Reviews, Ranking, Pacing), each with a verdict (✅ OK, ✅ AHEAD, ⚠️ BEHIND,
  ❌ NO DATA) and the listing's number next to its benchmark: similar listings, the market, or
  the same point last year. The last line names the first stage that breaks and what it means.
- **The markup question is asked on every setup run.** It was skipped when the database
  already had properties (a teammate on the same portfolio); now the stored numbers are shown
  for a yes or a correction. Booking sites are read from the PMS (`--list-sites`), so the only
  question is the markup on each one plus direct.
- **Markups go into the database only through setup**, which adds to what is stored. A
  hand-written update replaced every stored markup on a shared portfolio and every card
  refused to price; Claude is now told never to write the property settings by hand.
- **The connections check shows only what the Revenue Manager uses**: the PMS, the pricing
  tool and Supabase (required), then ranking and cleaning tools (optional). Keys for the other
  summit skills (Kie, AirROI, Meta, Firecrawl, Gemini) are never mentioned.

- **No restart between install and the first run.** After the plugin installs, setup goes
  straight on to the booking-site markups and the property mapping (this folder's own
  scripts), then shows a green check ("Revenue Manager is set up", with the properties it
  mapped) and offers to run it on one property right away, reading the skill from this folder.
  The only restarts left are the ones after step 0 or 1 install a missing tool or server.

## 5.0.4

- **One link does the whole setup, on Mac and Windows.** "Set this up" now checks the tools
  first (Git, Node.js, uv, Python 3.13) and installs any that are missing from inside the
  desktop app (`install-tools.sh`, the same installer the connections kit ships), then finds
  the connections kit you unzipped the week before the summit, runs its scoreboard and repairs
  a red PMS, pricing or Supabase row before installing the plugin. It used to stop and send
  you back to the kit.
- **Finds Claude Code's own command** inside the desktop app on Windows and Mac, and installs
  the command-line copy itself if there is none.
- Installing twice is fine: the plugin source and the plugin are updated, not refused.

## 5.0.3

- **Windows works on the first run.** Every command now starts with
  `uv run --with tzdata --python 3.13 python`: Windows has no timezone database of its own,
  and without it every property card blocked with "PMS property timezone is missing or
  unreadable" (one code path quietly read the property as UTC first). A missing database is
  now named as the cause. Setup closes its workbench file (Windows cannot delete an open
  file), and the repo checks out with Unix line endings so the scripts run in Git Bash.
- **A property name no longer has to be exact.** "apres arcade" finds "The Après Arcade":
  accents, capitals, punctuation and a leading "The" are ignored, an exact name still wins,
  and a miss lists the closest names instead of just refusing.
- **Numbers that were wrong or missing on the card.** PriceLabs' "-1.0" no-data marker could
  print as a real RevPAR; one cancelled booking in another currency refused the whole
  reservations pull (the check now covers live bookings only); on Beyond a $0 price was
  silently replaced by the current price instead of being flagged.
- **PMS fixes.** Hostaway's own "unknown" booking status was filed as declined; Smoobu never
  asked for cancelled bookings; an Uplisting booking without its own currency now uses the
  property's; OwnerRez's Booking.com listing id was dropped by a spelling mismatch; a Lodgify
  multi-room property is refused for bookings the way it already was for its calendar; Guesty
  counts as connected only with both its id and secret; the Hospitable card no longer says
  "first live write" (it was written live on 2026-09-25).
- **Undo is safer.** A day-of-week rule undo was refused when PriceLabs omitted unset days
  from the saved rule, and that refusal blocked the whole rollback; the missing days are now
  filled with 0, as the write path already did. Every writer leaves a `.sending.json` marker
  before a send and removes it once the journal is written, so a crash mid-send leaves a trace.
- **The PriceLabs MCP server's delete-overrides tool needs `confirm: true`** and refuses
  otherwise; set-overrides already never cascades to child listings.
- **The Excel report writes percentages as numbers**, formatted 0%, so the columns sort and
  sum; they were text before.
- Under the hood: one MCP transport for RankBreeze and IntelliHost (three drifted copies
  before; `initialize` now once per session), one sentinel set for the reducers and the fact
  check, and the workbench and reducer caches share one root.

## 5.0.2

- **Every OTA needs its markup, and none is special.** Setup used to require only the Airbnb
  markup and treat VRBO, Booking.com and the rest as optional, so a property priced for
  those channels was compared to the market with the wrong number, and a property not on
  Airbnb could not be analyzed at all. Setup now asks which booking sites you list on and
  the markup on each, and stops ("<property> is listed on vrbo with no markup") until every
  booking site has one. Hospitable, Guesty and OwnerRez report which sites each property is
  on, so a missing one is caught even if it was not mentioned (measured live on Hospitable:
  Airbnb, VRBO and Booking.com).
- **One property can have its own markup:** `--markup-for "<property>:<channel>=<percent>"`.
- **Channel spellings are one name:** Booking.com/booking_com, HomeAway/VRBO. Google
  Vacation Rentals (Hospitable's `gvr`) sells the direct-booking price, so it uses the
  direct markup and never needs one of its own.
- **Two Airbnb listings on one property** (a parent/child pair, or a second unit like a
  cottage rented on its own) no longer lose ranking: setup ranks by the one RankBreeze
  tracks when exactly one is tracked, otherwise it names both ids and
  `--airbnb-for "<property>=<room id>"` picks one. Measured live: The Farm House.
- **The card lists every markup** and says which one the market comparison used: Airbnb's
  when the property is on Airbnb (the market data is Airbnb prices), otherwise its own OTA's.
- **Security: the PriceLabs suggestions table now has row-level security.** Migration 004
  created it without, so Supabase's security check showed an ERROR ("RLS Disabled in Public")
  on every install and the project's public key could read and change that table. The skill
  re-applies 003 and 004 on every run, so existing installs are fixed on their next run.
  `set_updated_at` gets a fixed search path (Supabase warning).
- **A $0 booking is asked about, never assumed.** A reservation at $0 in the PMS counted as
  neither booked nor open. That is right for an owner or comp stay and wrong for a guest who
  paid outside the PMS (measured live: a Hospitable booking paid by Stripe read as 5 unsold
  nights, so the next 7 nights showed 29% booked when they were full and a funnel "break"
  stood that was not one). The card now names each $0 booking at the top, asks whether it
  was paid elsewhere or is an owner/comp stay, and shows the 30-night pace, funnel verdict
  and min price as shown and as if paid. Stays the PMS marks as owner or maintenance stays
  are not asked about. Each booking is named by the code the host sees (Hospitable's code,
  Guesty's confirmation code); a PMS that sends none gets its booking named by site and
  dates, never by an internal id. The booking guards read the same occupancy, so the card
  also names the DSO suggestions and rule changes that depend on the answer (live: Boho's
  Oct 2 and Oct 9 cuts are held if the stay was paid), and the skill presents those as
  conditional until the host answers.
- **A night with a price but no min-stay rule no longer blocks the whole card.** Measured live
  on an OwnerRez account (23 properties, read-only): one property's 13 December nights came
  back with a price and no minimum stay, and the card refused all 90 nights. Those nights are
  now classified, their pricing is withheld and named at the top of the card ("NO MIN-STAY
  RULE IN THE PMS"), and the rest is priced. A missing price still refuses as before.
  OwnerRez bookings are named by their channel code (Airbnb's HM code, VRBO's), measured on
  240 of 252 recent bookings.
- **The history read can no longer be skipped.** The skill told the model to read four audit
  tables before every analysis; in 8 of 9 test runs it skipped at least one. The runner now
  reads all four for every property and prints one History line on the card (changes,
  decisions and market snapshots logged, each with its latest date, or "this run is the
  baseline"). The change log is matched on the PriceLabs listing id as well as the PMS id.
- **Big portfolios no longer block on PriceLabs' 60-calls-a-minute limit.** A property run
  makes 7-8 PriceLabs calls, so 8 or more back to back hit it and the card was blocked. A
  rate-limited read now waits out the minute (at most two retries); writes never retry.
- **"They look but don't book" only when they really don't.** RankBreeze's similar-listings
  booking and conversion rates are Airbnb's per-day averages by stay date (RankBreeze and
  Airbnb help centres), so they run 20 to 34% in long-stay markets and ~3% elsewhere. A
  funnel stage below similar listings now counts as a break only when the property's next
  30 days also trail the market; selling with or ahead of it says "not a funnel problem".
  Live on Solnest: Sunburst, Olde Town and Azure Palms cleared; Urban Nest, Apres Arcade
  and Boho still flagged, now with the bookings evidence.
- **Already set up? Nothing breaks.** Stored markups keep working exactly as before; run
  setup again to add the other booking sites.

## 5.0.1

- **Update your installed copy.** Claude Code only refreshes an installed plugin when its
  version number changes, so a copy installed from 5.0.0 keeps the old skill until you
  update it. Put the new files in the same folder you installed from (unzip the new zip over
  it, or `git pull` if you cloned it), then run
  `claude plugin marketplace update str-secrets-revenue-manager` and
  `claude plugin update revenue-manager@str-secrets-revenue-manager` (or just ask Claude to
  "update the revenue manager plugin"). New copy in a different folder? Run step 2 of
  `SETUP.md` from there instead. Then fully quit and reopen Claude Code.
- **All 8 PMSs read and write.** Hostaway, Lodgify, Uplisting, Smoobu and Hostfully join
  Hospitable, Guesty and OwnerRez in the runner and in setup (`--pms <name>`). With two PMSs
  connected, `--pms` is required and the run says so. Hospitable, Guesty and OwnerRez reads
  are live-tested; the other five are built from each vendor's API docs, and each
  `references/<pms>.md` says which is which, endpoint by endpoint.
- **PMS price changes through the safe writer.** `apply_change.py --target <pms>` writes the
  nightly price and min stay straight to the PMS calendar, with the same plan, yes, re-read
  and one-step undo as PriceLabs. It refuses a PMS price change on a listing PriceLabs or
  Beyond manages (the tool would overwrite it on its next sync). A PMS that applies changes
  late (Hospitable, OwnerRez, Uplisting) gets a read-only `verify` to check again later. No
  write has been live-tested yet, so every card says "first live write for" plus the tool's
  name, "read the after-values carefully".
- **Beyond.** Setup and the runner take `--pricing beyond`, and the writer takes
  `--target beyond`. The Beyond card prices and names everything Beyond's API doesn't give
  (market percentiles, the PriceLabs rule check, per-date min stay). Built from Beyond's
  docs.
- **Writer fixes.** A PriceLabs override is checked against the live min and max; min, base
  and max are re-checked at apply; an undo is built from what's live now, skipping dates
  already back and dates in the past; the journal is always written; plans expire after 24
  hours and refuse past dates; any error is a plain "CANNOT WRITE", never a traceback.
  The bundled connectors in `mcp-servers/` match: PriceLabs overrides never spill onto child
  listings, and Hospitable's calendar tool sends the documented shape with a 20x sanity
  check.
- **Currency guard.** A Hospitable property in a currency without two decimals (JPY, KRW,
  VND, KWD, BHD and the like) is refused with a plain reason instead of reading 100x off.
- **Check-in/check-out day rules.** Lodgify and Smoobu don't share them, so that's now a
  named gap on the card ("nights are read as having none") instead of a calendar the run
  refuses.
- **Sync mismatches stay on their own date.** When the PMS and PriceLabs disagree on a
  night, only that night's pricing opinion is held back and listed at the top. The whole run
  stops only when more than 20% of open nights disagree.
- **Every run says what your min price should be.** Lower, raise or keep, with the number
  and the plain reason, capped at the 15% move and flagged if bigger. It never asks for a
  breakeven. For a property the PMS prices itself, setup saves the min with
  `--min-price "<property>=<amount>"`, and the writer won't cut a price there without one.
- **The zip and the GitHub copy are now the same files.** Both are built from the same
  commit, and a check refuses to ship a zip that differs by a single byte.
- **Markup is what you tell it.** The skill asks what markup you add per channel and stores
  exactly that. It never works a markup out from a gap between your PMS and PriceLabs.
- **Every price change goes through the safe writer** (plan, apply on a yes, re-read,
  rollback). A tool the writer can't reach yet gets the change as exact steps to do by hand,
  never a raw write.
- **RankBreeze uses its hosted MCP tool names**, and IntelliHost has its own short guide.
- **Setup and the runner use `uv run --python 3.13 python`**, same as the connections kit.
- **A shorter skill.** PMS notes and the long framework moved into `references/`. Every rule
  is still there.
- **Cleaner docs.** Setup order is install, fully quit and reopen, then first run. Example
  addresses and figures are neutral public examples. The old `standalone/` setup is marked
  legacy and no longer walks through the retired RankBreeze browser cookie.

## 5.0.0 (STR Secrets Summit 2.0)

- **The flywheel runs on every call.** Every property card opens with Visibility, Bookings,
  Reviews and Ranking, in that order. A missing piece still gets a price; the card says what
  it priced without, up top. Only a missing PMS calendar stops a property.
- **Min price is an answer, not a question.** Every run says what each listing's min should
  be. It never asks for a breakeven.
- **15% max move** (was 25%). Anything bigger is flagged loudly on the card.
- **Changes on a plain yes.** Every change is shown first, applied on a yes, then read back
  to prove it took. One yes can cover a batch. Nothing changes on its own.
- **Your PriceLabs rules get checked.** Last-minute, far-out, day-of-week and seasonality
  are each measured against the market: working, underperforming, or not enough data.
- **PriceLabs' own suggestions are kept.** Its actions and nudges are saved every run, as one
  input among many.
- **Hospitable + PriceLabs get a tested runner**, with a first-run setup that maps every
  property for you and tells you about any it can't.
- **Evening runs work.** After 5pm Pacific, PriceLabs' market data has already moved to
  tomorrow; the run now starts tomorrow and says so, instead of stopping.
- **Guesty and OwnerRez get the tested runner too.** The runner picks the connected PMS on
  its own, and each one was tested read-only on a real account.
- **IntelliHost as a ranking source.** Visibility and Ranking can come from IntelliHost when
  RankBreeze isn't there. A property without IntelliHost Premium gets a named gap, not a
  failure.
- **RankBreeze through its hosted MCP.** The funnel and rankings come from RankBreeze's
  official MCP, the one on every listing plan. No browser cookie.
- **No-rates mode.** If a PMS never exposes nightly prices, the run still checks bookings and
  availability and says it priced without the PMS rate. A PMS that drops only SOME prices is
  still refused.
- **Setup is the STR Secrets connections kit** plus a short `SETUP.md`. The old all-in-one
  setup lives in `standalone/`.

## 1.1.0 (plugin 4.1.0)

- **Fresh-Supabase fix.** The skill now bootstraps its own schema (Step 3.0). It checks for the
  four audit tables and applies migrations 001 + 002 itself when they're missing, so a brand-new,
  completely empty Supabase project works on the first run. Previously the pre-flight ran
  `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`, which still errors with
  `relation "pricing_decisions" does not exist` when the table itself was never created.
- **Graceful degrade instead of a crash.** A read-only Supabase MCP, an `anon` key, or the wrong
  project no longer aborts the run. The skill warns once, disables audit logging, and delivers the
  full pricing analysis anyway.
- **Empty history is no longer treated as a failure.** A first run reports "no history yet, this
  run becomes your baseline" and continues instead of stopping.
- **Broader Supabase detection.** Any Supabase MCP flavour is recognised (`mcp__supabase__*`, a
  named server like `mcp__supabase-<name>__*`, or the connector flavour). A project-scoped server
  with no `list_projects` is correctly treated as working.
- **README:** real click-by-click Supabase account walkthrough, an explicit warning not to register
  the MCP with `--read-only`, `service_role` vs `anon` called out, and the manual SQL-Editor step
  removed as a requirement.

## 1.0.0

- First public release.
