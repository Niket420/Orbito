"""Anthropic (Claude) planner via the Messages API with a forced tool call.

The API key is only sent in the x-api-key header to api.anthropic.com and is never logged.
"""

from __future__ import annotations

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

BASE_URL = "https://api.anthropic.com/v1"
API_VERSION = "2023-06-01"
MAX_ATTEMPTS = 3

_TOOL = {
    "name": PLAN_TOOL_NAME,
    "description": "Propose the plan of allowlisted Mac actions.",
    "input_schema": PLAN_TOOL_SCHEMA,
}


class AnthropicProvider:
    name = "anthropic"

    def __init__(self, api_key: str, model_id: str, timeout_seconds: float = 30,
                 client: httpx.Client | None = None) -> None:
        self._model_id = model_id
        self._client = client or httpx.Client(
            base_url=BASE_URL,
            timeout=httpx.Timeout(timeout_seconds, connect=5),
            headers={"x-api-key": api_key, "anthropic-version": API_VERSION},
        )

    def propose_plan(self, instruction: str) -> dict[str, Any]:
        body = {
            "model": self._model_id,
            "max_tokens": 1024,
            "system": SYSTEM_PROMPT,
            "messages": [{"role": "user", "content": instruction}],
            "tools": [_TOOL],
            "tool_choice": {"type": "tool", "name": PLAN_TOOL_NAME},
        }
        content = self._content(body)
        for block in content:
            if block.get("type") == "tool_use" and block.get("name") == PLAN_TOOL_NAME:
                plan = block.get("input")
                if isinstance(plan, dict):
                    return plan
                raise LLMResponseError("The model's plan was not a JSON object.")
        plan = json_object_from_text(_text(content))
        if plan is None:
            raise LLMResponseError("The model didn't return a usable plan.")
        return plan

    def answer(self, question: str, context: str | None) -> str:
        content = self._content({
            "model": self._model_id,
            "max_tokens": 400,
            "system": ANSWER_PROMPT,
            "messages": [{"role": "user", "content": answer_prompt(question, context)}],
        })
        text = _text(content).strip()
        if not text:
            raise LLMResponseError("The model didn't return an answer.")
        return text

    def _content(self, body: dict[str, Any]) -> list[dict[str, Any]]:
        for attempt in range(1, MAX_ATTEMPTS + 1):
            response = self._post(body)
            # 529 = overloaded
            retryable = response.status_code in (429, 529) or response.status_code >= 500
            if not retryable or attempt == MAX_ATTEMPTS:
                break
            time.sleep(min(0.5 * 2**attempt, 4.0))
        _raise_for_error(response)
        try:
            content = response.json()["content"]
        except (ValueError, KeyError, TypeError):
            raise LLMResponseError("Anthropic returned an unexpected response.") from None
        if not isinstance(content, list):
            raise LLMResponseError("Anthropic returned an unexpected response.")
        return content

    def _post(self, body: dict[str, Any]) -> httpx.Response:
        try:
            return self._client.post("/messages", json=body)
        except httpx.TimeoutException:
            raise LLMTimeoutError("Anthropic took too long to respond.") from None
        except httpx.HTTPError:
            raise LLMUnavailableError("Couldn't reach Anthropic. Check your internet connection.") from None


def _text(content: list[dict[str, Any]]) -> str:
    return "".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")


def _raise_for_error(response: httpx.Response) -> None:
    status = response.status_code
    if status == 200:
        return
    try:
        kind = response.json().get("error", {}).get("type", "")
    except ValueError:
        kind = ""
    log.warning("llm_http_error", extra={"provider": "Anthropic", "status": status, "code": kind})
    if status in (401, 403):
        raise LLMAuthError("Anthropic rejected the API key. Check it in Settings → AI provider.")
    if status == 404:
        raise LLMUnavailableError("Anthropic doesn't have the configured model. Check the model name.")
    if status == 429:
        raise LLMThrottledError("Anthropic's rate limit was reached. Please try again shortly.")
    if status >= 500:
        raise LLMUnavailableError("Anthropic is temporarily unavailable.")
    raise LLMError(f"Anthropic rejected the planning request ({kind or status}).")
