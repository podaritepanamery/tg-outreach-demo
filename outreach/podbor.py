"""Чтение базы «Подбора компаний» (leads.db). Только чтение: в базу Подбора ничего не пишем."""
import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List

COLUMNS = ("yandex_id, name, rating, negative_count, phones, socials, negative_samples, "
           "categories, city, address, yougile_task_id, status")


def _json(value: str, default):
    try:
        return json.loads(value) if value else default
    except (TypeError, ValueError):
        return default


def task_id_for(path: Path, company_id: str) -> str:
    """Свежий id сделки YouGile из Подбора: компанию могли отправить в CRM уже после импорта."""
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            row = con.execute("SELECT yougile_task_id FROM companies WHERE yandex_id=?",
                              (company_id,)).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return ""
    return (row[0] or "") if row else ""


def load_companies(path: Path) -> List[Dict[str, Any]]:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(f"SELECT {COLUMNS} FROM companies").fetchall()
    finally:
        con.close()
    out = []
    for r in rows:
        out.append({
            "company_id": r["yandex_id"],
            "name": r["name"] or "",
            "rating": r["rating"],
            "negative_count": r["negative_count"] or 0,
            "phones": _json(r["phones"], []),
            "socials": _json(r["socials"], {}),
            "negative_samples": _json(r["negative_samples"], []),
            "categories": _json(r["categories"], []),
            "city": r["city"] or "",
            "address": r["address"] or "",
            "yougile_task_id": r["yougile_task_id"] or "",
            "status": r["status"] or "",       # sent — уже в CRM, её обзванивают менеджеры
        })
    return out
