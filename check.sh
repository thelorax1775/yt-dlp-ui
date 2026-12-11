#!/usr/bin/env bash
# One command to check that this checkout is healthy.
#
#   ./check.sh            backend + frontend (the same steps CI runs)
#   ./check.sh backend    backend only
#   ./check.sh frontend   frontend only
#
# Exit 0 means healthy, any other exit means a check failed. No secrets are
# read and the live instance is never contacted.
#
# The backend and frontend steps are the ones in .github/workflows/ci.yml:
#   backend : pytest -q (with requirements-dev.txt installed)
#   frontend: npm ci, lint, typecheck, test:unit, build, test:smoke
# The docker image job of CI is not part of this script: it needs Docker.
#
# Dependencies: the first run installs them (pip, npm) and therefore needs
# network access; after that the checks themselves run offline. An existing
# backend/.venv or backend/venv is used as-is.

set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT" || exit 1

# Node 22 is what CI uses. Prefer the pinned toolchain when it is installed.
if [ -d /home/hermes/.hermes/tools/node22/bin ]; then
  PATH="/home/hermes/.hermes/tools/node22/bin:$PATH"
  export PATH
fi

BACKEND_DIR="$ROOT/backend"
FRONTEND_DIR="$ROOT/frontend"
# "no network": the checks never talk to the live app or to any API. The
# package installs below are the only steps that may reach the internet.
OFFLINE=0
if [ "${YTDLP_CHECK_OFFLINE:-0}" = "1" ]; then
  OFFLINE=1
fi

FAILED=0

log() { printf '\n=== %s\n' "$*"; }
fail() {
  printf 'FAILED: %s\n' "$*" >&2
  FAILED=1
}

# --- backend -------------------------------------------------------------

run_backend() {
  log "backend: pytest"

  local python=""
  local pip=""
  local venv_created=0

  # An existing virtualenv wins; it already has the dependencies.
  for candidate in "$BACKEND_DIR/.venv" "$BACKEND_DIR/venv"; do
    if [ -x "$candidate/bin/python" ]; then
      python="$candidate/bin/python"
      pip="$candidate/bin/pip"
      break
    fi
  done

  if [ -z "$python" ]; then
    local base
    base="$(command -v python3 || true)"
    if [ -z "$base" ]; then
      fail "backend: no python3 found on PATH"
      return
    fi
    log "backend: creating backend/.venv"
    "$base" -m venv "$BACKEND_DIR/.venv" || {
      fail "backend: could not create backend/.venv"
      return
    }
    venv_created=1
    python="$BACKEND_DIR/.venv/bin/python"
    pip="$BACKEND_DIR/.venv/bin/pip"
  else
    log "backend: using $(dirname "$python")"
  fi

  if ! "$python" -c "import pytest" >/dev/null 2>&1; then
    if [ "$OFFLINE" = "1" ]; then
      fail "backend: pytest is not installed and YTDLP_CHECK_OFFLINE=1 forbids installing it"
      return
    fi
    log "backend: installing requirements-dev.txt"
    "$pip" install -r "$BACKEND_DIR/requirements-dev.txt" || {
      fail "backend: could not install requirements-dev.txt"
      return
    }
  fi

  (
    cd "$BACKEND_DIR" || exit 1
    "$python" -m pytest -q
  ) || fail "backend: pytest failed"

  if [ "$venv_created" = "1" ]; then
    log "backend: leaving the new virtualenv in backend/.venv for the next run"
  fi
}

# --- frontend ------------------------------------------------------------

run_frontend() {
  if ! command -v npm >/dev/null 2>&1; then
    fail "frontend: npm not found on PATH (Node 22 is required)"
    return
  fi

  local node_major
  node_major="$(node -p 'process.versions.node.split(".")[0]' 2>/dev/null || echo 0)"
  if [ "$node_major" -lt 20 ] 2>/dev/null; then
    fail "frontend: Node 22 is required, found $(node --version 2>/dev/null)"
    return
  fi

  # npm ci is what CI runs; it is skipped when the tree is already installed
  # and the offline mode is asked for.
  if [ "$OFFLINE" = "1" ] && [ -d "$FRONTEND_DIR/node_modules" ]; then
    log "frontend: node_modules present, skipping npm ci (offline mode)"
  else
    log "frontend: npm ci"
    (
      cd "$FRONTEND_DIR" || exit 1
      npm ci
    ) || {
      fail "frontend: npm ci failed"
      return
    }
  fi

  log "frontend: lint"
  (cd "$FRONTEND_DIR" && npm run lint) || fail "frontend: lint failed"

  log "frontend: typecheck"
  (cd "$FRONTEND_DIR" && npm run typecheck) || fail "frontend: typecheck failed"

  log "frontend: unit tests"
  (cd "$FRONTEND_DIR" && npm run test:unit) || fail "frontend: unit tests failed"

  log "frontend: build"
  (cd "$FRONTEND_DIR" && npm run build) || fail "frontend: build failed"

  log "frontend: smoke test"
  (cd "$FRONTEND_DIR" && npm run test:smoke) || fail "frontend: smoke test failed"
}

# --- main ----------------------------------------------------------------

case "${1:-all}" in
  all)
    run_backend
    run_frontend
    ;;
  backend)
    run_backend
    ;;
  frontend)
    run_frontend
    ;;
  *)
    echo "usage: $0 [all|backend|frontend]" >&2
    exit 2
    ;;
esac

if [ "$FAILED" -ne 0 ]; then
  echo
  echo "check.sh: FAILED"
  exit 1
fi

echo
echo "check.sh: OK"
exit 0
