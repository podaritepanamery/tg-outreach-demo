"""Подключить аккаунт-отправитель: python -m outreach.login +905051234567 "Иван Петров"

Код из Telegram и облачный пароль вводит сам владелец аккаунта в терминале.
Сессия сохраняется в sessions/ (в git не попадает).
"""
import asyncio
import re
import sys

from telethon import TelegramClient

from .config import load, telethon_proxy
from .db import DB


async def main(phone: str, name: str) -> None:
    cfg = load()
    if not cfg.api_id or not cfg.api_hash:
        sys.exit("Нет TG_API_ID / TG_API_HASH в .env — их выдаёт my.telegram.org")
    db = DB(cfg.db_path)
    session = re.sub(r"\D", "", phone)
    cfg.sessions_dir.mkdir(parents=True, exist_ok=True)
    client = TelegramClient(str(cfg.sessions_dir / session), cfg.api_id, cfg.api_hash, proxy=telethon_proxy())
    await client.start(phone=phone)
    me = await client.get_me()
    name = name or " ".join(x for x in (me.first_name, me.last_name) if x) or phone
    account_id = db.add_account(phone, name, session)
    print(f"Готово: аккаунт #{account_id} «{name}» подключён.")
    await client.disconnect()


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit('Использование: python -m outreach.login +79991234567 "Имя в профиле"')
    asyncio.run(main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else ""))
