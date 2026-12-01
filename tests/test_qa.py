import asyncio
import json
from datetime import timedelta

from outreach.db import now_iso
from outreach.qa import report, run_checks
from tests.conftest import company, make_podbor_db

GOOD = {"manager_hot": "hot", "auto_where_number": "question", "stoplist": "no"}


class Bot:
    def __init__(self, ok=True):
        self.ok = ok

    async def get_chat(self, chat_id):
        return {"ok": True, "result": {"title": "Менеджеры"}} if self.ok else {"ok": False, "description": "chat not found"}

    async def get_me(self):
        return {"ok": True, "result": {"username": "demo_outreach_bot"}} if self.ok else {"ok": False, "description": "Unauthorized"}


def podbor(env):
    c = company("y1", phones=["+79160000001"])
    make_podbor_db(env.cfg.podbor_db, [(c["company_id"], c["name"], c["rating"], c["negative_count"],
                                        json.dumps(c["phones"]), json.dumps(c["socials"]),
                                        json.dumps(c["negative_samples"], ensure_ascii=False),
                                        json.dumps(c["categories"], ensure_ascii=False), c["city"], "", "")])


def classify_answers(env, *labels):
    env.llm.classify_results = [
        {"label": lb, "question_kind": "where_number" if lb == "question" else "none",
         "confidence": 0.95, "reason": "тест", "remind_days": 0} for lb in labels]


def checks(env, bot=None):
    return {c.title: c for c in asyncio.run(run_checks(env.cfg, env.db, env.llm, bot or Bot(), now=env.clock.dt))}


def test_all_green_when_service_alive(env):
    podbor(env)
    env.db.set_flag("heartbeat", now_iso(env.clock.dt - timedelta(seconds=40)))
    env.db.set_flag(f"account:{env.acc}", "connected")
    env.db.set_flag("managers_chat", "-1001234567890")
    classify_answers(env, "hot", "question", "no")
    res = checks(env)
    assert res["Группа менеджеров"].detail == "«Менеджеры»"
    assert all(c.ok for c in res.values()), report(list(res.values()))
    assert "компаний: 1" in res["База Подбора"].detail
    assert res["Бот"].detail == "@demo_outreach_bot"
    assert "3 из 3" in res["Gemini: разбор ответов"].detail
    assert report(list(res.values())).startswith("✅ QA: всё в порядке")


def test_problems_are_reported(env):
    podbor(env)
    env.db.set_flag("heartbeat", now_iso(env.clock.dt - timedelta(minutes=10)))   # цикл встал
    classify_answers(env, "hot", "hot", "no")                                      # «откуда номер» распознан неверно
    res = checks(env, bot=Bot(ok=False))
    assert not res["Сервис"].ok
    assert not res["Аккаунт Иван"].ok                     # сервис не отметил подключение
    assert not res["Бот"].ok and "Unauthorized" in res["Бот"].detail
    assert not res["Gemini: разбор ответов"].ok and "Откуда" in res["Gemini: разбор ответов"].detail
    assert not res["Группа менеджеров"].ok and "/bind" in res["Группа менеджеров"].detail
    assert report(list(res.values())).startswith("❌ QA: проблем — 5")


def test_missing_podbor_and_no_heartbeat(env):
    res = checks(env)
    assert not res["База Подбора"].ok and not res["Сервис"].ok
    assert "Gemini: первое сообщение" not in res              # без компании Gemini не гоняем
