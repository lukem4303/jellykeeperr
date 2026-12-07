# Jellykeeperr <-> Hermes setup (owner steps)

Two things connect Jellykeeperr and Hermes (v0.21.4):

1. The **`jellybot` skill**, which lets Hermes read Jellykeeperr's state and create proposals through
   Jellykeeperr's private API (`scripts/jellybot.py`). It cannot approve anything.
2. A **webhook subscription** named `jellybot`, the route Jellykeeperr POSTs its events to
   (`/webhooks/jellybot`, HMAC-signed).

Nothing else in Hermes' configuration changes.

## 0. Boot note

The Hermes gateway runs as a systemd **user** service. Without lingering it stops when you log out and does
not start at boot, so Jellykeeperr's diagnostics would silently fall back to deterministic alerts. Enable it once:

```bash
sudo loginctl enable-linger $USER
```

## 1. Install the skill

```bash
mkdir -p ~/.hermes/skills/media
cp -r hermes_skill/jellybot ~/.hermes/skills/media/jellybot
chmod 0755 ~/.hermes/skills/media/jellybot/scripts/jellybot.py
```

Hermes treats `~/.hermes/skills/` as read-write, so its curator can edit local skills. Keep this folder in
git, or re-copy it after updates, if you want to be able to spot changes.

## 2. Give the skill its two environment variables

The skill declares `JELLYBOT_API_URL` and `JELLYBOT_API_TOKEN` in `required_environment_variables`. Hermes
loads skill secrets from `~/.hermes/.env` and passes declared variables through to the terminal tool when
the skill is loaded. Add the two lines with an editor (do not paste the token into a chat with the agent):

```bash
# ~/.hermes/.env
JELLYBOT_API_URL=http://127.0.0.1:8095/api/v1
JELLYBOT_API_TOKEN=<same value as JELLYBOT_API_TOKEN in Jellykeeperr's .env>
```

Use the host port that Jellykeeperr's compose file publishes for its API (default `8095`, bound to the host
only). Then restart the Hermes gateway (systemd user service) so it re-reads `.env`.

## 3. Create the webhook subscription

Generate a secret and give the **same** value to both sides:

```bash
SECRET=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
echo "JELLYBOT_HERMES_WEBHOOK_SECRET=$SECRET" >> /path/to/jellybot/.env

hermes webhook subscribe jellybot \
  --prompt '{prompt}' \
  --skills jellybot \
  --deliver telegram \
  --secret "$SECRET" \
  --events jellybot.MEDIA_AMBIGUOUS,jellybot.NO_QUALIFYING_RELEASE,jellybot.DOWNLOAD_STALLED,jellybot.IMPORT_FAILED,jellybot.SUBTITLE_NOT_FOUND,jellybot.SERVICE_UNREACHABLE,jellybot.OWNER_CHAT \
  --description "Jellykeeperr event diagnostics (reasoning only; approvals stay in Jellykeeperr's Telegram bot)"
```

* `--prompt '{prompt}'`: Hermes renders the route template by replacing `{dot.path}` references with
  values from the JSON body. Jellykeeperr's body is
  `{"event_type": "jellybot.<CODE>", "event_id", "request_id", "template_version", "prompt", "data"}`,
  so `{prompt}` becomes Jellykeeperr's complete, versioned prompt. Hermes inserts string values verbatim, with
  no truncation. That prompt contains the instructions, the event payload inside a delimited UNTRUSTED_DATA
  block, and the response protocol. `data` carries the same payload for logging. Do not use `{__raw__}`,
  which Hermes truncates to 4000 characters.
* `--skills jellybot` loads this skill in front of the prompt.
* `--deliver telegram` sends Hermes' reply to your Hermes Telegram home channel. Add
  `--deliver-chat-id <your numeric Telegram id>` if Hermes has no Telegram home channel. This is Hermes' own
  bot, separate from Jellykeeperr's approval bot.
* `--events ...` makes Hermes ignore anything on this route that is not a Jellykeeperr event type (Hermes
  reads the type from the body's `event_type`). The single `jellybot` subscription handles both the six event
  types and `jellybot.OWNER_CHAT`, which is the owner's free-text message relayed from Jellykeeperr's Telegram bot.
  Hermes answers both through **its own** Telegram bot (the `--deliver` target), never through Jellykeeperr's bot.
* Subscriptions are hot-reloaded by the running gateway; no restart is needed for this step.

Signature: Jellykeeperr sends `X-Webhook-Timestamp: <unix seconds>` and
`X-Webhook-Signature-V2: hex(HMAC-SHA256(secret, "<timestamp>.<raw body>"))`. This is the generic V2 scheme
in Hermes' `gateway/platforms/webhook.py`, with a ±300 s replay window, so keep both clocks NTP-synced.
`X-Request-ID: <event_id>` lets Hermes drop duplicate deliveries for an hour.

If Jellykeeperr runs in Docker, its `JELLYBOT_HERMES_WEBHOOK_URL` defaults to
`http://host.docker.internal:8644/webhooks/jellybot` and `JELLYBOT_HERMES_HEALTH_URL` to
`http://host.docker.internal:8644/health`.

## 4. Check it

```bash
hermes webhook list                       # shows the jellybot route
python3 ~/.hermes/skills/media/jellybot/scripts/jellybot.py health   # with the two env vars exported
```

Jellykeeperr's `/health` (and the skill's `health` command) reports `components.hermes.ok: true` once the gateway
answers.
The AI layer counts as online when Hermes is healthy **and** your `JELLYBOT_LMSTUDIO_MODEL_ID` model is loaded in
LM Studio (`JELLYBOT_REQUIRE_MODEL_LOADED=false` accepts a downloaded model). While it is offline, requests keep
working and problems arrive as plain Telegram alerts, unless you set `JELLYBOT_AI_REQUIRED_FOR_REQUESTS=true`.

## What Hermes can and cannot do

| Can | Cannot |
|---|---|
| Read health, requests, diagnostics, release proposals, subtitle status | Approve or reject anything |
| Submit a request (always waits for your approval) | Grab, delete or cancel directly |
| Propose an exception (only for releases Jellykeeperr listed), retry, alternative or cancel | Invent releases |
| Answer events and forward one question to you | Change settings or read credentials |
