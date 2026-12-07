#!/usr/bin/env bash
# Export this tree as the public Jellykeeperr repository.
#
#   scripts/export_public.sh [TARGET_DIR]      (default: ~/projects/jellykeeperr)
#
# Copies only git-tracked files of this project into TARGET_DIR (a separate git repo), then refuses
# to finish if anything private leaked:
#   * any secret value from the live stack .env (JELLYBOT_STACK_DIR/.env, default ~/stacks/jellybot/.env);
#   * any line pattern listed in ~/.config/jellykeeperr/private-patterns.txt (one extended regex per
#     line: your IPs, hostnames, user names, chat/guild ids). That file is private and never exported.
# Files listed in ~/.config/jellykeeperr/private-files.txt are left out of the export entirely.
# Nothing is committed or pushed; review with `git -C TARGET_DIR status` and commit yourself.
set -euo pipefail
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TARGET="${1:-$HOME/projects/jellykeeperr}"
STACK_ENV="${JELLYBOT_STACK_DIR:-$HOME/stacks/jellybot}/.env"
PATTERNS="${JELLYKEEPERR_PRIVATE_PATTERNS:-$HOME/.config/jellykeeperr/private-patterns.txt}"
# Private-only files (paths relative to the project, one per line) that are never exported.
PRIVATE_FILES="${JELLYKEEPERR_PRIVATE_FILES:-$HOME/.config/jellykeeperr/private-files.txt}"

[[ "$(realpath -m "$TARGET")" != "$(realpath -m "$SRC")"* ]] || { echo "Refusing: target is inside the source tree" >&2; exit 1; }
mkdir -p "$TARGET"
[[ -d "$TARGET/.git" ]] || git -C "$TARGET" init -q -b main

# Mirror tracked files (deletions included), never touching the target's .git.
find "$TARGET" -mindepth 1 -maxdepth 1 ! -name .git -exec rm -rf {} +
( cd "$SRC" && git ls-files -z --cached --others --exclude-standard . ) \
  | ( cd "$SRC" && tar --null -T - -cf - ) | tar -C "$TARGET" -xf -

if [[ -f "$PRIVATE_FILES" ]]; then
  while IFS= read -r rel; do
    [[ -z "$rel" || "$rel" == \#* || "$rel" == *..* ]] && continue
    rm -rf -- "${TARGET:?}/$rel"
  done < "$PRIVATE_FILES"
fi

fail=0
if [[ -f "$STACK_ENV" ]]; then
  while IFS='=' read -r key value; do
    [[ "$key" =~ (TOKEN|KEY|SECRET|PASSWORD) && ${#value} -ge 8 ]] || continue
    rc=0; grep -rIlF --exclude-dir=.git -e "$value" "$TARGET" >/dev/null || rc=$?
    if (( rc == 0 )); then echo "LEAK: value of $key found in export" >&2; fail=1
    elif (( rc > 1 )); then echo "ERROR: secret scan failed (grep exit $rc)" >&2; fail=1; fi
  done < <(grep -E '^JELLYBOT_[A-Z0-9_]+=' "$STACK_ENV")
fi
if [[ -f "$PATTERNS" ]]; then
  while IFS= read -r pat; do
    [[ -z "$pat" || "$pat" == \#* ]] && continue
    rc=0; hits=$(grep -rIlE --exclude-dir=.git -e "$pat" "$TARGET") || rc=$?
    if (( rc == 0 )); then
      echo "LEAK: /$pat/ matched in: $(echo "$hits" | sed "s#$TARGET/##" | tr '\n' ' ')" >&2; fail=1
    elif (( rc > 1 )); then echo "ERROR: pattern scan failed for /$pat/ (grep exit $rc)" >&2; fail=1; fi
  done < "$PATTERNS"
else
  echo "WARN: no private pattern list at $PATTERNS; only secrets were checked" >&2
fi
if (( fail )); then echo "Export stopped: fix the leaks above in the private tree and re-run." >&2; exit 1; fi
echo "Exported to $TARGET (not committed). Review: git -C $TARGET status"
