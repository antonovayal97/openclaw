#!/usr/bin/env bash
#
# ClawSaaS management utility.
#
# Usage:
#   ./manage.sh status              # service and endpoint status
#   ./manage.sh restart [service]   # restart services (default: all app services)
#   ./manage.sh update              # rebuild backend, run migrations, restart, update OpenClaw
#   ./manage.sh backup              # create a backup now
#   ./manage.sh restore [ts]        # interactive restore from a backup
#   ./manage.sh logs [service]      # follow logs (default: backend)
#   ./manage.sh uninstall           # remove the deployment (backups are NEVER auto-deleted)

set -euo pipefail

INSTALL_DIR="${INSTALL_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
APP_USER="clawsaas"

cd "$INSTALL_DIR"

log()  { printf '\033[1;32m[manage]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[manage]\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31m[manage]\033[0m %s\n' "$*" >&2; exit 1; }

require_root() {
  [[ $EUID -eq 0 ]] || die "Run as root: sudo ./manage.sh $*"
}

# Keep the container UID/GID aligned with the host app user that owns the
# OpenClaw state dir. Without this the backend cannot write openclaw.json and
# per-user agent provisioning fails.
sync_app_uid() {
  local app_uid app_gid
  app_uid="$(id -u "$APP_USER" 2>/dev/null || echo 1000)"
  app_gid="$(id -g "$APP_USER" 2>/dev/null || echo 1000)"
  [[ -f .env ]] || return 0
  if grep -q '^CLAWSAAS_UID=' .env; then
    sed -i \
      -e "s|^CLAWSAAS_UID=.*|CLAWSAAS_UID=${app_uid}|" \
      -e "s|^CLAWSAAS_GID=.*|CLAWSAAS_GID=${app_gid}|" \
      .env
  else
    {
      echo ""
      echo "# Host UID/GID for the backend/bot containers (owner of OPENCLAW_STATE_DIR)"
      echo "CLAWSAAS_UID=${app_uid}"
      echo "CLAWSAAS_GID=${app_gid}"
    } >> .env
  fi
}

cmd_status() {
  echo "== Docker services =="
  docker compose ps
  echo
  echo "== OpenClaw gateway =="
  sudo -u "$APP_USER" bash -lc 'export PATH="$HOME/.npm-global/bin:$PATH"; openclaw gateway status' 2>/dev/null || warn "gateway status unavailable"
  echo
  echo "== Endpoints =="
  curl -fsS --max-time 5 http://127.0.0.1:8000/api/live >/dev/null 2>&1 \
    && echo "  backend /api/live: OK" || echo "  backend /api/live: FAIL"
  curl -fsS --max-time 5 http://127.0.0.1:18789/health >/dev/null 2>&1 \
    && echo "  gateway /health: OK" || echo "  gateway /health: FAIL"
  echo
  echo "== Full healthcheck =="
  "$INSTALL_DIR/scripts/healthcheck.sh"
}

cmd_restart() {
  require_root
  local service="${1:-}"
  if [[ -n "$service" ]]; then
    log "Restarting $service..."
    docker compose restart "$service"
  else
    log "Restarting backend and bot..."
    docker compose restart backend bot
    log "Restarting OpenClaw gateway..."
    sudo -u "$APP_USER" bash -lc 'export PATH="$HOME/.npm-global/bin:$PATH"; openclaw gateway restart' || warn "gateway restart failed"
  fi
  log "Done."
}

render_nginx_config() {
  [[ -f .env ]] || return 0
  local domain
  domain="$(grep -E '^DOMAIN=' .env | tail -n1 | cut -d= -f2- | tr -d '"' | tr -d "'" | xargs)"
  if [[ -z "$domain" ]]; then
    warn "DOMAIN is not set in .env; nginx config was not rendered."
    return 0
  fi
  sed "s/__DOMAIN__/${domain}/g" nginx/conf.d/clawsaas.conf.template \
    > nginx/conf.d/clawsaas.conf
  log "Rendered nginx config for ${domain}"
}

cmd_update() {
  require_root
  log "Updating ClawSaaS..."

  sync_app_uid

  if [[ -d .git ]]; then
    git pull --ff-only || warn "git pull failed; continuing with local files"
  fi

  render_nginx_config

  log "Rebuilding backend image..."
  docker compose build backend
  log "Running migrations..."
  docker compose run --rm backend alembic upgrade head
  log "Restarting services..."
  docker compose up -d backend bot
  # Recreate nginx so a changed compose volume/config (e.g. /app/ Mini App)
  # is picked up; a plain restart does not re-read the compose file.
  docker compose up -d --force-recreate nginx

  log "Updating OpenClaw..."
  sudo -u "$APP_USER" bash -lc 'export PATH="$HOME/.npm-global/bin:$PATH"; openclaw update' || warn "OpenClaw update failed"
  sudo -u "$APP_USER" bash -lc 'export PATH="$HOME/.npm-global/bin:$PATH"; openclaw gateway restart' || true

  log "Update complete."
  "$INSTALL_DIR/scripts/healthcheck.sh" || true
}

cmd_backup() {
  require_root
  "$INSTALL_DIR/scripts/backup.sh"
}

cmd_restore() {
  require_root
  "$INSTALL_DIR/scripts/restore.sh" "$@"
}

cmd_logs() {
  local service="${1:-backend}"
  docker compose logs -f --tail 100 "$service"
}

cmd_uninstall() {
  require_root
  cat <<EOF

WARNING: this removes the ClawSaaS deployment:
  - stops and removes containers and the backend image
  - optionally removes $INSTALL_DIR (including the database volume)

BACKUPS ARE NEVER DELETED AUTOMATICALLY. They stay in $INSTALL_DIR/backups
unless you explicitly remove them yourself.
EOF
  read -r -p "Type UNINSTALL to continue: " confirm1
  [[ "$confirm1" == "UNINSTALL" ]] || die "Aborted."

  log "Stopping services..."
  docker compose down --remove-orphans || true

  read -r -p "Also remove $INSTALL_DIR INCLUDING database volumes? [y/N]: " remove_data
  if [[ "$remove_data" =~ ^[Yy] ]]; then
    read -r -p "This DESTROYS the database. Type DESTROY: " confirm2
    if [[ "$confirm2" == "DESTROY" ]]; then
      docker volume rm clawsaas_postgres-data clawsaas_redis-data 2>/dev/null || true
      docker rmi clawsaas-backend:latest 2>/dev/null || true
      cd /
      rm -rf "$INSTALL_DIR"
      log "Removed $INSTALL_DIR (backups were inside it and are now gone too — this was explicit)."
    else
      warn "Data kept. Only containers removed."
    fi
  else
    log "Data and backups kept in $INSTALL_DIR."
  fi

  read -r -p "Remove the system user $APP_USER? [y/N]: " remove_user
  if [[ "$remove_user" =~ ^[Yy] ]]; then
    userdel -r "$APP_USER" 2>/dev/null || warn "user removal failed (may be in use)"
  fi

  log "Uninstall finished."
}

usage() {
  sed -n '3,14p' "$0"
}

case "${1:-}" in
  status)    cmd_status ;;
  restart)   cmd_restart "${2:-}" ;;
  update)    cmd_update ;;
  backup)    cmd_backup ;;
  restore)   cmd_restore "${2:-}" ;;
  logs)      cmd_logs "${2:-backend}" ;;
  uninstall) cmd_uninstall ;;
  *)         usage; exit 1 ;;
esac