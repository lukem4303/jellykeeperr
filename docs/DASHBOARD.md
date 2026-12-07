# Owner dashboard — contract

Simple, stable, integrated: served by the existing Jellykeeperr process (Starlette) under `/ui`.
No build step, no external CDN, no new dependencies. Vanilla HTML/CSS/JS in
`src/jellybot/dashboard/static/`.

## Access & security

* Enabled when `JELLYBOT_DASHBOARD_TOKEN` is set (≥ 16 chars). Empty → `/ui` returns 404.
* Login: `POST /ui/api/login {"token": "..."}` → constant-time compare → session cookie
  `jb_session` (random 32-byte id, server-side store in memory, `HttpOnly; SameSite=Strict; Path=/ui`,
  expires after `JELLYBOT_DASHBOARD_SESSION_HOURS`, default 12). Response JSON `{"csrf": "<random>"}`.
* Every POST under `/ui/api/` (except login) requires header `X-Jellybot-CSRF` equal to the session's csrf.
* Failed logins throttled with `api.app.FailedAuthLimiter` (10 / 60 s → 429 for 60 s).
* Responses: `Cache-Control: no-store`; HTML/CSS/JS served with
  `Content-Security-Policy: default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; frame-ancestors 'none'`,
  `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`.
* The dashboard can **not** approve, grab, delete or change settings. Its only side effects are the
  explicit onboarding test actions below (send a Telegram code, send a Hermes test ping, submit one
  dry-run test request that still needs Telegram approval).
* Network: published on `${JELLYBOT_PUBLISH_ADDR:-127.0.0.1}:8095`. From another machine use an SSH
  tunnel (`ssh -L 8095:127.0.0.1:8095 user@docker-host`) or set `JELLYBOT_PUBLISH_ADDR` to the VM's LAN IP.

