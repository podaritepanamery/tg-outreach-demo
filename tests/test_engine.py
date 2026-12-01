import asyncio
import random
from datetime import timedelta

from outreach.engine import Engine
from outreach.errors import AccountLimited, Skip
from outreach.llm import LLMUnavailable
from outreach.podbor import load_companies, task_id_for
from outreach.tg import spam_ok
from tests.conftest import FakeNotifier, company, make_podbor_db

HOT = {"label": "hot", "question_kind": "none", "confidence": 0.9, "reason": "спросил цену", "remind_days": 0}
NO = {"label": "no", "question_kind": "none", "confidence": 0.95, "reason": "не интересно", "remind_days": 0}
WHERE = {"label": "question", "question_kind": "where_number", "confidence": 0.9,
         "reason": "спросил, откуда номер", "remind_days": 0}


def run(coro):
    return asyncio.run(coro)


def t_info(e):
    return e.db.target_by_peer(e.acc, 5000)


def first_slot(e):
    """Перевести часы на первый слот сегодняшнего плана (план создаётся первым tick)."""
    run(e.engine.tick())
    slot = e.db.plan(e.acc, "2026-11-20")[0]
    from outreach.db import parse_iso
    e.clock.dt = parse_iso(slot["slot_at"])


def send_to(e, *companies):
    e.engine.import_companies(list(companies))
    first_slot(e)
    run(e.engine.tick())


# ---------------------------------------------------------------- импорт
def test_import_skips_duplicates_and_stoplist(env):
    env.db.add_stop("+79160000003", "отказ")
    stats = env.engine.import_companies([
        company("1", tg="https://t.me/one_owner"),
        company("2", phones=["8 916 000-00-02"]),
        company("2b", phones=["8 916 000-00-02"]),        # филиал с тем же номером
        company("3", phones=["+7 916 000-00-03"]),        # в стоп-листе
        company("4", phones=["+7 495 000-00-04"]),        # только городской
    ])
    assert stats["добавлено"] == 2
    assert stats["тот же контакт уже в очереди"] == 1
    assert stats["в стоп-листе"] == 1
    assert stats["нет Telegram и мобильного"] == 1
    assert env.engine.import_companies([company("1", tg="https://t.me/one_owner")])["тот же контакт уже в очереди"] == 1


def test_companies_in_crm_are_not_messaged(env):
    c = company("crm", phones=["+79160000009"])
    c["status"] = "sent"
    stats = env.engine.import_companies([c, company("fresh", phones=["+79160000010"])])
    assert stats["уже в CRM — их обзванивают менеджеры"] == 1 and stats["добавлено"] == 1


def test_queue_starts_with_most_negative(env):
    env.engine.import_companies([company("a", phones=["+79160000001"], negatives=2),
                                 company("b", phones=["+79160000002"], negatives=40)])
    assert env.db.next_targets(1)[0]["company_id"] == "b"


# -------------------------------------------------------------- отправка
def test_nothing_when_paused_or_outside_window(env):
    env.engine.import_companies([company("1", phones=["+79160000001"])])
    first_slot(env)                                    # план создан, часы на первом слоте
    env.db.set_flag("paused", "1")
    run(env.engine.tick())
    assert env.pool.sent == []
    env.db.set_flag("paused", "0")
    env.clock.dt = env.clock.dt.replace(hour=15)       # 18:00 МСК
    run(env.engine.tick())
    assert env.pool.sent == []


def test_sends_one_message_in_slot_and_checks_spambot(env):
    send_to(env, company("1", phones=["+79160000001"]), company("2", phones=["+79160000002"]))
    assert len(env.db.plan(env.acc, "2026-11-20")) == 20
    assert len(env.pool.sent) == 1 and env.pool.spam_calls == 1
    t = env.db.target_by_peer(env.acc, 5000)
    assert t["status"] == "sent" and t["sent_at"]
    assert [m["direction"] for m in env.db.dialog(t["id"])] == ["out"]
    run(env.engine.tick())                             # тот же слот уже закрыт
    assert len(env.pool.sent) == 1 and env.pool.spam_calls == 1


def test_stale_slots_are_not_sent_in_a_burst(env):
    env.engine.import_companies([company(str(i), phones=[f"+7916000000{i}"]) for i in range(5)])
    run(env.engine.tick())
    env.clock.dt = env.clock.dt.replace(hour=13, minute=50)   # 16:50 МСК, почти все слоты прошли
    run(env.engine.tick())
    assert len(env.pool.sent) <= 1


