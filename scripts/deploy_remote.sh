#!/usr/bin/env bash
# Jellykeeperr remote deploy (SSH + Docker compose). Copies this checkout's git-tracked files to the
# remote host, then rebuilds and restarts ONLY the jellybot service.
#
#   scripts/deploy_remote.sh [--standalone] [user@host] [remote_dir]
#
#   user@host   default: $JELLYBOT_REMOTE (required; no host is assumed)
#   remote_dir  default: $JELLYBOT_REMOTE_DIR, else ~/docker/servarr/jellybot (must end in /jellybot)
#
# Default mode: the PARENT of remote_dir holds the servarr compose file, which `include`s
# jellybot/compose.yaml. Runs `docker compose build jellybot && docker compose up -d --no-deps jellybot`
# from that parent, so no other service is rebuilt, restarted or started.
# --standalone: use remote_dir/compose.yaml on its own (for hosts that do not include it).
#
# Copies the working-tree versions of git-tracked files (like stack.sh). The remote .env is kept and
# stale remote files are removed. Missing remote .env is an error: this script never invents one.
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# Kept escaped so the tilde is expanded on the REMOTE host (its home), not this one.
DEFAULT_REMOTE_DIR=\~/docker/servarr/jellybot
HEALTH_WAIT_S=120  # the image HEALTHCHECK first runs 60 s after start

die() { echo "$*" >&2; exit 1; }

STANDALONE=0
args=()
for a in "$@"; do
  case "$a" in
    --standalone) STANDALONE=1 ;;
    -h|--help) awk 'NR == 1 { next } /^#/ { sub(/^# ?/, ""); print; next } { exit }' "$0"; exit 0 ;;
    -*) die "Unknown option: $a" ;;
    *) args+=("$a") ;;
  esac
done

REMOTE="${args[0]:-${JELLYBOT_REMOTE:-}}"
REMOTE_DIR="${args[1]:-${JELLYBOT_REMOTE_DIR:-$DEFAULT_REMOTE_DIR}}"

[[ -n "$REMOTE" ]] || die "No host: pass user@host or set JELLYBOT_REMOTE (no default host is assumed)."
[[ "$REMOTE" =~ ^[A-Za-z0-9_][A-Za-z0-9_.@-]*$ ]] || die "Refusing odd host name: $REMOTE"

# Remote path: only plain characters, so it can be spliced into remote commands safely.
[[ "$REMOTE_DIR" =~ ^[A-Za-z0-9._/~-]+$ ]] || die "Refusing remote dir with unusual characters: $REMOTE_DIR"
[[ "$REMOTE_DIR" != *..* ]] || die "Refusing remote dir containing '..': $REMOTE_DIR"
[[ "$REMOTE_DIR" == /* || "$REMOTE_DIR" == \~/* ]] || die "Refusing remote dir: use an absolute path or ~/... (got $REMOTE_DIR)"
case "$REMOTE_DIR" in
  */jellybot) ;;
  *) die "Refusing: remote dir must end in /jellybot (got $REMOTE_DIR)" ;;
esac
[[ "${REMOTE_DIR%/jellybot}" != "" ]] || die "Refusing: remote dir must not be /jellybot"

echo "==> Target: $REMOTE:$REMOTE_DIR (mode: $([[ $STANDALONE == 1 ]] && echo standalone || echo included in parent compose))"

printf -v Q_REMOTE_DIR '%q' "$REMOTE_DIR"

# 1. Resolve the remote path and clear stale files, keeping .env. Prints the absolute path.
# ssh joins its arguments with spaces and the remote shell parses them, so the %q-quoted values survive.
ABS_DIR="$(ssh "$REMOTE" bash -s -- "$Q_REMOTE_DIR" <<'PREP'
set -euo pipefail
dir="$1"
case "$dir" in "~/"*) dir="$HOME/${dir#"~/"}" ;; esac
dir="${dir%/}"
case "$dir" in
  */jellybot) ;;
  *) echo "remote: not a jellybot dir: $dir" >&2; exit 1 ;;
esac
if [[ ! -f "$dir/.env" ]]; then
  echo "remote: $dir/.env is missing. Create it first (copy it from the old host); nothing was changed." >&2
  exit 1
fi
mkdir -p -- "$dir"
find "$dir" -mindepth 1 -maxdepth 1 ! -name .env -exec rm -rf -- {} +
echo "$dir"
PREP
)"
printf -v Q_DIR '%q' "$ABS_DIR"

# 2. Copy git-tracked files (never .env, .venv or other untracked files).
echo "==> Copying git-tracked files to $ABS_DIR"
git -C "$SRC" ls-files -z \
  | tar -C "$SRC" --null -T - -cf - \
  | ssh "$REMOTE" tar -C "$Q_DIR" -xf -

# 3. Build and restart on the remote host, then wait for health and show the log tail.
echo "==> Build and restart jellybot"
ssh "$REMOTE" bash -s -- "$Q_DIR" "$STANDALONE" "$HEALTH_WAIT_S" <<'REMOTE_RUN'
set -euo pipefail
dir="$1"; standalone="$2"; wait_s="$3"
[[ -n "$dir" ]] || { echo "remote: empty dir" >&2; exit 1; }

if [[ "$standalone" == 1 ]]; then
  cd "$dir"
  dc=(docker compose -f "$dir/compose.yaml" --project-directory "$dir")
else
  cd "${dir%/*}"
  dc=(docker compose)
  services="$("${dc[@]}" config --services </dev/null)"
  grep -qx 'jellybot' <<<"$services" || {
    echo "remote: $PWD/compose.yaml does not include jellybot. Add 'include: [jellybot/compose.yaml]' or rerun with --standalone." >&2
    exit 1
  }
fi

"${dc[@]}" build jellybot </dev/null
"${dc[@]}" up -d --no-deps jellybot </dev/null

echo "==> Waiting up to ${wait_s}s for jellybot health"
deadline=$((SECONDS + wait_s))
status="starting"
while :; do
  status="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' jellybot 2>/dev/null </dev/null || echo missing)"
  case "$status" in healthy|unhealthy) break ;; esac
  (( SECONDS >= deadline )) && break
  sleep 3
done
rc=0
case "$status" in
  healthy) echo "Health: healthy" ;;
  unhealthy) echo "Health: unhealthy (see the log lines below)" >&2; rc=1 ;;
  *) echo "Health: still $status after ${wait_s}s" >&2; rc=1 ;;
esac

echo "==> Last log lines matching running|discord connected|ERROR"
docker logs --tail 2000 jellybot 2>&1 </dev/null | grep -E 'running|discord connected|ERROR' | tail -n 5 || true
exit "$rc"
REMOTE_RUN

echo "==> Done: $REMOTE:$ABS_DIR deployed"
