"""Мини-приложение «Чат с клиентом»: страница web/index.html и её API.

Кто открыл, проверяем по подписи Telegram (initData, HMAC от токена бота) — подделать нельзя.
Писать клиенту может только менеджер, который забрал заявку; сообщения уходят с того же
аккаунта, который написал клиенту первым. История берётся из базы и не стирается.
"""
import hashlib
import hmac
import json
import logging
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qsl

from aiohttp import web

from .yougile import YouGile, create_deal, podbor_settings

log = logging.getLogger(__name__)

WEB_DIR = Path(__file__).resolve().parent / "web"
MAX_AGE = 24 * 3600
MAX_TEXT = 3500
VISIBLE = ("out", "in", "manager", "auto")


def check_init_data(init_data: str, bot_token: str, now: Optional[float] = None,
                    max_age: int = MAX_AGE) -> Optional[Dict[str, Any]]:
    """Проверка подписи Telegram WebApp. None — подпись неверная или устарела."""
    if not init_data or not bot_token:
        return None
    data = dict(parse_qsl(init_data, keep_blank_values=True))
    received = data.pop("hash", "")
    if not received:
        return None
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received):
        return None
    try:
        auth_date = int(data.get("auth_date", "0"))
        user = json.loads(data.get("user", "{}"))
    except ValueError:
        return None
    if max_age and (now or time.time()) - auth_date > max_age:
        return None
    if not user.get("id"):
        return None
    data["user"] = user
    return data


def _err(status: int, text: str) -> web.Response:
    return web.json_response({"error": text}, status=status)


