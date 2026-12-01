import asyncio
from types import SimpleNamespace

import pytest
from google.genai import errors, types

from outreach.llm import LLM, LLMUnavailable, Refused

SCHEMA = {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}


class FakeModels:
    def __init__(self, *results):
        self.results = list(results)
        self.kwargs = None
        self.calls = 0

    async def generate_content(self, **kwargs):
        self.kwargs = kwargs
        self.calls += 1
        result = self.results.pop(0) if len(self.results) > 1 else self.results[0]
        if isinstance(result, Exception):
            raise result
        return result


async def no_sleep(_):
    return None


def make(*results):
    models = FakeModels(*results)
    return LLM(client=SimpleNamespace(aio=SimpleNamespace(models=models)), sleep=no_sleep), models


def api_error(code):
    body = {"error": {"code": code, "message": "x", "status": "X"}}
    return errors.ClientError(code, body) if code < 500 else errors.ServerError(code, body)


def resp(text="", finish=types.FinishReason.STOP, block=None):
    return SimpleNamespace(
        text=text,
        prompt_feedback=SimpleNamespace(block_reason=block) if block else None,
        candidates=[SimpleNamespace(finish_reason=finish)],
    )


def ask(llm):
    return asyncio.run(llm.ask_json(model="gemini-3.5-flash-lite", system="sys", prompt="p", schema=SCHEMA))


def test_json_answer_and_request_shape():
    llm, models = make(resp('{"text": "Здравствуйте!"}'))
    assert ask(llm) == {"text": "Здравствуйте!"}
    cfg = models.kwargs["config"]
    assert models.kwargs["model"] == "gemini-3.5-flash-lite" and models.kwargs["contents"] == "p"
    assert cfg.system_instruction == "sys" and cfg.response_mime_type == "application/json"
    assert cfg.response_json_schema == SCHEMA


def test_safety_block_is_refused():
    with pytest.raises(Refused):
        ask(make(resp(finish=types.FinishReason.SAFETY))[0])
    with pytest.raises(Refused):
        ask(make(resp(block=types.BlockedReason.SAFETY))[0])


def test_cut_answer_is_value_error():
    with pytest.raises(ValueError):
        ask(make(resp('{"text": "Здрав', finish=types.FinishReason.MAX_TOKENS))[0])


@pytest.mark.parametrize("code,words,calls", [(429, "лимит", 2), (403, "ключ", 1), (503, "недоступен", 3)])
def test_api_errors_keep_company_in_queue(code, words, calls):
    llm, models = make(api_error(code))
    with pytest.raises(LLMUnavailable, match=words):
        ask(llm)
    assert models.calls == calls


def test_unsupported_location_is_explained():
    err = errors.ClientError(400, {"error": {"code": 400, "status": "FAILED_PRECONDITION",
                                             "message": "User location is not supported for the API use."}})
    with pytest.raises(LLMUnavailable, match="посредник"):
        ask(make(err)[0])


def test_overloaded_gemini_is_retried():
    llm, models = make(api_error(503), api_error(503), resp('{"text": "ок"}'))
    assert ask(llm) == {"text": "ок"} and models.calls == 3
