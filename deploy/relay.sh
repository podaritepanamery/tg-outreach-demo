#!/bin/bash
# Деплой посредника к Gemini на Cloudflare Workers.
# Список разрешённых IP берётся из RELAY_ALLOWED_IPS в .env (в git не попадает).
# Первый раз: npx wrangler@4 login (вход в Cloudflare делает владелец аккаунта).
set -e
cd "$(dirname "$0")"
IPS=$(grep -E '^RELAY_ALLOWED_IPS=' ../.env | cut -d= -f2-)
[ -n "$IPS" ] || { echo "Нет RELAY_ALLOWED_IPS в .env"; exit 1; }
printf 'name = "gemini-relay"\nmain = "gemini-relay.js"\ncompatibility_date = "2026-10-01"\nworkers_dev = true\n\n[vars]\nALLOWED_IPS = "%s"\n' "$IPS" > wrangler.local.toml
npx --yes wrangler@4 deploy -c wrangler.local.toml
