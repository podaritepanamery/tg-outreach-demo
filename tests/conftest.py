import itertools
import random
import sqlite3
import sys
from datetime import datetime, time, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from outreach import classify as classify_mod  # noqa: E402
from outreach import compose as compose_mod  # noqa: E402
from outreach.config import Settings  # noqa: E402
from outreach.db import DB  # noqa: E402
from outreach.engine import Engine  # noqa: E402

MSK = ZoneInfo("Europe/Moscow")
GOOD_TOPIC = "долгие очереди в регистратуре"
GOOD_TEXT = compose_mod.render(GOOD_TOPIC)


def make_cfg(tmp_path: Path, **over) -> Settings:
    base = dict(
        api_id=1, api_hash="x", bot_token="t", admin_ids=frozenset({100}),
        model_compose="gemini-3.5-flash-lite", model_classify="gemini-3.5-flash-lite", gemini_api_key="test-key", gemini_base_url="", gemini_relay_secret="",
        podbor_db=tmp_path / "leads.db", db_path=tmp_path / "outreach.db",
        sessions_dir=tmp_path / "sessions", daily_limit=20,
        window_start=time(11, 0), window_end=time(17, 0), tz=MSK, min_gap_min=7,
        claim_timeout_min=15, digest_at=time(18, 0), dry_run=False,
        yougile_key="", yougile_column_claimed="", yougile_column_meeting="",
        webapp_url="https://example.test/outreach/", webapp_port=8770,
    )
    base.update(over)
    return Settings(**base)


class FakeLLM:
    def __init__(self):
        self.compose_topics = []         # очередь тем для compose; пусто — GOOD_TOPIC
        self.classify_results = []       # очередь ответов для classify
        self.fail = None                 # исключение для любого вызова
        self.calls = 0

    async def ask_json(self, *, model, system, prompt, schema, max_tokens=2048):
        self.calls += 1
        if self.fail:
            raise self.fail
        if schema is compose_mod.SCHEMA:
            return {"topic": self.compose_topics.pop(0) if self.compose_topics else GOOD_TOPIC}
        if schema is classify_mod.SCHEMA:
            return dict(self.classify_results.pop(0))
        raise AssertionError("неизвестная схема")


class FakePool:
    def __init__(self):
        self.sent = []
        self.peer_msgs = []
        self.errors = {}                 # value -> исключение при send_first
        self.spam = (True, "Good news, no limits are currently applied to your account.")
        self.spam_calls = 0
        self._peer = itertools.count(5000)
        self._msg = itertools.count(1)

    async def send_first(self, account_id, kind, value, label, make_text):
        if value in self.errors:
            raise self.errors[value]
        text = await make_text()
        self.sent.append((account_id, value, text))
        return next(self._peer), next(self._msg), {"name": "Ирина Павлова", "username": "irina_p"}

    async def send_to_peer(self, account_id, peer_id, text):
        self.peer_msgs.append((account_id, peer_id, text))
        return next(self._msg)

    async def spam_status(self, account_id):
        self.spam_calls += 1
        return self.spam


class FakeNotifier:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        async def record(*args):
            self.calls.append((name, args))
        return record

    def names(self):
        return [c[0] for c in self.calls]


class Clock:
    def __init__(self, dt: datetime):
        self.dt = dt

    def __call__(self):
        return self.dt


def company(cid: str, tg: str = "", phones=None, negatives: int = 5, name: str = ""):
    return {
        "company_id": cid, "name": name or f"Компания {cid}", "rating": 4.1, "negative_count": negatives,
        "phones": phones or [], "socials": {"telegram": tg} if tg else {},
        "negative_samples": [{"rating": 1, "text": "Долго ждали заказ", "date": "2026-11-01"}],
        "categories": ["Кафе"], "city": "Москва", "address": "", "yougile_task_id": "",
    }


@pytest.fixture
def env(tmp_path):
    cfg = make_cfg(tmp_path)
    clock = Clock(datetime(2026, 11, 20, 8, 0, tzinfo=timezone.utc))   # 11:00 МСК
    db = DB(cfg.db_path, clock=clock)
    llm, pool, notifier = FakeLLM(), FakePool(), FakeNotifier()
    engine = Engine(cfg, db, llm, pool, notifier, rng=random.Random(1), clock=clock, debounce_sec=0)
    acc = db.add_account("+905051234567", "Иван", "905051234567")
    db.set_flag("paused", "0")

    class Env:
        pass

    e = Env()
    e.cfg, e.db, e.llm, e.pool, e.notifier, e.clock, e.engine, e.acc = cfg, db, llm, pool, notifier, clock, engine, acc
    return e


def make_podbor_db(path: Path, rows):
    con = sqlite3.connect(path)
    con.execute("""CREATE TABLE companies (yandex_id TEXT PRIMARY KEY, name TEXT, rating REAL,
        negative_count INTEGER, phones TEXT, socials TEXT, negative_samples TEXT, categories TEXT,
        city TEXT, address TEXT, yougile_task_id TEXT DEFAULT '', status TEXT DEFAULT 'new')""")
    con.executemany("INSERT INTO companies (yandex_id, name, rating, negative_count, phones, socials, "
                    "negative_samples, categories, city, address, yougile_task_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
    con.commit()
    con.close()
