#!/usr/bin/env bash
#
# ClawSaaS backup: PostgreSQL dump + application configs + manifest.
# Secrets (.env, openclaw.json) are stored with mode 600 inside the private
# backup directory; backups are NEVER uploaded anywhere automatically.
#
# Usage: scripts/backup.sh
# Scheduled daily at 03:00 via /etc/cron.d/clawsaas-backup (install.sh).

set -euo pipefail

INSTALL_DIR="${INSTALL_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
BACKUP_DIR="$INSTALL_DIR/backups"
KEEP_DAILY=14

cd "$INSTALL_DIR"

# Load .env for POSTGRES_USER/POSTGRES_DB
if [[ -f .env ]]; then
  set -a
  # shellcheck disable=SC1091
  source .env
  set +a
fi

TIMESTAMP="$(date +%Y%m%d_%H%M%S)"
DEST="$BACKUP_DIR/$TIMESTAMP"

mkdir -p "$DEST"
chmod 700 "$BACKUP_DIR" "$DEST"

log() { printf '[backup %s] %s\n' "$TIMESTAMP" "$*"; }

# --- 1. PostgreSQL dump ---
log "Dumping PostgreSQL..."
docker compose exec -T postgres pg_dump -U "${POSTGRES_USER:-clawsaas}" \
  "${POSTGRES_DB:-clawsaas}" | gzip > "$DEST/database.sql.gz"
chmod 600 "$DEST/database.sql.gz"

# --- 2. Application configuration ---
log "Saving application configuration..."
if [[ -f .env ]]; then
  cp .env "$DEST/env.backup"
  chmod 600 "$DEST/env.backup"
fi

OPENCLAW_CONFIG="$(sudo -u clawsaas bash -lc 'echo $HOME')/.openclaw/openclaw.json"
if [[ -f "$OPENCLAW_CONFIG" ]]; then
  sudo -u clawsaas cat "$OPENCLAW_CONFIG" > "$DEST/openclaw.json"
  chmod 600 "$DEST/openclaw.json"
fi

# --- 3. Manifest with checksums ---
log "Writing manifest..."
(
  cd "$DEST"
  sha256sum database.sql.gz env.backup openclaw.json 2>/dev/null > manifest.sha256 || true
)

# --- 4. Rotation (only inside the backups directory) ---
log "Rotating old backups (keeping $KEEP_DAILY)..."
mapfile -t OLD < <(ls -1dt "$BACKUP_DIR"/2* 2>/dev/null | tail -n +$((KEEP_DAILY + 1)))
for old in "${OLD[@]:-}"; do
  [[ -n "$old" && -d "$old" ]] && rm -rf "$old"
done

SIZE="$(du -sh "$DEST" | cut -f1)"
log "Backup complete: $DEST ($SIZE)"