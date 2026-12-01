import asyncio
import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

from aiohttp.test_utils import TestClient, TestServer

from outreach import webapp as webapp_mod
from outreach.webapp import ChatApp, check_init_data
from outreach.yougile import create_deal, deal_comment
from tests.conftest import company

TOKEN = "123:ABC"
HOT = {"label": "hot", "question_kind": "none", "confidence": 0.9, "reason": "интересно", "remind_days": 0}


def init_data(uid, name="Богдан", token=TOKEN, auth_date=None):
    data = {"auth_date": str(int(auth_date or time.time())), "query_id": "AAE",
            "user": json.dumps({"id": uid, "first_name": name}, ensure_ascii=False)}
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    data["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(data)


class FakeBot:
    def __init__(self, db, engine, members=()):
        self.db, self.engine, self.members = db, engine, set(members)

    def is_admin(self, uid):
        return uid == 100

    async def is_group_member(self, uid):
        return uid in self.members

    async def claim_by(self, uid, name, lead_id, register=True):
        if not self.db.manager(uid):
            self.db.add_manager(uid, name, active=1)
        if not self.engine.claim(lead_id, uid):
            lead = self.db.lead(lead_id)
            return False, self.db.manager(lead["manager_id"])["name"]
        return True, name


def test_init_data_signature():
    good = init_data(7)
    assert check_init_data(good, TOKEN)["user"]["id"] == 7
    assert check_init_data(good, "999:OTHER") is None                       # чужой бот
    assert check_init_data(good.replace("%D0%91", "%D0%92"), TOKEN) is None   # подменили имя
    assert check_init_data(init_data(7, auth_date=time.time() - 2 * 86400), TOKEN) is None
    assert check_init_data("", TOKEN) is None


def make_lead(env):
    env.engine.import_companies([company("1", phones=["+79160000001"], name="Стоматология Улыбка")])
    from tests.test_engine import first_slot, run
    first_slot(env)
    run(env.engine.tick())
    env.llm.classify_results = [HOT]
    run(env.engine.handle_incoming(env.acc, 5000, "Да, расскажите", 10,
                                   {"name": "Ирина Павлова", "username": "irina_p"}))
    return env.db.lead_for_target(env.db.target_by_peer(env.acc, 5000)["id"])["id"]


def run_app(env, scenario, members=(7, 8), yougile=None, settings=None):
    cfg = env.cfg.__class__(**{**env.cfg.__dict__, "bot_token": TOKEN})
    bot = FakeBot(env.db, env.engine, members)
    app = ChatApp(cfg, env.db, env.engine, bot, yougile=yougile,
                  yg_settings=settings if settings is not None else {})

    async def go():
        async with TestClient(TestServer(app.app())) as client:
            await scenario(client)
    asyncio.run(go())


def h(uid, name="Богдан"):
    return {"X-Telegram-Init-Data": init_data(uid, name)}


def test_chat_access_claim_send_and_history(env):
    lead_id = make_lead(env)

    async def scenario(c):
        r = await c.get(f"/api/lead?id={lead_id}")
        assert r.status == 401
        r = await c.get(f"/api/lead?id={lead_id}", headers=h(55))            # не из группы
        assert r.status == 403

        r = await c.get(f"/api/lead?id=lead_{lead_id}", headers=h(7))        # start_param тоже понимаем
        v = await r.json()
        assert r.status == 200 and v["can_claim"] and not v["can_write"]
        assert v["contact"] == {"name": "Ирина Павлова", "username": "irina_p", "phone": "+79160000001"}
        assert [m["dir"] for m in v["messages"]] == ["out", "in"]

        r = await c.post("/api/send", json={"id": lead_id, "text": "Здравствуйте!"}, headers=h(7))
        assert r.status == 409                                             # ещё не забрал

        r = await c.post("/api/claim", json={"id": lead_id}, headers=h(7))
        assert (await r.json())["can_write"]
        r = await c.post("/api/claim", json={"id": lead_id}, headers=h(8, "Алёна"))
        assert r.status == 409 and "Богдан" in (await r.json())["error"]

        r = await c.post("/api/send", json={"id": lead_id, "text": "Здравствуйте, Ирина!"}, headers=h(7))
        sent = (await r.json())["message"]
        assert r.status == 200 and sent["dir"] == "manager"
        assert env.pool.peer_msgs[-1] == (env.acc, 5000, "Здравствуйте, Ирина!")   # с того же аккаунта

        r = await c.post("/api/send", json={"id": lead_id, "text": "Я тоже"}, headers=h(8, "Алёна"))
        assert r.status == 409                                             # чужая заявка

        # ответ клиента и история при повторном открытии
        from tests.test_engine import run as _run  # noqa: F401
        await env.engine.handle_incoming(env.acc, 5000, "Сколько стоит?", 11)
        r = await c.get(f"/api/messages?id={lead_id}&after={sent['id']}", headers=h(7))
        assert [m["text"] for m in (await r.json())["messages"]] == ["Сколько стоит?"]
        r = await c.get(f"/api/lead?id={lead_id}", headers=h(7))
        assert [m["dir"] for m in (await r.json())["messages"]] == ["out", "in", "manager", "in"]

        r = await c.post("/api/send", json={"id": lead_id, "text": "  "}, headers=h(7))
        assert r.status == 400
    run_app(env, scenario)


def test_yougile_button(env, monkeypatch):
    lead_id = make_lead(env)
    calls = []

    async def fake_deal(yg, settings, target, comp, manager_name):
        calls.append((target["peer_username"], comp["name"], manager_name))
        return "task-77"
    monkeypatch.setattr(webapp_mod, "create_deal", fake_deal)

    async def scenario(c):
        await c.post("/api/claim", json={"id": lead_id}, headers=h(7))
        r = await c.post("/api/yougile", json={"id": lead_id}, headers=h(8, "Алёна"))
        assert r.status == 403                                             # не его заявка
        r = await c.post("/api/yougile", json={"id": lead_id}, headers=h(7))
        assert (await r.json()) == {"task_id": "task-77", "already": False, "column": "Первое касание"}
        r = await c.post("/api/yougile", json={"id": lead_id}, headers=h(7))
        assert (await r.json())["already"] is True                         # второй раз не создаём
        r = await c.get(f"/api/lead?id={lead_id}", headers=h(7))
        assert (await r.json())["yougile_task_id"] == "task-77"
    run_app(env, scenario, yougile=object(),
            settings={"key": "k", "column_id": "col", "column_name": "Первое касание"})
    assert calls == [("irina_p", "Стоматология Улыбка", "Богдан")]


def test_create_deal_requests(env):
    lead_id = make_lead(env)
    t = env.db.target(env.db.lead(lead_id)["target_id"])
    sent = []

    class YG:
        async def _req(self, method, path, **kw):
            sent.append((method, path, kw.get("json")))
            if path == "/users":
                return {"content": [{"id": "u-bogdan", "realName": "Богдан"}]}
            return {"id": {"/crm/organizations": "org-1", "/crm/contact-persons": "ct-1", "/tasks": "task-1"}.get(path, "")}

        async def comment(self, task_id, text):
            sent.append(("COMMENT", task_id, text))

    task = asyncio.run(create_deal(YG(), {"project_id": "p", "column_id": "col", "self_id": "u-owner"},
                                   t, json.loads(t["payload"]), "Богдан"))
    assert task == "task-1"
    assert sent[0] == ("POST", "/crm/organizations", {"title": "Стоматология Улыбка", "projectId": "p"})
    assert sent[1][2]["title"] == "Ирина Павлова (@irina_p)"
    assert sent[1][2]["fields"] == {"organizations": ["org-1"], "phone": "+79160000001"}
    assert sent[3] == ("POST", "/tasks", {"title": "Сделка с Стоматология Улыбка", "columnId": "col",
                                          "assigned": ["u-bogdan"]})
    assert sent[4] == ("PUT", "/tasks/task-1", {"deal": {"organizationId": "org-1", "dealAmount": 0,
                                                         "contactPersonIds": ["ct-1"]}})
    assert "Telegram: @irina_p" in sent[5][2] and "Телефон: +79160000001" in deal_comment(t, json.loads(t["payload"]))
