"""Бот для руководителя и менеджеров (Telethon, токен от @BotFather).

Руководитель: кнопки «Запустить», «Стоп», «Тест», «Импорт базы», «Аккаунты», «Статистика».
Рассылка запускается сама каждый день в 11:00 МСК; «Стоп» действует до следующего утра.
Менеджер: уведомление о лиде → «Забрать» → переписка с лидом прямо в боте → итог кнопкой.
"""
import json
import logging
from typing import Optional

import time

from telethon import Button, TelegramClient, errors, events
from telethon.tl import types

from .config import telethon_proxy
from .db import parse_iso
from .podbor import load_companies, task_id_for
from .schedule import day_start_utc
from .yougile import YouGile, sync_claim

log = logging.getLogger(__name__)

LABELS = {
    "manager_hot": "🔥 Горячий лид",
    "manager_warm": "🌤 Тёплый лид",
    "manager_question": "❓ Вопрос от компании",
    "manager_doubt": "🤔 Лид под вопросом",
}
ADMIN_BUTTONS = [["▶️ Запустить", "⏸ Стоп"], ["🧪 Тест", "📥 Импорт базы"], ["📱 Аккаунты", "📊 Статистика"]]
MAX_TG = 4000


def _cut(text: str, n: int = MAX_TG) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"


