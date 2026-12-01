"""Разбор ответа: нейросеть читает весь диалог и решает, интересен ли лиду разговор.

Никаких ключевых слов: одно «Да» без контекста ничего не значит, а в ответ на вопрос — значит.
Каждое решение пишется в лог с причиной (таблица decisions).
"""
from typing import Any, Dict, Iterable

SYSTEM = """Ты разбираешь ответы компаний на первое сообщение менеджера в Telegram. \
Менеджер работает в сервисе, который помогает с негативными отзывами на Яндекс Картах. \
Прочитай ВЕСЬ диалог и реши, что делать с компанией дальше. Метки:

- hot — собеседнику интересно сейчас: соглашается («да», «давайте», «расскажите») в ответ на вопрос \
об отзывах, спрашивает цену, условия, сроки, как это работает, просит позвонить.
- warm — интерес есть, но не сейчас: «может быть», «напишите позже», «после праздников», \
«надо посоветоваться». В remind_days укажи, через сколько дней напомнить (по словам собеседника, \
иначе 7).
- question — задаёт вопрос, не показывая ни интереса, ни отказа: «откуда у вас мой номер?», \
«вы кто?», «вы бот?». question_kind = where_number только для вопросов, откуда номер или контакт; \
для всех остальных вопросов — other.
- no — отказ, раздражение, просьба больше не писать, «не интересно», «уже работаем с другими», \
«у нас всё хорошо».
- not_human — автоответ, бот, рассылка, сообщение не от человека.

confidence — уверенность от 0 до 1. reason — одна строка по-русски, до 120 символов: почему так. \
Если метка не question, question_kind = none. Если метка не warm, remind_days = 0."""

SCHEMA = {
    "type": "object",
    "properties": {
        "label": {"type": "string", "enum": ["hot", "warm", "question", "no", "not_human"]},
        "question_kind": {"type": "string", "enum": ["where_number", "other", "none"]},
        "confidence": {"type": "number"},
        "reason": {"type": "string"},
        "remind_days": {"type": "integer"},
    },
    "required": ["label", "question_kind", "confidence", "reason", "remind_days"],
    "additionalProperties": False,
}

THRESHOLD = 0.6

# ответ на «откуда номер?» — честно и с возможностью отказаться
WHERE_NUMBER_REPLY = ("Номер был указан в карточке вашей компании на Яндекс Картах. "
                      "Если тема неактуальна, напишите, и я больше не побеспокою.")

WHO = {"out": "Менеджер", "auto": "Менеджер", "manager": "Менеджер", "in": "Компания"}


def build_prompt(company: Dict[str, Any], dialog: Iterable[Dict[str, Any]]) -> str:
    lines = [f"Компания: {company.get('name', '')}"]
    if company.get("rating") is not None:
        lines.append(f"Рейтинг на Картах: {company['rating']}, плохих отзывов: "
                     f"{company.get('negative_count', 0)}")
    lines.append("")
    lines.append("Диалог:")
    for m in dialog:
        lines.append(f"{WHO.get(m['direction'], m['direction'])}: {m['text']}")
    return "\n".join(lines)


def route(label: str, confidence: float, question_kind: str = "none",
          threshold: float = THRESHOLD) -> str:
    """Что делать с ответом. Любое сомнение уходит менеджеру, в стоп-лист — только уверенный отказ."""
    unsure = confidence < threshold
    if label == "hot":
        return "manager_doubt" if unsure else "manager_hot"
    if label == "warm":
        return "manager_doubt" if unsure else "manager_warm"
    if label == "question":
        if question_kind == "where_number" and not unsure:
            return "auto_where_number"
        return "manager_question"   # «вы бот?» и прочее — отвечает живой человек
    if unsure:
        return "manager_doubt"
    if label == "no":
        return "stoplist"
    return "ignore"                  # not_human


async def classify(llm, model: str, company: Dict[str, Any],
                   dialog: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    data = await llm.ask_json(model=model, system=SYSTEM, prompt=build_prompt(company, dialog),
                              schema=SCHEMA)
    data["confidence"] = max(0.0, min(1.0, float(data.get("confidence", 0))))
    data["action"] = route(data["label"], data["confidence"], data.get("question_kind", "none"))
    return data
