"""Первое сообщение компании: шаблон Кирилла, Gemini подставляет только тему плохих отзывов.

    Здравствуйте!
    Заметил у вас на Яндекс картах негативные отзывы на долгие очереди в регистратуре.

    Скажите пожалуйста, занимаетесь ли вы сейчас удалением таких отзывов или было бы интересно это обсудить?
"""
import re
from typing import Any, Dict, List, Tuple

TEMPLATE = ("Здравствуйте!\n"
            "Заметил у вас на Яндекс картах негативные отзывы на {topic}.\n\n"
            "Скажите пожалуйста, занимаетесь ли вы сейчас удалением таких отзывов "
            "или было бы интересно это обсудить?")

SYSTEM = """По плохим отзывам компании на Яндекс Картах назови их главную тему — то, на что \
жалуются чаще всего или в самых свежих отзывах.

Тема подставляется в фразу «Заметил у вас на Яндекс картах негативные отзывы на …», поэтому:
- 2–6 слов в винительном падеже, чтобы фраза читалась естественно: «долгие очереди в регистратуре», \
«грубость администраторов», «завышенные цены на шиномонтаж», «качество стрижки»;
- с маленькой буквы, без точки в конце, без кавычек;
- своими словами: не цитируй отзыв и не называй авторов, имена сотрудников, цифры и цены.

Верни JSON с полем topic."""

SCHEMA = {
    "type": "object",
    "properties": {"topic": {"type": "string"}},
    "required": ["topic"],
    "additionalProperties": False,
}

FALLBACK_TOPIC = "качество обслуживания"   # если у компании нет текстов плохих отзывов
MAX_LEN = 400
MAX_TOPIC = 70
BANNED = (r"https?://", r"\bt\.me/", r"www\.", r"₽", r"\bруб", r"@\w")


def recent_negatives(company: Dict[str, Any], limit: int = 3) -> List[Dict[str, Any]]:
    samples = [s for s in company.get("negative_samples") or [] if (s.get("text") or "").strip()]
    samples.sort(key=lambda s: s.get("date") or "", reverse=True)
    return samples[:limit]


def build_prompt(company: Dict[str, Any]) -> str:
    lines = [f"Компания: {company.get('name', '')}"]
    if company.get("categories"):
        lines.append("Сфера: " + ", ".join(company["categories"][:3]))
    lines.append("Свежие плохие отзывы:")
    for s in recent_negatives(company):
        text = " ".join(s["text"].split())[:300]
        lines.append(f"- {s.get('date', '')}, {s.get('rating', '')} звезды: {text}")
    return "\n".join(lines)


def clean_topic(topic: str) -> str:
    t = " ".join((topic or "").split()).strip(" .!?;:«»\"'")
    t = re.sub(r"^на\s+", "", t, flags=re.I)          # «на долгие очереди» → «долгие очереди»
    return t[:1].lower() + t[1:] if t else ""


def check_topic(topic: str) -> Tuple[bool, str]:
    if not topic:
        return False, "пустая тема"
    if len(topic) > MAX_TOPIC:
        return False, f"тема длиннее {MAX_TOPIC} символов"
    if re.search(r"\d", topic):
        return False, "в теме цифры"
    return True, ""


def render(topic: str) -> str:
    return TEMPLATE.format(topic=topic)


def validate(text: str) -> Tuple[bool, str]:
    t = (text or "").strip()
    if not t:
        return False, "пустой текст"
    if len(t) > MAX_LEN:
        return False, f"длиннее {MAX_LEN} символов"
    for pattern in BANNED:
        if re.search(pattern, t, re.I):
            return False, f"запрещённый фрагмент ({pattern})"
    if "?" not in t:
        return False, "нет вопроса"
    return True, ""


async def compose(llm, model: str, company: Dict[str, Any], attempts: int = 2) -> str:
    """Текст первого сообщения по шаблону. Тема — от Gemini, две попытки; иначе ValueError."""
    if not recent_negatives(company):
        return render(FALLBACK_TOPIC)
    reason = ""
    for _ in range(attempts):
        data = await llm.ask_json(model=model, system=SYSTEM, prompt=build_prompt(company), schema=SCHEMA)
        topic = clean_topic(data.get("topic", ""))
        ok, reason = check_topic(topic)
        if ok:
            text = render(topic)
            ok, reason = validate(text)
            if ok:
                return text
    raise ValueError(f"тема не прошла проверку: {reason}")
