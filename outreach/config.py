"""Настройки из окружения (.env). Секреты живут только в .env, в git они не попадают."""
import os
from dataclasses import dataclass
from datetime import time
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent


def _time(value: str) -> time:
    h, m = value.strip().split(":")
    return time(int(h), int(m))


def _ids(value: str) -> frozenset:
    return frozenset(int(x) for x in value.replace(" ", "").split(",") if x)


@dataclass(frozen=True)
class Settings:
    api_id: int
    api_hash: str
    bot_token: str
    admin_ids: frozenset
    model_compose: str
    model_classify: str
    gemini_api_key: str
    gemini_base_url: str
    gemini_relay_secret: str
    podbor_db: Path
    db_path: Path
    sessions_dir: Path
    daily_limit: int
    window_start: time
    window_end: time
    tz: ZoneInfo
    min_gap_min: int
    claim_timeout_min: int
    digest_at: time
    dry_run: bool
    yougile_key: str
    yougile_column_claimed: str
    yougile_column_meeting: str
    webapp_url: str
    webapp_port: int


def load(env_file: Path = ROOT / ".env") -> Settings:
    load_dotenv(env_file)
    g = os.getenv
    data = Path(g("DATA_DIR", str(ROOT / "data")))
    return Settings(
        api_id=int(g("TG_API_ID", "0") or 0),
        api_hash=g("TG_API_HASH", ""),
        bot_token=g("BOT_TOKEN", ""),
        admin_ids=_ids(g("ADMIN_IDS", "")),
        model_compose=g("MODEL_COMPOSE", "gemini-3.5-flash-lite"),
        model_classify=g("MODEL_CLASSIFY", "gemini-3.5-flash-lite"),
        gemini_api_key=g("GEMINI_API_KEY", ""),
        gemini_base_url=g("GEMINI_BASE_URL", ""),
        gemini_relay_secret=g("GEMINI_RELAY_SECRET", ""),
        podbor_db=Path(g("PODBOR_DB", str(ROOT / "data" / "leads.db"))),
        db_path=data / "outreach.db",
        sessions_dir=Path(g("SESSIONS_DIR", str(ROOT / "sessions"))),
        daily_limit=int(g("DAILY_LIMIT", "20")),
        window_start=_time(g("WINDOW_START", "11:00")),
        window_end=_time(g("WINDOW_END", "17:00")),
        tz=ZoneInfo(g("TIMEZONE", "Europe/Moscow")),
        min_gap_min=int(g("MIN_GAP_MIN", "7")),
        claim_timeout_min=int(g("CLAIM_TIMEOUT_MIN", "15")),
        digest_at=_time(g("DIGEST_AT", "18:00")),
        dry_run=g("DRY_RUN", "1") != "0",
        yougile_key=g("YOUGILE_KEY", ""),
        yougile_column_claimed=g("YOUGILE_COLUMN_CLAIMED", ""),
        yougile_column_meeting=g("YOUGILE_COLUMN_MEETING", ""),
        webapp_url=g("WEBAPP_URL", ""),
        webapp_port=int(g("WEBAPP_PORT", "8770")),
    )


def telethon_proxy():
    """Прокси для Telethon из TELEGRAM_PROXY (http://хост:порт), иначе None.

    На российском сервере Telegram доступен только через туннель в Амстердам (ru-tunnel):
    TELEGRAM_PROXY=http://172.17.0.1:3128 задаётся в docker-compose.yml.
    """
    from urllib.parse import urlparse
    url = os.getenv("TELEGRAM_PROXY", "").strip()
    if not url:
        return None
    u = urlparse(url)
    return {"proxy_type": u.scheme or "http", "addr": u.hostname, "port": u.port, "rdns": True}
