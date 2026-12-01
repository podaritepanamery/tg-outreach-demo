"""Обращение к Gemini с ответом строго в виде JSON по схеме.

Бесплатный уровень Gemini API: Google может использовать запросы для улучшения своих моделей.
"""
import asyncio
import json
from typing import Any, Dict, Optional

from google import genai
from google.genai import errors, types

# ответ не выдан из-за правил безопасности модели
BLOCKED = {"SAFETY", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "RECITATION"}


class Refused(Exception):
    """Модель не ответила по правилам безопасности — эту компанию пропускаем."""


class LLMUnavailable(Exception):
    """Gemini недоступен, кончился лимит или неверный ключ — компания остаётся в очереди."""


def _name(value: Any) -> str:
    return getattr(value, "name", None) or str(value or "")


RETRY_5XX = (3, 8)        # паузы перед повтором, когда Gemini перегружен (503 и т.п.)
RETRY_429 = (20,)         # минутный лимит — подождать; если дневной, повтор тоже упадёт


class LLM:
    def __init__(self, api_key: str = "", client: Optional[Any] = None, sleep=asyncio.sleep,
                 base_url: str = "", relay_secret: str = ""):
        if client is None:
            options = None
            if base_url:   # посредник (Cloudflare Worker), если Google не пускает с IP сервера
                options = types.HttpOptions(base_url=base_url,
                                            headers={"x-relay-secret": relay_secret} if relay_secret else None)
            client = genai.Client(api_key=api_key or None, http_options=options)
        self.client = client
        self._sleep = sleep

    async def _generate(self, model: str, prompt: str, config) -> Any:
        waits_5xx, waits_429 = list(RETRY_5XX), list(RETRY_429)
        while True:
            try:
                return await self.client.aio.models.generate_content(model=model, contents=prompt, config=config)
            except errors.APIError as e:
                if e.code == 429:
                    if waits_429:
                        await self._sleep(waits_429.pop(0))
                        continue
                    raise LLMUnavailable("лимит бесплатного Gemini исчерпан") from e
                if "location is not supported" in str(e).lower():
                    raise LLMUnavailable("Google не пускает с IP этого сервера (страна не поддерживается): "
                                         "нужен посредник GEMINI_BASE_URL") from e
                if e.code in (400, 401, 403, 404):
                    raise LLMUnavailable(f"Gemini отклонил запрос (код {e.code}): проверьте ключ и модель") from e
                if waits_5xx:
                    await self._sleep(waits_5xx.pop(0))
                    continue
                raise LLMUnavailable(f"Gemini недоступен (код {e.code})") from e

    async def ask_json(self, *, model: str, system: str, prompt: str, schema: Dict[str, Any],
                       max_tokens: int = 2048) -> Dict[str, Any]:
        config = types.GenerateContentConfig(
            system_instruction=system,
            response_mime_type="application/json",
            response_json_schema=schema,
            max_output_tokens=max_tokens,
        )
        resp = await self._generate(model, prompt, config)

        feedback = getattr(resp, "prompt_feedback", None)
        if feedback and feedback.block_reason:
            raise Refused(_name(feedback.block_reason))
        candidates = getattr(resp, "candidates", None) or []
        reason = _name(candidates[0].finish_reason) if candidates else ""
        if reason in BLOCKED:
            raise Refused(reason)
        if reason == "MAX_TOKENS":
            raise ValueError("ответ модели обрезан")
        return json.loads(resp.text or "")