def test_skip_tries_next_company(env):
    env.pool.errors["+79160000002"] = Skip("номера нет в Telegram")
    send_to(env, company("1", phones=["+79160000001"], negatives=1),
            company("2", phones=["+79160000002"], negatives=9))
    assert [v for _, v, _ in env.pool.sent] == ["+79160000001"]
    assert env.db.target_counts() == {"sent": 1, "skipped": 1}
    assert env.llm.calls == 1          # на пропущенную компанию Gemini не звали


def test_spam_limit_pauses_account(env):
    env.pool.errors["+79160000001"] = AccountLimited("PeerFlood", hours=72)
    send_to(env, company("1", phones=["+79160000001"]))
    acc = env.db.account(env.acc)
    assert acc["status"] == "paused"
    assert env.db.target_counts() == {"new": 1}
    assert "admin" in env.notifier.names()


def test_spambot_restriction_stops_account(env):
    env.pool.spam = (False, "К сожалению, ваш аккаунт ограничен")
    send_to(env, company("1", phones=["+79160000001"]))
    assert env.pool.sent == [] and env.db.account(env.acc)["status"] == "paused"


def test_dry_run_sends_nothing(tmp_path, env):
    from tests.conftest import make_cfg
    cfg = make_cfg(tmp_path, dry_run=True)
    eng = Engine(cfg, env.db, env.llm, env.pool, env.notifier, rng=random.Random(1),
                 clock=env.clock, debounce_sec=0)
    env.engine = eng
    send_to(env, company("1", phones=["+79160000001"]))
    assert env.pool.sent == [] and env.pool.spam_calls == 0
    assert env.db.target_counts() == {"dry": 1}
    assert "preview" in env.notifier.names()
    assert env.db.flag("spamcheck:1:2026-11-20") == ""      # боевой день проверит @SpamBot заново
    assert env.db.reset_dry() == 1 and env.db.target_counts() == {"new": 1}


def test_ai_down_keeps_company_in_queue(env):
    env.llm.fail = LLMUnavailable("лимит бесплатного Gemini на сегодня исчерпан")
    send_to(env, company("1", phones=["+79160000001"]))
    assert env.db.target_counts() == {"new": 1}
    assert "лимит" in env.notifier.calls[-1][1][0]


# ---------------------------------------------------------------- ответы
def test_unknown_chat_is_ignored(env):
    run(env.engine.handle_incoming(env.acc, 123456, "привет", 1))
    assert env.llm.calls == 0


def test_hot_reply_creates_one_lead_and_claim_is_exclusive(env):
    send_to(env, company("1", phones=["+79160000001"]))
    env.llm.classify_results = [HOT]
    run(env.engine.handle_incoming(env.acc, 5000, "Да, сколько стоит?", 10))
    lead = env.db.lead_for_target(env.db.target_by_peer(env.acc, 5000)["id"])
    assert lead["action"] == "manager_hot" and lead["state"] == "waiting"
    assert env.notifier.names().count("new_lead") == 1

    run(env.engine.handle_incoming(env.acc, 5000, "И сроки?", 11))     # пока ждёт — без нового лида
    assert env.notifier.names().count("new_lead") == 1

    env.db.add_manager(1, "Богдан", active=1)
    env.db.add_manager(2, "Алёна", active=1)
    assert env.engine.claim(lead["id"], 1) is True
    assert env.engine.claim(lead["id"], 2) is False
    assert [r["id"] for r in env.db.leads_of_manager(1)] == [lead["id"]] and env.db.leads_of_manager(2) == []
    assert "не у вас" in run(env.engine.send_from_manager(lead["id"], 2, "Здравствуйте"))
    assert t_info(env)["peer_username"] == "irina_p"
    assert "отправлено" in run(env.engine.send_from_manager(lead["id"], 1, "Здравствуйте, расскажу"))
    assert env.pool.peer_msgs == [(env.acc, 5000, "Здравствуйте, расскажу")]

    run(env.engine.handle_incoming(env.acc, 5000, "Жду", 12))
    assert env.notifier.calls[-1] == ("relay_to_manager", (lead["id"], "Жду"))
    directions = [m["direction"] for m in env.db.dialog(lead["target_id"])]
    assert directions == ["out", "in", "in", "manager", "in"]


