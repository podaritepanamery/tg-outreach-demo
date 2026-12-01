"""QA живого сервиса: python -m outreach.qa [--notify]

Проверяет то, что тесты на подменах проверить не могут: настройки, базу Подбора,
что сервис крутится и аккаунты подключены, бота, Gemini вживую (текст и разбор ответов).
С --notify отчёт уходит руководителю в бот — заодно проверка связи с ботом.
Код выхода 0 — всё в порядке, 1 — есть проблемы.

Ничего не отправляет лидам и не трогает очередь.
"""
import asyncio
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import List, Optional

import httpx

from .classify import classify
from .compose import compose
from .config import load
from .db import DB, parse_iso
from .llm import LLM
from .podbor import load_companies
from .targets import pick_target

HEARTBEAT_MAX = timedelta(minutes=3)

# типовые ответы лидов и что с ними должно произойти
REPLY_CASES = [
    ("Да, расскажите подробнее", "manager_hot"),
    ("Откуда у вас мой номер?", "auto_where_number"),
    ("Не пишите сюда больше", "stoplist"),
]
FIRST = "Здравствуйте! Вы сейчас работаете с отзывами на Картах?"


@dataclass
class Check:
    ok: bool
    title: str
    detail: str = ""


class BotAPI:
    """HTTP Bot API: не мешает MTProto-сессии бота, которую держит сервис."""

    def __init__(self, token: str):
        self.base = f"https://api.telegram.org/bot{token}"

    async def get_me(self) -> dict:
        async with httpx.AsyncClient(timeout=15) as c:
            return (await c.get(f"{self.base}/getMe")).json()

    async def get_chat(self, chat_id: int) -> dict:
        async with httpx.AsyncClient(timeout=15) as c:
            return (await c.get(f"{self.base}/getChat", params={"chat_id": chat_id})).json()

    async def send(self, chat_id: int, text: str) -> bool:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post(f"{self.base}/sendMessage", data={"chat_id": chat_id, "text": text[:4000]})
            return bool(r.json().get("ok"))


async def run_checks(cfg, db: DB, llm, bot, now: Optional[datetime] = None) -> List[Check]:
    now = now or datetime.now(timezone.utc)
    out: List[Check] = []

    missing = [k for k, v in (("TG_API_ID", cfg.api_id), ("TG_API_HASH", cfg.api_hash),
                              ("BOT_TOKEN", cfg.bot_token), ("ADMIN_IDS", cfg.admin_ids),
                              ("GEMINI_API_KEY", cfg.gemini_api_key)) if not v]
    out.append(Check(not missing, "Настройки", "не заполнено: " + ", ".join(missing) if missing else "все ключи на месте"))

    sample = None
    try:
        companies = load_companies(cfg.podbor_db)
        reachable = sum(1 for c in companies if pick_target(c))
        sample = next((c for c in companies if c.get("negative_samples")), None)
        out.append(Check(bool(companies), "База Подбора",
                         f"компаний: {len(companies)}, с Telegram или мобильным: {reachable}"))
    except Exception as e:
        out.append(Check(False, "База Подбора", f"не открылась: {type(e).__name__}"))

    beat = parse_iso(db.flag("heartbeat"))
    if beat is None:
        out.append(Check(False, "Сервис", "не запущен (нет отметки цикла)"))
    else:
        age = now - beat
        out.append(Check(age <= HEARTBEAT_MAX, "Сервис",
                         f"последний цикл {int(age.total_seconds())} с назад"))

    accounts = db.accounts()
    if not accounts:
        out.append(Check(False, "Аккаунты", "ни одного не подключено"))
    for a in accounts:
        conn = db.flag(f"account:{a['id']}")
        ok = conn == "connected" and a["status"] != "banned"
        detail = {"connected": "подключён", "": "сервис ещё не отметил"}.get(conn, conn)
        out.append(Check(ok, f"Аккаунт {a['name']}", f"{detail}, статус {a['status']}"))

    try:
        me = await bot.get_me()
        user = (me.get("result") or {}).get("username", "")
        out.append(Check(bool(me.get("ok")), "Бот", f"@{user}" if user else str(me.get("description", "нет ответа"))))
    except Exception as e:
        out.append(Check(False, "Бот", f"нет связи: {type(e).__name__}"))

    chat = db.flag("managers_chat")
    if not chat:
        out.append(Check(False, "Группа менеджеров",
                         "не подключена: добавьте бота в группу и напишите там /bind"))
    else:
        try:
            info = await bot.get_chat(int(chat))
            title = (info.get("result") or {}).get("title", "")
            out.append(Check(bool(info.get("ok")), "Группа менеджеров",
                             (f"«{title}»" + (f", тема #{db.flag('managers_topic')}" if db.flag("managers_topic") else ""))
                             if info.get("ok") else f"бот не видит группу: {info.get('description', '')}"))
        except Exception as e:
            out.append(Check(False, "Группа менеджеров", f"нет связи: {type(e).__name__}"))

    if sample:
        try:
            text = await compose(llm, cfg.model_compose, sample)
            out.append(Check(True, "Gemini: первое сообщение", f"{sample['name']}: {text}"))
        except Exception as e:
            out.append(Check(False, "Gemini: первое сообщение", f"{type(e).__name__}: {e}"))
        wrong = []
        for reply, expected in REPLY_CASES:
            dialog = [{"direction": "out", "text": FIRST}, {"direction": "in", "text": reply}]
            try:
                got = (await classify(llm, cfg.model_classify, sample, dialog))["action"]
            except Exception as e:
                got = type(e).__name__
            if got != expected:
                wrong.append(f"«{reply}» → {got}, ждали {expected}")
        out.append(Check(not wrong, "Gemini: разбор ответов",
                         "; ".join(wrong) if wrong else f"{len(REPLY_CASES)} из {len(REPLY_CASES)} верно"))

    paused = db.flag("paused", "1") == "1"
    out.append(Check(True, "Режим",
                     f"{'остановлена' if paused else 'идёт'}, "
                     f"{'проверка (DRY_RUN=1), лидам ничего не уходит' if cfg.dry_run else 'боевой (DRY_RUN=0)'}, "
                     f"{cfg.daily_limit}/день на аккаунт, {cfg.window_start:%H:%M}–{cfg.window_end:%H:%M} МСК"))
    return out


def report(checks: List[Check]) -> str:
    bad = sum(1 for c in checks if not c.ok)
    head = "✅ QA: всё в порядке" if not bad else f"❌ QA: проблем — {bad}"
    return "\n".join([head, ""] + [f"{'✅' if c.ok else '❌'} {c.title}: {c.detail}" for c in checks])


async def main(notify: bool) -> int:
    cfg = load()
    db = DB(cfg.db_path)
    bot = BotAPI(cfg.bot_token)
    checks = await run_checks(cfg, db, LLM(cfg.gemini_api_key, base_url=cfg.gemini_base_url, relay_secret=cfg.gemini_relay_secret), bot)
    text = report(checks)
    print(text)
    if notify:
        delivered = [await bot.send(aid, text) for aid in set(cfg.admin_ids) | db.admin_ids()]
        print(f"\nОтчёт в бот: доставлен {sum(delivered)} из {len(delivered)}")
        if not all(delivered):
            return 1
    return 0 if all(c.ok for c in checks) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main("--notify" in sys.argv)))
