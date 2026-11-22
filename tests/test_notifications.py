import json

import pytest

import geo_context
import llm_client
import notifications
from notifications import JourneyDraft, WeeklyNotifier
from tests.test_geo_context import make_position

ARTICLES = [
    geo_context.WikiArticle(title="Русский (остров)", text="…", source=geo_context.SOURCE_OSM),
    geo_context.WikiArticle(title="Uraga Channel", text="…", source=geo_context.SOURCE_OSM, lang="en"),
]
GOOD_TEXT = "Плывём мимо острова Русский. " * 15


def test_parse_journey_response_accepts_json_with_facts():
    raw = "```json\n" + json.dumps({"text": "Пост", "facts": [{"fact": "Факт", "source": "Русский (остров)"}]},
                                   ensure_ascii=False) + "\n```"
    assert notifications.parse_journey_response(raw) == ("Пост", [{"fact": "Факт", "source": "Русский (остров)"}])


@pytest.mark.parametrize("raw", ["Просто текст без JSON", '{"text": ""}', '{"text": "обрыв', "[1, 2]"])
def test_parse_journey_response_rejects_non_json(raw):
    assert notifications.parse_journey_response(raw) is None


def test_parse_journey_response_accepts_legacy_topics():
    text, facts = notifications.parse_journey_response('{"text": "Пост", "topics": ["факт"]}')
    assert facts == [{"fact": "факт", "source": ""}]


def test_parse_fact_check_response():
    raw = json.dumps({"verdict": "fixed", "issues": ["дата"], "text": "Новый", "facts": []}, ensure_ascii=False)
    assert notifications.parse_fact_check_response(raw) == {
        "verdict": "fixed", "issues": ["дата"], "text": "Новый", "facts": []}
    assert notifications.parse_fact_check_response('{"verdict": "fixed", "text": ""}') is None
    assert notifications.parse_fact_check_response('{"verdict": "maybe"}') is None


@pytest.mark.parametrize("text, problem", [
    ("коротко", "короткий"),
    ("а" * 2000, "длинный"),
    (GOOD_TEXT + '{"text": "x"}', "разметка"),
    (GOOD_TEXT + "<think>", "разметка"),
])
def test_validate_post_text_problems(text, problem):
    assert problem in notifications.validate_post_text(text)


def test_validate_post_text_ok():
    assert notifications.validate_post_text(GOOD_TEXT) is None
    assert notifications.validate_post_text("Плывём дальше, до мыса 20 км. " * 6, min_chars=150) is None


def test_unsupported_facts_and_cited_titles():
    facts = [
        {"fact": "a", "source": "«Русский (остров)»"},
        {"fact": "b", "source": "uraga channel"},
        {"fact": "c", "source": "объекты поблизости"},
        {"fact": "d", "source": "общеизвестно"},
        {"fact": "e", "source": ""},
    ]
    unsupported = notifications.find_unsupported_facts(facts, ARTICLES)
    assert [f["fact"] for f in unsupported] == ["d", "e"]
    assert notifications.cited_titles(facts, ARTICLES) == ["Русский (остров)", "Uraga Channel"]


def test_cited_titles_prefers_exact_and_longest_match():
    articles = [
        geo_context.WikiArticle(title="Находка", text="", source=geo_context.SOURCE_OSM),
        geo_context.WikiArticle(title="Находка (залив)", text="", source=geo_context.SOURCE_OSM),
    ]
    facts = [{"fact": "a", "source": "Находка (залив)"}, {"fact": "b", "source": "статья Находка (залив)"},
             {"fact": "c", "source": "Находка"}]
    assert notifications.cited_titles(facts, articles) == ["Находка (залив)", "Находка"]


def test_message_html_escapes_text_and_links_sources():
    draft = JourneyDraft(text="Рыба < кит & дельфин", facts=[{"fact": "a", "source": "Uraga Channel"}],
                         position=make_position(), articles=ARTICLES)
    message = draft.message_html()
    assert message.startswith("Рыба &lt; кит &amp; дельфин")
    assert '<a href="https://en.wikipedia.org/wiki/Uraga_Channel">Uraga Channel</a>' in message
    assert "Русский" not in message


