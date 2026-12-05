"""Groq-backed LLMProvider — the backup provider when Gemini fails.

Groq speaks the OpenAI chat-completions format, so this talks to it with
plain httpx (no extra SDK). Same contract as the other providers: the same
prompts, the same JSON Schemas, the same Pydantic models, and every error
turns into LLMDecisionError.

Receipt photos are not supported here (extract_receipt raises
NotImplementedError); the fallback chain then uses the next provider.
"""

from __future__ import annotations

import json
import logging
from typing import TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from app.config import settings
from app.llm.base import (
    AssistantTurn,
    ChatMessage,
    LLMDecisionError,
    ToolCall,
    ToolSpec,
    is_retryable_status,
    sanitize_schema_for_llm,
)
from app.llm.prompts import (
    AUDIT_SYSTEM,
    DECIDE_SYSTEM,
    INTERPRET_QUERY_SYSTEM,
    PARSE_SYSTEM,
    build_audit_payload,
    build_decide_payload,
    build_interpret_query_payload,
    build_parse_payload,
)
from app.schemas import AuditReport, ExtractedReceipt, LLMExtraction, MatchDecision, QueryIntent
from app.timeutil import local_today

logger = logging.getLogger(__name__)

GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"
_TIMEOUT_SECONDS = 60.0

ModelT = TypeVar("ModelT", bound=BaseModel)


class GroqProvider:
    def __init__(self, api_key: str | None = None, model: str | None = None) -> None:
        self._api_key = api_key or settings.groq_api_key or ""
        self._model = model or settings.groq_model

    async def _post(self, body: dict) -> dict:
        """One chat-completions request. Every failure → LLMDecisionError."""
        headers = {"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"}
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
                response = await client.post(GROQ_CHAT_URL, json=body, headers=headers)
        except httpx.HTTPError as exc:
            raise LLMDecisionError(f"Groq request failed: {exc}", retryable=True) from exc
        if response.status_code != 200:
            raise LLMDecisionError(
                f"Groq request failed: {response.status_code} {response.text[:300]}",
                retryable=is_retryable_status(response.status_code),
            )
        return response.json()

    async def _structured(self, system: str, user: str, model_class: type[ModelT]) -> ModelT:
        """Ask for JSON matching the model's schema, then validate it with Pydantic."""
        body = {
            "model": self._model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "response_format": {
                "type": "json_schema",
                # strict=false: best effort; our own Pydantic check below is the real gate.
                "json_schema": {
                    "name": model_class.__name__,
                    "schema": sanitize_schema_for_llm(model_class.model_json_schema()),
                    "strict": False,
                },
            },
            "temperature": 0,
        }
        data = await self._post(body)
        try:
            content = data["choices"][0]["message"]["content"] or ""
            return model_class.model_validate_json(content)
        except (KeyError, IndexError, ValidationError, json.JSONDecodeError) as exc:
            logger.warning("Groq: invalid %s response: %s", model_class.__name__, exc)
            raise LLMDecisionError(f"Groq returned an invalid {model_class.__name__}: {exc}") from exc

    async def decide_match(self, transaction: dict, candidates: list[dict]) -> MatchDecision:
        logger.info("Groq.decide_match: model=%s candidates=%d", self._model, len(candidates))
        return await self._structured(DECIDE_SYSTEM, build_decide_payload(transaction, candidates), MatchDecision)

    async def parse_transaction(self, raw_text: str) -> LLMExtraction:
        logger.info("Groq.parse_transaction: model=%s", self._model)
        payload = build_parse_payload(raw_text, reference_date=local_today())
        return await self._structured(PARSE_SYSTEM, payload, LLMExtraction)

    async def extract_receipt(self, image_bytes: bytes, mime_type: str) -> ExtractedReceipt:
        raise NotImplementedError("Groq provider does not read receipt photos")

    async def interpret_query(self, question: str) -> QueryIntent:
        logger.info("Groq.interpret_query: model=%s", self._model)
        payload = build_interpret_query_payload(question, reference_date=local_today())
        return await self._structured(INTERPRET_QUERY_SYSTEM, payload, QueryIntent)

    async def audit_finances(self, snapshot: dict) -> AuditReport:
        logger.info("Groq.audit_finances: model=%s", self._model)
        return await self._structured(AUDIT_SYSTEM, build_audit_payload(snapshot), AuditReport)

    # --- tool calling (agent loop) ----------------------------------------

    async def chat_with_tools(self, system: str, messages: list[ChatMessage], tools: list[ToolSpec]) -> AssistantTurn:
        logger.info("Groq.chat_with_tools: model=%s messages=%d tools=%d", self._model, len(messages), len(tools))
        body = {
            "model": self._model,
            "messages": [{"role": "system", "content": system}] + _to_openai_messages(messages),
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": sanitize_schema_for_llm(tool.parameters),
                    },
                }
                for tool in tools
            ],
            "tool_choice": "auto",
            "temperature": 0,
        }
        data = await self._post(body)
        try:
            message = data["choices"][0]["message"]
        except (KeyError, IndexError) as exc:
            raise LLMDecisionError(f"Groq returned no message: {exc}") from exc

        tool_calls: list[ToolCall] = []
        for call in message.get("tool_calls") or []:
            function = call.get("function", {})
            try:
                args = json.loads(function.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}  # bad JSON → the tool's argument check reports it to the model
            tool_calls.append(ToolCall(id=call.get("id", ""), name=function.get("name", ""), args=args))

        usage = data.get("usage") or {}
        # Keep the assistant message as Groq sent it, to send back next turn.
        raw = {"role": "assistant", "content": message.get("content") or ""}
        if message.get("tool_calls"):
            raw["tool_calls"] = message["tool_calls"]
        return AssistantTurn(
            text=(message.get("content") or "").strip(),
            tool_calls=tool_calls,
            input_tokens=usage.get("prompt_tokens", 0),
            output_tokens=usage.get("completion_tokens", 0),
            raw=raw,
        )


def _to_openai_messages(messages: list[ChatMessage]) -> list[dict]:
    """Our ChatMessages → OpenAI-format messages."""
    result: list[dict] = []
    for message in messages:
        if message.role == "user":
            result.append({"role": "user", "content": message.text})
        elif message.role == "assistant":
            assert message.turn is not None
            result.append(message.turn.raw)
        else:
            assert message.tool_call is not None
            result.append(
                {
                    "role": "tool",
                    "tool_call_id": message.tool_call.id,
                    "content": json.dumps(message.result, default=str),
                }
            )
    return result
