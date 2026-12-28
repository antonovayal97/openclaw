#!/usr/bin/env bash
#
# ClawSaaS installer — Ubuntu 24.04 LTS
#
# Fully automates deployment on a clean VPS:
#   OS/root/resource checks -> packages -> Docker -> app user -> directories
#   -> .env with generated secrets -> OpenClaw (official installer) ->
#   PostgreSQL/Redis/backend/bot (docker compose) -> migrations ->
#   nginx + HTTPS (Let's Encrypt) -> backup cron -> healthchecks.
#
# Idempotent: re-running never destroys data and never overwrites existing
# secrets without explicit confirmation.
#
# Usage:
#   chmod +x install.sh
#   sudo ./install.sh

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="${INSTALL_DIR:-/srv/clawsaas}"
APP_USER="clawsaas"
BACKUP_DIR="$INSTALL_DIR/backups"

log()  { printf '\033[1;32m[clawsaas]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[clawsaas]\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31m[clawsaas]\033[0m %s\n' "$*" >&2; exit 1; }

confirm() {
  local prompt="$1" default="${2:-n}" reply
  if [[ "$default" == "y" ]]; then
    read -r -p "$prompt [Y/n]: " reply || true
    [[ -z "$reply" || "$reply" =~ ^[Yy] ]]
  else
    read -r -p "$prompt [y/N]: " reply || true
    [[ "$reply" =~ ^[Yy] ]]
  fi
}

gen_secret() { openssl rand -hex "$1"; }

# ======================================================================
# 1. Pre-flight checks
# ======================================================================

log "Step 1/9: pre-flight checks"

[[ $EUID -eq 0 ]] || die "Run as root: sudo ./install.sh"
[[ -t 0 ]] || die "An interactive terminal is required."

if [[ -r /etc/os-release ]]; then
  # shellcheck disable=SC1091
  . /etc/os-release
  if [[ "${ID:-}" != "ubuntu" || "${VERSION_ID:-}" != "24.04" ]]; then
    warn "Tested on Ubuntu 24.04 LTS (detected: ${ID:-?} ${VERSION_ID:-?})."
    confirm "Continue anyway?" n || die "Aborted by user."
  fi
fi

MEM_GB=$(( $(awk '/MemTotal/ {print $2}' /proc/meminfo) / 1024 / 1024 ))
if [[ $MEM_GB -lt 2 ]]; then
  warn "RAM: ${MEM_GB}GB (2GB+ recommended)."
fi

FREE_GB="$(df -BG --output=avail / | tail -1 | tr -dc '0-9')"
if [[ $FREE_GB -lt 10 ]]; then
  warn "Free disk on /: ${FREE_GB}GB (10GB+ recommended)."
fi

log "Checks passed."

# ======================================================================
# 2. Interactive configuration
# ======================================================================

log "Step 2/9: configuration"

read -r -p "Project name [clawsaas]: " PROJECT_NAME
PROJECT_NAME="${PROJECT_NAME:-clawsaas}"

while true; do
  read -r -p "Domain (e.g. clawsaaS.example.com): " DOMAIN
  [[ "$DOMAIN" =~ ^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)+$ ]] && break
  warn "Invalid domain. Try again."
done

while true; do
  read -r -p "Admin email (for Let's Encrypt): " ADMIN_EMAIL
  [[ "$ADMIN_EMAIL" =~ ^[^@[:space:]]+@[^@[:space:]]+\.[^@[:space:]]+$ ]] && break
  warn "Invalid email. Try again."
done

while true; do
  read -r -p "Telegram Bot Token (from @BotFather): " TELEGRAM_BOT_TOKEN
  [[ "$TELEGRAM_BOT_TOKEN" =~ ^[0-9]+:[A-Za-z0-9_-]{30,}$ ]] && break
  warn "Token must look like 123456:AAAA... (30+ chars). Try again."
done

while true; do
  read -r -p "OpenRouter API Key (sk-or-v1-...): " OPENROUTER_API_KEY
  [[ "$OPENROUTER_API_KEY" =~ ^sk-or- ]] && break
  warn "Key should start with 'sk-or-v1-'. Try again."