def test_split_message():
    paragraphs = ["а" * 3000, "б" * 3000, "в" * 100]
    chunks = notifications.split_message("\n\n".join(paragraphs))
    assert chunks == ["а" * 3000, "б" * 3000 + "\n\n" + "в" * 100]
    assert all(len(c) <= 4096 for c in notifications.split_message("г" * 9000))


def _draft(facts):
    return JourneyDraft(text=GOOD_TEXT, facts=facts, position=make_position(), articles=ARTICLES)


def _fake_llm(monkeypatch, response):
    def complete(*args, **kwargs):
        if isinstance(response, Exception):
            raise response
        return response
    monkeypatch.setattr(llm_client, "complete", complete)


def test_fact_check_unavailable_without_unsupported_marks_skipped(monkeypatch):
    _fake_llm(monkeypatch, llm_client.LLMError("timeout"))
    draft = WeeklyNotifier.fact_check(_draft([{"fact": "a", "source": "Uraga Channel"}]), geo_context.GeoContext())
    assert "недоступна" in draft.check_skipped


def test_fact_check_unavailable_with_unsupported_raises(monkeypatch):
    _fake_llm(monkeypatch, llm_client.LLMError("timeout"))
    with pytest.raises(llm_client.LLMError):
        WeeklyNotifier.fact_check(_draft([{"fact": "a", "source": "выдумка"}]), geo_context.GeoContext())


def test_fact_check_rejects_bad_fixed_text(monkeypatch):
    _fake_llm(monkeypatch, json.dumps({"verdict": "fixed", "issues": ["x"], "text": "коротко"}))
    with pytest.raises(llm_client.LLMError):
        WeeklyNotifier.fact_check(_draft([]), geo_context.GeoContext())


def test_fact_check_fixed_drops_unsupported_facts(monkeypatch):
    fixed_text = ("Исправленный пост про остров. " * 12).strip()
    _fake_llm(monkeypatch, json.dumps({"verdict": "fixed", "issues": ["дата"], "text": fixed_text}, ensure_ascii=False))
    draft = WeeklyNotifier.fact_check(
        _draft([{"fact": "a", "source": "Uraga Channel"}, {"fact": "b", "source": "выдумка"}]),
        geo_context.GeoContext(),
    )
    assert draft.text == fixed_text
    assert draft.topics == ["a"]
    assert draft.sources == ["Uraga Channel"]


def _stats(days_by_name: dict[str, list[int]]) -> str:
    import pandas as pd
    from datetime import date
    period_df = pd.DataFrame(days_by_name, index=pd.date_range("2026-11-02", periods=7))
    return notifications.build_weekly_stats_text(period_df, date(2026, 11, 2), date(2026, 11, 8))


def test_stats_top3_meters_with_tie_and_no_days_line_for_single_days():
    text = _stats({
        "Вася": [3000, 0, 0, 0, 0, 0, 0],
        "Петя": [0, 2000, 0, 0, 0, 0, 0],
        "Маша": [0, 0, 1500, 0, 0, 0, 0],
        "Оля": [0, 0, 0, 1500, 0, 0, 0],
        "Коля": [0, 0, 0, 0, 1000, 0, 0],
        "Ноль": [0, 0, 0, 0, 0, 0, 0],
    })
    assert "Больше всего на этой неделе проплыли:\n• Вася — 3 000 м\n• Петя — 2 000 м\n" in text
    assert "• Маша — 1 500 м" in text and "• Оля — 1 500 м" in text
    assert "Коля" not in text and "Ноль" not in text
    assert "тренировал" not in text


def test_stats_days_leaders():
    one = _stats({"Вася": [500, 500, 500, 0, 0, 0, 0], "Петя": [5000, 500, 0, 0, 0, 0, 0]})
    assert text_end(one) == "Больше всего на этой неделе тренировался(-лась) Вася — 3 дня"
    many = _stats({"Вася": [500, 500, 0, 0, 0, 0, 0], "Петя": [0, 0, 500, 500, 0, 0, 0],
                   "Маша": [0, 0, 0, 0, 900, 0, 0]})
    assert text_end(many) == "Больше всего на этой неделе тренировались Вася и Петя — по 2 дня"


def text_end(text: str) -> str:
    return text.splitlines()[-1]
