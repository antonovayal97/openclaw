#!/usr/bin/env bash
#
# ClawSaaS restore: verified restore from a backup directory.
#
# Usage:
#   scripts/restore.sh              # interactive: pick a backup
#   scripts/restore.sh <timestamp>  # restore a specific backup
#
# Requires typing RESTORE to confirm. Never deletes backups.

set -euo pipefail

INSTALL_DIR="${INSTALL_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
BACKUP_DIR="$INSTALL_DIR/backups"
APP_USER="${APP_USER:-clawsaas}"

cd "$INSTALL_DIR"

if [[ -f .env ]]; then
  set -a
  # shellcheck disable=SC1091
  source .env
  set +a
fi

log() { printf '[restore] %s\n' "$*"; }
die() { printf '[restore] ERROR: %s\n' "$*" >&2; exit 1; }

# --- Select backup ---
if [[ $# -ge 1 ]]; then
  SELECTED="$BACKUP_DIR/$1"
else
  echo "Available backups (newest first):"
  select_backup="$(ls -1dt "$BACKUP_DIR"/2* 2>/dev/null | head -20 || true)"
  if [[ -z "$select_backup" ]]; then
    die "No backups found in $BACKUP_DIR"
  fi
  echo "$select_backup" | nl -ba
  read -r -p "Enter backup number (or full path): " choice
  if [[ "$choice" =~ ^[0-9]+$ ]]; then
    SELECTED="$(echo "$select_backup" | sed -n "${choice}p")"
  else
    SELECTED="$choice"
  fi
fi

[[ -d "$SELECTED" ]] || die "Backup directory not found: $SELECTED"
[[ -f "$SELECTED/database.sql.gz" ]] || die "database.sql.gz missing in $SELECTED"

# --- Verify checksums ---
if [[ -f "$SELECTED/manifest.sha256" ]]; then
  log "Verifying checksums..."
  (cd "$SELECTED" && sha256sum -c manifest.sha256 --quiet) || die "Checksum verification FAILED"
  log "Checksums OK"
else
  log "WARNING: no manifest; skipping checksum verification"
fi

# --- Confirm ---
echo
echo "This will OVERWRITE the current database with:"
echo "  $SELECTED/database.sql.gz"
read -r -p "Type RESTORE to confirm: " confirm
[[ "$confirm" == "RESTORE" ]] || die "Aborted by user"

# --- Restore ---
log "Stopping backend and bot..."
docker compose stop backend bot || true

log "Restoring database..."
# Drop and recreate the schema inside the same database.
docker compose exec -T postgres psql -U "${POSTGRES_USER:-clawsaas}" \
  -d "${POSTGRES_DB:-clawsaas}" -c "DROP SCHEMA public CASCADE; CREATE SCHEMA public;"
gunzip -c "$SELECTED/database.sql.gz" | \
  docker compose exec -T postgres psql -U "${POSTGRES_USER:-clawsaas}" \
  -d "${POSTGRES_DB:-clawsaas}" -v ON_ERROR_STOP=1

log "Restoring configuration (only if missing)..."
if [[ ! -f .env && -f "$SELECTED/env.backup" ]]; then
  cp "$SELECTED/env.backup" .env
  chmod 600 .env
  log ".env restored"
fi

OPENCLAW_HOME="$(getent passwd "$APP_USER" | cut -d: -f6)"
[[ -n "$OPENCLAW_HOME" ]] || OPENCLAW_HOME="/home/$APP_USER"
OPENCLAW_CONFIG="$OPENCLAW_HOME/.openclaw/openclaw.json"
OPENCLAW_CONFIG_RESTORED=0
if [[ ! -f "$OPENCLAW_CONFIG" && -f "$SELECTED/openclaw.json" ]]; then
  mkdir -p "$(dirname "$OPENCLAW_CONFIG")"
  cp "$SELECTED/openclaw.json" "$OPENCLAW_CONFIG"
  chmod 600 "$OPENCLAW_CONFIG"
  chown "$APP_USER:$APP_USER" "$OPENCLAW_CONFIG" 2>/dev/null || true
  OPENCLAW_CONFIG_RESTORED=1
  log "openclaw.json restored"
fi

# Restore the OpenClaw workspace (memory, agent files, generated media, .git).
# Existing files are never overwritten: --skip-old-files restores only what
# is missing, so a wiped workspace is recovered without clobbering newer data.
OPENCLAW_WORKSPACE="${OPENCLAW_WORKSPACE_DIR:-$OPENCLAW_HOME/.openclaw/workspace}"
if [[ -f "$SELECTED/workspace.tar.gz" ]]; then
  log "Restoring OpenClaw workspace (missing files only)..."
  mkdir -p "$OPENCLAW_WORKSPACE"
  tar -xzf "$SELECTED/workspace.tar.gz" -C "$OPENCLAW_WORKSPACE" --skip-old-files
  chown -R "$APP_USER:$APP_USER" "$OPENCLAW_WORKSPACE" 2>/dev/null || true
  log "Workspace restored (existing files were not overwritten)"
fi

if [[ "$OPENCLAW_CONFIG_RESTORED" == "1" ]]; then
  log "Restarting OpenClaw gateway to apply restored config..."
  sudo -u "$APP_USER" bash -lc 'export PATH="$HOME/.npm-global/bin:$PATH"; openclaw gateway restart' \
    || log "WARNING: gateway restart failed"
fi

log "Starting services..."
docker compose up -d backend bot

log "Running healthcheck..."
"$INSTALL_DIR/scripts/healthcheck.sh" || log "WARNING: healthcheck reported problems"

log "Restore complete."