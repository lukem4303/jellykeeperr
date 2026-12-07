# Verified external API reference (2026-12-06)

Verified against official OpenAPI specs / source. Items marked UNVERIFIED must be handled defensively.
Do not use endpoints not listed here without verifying them first.

## Radarr (API v3) — auth header `X-Api-Key`
- Health: `GET /ping`, `GET /api/v3/system/status`, `GET /api/v3/health` (`source,type,message,wikiUrl`).
- Lookup: `GET /api/v3/movie/lookup?term=`; `GET /api/v3/movie/lookup/tmdb?tmdbId=`; in library: `GET /api/v3/movie?tmdbId=` (array).
- Add: `POST /api/v3/movie` body MovieResource: `tmdbId,title,year,qualityProfileId,rootFolderPath,monitored:false,minimumAvailability:"released",addOptions:{searchForMovie:false,monitor:"none"}`.
  Jellykeeperr policy: **always unmonitored, never search on add.** If the movie already exists, reuse it (do not change monitoring).
- Profiles/folders: `GET /api/v3/qualityprofile`, `GET /api/v3/rootfolder`.
- Interactive search: `GET /api/v3/release?movieId=` → ReleaseResource[]: `guid,indexerId,indexer,title,size,seeders,leechers,quality{quality{name,resolution,source}},customFormats,languages[{name}],rejections[],rejected,approved,protocol,infoHash,movieId,publishDate`. (Older builds return rejections as strings; newer may be objects with `reason` — handle both.)
- Grab: `POST /api/v3/release` body `{"guid":..., "indexerId":N}` (optionally `movieId`). Release cache keyed by indexerId+guid, **30 min TTL, lost on restart** → 404 "Couldn't find requested release in cache" → re-search and re-validate. 409 = indexer fetch failed. Response has **no downloadId**.
- Correlate: `GET /api/v3/history/movie?movieId=&eventType=grabbed` (or `/history?downloadId=`), match `data.guid` == grabbed guid → `downloadId` (qBittorrent hash, UPPER-case; compare case-insensitively).
- Queue: `GET /api/v3/queue/details?movieId=` (array) or `/api/v3/queue?movieIds=` (paged `records[]`). Fields `downloadId,title,status,trackedDownloadState,trackedDownloadStatus,statusMessages[{title,messages[]}],errorMessage,sizeleft,size,timeleft,estimatedCompletionTime`.
  status ∈ queued,paused,downloading,completed,failed,warning,delay,downloadClientUnavailable,fallback,unknown.
  trackedDownloadState ∈ downloading,importBlocked,importPending,importing,imported,failedPending,failed,ignored.
- History events: grabbed, downloadFolderImported, downloadFailed, movieFolderImported, movieFileDeleted, movieFileRenamed, downloadIgnored. **No importFailed** — detect via queue trackedDownloadState importBlocked/failedPending/failed + statusMessages.
- Remove a download (owner-approved cancel/alternative ONLY): `DELETE /api/v3/queue/{queueId}?removeFromClient=true&blocklist=<bool>&skipRedownload=true` — `queueId` is the queue record `id` (not downloadId). `blocklist=true` for "find alternative" (so the *arr never re-grabs it), `false` for plain cancel. Always `skipRedownload=true`. Respect dry_run.
- File: `GET /api/v3/movie/{id}` → `hasFile, movieFile{path,relativePath}, statistics.movieFileCount`; `GET /api/v3/moviefile?movieId=`.
- Webhooks (Connect): no HMAC; Basic auth or custom headers. eventType Grab/Download/ManualInteractionRequired/Health… (phase 3).

## Sonarr (v4, API v3) — `X-Api-Key`
- Lookup `GET /api/v3/series/lookup?term=` (supports `tvdb:12345`); in library `GET /api/v3/series?tvdbId=`.
- Add `POST /api/v3/series`: `tvdbId,title,qualityProfileId,rootFolderPath,seasonFolder:true,monitored:false,seasons:[{seasonNumber,monitored:false}],addOptions:{monitor:"none",searchForMissingEpisodes:false,searchForCutoffUnmetEpisodes:false}` (+ `languageProfileId` on Sonarr v3 only).
- Interactive search `GET /api/v3/release?seriesId=&seasonNumber=` → extra fields `fullSeason,seasonNumber,episodeNumbers,mappedSeasonNumber`.
- Grab: same as Radarr (30-min cache).
- Queue `GET /api/v3/queue/details?seriesId=` (+`episodeId,seasonNumber`). History `GET /api/v3/history/series?seriesId=&seasonNumber=&eventType=grabbed`.
- Remove a download: same `DELETE /api/v3/queue/{id}?removeFromClient=true&blocklist=<bool>&skipRedownload=true` as Radarr.
- Season stats on `GET /api/v3/series/{id}`: `seasons[].statistics{episodeFileCount,episodeCount,totalEpisodeCount}` (episodeCount = monitored&aired or has file — with unmonitored seasons use `GET /api/v3/episode?seriesId=&seasonNumber=` and count aired episodes with `hasFile`).
- Files `GET /api/v3/episodefile?seriesId=`.

## Prowlarr (API v1) — health only
`GET /ping`, `/api/v1/system/status`, `/api/v1/health`, `/api/v1/indexerstatus`. **Do not grab via Prowlarr** (bypasses *arr import).

