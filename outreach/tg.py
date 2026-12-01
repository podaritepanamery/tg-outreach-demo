"""Аккаунты-отправители (Telethon): первое сообщение, ответы лидов, проверка @SpamBot."""
import asyncio
import logging
import random
from functools import partial
from typing import Awaitable, Callable, Dict, Optional, Tuple

from telethon import TelegramClient, errors, events, functions, types

from .config import telethon_proxy
from .errors import AccountLimited, FloodWait, Skip

log = logging.getLogger(__name__)

SERVICE_IDS = {777000}   # служебные уведомления Telegram

SPAM_OK = ("no limits are currently applied", "свободен от каких-либо ограничений",
           "good news, no limits")

Incoming = Callable[..., Awaitable[None]]


def person(user) -> Dict[str, str]:
    """Имя и ник собеседника в Telegram."""
    name = " ".join(x for x in (getattr(user, "first_name", "") or "", getattr(user, "last_name", "") or "") if x)
    return {"name": name, "username": getattr(user, "username", "") or ""}


def spam_ok(text: str) -> bool:
    t = (text or "").lower()
    return any(p in t for p in SPAM_OK)


def spam_reply(msgs, after_id: int) -> str:
    """Ответ SpamBot: входящее сообщение новее нашего /start (своё «/start» не считаем ответом)."""
    for m in msgs:
        if not m.out and m.id > after_id:
            return m.raw_text or ""
    return ""


class Pool:
    def __init__(self, cfg, db):
        self.cfg, self.db = cfg, db
        self.clients: Dict[int, TelegramClient] = {}
        self.on_incoming: Optional[Incoming] = None

    def _new_client(self, session: str) -> TelegramClient:
        self.cfg.sessions_dir.mkdir(parents=True, exist_ok=True)
        return TelegramClient(str(self.cfg.sessions_dir / session), self.cfg.api_id, self.cfg.api_hash,
                              proxy=telethon_proxy())

    async def start(self) -> list:
        """Подключить все аккаунты. Возвращает список проблем для руководителя."""
        problems = []
        for acc in self.db.accounts():
            if acc["status"] == "banned":
                continue
            client = self._new_client(acc["session"])
            await client.connect()
            if not await client.is_user_authorized():
                problems.append(f"{acc['name']}: нужен вход (python -m outreach.login)")
                await client.disconnect()
                continue
            client.add_event_handler(
                partial(self._incoming, acc["id"]),
                events.NewMessage(incoming=True, func=lambda e: e.is_private))
            self.clients[acc["id"]] = client
        return problems

    async def stop(self) -> None:
        for c in self.clients.values():
            await c.disconnect()

    def _client(self, account_id: int) -> TelegramClient:
        client = self.clients.get(account_id)
        if client is None:
            raise AccountLimited("аккаунт не подключён", hours=1)
        return client

    async def _incoming(self, account_id: int, event) -> None:
        if event.sender_id in SERVICE_IDS:
            return
        sender = await event.get_sender()
        if getattr(sender, "bot", False):
            return
        if self.on_incoming:
            await self.on_incoming(account_id, event.sender_id, event.raw_text or "", event.id, person(sender))

    async def _resolve(self, client: TelegramClient, kind: str, value: str, label: str):
        if kind == "username":
            try:
                entity = await client.get_entity(value)
            except (errors.UsernameNotOccupiedError, errors.UsernameInvalidError, ValueError):
                raise Skip("юзернейм не найден")
            if not isinstance(entity, types.User):
                raise Skip("это канал или группа")
            if entity.bot:
                raise Skip("это бот")
            return entity
        result = await client(functions.contacts.ImportContactsRequest([
            types.InputPhoneContact(client_id=random.getrandbits(62), phone=value,
                                    first_name=(label or value)[:60], last_name="")
        ]))
        if not result.users:
            raise Skip("номера нет в Telegram или он скрыт")
        return result.users[0]

    async def send_first(self, account_id: int, kind: str, value: str, label: str,
                         make_text: Callable[[], Awaitable[str]]) -> Tuple[int, int, Dict[str, str]]:
        """Найти адресата и только потом получить текст (make_text) и отправить."""
        client = self._client(account_id)
        try:
            entity = await self._resolve(client, kind, value, label)
            msg = await client.send_message(entity, await make_text())
            return entity.id, msg.id, person(entity)
        except errors.FloodWaitError as e:
            raise FloodWait(e.seconds)
        except errors.PeerFloodError:
            raise AccountLimited("Telegram ограничил сообщения незнакомым (PeerFlood)", hours=72)
        except (errors.UserPrivacyRestrictedError, errors.UserIsBlockedError,
                errors.InputUserDeactivatedError, errors.YouBlockedUserError) as e:
            raise Skip(type(e).__name__)

    async def send_to_peer(self, account_id: int, peer_id: int, text: str) -> int:
        client = self._client(account_id)
        try:
            msg = await client.send_message(peer_id, text)
        except errors.FloodWaitError as e:
            raise FloodWait(e.seconds)
        return msg.id

    async def spam_status(self, account_id: int) -> Tuple[bool, str]:
        client = self._client(account_id)
        sent = await client.send_message("SpamBot", "/start")
        text = ""
        for _ in range(10):          # ждём именно ответ SpamBot на наш /start, до ~20 секунд
            await asyncio.sleep(2)
            msgs = await client.get_messages("SpamBot", limit=3)
            text = spam_reply(msgs, sent.id)
            if text:
                break
        if not text:
            raise AccountLimited("SpamBot не ответил — проверка отложена", hours=1)
        return spam_ok(text), text
