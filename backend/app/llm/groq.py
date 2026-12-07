"""Groq: the OpenAI-compatible provider pointed at api.groq.com."""

from __future__ import annotations

import httpx

from app.llm.openai_compat import PRESETS, OpenAICompatibleProvider


class GroqProvider(OpenAICompatibleProvider):
    def __init__(self, api_key: str, model_id: str, timeout_seconds: float = 30,
                 client: httpx.Client | None = None) -> None:
        base_url, label = PRESETS["groq"]
        super().__init__(api_key, model_id, base_url, "groq", label, timeout_seconds, client)
