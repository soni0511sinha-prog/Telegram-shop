#!/usr/bin/env bash
# Seed / refresh the LootBazaar starter catalog in the running stack.
set -euo pipefail
cd "$(dirname "$0")/.."
docker compose exec bot python -m bot.seed
