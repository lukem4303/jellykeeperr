# Running Jellykeeperr inside an *arr compose stack on another host

Moves the Jellykeeperr stack from `<old-host>` (standalone compose project `jellybot`) to `<arr-host>`, which runs the servarr stack. On the new host Jellykeeperr is an `include` of the servarr compose project, so `docker compose up/down` in the servarr folder manages it too. Hermes stays on `<old-host>`.

Placeholders: `<old-host>` = current host (Jellykeeperr and Hermes). `<arr-host>` = new host (servarr stack); `<arr-host-ip>` = its LAN address. `<user>` = the SSH login on each host. `~/docker/servarr/jellybot` = the source folder on the new host.

> [!IMPORTANT]
> Only one instance may run at a time. Two would both poll Discord and Telegram and could double-grab. Stop the old one before the new one starts.

## Overview

- Downtime runs from stopping the old container until the new one is healthy and verified: minutes.
- The data volume changes name with the project: `jellybot_jellybot-data` (old) becomes `servarr_jellybot-data` (new). Compose ignores the included file's top-level `name: jellybot` and uses the parent project `servarr`. Tested with Compose 5.7; confirm on the new host with `docker volume ls` after step 3b.
- The old volume is never modified, so rolling back is possible until you remove it.

## Prerequisites

- **New host:** Docker with Compose 2.20+ (include support), enabled at boot. The servarr stack lives in `~/docker/servarr/` with its own `compose.yaml`.
- **Media:** the library path (`JELLYBOT_MEDIA_HOST_PATH`) is mounted on `<arr-host>` at the same location.
- **Services:** Radarr, Sonarr, Prowlarr, qBittorrent (behind the VPN), Jellyfin, Bazarr, LM Studio are reachable from `<arr-host>` at the URLs already in `.env`. Those URLs stay unchanged.
- **Network:** `<arr-host>` must reach `<old-host>:8644` (Hermes webhook and health). The Hermes webhook must listen on an address other than loopback. `<old-host>` must reach `<arr-host-ip>:8095` (Hermes skill API). Firewall both ports to each other only.
- **Settings:** keep every `JELLYBOT_*` value in `jellybot/.env` only. If the servarr folder also has a `.env` with the same key, that copy wins for `${...}` interpolation in `compose.yaml` (tested). Use `.env` mode 600.
- **Window:** agree a short maintenance window. Jellykeeperr is down from step 2 until verification passes.

## Settings that change

Copy the old `.env` to the new host, then change these values. Everything else stays the same, including the Discord and Telegram tokens, `JELLYBOT_API_TOKEN`, the webhook secret, and the service URLs.

| Setting | Old | New | Why |
|---|---|---|---|
| `JELLYBOT_GID` | `100` | `1000` | Container runs as `JELLYBOT_UID:JELLYBOT_GID`; match the group that owns the media files on `<arr-host>`. |
| `JELLYBOT_PUBLISH_ADDR` | `<old-host-ip>` | `<arr-host-ip>` | API and `/ui` are published on the new host's LAN address. Keep `127.0.0.1` for loopback only. |
| `JELLYBOT_HERMES_WEBHOOK_URL` | `http://host.docker.internal:8644/webhooks/jellybot` | `http://<old-host>:8644/webhooks/jellybot` | Hermes is on another host now. |
| `JELLYBOT_HERMES_HEALTH_URL` | `http://host.docker.internal:8644/health` | `http://<old-host>:8644/health` | Same. |
| `JELLYBOT_MEDIA_HOST_PATH` | media path | unchanged | Same NAS path, mounted on the new host. |
| Hermes skill `JELLYBOT_API_URL` (in `~/.hermes/.env` on `<old-host>`) | `http://127.0.0.1:8095/api/v1` | `http://<arr-host-ip>:8095` | The skill appends `/api/v1` itself. Restart the Hermes gateway after editing. |

## Cutover

**1. Prepare the new host (old instance still running; nothing starts).**

```bash
# a. Source: tracked files only, the same tar-over-ssh that scripts/deploy_remote.sh uses
#    (run from a checkout of this repo)
git ls-files -z | tar --null -T - -cf - \
  | ssh <user>@<arr-host> 'mkdir -p ~/docker/servarr/jellybot && tar -C ~/docker/servarr/jellybot -xf -'

# b. Settings: copy the old .env, then apply the table above
ssh <user>@<old-host> 'cat ~/stacks/jellybot/.env' \
  | ssh <user>@<arr-host> 'umask 077; cat > ~/docker/servarr/jellybot/.env'
ssh <user>@<arr-host> 'nano ~/docker/servarr/jellybot/.env'   # or any editor

# c. Build only (creates no container)
ssh <user>@<arr-host> 'cd ~/docker/servarr/jellybot && docker compose build jellybot'
```

