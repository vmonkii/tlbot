#!/usr/bin/env bash
# =====================================================================
# One-shot Fly.io deploy script — FREE 24/7 hosting
# =====================================================================
# Usage:
#   1. Edit the APP_NAME and REGION below
#   2. chmod +x deploy_fly.sh
#   3. ./deploy_fly.sh
#
# Prereq: flyctl installed + logged in (fly auth signup)
# =====================================================================

set -euo pipefail

# ----- EDIT THESE ---------------------------------------------------
APP_NAME="${FLY_APP_NAME:-my-trading-bot}"        # must be globally unique on Fly
REGION="${FLY_REGION:-iad}"                       # iad=Virginia, lax=LA, lhr=London, sin=Singapore
VOLUME_SIZE_GB="${FLY_VOLUME_SIZE_GB:-1}"
# --------------------------------------------------------------------

red()    { printf "\033[31m%s\033[0m\n" "$*"; }
green()  { printf "\033[32m%s\033[0m\n" "$*"; }
yellow() { printf "\033[33m%s\033[0m\n" "$*"; }
cyan()   { printf "\033[36m%s\033[0m\n" "$*"; }

# ---- Sanity checks --------------------------------------------------
if ! command -v fly >/dev/null 2>&1; then
    red "flyctl not found. Install it first:"
    echo "  curl -L https://fly.io/install.sh | sh"
    exit 1
fi

if ! fly auth whoami >/dev/null 2>&1; then
    red "Not logged in to Fly. Run: fly auth signup   (no credit card needed)"
    exit 1
fi

if [[ -z "${TELEGRAM_BOT_TOKEN:-}" ]]; then
    red "Set TELEGRAM_BOT_TOKEN in your shell first:"
    echo "  export TELEGRAM_BOT_TOKEN='123:abc-your-token'"
    exit 1
fi

if [[ -z "${CREDENTIAL_ENCRYPTION_KEY:-}" ]]; then
    red "Set CREDENTIAL_ENCRYPTION_KEY in your shell first:"
    echo "  Generate one:  python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\""
    echo "  Then:          export CREDENTIAL_ENCRYPTION_KEY='the-key-you-just-generated'"
    exit 1
fi

# ---- Update fly.toml with the chosen app name -----------------------
cyan "==> Configuring fly.toml for app '${APP_NAME}' in region '${REGION}'..."
# Use a portable sed (works on both macOS BSD sed and GNU sed)
if [[ "$(uname)" == "Darwin" ]]; then
    sed -i '' "s/^app = .*/app = \"${APP_NAME}\"/" fly.toml
    sed -i '' "s/^primary_region = .*/primary_region = \"${REGION}\"/" fly.toml
else
    sed -i "s/^app = .*/app = \"${APP_NAME}\"/" fly.toml
    sed -i "s/^primary_region = .*/primary_region = \"${REGION}\"/" fly.toml
fi

# ---- Create the app (idempotent) ------------------------------------
if fly apps list | grep -q "^${APP_NAME}\s"; then
    yellow "==> App '${APP_NAME}' already exists. Skipping create."
else
    cyan "==> Creating Fly app '${APP_NAME}'..."
    fly apps create "${APP_NAME}" --org personal
fi

# ---- Set secrets (overwrites previous values) -----------------------
cyan "==> Setting secret env vars on Fly..."
fly secrets set \
    TELEGRAM_BOT_TOKEN="${TELEGRAM_BOT_TOKEN}" \
    CREDENTIAL_ENCRYPTION_KEY="${CREDENTIAL_ENCRYPTION_KEY}" \
    --app "${APP_NAME}" \
    --stage  # stage them so they apply on next deploy

# ---- Create persistent volume (idempotent) --------------------------
if fly volumes list --app "${APP_NAME}" 2>/dev/null | grep -q "bot_data"; then
    yellow "==> Volume 'bot_data' already exists. Skipping create."
else
    cyan "==> Creating persistent volume 'bot_data' (${VOLUME_SIZE_GB}GB) in ${REGION}..."
    fly volumes create bot_data \
        --size "${VOLUME_SIZE_GB}" \
        --region "${REGION}" \
        --app "${APP_NAME}" \
        --yes
fi

# ---- Deploy ---------------------------------------------------------
cyan "==> Deploying to Fly..."
fly deploy --app "${APP_NAME}" --ha=false

# ---- Done -----------------------------------------------------------
green ""
green "============================================================"
green "  ✅ DEPLOYED! Your bot is running 24/7 on Fly.io"
green "============================================================"
echo ""
echo "  App:        ${APP_NAME}"
echo "  Region:     ${REGION}"
echo "  Dashboard:  https://fly.io/apps/${APP_NAME}"
echo ""
echo "  Live logs:  fly logs --app ${APP_NAME}"
echo "  Status:     fly status --app ${APP_NAME}"
echo "  Restart:    fly restart --app ${APP_NAME}"
echo ""
echo "  Now open Telegram and send /start to your bot."
echo ""
