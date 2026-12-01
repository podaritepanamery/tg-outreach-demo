"""Запуск сервиса: python -m outreach.main"""
import asyncio
import logging
import sys

from .bot import Bot
from .config import load
from .db import DB, now_iso
from .engine import Engine
from .llm import LLM
from .tg import Pool
from .webapp import ChatApp

from aiohttp import web

log = logging.getLogger("outreach")
TICK = 30


async def run() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load()
    missing = [k for k, v in (("TG_API_ID", cfg.api_id), ("TG_API_HASH", cfg.api_hash),
                              ("BOT_TOKEN", cfg.bot_token), ("ADMIN_IDS", cfg.admin_ids),
                              ("GEMINI_API_KEY", cfg.gemini_api_key)) if not v]
    if missing:
        sys.exit("Не заполнено в .env: " + ", ".join(missing))

    db = DB(cfg.db_path)
    if not cfg.dry_run:
        returned = db.reset_dry()
        if returned:
            log.info("из режима проверки вернулись в очередь: %s", returned)
    pool = Pool(cfg, db)
    bot = Bot(cfg, db)
    engine = Engine(cfg, db, LLM(cfg.gemini_api_key, base_url=cfg.gemini_base_url, relay_secret=cfg.gemini_relay_secret), pool, bot)
    bot.engine = engine
    pool.on_incoming = engine.handle_incoming

    await bot.start()
    # мини-приложение «Чат с клиентом»: наружу через nginx (WEBAPP_URL)
    runner = web.AppRunner(ChatApp(cfg, db, engine, bot).app(), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", cfg.webapp_port).start()
    problems = await pool.start()
    for acc in db.accounts():   # для QA: какие аккаунты сервис реально подключил
        db.set_flag(f"account:{acc['id']}", "connected" if acc["id"] in pool.clients else "не подключён")
    status = (f"остановлена, запустится сама в {cfg.window_start:%H:%M} МСК (или «▶️ Запустить»)"
              if db.flag("paused", "1") == "1" else "идёт")
    await bot.admin(f"Сервис запущен. Рассылка {status}. Аккаунтов подключено: {len(pool.clients)}."
                    + ("\n⚠️ DRY_RUN=1: лидам ничего не уходит." if cfg.dry_run else "")
                    + ("\n" + "\n".join(problems) if problems else ""))
    try:
        while True:
            try:
                await engine.autostart()     # каждый день в 11:00 МСК рассылка включается сама
                await engine.tick()
                await engine.watch()
                db.set_flag("heartbeat", now_iso())   # QA видит, что цикл жив
            except Exception:
                log.exception("ошибка в цикле рассылки")
            await asyncio.sleep(TICK)
    finally:
        await pool.stop()


if __name__ == "__main__":
    asyncio.run(run())
