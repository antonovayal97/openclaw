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

# Per-user agent isolation: both backend and bot provision per-user agents
# (the bot calls ensure_agent on each message), so both containers must be
# able to write the OpenClaw config/state dir (container UID/GID must match
# the host app user).
for svc in backend bot; do
  check "$svc can write OpenClaw state (per-user agents)" \
    docker compose exec -T "$svc" python -c "import os; from app.config import get_settings; s=get_settings(); assert os.access(s.openclaw_config_file, os.W_OK) and os.access(s.openclaw_state_dir, os.W_OK)"
done
HOST_UID="$(id -u clawsaas 2>/dev/null || true)"
for svc in backend bot; do
  CONTAINER_UID="$(docker compose exec -T "$svc" id -u 2>/dev/null || true)"
  if [[ -n "$HOST_UID" && "$HOST_UID" == "$CONTAINER_UID" ]]; then
    printf '  [OK]   %s container UID matches host clawsaas (%s)\n' "$svc" "$HOST_UID"
  else
    printf '  [WARN] %s container UID (%s) != host clawsaas UID (%s) — per-user agent provisioning may fail; run sudo ./manage.sh update\n' "$svc" "$CONTAINER_UID" "$HOST_UID"
  fi
done

# Image generation stack (advisory): without the workspace instructions and
# the mediaModels config, generated images cannot reach users. Fix with
# scripts/fix-image-gen.sh.
WS_DIR="$(grep -m1 '^OPENCLAW_WORKSPACE_DIR=' .env 2>/dev/null | cut -d= -f2)"
[[ -n "$WS_DIR" ]] || WS_DIR="/home/clawsaas/.openclaw/workspace"
if grep -q image_generate "$WS_DIR/AGENTS.md" 2>/dev/null; then
  printf '  [OK]   workspace AGENTS.md (image instructions)\n'
else
  printf '  [WARN] workspace AGENTS.md lacks image_generate instructions — run scripts/fix-image-gen.sh\n'
fi
if grep -q "Безопасность данных" "$WS_DIR/AGENTS.md" 2>/dev/null; then
  printf '  [OK]   workspace AGENTS.md (data-safety rules)\n'
else
  printf '  [WARN] workspace AGENTS.md lacks data-safety rules — run scripts/fix-image-gen.sh\n'
fi
if sudo -u clawsaas bash -lc 'grep -q mediaModels "$HOME/.openclaw/openclaw.json"' 2>/dev/null; then
  printf '  [OK]   openclaw.json mediaModels.image\n'
else
  printf '  [WARN] openclaw.json lacks mediaModels.image — run scripts/fix-image-gen.sh\n'
fi
if sudo -u clawsaas bash -lc 'grep -q "gemini-3.1-flash-image-preview" "$HOME/.openclaw/openclaw.json"' 2>/dev/null; then
  printf '  [WARN] openclaw.json uses retired image model gemini-3.1-flash-image-preview (OpenRouter 404) — run scripts/fix-image-gen.sh\n'
fi

# HTTPS (only meaningful once a certificate exists)
if [[ -f /etc/letsencrypt/live/*/fullchain.pem ]] 2>/dev/null || compgen -G '/etc/letsencrypt/live/*/fullchain.pem' >/dev/null; then
  DOMAIN="$(grep -m1 '^DOMAIN=' .env 2>/dev/null | cut -d= -f2)"
  if [[ -n "$DOMAIN" ]]; then
    check "HTTPS https://$DOMAIN/api/health" curl -fsS --max-time 10 "https://$DOMAIN/api/health"
    check "HTTPS https://$DOMAIN/app/ (Mini App)" curl -fsS --max-time 10 "https://$DOMAIN/app/"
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