class ChatApp:
    def __init__(self, cfg, db, engine, bot, yougile: Optional[YouGile] = None,
                 yg_settings: Optional[Dict[str, str]] = None, clock=time.time):
        self.cfg, self.db, self.engine, self.bot = cfg, db, engine, bot
        self.clock = clock
        if yg_settings is None:
            yg_settings = podbor_settings(Path(cfg.podbor_db).parent / "config.json")
        if cfg.yougile_key:
            yg_settings = {**yg_settings, "key": cfg.yougile_key}
        if cfg.yougile_column_claimed:
            yg_settings = {**yg_settings, "column_id": cfg.yougile_column_claimed}
        self.yg_settings = yg_settings
        self.yg = yougile or (YouGile(yg_settings["key"]) if yg_settings.get("key") else None)

    def app(self) -> web.Application:
        app = web.Application(client_max_size=64 * 1024)
        app.router.add_get("/", self.index)
        app.router.add_get("/api/lead", self.lead_view)
        app.router.add_get("/api/messages", self.messages)
        app.router.add_post("/api/send", self.send)
        app.router.add_post("/api/claim", self.claim)
        app.router.add_post("/api/yougile", self.to_yougile)
        return app

    # ------------------------------------------------------------ доступ
    def _user(self, request: web.Request) -> Optional[Tuple[int, str]]:
        data = check_init_data(request.headers.get("X-Telegram-Init-Data", ""), self.cfg.bot_token,
                               now=self.clock())
        if not data:
            return None
        u = data["user"]
        name = " ".join(x for x in (u.get("first_name", ""), u.get("last_name", "")) if x) or str(u["id"])
        return int(u["id"]), name

    async def _access(self, request: web.Request, lead_id: int):
        """(uid, name, lead, target) или Response с ошибкой."""
        who = self._user(request)
        if not who:
            return _err(401, "Откройте чат из Telegram: кнопка «Чат с клиентом» в заявке.")
        uid, name = who
        lead = self.db.lead(lead_id)
        if not lead:
            return _err(404, "Заявка не найдена.")
        allowed = (self.bot.is_admin(uid) or lead["manager_id"] == uid
                   or bool((m := self.db.manager(uid)) and m["active"])
                   or await self.bot.is_group_member(uid))
        if not allowed:
            return _err(403, "Чат доступен только менеджерам из группы заявок.")
        return uid, name, lead, self.db.target(lead["target_id"])

    @staticmethod
    def _lead_id(value: Any) -> Optional[int]:
        try:
            return int(str(value).replace("lead_", ""))
        except (TypeError, ValueError):
            return None

    # -------------------------------------------------------------- вид
    def _message(self, m) -> Dict[str, Any]:
        return {"id": m["id"], "dir": m["direction"], "text": m["text"], "at": m["created_at"]}

    def _view(self, uid: int, lead, t) -> Dict[str, Any]:
        company = json.loads(t["payload"])
        manager = self.db.manager(lead["manager_id"]) if lead["manager_id"] else None
        acc = self.db.account(t["account_id"]) if t["account_id"] else None
        mine = lead["manager_id"] == uid and lead["state"] in ("claimed", "meeting", "later")
        return {
            "id": lead["id"],
            "state": lead["state"],
            "reason": lead["reason"],
            "company": {"name": company.get("name") or t["company_name"], "city": company.get("city", ""),
                        "rating": company.get("rating"), "negative_count": company.get("negative_count", 0)},
            "contact": {"name": t["peer_name"] or "", "username": t["peer_username"] or "",
                        "phone": t["value"] if t["kind"] == "phone" else ""},
            "manager": manager["name"] if manager else "",
            "mine": mine,
            "can_write": mine,
            "can_claim": lead["state"] == "waiting",
            "sender": acc["name"] if acc else "",
            "yougile_task_id": lead["yougile_task_id"] or "",
            "yougile_ready": bool(self.yg and self.yg_settings.get("column_id")),
            "messages": [self._message(m) for m in self.db.messages_after(t["id"], 0) if m["direction"] in VISIBLE],
        }

    # ----------------------------------------------------------- ручки
    async def index(self, request: web.Request) -> web.StreamResponse:
        return web.FileResponse(WEB_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    async def lead_view(self, request: web.Request) -> web.Response:
        lead_id = self._lead_id(request.query.get("id"))
        if lead_id is None:
            return _err(400, "Не указана заявка.")
        res = await self._access(request, lead_id)
        if isinstance(res, web.Response):
            return res
        uid, _, lead, t = res
        return web.json_response(self._view(uid, lead, t))

    async def messages(self, request: web.Request) -> web.Response:
        lead_id = self._lead_id(request.query.get("id"))
        if lead_id is None:
            return _err(400, "Не указана заявка.")
        res = await self._access(request, lead_id)
        if isinstance(res, web.Response):
            return res
        uid, _, lead, t = res
        after = self._lead_id(request.query.get("after", "0")) or 0
        rows = [self._message(m) for m in self.db.messages_after(t["id"], after) if m["direction"] in VISIBLE]
        manager = self.db.manager(lead["manager_id"]) if lead["manager_id"] else None
        return web.json_response({"messages": rows, "state": lead["state"],
                                  "manager": manager["name"] if manager else "",
                                  "mine": lead["manager_id"] == uid})

    async def send(self, request: web.Request) -> web.Response:
        body = await request.json()
        lead_id = self._lead_id(body.get("id"))
        text = (body.get("text") or "").strip()
        if lead_id is None or not text:
            return _err(400, "Пустое сообщение.")
        if len(text) > MAX_TEXT:
            return _err(400, f"Слишком длинное сообщение: больше {MAX_TEXT} символов.")
        res = await self._access(request, lead_id)
        if isinstance(res, web.Response):
            return res
        uid, _, lead, t = res
        result = await self.engine.send_manager_message(lead_id, uid, text)
        if not result["ok"]:
            return _err(409, result["error"])
        last = self.db.messages_after(t["id"], 0)[-1]
        return web.json_response({"message": self._message(last)})

    async def claim(self, request: web.Request) -> web.Response:
        body = await request.json()
        lead_id = self._lead_id(body.get("id"))
        if lead_id is None:
            return _err(400, "Не указана заявка.")
        res = await self._access(request, lead_id)
        if isinstance(res, web.Response):
            return res
        uid, name, lead, t = res
        ok, who = await self.bot.claim_by(uid, name, lead_id)
        if not ok:
            return _err(409, f"Заявку уже забрал(а) {who}.")
        return web.json_response(self._view(uid, self.db.lead(lead_id), t))

    async def to_yougile(self, request: web.Request) -> web.Response:
        body = await request.json()
        lead_id = self._lead_id(body.get("id"))
        if lead_id is None:
            return _err(400, "Не указана заявка.")
        res = await self._access(request, lead_id)
        if isinstance(res, web.Response):
            return res
        uid, name, lead, t = res
        if lead["manager_id"] != uid:
            return _err(403, "Отправить в YouGile может менеджер, который забрал заявку.")
        if lead["yougile_task_id"]:
            return web.json_response({"task_id": lead["yougile_task_id"], "already": True})
        if not (self.yg and self.yg_settings.get("column_id")):
            return _err(503, "YouGile не настроен.")
        manager = self.db.manager(uid)
        try:
            task_id = await create_deal(self.yg, self.yg_settings, t, json.loads(t["payload"]),
                                        manager["name"] if manager else name)
        except Exception as e:
            log.exception("YouGile")
            return _err(502, f"YouGile не принял сделку ({type(e).__name__}). Попробуйте ещё раз.")
        if not task_id:
            return _err(502, "YouGile не вернул сделку. Попробуйте ещё раз.")
        self.db.set_lead_task(lead_id, task_id)
        return web.json_response({"task_id": task_id, "already": False,
                                  "column": self.yg_settings.get("column_name", "")})
