#!/usr/bin/env bash
# LootBazaar — one-command Linux VPS installer.
#
#   ./install.sh
#
# - installs Docker if missing (needs sudo/root + apt, Debian/Ubuntu)
# - generates .env with fresh secrets if none exists
# - builds + starts the stack (bot + Postgres + Redis) via docker compose
# - the starter catalog (Robux/Nitro/Premium/game currency, 30% off) is
#   seeded automatically on first boot
#
# Non-interactive use (CI / cloud-init): pass TOKEN and OWNER_ID as env vars:
#   TOKEN=123:abc OWNER_ID=987654321 ./install.sh
set -euo pipefail

cd "$(dirname "$0")"

log() { printf '\n==> %s\n' "$*"; }
die() { printf '\nERROR: %s\n' "$*" >&2; exit 1; }

# ---------------------------------------------------------------- docker ----
if ! command -v docker >/dev/null 2>&1; then
  log "Docker not found — installing…"
  [ "$(id -u)" -eq 0 ] && SUDO="" || SUDO="sudo"
  $SUDO apt-get update -qq
  $SUDO apt-get install -y -qq curl ca-certificates >/dev/null
  curl -fsSL https://get.docker.com | $SUDO sh >/dev/null
fi
docker info >/dev/null 2>&1 || die "Docker daemon is not running (or no permission: add your user to the docker group)."

# Detect compose AFTER Docker is installed. get.docker.com ships the
# `docker compose` plugin but no standalone `docker-compose` binary, so
# detecting before the install locked COMPOSE onto a missing command
# ("docker-compose: command not found") on fresh VPSes.
if docker compose version >/dev/null 2>&1; then
  COMPOSE="docker compose"
elif command -v docker-compose >/dev/null 2>&1; then
  COMPOSE="docker-compose"
else
  die "Docker is installed but compose is missing. Install the docker-compose-plugin and re-run."
fi

# ------------------------------------------------------------------- .env ----
if [ ! -f .env ]; then
  log "No .env found — generating one with fresh secrets…"
  cp .env.example .env
  gen_secret() { openssl rand -base64 32 | tr -d '\n' | tr '/+' '_-' | cut -c1-43; }
  POSTGRES_PASSWORD=$(gen_secret)
  REDIS_PASSWORD=$(gen_secret)
  SECRET_KEY=$(openssl rand -hex 32)
  ADMIN_PASSWORD=$(openssl rand -base64 18 | tr -d '\n')
  # shellcheck disable=SC2016
  sed -i \
    -e "s|^POSTGRES_PASSWORD=.*|POSTGRES_PASSWORD=${POSTGRES_PASSWORD}|" \
    -e "s|^REDIS_PASSWORD=.*|REDIS_PASSWORD=${REDIS_PASSWORD}|" \
    -e "s|^SECRET_KEY=.*|SECRET_KEY=${SECRET_KEY}|" \
    -e "s|^ADMIN_PASSWORD=.*|ADMIN_PASSWORD=${ADMIN_PASSWORD}|" \
    .env
  echo "    Generated admin panel password: $ADMIN_PASSWORD"
  echo "    (saved only here — also written to .env; keep it safe!)"
  chmod 600 .env
fi

# TOKEN / OWNER_ID: env vars win, then prompt on a TTY, then fail loudly.
set_env_var() { # key value
  if grep -q "^$1=" .env; then
    sed -i "s|^$1=.*|$1=$2|" .env
  else
    echo "$1=$2" >> .env
  fi
}
[ -n "${TOKEN:-}" ] && set_env_var TOKEN "$TOKEN"
[ -n "${OWNER_ID:-}" ] && set_env_var OWNER_ID "$OWNER_ID"

current_token=$(grep -E '^TOKEN=' .env | cut -d= -f2- || true)
current_owner=$(grep -E '^OWNER_ID=' .env | cut -d= -f2- || true)
if [ -z "$current_token" ] || [ "$current_token" = "your_bot_token_here" ]; then
  if [ -t 0 ]; then
    read -rp "Enter your Telegram bot TOKEN (from @BotFather): " current_token
    set_env_var TOKEN "$current_token"
  else
    die "TOKEN is not set. Either edit .env or run: TOKEN=... OWNER_ID=... ./install.sh"
  fi
fi
if [ -z "$current_owner" ] || [ "$current_owner" = "123456789" ]; then
  if [ -t 0 ]; then
    read -rp "Enter your Telegram user ID (OWNER_ID, from @userinfobot): " current_owner
    set_env_var OWNER_ID "$current_owner"
  else
    die "OWNER_ID is not set. Either edit .env or run: TOKEN=... OWNER_ID=... ./install.sh"
  fi
fi

# Linux volume permissions for logs/ + data/ (matches PUID/PGID defaults).
mkdir -p logs data
export PUID="${PUID:-$(id -u)}"
export PGID="${PGID:-$(id -g)}"

# ------------------------------------------------------------------- up ----
log "Building and starting LootBazaar (bot + Postgres + Redis)…"
$COMPOSE up -d --build

log "Waiting for the bot to become healthy…"
for _ in $(seq 1 30); do
  if $COMPOSE exec -T bot python -c "import urllib.request; urllib.request.urlopen('http://localhost:9090/health', timeout=3)" >/dev/null 2>&1; then
    break
  fi
  sleep 3
done

$COMPOSE ps
cat <<EOF

✅ LootBazaar is up!

   Bot:        open Telegram and send /start to your bot
   Admin web:  http://127.0.0.1:9090  (loopback only — use an SSH tunnel:
               ssh -L 9090:127.0.0.1:9090 user@your-vps, then open the URL)
   Catalog:    seeded automatically (Robux, Free Fire, BGMI UC,
               Telegram Premium, Discord Nitro — all 30% off).
               ⚠️ Replace the placeholder stock values (LB-…-REPLACE-…)
               with real codes via Admin → Goods management before selling.

   Logs:       $COMPOSE logs -f bot
   Stop:       $COMPOSE down
   Update:     git pull && $COMPOSE up -d --build

Then in .env (restart with '$COMPOSE up -d' after editing):
   CRYPTO_PAY_TOKEN   — from @send (CryptoBot) for 10-min auto invoices
   USDT_TRC20_ADDRESS + USDT_RATE — for direct wallet-address payments
   CHANNEL_URL / HELPER_ID — your news channel / support account
EOF
