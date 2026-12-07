"""Turns an instruction into a validated plan via the configured LLM provider."""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime

from app.config import Settings
from app.llm.base import LLMProvider, LLMUnavailableError
from app.llm.mock import MockLLMProvider
from app.policy.validator import PlanValidationError, ValidatedPlan, validate_plan

log = logging.getLogger(__name__)


class Planner:
    def __init__(self, llm: LLMProvider) -> None:
        self.llm = llm

    @property
    def provider_name(self) -> str:
        return self.llm.name

    async def plan(self, instruction: str, history: str | None = None) -> ValidatedPlan:
        """Ask the LLM for a plan and validate it. Raises LLMError or PlanValidationError.

        `history` describes earlier turns of the same conversation, so references like
        "close it" can be resolved. A rejected plan gets one retry, with the validator's
        error passed back so the model can correct it. The retry is validated just as strictly.
        """
        now = datetime.now().astimezone()
        context = f"Local time now: {now:%Y-%m-%dT%H:%M} ({now:%A})\n\n"
        if history:
            context += f"Earlier in this conversation:\n{history}\n\n"
        instruction = f"{context}Current instruction: {instruction}"
        raw = await asyncio.to_thread(self.llm.propose_plan, instruction)
        try:
            plan = validate_plan(raw)
        except PlanValidationError as exc:
            log.warning("plan_rejected_retrying", extra={"provider": self.llm.name, "error": str(exc)})
            correction = (
                f"{instruction}\n\n[Your previous plan was rejected: {exc} "
                "Return a corrected plan with every required parameter filled in.]"
            )
            raw = await asyncio.to_thread(self.llm.propose_plan, correction)
            plan = validate_plan(raw)
        log.info(
            "plan_validated",
            extra={"provider": self.llm.name, "actions": [a.type.value for a in plan.actions]},
        )
        return plan


    async def answer(self, question: str, context: str | None) -> str:
        """A short answer to a question, using text read from the Mac. Raises LLMError."""
        return await asyncio.to_thread(self.llm.answer, question, context)


def _bedrock(settings: Settings) -> LLMProvider:
    from app.llm.bedrock import BedrockProvider, credentials_available

    if settings.bedrock_api_key and not os.environ.get("AWS_BEARER_TOKEN_BEDROCK"):
        # boto3 reads Bedrock API keys only from this environment variable.
        os.environ["AWS_BEARER_TOKEN_BEDROCK"] = settings.bedrock_api_key.get_secret_value()
    if not settings.bedrock_model_id:
        raise LLMUnavailableError("ORBITO_BEDROCK_MODEL_ID is not set")
    if not credentials_available():
        raise LLMUnavailableError("no AWS credentials found")
    return BedrockProvider(settings.bedrock_model_id, settings.aws_region, settings.bedrock_timeout_seconds)


# Fast, tool-calling models; users can pick another in Settings (ORBITO_LLM_MODEL).
DEFAULT_MODELS = {
    "groq": "openai/gpt-oss-120b",
    "openai": "gpt-4.1-mini",
    "anthropic": "claude-haiku-5-5",
    "gemini": "gemini-2.5-flash",
    "openrouter": "openai/gpt-oss-120b",
}


def _model(settings: Settings, name: str, specific: str | None = None) -> str:
    model = settings.llm_model or specific or DEFAULT_MODELS.get(name)
    if not model:
        raise LLMUnavailableError("ORBITO_LLM_MODEL is not set")
    return model


def _key(settings: Settings, name: str) -> str:
    secret = getattr(settings, f"{name}_api_key")
    if not secret:
        raise LLMUnavailableError(f"no {name} API key")
    return secret.get_secret_value()


def _openai_like(name: str):
    def build(settings: Settings) -> LLMProvider:
        from app.llm.openai_compat import PRESETS, OpenAICompatibleProvider

        key = _key(settings, name)
        specific = settings.groq_model_id if name == "groq" else None
        base_url, label = PRESETS[name]
        return OpenAICompatibleProvider(key, _model(settings, name, specific), base_url, name, label,
                                        settings.llm_timeout_seconds)
    return build


def _anthropic(settings: Settings) -> LLMProvider:
    from app.llm.anthropic import AnthropicProvider

    return AnthropicProvider(_key(settings, "anthropic"), _model(settings, "anthropic"),
                             settings.llm_timeout_seconds)


def _custom(settings: Settings) -> LLMProvider:
    from app.llm.openai_compat import OpenAICompatibleProvider

    if not settings.llm_base_url:
        raise LLMUnavailableError("ORBITO_LLM_BASE_URL is not set")
    key = settings.custom_api_key.get_secret_value() if settings.custom_api_key else None
    return OpenAICompatibleProvider(key, _model(settings, "custom"), settings.llm_base_url.rstrip("/"),
                                    "custom", "Your model server", settings.llm_timeout_seconds)


# "auto" tries these in order; "custom" must be chosen explicitly.
_PROVIDERS = {
    "bedrock": _bedrock,
    "groq": _openai_like("groq"),
    "anthropic": _anthropic,
    "openai": _openai_like("openai"),
    "gemini": _openai_like("gemini"),
    "openrouter": _openai_like("openrouter"),
    "custom": _custom,
}
_AUTO = ["bedrock", "groq", "anthropic", "openai", "gemini", "openrouter"]


def build_llm_provider(settings: Settings) -> LLMProvider:
    """Use the configured provider; in "auto", the first fully configured one, else the labelled mock."""
    if settings.llm_provider == "mock":
        return MockLLMProvider()

    names = _AUTO if settings.llm_provider == "auto" else [settings.llm_provider]
    reasons = {}
    for name in names:
        try:
            return _PROVIDERS[name](settings)
        except LLMUnavailableError as exc:
            reasons[name] = str(exc)

    if settings.llm_provider != "auto":
        raise RuntimeError(f"{settings.llm_provider} is required but unavailable: {reasons}")
    log.warning("llm_fallback_to_mock", extra={"reasons": reasons})
    return MockLLMProvider()
