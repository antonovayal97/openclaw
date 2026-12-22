#!/usr/bin/env bash
#
# One-shot remediation for the "agent generates images but never attaches
# them" gap (replies like "Готово — … 1376×768" with no photo):
#   1. seeds the updated agent instructions (openclaw/AGENTS.md) into the
#      OpenClaw workspace — without them the agent does not know it must
#      attach generated files via MEDIA:file://<path>
#   2. adds agents.defaults.mediaModels.image to openclaw.json (backed up)
#   3. restarts the OpenClaw gateway
#   4. verifies both and reports
#
# Idempotent: safe to re-run; existing files are backed up, never destroyed.
#
# Usage: sudo ./scripts/fix-image-gen.sh

set -euo pipefail

INSTALL_DIR="${INSTALL_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
APP_USER="clawsaas"

[[ $EUID -eq 0 ]] || { echo "Run as root: sudo ./scripts/fix-image-gen.sh" >&2; exit 1; }

OPENCLAW_HOME="$(sudo -u "$APP_USER" bash -lc 'echo $HOME')"
OPENCLAW_CONFIG="$OPENCLAW_HOME/.openclaw/openclaw.json"
OPENCLAW_WORKSPACE="$OPENCLAW_HOME/.openclaw/workspace"
REPO_AGENTS="$INSTALL_DIR/openclaw/AGENTS.md"

log()  { printf '\033[1;32m[fix-image-gen]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[fix-image-gen]\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31m[fix-image-gen]\033[0m %s\n' "$*" >&2; exit 1; }

[[ -f "$OPENCLAW_CONFIG" ]] || die "No openclaw.json at $OPENCLAW_CONFIG — is OpenClaw installed?"

# 1. Agent instructions ------------------------------------------------------
[[ -f "$REPO_AGENTS" ]] || die "No $REPO_AGENTS — sync the repo to this server first."
grep -q image_generate "$REPO_AGENTS" || die \
  "$REPO_AGENTS is outdated (no image_generate section). Sync the repo to this server first."

mkdir -p "$OPENCLAW_WORKSPACE"
chown "$APP_USER:$APP_USER" "$OPENCLAW_HOME/.openclaw" "$OPENCLAW_WORKSPACE" 2>/dev/null || true
if [[ -f "$OPENCLAW_WORKSPACE/AGENTS.md" ]] && cmp -s "$REPO_AGENTS" "$OPENCLAW_WORKSPACE/AGENTS.md"; then
  log "Workspace AGENTS.md is already up to date."
else
  if [[ -f "$OPENCLAW_WORKSPACE/AGENTS.md" ]]; then
    cp "$OPENCLAW_WORKSPACE/AGENTS.md" "$OPENCLAW_WORKSPACE/AGENTS.md.bak.$(date +%s)"
  fi
  install -o "$APP_USER" -g "$APP_USER" -m 644 "$REPO_AGENTS" "$OPENCLAW_WORKSPACE/AGENTS.md"
  log "Workspace AGENTS.md updated (previous version backed up)."
fi

# 2. Image generation config -------------------------------------------------
if grep -q mediaModels "$OPENCLAW_CONFIG"; then
  log "openclaw.json already has mediaModels — skipping."
else
  cp "$OPENCLAW_CONFIG" "$OPENCLAW_CONFIG.bak.$(date +%s)"
  if ! python3 - "$OPENCLAW_CONFIG" <<'PYEOF'
import pathlib
import sys

path = pathlib.Path(sys.argv[1])
text = path.read_text(encoding="utf-8")
old = '"agents": { "defaults": { "model": { "primary": "openrouter/openai/gpt-5.6" } } }'
new = '''"agents": {
    "defaults": {
      "model": { "primary": "openrouter/openai/gpt-5.6" },
      "mediaModels": {
        "image": {
          "primary": "openrouter/google/gemini-3.1-flash-image-preview",
          "timeoutMs": 180000,
          "fallbacks": [
            "openrouter/google/gemini-3.1-flash-image",
            "openrouter/openai/gpt-5.4-image-2"
          ]
        }
      }
    }
  }'''
if old not in text:
    sys.exit(1)
path.write_text(text.replace(old, new), encoding="utf-8")
PYEOF
  then
    warn "Could not patch openclaw.json automatically (it differs from the template)."
    warn "Add this block inside \"agents\": { \"defaults\": { ... } } manually:"
    cat <<'JSON'
      "mediaModels": {
        "image": {
          "primary": "openrouter/google/gemini-3.1-flash-image-preview",
          "timeoutMs": 180000,
          "fallbacks": ["openrouter/google/gemini-3.1-flash-image", "openrouter/openai/gpt-5.4-image-2"]
        }
      }
JSON
  else
    log "openclaw.json patched with mediaModels.image (backup kept)."
  fi
fi

# 3. Gateway restart ---------------------------------------------------------
log "Restarting the OpenClaw gateway..."
sudo -u "$APP_USER" bash -lc 'export PATH="$HOME/.npm-global/bin:$PATH"; openclaw gateway restart' \
  || warn "Gateway restart failed — check: sudo -u $APP_USER openclaw gateway status"

# 4. Verification ------------------------------------------------------------
if grep -q image_generate "$OPENCLAW_WORKSPACE/AGENTS.md"; then
  log "OK: workspace AGENTS.md has the image_generate instructions."
else
  warn "Workspace AGENTS.md still lacks the image_generate instructions."
fi
if grep -q mediaModels "$OPENCLAW_CONFIG"; then
  log "OK: openclaw.json has mediaModels.image."
else
  warn "openclaw.json still lacks mediaModels.image (see the manual snippet above)."
fi
log "Done. Ask the bot to generate a picture; if it still arrives without a photo: sudo ./manage.sh logs bot"