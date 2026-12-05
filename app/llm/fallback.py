"""Use a backup LLM provider when the main one fails.

    main provider → temporary error (429/503/network)? wait, retry once
                  → still failing (or any other error)? → backup provider (same rule)
                  → still failing? → raise LLMDecisionError (callers already handle it)

It never loops: each provider is tried at most twice per call.

Agent runs are special: Gemini's replies carry hidden "thought signatures"
another provider can't read. So a run may switch provider only at its FIRST
model call; once a provider has answered, the rest of that run stays with
it (with the retry, but no switch).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import TypeVar

from app.config import settings
from app.llm.base import AssistantTurn, ChatMessage, LLMDecisionError, LLMProvider, ToolSpec
from app.schemas import AuditReport, ExtractedReceipt, LLMExtraction, MatchDecision, QueryIntent

logger = logging.getLogger(__name__)

ResultT = TypeVar("ResultT")


class FallbackProvider:
    """An LLMProvider made of other providers, tried in order."""

    def __init__(self, providers: list[tuple[str, LLMProvider]]) -> None:
        self.providers = providers  # [(name, provider), ...] — main first

    async def _call_with_retry(
        self, name: str, provider: LLMProvider, call: Callable[[LLMProvider], Awaitable[ResultT]]
    ) -> ResultT:
        """Call once; on a temporary error, wait and call one more time."""
        try:
            return await call(provider)
        except LLMDecisionError as exc:
            if not exc.retryable:
                raise
            logger.warning("%s: temporary error, retrying once: %s", name, exc)
            await asyncio.sleep(settings.llm_retry_delay_seconds)
            return await call(provider)

    async def _first_that_works(self, call: Callable[[LLMProvider], Awaitable[ResultT]]) -> tuple[str, ResultT]:
        """(name of the provider that answered, its answer)."""
        last_error: Exception | None = None
        for name, provider in self.providers:
            try:
                return name, await self._call_with_retry(name, provider, call)
            except LLMDecisionError as exc:
                logger.warning("%s failed, trying the next provider: %s", name, exc)
                last_error = exc
            except NotImplementedError as exc:  # e.g. Groq can't read photos
                logger.info("%s can't do this, trying the next provider", name)
                if last_error is None:
                    last_error = exc
        assert last_error is not None
        raise last_error

    async def decide_match(self, transaction: dict, candidates: list[dict]) -> MatchDecision:
        _, result = await self._first_that_works(lambda p: p.decide_match(transaction, candidates))
        return result

    async def parse_transaction(self, raw_text: str) -> LLMExtraction:
        _, result = await self._first_that_works(lambda p: p.parse_transaction(raw_text))
        return result

    async def extract_receipt(self, image_bytes: bytes, mime_type: str) -> ExtractedReceipt:
        _, result = await self._first_that_works(lambda p: p.extract_receipt(image_bytes, mime_type))
        return result

    async def interpret_query(self, question: str) -> QueryIntent:
        _, result = await self._first_that_works(lambda p: p.interpret_query(question))
        return result

    async def audit_finances(self, snapshot: dict) -> AuditReport:
        _, result = await self._first_that_works(lambda p: p.audit_finances(snapshot))
        return result

    async def chat_with_tools(self, system: str, messages: list[ChatMessage], tools: list[ToolSpec]) -> AssistantTurn:
        def call(provider: LLMProvider) -> Awaitable[AssistantTurn]:
            return provider.chat_with_tools(system, messages, tools)

        # Which provider already answered in this run (if any)?
        answered_by = None
        for message in messages:
            if message.role == "assistant" and message.turn is not None:
                answered_by = message.turn.provider_name
                break

        if answered_by is None:
            # First call of the run: any provider may take it.
            name, turn = await self._first_that_works(call)
            turn.provider_name = name
            return turn

        # Later calls: stay with the provider that started the run.
        for name, provider in self.providers:
            if name == answered_by:
                turn = await self._call_with_retry(name, provider, call)
                turn.provider_name = name
                return turn
        raise LLMDecisionError(f"provider {answered_by!r} that started this run is not configured")
