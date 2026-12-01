"""Кому писать: Telegram из карточки на Картах или мобильный номер.

Порядок: ссылка на Telegram в карточке (там обычно сам владелец или поддержка),
затем мобильный номер (+79…). Городские номера пропускаем: Telegram на них почти не бывает.
"""
import re
from typing import Any, Dict, Optional, Tuple

TG_LINK = re.compile(r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/(.+)$", re.I)
USERNAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{3,31}")
# служебные пути t.me, за которыми нет человека
SERVICE_PATHS = {"joinchat", "addstickers", "addemoji", "share", "s", "c", "proxy", "socks",
                 "iv", "boost", "addlist", "setlanguage", "login", "invoice", "contact"}

Target = Tuple[str, str]   # (kind, value): ("username", "ivan") | ("phone", "+79161234567")


def normalize_mobile(raw: str) -> Optional[str]:
    """Российский мобильный в виде +79XXXXXXXXX, иначе None."""
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 10 and digits.startswith("9"):
        digits = "7" + digits
    elif len(digits) == 11 and digits.startswith("8"):
        digits = "7" + digits[1:]
    if len(digits) == 11 and digits.startswith("79"):
        return "+" + digits
    return None


def parse_tg_link(url: str) -> Optional[Target]:
    m = TG_LINK.match((url or "").strip())
    if not m:
        return None
    first = m.group(1).split("?")[0].strip("/").split("/")[0]
    if first.startswith("+"):
        phone = normalize_mobile(first)       # t.me/+79… — ссылка на номер
        return ("phone", phone) if phone else None   # t.me/+AbCd… — приглашение в группу
    if first.lower() in SERVICE_PATHS or not USERNAME.fullmatch(first):
        return None
    if first.lower().endswith("bot"):
        return None                           # боты сообщения от людей не читают
    return ("username", first.lower())


def pick_target(company: Dict[str, Any]) -> Optional[Target]:
    socials = company.get("socials") or {}
    tg = parse_tg_link(socials.get("telegram", ""))
    if tg:
        return tg
    for phone in company.get("phones") or []:
        mobile = normalize_mobile(phone)
        if mobile:
            return ("phone", mobile)
    wa = re.sub(r"\D", "", socials.get("whatsapp", ""))   # wa.me/7916… — тоже мобильный
    mobile = normalize_mobile(wa) if wa else None
    return ("phone", mobile) if mobile else None