done

# ======================================================================
# 3. System packages
# ======================================================================

log "Step 3/9: system packages"

export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
if confirm "Run 'apt-get upgrade' now?" y; then
  apt-get upgrade -y -qq -o Dpkg::Options::="--force-confdef" -o Dpkg::Options::="--force-confold"
fi
apt-get install -y -qq git curl openssl ca-certificates gnupg lsb-release certbot

# Docker (official convenience script)
if ! command -v docker >/dev/null 2>&1; then
  log "Installing Docker..."
  curl -fsSL https://get.docker.com | bash
else
  log "Docker already installed: $(docker --version)"
fi
docker compose version >/dev/null 2>&1 || die "Docker Compose plugin is missing."

# ======================================================================
# 4. Application user and directories
# ======================================================================

log "Step 4/9: application user and directories"

if ! id "$APP_USER" >/dev/null 2>&1; then
  useradd --create-home --shell /bin/bash "$APP_USER"
  log "Created system user: $APP_USER"
else
  log "User $APP_USER already exists."
fi
# Host UID/GID: the backend/bot containers run as this user so the bind-mounted
# OpenClaw state dir (owned by $APP_USER) is writable and per-user agent
# provisioning succeeds. Without it the backend cannot write openclaw.json.
APP_UID="$(id -u "$APP_USER")"
APP_GID="$(id -g "$APP_USER")"
# Lingering: required for the OpenClaw systemd user service to run at boot.
loginctl enable-linger "$APP_USER"

mkdir -p "$INSTALL_DIR" "$BACKUP_DIR" "$INSTALL_DIR/certbot-webroot" "$INSTALL_DIR/nginx/conf.d"
chmod 700 "$BACKUP_DIR"

# Copy project files (never overwrite .env, backups or data)
if [[ "$PROJECT_DIR" != "$INSTALL_DIR" ]]; then
  log "Copying project to $INSTALL_DIR..."
  rsync -a --exclude '.env' --exclude 'backups/' --exclude 'data/' \
    --exclude '__pycache__/' --exclude '.git/' --exclude '.venv/' \
    "$PROJECT_DIR"/ "$INSTALL_DIR"/
