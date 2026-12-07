# Changelog

All notable changes to Jellykeeperr. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and the project uses [Semantic Versioning](https://semver.org/).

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
