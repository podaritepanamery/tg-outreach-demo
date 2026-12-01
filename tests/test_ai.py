import asyncio

import pytest

from outreach.classify import build_prompt as classify_prompt, classify, route
from outreach.compose import build_prompt, compose, validate
from tests.conftest import GOOD_TEXT, FakeLLM, company


def test_validate():
    assert validate(GOOD_TEXT) == (True, "")
    assert not validate("Здравствуйте! " + "а" * 450 + "?")[0]
    assert not validate("Здравствуйте! Посмотрите https://site.ru ?")[0]
    assert not validate("Здравствуйте! Стоит 5000 ₽. Интересно?")[0]
    assert not validate("Здравствуйте! Пишу по отзывам.")[0]          # нет вопроса


def test_prompt_takes_three_freshest_negatives():
    c = company("1")
    c["negative_samples"] = [
        {"rating": 1, "text": f"отзыв {d}", "date": f"2026-0{d}-01"} for d in range(1, 6)
    ] + [{"rating": 2, "text": "  ", "date": "2026-09-01"}]
    p = build_prompt(c)
    assert "отзыв 5" in p and "отзыв 4" in p and "отзыв 3" in p
    assert "отзыв 2" not in p


def test_compose_retries_bad_text_once():
    llm = FakeLLM()
    llm.compose_topics = ["очереди 5 часов", "На долгие очереди в регистратуре."]
    assert asyncio.run(compose(llm, "m", company("1"))) == GOOD_TEXT
    llm.compose_topics = ["", "а" * 90]
    with pytest.raises(ValueError):
        asyncio.run(compose(llm, "m", company("1")))


@pytest.mark.parametrize("label,conf,qk,expected", [
    ("hot", 0.9, "none", "manager_hot"),
    ("hot", 0.3, "none", "manager_doubt"),
    ("warm", 0.8, "none", "manager_warm"),
    ("question", 0.9, "where_number", "auto_where_number"),
    ("question", 0.4, "where_number", "manager_question"),
    ("question", 0.9, "other", "manager_question"),   # «вы бот?» — отвечает человек
    ("no", 0.9, "none", "stoplist"),
    ("no", 0.5, "none", "manager_doubt"),              # неуверенный отказ — не теряем
    ("not_human", 0.9, "none", "ignore"),
    ("not_human", 0.2, "none", "manager_doubt"),
])
def test_route(label, conf, qk, expected):
    assert route(label, conf, qk) == expected


def test_classify_reads_whole_dialog():
    llm = FakeLLM()
    llm.classify_results = [{"label": "hot", "question_kind": "none", "confidence": 1.7,
                             "reason": "ответил «да» на вопрос", "remind_days": 0}]
    dialog = [{"direction": "out", "text": "Работаете с отзывами?"}, {"direction": "in", "text": "Да"}]
    res = asyncio.run(classify(llm, "m", company("1"), dialog))
    assert res["confidence"] == 1.0 and res["action"] == "manager_hot"
    p = classify_prompt(company("1"), dialog)
    assert "Менеджер: Работаете с отзывами?" in p and "Компания: Да" in p


def test_message_follows_kirills_template():
    assert GOOD_TEXT == (
        "Здравствуйте!\n"
        "Заметил у вас на Яндекс картах негативные отзывы на долгие очереди в регистратуре.\n\n"
        "Скажите пожалуйста, занимаетесь ли вы сейчас удалением таких отзывов или было бы интересно это обсудить?")


def test_no_review_texts_uses_neutral_topic_without_ai():
    llm = FakeLLM()
    c = company("1")
    c["negative_samples"] = []
    text = asyncio.run(compose(llm, "m", c))
    assert "негативные отзывы на качество обслуживания." in text and llm.calls == 0
