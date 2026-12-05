"""Constructs the configured LLMProvider once at startup.

Fails loudly on an unknown LLM_PROVIDER rather than deferring the error to
the first request that needs it.
"""

from __future__ import annotations

from app.config import settings
from app.llm.base import LLMProvider

# The model each provider uses when it is the BACKUP and LLM_FALLBACK_MODEL
# is empty. (The main provider always uses LLM_MODEL.)
DEFAULT_MODELS = {
    "gemini": "gemini-3.5-flash-lite",
    "groq": "openai/gpt-oss-120b",
    "claude": "claude-sonnet-5",
}


def build_provider(name: str, model: str) -> LLMProvider:
    if name == "gemini":
        from app.llm.gemini import GeminiProvider

        return GeminiProvider(model=model)
    if name == "groq":
        from app.llm.groq import GroqProvider

        return GroqProvider(model=model)
    if name == "claude":
        from app.llm.claude import ClaudeProvider

        return ClaudeProvider(model=model)
    raise ValueError(f"Unknown LLM provider: {name!r}")


def get_provider() -> LLMProvider:
    """The main provider — wrapped in a fallback chain when
    LLM_FALLBACK_PROVIDER is set to a different provider."""
    main = build_provider(settings.llm_provider, settings.llm_model)
    backup_name = settings.llm_fallback_provider
    if backup_name is None or backup_name == settings.llm_provider:
        return main

    from app.llm.fallback import FallbackProvider

    backup_model = settings.llm_fallback_model or DEFAULT_MODELS[backup_name]
    backup = build_provider(backup_name, backup_model)
    return FallbackProvider([(settings.llm_provider, main), (backup_name, backup)])
