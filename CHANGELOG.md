# Changelog

All notable changes to Jellykeeperr. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and the project uses [Semantic Versioning](https://semver.org/).

## [0.3.0] - 2026-12-29

Fewer, clearer Telegram messages, and more visibility into why a search found nothing.

### Added
- **Any popular AI provider for the optional AI layer.** `JELLYBOT_AI_PROVIDER` = `lmstudio`, `openai` (any
  OpenAI-compatible API: OpenAI, OpenRouter, Groq, vLLM, LocalAI, llama.cpp), `anthropic` or `ollama`, with
  `JELLYBOT_AI_URL`, `JELLYBOT_AI_MODEL` and `JELLYBOT_AI_API_KEY`. Jellykeeperr only checks that the model is
  available (Anthropic: Models API; OpenAI-compatible: `/v1/models`; Ollama: `/api/tags` and `/api/ps`); it never
  runs inference. The older `JELLYBOT_LMSTUDIO_*` settings keep working when `AI_PROVIDER` is blank.
- **Indexer list on Telegram cards and "no release found" alerts:** how many of the Radarr/Sonarr indexers are
  working, which are down, how many results each one returned, and which results could not be used (indexer down
  or not configured in Radarr/Sonarr).
- **`JELLYBOT_OUTAGE_GRACE_S`** (default 180) and **`JELLYBOT_AI_ALERTS`** (default `false`).
- **`scripts/deploy_remote.sh`** (optional): copy a checkout to another host over SSH and rebuild only the
  Jellykeeperr container there, e.g. inside an existing *arr compose stack through `include:`. See
  [docs/REMOTE_HOST.md](docs/REMOTE_HOST.md). Normal installs still use `scripts/stack.sh`.

### Changed
- **"Already in Jellyfin" is a clear answer, not a failure.** The Discord status shows a green
  "✅ Already in Jellyfin" with "nothing was downloaded, you can watch it now" (or "Season N is already in
  Jellyfin") instead of a red "Failed".
- **Service outages are reported once, together.** A service must stay unreachable for the grace period before
  you are told, and everything down at that moment is one alert, so restarting the *arr stack sends one message
  instead of one per service.
- **AI model up/down alerts are off by default.** Requests do not depend on the AI layer (0.2.0), so the model
  going offline no longer sends Telegram messages. They come back with `JELLYBOT_AI_ALERTS=true` or
  `JELLYBOT_AI_REQUIRED_FOR_REQUESTS=true`.

### Fixed
- **Discord status for requests that finish instantly.** A request that was already in Jellyfin (or not found)
  resolves before its Discord status message is posted; the message showed the submit-time state and was never
  updated. It is now posted with the current state and re-checked right after posting.
- **A slow import no longer sends an alert every 30 minutes.** "Imported but not in Jellyfin yet" and other
  import problems now alert once per request, then send one reminder after 24 hours. Previously a season pack
  that took several hours to appear in Jellyfin produced over a dozen identical alerts.

## [0.2.0] - 2026-12-07

### Added
- **`/say` (Telegram, owner only)**: post a message as the bot in Discord.
  `/say` lists the channels the bot can post in; `/say <number|#channel|channel id> <text>` posts there, and
  `/say R42 <text>` replies under that request's status message. Line breaks are kept, nobody is ever pinged
  (`@everyone`, roles and users are shown as text), only the configured guilds are reachable, and every post is
  written to the audit log.
- **`JELLYBOT_AI_REQUIRED_FOR_REQUESTS`** (default `false`): choose whether new requests need the AI layer.

### Changed
- **Requests no longer need Hermes or LM Studio.** Every decision is already a deterministic Telegram card, so
  requests are accepted while the AI layer is down; problems then arrive as plain Telegram alerts, and Hermes
  takes them over again when it is back. Set `JELLYBOT_AI_REQUIRED_FOR_REQUESTS=true` for the previous
  behaviour (refuse new requests while the AI layer is offline).
- **`/alt` works while a release is downloading.** The current torrent is removed from the download client,
  blocklisted in Radarr/Sonarr, and a new card follows. A download that has finished and is importing cannot be
  swapped.
- The startup Telegram connection now runs in the background with exponential backoff: a Telegram outage at
  boot no longer stops Discord, the workers or the API from starting.
- Discord slash commands are synced per guild with a log line for each; one guild's failure no longer affects
  the others.

### Fixed
- **Releases were silently dropped when an indexer reported the IMDb id as a number.** Indexers report the same
  title as `tt0013442`, `0013442` or `13442`; the identity check compared them as text, treated the release as a
  different title and never offered it. IMDb ids are now compared numerically.
- Troubleshooting: `docker restart` does not reload `.env`; the README now points to `scripts/stack.sh up`.

## [0.1.0] - 2026-12-07

Initial public release.
