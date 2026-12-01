"""Движок рассылки: очередь, расписание, отправка, разбор ответов, лиды и менеджеры.

Telegram и бот подключаются снаружи (pool и notifier), поэтому вся логика проверяется
тестами без настоящих аккаунтов.
"""
import asyncio
import json
import logging
import random
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional


from .classify import WHERE_NUMBER_REPLY, classify
from .compose import compose
from .db import DB, parse_iso
from .errors import AccountLimited, FloodWait, Skip
from .llm import LLMUnavailable, Refused
from .schedule import daily_slots, day_start_utc, in_window, local_day
from .targets import pick_target

log = logging.getLogger(__name__)

SEND_ATTEMPTS = 5                     # сколько компаний пробуем за слот, если написать некому
STALE_SLOT = timedelta(minutes=30)     # пропущенные слоты не догоняем пачкой
SPAM_PAUSE = timedelta(days=7)
ACTIVE_LEAD = ("claimed", "meeting", "later")


def autostart_key(day) -> str:
    return f"autostart:{day}"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Engine:
    def __init__(self, cfg, db: DB, llm, pool, notifier,
                 rng: Optional[random.Random] = None,
                 clock: Callable[[], datetime] = utcnow,
                 debounce_sec: float = 45.0):
        self.cfg, self.db, self.llm, self.pool, self.notifier = cfg, db, llm, pool, notifier
        self.rng = rng or random.Random()
        self.clock = clock
        self.debounce_sec = debounce_sec
        self._pending: Dict[int, asyncio.Task] = {}

    # ------------------------------------------------------------- база
    def import_companies(self, companies: List[Dict[str, Any]]) -> Counter:
        """Добавить компании Подбора в очередь. Один контакт — одно сообщение (филиалы не дублируем)."""
        stats: Counter = Counter()
        known = self.db.known_values()
        for c in companies:
            if c.get("status") == "sent":
                stats["уже в CRM — их обзванивают менеджеры"] += 1
                continue
            target = pick_target(c)
            if not target:
                stats["нет Telegram и мобильного"] += 1
                continue
            kind, value = target
            if value in known:
                stats["тот же контакт уже в очереди"] += 1
                continue
            if self.db.is_stopped(value) or self.db.is_stopped(c["company_id"]):
                stats["в стоп-листе"] += 1
                continue
            if self.db.upsert_target(c["company_id"], c["name"], kind, value, c):
                stats["добавлено"] += 1
                known.add(value)
            else:
                stats["уже была в очереди"] += 1
        return stats

    async def preview(self, n: int = 5) -> List[Dict[str, str]]:
        """«Тест»: тексты для следующих компаний очереди, без отправки и без изменения очереди."""
        out = []
        for t in self.db.next_targets(n):
            company = json.loads(t["payload"])
            try:
                text = await compose(self.llm, self.cfg.model_compose, company)
            except (Refused, ValueError, LLMUnavailable) as e:
                text = f"(не получилось: {e})"
            out.append({"company": t["company_name"], "to": t["value"], "text": text})
        return out

    # -------------------------------------------------------- автозапуск
    async def autostart(self) -> None:
        """Каждый день в начале окна (11:00 МСК) рассылка запускается сама, даже если вчера
        нажали «Стоп», и руководителю приходит сводка: кто сегодня пишет, кто на паузе и почему.

        Паузы аккаунтов (PeerFlood, @SpamBot, FloodWait) автозапуск НЕ снимает: они защищают
        аккаунт от блокировки и заканчиваются сами.
        """
        now = self.clock()
        local = now.astimezone(self.cfg.tz)
        key = autostart_key(local.date())
        if local.time() < self.cfg.window_start or self.db.flag(key):
            return
        self.db.set_flag(key, "1")
        if local.time() >= self.cfg.window_end:
            return              # сервис включили уже после окна: запустимся завтра
        was_stopped = self.db.flag("paused", "1") == "1"
        self.db.set_flag("paused", "0")
        await self.notifier.admin(self.morning_text(now, was_stopped))

    def morning_text(self, now: datetime, was_stopped: bool = False) -> str:
        cfg = self.cfg
        head = f"▶️ {now.astimezone(cfg.tz):%H:%M} МСК: рассылка запущена автоматически"
        head += " (вчера стояла на «Стоп»)." if was_stopped else "."
        lines = [head, f"В очереди компаний: {self.db.target_counts().get('new', 0)}."]
        writing = 0
        for acc in self.db.accounts():
            if acc["status"] == "banned":
                lines.append(f"• {acc['name']}: заблокирован, не пишет.")
                continue
            until = parse_iso(acc["paused_until"])
            if acc["status"] == "paused" and until and until > now:
                lines.append(f"• {acc['name']}: на паузе до {until.astimezone(cfg.tz):%d.%m %H:%M} МСК"
                             f" ({acc['note'] or 'без причины'}). После паузы продолжит сам.")
                continue
            writing += 1
            lines.append(f"• {acc['name']}: сегодня до {acc['daily_limit'] or cfg.daily_limit} сообщений, "
                         f"{cfg.window_start:%H:%M}–{cfg.window_end:%H:%M} МСК.")
        if not writing:
            lines.append("Сейчас ни один аккаунт не пишет.")
        if cfg.dry_run:
            lines.append("⚠️ DRY_RUN=1: лидам ничего не уходит.")
        return "\n".join(lines)

    def stop_until_tomorrow(self) -> None:
        """«Стоп»: до следующего автозапуска. Сегодняшний автозапуск, если он ещё впереди, отменяется."""
        self.db.set_flag("paused", "1")
        self.db.set_flag(autostart_key(self.clock().astimezone(self.cfg.tz).date()), "stopped")

    # -------------------------------------------------------- отправка
    async def tick(self) -> None:
        now = self.clock()
        if self.db.flag("paused", "1") == "1":
            return
        cfg = self.cfg
        if not in_window(now, cfg.window_start, cfg.window_end, cfg.tz):
            return
        day = local_day(now, cfg.tz)
        for acc in self.db.accounts():
            if acc["status"] == "banned":
                continue
            if acc["status"] == "paused":
                until = parse_iso(acc["paused_until"])
                if until and until > now:
                    continue
                self.db.set_account_status(acc["id"], "active", "пауза закончилась")
                await self.notifier.admin(f"Аккаунт {acc['name']}: пауза закончилась, отправка продолжается.")
            if not self.db.plan(acc["id"], day.isoformat()):
                n = acc["daily_limit"] or cfg.daily_limit
                self.db.save_plan(acc["id"], day.isoformat(),
                                  daily_slots(day, n, cfg.window_start, cfg.window_end, cfg.tz,
                                              self.rng, cfg.min_gap_min))
            due = self.db.due_slots(acc["id"], now)
            if not due:
                continue
            if not await self._spam_check(acc, day.isoformat()):
                continue
            *stale, current = due
            for s in stale:
                self.db.close_slot(s["id"], 2)
            if now - parse_iso(current["slot_at"]) > STALE_SLOT:
                self.db.close_slot(current["id"], 2)
                continue
            await self.send_one(acc)
            self.db.close_slot(current["id"], 1)

    async def _spam_check(self, acc, day: str) -> bool:
        """Раз в день перед первой отправкой спросить @SpamBot. Ограничение — аккаунт на паузу."""
        key = f"spamcheck:{acc['id']}:{day}"
        state = self.db.flag(key)
        if state:
            return state == "ok"
        if self.cfg.dry_run:
            return True          # в режиме проверки не пишем в @SpamBot и не отмечаем день проверенным
        try:
            ok, text = await self.pool.spam_status(acc["id"])
        except AccountLimited as e:
            # SpamBot молчит или аккаунт не подключён — короткая пауза, чтобы не дёргать каждые 30 секунд
            self.db.pause_account(acc["id"], self.clock() + timedelta(hours=e.hours), str(e))
            await self.notifier.admin(f"Аккаунт {acc['name']}: {e}")
            return False
        self.db.set_flag(key, "ok" if ok else "limited")
        if not ok:
            self.db.pause_account(acc["id"], self.clock() + SPAM_PAUSE, "ограничение @SpamBot")
            await self.notifier.admin(
                f"⚠️ Аккаунт {acc['name']} под ограничением @SpamBot, холодные сообщения на паузе 7 дней.\n\n"
                f"Ответ SpamBot: {text[:500]}")
        return ok

    async def send_one(self, acc) -> Optional[int]:
        """Одно первое сообщение с аккаунта. До 5 попыток, если компании написать нельзя.

        Сначала проверяем, есть ли кому писать (Telegram), и только потом просим Gemini
        написать текст: на пропущенные компании бесплатный лимит не тратится.
        """
        for _ in range(SEND_ATTEMPTS):
            rows = self.db.next_targets(1)
            if not rows:
                await self._base_empty()
                return None
            t = rows[0]
            company = json.loads(t["payload"])
            self.db.mark_target(t["id"], "sending", account_id=acc["id"])
            written: Dict[str, str] = {}

            async def make_text() -> str:
                written["text"] = await compose(self.llm, self.cfg.model_compose, company)
                return written["text"]

            try:
                if self.cfg.dry_run:          # в режиме проверки Telegram не трогаем вовсе
                    await make_text()
                    self.db.add_message(t["id"], acc["id"], "dry", written["text"])
                    self.db.mark_target(t["id"], "dry", account_id=acc["id"])
                    await self.notifier.preview(t, acc, written["text"])
                    return t["id"]
                peer_id, msg_id, who = await self.pool.send_first(acc["id"], t["kind"], t["value"],
                                                                  t["company_name"], make_text)
            except Skip as e:
                self.db.mark_target(t["id"], "skipped", str(e))
                continue
            except (Refused, ValueError) as e:
                self.db.mark_target(t["id"], "skipped", f"текст: {e}")
                continue
            except LLMUnavailable as e:
                self.db.mark_target(t["id"], "new")
                await self.notifier.admin(f"Отправка пропущена: {e}")
                return None
            except FloodWait as e:
                self.db.mark_target(t["id"], "new")
                self.db.pause_account(acc["id"], self.clock() + timedelta(seconds=e.seconds + 60), str(e))
                return None
            except AccountLimited as e:
                self.db.mark_target(t["id"], "new")
                self.db.pause_account(acc["id"], self.clock() + timedelta(hours=e.hours), str(e))
                await self.notifier.admin(f"⚠️ Аккаунт {acc['name']}: {e}. Пауза {e.hours} ч.")
                return None
            self.db.mark_target(t["id"], "sent", account_id=acc["id"], peer_id=peer_id, sent=True)
            self.db.set_peer_info(t["id"], who.get("name", ""), who.get("username", ""))
            self.db.add_message(t["id"], acc["id"], "out", written["text"], msg_id)
            return t["id"]
        return None

    async def _base_empty(self) -> None:
        key = f"empty:{local_day(self.clock(), self.cfg.tz)}"
        if not self.db.flag(key):
            self.db.set_flag(key, "1")
            await self.notifier.admin("Очередь компаний закончилась. Загрузите базу: «📥 Импорт базы».")

    # ---------------------------------------------------------- ответы
    async def handle_incoming(self, account_id: int, peer_id: int, text: str, msg_id: int,
                              who: Optional[Dict[str, str]] = None) -> None:
        t = self.db.target_by_peer(account_id, peer_id)
        if not t:
            return                                 # чат не из рассылки (свои, прогрев)
        if who:
            self.db.set_peer_info(t["id"], who.get("name", ""), who.get("username", ""))
        self.db.add_message(t["id"], account_id, "in", text, msg_id)
        lead = self.db.lead_for_target(t["id"])
        if lead:
            if lead["state"] in ACTIVE_LEAD:
                await self.notifier.relay_to_manager(lead["id"], text)
            return                                 # ждёт «Забрать» или «не лид» — диалог покажем целиком
        if t["status"] in ("stop", "ignored"):
            return
        self.db.mark_target(t["id"], "replied")
        if self.debounce_sec <= 0:
            await self.classify_target(t["id"])
            return
        # несколько сообщений подряд разбираем одним решением
        old = self._pending.pop(t["id"], None)
        if old:
            old.cancel()
        self._pending[t["id"]] = asyncio.create_task(self._delayed_classify(t["id"]))

    async def _delayed_classify(self, target_id: int) -> None:
        try:
            await asyncio.sleep(self.debounce_sec)
            self._pending.pop(target_id, None)
            await self.classify_target(target_id)
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("разбор ответа упал")

    async def classify_target(self, target_id: int) -> Dict[str, Any]:
        t = self.db.target(target_id)
        company = json.loads(t["payload"])
        dialog = [dict(m) for m in self.db.dialog(target_id)]
        try:
            res = await classify(self.llm, self.cfg.model_classify, company, dialog)
        except (Refused, ValueError, LLMUnavailable) as e:
            # не теряем лида: ИИ не смог — решает человек
            res = {"label": "question", "question_kind": "other", "confidence": 0.0,
                   "reason": f"ИИ не смог разобрать ответ ({type(e).__name__})", "remind_days": 0,
                   "action": "manager_doubt"}
        action = res["action"]
        if action == "auto_where_number" and any(m["direction"] == "auto" for m in dialog):
            action = "manager_question"            # второй раз заготовкой не отвечаем
        self.db.add_decision(target_id, res["label"], res.get("question_kind", ""), res["confidence"],
                             res["reason"], action, self.cfg.model_classify)

        if action.startswith("manager_"):
            reason = res["reason"]
            if res["label"] == "warm" and res.get("remind_days"):
                reason += f" (просит вернуться через {res['remind_days']} дн.)"
            lead_id = self.db.create_lead(target_id, action, reason)
            if lead_id:
                await self.notifier.new_lead(lead_id)
        elif action == "auto_where_number":
            msg_id = None
            if not self.cfg.dry_run:
                msg_id = await self.pool.send_to_peer(t["account_id"], t["peer_id"], WHERE_NUMBER_REPLY)
            self.db.add_message(target_id, t["account_id"], "auto", WHERE_NUMBER_REPLY, msg_id)
        elif action == "stoplist":
            self.db.add_stop(t["value"], "отказ")
            self.db.add_stop(t["company_id"], "отказ")
            self.db.mark_target(target_id, "stop", res["reason"])
        else:
            self.db.mark_target(target_id, "ignored", res["reason"])
        res["action"] = action
        return res

    # ------------------------------------------------------- менеджеры
    def claim(self, lead_id: int, manager_id: int) -> bool:
        ok = self.db.claim_lead(lead_id, manager_id)
        if ok:
            self.db.set_current_lead(manager_id, lead_id)
        return ok

    async def send_manager_message(self, lead_id: int, manager_id: int, text: str) -> Dict[str, Any]:
        """Сообщение менеджера клиенту — с того же аккаунта, который писал первым."""
        lead = self.db.lead(lead_id)
        if not lead or lead["manager_id"] != manager_id or lead["state"] not in ACTIVE_LEAD:
            return {"ok": False, "error": "Эта заявка не у вас — сообщение не отправлено."}
        t = self.db.target(lead["target_id"])
        try:
            msg_id = await self.pool.send_to_peer(t["account_id"], t["peer_id"], text)
        except (FloodWait, AccountLimited) as e:
            return {"ok": False, "error": f"Не отправлено: {e}. Попробуйте позже."}
        self.db.add_message(t["id"], t["account_id"], "manager", text, msg_id)
        self.db.set_current_lead(manager_id, lead_id)
        return {"ok": True, "company": t["company_name"]}

    async def send_from_manager(self, lead_id: int, manager_id: int, text: str) -> str:
        res = await self.send_manager_message(lead_id, manager_id, text)
        return f"→ отправлено «{res['company']}»" if res["ok"] else res["error"]

    def outcome(self, lead_id: int, manager_id: int, kind: str) -> str:
        lead = self.db.lead(lead_id)
        if not lead or lead["manager_id"] != manager_id:
            return "Этот лид не у вас."
        t = self.db.target(lead["target_id"])
        if kind == "meeting":
            self.db.set_lead_state(lead_id, "meeting")
            return f"«{t['company_name']}»: встреча назначена."
        if kind in ("later3", "later7"):
            days = 3 if kind == "later3" else 7
            self.db.set_lead_state(lead_id, "later", self.clock() + timedelta(days=days))
            return f"«{t['company_name']}»: напомню через {days} дн."
        if kind == "not_lead":
            self.db.set_lead_state(lead_id, "not_lead")
            self.db.add_stop(t["value"], "менеджер: не лид")
            self.db.add_stop(t["company_id"], "менеджер: не лид")
            self.db.mark_target(t["id"], "stop", "менеджер: не лид")
            self.db.add_decision(t["id"], "manager_not_lead", "", 1.0, "менеджер нажал «Не лид»",
                                 "stoplist", "manager")
            return f"«{t['company_name']}»: не лид, больше не пишем."
        return "Неизвестное действие."

    # -------------------------------------------------------- наблюдение
    async def watch(self) -> None:
        now = self.clock()
        for lead in self.db.unclaimed_leads(now - timedelta(minutes=self.cfg.claim_timeout_min)):
            self.db.mark_escalated(lead["id"])
            await self.notifier.escalate(lead["id"])
        for lead in self.db.leads_to_remind(now):
            self.db.set_lead_state(lead["id"], "claimed")
            await self.notifier.remind(lead["id"])
        local = now.astimezone(self.cfg.tz)
        key = f"digest:{local.date()}"
        if local.time() >= self.cfg.digest_at and not self.db.flag(key):
            self.db.set_flag(key, "1")
            rows = self.db.decisions_since(day_start_utc(now, self.cfg.tz), action="stoplist")
            await self.notifier.digest(rows)
