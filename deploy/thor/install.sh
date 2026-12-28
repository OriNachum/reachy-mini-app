#!/usr/bin/env bash
# deploy/thor/install.sh — idempotent installer for reachy-mini-app on Jetson Thor.
#
# What it does (nothing more):
#   1. clone (or fast-forward-pull) https://github.com/OriNachum/reachy-mini-app
#   2. `uv sync` inside it (deps into the project venv)
#   3. create ~/.config/reachy-app/reachy-app.env from the env template ONLY
#      if absent — an existing operator config is NEVER overwritten
#   4. print the next-step commands
#
# Safety notes:
#   - No autostart is installed; sessions are operator-started (D4).
#   - No secrets are read, printed or stored here.
#   - Run it as the operator user on Thor; it touches only $HOME.
#
# Usage: bash deploy/thor/install.sh
set -euo pipefail

REPO_URL="https://github.com/OriNachum/reachy-mini-app"
TARGET_DIR="${REACHY_APP_DIR:-$HOME/reachy-mini-app}"
ENV_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/reachy-app"
ENV_FILE="$ENV_DIR/reachy-app.env"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# --- 1. clone-or-pull -------------------------------------------------------
if [[ -d "$TARGET_DIR/.git" ]]; then
  echo "== repo present at $TARGET_DIR — fast-forward pull =="
  git -C "$TARGET_DIR" pull --ff-only
else
  echo "== cloning $REPO_URL into $TARGET_DIR =="
  git clone "$REPO_URL" "$TARGET_DIR"
fi

# --- 2. dependency sync -----------------------------------------------------
if ! command -v uv >/dev/null 2>&1; then
  echo "ERROR: uv not found on PATH (expected e.g. /snap/bin/uv). Install uv first." >&2
  exit 1
fi
echo "== uv sync in $TARGET_DIR =="
# Sonar S8541 (omit --no-build) documented residual, NOT suppressed: the
# locked dependency set (uv.lock) includes pygobject, which is SOURCE-ONLY on
# PyPI (0 wheels — verified 2026-12-28), so `uv sync --no-build` cannot
# install it on any platform. The lockfile pins the resolved set; the build
# risk is bounded by that lock, not by the flag.
(cd "$TARGET_DIR" && uv sync)

# --- 3. config dir + env file (never overwrite operator config) --------------
mkdir -p "$ENV_DIR"
# Prefer the template that sits next to this script; fall back to the clone.
TEMPLATE=""
if [[ -f "$SCRIPT_DIR/reachy-app.env.template" ]]; then
  TEMPLATE="$SCRIPT_DIR/reachy-app.env.template"
elif [[ -f "$TARGET_DIR/deploy/thor/reachy-app.env.template" ]]; then
  TEMPLATE="$TARGET_DIR/deploy/thor/reachy-app.env.template"
fi

if [[ -f "$ENV_FILE" ]]; then
  echo "== keeping existing operator config: $ENV_FILE (NOT overwritten) =="
elif [[ -n "$TEMPLATE" ]]; then
  cp "$TEMPLATE" "$ENV_FILE"
  # Defensive: guarantee a trailing newline so the operator's first appended
  # line cannot merge into the last template comment line (observed
  # 2026-12-28: the template lacked a trailing newline; the appended
  # REACHY_REALTIME_URL line was swallowed into a comment).
  if [[ -n "$(tail -c 1 "$ENV_FILE")" ]]; then
    printf '\n' >> "$ENV_FILE"
  fi
  # Protected env file (D3): owner-only from creation, before any secret lands.
  chmod 600 "$ENV_FILE"
  echo "== wrote $ENV_FILE from template =="
else
  echo "WARNING: no env template found — create $ENV_FILE by hand" >&2
  echo "         (see docs/deploy-thor.md in the repo)" >&2
fi

# --- 4. next steps -----------------------------------------------------------
cat <<'EOF'

Install complete. Next steps (operator-started session — no autostart, D4):

  1. Review the config (host pin, realtime URL, mic source):
       $EDITOR "${XDG_CONFIG_HOME:-$HOME/.config}/reachy-app/reachy-app.env"

  2. Pre-start health gate (exit code IS the contract — do not start on failure):
       set -a; . "${XDG_CONFIG_HOME:-$HOME/.config}/reachy-app/reachy-app.env"; set +a
       python3 scripts/unit_health.py "$REACHY_APP_HOST"

  3. Read-only health snapshot (JSON line + summary):
       bash deploy/thor/supervise.sh

  4. Start the app (foreground, Ctrl-C to stop; SessionFlow handles
     gate -> state -> bounded media acquire -> release on shutdown):
       cd ~/reachy-mini-app
       set -a; . "${XDG_CONFIG_HOME:-$HOME/.config}/reachy-app/reachy-app.env"; set +a
       uv run python -m reachy_mini_app.main

Full runbook: docs/deploy-thor.md
EOF