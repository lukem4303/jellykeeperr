# Request flow v2.1 — search first, owner approves one exact torrent

A request must include the title and year. Jellykeeperr then searches Prowlarr for it, and when a suitable
release is found it sends the owner a Telegram approval card with the release's full name, peers, seeds, leechers
and size. Only releases that meet the configured policy are offered (by default 1080p, HEVC or H.264, < 5 GiB,
≥ 20 seeds, …).

## States (`src/jellybot/state_machine.py`)

```
submit ─► RESOLVING ─► SEARCHING ─► AWAITING_APPROVAL ──owner approves──► GRABBING ─► QUEUED ─► DOWNLOADING … AVAILABLE
              │            │               │ reject → REJECTED                 │
              │            │               │ "find alternative" → SEARCHING    ├─ approved release not found / changed
              │            │                                                   │  in the *arr → re-propose (AWAITING_APPROVAL
              │            └─► AWAITING_EXCEPTION (near misses) ─approves one─►┘  or AWAITING_EXCEPTION), never grab another
              └─► AWAITING_IDENTITY (ambiguous title) ─owner picks─► SEARCHING
```

* Everything before GRABBING is **read-only** on the media stack: identity lookup (`/api/v3/movie/lookup`,
  `/api/v3/series/lookup`) and Prowlarr search. Nothing is added to Radarr/Sonarr before approval.
* `POST /api/v3/release` (the grab) happens **only** in GRABBING, which is only reachable from AWAITING_APPROVAL /
  AWAITING_EXCEPTION via an owner Telegram approval. The fresh VPN check runs right before that POST.

## 1. Submit (validation)

* Movies: **title AND year required** (Discord `/jellyadd` year becomes required for type movie; core rejects
  missing year with "Please include the release year, e.g. /jellyadd title:Nosferatu year:1922 type:movie").
* TV: title AND season required; year optional.
* Initial state RESOLVING (no owner card yet). Availability gate, quota, duplicate check unchanged.

## 2. RESOLVING (identity, read-only)

* *arr lookup confirms the title+year exists. Exactly one confident match → store tmdb/tvdb/imdb ids + canonical
  title → SEARCHING. Several → AWAITING_IDENTITY (one IDENTITY card per candidate, as today). None → FAILED
  `not_found`. Already in Jellyfin → FAILED `already_available`.

## 3. SEARCHING (Prowlarr, read-only)

* `GET {prowlarr}/api/v1/search?query=<canonical title> <year>&type=search&categories=2000&limit=100` (movies);
  TV: `query=<title> S<season:02>`, `categories=5000`. Timeout 90 s.
* **Only indexers the target *arr has** are eligible: Radarr's/Sonarr's `GET /api/v3/indexer` names are
  `"<Prowlarr indexer name> (Prowlarr)"`; keep Prowlarr results whose `indexer` matches one of those (strip the
  " (Prowlarr)" suffix, case-insensitive). Results from other indexers are dropped (owner is told the count).
* Normalize each result (title, size, seeders, leechers, indexer, indexerId, guid, infoUrl, publishDate,
  imdbId/tmdbId when present) into `ReleaseCandidate` using the existing title parsers in services/normalize.py
  (resolution, codec, source, year, season, full-season). Identity: if the result carries tmdbId/imdbId it must
  equal the request's; else the normalized title must match the canonical title (normalized word match) and the
  parsed year must equal the request year (movies). Mismatches are hard exclusions.
* `policy.rank()` (unchanged rules). Selected → AWAITING_APPROVAL with ONE `ApprovalKind.REQUEST` card.
  None qualifying → AWAITING_EXCEPTION with up to 3 near-miss `EXCEPTION` cards (siblings, supersede=False) +
  NO_QUALIFYING_RELEASE event. Zero results → AWAITING_EXCEPTION with an explanatory alert (owner can /retry later
  or /cancel).
* Exclusion list (kv `excluded:<id>`) still applies ("find alternative", uncertain grabs).

## 4. The approval card (Telegram)

Payload of the REQUEST/EXCEPTION approval (hash-bound) — the exact release:
`{request_id, requester, media_type, title, year, season, release: {guid, indexer, prowlarr_indexer_id, title,
size_bytes, seeders, leechers, peers (= seeders + leechers), resolution, codec, source, languages, publish_date,
info_url}, policy_checks: [...], violations: [...] (exceptions only)}`

Card text (HTML-escaped, owner-only so release/indexer names are allowed):

```
🎬 Approve download — R12
Nosferatu (1922) · requested by alice (Discord)

Torrent: Nosferatu.1922.1080p.WEB-DL.x265.10bit-GRP
Size: 2.41 GB · Seeds 312 · Leeches 41 · Peers 353
1080p · HEVC · WEB-DL · English · from IndexerA · 3 days old

Policy: ✓ 1080p ✓ HEVC ✓ < 5 GB ✓ ≥ 20 seeds ✓ WEB-DL
[Approve] [Reject]        (+ "Find another" → ALTERNATIVE)
```
Exception cards list the violated rules with ✗.

