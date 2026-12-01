"""Живой сквозной тест: «компанией» выступает свой аккаунт, все тестовые следы потом убираются.

    python -m outreach.qa_e2e setup <peer_id> [account_id]   — чат аккаунта-отправителя с peer_id
                                                              становится тестовой «компанией»
    python -m outreach.qa_e2e status                          — где сейчас тестовый лид
    python -m outreach.qa_e2e cleanup                         — удалить тестовую компанию, лид, переписку

Дальше вручную: «компания» отвечает аккаунту-отправителю «Да, расскажите подробнее» →
через ~45 с заявка появляется в группе → «Забрать» → переписка в личке с ботом.
"""
import json
import sys

from .compose import render
from .config import load
from .db import DB

QA_ID = "qa-e2e"
QA_COMPANY = {
    "company_id": QA_ID, "name": "QA-тест (не клиент)", "rating": 4.2, "negative_count": 7,
    "phones": [], "socials": {}, "categories": ["Тест"], "city": "Тест", "address": "",
    "yougile_task_id": "", "status": "new",
    "negative_samples": [{"rating": 1, "text": "Долго ждали заказ", "date": "2026-11-20"}],
}
FIRST = render("долгое ожидание заказов")


def setup(db: DB, peer_id: int, account_id: int) -> None:
    cleanup(db, quiet=True)
    db.upsert_target(QA_ID, QA_COMPANY["name"], "username", f"{QA_ID}-{peer_id}", QA_COMPANY)
    t = db._one("SELECT id FROM targets WHERE company_id=?", (QA_ID,))
    db.mark_target(t["id"], "sent", account_id=account_id, peer_id=peer_id, sent=True)
    db.add_message(t["id"], account_id, "out", FIRST)
    print(f"Тестовая компания #{t['id']}: аккаунт {account_id} ↔ peer {peer_id}. Первое сообщение:\n{FIRST}")


def status(db: DB) -> None:
    t = db._one("SELECT * FROM targets WHERE company_id=?", (QA_ID,))
    if not t:
        print("Тестовой компании нет.")
        return
    lead = db.lead_for_target(t["id"])
    print("компания:", t["status"], t["reason"])
    print("решения ИИ:", [tuple(r) for r in db._all(
        "SELECT label, action, round(confidence,2), reason FROM decisions WHERE target_id=?", (t["id"],))])
    print("лид:", dict(lead) if lead else None)
    if lead:
        print("уведомления:", [tuple(r) for r in db.notifications(lead["id"])])
    print("переписка:", [(m["direction"], m["text"][:80]) for m in db.dialog(t["id"])])


def cleanup(db: DB, quiet: bool = False) -> None:
    t = db._one("SELECT * FROM targets WHERE company_id=?", (QA_ID,))
    if t:
        lead = db.lead_for_target(t["id"])
        if lead:
            for table in ("notifications", "relay"):
                db._run(f"DELETE FROM {table} WHERE lead_id=?", (lead["id"],))
            db._run("UPDATE managers SET current_lead=NULL WHERE current_lead=?", (lead["id"],))
            db._run("DELETE FROM leads WHERE id=?", (lead["id"],))
        for table in ("messages", "decisions"):
            db._run(f"DELETE FROM {table} WHERE target_id=?", (t["id"],))
        db._run("DELETE FROM stoplist WHERE value IN (?, ?)", (t["value"], QA_ID))
        db._run("DELETE FROM targets WHERE id=?", (t["id"],))
    if not quiet:
        print("Тестовые данные убраны." if t else "Убирать нечего.")


if __name__ == "__main__":
    db = DB(load().db_path)
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "setup":
        setup(db, int(sys.argv[2]), int(sys.argv[3]) if len(sys.argv) > 3 else 1)
    elif cmd == "cleanup":
        cleanup(db)
    else:
        status(db)