def test_where_number_answered_once_then_manager(env):
    send_to(env, company("1", phones=["+79160000001"]))
    env.llm.classify_results = [WHERE, WHERE]
    run(env.engine.handle_incoming(env.acc, 5000, "Откуда номер?", 10))
    assert len(env.pool.peer_msgs) == 1 and "Яндекс Картах" in env.pool.peer_msgs[0][2]
    run(env.engine.handle_incoming(env.acc, 5000, "А всё-таки откуда?", 11))
    assert len(env.pool.peer_msgs) == 1
    lead = env.db.lead_for_target(env.db.target_by_peer(env.acc, 5000)["id"])
    assert lead["action"] == "manager_question"


def test_refusal_goes_to_stoplist_and_is_not_reimported(env):
    c = company("1", phones=["+79160000001"])
    send_to(env, c)
    env.llm.classify_results = [NO]
    run(env.engine.handle_incoming(env.acc, 5000, "Не пишите мне", 10))
    t = env.db.target_by_peer(env.acc, 5000)
    assert t["status"] == "stop" and env.db.is_stopped("+79160000001")
    assert env.engine.import_companies([company("1x", phones=["+79160000001"])])["тот же контакт уже в очереди"] == 1
    rows = env.db.decisions_since(env.clock.dt - timedelta(hours=1), action="stoplist")
    assert rows[0]["reason"] == "не интересно"


def test_ai_failure_still_reaches_manager(env):
    send_to(env, company("1", phones=["+79160000001"]))
    env.llm.fail = ValueError("сломалось")
    run(env.engine.handle_incoming(env.acc, 5000, "Да", 10))
    lead = env.db.lead_for_target(env.db.target_by_peer(env.acc, 5000)["id"])
    assert lead["action"] == "manager_doubt"


# ------------------------------------------------------ итоги и наблюдение
def test_outcomes_reminder_and_escalation(env):
    send_to(env, company("1", phones=["+79160000001"]))
    env.llm.classify_results = [HOT]
    run(env.engine.handle_incoming(env.acc, 5000, "Да", 10))
    lead_id = env.db.lead_for_target(env.db.target_by_peer(env.acc, 5000)["id"])["id"]

    env.clock.dt += timedelta(minutes=16)
    run(env.engine.watch())
    run(env.engine.watch())
    assert env.notifier.names().count("escalate") == 1

    env.db.add_manager(1, "Богдан", active=1)
    env.engine.claim(lead_id, 1)
    assert "напомню через 7" in env.engine.outcome(lead_id, 1, "later7")
    env.clock.dt += timedelta(days=7, minutes=1)
    run(env.engine.watch())
    assert "remind" in env.notifier.names() and env.db.lead(lead_id)["state"] == "claimed"

    assert "не лид" in env.engine.outcome(lead_id, 1, "not_lead")
    assert env.db.is_stopped("+79160000001")
    assert env.engine.outcome(lead_id, 2, "meeting") == "Этот лид не у вас."


def test_daily_refusal_digest_once(env):
    env.clock.dt = env.clock.dt.replace(hour=15, minute=5)     # 18:05 МСК
    run(env.engine.watch())
    run(env.engine.watch())
    assert env.notifier.names().count("digest") == 1


# ------------------------------------------------------- Подбор и SpamBot
def test_podbor_reader(tmp_path):
    path = tmp_path / "leads.db"
    make_podbor_db(path, [("y1", "Мойка", 4.6, 54, '["+7 (916) 000-77-17"]',
                           '{"telegram": "https://t.me/demo_carwash_support"}',
                           '[{"rating": 1, "text": "долго", "date": "2026-07-30"}]', '["Автомойка"]',
                           "Москва", "ул. Ленина", "task-1")])
    [c] = load_companies(path)
    assert c["socials"]["telegram"].endswith("demo_carwash_support") and c["phones"] == ["+7 (916) 000-77-17"]
    assert task_id_for(path, "y1") == "task-1" and task_id_for(path, "nope") == ""
    assert task_id_for(tmp_path / "missing.db", "y1") == ""


