<div align="center">

# 🎬 Jellykeeperr

**A self-hosted media request gatekeeper for Jellyfin.**
Requests come in on Discord. You approve the exact torrent on Telegram. Nothing downloads without you.

![Python](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)
![Docker](https://img.shields.io/badge/docker-ready-2496ED?logo=docker&logoColor=white)
![Discord](https://img.shields.io/badge/requests-Discord-5865F2?logo=discord&logoColor=white)
![Telegram](https://img.shields.io/badge/approvals-Telegram-26A5E4?logo=telegram&logoColor=white)
![CI](https://github.com/lukem4303/jellykeeperr/actions/workflows/ci.yml/badge.svg)
![Version](https://img.shields.io/badge/version-0.3.0-informational)

[Features](#-features) ·
[How it works](#-how-it-works) ·
[Quick start](#-quick-start) ·
[Usage](#-usage) ·
[Configuration](#%EF%B8%8F-configuration) ·
[vs. Seerr](#-jellykeeperr-vs-jellyseerr--seerr) ·
[Troubleshooting](#-troubleshooting) ·
[License](#-license)

</div>

> [!NOTE]
> Jellykeeperr automates requests between tools you already run (Prowlarr, Radarr, Sonarr, qBittorrent, Jellyfin). It does not host, index or provide any content. Examples in this project use public-domain works. You are responsible for complying with the laws that apply to you.

---

## ✨ Features

- **Chat-native requests**: `/jellyadd` in Discord for movies, whole seasons, or a single episode (`s01e05`).
- **Release-level approval**: you approve *one exact torrent*, after seeing its full name, size, seeds, leechers, peers and indexer.
- **Your rules, enforced**:
  - 1080p (720p fallback for TV only), HEVC or H.264;
  - size caps of 5 / 25 / 4 GiB for movies, season packs and episodes;
  - at least 20 seeds;
  - no CAM, no foreign-language releases;
  - the movie with the most seeds wins.
- **VPN-aware**: verifies qBittorrent's tunnel at intake, on the approval card and right before the grab. No VPN, no download.
- **No surprise downloads**: titles are added to Radarr/Sonarr **unmonitored**, so the *arrs never grab or upgrade anything on their own.
- **Live progress**: a progress bar in the Discord status message, then the requester is **@mentioned** once the title is actually playable in Jellyfin.
- **Self-healing**:
  - detects dead indexers and re-tests them;
  - catches stalled downloads and import failures;
  - tracks hybrid v1/v2 torrents.
- **Clean library**:
  - skips titles Jellyfin already has;
  - season packs replace partial seasons with no leftover duplicates;
  - optional English `.srt` subtitles.
- **AI-assisted, never AI-controlled**: the [Hermes](hermes_skill/README.md) agent explains problems in plain language, but it can't approve or download anything.
- **Owner dashboard**: a guided onboarding wizard with live tests, then a monitoring view and Prometheus `/metrics`.

## 🔄 How it works

```mermaid
flowchart LR
    U([Discord user]) -->|/jellyadd| I{Intake checks<br/>VPN · indexers · title/year}
    I -->|refused| U
    I --> R[Resolve title<br/>skip if in Jellyfin]
    R --> S[Search Prowlarr<br/>apply release policy]
    S --> C[[Telegram card<br/>exact torrent + VPN]]
    C -->|Approve| G[Grab via Radarr/Sonarr<br/>exact release only]
    C -->|Find another| S
    G --> D[Download<br/>qBittorrent via VPN]
    D --> V[Import + verify<br/>in Jellyfin]
    V -->|@mention| U
```

<details>
<summary><b>Step-by-step details</b></summary>

1. **Intake.** Title and year are always required; TV also needs a season (`s01`), and optionally an episode (`s01e05`). The request is refused, with a clear message, when:
   - the VPN tunnel is down, or its exit IP matches the home IP;
   - every Radarr/Sonarr indexer is disabled. Jellykeeperr first runs *Test All* itself, at most every 15 minutes, before refusing.
2. **Resolve.** The title is matched to TMDB/TVDB via the *arr lookup; you're asked to choose when it's ambiguous. The request stops if Jellyfin already has the movie, the episode, or every aired episode of the season.
3. **Search (read-only).** Prowlarr is queried (`Title Year`, `Title S01`, `Title S01E05`), and only indexers the target *arr can use right now are kept.
   - Hard rules exclude a release outright.
   - A release that misses only a soft rule becomes an **exception card** instead.
4. **Approve.** The Telegram card shows:
   - the torrent details and a live VPN line (exit IP and region);
   - for season packs, which episodes Jellyfin already has.

   Callbacks are HMAC-signed, single-use and re-verified when you tap.
5. **Grab.** The VPN is re-checked, then the title is added **unmonitored**. The *arr's own search must return the exact approved release, matched by guid or by title and size, and only that release is grabbed.
6. **Download.** Progress is polled every 30 s. The Discord bar updates every 30 s for the first 5 min, every minute until 15 min, then every 5 min. State changes show immediately.
7. **Import and verify.** The request is done when the *arr has the file(s) **and** Jellyfin lists them. When a season pack replaces existing episodes, they are force-imported so no duplicates remain.
8. **Subtitles** (optional). English `.srt` via OpenSubtitles. A missing subtitle never blocks availability.
9. **Notify.** The requester sees: *"🎬 Title has been imported and is ready to watch on Jellyfin!"*

Full spec: [`docs/REQUEST_FLOW.md`](docs/REQUEST_FLOW.md)

</details>

## 🚀 Quick start

**Requirements:**
- a Linux host with systemd and Docker (with the compose plugin) enabled at boot;
- Radarr, Sonarr, Prowlarr (synced to both), qBittorrent behind a VPN, and Jellyfin;
- a Discord bot and a Telegram bot.

*Optional:* [Hermes](hermes_skill/README.md) with an LM Studio model, for plain-language problem explanations. Without it (or while it's down), problems arrive as plain Telegram alerts and requests keep working.

```bash
git clone https://github.com/lukem4303/jellykeeperr.git && cd jellykeeperr
scripts/stack.sh install          # copy to ~/stacks/jellybot, create .env (chmod 600) from .env.example
$EDITOR ~/stacks/jellybot/.env    # tokens, URLs, API keys; start with JELLYBOT_DRY_RUN=true
scripts/stack.sh up               # preflight → build → start
scripts/stack.sh status           # health + memory
```

Then open the dashboard at `http://<publish-addr>:8095/ui/` and follow the onboarding wizard.

> [!TIP]
> Start in **dry-run** mode. Everything runs against your real services read-only, and approving a card just replies *"DRY RUN: would grab …"*. Set `JELLYBOT_DRY_RUN=false` once you're happy with its picks.

> [!NOTE]
> The container autostarts on boot (`restart: unless-stopped`). It is hardened:
> - capped at 256 MiB RAM and 0.5 CPU;
> - non-root (UID 1000), read-only root filesystem, no capabilities.
>
> `scripts/stack.sh down` removes it; the database volume is kept. So that Hermes also starts at boot without a login, run `sudo loginctl enable-linger $USER`.

## 💬 Usage

### Discord (requesters)

| Command | Description |
|---|---|
| `/jellyadd title year type [season] [episode]` | Request a movie, a season, or one episode |
| `/jellystatus` | Check whether Jellykeeperr is online |
| `/jellyrequests` | Your recent requests and their status |
| `/jellyreport` | Report a problem with a title |
| `/help` | Usage help |

```text
/jellyadd title:Nosferatu year:1922 type:movie
/jellyadd title:Flash Gordon year:1954 type:tv season:s01
/jellyadd title:Flash Gordon year:1954 type:tv season:s01 episode:5
```

### Telegram (owner only)

| Command | Description |
|---|---|
| **Approve · Reject · Find another** | Buttons on every approval card |
| `/pending` · `/active` | Requests awaiting you · in progress |
| `/status R12` · `/cancel R12` · `/retry R12` · `/alt R12` | Manage one request |
| `/health` · `/errors` | Service health · recent errors |
| `/say` · `/say 3 <text>` · `/say R12 <text>` | List Discord channels · post as the bot · reply under a request (never pings) |

Free text goes to Hermes when it's online.

### Dashboard

Sign in at `/ui/` with `JELLYBOT_DASHBOARD_TOKEN`. A 9-step onboarding wizard tests each integration live:

> core → Telegram → AI model *(optional)* → Hermes *(optional)* → media services → Discord *(optional)* → subtitles *(optional)* → dry-run request → go-live

The monitoring dashboard unlocks once every step has passed. Prometheus: `GET /metrics` with `Authorization: Bearer $JELLYBOT_API_TOKEN`. See [`docs/DASHBOARD.md`](docs/DASHBOARD.md).

## ⚙️ Configuration

All settings live in `~/stacks/jellybot/.env`, with the `JELLYBOT_` prefix. (The internal name `jellybot` is used for the install folder, settings prefix, Python package and container.) See [`.env.example`](.env.example) for the full list.

| Setting | Purpose | Default |
|---|---|---|
| `DRY_RUN` | Approvals simulate the grab instead of downloading | `true` |
| `POLICY_MOVIE_MAX_BYTES` | Max movie size | 5 GiB |
| `POLICY_TV_MAX_SEASON_BYTES` | Max season pack size | 25 GiB |
| `POLICY_TV_MAX_EPISODE_BYTES` | Max single-episode size | 4 GiB |
| `POLICY_MIN_SEEDERS` | Minimum seeds | `20` |
| `POLICY_BLOCKED_LANGUAGE_TAGS` | Release-name tags treated as foreign-language | `subfrench,vostfr,…` |
| `VPN_REQUIRED` | Refuse intake and grabs when the VPN check fails | `true` |
| `DISCORD_PING_ON_AVAILABLE` | @mention the requester when ready | `true` |
| `DISCORD_DM_ON_AVAILABLE` | Also DM the requester | `false` |
| `DISCORD_GUILD_IDS` / `CHANNEL_IDS` / `ROLE_IDS` | Who may request | — |
| `PUBLISH_ADDR` | Address the API/dashboard binds to | `127.0.0.1` |
| `MEDIA_HOST_PATH` | Host path of your media library (mounted read-only at `/media`) | — |
| `UID` / `GID` | User/group the container runs as; match your media files' owner for subtitle writes | `1000` / `100` |
| `AI_PROVIDER` / `AI_URL` / `AI_MODEL` / `AI_API_KEY` | Optional AI model check: `lmstudio`, `openai` (any OpenAI-compatible API), `anthropic` or `ollama`; blank = disabled (the older `LMSTUDIO_*` settings still work) | — |
| `HERMES_*` | Optional Hermes agent for plain-language problem reports; blank = disabled | — |
| `AI_ALERTS` | Telegram alert when the AI model goes down or comes back | `false` |
| `OUTAGE_GRACE_S` | How long a service must be down before you're alerted; everything down at that point is one alert | `180` |
| `AI_REQUIRED_FOR_REQUESTS` | Refuse new requests while the AI layer is offline | `false` |

> [!IMPORTANT]
> Keep every title in Radarr/Sonarr **unmonitored**. Otherwise their RSS sync can grab releases that bypass your approval.

## 🆚 Jellykeeperr vs. Jellyseerr / Seerr

Seerr decides **which titles** get added: you approve *"Nosferatu (1922)"* and Radarr/Sonarr pick a release on their own.
Jellykeeperr decides **which exact torrent** gets downloaded: you approve `Nosferatu.1922.1080p.BluRay.x265-GRP` after seeing its seeds, size and VPN status.

| | Seerr | Jellykeeperr |
|---|---|---|
| **Request from** | Web app (Jellyfin login) | Discord slash commands |
| **Owner approves** | The title | The exact torrent |
| **Release choice** | *arr quality profile, automatic | Prowlarr search under your policy, most seeds |
| **Auto-downloads** | Titles monitored; *arr grabs and upgrades | Titles unmonitored; only approved grabs |
| **VPN** | Not aware | Verified before every grab |
| **Granularity** | Movies, seasons | Movies, seasons, single episodes |
| **Owner console** | Web admin | Telegram buttons and commands |
| **Failures** | Mostly silent | Alerts + self-heal + AI explanation |
| **Progress** | Web UI | Live Discord bar + @mention when ready |
| **Library hygiene** | — | Duplicate checks, season-pack replacement |

**Where Seerr is better:**
- poster-based browsing and discovery;
- Jellyfin user accounts with per-user permissions and quotas;
- years of maturity: many notification channels, issue tracking, 4K instances.

The two can run side by side: Seerr for discovery, Jellykeeperr as the gate on what actually downloads.

## 🧑‍💻 Development

```bash
uv venv .venv && uv pip install --python .venv/bin/python -e '.[dev]'
.venv/bin/pytest            # every external API is mocked; no real network
.venv/bin/ruff check src tests
.venv/bin/python scripts/dashboard_preview.py --port 8099   # dashboard UI without any services
```

<details>
<summary><b>Project layout</b></summary>

```text
src/jellybot/
├── core.py, state_machine.py, policy.py, db.py, ...   # contracts, request lifecycle, release policy
├── services/    radarr · sonarr · prowlarr · qbittorrent · jellyfin · bazarr · opensubtitles
├── workers/     health · pipeline · monitor · subtitles · notifier · dispatcher
├── bots/        discord_bot · telegram_bot · render
├── dispatcher/  Hermes events, prompt templates, response schema
├── dashboard/   onboarding wizard, widgets, metrics, static UI
└── api/         private API used by the Hermes skill
hermes_skill/    installable Hermes skill
scripts/         stack.sh (install/up/down/update/status/logs), deploy_remote.sh (optional), tooling
docs/            design, request flow, API reference, security review
```

</details>

**Docs:**
- [Request flow](docs/REQUEST_FLOW.md)
- [Verified APIs](docs/API_REFERENCE.md)
- [Dashboard](docs/DASHBOARD.md)
- [Running it on another host](docs/REMOTE_HOST.md): optional; `scripts/deploy_remote.sh user@host` copies your checkout to another machine and rebuilds only the Jellykeeperr container there (for example inside an existing *arr compose stack)

## 🩺 Troubleshooting

<details>
<summary><b>Common issues and fixes</b></summary>

| Symptom | Fix |
|---|---|
| **Discord shows Jellykeeperr offline** | Only happens with `JELLYBOT_AI_REQUIRED_FOR_REQUESTS=true` (by default requests work without the AI). Run `/health` in Telegram: usually the LM Studio model isn't loaded or the Hermes gateway is down. `JELLYBOT_REQUIRE_MODEL_LOADED=false` accepts a downloaded but unloaded model. |
| **Hermes doesn't reply on Telegram** | Restart the Hermes gateway (e.g. `systemctl --user restart hermes-gateway` for a systemd user install). Jellykeeperr's own bot is unaffected. |
| **No approval cards arrive** | Check that the owner user and chat IDs match, and that you pressed *Start* on the bot. |
| **"Searching is temporarily unavailable"** | Every *arr indexer is disabled. Check Prowlarr → Indexers, then *arr → Settings → Indexers → **Test All**. |
| **"Approved torrent is no longer available" loop** | The *arr can't see that release, usually because its indexers are down. Fix them, then tap **Find another**. |
| **Request refused for VPN** | qBittorrent reports disconnected, or its exit IP equals the home IP. Check the VPN container. |
| **Stuck at "Queued" while qBittorrent shows progress** | A download-id mismatch. Run `scripts/stack.sh logs` and look for that request ID. |
| **Downloads you didn't request** | A title is monitored in Radarr/Sonarr. Unmonitor it. |
| **"Release expired"** | The *arr release cache lasts 30 min. Jellykeeperr re-searches and re-proposes automatically. |
| **No subtitles** | Set `JELLYBOT_OPENSUBTITLES_*` and `JELLYBOT_MEDIA_MOUNT_MODE=rw`. Never blocks availability. |
| **Changed `.env` but nothing changed** (e.g. a new Discord server has no commands) | Run `scripts/stack.sh up`. It recreates the container so the new `.env` is loaded; `docker restart` keeps the old settings. |
| **Container keeps restarting** | `scripts/stack.sh logs`; `docker inspect jellybot --format '{{.State.OOMKilled}}'`. |

</details>

## 📄 License

[MIT](LICENSE). Provided as-is, without warranty.