## qBittorrent WebUI API v2 — read-only use
- Auth: API key (5.2+) `Authorization: Bearer <key>`; or `POST /api/v2/auth/login` form username/password with `Referer` header = base URL; cookie name varies (`SID` / `QBT_SID_<port>`) — keep the cookie jar. Login 204/200 = ok (5.2 vs older), 401/“Fails.” = bad creds, 403 = banned.
- `GET /api/v2/app/version` (text). `GET /api/v2/torrents/info?hashes=h1|h2` (lower-case hashes) → `hash,name,progress(0-1),dlspeed,eta,state,num_seeds,num_leechs,amount_left,size,availability,last_activity`.
- States: downloading, metaDL, forcedMetaDL, stalledDL, queuedDL, checkingDL, forcedDL, stoppedDL (4.6: pausedDL), uploading, stalledUP, queuedUP, checkingUP, forcedUP, stoppedUP (pausedUP), error, missingFiles, allocating, checkingResumeData, moving, unknown.

## Jellyfin (10.10 – 12.4)
- Auth header **`Authorization: MediaBrowser Token="<apikey>"`** (12.x disables X-Emby-Token by default).
- Health: `GET /System/Info/Public` (no auth), `GET /System/Ping`.
- No provider-id filter. Find: `GET /Items?recursive=true&includeItemTypes=Movie|Series&searchTerm=<title>&fields=ProviderIds,Path&limit=50` → match `ProviderIds.Tmdb` / `ProviderIds.Tvdb` (string values, key case varies: compare case-insensitively).
- Episodes: `GET /Shows/{seriesId}/Episodes?season=N&isMissing=false&fields=Path` → `TotalRecordCount`, `Items[].Path`.
- Refresh after writing subtitles: `POST /Items/{itemId}/Refresh?metadataRefreshMode=Default` (verify in staging; optional).

## Bazarr — `X-API-KEY`, read-only by default
- `GET /api/system/status`; `GET /api/movies?radarrid[]=N` → `subtitles[]{code2,path,forced,hi}`, `missing_subtitles[]`; `GET /api/episodes?episodeid[]=N` (sonarr episode ids) or `?seriesid[]=`.
- Optional: `PATCH /api/movies?radarrid=N&action=scan-disk` (episodes: `/api/series?seriesid=&action=scan-disk`).
- **Bazarr cannot enforce SRT-only** (converts by default; original-format mode does not filter; its OpenSubtitles.com provider requests server-side conversion). Never trigger Bazarr downloads from Jellykeeperr.

## OpenSubtitles.com REST v1
- Base `https://api.opensubtitles.com/api/v1`; headers `Api-Key`, `User-Agent: Jellybot v0.1` (required), `Accept: application/json`.
- `POST /login {username,password}` → `token` (JWT) + `base_url` (use it for later calls). Login rate limit 1/s; cache the token (24h).
- `GET /subtitles?languages=en&tmdb_id=` (movies) or `parent_tmdb_id=&season_number=&episode_number=` (episodes), plus `machine_translated=exclude&ai_translated=exclude`; params lower-case & alphabetically sorted; follow redirects. Results `data[].attributes{language,release,hearing_impaired,from_trusted,files[{file_id,file_name}],download_count}`. No format field.
- `POST /download {file_id}` (Bearer JWT) — **never send `sub_format`** → `{link,file_name,remaining,reset_time_utc}`; link valid 3h. Each call consumes quota. 429 = rate limited (5 req/s free).
- UNVERIFIED: original format guaranteed without sub_format → validate by extension AND content.

## LM Studio
- `GET /api/v1/models` (optional `Authorization: Bearer`) → `models[]{key,…,loaded_instances[]}`; loaded ⇔ `loaded_instances` non-empty. The model key is the one set in `JELLYBOT_LMSTUDIO_MODEL_ID`.
- Fallback `GET /api/v0/models` → `data[]{id,state}` (`loaded`/`not-loaded`).
- Never call chat/completions or load endpoints from Jellykeeperr.

## Hermes v0.21.4 (host, gateway webhook platform on :8644)
- `GET /health` → `{"status":"ok","platform":"webhook"}` (verified live).
- `POST /webhooks/<name>`; generic signature: `X-Webhook-Timestamp: <unix s>` + `X-Webhook-Signature-V2: hex(HMAC_SHA256(secret, f"{ts}.{body}"))`, ±300 s window.
- Event type read from payload `event_type` → set it. Prompt template `{dot.path}` refs, `{__raw__}` = JSON (truncated 4000 chars).
- Subscription: `hermes webhook subscribe jellybot --prompt '<template>' --skills jellybot --deliver telegram --secret <secret>`; stored in `~/.hermes/webhook_subscriptions.json`.
- Skills: `~/.hermes/skills/<category>/<name>/SKILL.md` with frontmatter `name, description, version, author, license, platforms, required_environment_variables, metadata.hermes{tags,requires_toolsets}`; optional `scripts/`, `references/`. Skills call HTTP APIs via the built-in terminal tool running scripts; declared env vars are passed through.

## VPN check inputs

`GET /api/v2/sync/maindata?rid=0` on qBittorrent -> `server_state.connection_status` and `server_state.last_external_address_v4` (read-only; see docs/DASHBOARD.md). The home IP comes from `JELLYBOT_VPN_HOME_IP_URL` (default `https://api.ipify.org?format=json`).
