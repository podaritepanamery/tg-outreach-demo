"""SQLite: аккаунты, очередь компаний, переписка, решения ИИ, лиды и менеджеры.

Время везде хранится в UTC (ISO-строки), в часовой пояс МСК переводится только при показе.
"""
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    phone        TEXT UNIQUE,
    name         TEXT,
    session      TEXT,
    status       TEXT DEFAULT 'active',   -- active | paused | banned
    paused_until TEXT DEFAULT '',
    daily_limit  INTEGER DEFAULT 0,       -- 0 = общий DAILY_LIMIT
    note         TEXT DEFAULT '',
    created_at   TEXT
);

-- одна строка — одна компания, которой можно написать
CREATE TABLE IF NOT EXISTS targets (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id   TEXT UNIQUE,
    company_name TEXT,
    kind         TEXT,          -- username | phone
    value        TEXT,
    payload      TEXT,          -- данные компании из Подбора (json)
    status       TEXT DEFAULT 'new',
    -- new | sending | sent | dry | skipped | replied | stop | ignored
    reason       TEXT DEFAULT '',
    account_id   INTEGER,
    peer_id      INTEGER,
    created_at   TEXT,
    sent_at      TEXT
);
CREATE INDEX IF NOT EXISTS idx_targets_status ON targets(status);
CREATE INDEX IF NOT EXISTS idx_targets_peer ON targets(account_id, peer_id);

CREATE TABLE IF NOT EXISTS messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    target_id  INTEGER,
    account_id INTEGER,
    direction  TEXT,            -- out | in | manager | auto | dry
    text       TEXT,
    tg_msg_id  INTEGER,
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_messages_target ON messages(target_id);

-- каждое решение ИИ с причиной: лог, который можно проверить в любой момент
CREATE TABLE IF NOT EXISTS decisions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    target_id     INTEGER,
    label         TEXT,
    question_kind TEXT,
    confidence    REAL,
    reason        TEXT,
    action        TEXT,
    model         TEXT,
    created_at    TEXT
);

