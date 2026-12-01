"""YouGile: когда менеджер забрал лида — сделка назначается на него, диалог уходит в комментарий.

Если сделку уже завёл Подбор (yougile_task_id в базе Подбора), обновляем её.
Если нет — создаём задачу в колонке YOUGILE_COLUMN_CLAIMED.
"""
import asyncio
from typing import Any, Dict, Optional

import httpx

BASE = "https://yougile.com/api-v2"


class YouGile:
    def __init__(self, key: str):
        self.headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
        self._users: Optional[Dict[str, str]] = None

    async def _req(self, method: str, path: str, **kw) -> Any:
        async with httpx.AsyncClient(timeout=30) as c:
            for attempt in range(2):
                r = await c.request(method, f"{BASE}{path}", headers=self.headers, **kw)
                if r.status_code == 429 and attempt == 0:
                    await asyncio.sleep(min(float(r.headers.get("retry-after", "10") or 10), 60))
                    continue
                r.raise_for_status()
                return r.json() if r.content else {}

    async def user_id(self, email: str) -> Optional[str]:
        if self._users is None:
            data = await self._req("GET", "/users", params={"limit": 1000})
            items = data.get("content", data) if isinstance(data, dict) else data
            self._users = {(u.get("email") or "").lower(): u["id"] for u in items if u.get("id")}
        return self._users.get((email or "").lower())

    async def update_task(self, task_id: str, body: Dict[str, Any]) -> None:
        await self._req("PUT", f"/tasks/{task_id}", json=body)

    async def create_task(self, column_id: str, title: str, description: str, assigned: list) -> str:
        data = await self._req("POST", "/tasks", json={
            "title": title, "columnId": column_id, "description": description, "assigned": assigned})
        return data.get("id", "")

    async def comment(self, task_id: str, text: str) -> None:
        await self._req("POST", f"/chats/{task_id}/messages", json={"text": text})


async def sync_claim(yg: YouGile, cfg, manager, company: Dict[str, Any], dialog_text: str,
                     task_id: str) -> Dict[str, Any]:
    """Назначить сделку на менеджера и положить в неё переписку. Возвращает {"task_id", "note"}."""
    yid = manager["yougile_id"] or (await yg.user_id(manager["yougile_email"]) or "")
    assigned = [yid] if yid else []
    if task_id:
        body: Dict[str, Any] = {}
        if assigned:
            body["assigned"] = assigned
        if cfg.yougile_column_claimed:
            body["columnId"] = cfg.yougile_column_claimed
        if body:
            await yg.update_task(task_id, body)
        await yg.comment(task_id, "Переписка в Telegram:\n" + dialog_text)
        note = "сделка из Подбора назначена на вас" if assigned else \
            "сделка обновлена, но ваш email не найден в YouGile — назначьте себя вручную"
        return {"task_id": task_id, "yougile_id": yid, "note": note}
    if not cfg.yougile_column_claimed:
        return {"task_id": "", "yougile_id": yid, "note": "колонка YouGile не настроена — сделка не создана"}
    if not assigned:
        return {"task_id": "", "yougile_id": "", "note": "ваш email не найден в YouGile — сделка не создана"}
    title = f"Сделка с {company.get('name', '')}"
    desc = (f"{company.get('city', '')}, рейтинг {company.get('rating')}, плохих отзывов "
            f"{company.get('negative_count', 0)}\n\nПереписка в Telegram:\n{dialog_text}")
    new_id = await yg.create_task(cfg.yougile_column_claimed, title, desc, assigned)
    return {"task_id": new_id, "yougile_id": yid, "note": "сделка создана в YouGile"}


# ------------------------------------------------- сделка из мини-приложения
def podbor_settings(config_path) -> Dict[str, str]:
    """Ключ и CRM-колонка YouGile из настроек Подбора (тот же проект «удалитьотзыв.рф»)."""
    import json
    from pathlib import Path
    p = Path(config_path)
    if not p.exists():
        return {}
    c = json.loads(p.read_text(encoding="utf-8"))
    return {"key": c.get("yougile_key", ""), "project_id": c.get("target_project_id", ""),
            "column_id": c.get("target_column_id", ""), "self_id": c.get("yougile_self_id", ""),
            "column_name": c.get("target_column_name", "")}


async def _user_by_name(yg: YouGile, name: str) -> Optional[str]:
    if not name:
        return None
    data = await yg._req("GET", "/users", params={"limit": 1000})
    items = data.get("content", data) if isinstance(data, dict) else data
    want = " ".join(name.lower().split())
    for u in items:
        if " ".join((u.get("realName") or "").lower().split()) == want:
            return u.get("id")
    return None


def deal_comment(target, company: Dict[str, Any]) -> str:
    lines = ["Заявка из Telegram-рассылки."]
    if target["peer_name"]:
        lines.append(f"Контакт: {target['peer_name']}")
    if target["peer_username"]:
        lines.append(f"Telegram: @{target['peer_username']} (https://t.me/{target['peer_username']})")
    if target["kind"] == "phone":
        lines.append(f"Телефон: {target['value']}")
    place = ", ".join(x for x in (company.get("city"), company.get("address")) if x)
    lines.append(f"Компания: {company.get('name', '')}" + (f", {place}" if place else ""))
    if company.get("rating") is not None:
        lines.append(f"Рейтинг на Картах: {company['rating']}, плохих отзывов: {company.get('negative_count', 0)}")
    return "\n".join(lines)


async def create_deal(yg: YouGile, settings: Dict[str, str], target, company: Dict[str, Any],
                      manager_name: str) -> str:
    """Новая сделка в CRM-проекте: организация, контакт (имя и ник), задача в колонке, комментарий.
    Возвращает id задачи. Ведёт сделку дальше менеджер сам."""
    project = settings.get("project_id", "")
    org = await yg._req("POST", "/crm/organizations", json={"title": company.get("name") or target["company_name"],
                                                             "projectId": project})
    org_id = org.get("id", "")
    who = target["peer_name"] or (f"@{target['peer_username']}" if target["peer_username"] else "")
    title = f"{who} (@{target['peer_username']})" if target["peer_name"] and target["peer_username"] else (
        who or f"Контакт {company.get('name', '')}")
    fields: Dict[str, Any] = {"organizations": [org_id]} if org_id else {}
    if target["kind"] == "phone":
        fields["phone"] = target["value"]
    contact = await yg._req("POST", "/crm/contact-persons", json={"title": title, "projectId": project,
                                                                  "fields": fields})
    contact_id = contact.get("id", "")
    assignee = await _user_by_name(yg, manager_name) or settings.get("self_id", "")
    task = await yg._req("POST", "/tasks", json={
        "title": f"Сделка с {company.get('name') or target['company_name']}",
        "columnId": settings["column_id"], "assigned": [assignee] if assignee else []})
    task_id = task.get("id", "")
    if task_id and org_id:
        deal: Dict[str, Any] = {"organizationId": org_id, "dealAmount": 0}
        if contact_id:
            deal["contactPersonIds"] = [contact_id]
        await yg._req("PUT", f"/tasks/{task_id}", json={"deal": deal})
    if task_id:
        await yg.comment(task_id, deal_comment(target, company))
    return task_id
