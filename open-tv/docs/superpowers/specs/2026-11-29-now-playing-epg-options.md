# "Now playing" for OpenTV channels — scoping and options

Date: 2026-11-29. Status: research + two options, nothing built. Scope: show the
current (and next) programme for each channel, starting with `sports`.

## What exists today

- `sports` playlist: 532 channels, **all 532 carry an iptv-org `tvg-id`** in the
  `Channel.cc@FEED` form (e.g. `beINSportsUSA.us@SD`). The full `all` playlist in
  the cache (Aug 2026 copy): 12,750 entries, 10,794 with an id.
- The page shows name + group in the sidebar and name/group/URL above the player.
  No programme data anywhere; the only "what's on" signal is the thumbnail frame.
- Plumbing we can reuse: `proxy.py` daemon on 127.0.0.1:8787 (always alive while
  the app runs), `runner.py` detached background jobs with event-log polling,
  the cache dir with a 24 h playlist TTL, and `channels.py` as the list source.

## Sources researched

| Source | What it is | Channel ids | Sports coverage (measured) | Freshness | Catch |
|---|---|---|---|---|---|
| iptv-org hosted guides | Pre-built XML under `iptv-org.github.io/epg/guides/` | iptv-org | — | **Dead.** GitHub Actions disabled; README no longer mentions them | Not an option |
| iptv-org/epg grabber + `api/guides.json` | Node scrapers for ~250 sites; `guides.json` maps channel+feed → site/site_id | iptv-org, exact | **329 / 532 = 62 %** (288 exact feed, 41 channel-level). 45 sites; top 10 sites cover 249. `all`: 4,554 / 12,750 = 36 % over 182 sites | Each site 1–14 days ahead; grab daily | Needs Node ≥ 18.18 (or Docker `ghcr.io/iptv-org/epg:master`); 6 sites marked broken today (`tvtv.us` costs 4 sports channels); sites rate-limit |
| epgshare01.online | 100 free XMLTV files, rebuilt daily (~17:38 UTC today); per-country + aggregates (`US_SPORTS1` 0.9 MB gz / 102k programmes, `BEIN1`, `SPORTKLUB1`, `ALL_SOURCES1` 202 MB gz) | **Own scheme** | Exact id: **16 / 532 = 3 %**. Name-fuzzy: ~206 more → **~42 %**, with false positives. Rescues 0 of the 203 channels iptv-org lacks | ~4 days ahead | Volunteer site, no terms; several files empty/stale (`DRAFTKINGS1`, `SSPORTPLUS1`, `RALLY_TV1`, `KZ1`) |
| epg.pw | Per-country XMLTV for 20 countries (US, GB, FR, DE, BR, RU…) | Numeric | Not measured; name matching only | "current week" | No API; data "processed by AI" |
| open-epg.com | Custom XMLTV from chosen channels | Own | Not measured | Once a day, 18:00 CET queue | Account required, 400 channels free, 30 downloads/day |
| Schedules Direct | Paid JSON API, US/CA/MX + some others | Gracenote | Not a fit for a world public-IPTV list | — | $35/yr, 4 lineups, manual mapping |
| TheSportsDB | Sports events; TV-by-day endpoint | — | Not a fit | — | TV endpoint is premium v2, no channel filter documented |
| In-stream metadata (DVB EIT in TS, HLS ID3) | Now/next inside the broadcast | — | Not measured; restreams strip it | — | Not viable in practice |

Numbers come from matching the cached `sports.m3u` against today's
`guides.json` (180,680 rows) and all 100 epgshare01 id lists (56,387 ids).
Scripts: `coverage.py`, `epgshare_match.py`, `make_channels_xml.py` in this
session's scratchpad.

## Option A — self-host the iptv-org grabber (recommended)

**How it works**

1. `epg.py` builds a custom `channels.xml` from `guides.json` for the channels in
   the playlist (one source per channel; exact feed first; skip sites marked
   broken). Done as a spike: 532 sports → 325 channels over 49 sites.
