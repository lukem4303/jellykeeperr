#!/usr/bin/env bash
# Jellykeeperr stack helper (Linux + systemd + Docker compose).
#
#   scripts/stack.sh install   copy this checkout to ~/stacks/jellybot (keeps an existing .env)
#   scripts/stack.sh up        build + start (autostarts on boot via restart: unless-stopped)
#   scripts/stack.sh down      stop and remove the container (data volume kept)
#   scripts/stack.sh update    install + up (rebuild from this checkout)
#   scripts/stack.sh status    container state, health, memory use
#   scripts/stack.sh logs      follow logs
#   scripts/stack.sh preflight check the VM has headroom before starting
#
# Never touches other compose projects, Hermes config, qBittorrent, or mounts.
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STACK_DIR="${JELLYBOT_STACK_DIR:-$HOME/stacks/jellybot}"
MIN_FREE_MB="${JELLYBOT_MIN_FREE_MB:-350}"

compose() { docker compose --project-directory "$STACK_DIR" -f "$STACK_DIR/compose.yaml" "$@"; }

preflight() {
  local avail
  avail=$(awk '/MemAvailable/ {print int($2/1024)}' /proc/meminfo)
  echo "MemAvailable: ${avail} MiB (container cap 256 MiB, required headroom ${MIN_FREE_MB} MiB)"
  if (( avail < MIN_FREE_MB )); then
    echo "Refusing to start: not enough free memory. Set JELLYBOT_MIN_FREE_MB to override." >&2
    return 1
  fi
  systemctl is-enabled --quiet docker || { echo "docker.service is not enabled at boot" >&2; return 1; }
  if [[ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" != "yes" ]]; then
    echo "WARN: user lingering is off; the Hermes gateway (systemd --user) will not start at boot."
    echo "      Fix once with: sudo loginctl enable-linger $USER"
  fi
}

guard_stack_dir() {
  # Refuse anything that could delete other stacks or the source checkout.
  local real_stack real_src
  real_stack="$(realpath -m "$STACK_DIR")"
  real_src="$(realpath -m "$SRC")"
  if [[ "$(basename "$real_stack")" != "jellybot" ]]; then
    echo "Refusing: JELLYBOT_STACK_DIR must end in /jellybot (got $real_stack)" >&2; exit 1
  fi
  if [[ "$real_stack" == "$real_src" || "$real_src" == "$real_stack"/* || "$real_stack" == "$real_src"/* ]]; then
    echo "Refusing: stack dir and source checkout overlap ($real_stack vs $real_src)" >&2; exit 1
  fi
  if [[ "$real_stack" == "/" || "$real_stack" == "$HOME" || "$real_stack" == "$(realpath -m "$HOME/stacks")" ]]; then
    echo "Refusing: unsafe stack dir $real_stack" >&2; exit 1
  fi
  if [[ -f "$real_stack/compose.yaml" ]] && ! grep -q '^name: jellybot$' "$real_stack/compose.yaml"; then
    echo "Refusing: $real_stack/compose.yaml is not the jellybot project" >&2; exit 1
  fi
}

install() {
  guard_stack_dir
  mkdir -p "$STACK_DIR"
  # Replace everything except the live .env (data lives in a docker volume, not here).
  find "$STACK_DIR" -mindepth 1 -maxdepth 1 ! -name '.env' -exec rm -rf {} +
  tar -C "$SRC" \
    --exclude './.venv' --exclude './.env' --exclude '__pycache__' --exclude './.pytest_cache' \
    --exclude './.ruff_cache' --exclude './data' --exclude '*.sqlite3*' \
    -cf - . | tar -C "$STACK_DIR" -xf -
  if [[ ! -f "$STACK_DIR/.env" ]]; then
    command install -m 600 "$SRC/.env.example" "$STACK_DIR/.env"
    echo "Created $STACK_DIR/.env from the example. Fill it in before 'up'."
  fi
  chmod 600 "$STACK_DIR/.env"
  echo "Installed to $STACK_DIR"
}

up() {
  preflight
  [[ -f "$STACK_DIR/.env" ]] || { echo "Run '$0 install' first" >&2; exit 1; }
  compose up -d --build
  compose ps
}

case "${1:-}" in
  install)   install ;;
  up)        up ;;
  down)      compose down ;;
  update)    install; up ;;
  status)    compose ps; docker stats --no-stream jellybot 2>/dev/null || true ;;
  logs)      compose logs -f --tail=200 ;;
  preflight) preflight ;;
  *) sed -n '2,13p' "$0"; exit 1 ;;
esac