fi
chown -R "$APP_USER:$APP_USER" "$INSTALL_DIR" 2>/dev/null || true
chmod +x "$INSTALL_DIR"/install.sh "$INSTALL_DIR"/manage.sh "$INSTALL_DIR"/scripts/*.sh

# ======================================================================
# 5. .env with generated secrets (idempotent)
# ======================================================================

log "Step 5/9: environment configuration"

ENV_FILE="$INSTALL_DIR/.env"
if [[ -f "$ENV_FILE" ]]; then
  warn ".env already exists — existing secrets will be KEPT."
  if confirm "Regenerate secrets anyway? (POSTGRES_PASSWORD, SECRET_KEY, tokens)" n; then
    SECRET_KEY="$(gen_secret 32)"
    OPENCLAW_GATEWAY_TOKEN="$(gen_secret 32)"
    POSTGRES_PASSWORD="$(gen_secret 24)"
    ADMIN_PASSWORD="$(gen_secret 12)"
    sed -i \
      -e "s|^SECRET_KEY=.*|SECRET_KEY=${SECRET_KEY}|" \
      -e "s|^OPENCLAW_GATEWAY_TOKEN=.*|OPENCLAW_GATEWAY_TOKEN=${OPENCLAW_GATEWAY_TOKEN}|" \
      -e "s|^POSTGRES_PASSWORD=.*|POSTGRES_PASSWORD=${POSTGRES_PASSWORD}|" \
      -e "s|^ADMIN_PASSWORD=.*|ADMIN_PASSWORD=${ADMIN_PASSWORD}|" \
      "$ENV_FILE"
    log "Secrets regenerated."
  fi

  # Voice-message support (added after the first releases): append the STT
  # config once, reusing the OpenRouter key collected in this run.
  if ! grep -q '^STT_API_KEY=' "$ENV_FILE"; then
    {
      echo ""
      echo "# Speech-to-text (voice messages) — appended by install.sh"
      echo "STT_API_KEY=${OPENROUTER_API_KEY}"
      echo "STT_MODEL=openai/whisper-large-v3"
    } >> "$ENV_FILE"
    log "STT_API_KEY appended to .env (voice messages enabled)."
  fi

  # OCR for scanned PDFs (added after the first releases): append once,
  # reusing the OpenRouter key collected in this run.
  if ! grep -q '^OCR_API_KEY=' "$ENV_FILE"; then
    {
      echo ""
      echo "# OCR for scanned PDFs (vision model) — appended by install.sh"
      echo "OCR_API_KEY=${OPENROUTER_API_KEY}"
      echo "OCR_MODEL=openai/gpt-4o-mini"
    } >> "$ENV_FILE"
    log "OCR_API_KEY appended to .env (scanned PDF OCR enabled)."
  fi

  # Video generation (added after the first releases): append once, reusing
  # the OpenRouter key collected in this run.
  if ! grep -q '^VIDEO_API_KEY=' "$ENV_FILE"; then
    {
      echo ""
      echo "# Video generation (OpenRouter Videos API) — appended by install.sh"
      echo "VIDEO_API_KEY=${OPENROUTER_API_KEY}"
      echo "VIDEO_MODEL=heygen/heygen-video-1"
    } >> "$ENV_FILE"
    log "VIDEO_API_KEY appended to .env (video generation enabled)."
  fi

  # Image generation fallback (OpenRouter Images API) — appended once,
  # reusing the OpenRouter key collected in this run.
  if ! grep -q '^IMAGE_API_KEY=' "$ENV_FILE"; then
    {
      echo ""
      echo "# Image generation fallback (OpenRouter Images API) — appended by install.sh"
      echo "IMAGE_API_KEY=${OPENROUTER_API_KEY}"
      echo "IMAGE_MODEL=google/gemini-3.1-flash-image"
    } >> "$ENV_FILE"
    log "IMAGE_API_KEY appended to .env (image generation fallback enabled)."
  fi
else
  SECRET_KEY="$(gen_secret 32)"
  OPENCLAW_GATEWAY_TOKEN="$(gen_secret 32)"
  POSTGRES_PASSWORD="$(gen_secret 24)"
  ADMIN_PASSWORD="$(gen_secret 12)"

  cat > "$ENV_FILE" <<EOF
# ClawSaaS environment — generated by install.sh on $(date -u +%Y-%m-%dT%H:%M:%SZ)
APP_NAME=${PROJECT_NAME}
ENVIRONMENT=production
DEBUG=false

DATABASE_URL=postgresql+asyncpg://clawsaas:${POSTGRES_PASSWORD}@127.0.0.1:5432/clawsaas
POSTGRES_USER=clawsaas
POSTGRES_DB=clawsaas
POSTGRES_PASSWORD=${POSTGRES_PASSWORD}

REDIS_URL=redis://127.0.0.1:6379/0

TELEGRAM_BOT_TOKEN=${TELEGRAM_BOT_TOKEN}

OPENCLAW_GATEWAY_URL=http://127.0.0.1:18789
OPENCLAW_GATEWAY_TOKEN=${OPENCLAW_GATEWAY_TOKEN}
OPENCLAW_MODEL=openclaw/default
OPENCLAW_TIMEOUT_SECONDS=300
OPENCLAW_STATE_DIR=/home/${APP_USER}/.openclaw
OPENCLAW_CONFIG_PATH=/home/${APP_USER}/.openclaw/openclaw.json
OPENCLAW_WORKSPACE_DIR=/home/${APP_USER}/.openclaw/workspace
OPENCLAW_PER_USER_AGENTS=true
# Host UID/GID for the backend/bot containers (owner of OPENCLAW_STATE_DIR).
CLAWSAAS_UID=${APP_UID}
CLAWSAAS_GID=${APP_GID}
# Per-agent OpenClaw sandbox (requires Docker access for the clawsaas user and
# the openclaw-sandbox:trixie-slim image; see README «Изоляция пользователей»).
OPENCLAW_AGENT_SANDBOX=false

# Speech-to-text (voice messages). Reuses the OpenRouter key collected
# above; set STT_API_KEY= (empty) to disable voice support.
STT_API_KEY=${OPENROUTER_API_KEY}
STT_MODEL=openai/whisper-large-v3

# OCR for scanned PDFs (vision model). Reuses the OpenRouter key collected
# above; set OCR_API_KEY= (empty) to disable OCR.
OCR_API_KEY=${OPENROUTER_API_KEY}
OCR_MODEL=openai/gpt-4o-mini

# Image generation fallback (OpenRouter Images API). Reuses the OpenRouter
# key collected above; used when OpenClaw's image_generate tool is unavailable.
IMAGE_API_KEY=${OPENROUTER_API_KEY}
IMAGE_MODEL=google/gemini-3.1-flash-image

# Video generation (OpenRouter Videos API). Reuses the OpenRouter key collected
# above; set VIDEO_API_KEY= (empty) to disable video generation.
VIDEO_API_KEY=${OPENROUTER_API_KEY}
VIDEO_MODEL=heygen/heygen-video-1
VIDEO_MIN_DURATION=5
VIDEO_MAX_DURATION=10

SECRET_KEY=${SECRET_KEY}
ADMIN_USERNAME=admin
ADMIN_PASSWORD=${ADMIN_PASSWORD}
ADMIN_SESSION_TTL_HOURS=12

PAYMENT_PROVIDER=stub
PAYMENT_STUB_SECRET=$(gen_secret 32)

MAX_UPLOAD_MB=20
BOT_RATE_LIMIT_PER_MINUTE=10
API_RATE_LIMIT_PER_MINUTE=60

DOMAIN=${DOMAIN}
ADMIN_EMAIL=${ADMIN_EMAIL}
PROJECT_NAME=${PROJECT_NAME}
EOF
  chmod 600 "$ENV_FILE"
  log ".env created with generated secrets (mode 600)."
fi

# Keep the container UID/GID aligned with the host app user (idempotent; also
# repairs existing .env files created before this setting existed).
if grep -q '^CLAWSAAS_UID=' "$ENV_FILE"; then
  sed -i \
    -e "s|^CLAWSAAS_UID=.*|CLAWSAAS_UID=${APP_UID}|" \
    -e "s|^CLAWSAAS_GID=.*|CLAWSAAS_GID=${APP_GID}|" \
    "$ENV_FILE"
else
  {
    echo ""
    echo "# Host UID/GID for the backend/bot containers (owner of OPENCLAW_STATE_DIR)"
    echo "CLAWSAAS_UID=${APP_UID}"
    echo "CLAWSAAS_GID=${APP_GID}"
  } >> "$ENV_FILE"
fi

# ======================================================================
# 6. OpenClaw (Node system-wide as root; OpenClaw via npm as the app user)
#
# The official install.sh tries to use sudo for build tools / NodeSource,
# which fails for the non-sudo app user. Instead we:
#   1. install Node.js 24 system-wide as root (official NodeSource repo);
#   2. point the app user's npm global prefix into its home directory;
#   3. install openclaw via npm there (officially documented method,
#      no sudo required). The gateway runs as a systemd USER service.
# ======================================================================

log "Step 6/9: OpenClaw installation"

# Resolve paths explicitly: the npm global prefix lives in the app user's
# home, and non-interactive shells do not source .bashrc (Ubuntu's .bashrc
# returns early for non-interactive shells), so we never rely on PATH.
OPENCLAW_HOME="$(sudo -u "$APP_USER" bash -lc 'echo $HOME')"
OPENCLAW_BIN="$OPENCLAW_HOME/.npm-global/bin/openclaw"
OPENCLAW_CONFIG="$OPENCLAW_HOME/.openclaw/openclaw.json"

if [[ ! -x "$OPENCLAW_BIN" ]]; then
  # 1. Node.js system-wide (root). Required: Node 24.16+ / 26.
  # NOTE: no pipelines inside the assignment — with `set -euo pipefail`
  # a missing `node` would abort the script silently.
  NODE_VERSION="$(node -v 2>/dev/null || true)"
  NODE_MAJOR="${NODE_VERSION#v}"
  NODE_MAJOR="${NODE_MAJOR%%.*}"
  if [[ -z "$NODE_MAJOR" || "$NODE_MAJOR" -lt 24 ]]; then
    log "Installing Node.js 24 system-wide (NodeSource)..."
    curl -fsSL https://deb.nodesource.com/setup_24.x | bash -
    apt-get install -y -qq nodejs
  else
    log "Node.js already present: $(node -v)"
  fi

  # 2. npm global prefix inside the app user's home (no sudo needed).
  #    Export PATH in .bashrc (interactive) AND .profile (login shells).
  sudo -u "$APP_USER" bash -lc 'npm config set prefix "$HOME/.npm-global"'
  sudo -u "$APP_USER" bash -lc \
    'grep -q "npm-global" "$HOME/.bashrc" || echo "export PATH=\"\$HOME/.npm-global/bin:\$PATH\"" >> "$HOME/.bashrc"'
  sudo -u "$APP_USER" bash -lc \
    'grep -q "npm-global" "$HOME/.profile" || echo "export PATH=\"\$HOME/.npm-global/bin:\$PATH\"" >> "$HOME/.profile"'

  # 3. npm install. npm 11.16+/12 block package install scripts unless
  #    explicitly allowed (official docs); older npm rejects the flag,
  #    so try with the flag first and fall back to a plain install.
  NPM_VERSION="$(sudo -u "$APP_USER" bash -lc 'npm --version 2>/dev/null || echo 0')"
  log "Installing OpenClaw via npm (npm ${NPM_VERSION}, prefix ~/.npm-global)..."
  if ! sudo -u "$APP_USER" bash -lc \
    "npm install -g openclaw@latest --allow-scripts=openclaw,esbuild,protobufjs,@google/genai"; then
    log "npm rejected --allow-scripts (older npm); retrying plain install..."
    sudo -u "$APP_USER" bash -lc "npm install -g openclaw@latest"
  fi
else
  log "OpenClaw already installed: $("$OPENCLAW_BIN" --version 2>/dev/null || echo '?')"
fi

if [[ -f "$OPENCLAW_CONFIG" ]]; then
  warn "openclaw.json already exists — keeping it."
  if confirm "Overwrite openclaw.json with the ClawSaaS template? (backups are kept)" n; then
    cp "$OPENCLAW_CONFIG" "$OPENCLAW_CONFIG.bak.$(date +%s)"
    rm -f "$OPENCLAW_CONFIG"
  fi
fi

if [[ ! -f "$OPENCLAW_CONFIG" ]]; then
  log "Writing openclaw.json (gateway token, chat completions API, OpenRouter key)..."
  # Contract verified against docs.openclaw.ai (v2026.12.16):
  #  - env.vars.OPENROUTER_API_KEY  (providers/openrouter/setup)
  #  - gateway.auth.mode/token  (gateway/openai-http-api)
  #  - gateway.http.endpoints.chatCompletions.enabled
  #  - agents.defaults.mediaModels.image  (tools/image-generation: without it
  #    the agent never sees the built-in image_generate tool)
  # The .openclaw directory is normally created by onboarding, which we
  # skip — create it explicitly before writing the config.
  sudo -u "$APP_USER" bash -lc "mkdir -p '$OPENCLAW_HOME/.openclaw' && umask 077 && cat > '$OPENCLAW_CONFIG' <<JSON
{
  \"env\": { \"vars\": { \"OPENROUTER_API_KEY\": \"${OPENROUTER_API_KEY}\" } },
  \"gateway\": {
    \"auth\": { \"mode\": \"token\", \"token\": \"${OPENCLAW_GATEWAY_TOKEN}\" },
    \"http\": {
      \"endpoints\": {
        \"chatCompletions\": {
          \"enabled\": true,
          \"images\": {
            \"allowUrl\": true,
            \"allowedMimes\": [\"image/jpeg\", \"image/png\", \"image/gif\", \"image/webp\"],
            \"maxBytes\": 10485760
          }
        }
      }
    }
  },
  \"tools\": {
    \"agentToAgent\": { \"enabled\": false },
    \"sessions\": { \"visibility\": \"self\" }
  },
  \"agents\": {
    \"defaults\": {
      \"model\": { \"primary\": \"openrouter/openai/gpt-5.6\" },
      \"mediaModels\": {
        \"image\": {
          \"primary\": \"openrouter/google/gemini-3.1-flash-image\",
          \"timeoutMs\": 180000,
          \"fallbacks\": [
            \"openrouter/google/gemini-3-pro-image\",
            \"openrouter/openai/gpt-5.4-image-2\"
          ]
        }
      }
    }
  }
}
JSON"
  chmod 600 "$OPENCLAW_CONFIG" 2>/dev/null || true
fi

# An existing openclaw.json is kept as-is, so an older deployment would never
# receive the image-generation config. Warn with the exact block to add.
if [[ -f "$OPENCLAW_CONFIG" ]] && ! grep -q "agentToAgent" "$OPENCLAW_CONFIG"; then
  warn "openclaw.json has no tools.agentToAgent.enabled=false — agents may read"
  warn "each other's sessions. Add to it (JSON5):"
  cat <<'JSON'
  "tools": { "agentToAgent": { "enabled": false }, "sessions": { "visibility": "self" } }
JSON
fi

if [[ -f "$OPENCLAW_CONFIG" ]] && ! grep -q "mediaModels" "$OPENCLAW_CONFIG"; then
  warn "openclaw.json has no agents.defaults.mediaModels.image — the agent will"
  warn "not see the image_generate tool and cannot create images."
  warn "Run scripts/fix-image-gen.sh after install, or add to openclaw.json (JSON5):"
  cat <<'JSON'
  "agents": { "defaults": { "mediaModels": { "image": {
    "primary": "openrouter/google/gemini-3.1-flash-image",
    "timeoutMs": 180000,
    "fallbacks": ["openrouter/google/gemini-3-pro-image", "openrouter/openai/gpt-5.4-image-2"]
  } } } }
JSON
fi

# The preview image model was retired by OpenRouter (404). Warn on configs
# created by older releases so image generation does not fail silently.
if [[ -f "$OPENCLAW_CONFIG" ]] && grep -q "gemini-3.1-flash-image-preview" "$OPENCLAW_CONFIG"; then
  warn "openclaw.json uses the retired image model gemini-3.1-flash-image-preview (OpenRouter 404)."
  warn "Replace it with openrouter/google/gemini-3.1-flash-image or run scripts/fix-image-gen.sh."
fi

# Agent workspace seed files (openclaw/AGENTS.md — the delivery contract:
# attach generated media to the reply via MEDIA:file://..., never promise
# later delivery). install.sh skips onboarding, so OpenClaw never creates
# the workspace itself and the agent never sees these instructions — it then
# does not know how to attach generated files and may describe images it
# never delivers. Seed the workspace here, idempotently: identical files are
# left alone, changed ones are backed up first.
OPENCLAW_WORKSPACE="$OPENCLAW_HOME/.openclaw/workspace"
if [[ -d "$PROJECT_DIR/openclaw" ]]; then
  mkdir -p "$OPENCLAW_WORKSPACE"
  chown "$APP_USER:$APP_USER" "$OPENCLAW_HOME/.openclaw" "$OPENCLAW_WORKSPACE" 2>/dev/null || true
  for seed_file in "$PROJECT_DIR"/openclaw/*; do
    [[ -f "$seed_file" ]] || continue
    seed_name="$(basename "$seed_file")"
    seed_target="$OPENCLAW_WORKSPACE/$seed_name"
    if [[ -f "$seed_target" ]] && cmp -s "$seed_file" "$seed_target"; then
      continue
    fi
    if [[ -f "$seed_target" ]]; then
      cp "$seed_target" "$seed_target.bak.$(date +%s)"
      warn "Workspace $seed_name differs from the repo copy — backed up and replaced."
    fi
    install -o "$APP_USER" -g "$APP_USER" -m 644 "$seed_file" "$seed_target"
    log "Seeded agent workspace file: $seed_name"
  done
fi

# Gateway service (absolute binary path; non-interactive shells lack the
# npm-global PATH entry).
if ! sudo -u "$APP_USER" "$OPENCLAW_BIN" gateway status >/dev/null 2>&1; then
  log "Installing and starting the OpenClaw gateway service..."
  sudo -u "$APP_USER" "$OPENCLAW_BIN" gateway install || true
  sudo -u "$APP_USER" "$OPENCLAW_BIN" gateway start || true
fi

log "Waiting for the Gateway to become healthy..."
for i in $(seq 1 30); do
  if curl -fsS --max-time 3 http://127.0.0.1:18789/health >/dev/null 2>&1; then
    log "Gateway is healthy."
    break
  fi
  [[ $i -eq 30 ]] && die "Gateway did not become healthy in 90s. Check: sudo -u clawsaas openclaw gateway status"
  sleep 3
done

# ======================================================================
# 7. Database, backend, bot
# ======================================================================

log "Step 7/9: PostgreSQL, Redis, backend, bot"

cd "$INSTALL_DIR"
docker compose up -d postgres redis

log "Waiting for PostgreSQL..."
for i in $(seq 1 30); do
  if docker compose exec -T postgres pg_isready -h 127.0.0.1 -U clawsaas >/dev/null 2>&1; then
    break
  fi
  [[ $i -eq 30 ]] && die "PostgreSQL did not start in time."
  sleep 2
done

log "Running database migrations..."
docker compose run --rm backend alembic upgrade head

log "Starting backend and bot..."
docker compose up -d backend bot

# ======================================================================
# 8. Nginx + HTTPS
# ======================================================================

log "Step 8/9: nginx and HTTPS"

sed "s/__DOMAIN__/${DOMAIN}/g" "$INSTALL_DIR/nginx/conf.d/clawsaas.conf.template" \
  > "$INSTALL_DIR/nginx/conf.d/clawsaas.conf"

if [[ ! -d "/etc/letsencrypt/live/${DOMAIN}" ]]; then
  log "Requesting Let's Encrypt certificate (standalone)..."
  certbot certonly --standalone -d "$DOMAIN" \
    --agree-tos --non-interactive -m "$ADMIN_EMAIL" || \
    warn "Certificate request failed. Ensure DNS for $DOMAIN points here, then run: certbot certonly --standalone -d $DOMAIN -m $ADMIN_EMAIL --agree-tos --non-interactive"
else
  log "Certificate for $DOMAIN already exists — skipping issuance."
fi

docker compose up -d nginx

# Firewall (only if ufw is active; never touch SSH rules)
if command -v ufw >/dev/null 2>&1 && ufw status | grep -q "Status: active"; then
  ufw allow 80/tcp >/dev/null 2>&1 || true
  ufw allow 443/tcp >/dev/null 2>&1 || true
  log "ufw: allowed 80/443."
fi

# Daily backup cron
cat > /etc/cron.d/clawsaas-backup <<EOF
# ClawSaaS daily backup
0 3 * * * root INSTALL_DIR=$INSTALL_DIR $INSTALL_DIR/scripts/backup.sh >> /var/log/clawsaas-backup.log 2>&1
EOF
chmod 644 /etc/cron.d/clawsaas-backup
log "Daily backup cron installed (03:00)."

# ======================================================================
# 9. Final verification
# ======================================================================

log "Step 9/9: final verification"

"$INSTALL_DIR/scripts/healthcheck.sh" || warn "Some healthchecks failed — review output above."

cat <<EOF

======================================================================
 ClawSaaS installation complete!

   Site:        https://${DOMAIN}
   Admin panel: https://${DOMAIN}/admin
                login: admin / see ADMIN_PASSWORD in ${ENV_FILE}
   Bot:         running (Telegram polling)
   Gateway:     http://127.0.0.1:18789 (loopback only)

 Management:
   ./manage.sh status | restart | update | backup | restore | logs | uninstall

 Next steps:
   1. Verify DNS for ${DOMAIN} points to this server.
   2. Open the bot in Telegram and send /start.
   3. Replace the stub payment provider before real commercial use
      (PAYMENT_PROVIDER in ${ENV_FILE}).
======================================================================
EOF