2. A background job (same `runner.py` pattern as the signal check, or a daily
   launchd/cron entry, or the Docker image) runs
   `npm run grab --- --channels=… --days=2 --maxConnections=10` and writes
   `guide.xml` into the cache dir. Refresh when older than ~12 h.
3. Python parses `guide.xml` into a compact programmes table (parquet, like
   `health.parquet`); `proxy.py` gains `/epg?ids=a,b,c` (or `epg.py` via
   `runPython`) returning now/next per `tvg-id`, computed from XMLTV offsets.
4. The page shows a "now" line + progress bar under each channel and now/next
   above the player; refreshes every minute.

**Coverage:** 62 % of sports channels by exact id today, 36 % of `all`.
No fuzzy matching, so no wrong programmes.

**Cost / risks:** Node.js (or Docker) becomes a requirement next to ffmpeg
(the grabber clone is 157 MB + `node_modules`). Per-site scrapers break; the
project tracks status in `SITES.md`. Grab time for sports is unverified
(estimate: a few minutes for 1–2 days at 10 connections). Be gentle with
`maxConnections`; sites block heavy use.

**Work:** ~1.5–2 days: generator (spike done), job wiring + refresh policy,
XMLTV parser + table, API, sidebar/header UI, offline tests with a fixture
`guide.xml`.

**Open item:** the test grab was blocked by the permission classifier in this
session. Run it yourself to get today's real per-site success rate:

```
cd /private/tmp/claude-501/-Users-sinakashuk-Fused-showcase-open-tv/bf635820-90de-4078-a9c3-35cd58164273/scratchpad/spike/epg
npm run grab --- --channels=../sports.channels.xml --days=1 --maxConnections=10 --output=../sports.guide.xml
```

## Option B — ready-made XMLTV from epgshare01 (pure Python, no Node)

**How it works**

1. A background job downloads the per-country files for the countries present in
   the current category plus `US_SPORTS1`, `BEIN1`, `SPORTKLUB1` (~30 MB gz/day
   for sports; the 202 MB `ALL_SOURCES1` is impractical).
2. A matcher maps playlist channels to epgshare ids by normalized name +
   country, using `name`/`alt_names` from iptv-org `channels.json`, plus a
   hand-kept override table in the repo for the important ones (ESPN, beIN,
   Sky Sports…).
3. Same parser, API and UI as Option A.

**Coverage:** ~40 % of sports with fuzzy names (3 % exact); precision is lower,
so some channels will show the wrong programme until overridden.

**Cost / risks:** no new runtime; depends on one donation-run site that could
vanish or go stale per file; the mapping needs ongoing curation.

**Work:** ~1–1.5 days plus mapping upkeep.

## Complements (either option)

- Union of A and B adds nothing by exact id; a fuzzy B layer on top of A might
  add 10–15 % of sports. Not worth the precision loss as a first step.
- For the ~38 % with no guide anywhere, a "what's on" guess from the frame grab
  (the thumbnail job already has a frame; `fused.ai` vision could caption the
  playing channel on demand). It is a guess from on-screen graphics, not a
  guide; label it as such.

## Recommendation

Option A, sports only first, 1–2 days of data, daily grab. It is the only
source whose ids match the playlist exactly, it is project-maintained, and the
same pipeline scales to every category. Node is the price; the Docker image
is the fallback for machines without it.

## UI sketch

```
sidebar row
┌────────┬──────────────────────────────────────────────┐
│ thumb  │ ESPN                                     ☆ ● │
│        │ ▶ College Football: Ohio St @ Michigan        │
│        │ 12:00–15:30  ▮▮▮▮▮▮▮▮▮▯▯▯▯                    │
└────────┴──────────────────────────────────────────────┘

player header
ESPN  ·  Now: College Football: Ohio St @ Michigan (12:00–15:30)  ·  Next: SportsCenter 15:30
```

## Sources

