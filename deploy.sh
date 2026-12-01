#!/bin/bash
# Деплой на сервер: код по rsync -> пересборка контейнера.
#
#   ./deploy.sh           — обновить код (настройки, сессии и база на сервере не трогаются)
#   ./deploy.sh --first   — первый перенос: ещё .env, сессии Telegram и база рассылки с Мака.
#                           Сервис на Маке перед этим должен быть остановлен: одна и та же
#                           сессия Telegram в двух местах сразу — Telegram может сбросить вход.
#
# Адрес сервера — DEPLOY_SERVER в .env (в git не попадает).
set -e
cd "$(dirname "$0")"

SERVER="${DEPLOY_SERVER:-$(grep -E '^DEPLOY_SERVER=' .env 2>/dev/null | cut -d= -f2-)}"
[ -n "$SERVER" ] || { echo "Нет DEPLOY_SERVER в .env"; exit 1; }
APP_DIR="/opt/tg-outreach"
SSH="ssh -o BatchMode=yes $SERVER"

$SSH "mkdir -p $APP_DIR/data $APP_DIR/sessions && chmod 700 $APP_DIR/sessions"

echo "→ копирую код"
rsync -az --delete \
  --exclude '.venv' --exclude 'data' --exclude 'sessions' --exclude '.env' --exclude '.env.bak*' --exclude '.git' \
  --exclude '__pycache__' --exclude '.pytest_cache' \
  ./ "$SERVER:$APP_DIR/"

if [ "$1" = "--first" ]; then
  if pgrep -f "outreach.main" >/dev/null; then
    echo "Сервис ещё работает на Маке — остановите его и повторите."; exit 1
  fi
  echo "→ переношу .env, сессии Telegram и базу рассылки"
  rsync -az .env "$SERVER:$APP_DIR/.env"
  rsync -az sessions/ "$SERVER:$APP_DIR/sessions/"
  rsync -az data/ "$SERVER:$APP_DIR/data/"
  $SSH "chmod 600 $APP_DIR/.env $APP_DIR/sessions/*"
fi

echo "→ пересобираю контейнер"
$SSH "cd $APP_DIR && docker compose up -d --build 2>&1 | tail -3"
$SSH "docker builder prune -f --filter until=24h 2>&1 | tail -1"

echo "→ проверяю"
$SSH 'sleep 15; docker ps --filter name=tg-outreach --format "   контейнер: {{.Status}}"; docker logs --tail 8 tg-outreach 2>&1 | sed "s/^/   /"'

echo "→ QA живого сервиса (отчёт уходит руководителю в бот)"
$SSH "docker exec tg-outreach python -m outreach.qa --notify" | sed "s/^/   /"
status=${PIPESTATUS[0]}
[ "$status" = "0" ] && echo "✓ готово" || { echo "✗ QA нашёл проблемы — см. отчёт выше"; exit 1; }
