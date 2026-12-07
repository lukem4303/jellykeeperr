# Jellykeeperr private API (v1) - reference for the jellybot skill

Base URL: `$JELLYBOT_API_URL` (e.g. `http://127.0.0.1:8095/api/v1`). All routes except `/healthz` need
`Authorization: Bearer $JELLYBOT_API_TOKEN`; a missing or wrong token gives `401`, and an empty server token
disables the API (`403`). Bodies are JSON objects of at most 64 KB (`413` otherwise). Errors are
`{"error": "...", ...}`; validation errors are `422` with `details[]`.

There is **no** endpoint that approves, rejects, grabs, deletes or changes settings. Approvals happen only
through Jellykeeperr's Telegram buttons, which only the owner can use.

| Method | Path | Script command | Notes |
|---|---|---|---|
| GET | `/healthz` | - | No auth. `{"status":"ok"}` (also served at `/healthz`). |
| GET | `/health` | `health` | `{availability, summary{components...}, dry_run}` |
| GET | `/requests` | `list` | Active requests: `request_id, media_type, title, year, season, state, status, progress, updated_at` |
| GET | `/requests/{id}` | `status` | Adds requested title, source, requester name, ids, eta, sanitized error, retries, subtitle status, release title |
| GET | `/requests/{id}/diagnostics` | `diagnostics` | `state, error{code,message}, progress, eta_seconds, retries, release{title,release_ref,tracked}, subtitle_status, recent_audit[], recent_events[]` (+ `live` when the pipeline provides it) |
| GET | `/requests/{id}/releases` | `releases` | Last 10 exception/alternative proposals: `proposal_id, kind, status, proposed_by, releases[{release_ref, title, size_bytes, seeders, resolution, codec, source, violations...}]`. Raw guids are never returned. |
| GET | `/requests/{id}/subtitles` | `subtitles` | `{request_id, state, subtitle_status}` (`ok`, `missing`, `partial`, `skipped` or null) |
| POST | `/requests` | `submit` | Body `{idempotency_key, media_type: movie\|tv, title, year?, season?}`. Same validation as Discord; blocked while Jellykeeperr is offline (`503`); duplicates `409`; at most `JELLYBOT_USER_ACTIVE_REQUEST_LIMIT` active Hermes requests and 10 submissions per rolling hour (`429`). A replayed `idempotency_key` returns `200` with the existing request. Always `awaiting_approval`. `201` on success. |
| POST | `/requests/{id}/proposals` | `propose` | Body `{kind, body}`. Creates a pending owner approval and returns `{proposal_id, status: "pending_owner_approval"}`. |
| POST | `/events/{event_id}/response` | `respond` | Body = HermesResponse (below). `409` if already answered. |
| POST | `/seerr/webhook` | - | Phase 3; `501` unless Seerr integration is enabled. Not for Hermes. |

## Proposals

| kind | allowed when the request is | body |
|---|---|---|
| `exception` | `awaiting_exception` | `{"release_ref": "<16 hex from releases>", "reason": "..."}` (or the exact `guid`, which the API never reveals) |
| `retry` | `failed` | `{"reason": "..."}` |
| `alternative` | `awaiting_exception`, `queued`, `stalled`, `failed` | `{"reason": "..."}` |
| `cancel` | any cancellable state (before import) | `{"reason": "..."}` |

Exception proposals must reference a release from a proposal Jellykeeperr itself created for that request;
anything else is rejected (`422`). A Hermes exception proposal is an extra option: it never replaces the
system's pending near misses. Wrong state gives `409`. At most 5 Hermes proposals per request per hour
(`429`). A new proposal replaces a pending one of the same kind.

## HermesResponse

```json
{
  "event_id": "E1a2b3c4d5e6f",
  "request_id": "R42",
  "summary": "<= 1000 chars",
  "diagnosis": "<= 2000 chars",
  "confidence": "low | medium | high",
  "suggested_action": "<one of the event's permitted actions, or none>",
  "owner_question": "<= 500 chars, or null",
  "proposal_id": "<id returned by propose, or null>"
}
```

Unknown fields are rejected. `request_id` must equal the event's request (null for events without a
request). `proposal_id` must be a Hermes proposal for the same request. `owner_question`, when present, is
forwarded to the owner by Jellykeeperr's Telegram bot prefixed with "Hermes:".

Permitted actions per event:

| Event | suggested_action |
|---|---|
| MEDIA_AMBIGUOUS | choose_identity, reject |
| NO_QUALIFYING_RELEASE | approve_exception, find_alternative, wait, reject |
| DOWNLOAD_STALLED | wait, find_alternative, cancel |
| IMPORT_FAILED | retry, cancel |
| SUBTITLE_NOT_FOUND | retry_subtitles, ignore |
| SERVICE_UNREACHABLE | wait |
