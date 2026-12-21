#!/usr/bin/env bash
#
# ClawSaaS healthcheck: verifies all services and prints a summary.
# Exits non-zero if any critical check fails.

set -uo pipefail

INSTALL_DIR="${INSTALL_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
cd "$INSTALL_DIR"

FAILURES=0

check() {
  local name="$1"
  shift
  if "$@" >/dev/null 2>&1; then
    printf '  [OK]   %s\n' "$name"
  else
    printf '  [FAIL] %s\n' "$name"
    FAILURES=$((FAILURES + 1))
  fi
}

echo "ClawSaaS healthcheck"
echo "--------------------"

# Docker containers
check "docker compose (postgres)" docker compose ps postgres --status running=true -q
check "docker compose (redis)" docker compose ps redis --status running=true -q
check "docker compose (backend)" docker compose ps backend --status running=true -q
check "docker compose (bot)" docker compose ps bot --status running=true -q
check "docker compose (nginx)" docker compose ps nginx --status running=true -q

# Endpoints
check "backend /api/live" curl -fsS --max-time 5 http://127.0.0.1:8000/api/live
check "OpenClaw Gateway /health" curl -fsS --max-time 5 http://127.0.0.1:18789/health
check "backend /api/health (full)" curl -fsS --max-time 10 http://127.0.0.1:8000/api/health

# OpenClaw service (as app user)
check "openclaw gateway status" sudo -u clawsaas bash -lc 'export PATH="$HOME/.npm-global/bin:$PATH"; openclaw gateway status'

# HTTPS (only meaningful once a certificate exists)
if [[ -f /etc/letsencrypt/live/*/fullchain.pem ]] 2>/dev/null || compgen -G '/etc/letsencrypt/live/*/fullchain.pem' >/dev/null; then
  DOMAIN="$(grep -m1 '^DOMAIN=' .env 2>/dev/null | cut -d= -f2)"
  if [[ -n "$DOMAIN" ]]; then
    check "HTTPS https://$DOMAIN/api/health" curl -fsS --max-time 10 "https://$DOMAIN/api/health"
  fi
fi

echo "--------------------"
if [[ $FAILURES -eq 0 ]]; then
  echo "RESULT: ALL CHECKS PASSED"
  exit 0
else
  echo "RESULT: $FAILURES CHECK(S) FAILED"
  exit 1
fi