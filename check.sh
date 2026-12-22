#!/usr/bin/env bash

set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT" || exit 1

if [ -d /home/hermes/.hermes/tools/node22/bin ]; then
  PATH="/home/hermes/.hermes/tools/node22/bin:$PATH"
  export PATH
fi

BACKEND_DIR="$ROOT/backend"
FRONTEND_DIR="$ROOT/frontend"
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

run_backend() {
  log "backend: pytest"

  local python=""
  local pip=""
  local venv_created=0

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