CREATE TABLE IF NOT EXISTS plan (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER,
    day        TEXT,
    slot_at    TEXT,
    done       INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_plan ON plan(account_id, day);

CREATE TABLE IF NOT EXISTS stoplist (
    value      TEXT PRIMARY KEY,
    reason     TEXT,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS managers (
    tg_user_id    INTEGER PRIMARY KEY,
    name          TEXT,
    yougile_email TEXT DEFAULT '',
    yougile_id    TEXT DEFAULT '',
    active        INTEGER DEFAULT 0,
    current_lead  INTEGER,
    created_at    TEXT
);

CREATE TABLE IF NOT EXISTS leads (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    target_id       INTEGER UNIQUE,
    action          TEXT,       -- manager_hot | manager_warm | manager_question | manager_doubt
    reason          TEXT,
    state           TEXT DEFAULT 'waiting',  -- waiting | claimed | meeting | later | not_lead
    manager_id      INTEGER,
    created_at      TEXT,
    claimed_at      TEXT,
    remind_at       TEXT,
    escalated       INTEGER DEFAULT 0,
    yougile_task_id TEXT DEFAULT ''
);

-- какие уведомления о лиде у кого лежат: их правим на «забрал Имя»
CREATE TABLE IF NOT EXISTS notifications (
    lead_id    INTEGER,
    manager_id INTEGER,
    msg_id     INTEGER
);

-- сообщение бота у менеджера -> лид: ответ на него уходит этому лиду
CREATE TABLE IF NOT EXISTS relay (
    manager_id INTEGER,
    msg_id     INTEGER,
    lead_id    INTEGER,
    PRIMARY KEY (manager_id, msg_id)
);

-- руководители, назначенные через бота (в дополнение к ADMIN_IDS из .env)
CREATE TABLE IF NOT EXISTS admins (
    tg_user_id INTEGER PRIMARY KEY,
    name       TEXT,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS flags (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


def now_iso(dt: Optional[datetime] = None) -> str:
    return (dt or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()


def parse_iso(value: str) -> Optional[datetime]:
    return datetime.fromisoformat(value) if value else None


class DB:
    def __init__(self, path: Path, clock=None):
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.con = sqlite3.connect(str(path), check_same_thread=False)
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA journal_mode=WAL")
        self.con.executescript(SCHEMA)
        self._migrate()
        self.con.commit()

    def _migrate(self) -> None:
        """Новые колонки в существующей базе на сервере."""
        have = {r[1] for r in self.con.execute("PRAGMA table_info(targets)")}
        for col in ("peer_name", "peer_username"):
            if col not in have:
                self.con.execute(f"ALTER TABLE targets ADD COLUMN {col} TEXT DEFAULT ''")

    def _ts(self) -> str:
        return now_iso(self.clock())

    def _one(self, sql: str, args: Iterable = ()) -> Optional[sqlite3.Row]:
        return self.con.execute(sql, tuple(args)).fetchone()

    def _all(self, sql: str, args: Iterable = ()) -> List[sqlite3.Row]:
        return self.con.execute(sql, tuple(args)).fetchall()

    def _run(self, sql: str, args: Iterable = ()) -> sqlite3.Cursor:
        cur = self.con.execute(sql, tuple(args))
        self.con.commit()
        return cur

    # ------------------------------------------------------------------ флаги
    def flag(self, key: str, default: str = "") -> str:
        row = self._one("SELECT value FROM flags WHERE key=?", (key,))
        return row["value"] if row else default

    def set_flag(self, key: str, value: str) -> None:
        self._run("INSERT INTO flags(key, value) VALUES(?, ?) "
                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    # --------------------------------------------------------------- аккаунты
    def add_account(self, phone: str, name: str, session: str) -> int:
        self._run("INSERT INTO accounts(phone, name, session, created_at) VALUES(?,?,?,?) "
                  "ON CONFLICT(phone) DO UPDATE SET name=excluded.name, session=excluded.session",
                  (phone, name, session, self._ts()))
        return self._one("SELECT id FROM accounts WHERE phone=?", (phone,))["id"]

    def accounts(self) -> List[sqlite3.Row]:
        return self._all("SELECT * FROM accounts ORDER BY id")

    def account(self, account_id: int) -> Optional[sqlite3.Row]:
        return self._one("SELECT * FROM accounts WHERE id=?", (account_id,))

    def pause_account(self, account_id: int, until: datetime, note: str) -> None:
        self._run("UPDATE accounts SET status='paused', paused_until=?, note=? WHERE id=?",
                  (now_iso(until), note, account_id))

    def set_account_status(self, account_id: int, status: str, note: str = "") -> None:
        self._run("UPDATE accounts SET status=?, paused_until='', note=? WHERE id=?",
                  (status, note, account_id))

    def sent_today(self, account_id: int, since: datetime) -> int:
        row = self._one("SELECT COUNT(*) c FROM messages WHERE account_id=? AND direction IN ('out','dry') "
                        "AND created_at>=?", (account_id, now_iso(since)))
        return row["c"]

    # -------------------------------------------------------------- компании
    def upsert_target(self, company_id: str, company_name: str, kind: str, value: str,
                      payload: Dict[str, Any]) -> bool:
        cur = self._run(
            "INSERT OR IGNORE INTO targets(company_id, company_name, kind, value, payload, created_at) "
            "VALUES(?,?,?,?,?,?)",
            (company_id, company_name, kind, value, json.dumps(payload, ensure_ascii=False), self._ts()))
        return cur.rowcount == 1

    def known_values(self) -> set:
        return {r["value"] for r in self._all("SELECT value FROM targets")}

    def next_targets(self, limit: int = 1) -> List[sqlite3.Row]:
        """Следующие компании в очереди: сначала с большим числом плохих отзывов."""
        return self._all(
            "SELECT * FROM targets WHERE status='new' "
            "AND value NOT IN (SELECT value FROM stoplist) "
            "AND company_id NOT IN (SELECT value FROM stoplist) "
            "ORDER BY CAST(json_extract(payload, '$.negative_count') AS INTEGER) DESC, id "
            "LIMIT ?", (limit,))

    def target(self, target_id: int) -> Optional[sqlite3.Row]:
        return self._one("SELECT * FROM targets WHERE id=?", (target_id,))

    def target_by_peer(self, account_id: int, peer_id: int) -> Optional[sqlite3.Row]:
        return self._one("SELECT * FROM targets WHERE account_id=? AND peer_id=?", (account_id, peer_id))

    def mark_target(self, target_id: int, status: str, reason: str = "",
                    account_id: Optional[int] = None, peer_id: Optional[int] = None,
                    sent: bool = False) -> None:
        sets, args = ["status=?", "reason=?"], [status, reason]
        if account_id is not None:
            sets.append("account_id=?"); args.append(account_id)
        if peer_id is not None:
            sets.append("peer_id=?"); args.append(peer_id)
        if sent:
            sets.append("sent_at=?"); args.append(self._ts())
        args.append(target_id)
        self._run(f"UPDATE targets SET {', '.join(sets)} WHERE id=?", args)

    def reset_dry(self) -> int:
        """Компании, которым в режиме проверки только показали текст, снова в очередь: им ничего не уходило."""
        return self._run("UPDATE targets SET status='new', account_id=NULL, reason='' WHERE status='dry'").rowcount

    def set_peer_info(self, target_id: int, name: str = "", username: str = "") -> None:
        """Имя и ник клиента в Telegram — для чата и сделки в YouGile."""
        if name:
            self._run("UPDATE targets SET peer_name=? WHERE id=?", (name, target_id))
        if username:
            self._run("UPDATE targets SET peer_username=? WHERE id=?", (username, target_id))

    def target_counts(self) -> Dict[str, int]:
        return {r["status"]: r["c"] for r in self._all("SELECT status, COUNT(*) c FROM targets GROUP BY status")}

    # ------------------------------------------------------------- переписка
    def add_message(self, target_id: int, account_id: Optional[int], direction: str, text: str,
                    tg_msg_id: Optional[int] = None) -> None:
        self._run("INSERT INTO messages(target_id, account_id, direction, text, tg_msg_id, created_at) "
                  "VALUES(?,?,?,?,?,?)", (target_id, account_id, direction, text, tg_msg_id, self._ts()))

    def messages_after(self, target_id: int, after_id: int = 0) -> List[sqlite3.Row]:
        return self._all("SELECT * FROM messages WHERE target_id=? AND direction!='dry' AND id>? ORDER BY id",
                         (target_id, after_id))

    def dialog(self, target_id: int) -> List[sqlite3.Row]:
        return self._all("SELECT * FROM messages WHERE target_id=? AND direction!='dry' ORDER BY id", (target_id,))

    # --------------------------------------------------------------- решения
    def add_decision(self, target_id: int, label: str, question_kind: str, confidence: float,
                     reason: str, action: str, model: str) -> None:
        self._run("INSERT INTO decisions(target_id, label, question_kind, confidence, reason, action, model, "
                  "created_at) VALUES(?,?,?,?,?,?,?,?)",
                  (target_id, label, question_kind, confidence, reason, action, model, self._ts()))

    def decisions_since(self, since: datetime, action: Optional[str] = None) -> List[sqlite3.Row]:
        sql = ("SELECT d.*, t.company_name FROM decisions d JOIN targets t ON t.id=d.target_id "
               "WHERE d.created_at>=?")
        args: list = [now_iso(since)]
        if action:
            sql += " AND d.action=?"; args.append(action)
        return self._all(sql + " ORDER BY d.id", args)

    # ------------------------------------------------------------ расписание
    def plan(self, account_id: int, day: str) -> List[sqlite3.Row]:
        return self._all("SELECT * FROM plan WHERE account_id=? AND day=? ORDER BY slot_at", (account_id, day))

    def save_plan(self, account_id: int, day: str, slots: List[datetime]) -> None:
        self.con.executemany("INSERT INTO plan(account_id, day, slot_at) VALUES(?,?,?)",
                             [(account_id, day, now_iso(s)) for s in slots])
        self.con.commit()

    def due_slots(self, account_id: int, now: datetime) -> List[sqlite3.Row]:
        return self._all("SELECT * FROM plan WHERE account_id=? AND done=0 AND slot_at<=? ORDER BY slot_at",
                         (account_id, now_iso(now)))

    def close_slot(self, slot_id: int, done: int = 1) -> None:
        """done=1 — отправка была, done=2 — слот пропущен (сервис стоял, не догоняем пачкой)."""
        self._run("UPDATE plan SET done=? WHERE id=?", (done, slot_id))

    # ------------------------------------------------------------- стоп-лист
    def add_stop(self, value: str, reason: str) -> None:
        self._run("INSERT OR IGNORE INTO stoplist(value, reason, created_at) VALUES(?,?,?)",
                  (value, reason, self._ts()))

    def is_stopped(self, value: str) -> bool:
        return self._one("SELECT 1 FROM stoplist WHERE value=?", (value,)) is not None

    # ----------------------------------------------------------- руководители
    def add_admin(self, tg_user_id: int, name: str) -> None:
        self._run("INSERT OR REPLACE INTO admins(tg_user_id, name, created_at) VALUES(?,?,?)",
                  (tg_user_id, name, self._ts()))

    def admin_ids(self) -> set:
        return {r["tg_user_id"] for r in self._all("SELECT tg_user_id FROM admins")}

    # ------------------------------------------------------------- менеджеры
    def add_manager(self, tg_user_id: int, name: str, yougile_email: str = "", active: int = 0) -> None:
        self._run("INSERT INTO managers(tg_user_id, name, yougile_email, active, created_at) VALUES(?,?,?,?,?) "
                  "ON CONFLICT(tg_user_id) DO UPDATE SET name=excluded.name, "
                  "yougile_email=CASE WHEN excluded.yougile_email!='' THEN excluded.yougile_email "
                  "ELSE managers.yougile_email END",
                  (tg_user_id, name, yougile_email, active, self._ts()))

    def set_manager_active(self, tg_user_id: int, active: int) -> None:
        self._run("UPDATE managers SET active=? WHERE tg_user_id=?", (active, tg_user_id))

    def set_manager_yougile_id(self, tg_user_id: int, yougile_id: str) -> None:
        self._run("UPDATE managers SET yougile_id=? WHERE tg_user_id=?", (yougile_id, tg_user_id))

    def manager(self, tg_user_id: int) -> Optional[sqlite3.Row]:
        return self._one("SELECT * FROM managers WHERE tg_user_id=?", (tg_user_id,))

    def active_managers(self) -> List[sqlite3.Row]:
        return self._all("SELECT * FROM managers WHERE active=1 ORDER BY created_at")

    def set_current_lead(self, tg_user_id: int, lead_id: int) -> None:
        self._run("UPDATE managers SET current_lead=? WHERE tg_user_id=?", (lead_id, tg_user_id))

    # ------------------------------------------------------------------ лиды
    def create_lead(self, target_id: int, action: str, reason: str) -> Optional[int]:
        """Новый лид. None — по этой компании лид уже есть (повторно не уведомляем)."""
        cur = self._run("INSERT OR IGNORE INTO leads(target_id, action, reason, created_at) VALUES(?,?,?,?)",
                        (target_id, action, reason, self._ts()))
        return cur.lastrowid if cur.rowcount == 1 else None

    def lead(self, lead_id: int) -> Optional[sqlite3.Row]:
        return self._one("SELECT * FROM leads WHERE id=?", (lead_id,))

    def lead_for_target(self, target_id: int) -> Optional[sqlite3.Row]:
        return self._one("SELECT * FROM leads WHERE target_id=?", (target_id,))

    def claim_lead(self, lead_id: int, manager_id: int) -> bool:
        """Атомарно: забирает только первый нажавший «Забрать»."""
        cur = self._run("UPDATE leads SET state='claimed', manager_id=?, claimed_at=? "
                        "WHERE id=? AND state='waiting'", (manager_id, self._ts(), lead_id))
        return cur.rowcount == 1

    def set_lead_state(self, lead_id: int, state: str, remind_at: Optional[datetime] = None) -> None:
        self._run("UPDATE leads SET state=?, remind_at=? WHERE id=?",
                  (state, now_iso(remind_at) if remind_at else "", lead_id))

    def set_lead_task(self, lead_id: int, task_id: str) -> None:
        self._run("UPDATE leads SET yougile_task_id=? WHERE id=?", (task_id, lead_id))

    def unclaimed_leads(self, older_than: datetime) -> List[sqlite3.Row]:
        return self._all("SELECT * FROM leads WHERE state='waiting' AND escalated=0 AND created_at<=?",
                         (now_iso(older_than),))

    def mark_escalated(self, lead_id: int) -> None:
        self._run("UPDATE leads SET escalated=1 WHERE id=?", (lead_id,))

    def leads_to_remind(self, now: datetime) -> List[sqlite3.Row]:
        return self._all("SELECT * FROM leads WHERE state='later' AND remind_at!='' AND remind_at<=?",
                         (now_iso(now),))

    def leads_of_manager(self, tg_user_id: int) -> List[sqlite3.Row]:
        return self._all("SELECT * FROM leads WHERE manager_id=? AND state IN ('claimed','meeting','later') "
                         "ORDER BY id", (tg_user_id,))

    def lead_counts(self) -> Dict[str, int]:
        return {r["state"]: r["c"] for r in self._all("SELECT state, COUNT(*) c FROM leads GROUP BY state")}

    # ------------------------------------------------- уведомления и пересылка
    def add_notification(self, lead_id: int, manager_id: int, msg_id: int) -> None:
        self._run("INSERT INTO notifications(lead_id, manager_id, msg_id) VALUES(?,?,?)",
                  (lead_id, manager_id, msg_id))

    def notifications(self, lead_id: int) -> List[sqlite3.Row]:
        return self._all("SELECT * FROM notifications WHERE lead_id=?", (lead_id,))

    def add_relay(self, manager_id: int, msg_id: int, lead_id: int) -> None:
        self._run("INSERT OR REPLACE INTO relay(manager_id, msg_id, lead_id) VALUES(?,?,?)",
                  (manager_id, msg_id, lead_id))

    def relay_lead(self, manager_id: int, msg_id: int) -> Optional[int]:
        row = self._one("SELECT lead_id FROM relay WHERE manager_id=? AND msg_id=?", (manager_id, msg_id))
        return row["lead_id"] if row else None
