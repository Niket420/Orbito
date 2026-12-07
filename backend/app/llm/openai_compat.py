"""Planner for any OpenAI-compatible Chat Completions API, with forced tool calling.

One class serves OpenAI, Groq, Google Gemini (its OpenAI-compatible endpoint),
OpenRouter and self-hosted servers (Ollama, LM Studio, vLLM...). The API key is
only sent in the Authorization header to that provider and is never logged.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

import httpx

from app.agent.prompts import PLAN_TOOL_NAME, PLAN_TOOL_SCHEMA, SYSTEM_PROMPT
from app.llm.base import (
    ANSWER_PROMPT,
    LLMAuthError,
    LLMError,
    LLMResponseError,
    LLMThrottledError,
    LLMTimeoutError,
    LLMUnavailableError,
    answer_prompt,
    json_object_from_text,
)

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3

# name: (base URL, label shown to the user)
PRESETS = {
    "openai": ("https://api.openai.com/v1", "OpenAI"),
    "groq": ("https://api.groq.com/openai/v1", "Groq"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", "Google Gemini"),
    "openrouter": ("https://openrouter.ai/api/v1", "OpenRouter"),
}

_TOOL = {
    "type": "function",
    "function": {
        "name": PLAN_TOOL_NAME,
        "description": "Propose the plan of allowlisted Mac actions.",
        "parameters": PLAN_TOOL_SCHEMA,
    },
}


class OpenAICompatibleProvider:
    def __init__(
        self,
        api_key: str | None,
        model_id: str,
        base_url: str,
        name: str,
        label: str,
        timeout_seconds: float = 30,
        client: httpx.Client | None = None,
    ) -> None:
        self.name = name
        self._label = label
        self._model_id = model_id
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._client = client or httpx.Client(
            base_url=base_url,
            timeout=httpx.Timeout(timeout_seconds, connect=5),
            headers=headers,
        )

    def propose_plan(self, instruction: str) -> dict[str, Any]:
        body = {
            "model": self._model_id,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": instruction},
            ],
            "tools": [_TOOL],
            "tool_choice": {"type": "function", "function": {"name": PLAN_TOOL_NAME}},
            "temperature": 0,
            "max_completion_tokens": 1024,
        }
        for attempt in range(1, MAX_ATTEMPTS + 1):
            response = self._post(body)
            if _rejects_temperature(response) and "temperature" in body:
                body.pop("temperature")  # reasoning models (e.g. OpenAI o-series) only allow the default
                response = self._post(body)
            retryable = response.status_code == 429 or response.status_code >= 500
            if not retryable or attempt == MAX_ATTEMPTS:
                break
            time.sleep(_retry_delay(response, attempt))
        return _parse(response, self._label)

    def answer(self, question: str, context: str | None) -> str:
        body = {
            "model": self._model_id,
            "messages": [
                {"role": "system", "content": ANSWER_PROMPT},
                {"role": "user", "content": answer_prompt(question, context)},
            ],
            "temperature": 0.2,
            "max_completion_tokens": 400,
        }
        response = self._post(body)
        if _rejects_temperature(response):
            body.pop("temperature")
            response = self._post(body)
        if response.status_code != 200:
            _parse(response, self._label)  # raises the matching LLMError
        try:
            text = response.json()["choices"][0]["message"]["content"] or ""
        except (ValueError, KeyError, IndexError, TypeError):
            raise LLMResponseError(f"{self._label} returned an unexpected response.") from None
        if not text.strip():
            raise LLMResponseError("The model didn't return an answer.")
        return text.strip()

    def _post(self, body: dict[str, Any]) -> httpx.Response:
        try:
            return self._client.post("/chat/completions", json=body)
        except httpx.TimeoutException:
            raise LLMTimeoutError(f"{self._label} took too long to respond.") from None
        except httpx.HTTPError:
            raise LLMUnavailableError(f"Couldn't reach {self._label}. Check your internet connection.") from None


def _rejects_temperature(response: httpx.Response) -> bool:
    return response.status_code == 400 and "temperature" in response.text


def _retry_delay(response: httpx.Response, attempt: int) -> float:
    try:
        return min(float(response.headers.get("retry-after", "")), 5.0)
    except ValueError:
        return min(0.5 * 2**attempt, 4.0)


def _parse(response: httpx.Response, label: str) -> dict[str, Any]:
    status = response.status_code
    if status != 200:
        try:
            error = response.json().get("error", {})
        except ValueError:
            error = {}
        code = error.get("code") or error.get("type") or ""
        log.warning("llm_http_error", extra={"provider": label, "status": status, "code": code})
        if status in (401, 403):
            raise LLMAuthError(f"{label} rejected the API key. Check it in Settings → AI provider.")
        if status == 404 or code == "model_not_found":
            raise LLMUnavailableError(f"{label} doesn't have the configured model. Check the model name.")
        if status == 429:
            raise LLMThrottledError(f"{label}'s rate limit was reached. Please try again shortly.")
        if status >= 500:
            raise LLMUnavailableError(f"{label} is temporarily unavailable.")
        if code == "tool_use_failed":
            raise LLMResponseError("The model didn't produce a valid plan. Try rephrasing.")
        raise LLMError(f"{label} rejected the planning request ({code or status}).")

    try:
        message = response.json()["choices"][0]["message"]
    except (ValueError, KeyError, IndexError, TypeError):
        raise LLMResponseError(f"{label} returned an unexpected response.") from None

    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        if function.get("name") == PLAN_TOOL_NAME:
            try:
                plan = json.loads(function.get("arguments") or "")
            except json.JSONDecodeError:
                raise LLMResponseError("The model's plan wasn't valid JSON.") from None
            if isinstance(plan, dict):
                return plan
            raise LLMResponseError("The model's plan was not a JSON object.")

    plan = json_object_from_text(message.get("content") or "")
    if plan is None:
        raise LLMResponseError("The model didn't return a usable plan.")
    return plan