## HTTP API (JSON)

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/ui/` | none | `index.html` (the page decides login / onboarding / monitor) |
| GET | `/ui/static/{file}` | none | `app.js`, `app.css` (whitelisted names only) |
| POST | `/ui/api/login` | none | `{"token"}` → `{"csrf"}` + cookie |
| POST | `/ui/api/logout` | session | clears the session |
| GET | `/ui/api/session` | session | `{"authenticated": true, "csrf", "onboarding_complete", "dry_run", "version"}` (401 if no session) |
| GET | `/ui/api/onboarding` | session | `{"complete": bool, "current": step_id|null, "steps": [StepView]}` |
| POST | `/ui/api/onboarding/{id}/test` | session+csrf | run `StepSpec.test` → `StepView` |
| POST | `/ui/api/onboarding/{id}/start` | session+csrf | run `StepSpec.start` (interactive) → `StepView` |
| POST | `/ui/api/onboarding/{id}/skip` | session+csrf | optional steps only → `StepView` |
| POST | `/ui/api/onboarding/reset` | session+csrf | clear all step results (re-onboard) |
| GET | `/ui/api/dashboard` | session | `{"generated_at", "widgets": [Widget]}`; 409 `{"error":"onboarding incomplete"}` until complete |
| GET | `/metrics` | bearer `JELLYBOT_API_TOKEN` | Prometheus text format (for Grafana later); 404 if `JELLYBOT_METRICS_ENABLED=false` |

`StepView` = `{"id","title","description","instructions":[..],"required","status","start_label",
"result": StepResult|null}`; `status` ∈ locked | todo | waiting | passed | failed | skipped.

## Onboarding steps (sequential; a step unlocks when every earlier step is passed or skipped)

| # | id | Required | Test (read-only unless noted) | Interactive start |
|---|---|---|---|---|
| 1 | `core` | yes | DB read/write round-trip (kv), callback secret present, API token set, dry-run is ON, config sanity (owner ids non-zero, guild ids present when Discord enabled) | — |
| 2 | `telegram` | yes | Bot token valid (`getMe`), owner user/chat ids configured; **passed only after** the owner sent `/verify <code>` | Send a 6-digit code to the owner chat (expires 10 min, stored hashed in kv `onboarding:telegram:code`) |
| 3 | `ai` | no (optional) | LM Studio reachable, exact model present, loaded (or `require_model_loaded=false`), Hermes `/health` ok → availability not OFFLINE | — |
| 4 | `hermes` | no (optional) | Signed test ping to the Hermes webhook accepted (2xx and not `"status":"ignored"`) | Send ping (`event_type: jellybot.OWNER_CHAT`, text "Onboarding test: reply 'Jellykeeperr link OK' to the owner.") |
| 5 | `media` | yes | Radarr + Sonarr: health + quality profile + root folder resolve; qBittorrent version; Jellyfin public info; Prowlarr health (**required**); **VPN protection**: a live VPN check (see below) must pass | — |
| 6 | `discord` | optional | Bot connected, guild(s) in allowlist visible, commands synced; **passed after** an authorized `/jellystatus` interaction newer than the step start | Mark start time (kv `onboarding:discord:since`) |
| 7 | `subtitles` | optional | OpenSubtitles login ok + quota; media root mounted; mount mode; one Radarr movie path maps to an existing file (if any movie exists); Bazarr status if configured | — |
| 8 | `dryrun` | yes | A dry-run test request created by `start` (source=telegram, requester "Onboarding test", title from owner? → fixed public-domain title "Night of the Living Dead" 1968) reached `failed/dry_run` (would-grab), `failed/not_found`, or `awaiting_exception` — i.e. it went through the Telegram approval and the pipeline. Refuses if dry-run is OFF. | Create the test request (normal Telegram approval card) |
| 9 | `golive` | yes | Summary: all required steps passed; shows whether dry-run is still ON (informational). Passes when steps 1–8 are passed/skipped. Going live = owner edits `.env` + `stack.sh up` (not done by the UI). | — |

Results persist in kv `onboarding:<id>` (JSON of StepResult). `complete` = every required step passed and every
optional step passed or skipped.

## Monitoring dashboard (unlocked after onboarding)

Widgets come from providers registered in `dashboard/widgets.py` (`PROVIDERS: list[WidgetProvider]`).
Adding a panel = append one async provider. Initial widgets:

| id | kind | size | content |
|---|---|---|---|
| `availability` | stat | s | online / degraded / offline + since |
| `mode` | stat | s | DRY RUN / LIVE |
| `active_requests` | stat | s | count of non-terminal requests |
| `pending_approvals` | stat | s | count + oldest age |
| `vpn` | health | m | VPN protection, from the **last** on-demand check: last check (passed/failed, age, requesting request id), VPN tunnel (connected/disconnected, masked IP), Home IP not exposed, qBittorrent, Prowlarr. No network calls; before the first check: "Not checked yet, runs before each download" |
| `services` | health | m | LM Studio model, Hermes, Radarr, Sonarr, Prowlarr, qBittorrent, Jellyfin, Bazarr, OpenSubtitles (from HealthMonitor summary; no extra network calls) |
| `requests` | table | l | active requests: id, title, state label, progress %, ETA |
| `recent` | list | m | last 10 terminal requests (available / failed with error code / rejected / cancelled) |
| `events` | list | m | last 10 dispatcher events: code, request, delivery |
| `system` | table | m | uptime, process RSS (from /proc/self/status), cgroup memory limit (/sys/fs/cgroup/memory.max), DB size, outbox backlog, version |

The page polls `/ui/api/dashboard` every 10 s (pauses when the tab is hidden).

## Prometheus metrics (`/metrics`)

`jellybot_up 1`, `jellybot_availability{state}` (1 for current), `jellybot_requests{state}`,
`jellybot_pending_approvals`, `jellybot_service_up{service}`, `jellybot_events{delivery}`,
`jellybot_outbox_backlog`, `jellybot_process_resident_bytes`, `jellybot_dry_run`.
`jellybot_vpn_ok` (1 while the last VPN check passed) and `jellybot_vpn_last_check_timestamp_seconds`; both are
omitted until the first check has run.

## VPN protection (on demand)

Prowlarr and qBittorrent run in gluetun's network namespace. The check reads only qBittorrent's API
(`GET /api/v2/sync/maindata?rid=0` -> `server_state.connection_status` and `last_external_address_v4`) and compares
the tunnel IP with this host's own public IP (`JELLYBOT_VPN_HOME_IP_URL`, cached 10 min). It is ok only when
qBittorrent answers, the status is `connected`, the tunnel IP is known and it differs from the home IP.

* It never polls and does not affect availability. It runs **before every grab** (never cached), and in the
  onboarding media step. With `JELLYBOT_VPN_REQUIRED=true` a failing check blocks the grab (retry/backoff,
  one owner alert per cooldown); dry-run reports the result in its "would grab" alert and grabs nothing.
* Not configured (no `JELLYBOT_QBIT_URL`, or `JELLYBOT_VPN_CHECK_ENABLED=false`) means no check and no guard.
* Every IP shown is masked to its first two octets (`193.19.x.x`); the full home IP never leaves the process.
