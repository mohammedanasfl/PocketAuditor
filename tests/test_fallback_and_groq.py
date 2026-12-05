"""The Groq provider (mocked HTTP) and the fallback chain: main provider →
retry once on a temporary error → backup provider."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest
import respx

from app.config import settings
from app.llm.base import AssistantTurn, ChatMessage, LLMDecisionError, ToolCall, ToolSpec
from app.llm.factory import get_provider
from app.llm.fallback import FallbackProvider
from app.llm.gemini import GeminiProvider
from app.llm.groq import GROQ_CHAT_URL, GroqProvider
from app.schemas import MatchDecision

DECISION = {
    "action": "auto_log",
    "matched_expense_id": None,
    "suggested_category": "Food",
    "confidence": 0.9,
    "reasoning": "Swiggy is food delivery.",
}
TXN = {"amount": "380.00", "merchant": "SWIGGY", "txn_date": "2026-12-03"}


@pytest.fixture(autouse=True)
def no_retry_wait(monkeypatch):
    monkeypatch.setattr(settings, "llm_retry_delay_seconds", 0)


def _groq_reply(content: str | None = None, tool_calls: list | None = None) -> httpx.Response:
    message: dict = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return httpx.Response(
        200,
        json={"choices": [{"message": message}], "usage": {"prompt_tokens": 12, "completion_tokens": 5}},
    )


# --- Groq provider -------------------------------------------------------------


@respx.mock
async def test_groq_structured_output_matches_the_other_providers(monkeypatch):
    route = respx.post(GROQ_CHAT_URL).mock(return_value=_groq_reply(json.dumps(DECISION)))
    groq_decision = await GroqProvider(api_key="k", model="openai/gpt-oss-120b").decide_match(TXN, [])

    gemini = GeminiProvider(api_key="k", model="gemini-3.5-flash-lite")

    async def fake_generate(**kwargs):
        return SimpleNamespace(text=json.dumps(DECISION))

    monkeypatch.setattr(gemini._client.aio.models, "generate_content", fake_generate)
    gemini_decision = await gemini.decide_match(TXN, [])

    assert groq_decision == gemini_decision == MatchDecision(**DECISION)
    sent = json.loads(route.calls[0].request.content)
    assert sent["response_format"]["type"] == "json_schema"
    assert sent["response_format"]["json_schema"]["name"] == "MatchDecision"
    assert route.calls[0].request.headers["Authorization"] == "Bearer k"


@respx.mock
async def test_groq_errors_say_whether_a_retry_makes_sense():
    respx.post(GROQ_CHAT_URL).mock(return_value=httpx.Response(503, text="overloaded"))
    with pytest.raises(LLMDecisionError) as overloaded:
        await GroqProvider(api_key="k").decide_match(TXN, [])
    assert overloaded.value.retryable is True

    respx.post(GROQ_CHAT_URL).mock(return_value=httpx.Response(400, text="bad request"))
    with pytest.raises(LLMDecisionError) as bad_request:
        await GroqProvider(api_key="k").decide_match(TXN, [])
    assert bad_request.value.retryable is False


@respx.mock
async def test_groq_invalid_json_is_an_llm_decision_error():
    respx.post(GROQ_CHAT_URL).mock(return_value=_groq_reply("not json"))
    with pytest.raises(LLMDecisionError):
        await GroqProvider(api_key="k").decide_match(TXN, [])


async def test_groq_does_not_read_photos():
    with pytest.raises(NotImplementedError):
        await GroqProvider(api_key="k").extract_receipt(b"img", "image/jpeg")


@respx.mock
async def test_groq_tool_calls_are_parsed_and_results_sent_back():
    route = respx.post(GROQ_CHAT_URL).mock(
        side_effect=[
            _groq_reply(
                None,
                [{"id": "call_1", "type": "function", "function": {"name": "recall_merchant", "arguments": "{}"}}],
            ),
            _groq_reply("Logged it."),
        ]
    )
    provider = GroqProvider(api_key="k")
    tools = [ToolSpec(name="recall_merchant", description="d", parameters={"type": "object", "properties": {}})]

    turn = await provider.chat_with_tools("sys", [ChatMessage(role="user", text="go")], tools)
    assert [(c.id, c.name, c.args) for c in turn.tool_calls] == [("call_1", "recall_merchant", {})]
    assert (turn.input_tokens, turn.output_tokens) == (12, 5)

    history = [
        ChatMessage(role="user", text="go"),
        ChatMessage(role="assistant", turn=turn),
        ChatMessage(role="tool", tool_call=turn.tool_calls[0], result={"remembered_category": "Food"}),
    ]
    final = await provider.chat_with_tools("sys", history, tools)
    assert final.text == "Logged it."

    second = json.loads(route.calls[1].request.content)
    assert second["messages"][0] == {"role": "system", "content": "sys"}
    assert second["messages"][2]["tool_calls"][0]["id"] == "call_1"
    assert second["messages"][3] == {
        "role": "tool",
        "tool_call_id": "call_1",
        "content": json.dumps({"remembered_category": "Food"}),
    }
    assert second["tools"][0]["function"]["name"] == "recall_merchant"


# --- fallback chain ------------------------------------------------------------


class _Scripted:
    """A fake provider whose decide_match / chat_with_tools results are scripted."""

    def __init__(self, results: list) -> None:
        self.results = list(results)
        self.calls = 0

    async def _next(self):
        self.calls += 1
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    async def decide_match(self, transaction, candidates):
        return await self._next()

    async def extract_receipt(self, image_bytes, mime_type):
        return await self._next()

    async def chat_with_tools(self, system, messages, tools):
        return await self._next()


GOOD = MatchDecision(**DECISION)


async def test_main_provider_failing_uses_the_backup():
    gemini = _Scripted([LLMDecisionError("400 location not supported")])
    groq = _Scripted([GOOD])
    chain = FallbackProvider([("gemini", gemini), ("groq", groq)])

    assert await chain.decide_match(TXN, []) == GOOD
    assert (gemini.calls, groq.calls) == (1, 1)  # not retryable → straight to the backup


async def test_a_temporary_error_is_retried_once_before_the_backup():
    gemini = _Scripted([LLMDecisionError("503 high demand", retryable=True), GOOD])
    groq = _Scripted([])
    chain = FallbackProvider([("gemini", gemini), ("groq", groq)])

    assert await chain.decide_match(TXN, []) == GOOD
    assert (gemini.calls, groq.calls) == (2, 0)


async def test_both_failing_raises_and_never_loops():
    gemini = _Scripted([LLMDecisionError("503", retryable=True), LLMDecisionError("503", retryable=True)])
    groq = _Scripted([LLMDecisionError("429", retryable=True), LLMDecisionError("429", retryable=True)])
    chain = FallbackProvider([("gemini", gemini), ("groq", groq)])

    with pytest.raises(LLMDecisionError):
        await chain.decide_match(TXN, [])
    assert (gemini.calls, groq.calls) == (2, 2)


async def test_a_backup_that_cannot_read_photos_reports_the_main_error():
    gemini = _Scripted([LLMDecisionError("400 bad image")])
    chain = FallbackProvider([("gemini", gemini), ("groq", GroqProvider(api_key="k"))])
    with pytest.raises(LLMDecisionError, match="bad image"):
        await chain.extract_receipt(b"img", "image/jpeg")


def _turn(text: str) -> AssistantTurn:
    return AssistantTurn(text=text, tool_calls=[ToolCall(id="c", name="recall_merchant", args={})])


async def test_agent_run_switches_only_at_its_first_call_then_stays():
    gemini = _Scripted([LLMDecisionError("400 location"), _turn("gemini again")])
    groq = _Scripted([_turn("groq starts"), _turn("groq continues")])
    chain = FallbackProvider([("gemini", gemini), ("groq", groq)])

    first = await chain.chat_with_tools("sys", [ChatMessage(role="user", text="go")], [])
    assert first.text == "groq starts" and first.provider_name == "groq"

    history = [ChatMessage(role="user", text="go"), ChatMessage(role="assistant", turn=first)]
    second = await chain.chat_with_tools("sys", history, [])
    assert second.text == "groq continues"  # stays on groq even though gemini would answer now
    assert gemini.calls == 1


async def test_mid_run_failure_does_not_switch_provider():
    gemini = _Scripted([_turn("gemini starts"), LLMDecisionError("400 later")])
    groq = _Scripted([_turn("never used")])
    chain = FallbackProvider([("gemini", gemini), ("groq", groq)])

    first = await chain.chat_with_tools("sys", [ChatMessage(role="user", text="go")], [])
    history = [ChatMessage(role="user", text="go"), ChatMessage(role="assistant", turn=first)]
    with pytest.raises(LLMDecisionError):
        await chain.chat_with_tools("sys", history, [])
    assert groq.calls == 0


# --- wiring --------------------------------------------------------------------


def test_factory_builds_the_chain_only_when_a_different_backup_is_set(monkeypatch):
    monkeypatch.setattr(settings, "llm_provider", "gemini")
    monkeypatch.setattr(settings, "llm_model", "gemini-3.5-flash-lite")
    monkeypatch.setattr(settings, "gemini_api_key", "k")

    monkeypatch.setattr(settings, "llm_fallback_provider", None)
    assert isinstance(get_provider(), GeminiProvider)

    monkeypatch.setattr(settings, "llm_fallback_provider", "gemini")
    assert isinstance(get_provider(), GeminiProvider)

    monkeypatch.setattr(settings, "llm_fallback_provider", "groq")
    monkeypatch.setattr(settings, "llm_fallback_model", None)
    chain = get_provider()
    assert isinstance(chain, FallbackProvider)
    assert [name for name, _ in chain.providers] == ["gemini", "groq"]
    assert chain.providers[1][1]._model == "openai/gpt-oss-120b"


def test_empty_fallback_setting_means_no_backup():
    from app.config import Settings

    assert Settings(database_url="d", telegram_bot_token="t", llm_fallback_provider="").llm_fallback_provider is None


async def test_gemini_marks_503_retryable_and_400_not(monkeypatch):
    from google.genai import errors as genai_errors

    provider = GeminiProvider(api_key="k", model="gemini-3.5-flash-lite")

    async def overloaded(**kwargs):
        raise genai_errors.ServerError(503, {"error": {"message": "high demand"}})

    monkeypatch.setattr(provider._client.aio.models, "generate_content", overloaded)
    with pytest.raises(LLMDecisionError) as exc:
        await provider.decide_match(TXN, [])
    assert exc.value.retryable is True

    async def location(**kwargs):
        raise genai_errors.ClientError(400, {"error": {"message": "User location is not supported"}})

    monkeypatch.setattr(provider._client.aio.models, "generate_content", location)
    with pytest.raises(LLMDecisionError) as exc:
        await provider.decide_match(TXN, [])
    assert exc.value.retryable is False