def test_spambot_answers():
    assert spam_ok("Good news, no limits are currently applied to your account. You're free as a bird!")
    assert spam_ok("Ваш аккаунт свободен от каких-либо ограничений.")
    assert not spam_ok("Unfortunately, some phone numbers may trigger a harsh response from our anti-spam systems.")
    assert not spam_ok("")


def test_fake_notifier_records():
    n = FakeNotifier()
    run(n.admin("x"))
    assert n.calls == [("admin", ("x",))]


def test_spambot_reply_ignores_our_own_start():
    from types import SimpleNamespace as M
    from outreach.tg import spam_reply
    ours = M(id=10, out=True, raw_text="/start")
    old = M(id=5, out=False, raw_text="К сожалению, … ограничения")
    new = M(id=11, out=False, raw_text="Good news, no limits are currently applied to your account.")
    assert spam_reply([ours, old], 10) == ""          # ответа ещё нет — не путаем со старым
    assert spam_reply([new, ours, old], 10).startswith("Good news")


def test_admins_added_through_bot(env):
    assert env.db.admin_ids() == set()
    env.db.add_admin(555, "Новый руководитель")
    env.db.add_admin(555, "Новый руководитель")
    assert env.db.admin_ids() == {555}


def test_e2e_helper_sets_up_and_cleans_everything(env):
    from outreach import qa_e2e
    qa_e2e.setup(env.db, 777, env.acc)
    env.llm.classify_results = [HOT]
    run(env.engine.handle_incoming(env.acc, 777, "Да, расскажите подробнее", 1))
    t = env.db.target_by_peer(env.acc, 777)
    lead = env.db.lead_for_target(t["id"])
    assert lead["action"] == "manager_hot"
    env.db.add_manager(1, "Кирилл", active=1)
    assert env.engine.claim(lead["id"], 1)
    qa_e2e.cleanup(env.db)
    assert env.db.target_by_peer(env.acc, 777) is None
    assert env.db.lead(lead["id"]) is None and env.db.manager(1)["current_lead"] is None
    assert env.db._one("SELECT COUNT(*) c FROM messages")["c"] == 0


def test_autostart_every_morning_after_stop(env):
    from datetime import timedelta
    env.engine.import_companies([company("1", phones=["+79160000001"])])
    env.clock.dt = env.clock.dt.replace(hour=7)            # 10:00 МСК, до окна
    env.db.set_flag("paused", "1")
    run(env.engine.autostart())
    assert env.db.flag("paused") == "1" and env.notifier.calls == []

    env.clock.dt = env.clock.dt.replace(hour=8, minute=1)  # 11:01 МСК
    run(env.engine.autostart())
    assert env.db.flag("paused") == "0"
    (name, (text,)), = env.notifier.calls
    assert name == "admin" and "запущена автоматически" in text and "вчера стояла" in text
    assert "В очереди компаний: 1" in text and "Иван: сегодня до 20 сообщений" in text

    run(env.engine.autostart())                            # второй раз за день — тишина
    assert len(env.notifier.calls) == 1

    env.engine.stop_until_tomorrow()                       # «Стоп» днём — до завтра
    run(env.engine.autostart())
    assert env.db.flag("paused") == "1"

    env.clock.dt += timedelta(days=1)                      # следующее утро, 11:01
    env.db.pause_account(env.acc, env.clock.dt + timedelta(hours=3), "Telegram ограничил (PeerFlood)")
    run(env.engine.autostart())
    assert env.db.flag("paused") == "0"
    text = env.notifier.calls[-1][1][0]
    assert "Иван: на паузе до 21.11 14:01 МСК (Telegram ограничил (PeerFlood))" in text
    assert "ни один аккаунт не пишет" in text
    assert env.db.account(env.acc)["status"] == "paused"   # паузу аккаунта не снимаем


def test_stop_before_morning_cancels_todays_autostart(env):
    env.clock.dt = env.clock.dt.replace(hour=6)            # 09:00 МСК
    env.engine.stop_until_tomorrow()
    env.clock.dt = env.clock.dt.replace(hour=8, minute=5)
    run(env.engine.autostart())
    assert env.db.flag("paused") == "1" and env.notifier.calls == []


def test_autostart_skipped_when_service_starts_after_window(env):
    env.db.set_flag("paused", "1")
    env.clock.dt = env.clock.dt.replace(hour=15)           # 18:00 МСК
    run(env.engine.autostart())
    assert env.db.flag("paused") == "1" and env.notifier.calls == []