**2. Stop the old instance** (keeps the container and its volume, so rollback is one `docker start`):

```bash
ssh <user>@<old-host> 'docker stop jellybot && docker ps --filter name=jellybot'   # expect no rows
```

**3. Attach on the new host.**

```bash
# a. Add the include to the servarr compose file (merge into an existing include: list if there is one)
#      include:
#        - jellybot/compose.yaml
# b. Create the container and volume without starting them
ssh <user>@<arr-host> 'cd ~/docker/servarr && docker compose up --no-start --no-deps jellybot && docker volume ls | grep jellybot'
#    expect servarr_jellybot-data
# c. Copy the database: the old volume is read-only here; the new one is chowned to 1000:1000
#    (JELLYBOT_UID:JELLYBOT_GID after the change; assumes JELLYBOT_UID is left at its default 1000)
ssh <user>@<old-host> 'docker run --rm -v jellybot_jellybot-data:/from:ro alpine tar -C /from -cf - .' \
  | ssh <user>@<arr-host> 'docker run --rm -i -v servarr_jellybot-data:/to alpine sh -c "tar -C /to -xf - && chown -R 1000:1000 /to"'
```

Step 3c copies the whole volume, which holds `jellybot.sqlite3` and its `-wal`/`-shm` files if present. Run it only while the old container is stopped; a live SQLite database must not be copied.

**4. Start the new instance.**

```bash
ssh <user>@<arr-host> 'cd ~/docker/servarr && docker compose up -d --no-deps jellybot'
```

**5. Verify** (the health check can take up to about 90 s):

- `docker inspect --format '{{.State.Health.Status}}' jellybot` prints `healthy`.
- `curl -s http://<arr-host-ip>:8095/healthz` returns 200.
- Telegram `/health`: services online, and the VPN check passes (exit IP differs from the home IP).
- `docker logs jellybot 2>&1 | grep 'discord connected'`: the guild list matches your servers. Then `/jellystatus` in Discord answers.
- Telegram `/active` and `/pending` show the same requests as before the cutover.
- On `<old-host>`, with `JELLYBOT_API_URL` and `JELLYBOT_API_TOKEN` exported: `python3 ~/.hermes/skills/media/jellybot/scripts/jellybot.py health` reaches the new API, and `components.hermes.ok` is `true` in Jellykeeperr's `/health` report.

Only when all of these pass, mark the cutover done. Decommission `<old-host>`'s copy later (remove `~/stacks/jellybot` and the old volume).

## Rollback

Use this if verification fails or the new instance misbehaves. Requests created on the new host after step 2 exist only in the new volume. Note them with `/active` before rolling back, since the old volume does not have them.

1. On `<arr-host>`, remove the `jellybot/compose.yaml` include line from the servarr compose file, then stop the container: `docker compose stop jellybot`. Removing the include matters: a later `docker compose up` in the servarr folder would otherwise start it again.
2. On `<old-host>`: restore the old `JELLYBOT_*` values in `~/stacks/jellybot/.env` if you changed them there, then `docker start jellybot`. Verify `/healthz` and Telegram `/health`.
3. On `<old-host>`: set the Hermes skill `JELLYBOT_API_URL` back to `http://127.0.0.1:8095/api/v1` and restart the Hermes gateway.

## Ongoing deploys

Deploy from this checkout to the new host with `scripts/deploy_remote.sh`:

```bash
export JELLYBOT_REMOTE=<user>@<arr-host>        # no host is assumed; required
scripts/deploy_remote.sh                        # copies tracked files, rebuilds and restarts only jellybot
```

- Target folder: `~/docker/servarr/jellybot`. Override with `JELLYBOT_REMOTE_DIR` or pass it as the second argument. It must end in `/jellybot`.
- It keeps the remote `.env`, removes other stale files, and refuses to run if `.env` is missing.
- The servarr compose builds and restarts only `jellybot`, from the parent folder, with `--no-deps`. Other services are not touched.
- It waits up to 90 s for `healthy` and prints the last matching log lines. It exits non-zero if the container is not healthy.
- For a host that does not include the file in its servarr compose, use `scripts/deploy_remote.sh --standalone`.
- It copies the working tree's tracked files, so commit before deploying.

Do not run `scripts/stack.sh up` on `<arr-host>`. It starts a second standalone project with the same container name.