- iptv-org/epg README: https://raw.githubusercontent.com/iptv-org/epg/master/README.md
- iptv-org/epg SITES.md: https://github.com/iptv-org/epg/blob/master/SITES.md
- iptv-org API (guides.json, channels.json, feeds.json): https://github.com/iptv-org/api
- Hosted guides discontinued (fork README + tutorial): https://github.com/timokluser-dev/epg , https://free-codecs.com/guides/free-epg-urls-for-iptv-tv-guide-links-that-still-work.htm
- epgshare01 listing + README: https://epgshare01.online/epgshare01/
- epg.pw XMLTV page: https://epg.pw/xmltv.html?lang=en
- open-epg FAQ: https://www.open-epg.com/app/faq.php
- Schedules Direct FAQ: https://schedulesdirect.org/faq
- TheSportsDB docs: https://www.thesportsdb.com/documentation

---

## Addendum (same day): pure Python, fetched on the fly — is it slow?

Question asked: skip Node, fetch a channel's guide only when that channel is
opened. Measured with one real request per site (today, from this Mac):

| Site (sports channels it serves) | How the site serves data | One fetch | Parse |
|---|---|---|---|
| mi.tv (12) | per channel-day HTML | 0.17 s | HTML |
| sky.com (10) | per channel-day JSON, needs a territory header | 0.35 s | JSON |
| meo.pt (8) | per channel-day JSON, needs origin/referer headers | 0.65 s | JSON |
| tv.blue.ch (21) | per channel-day JSON | 0.8–1.3 s | JSON |
| m.tv.sms.cz (13) | per channel-day HTML | 0.8–1.0 s | HTML |
| programetv.ro (11) | per channel-day HTML, 1.5 MB page | 1.3 s | HTML |
| gatotv.com (19) | per channel-day HTML | **10.5–11.5 s** (twice) | HTML |
| i.mjh.nz (87) | one XMLTV file per provider (Plex/au 5.8 MB, PlutoTV/us 7.4 MB, 20 files needed for sports) | 0.7–1.1 s per file | 0.07 s |
| epg.iptvx.one (57) | one 50 MB gz XMLTV for all 3,329 channels, refreshed ~hourly | 4.2 s download | 2.8 s streamed parse (375 MB uncompressed, 43 of 45 sports ids present) |
| watch.whaletvplus.com (9) | per channel JSON behind a token handshake | not timed | JSON |

So: most per-channel fetches finish in about a second and land behind the
signal check the page already waits for. The exceptions are gatotv (11 s) and
the first touch of an iptvx.one channel (about 7 s, then cached for a day).
Reliability flaps like streams do: the i.mjh.nz Plex/us file is empty today,
which blanks 15 sports channels.

Both whole-file sites are already XMLTV, so they need no scraping logic at
all: 144 sports channels (27 %) come from downloading and parsing XML. Each
per-channel site is a Python port of a 90–350 line JS config (URL builder +
parser); the top five ports add 76 channels (→ 41 %), the next three add 27
(→ 46 %), all 49 sites reach 61 %.

### Option 1 — fetch on click (lazy)

Click → `/epg` on the proxy (or `epg.py`) fetches that channel's day from its
site, parses, caches on disk (3–12 h), returns now/next; UI shows "guide
loading…" then fills in. Cost: no new runtime; ports as above; about 1.5 days
for the framework, the two XMLTV sites and five to eight per-channel sites.
Limit: the sidebar stays blank for channels you have not opened (prefetching
favorites and visible rows at low concurrency softens that).

### Option 2 — warm the open category in the background

Same fetchers, run as a `runner.py` job when a category is opened or the
signal check runs: XMLTV sites first (27 % of sports within ~10 s), then
per-channel sites at ~8 concurrent requests (~180 channel-days, 1–2 min);
cache 6–12 h; clicks are instant and every covered row shows "now". Cost:
Option 1 plus ~0.5 day for the job, progress and throttling.

Recommendation: build Option 1's fetchers (XMLTV sites + JSON sites first,
HTML sites next) and add Option 2's job on top; they share the code.