class Bot:
    def __init__(self, cfg, db, engine=None):
        self.cfg, self.db, self.engine = cfg, db, engine
        cfg.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.client = TelegramClient(str(cfg.sessions_dir / "bot"), cfg.api_id, cfg.api_hash,
                                     proxy=telethon_proxy())
        self.username = ""
        self.me_id = 0
        self._members: dict = {}          # uid -> (время проверки, участник группы?)
        self.yg: Optional[YouGile] = YouGile(cfg.yougile_key) if cfg.yougile_key else None

    async def start(self) -> None:
        await self.client.start(bot_token=self.cfg.bot_token)
        me = await self.client.get_me()
        self.username, self.me_id = me.username or "", me.id
        c = self.client
        c.add_event_handler(self.on_start, events.NewMessage(incoming=True, pattern=r"^/start", func=lambda e: e.is_private))
        c.add_event_handler(self.on_my_id, events.NewMessage(incoming=True, pattern=r"^/my_id", func=lambda e: e.is_private))
        c.add_event_handler(self.on_bind, events.NewMessage(incoming=True, pattern=r"^/bind(@\w+)?\s*$", func=lambda e: e.is_group))
        # incoming=True: свои сообщения бота (например, отчёты QA через Bot API) не считаем входящими
        c.add_event_handler(self.on_text, events.NewMessage(
            incoming=True, func=lambda e: e.is_private and not (e.raw_text or "").startswith("/")))
        c.add_event_handler(self.on_callback, events.CallbackQuery())
        c.add_event_handler(self.on_chat_action, events.ChatAction())

    def admins(self) -> set:
        """Руководители: из .env (ADMIN_IDS) и назначенные кнопкой в боте."""
        return set(self.cfg.admin_ids) | self.db.admin_ids()

    def is_admin(self, uid: int) -> bool:
        return uid in self.admins()

    def _admin_keyboard(self):
        return [[Button.text(t, resize=True) for t in row] for row in ADMIN_BUTTONS]

    def managers_topic(self) -> Optional[int]:
        """Тема (обсуждение) внутри группы с темами, куда публикуются заявки; None — обычная группа."""
        value = self.db.flag("managers_topic")
        return int(value) if value else None

    @staticmethod
    def _topic_of(event) -> Optional[int]:
        """В какой теме форума написано сообщение (None — не форум или общая тема)."""
        rt = getattr(event.message, "reply_to", None)
        if not rt or not getattr(rt, "forum_topic", False):
            return None
        return rt.reply_to_top_id or rt.reply_to_msg_id

    # ------------------------------------------------ мини-приложение «Чат»
    def chat_url(self, lead_id: int) -> str:
        """Ссылка, открывающая мини-приложение из группы (в группах кнопку web_app ставить нельзя)."""
        if not (self.username and self.cfg.webapp_url):
            return ""
        return f"https://t.me/{self.username}?startapp=lead_{lead_id}"

    def chat_button(self, lead_id: int, text: str = "Чат с клиентом"):
        """Кнопка мини-приложения для лички с ботом."""
        if not self.cfg.webapp_url:
            return None
        return types.KeyboardInlineButton(text, types.InlineButtonTypeWebView(f"{self.cfg.webapp_url}?lead={lead_id}"))

    def _group_buttons(self, lead_id: int, claimable: bool):
        row = [Button.inline("Забрать", f"claim:{lead_id}")] if claimable else []
        url = self.chat_url(lead_id)
        if url:
            row.append(Button.url("Чат с клиентом", url))
        return [row] if row else None

    def _dm_buttons(self, lead_id: int, claimable: bool):
        row = [Button.inline("Забрать", f"claim:{lead_id}")] if claimable else []
        chat = self.chat_button(lead_id)
        if chat:
            row.append(chat)
        return [row] if row else None

    async def is_group_member(self, uid: int) -> bool:
        """Состоит ли человек в группе заявок (кэш 10 минут — мини-приложение спрашивает часто)."""
        chat = self.managers_chat()
        if not chat:
            return False
        cached = self._members.get(uid)
        if cached and time.time() - cached[0] < 600:
            return cached[1]
        try:
            perms = await self.client.get_permissions(chat, uid)
            member = not getattr(perms, "has_left", False)
        except (errors.UserNotParticipantError, ValueError):
            member = False
        except Exception:
            log.exception("проверка участника группы")
            member = False
        self._members[uid] = (time.time(), member)
        return member

    def managers_chat(self) -> Optional[int]:
        """Группа менеджеров, куда публикуются лиды (подключается командой /bind в группе)."""
        value = self.db.flag("managers_chat")
        return int(value) if value else None

    async def _send(self, uid: int, text: str, **kw):
        try:
            return await self.client.send_message(uid, _cut(text), **kw)
        except Exception as e:
            log.warning("не удалось написать %s: %s", uid, e)
            return None

    @staticmethod
    async def _name(event) -> str:
        s = await event.get_sender()
        return " ".join(x for x in (getattr(s, "first_name", ""), getattr(s, "last_name", "")) if x) or str(event.sender_id)

    # -------------------------------------------------------------- тексты
    def _dialog_lines(self, target_id: int, tail: int = 0) -> str:
        msgs = self.db.dialog(target_id)
        if tail:
            msgs = msgs[-tail:]
        who = {"in": "Они", "out": "Мы", "auto": "Мы", "manager": "Мы"}
        return "\n".join(f"{who.get(m['direction'], '?')}: {_cut(m['text'], 400)}" for m in msgs)

    def _card(self, lead) -> str:
        t = self.db.target(lead["target_id"])
        c = json.loads(t["payload"])
        place = f", {c['city']}" if c.get("city") else ""
        return "\n".join([
            LABELS.get(lead["action"], "Лид"), "",
            f"{t['company_name']}{place}",
            f"Рейтинг {c.get('rating')}, плохих отзывов {c.get('negative_count', 0)}",
            f"Почему: {lead['reason']}", "",
            "Переписка:", self._dialog_lines(t["id"], tail=6),
        ])

    @staticmethod
    def _outcome_buttons(lead_id: int):
        return [
            [Button.inline("🤝 Встреча назначена", f"out:{lead_id}:meeting")],
            [Button.inline("⏰ Через 3 дня", f"out:{lead_id}:later3"),
             Button.inline("⏰ Через неделю", f"out:{lead_id}:later7")],
            [Button.inline("🚫 Не лид", f"out:{lead_id}:not_lead")],
        ]

    def _mode_line(self) -> str:
        cfg = self.cfg
        line = (f"Окно {cfg.window_start:%H:%M}–{cfg.window_end:%H:%M} МСК, "
                f"{cfg.daily_limit} сообщений в день на аккаунт.")
        if cfg.dry_run:
            line += "\n⚠️ Режим проверки (DRY_RUN=1): лидам ничего не уходит, тексты приходят сюда."
        return line

    # ----------------------------------------------------- команды и текст
    async def on_my_id(self, event) -> None:
        await event.reply(f"Ваш Telegram ID: {event.sender_id}")

    async def on_start(self, event) -> None:
        uid, name = event.sender_id, await self._name(event)
        if self.is_admin(uid):
            self.db.add_manager(uid, name, active=1)
            self.db.set_manager_active(uid, 1)
            paused = self.db.flag("paused", "1") == "1"
            await event.reply(f"Пульт рассылки. Сейчас: {'остановлена' if paused else 'идёт'}.\n"
                              f"{self._mode_line()}",
                              buttons=self._admin_keyboard())
            return
        m = self.db.manager(uid)
        if m and m["active"]:
            await event.reply("Здесь будет переписка с вашими лидами. Новые лиды публикуются "
                              "в группе менеджеров, берите их кнопкой «Забрать».")
            await self._deliver_pending(uid)
            return
        sender = await event.get_sender()
        nick = f" @{sender.username}" if getattr(sender, "username", None) else ""
        log.info("/start от %s%s (%s)", name, nick, uid)
        for aid in self.admins():
            await self._send(aid, f"👤 Боту написал(а) {name}{nick}, ID {uid}.", buttons=[[
                Button.inline("Дать права руководителя", f"adm:{uid}")]])
        await event.reply("Лиды публикуются в группе менеджеров. Нажмите «Забрать» под лидом — "
                          "переписка с компанией продолжится здесь.")

    async def on_bind(self, event) -> None:
        """/bind в группе от руководителя: сюда будут приходить лиды."""
        log.info("/bind в чате %s от %s", event.chat_id, event.sender_id)
        topic = self._topic_of(event)
        if self.is_admin(event.sender_id):
            await self._bind(event.chat_id, topic)
            return
        chat = await event.get_chat()
        title = getattr(chat, "title", "") or str(event.chat_id)
        name = await self._name(event)
        for aid in self.admins():
            await self._send(aid, f"{name} просит присылать заявки в группу «{title}». Подключить?", buttons=[[
                Button.inline("Да, заявки сюда", f"bind:{event.chat_id}:{topic or 0}")]])
        await event.reply("Запрос отправлен руководителю: после подтверждения заявки будут приходить сюда.")

    async def _bind(self, chat_id: int, topic: Optional[int] = None) -> None:
        self.db.set_flag("managers_chat", str(chat_id))
        self.db.set_flag("managers_topic", str(topic) if topic else "")
        await self._send(chat_id, "Подключено: сюда будут приходить заявки — компании, которые "
                                  "ответили с интересом. Под заявкой кнопка «Забрать». Каждому менеджеру "
                                  f"один раз открыть @{self.username} и нажать /start — там будет переписка "
                                  "с его заявками.", reply_to=topic)

    async def on_chat_action(self, event) -> None:
        """Бота добавили в группу: руководитель добавил — подключаем сразу, иначе спрашиваем руководителей."""
        log.info("событие в чате %s: added=%s joined=%s created=%s users=%s",
                 event.chat_id, event.user_added, event.user_joined, event.created, event.user_ids)
        if not (event.user_added or event.user_joined or event.created):
            return
        if self.me_id not in (event.user_ids or []):
            return
        adder = event.action_message.sender_id if event.action_message else None
        chat = await event.get_chat()
        title = getattr(chat, "title", "") or str(event.chat_id)
        if adder and self.is_admin(adder):
            await self._bind(event.chat_id)
            await self.admin(f"Группа «{title}» подключена: заявки будут приходить туда.")
            return
        for aid in self.admins():
            await self._send(aid, f"Бота добавили в группу «{title}». Присылать заявки туда?", buttons=[[
                Button.inline("Да, заявки сюда", f"bind:{event.chat_id}")]])

    async def _deliver_pending(self, uid: int) -> None:
        """Лиды, которые менеджер забрал, пока бот не мог ему написать."""
        for lead in self.db.leads_of_manager(uid):
            t = self.db.target(lead["target_id"])
            msg = await self._send(uid, f"«{t['company_name']}» — ваш лид.\n\n{self._dialog_lines(t['id'])}\n\n"
                                        "Переписка — в чате с клиентом, история сохраняется.",
                                   buttons=([[c]] if (c := self.chat_button(lead["id"])) else [])
                                   + self._outcome_buttons(lead["id"]))
            if msg:
                self.db.add_relay(uid, msg.id, lead["id"])
                self.db.set_current_lead(uid, lead["id"])

    async def on_text(self, event) -> None:
        uid, text = event.sender_id, (event.raw_text or "").strip()
        if not text:
            return
        if self.is_admin(uid) and await self._admin_action(event, text):
            return
        m = self.db.manager(uid)
        if not m or not m["active"]:
            await event.reply("Нажмите /start.")
            return
        lead_id = self.db.relay_lead(uid, event.reply_to_msg_id) if event.is_reply else None
        lead_id = lead_id or m["current_lead"]
        if not lead_id:
            await event.reply("Нет активного лида. Нажмите «Забрать» в уведомлении о лиде.")
            return
        await event.reply(await self.engine.send_from_manager(lead_id, uid, text))

    async def _admin_action(self, event, text: str) -> bool:
        db, cfg, engine = self.db, self.cfg, self.engine
        if text == "▶️ Запустить":
            db.set_flag("paused", "0")
            await event.reply(f"Рассылка запущена.\n{self._mode_line()}")
        elif text == "⏸ Стоп":
            engine.stop_until_tomorrow()
            await event.reply(f"Рассылка остановлена до завтра, в {cfg.window_start:%H:%M} МСК запустится сама. "
                              "Ответы лидов продолжают приходить.")
        elif text == "🧪 Тест":
            await event.reply("Готовлю 5 сообщений для следующих компаний очереди, ничего не отправляю…")
            items = await engine.preview(5)
            if not items:
                await event.reply("Очередь пуста. Сначала «📥 Импорт базы».")
            for it in items:
                await event.reply(f"{it['company']} → {it['to']}\n\n{it['text']}")
        elif text == "📥 Импорт базы":
            try:
                companies = load_companies(cfg.podbor_db)
            except Exception as e:
                await event.reply(f"Не открылась база Подбора ({cfg.podbor_db}): {type(e).__name__}")
                return True
            stats = engine.import_companies(companies)
            lines = [f"Компаний в Подборе: {len(companies)}"] + [f"{k}: {v}" for k, v in stats.most_common()]
            await event.reply("\n".join(lines))
        elif text == "📱 Аккаунты":
            await event.reply(self._accounts_text())
        elif text == "📊 Статистика":
            await event.reply(self._stats_text())
        else:
            return False
        return True

    def _accounts_text(self) -> str:
        now = self.engine.clock()
        since = day_start_utc(now, self.cfg.tz)
        rows = self.db.accounts()
        if not rows:
            return "Аккаунтов нет. Подключить: python -m outreach.login +79… \"Имя\""
        out = []
        for a in rows:
            status = {"active": "работает", "paused": "пауза", "banned": "заблокирован"}.get(a["status"], a["status"])
            line = f"{a['name']} ({a['phone']}): {status}, сегодня {self.db.sent_today(a['id'], since)}"
            until = parse_iso(a["paused_until"])
            if a["status"] == "paused" and until:
                line += f", до {until.astimezone(self.cfg.tz):%d.%m %H:%M} МСК"
            if a["note"]:
                line += f" — {a['note']}"
            out.append(line)
        return "\n".join(out)

    def _stats_text(self) -> str:
        names = {"new": "в очереди", "sent": "написали", "dry": "проверка (не отправлено)",
                 "replied": "ответили", "skipped": "пропущено", "stop": "стоп-лист", "ignored": "автоответ"}
        t = self.db.target_counts()
        lines = ["Компании:"] + [f"  {names.get(k, k)}: {v}" for k, v in sorted(t.items())]
        leads = {"waiting": "ждут «Забрать»", "claimed": "в работе", "meeting": "встреча",
                 "later": "отложены", "not_lead": "не лид"}
        lc = self.db.lead_counts()
        if lc:
            lines += ["Лиды:"] + [f"  {leads.get(k, k)}: {v}" for k, v in lc.items()]
        return "\n".join(lines)

    # ------------------------------------------------------------- кнопки
    async def on_callback(self, event) -> None:
        data = event.data.decode()
        uid = event.sender_id
        kind, _, rest = data.partition(":")
        if kind == "bind" and self.is_admin(uid):
            chat_id, _, topic = rest.partition(":")
            await self._bind(int(chat_id), int(topic) if topic and topic != "0" else None)
            await event.edit("✅ Группа подключена для заявок.")
        elif kind == "adm" and self.is_admin(uid):
            await self._grant_admin(event, int(rest))
        elif kind == "claim":
            await self._claim(event, uid, int(rest))
        elif kind == "out":
            lead_id, _, what = rest.partition(":")
            result = self.engine.outcome(int(lead_id), uid, what)
            await event.answer(result)
            await self._send(uid, result)
            if what == "not_lead":
                await event.edit(buttons=None)
        else:
            await event.answer()

    async def _claim(self, event, uid: int, lead_id: int) -> None:
        in_group = self.managers_chat() is not None and event.chat_id == self.managers_chat()
        ok, who = await self.claim_by(uid, await self._name(event), lead_id, register=in_group)
        if ok is None:
            await event.answer("Вы не в списке менеджеров.", alert=True)
        elif not ok:
            await event.answer(f"Уже забрал(а) {who}.", alert=True)
        else:
            await event.answer("Заявка ваша. Нажмите «Чат с клиентом».")

    async def claim_by(self, uid: int, name: str, lead_id: int, register: bool = True):
        """Забрать заявку (кнопка в группе или мини-приложение).
        (True, имя) — забрал; (False, кто забрал раньше); (None, "") — не менеджер."""
        m = self.db.manager(uid)
        if register and (not m or not m["active"]):
            # в группе заявок состоят только свои: участник группы — менеджер
            self.db.add_manager(uid, name, active=1)
            self.db.set_manager_active(uid, 1)
            m = self.db.manager(uid)
        if not m or not m["active"]:
            return None, ""
        if not self.engine.claim(lead_id, uid):
            lead = self.db.lead(lead_id)
            who = self.db.manager(lead["manager_id"]) if lead and lead["manager_id"] else None
            return False, who["name"] if who else "другой менеджер"
        lead = self.db.lead(lead_id)
        card = self._card(lead)
        group = self.managers_chat()
        for n in self.db.notifications(lead_id):
            in_group = n["manager_id"] == group
            mark = "✅ Вы забрали эту заявку." if n["manager_id"] == uid else f"✅ Забрал(а): {m['name']}"
            buttons = self._group_buttons(lead_id, False) if in_group else self._dm_buttons(lead_id, False)
            try:
                await self.client.edit_message(n["manager_id"], n["msg_id"], _cut(f"{card}\n\n{mark}"),
                                               buttons=buttons)
            except Exception:
                log.exception("не удалось обновить уведомление")
        t = self.db.target(lead["target_id"])
        acc = self.db.account(t["account_id"])
        chat = self.chat_button(lead_id, "Открыть чат с клиентом")
        msg = await self._send(
            uid,
            f"«{t['company_name']}» — ваша заявка.\n\n{self._dialog_lines(t['id'])}\n\n"
            f"Переписка — в чате с клиентом: сообщения уходят от аккаунта «{acc['name'] if acc else '?'}», "
            "история сохраняется. Ответы клиента будут приходить сюда.",
            buttons=([[chat]] if chat else []) + self._outcome_buttons(lead_id))
        if msg:
            self.db.add_relay(uid, msg.id, lead_id)
        elif group:
            # бот не может написать первым, пока менеджер сам не открыл с ним чат
            await self._send(group, f"{m['name']}, откройте @{self.username} и нажмите /start — "
                                    f"туда будут приходить ответы «{t['company_name']}».",
                             reply_to=self.managers_topic())
        await self._yougile(lead, m, t)
        return True, m["name"]

    async def _yougile(self, lead, manager, t) -> None:
        if not self.yg:
            return
        company = json.loads(t["payload"])
        task_id = (lead["yougile_task_id"] or task_id_for(self.cfg.podbor_db, t["company_id"])
                   or company.get("yougile_task_id", ""))
        try:
            res = await sync_claim(self.yg, self.cfg, manager, company, self._dialog_lines(t["id"]), task_id)
        except Exception as e:
            log.exception("YouGile")
            await self._send(manager["tg_user_id"],
                             f"YouGile: не получилось ({type(e).__name__}). Заведите сделку вручную.")
            return
        if res["task_id"]:
            self.db.set_lead_task(lead["id"], res["task_id"])
        if res["yougile_id"] and not manager["yougile_id"]:
            self.db.set_manager_yougile_id(manager["tg_user_id"], res["yougile_id"])
        await self._send(manager["tg_user_id"], f"YouGile: {res['note']}.")

    # ------------------------------------------- уведомления (для движка)
    async def _grant_admin(self, event, new_id: int) -> None:
        try:
            ent = await self.client.get_entity(new_id)
            name = " ".join(x for x in (ent.first_name, ent.last_name) if x) or str(new_id)
        except Exception:
            name = str(new_id)
        self.db.add_admin(new_id, name)
        self.db.add_manager(new_id, name, active=1)
        self.db.set_manager_active(new_id, 1)
        await event.edit(f"✅ {name} ({new_id}) — руководитель.")
        await self._send(new_id, "Вам выданы права руководителя. Пульт рассылки — кнопки ниже.",
                         buttons=self._admin_keyboard())

    async def admin(self, text: str) -> None:
        for aid in self.admins():
            await self._send(aid, text)

    async def preview(self, target, account, text: str) -> None:
        await self.admin(f"🧪 Проверка, не отправлено\n{account['name']} → {target['company_name']} "
                         f"({target['value']})\n\n{text}")

    async def _post_claim(self, lead_id: int, text: str) -> bool:
        """Опубликовать лида с кнопкой «Забрать»: в группу менеджеров, а без группы — каждому в личку."""
        chat = self.managers_chat()
        if chat:
            msg = await self._send(chat, text, buttons=self._group_buttons(lead_id, True),
                                   reply_to=self.managers_topic())
            if msg:
                self.db.add_notification(lead_id, chat, msg.id)
                return True
            await self.admin("⚠️ Не получилось написать в группу менеджеров — бот удалён из группы? "
                             "Добавьте его обратно и напишите в группе /bind.")
        sent = False
        for m in self.db.active_managers():
            msg = await self._send(m["tg_user_id"], text, buttons=self._dm_buttons(lead_id, True))
            if msg:
                self.db.add_notification(lead_id, m["tg_user_id"], msg.id)
                sent = True
        return sent

    async def new_lead(self, lead_id: int) -> None:
        card = self._card(self.db.lead(lead_id))
        if not await self._post_claim(lead_id, card):
            await self.admin("Пришёл лид, но группа менеджеров не подключена (/bind в группе).\n\n" + card)

    async def relay_to_manager(self, lead_id: int, text: str) -> None:
        lead = self.db.lead(lead_id)
        t = self.db.target(lead["target_id"])
        chat = self.chat_button(lead["id"], "Ответить в чате")
        msg = await self._send(lead["manager_id"], f"«{t['company_name']}»: {text}",
                               buttons=[[chat]] if chat else None)
        if msg:
            self.db.add_relay(lead["manager_id"], msg.id, lead_id)

    async def escalate(self, lead_id: int) -> None:
        lead = self.db.lead(lead_id)
        t = self.db.target(lead["target_id"])
        note = f"⏰ Лид «{t['company_name']}» ждёт уже {self.cfg.claim_timeout_min} минут."
        await self._post_claim(lead_id, note)
        await self.admin(note + " Никто из менеджеров его не забрал.")

    async def remind(self, lead_id: int) -> None:
        lead = self.db.lead(lead_id)
        t = self.db.target(lead["target_id"])
        msg = await self._send(lead["manager_id"],
                               f"⏰ Пора вернуться к «{t['company_name']}».\n\n{self._dialog_lines(t['id'], tail=4)}",
                               buttons=([[c]] if (c := self.chat_button(lead_id)) else []) + self._outcome_buttons(lead_id))
        if msg:
            self.db.add_relay(lead["manager_id"], msg.id, lead_id)

    async def digest(self, rows) -> None:
        if not rows:
            return
        lines = [f"Отказы за сегодня ({len(rows)}). Проверьте, нет ли среди них лида:"]
        lines += [f"• {r['company_name']}: {r['reason']}" for r in rows[:40]]
        await self.admin("\n".join(lines))