## 5. GRABBING (after approval)

1. Fresh VPN check (existing) — failure → stay GRABBING, retry with backoff, owner alert.
2. Add the title to the *arr **unmonitored, no search** (existing `add_movie`/`add_series`).
3. Interactive search in the *arr (`GET /api/v3/release?movieId=` / `seriesId=&seasonNumber=`), find the approved
   release: match by `guid` first; else same normalized title AND |size difference| ≤ 1 %. Re-validate seeders
   (≥ half of approved, still ≥ policy minimum for non-exception approvals).
4. Found → (dry-run: alert "DRY RUN: would grab <title>" and FAILED `dry_run`) else `POST /api/v3/release`
   {guid, indexerId} of the *arr's copy → history correlation → QUEUED (all existing F-02/F-04 logic).
5. Not found / materially changed → never grab something else: re-run the Prowlarr search and re-propose
   (AWAITING_APPROVAL or AWAITING_EXCEPTION) with an owner alert "the approved torrent is no longer available".

## 6. Owner actions

* Approve → GRABBING. Reject → REJECTED (request) / exception declined (sibling cards stay). "Find another"
  (ALTERNATIVE kind, from AWAITING_APPROVAL/AWAITING_EXCEPTION/QUEUED/STALLED/FAILED) → exclude current guid,
  SEARCHING. `/retry` (FAILED) → SEARCHING. `/cancel` works in every pre-download state.

## 7. Additions (owner, 2026-12-06)

### TV shows
* Same flow and the same rules as movies (HEVC → H.264, ≥ 20 seeds, WEB-DL/BluRay/WEBRip, no CAM, English
  preferred), plus:
  * the user **must** name the season: Discord accepts `s01`, `S1`, `season 1` or `1` → stored as an int; a request
    without a season is rejected ("Please include the season, e.g. season:s01").
  * only **complete season packs** for that season qualify; season pack size **≤ 25 GB**
    (`JELLYBOT_POLICY_TV_MAX_SEASON_BYTES`, default 26843545600).
  * resolution: **1080p preferred; 720p qualifies only when no qualifying 1080p pack exists**
    (`JELLYBOT_POLICY_TV_FALLBACK_RESOLUTION=720`, 0 disables). This is an owner rule, not an exception: the card
    says "720p (no qualifying 1080p found)".
* Prowlarr TV search: `query=<title> S<season:02>`, `categories=5000`.

### VPN status at intake and on the card
* The VPN check (vpn.py — qBittorrent `connection_status == connected` and tracker IP ≠ home IP) also runs
  **when a request is submitted** (Discord/Hermes/onboarding). If it fails, the request is refused with
  "Downloads are paused right now (VPN not live). Please try again later." and the owner gets one alert.
* Region: look up the VPN exit IP (never the home IP) via `https://ipinfo.io/<vpn_ip>/json` → city, region, country
  (cache per IP 1 h; failure → "region unknown").
* Every REQUEST/EXCEPTION approval card shows the result of a check run while building the card:
  `🔒 qBittorrent VPN: live · 193.19.207.99 · Khadki, Maharashtra, IN · checked 14:02`
  or `⚠️ qBittorrent VPN: NOT live (<reason>)`. Full VPN exit IP is shown (owner-only card); the home IP is never
  shown. The fresh check right before the grab (GRABBING) remains.

## 8. Single-episode requests (owner, 2026-12-06)

* Discord: `/jellyadd title:Flash Gordon year:1954 type:tv season:s01 episode:5`, or `season:s01e05` in the season field
  (parser accepts `s01e05`, `S1E5`, `1x05`; a separate `episode` option accepts `5`, `e05`, `E5`).
  No episode → whole-season request (existing behaviour). Episode without season → rejected.
* Stored: new nullable `requests.episode` column (migration v2). Duplicate detection includes the episode;
  a whole-season request and an episode request of the same season are different requests.
* Prowlarr query: `<title> S<ss>E<ee>`, categories 5000.
* Policy (episode mode): only single-episode releases for exactly that season+episode qualify (season packs and
  other episodes are hard exclusions); size ≤ `JELLYBOT_POLICY_TV_MAX_EPISODE_BYTES` (default 4 GiB = 4294967296);
  same 1080p → 720p fallback, codecs, ≥ 20 seeds, sources, CAM block.
* Card: title line shows `S01E05`; everything else as §4.
* GRABBING (Sonarr): add series unmonitored (existing), find the episode id via
  `GET /api/v3/episode?seriesId=&seasonNumber=` (episodeNumber match), interactive search
  `GET /api/v3/release?episodeId=`, match the approved release (guid, else title+size ±1 %), grab exactly it.
* Monitoring/import: done when that episode has a file in Sonarr (`hasFile` on the episode) and Jellyfin lists
  the episode (`/Shows/{id}/Episodes?season=N` contains IndexNumber == episode). Subtitles: only that episode's
  file. Discord status/DM shows `S01E05`.
