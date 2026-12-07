"""Backend configuration, loaded from environment variables and backend/.env."""

from __future__ import annotations

import os
import secrets
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_DATA_DIR = Path.home() / "Library" / "Application Support" / "Orbito"
TOKEN_FILE_NAME = "api-token"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="ORBITO_", env_file=".env", extra="ignore"
    )

    host: str = "127.0.0.1"
    port: int = Field(default=8765, ge=1024, le=65535)
    api_token: str | None = None
    data_dir: Path = DEFAULT_DATA_DIR

    llm_provider: Literal[
        "auto", "bedrock", "groq", "openai", "anthropic", "gemini", "openrouter", "custom", "mock"
    ] = "auto"
    # Model for the chosen provider; each provider has a sensible default.
    llm_model: str | None = None
    # Only for llm_provider=custom: any OpenAI-compatible server (Ollama, LM Studio, vLLM...).
    llm_base_url: str | None = None
    llm_timeout_seconds: float = Field(default=30, gt=0, le=120)

    # Users' own keys (bring your own key). Never logged or returned.
    openai_api_key: SecretStr | None = Field(
        default=None, validation_alias=AliasChoices("ORBITO_OPENAI_API_KEY", "OPENAI_API_KEY"))
    anthropic_api_key: SecretStr | None = Field(
        default=None, validation_alias=AliasChoices("ORBITO_ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY"))
    gemini_api_key: SecretStr | None = Field(
        default=None, validation_alias=AliasChoices("ORBITO_GEMINI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"))
    openrouter_api_key: SecretStr | None = Field(
        default=None, validation_alias=AliasChoices("ORBITO_OPENROUTER_API_KEY", "OPENROUTER_API_KEY"))
    custom_api_key: SecretStr | None = Field(
        default=None, validation_alias=AliasChoices("ORBITO_CUSTOM_API_KEY"))

    # Groq (OpenAI-compatible API). The key is never logged or returned.
    groq_api_key: SecretStr | None = Field(
        default=None, validation_alias=AliasChoices("ORBITO_GROQ_API_KEY", "GROQ_API_KEY")
    )
    groq_model_id: str | None = None
    groq_timeout_seconds: float = Field(default=30, gt=0, le=120)

    bedrock_model_id: str | None = None
    bedrock_timeout_seconds: float = Field(default=30, gt=0, le=120)
    # Standard AWS names, read from the environment or backend/.env.
    aws_region: str | None = Field(
        default=None,
        validation_alias=AliasChoices("ORBITO_AWS_REGION", "AWS_REGION", "AWS_DEFAULT_REGION"),
    )
    # Bedrock API key (an alternative to IAM credentials). Never logged or returned.
    bedrock_api_key: SecretStr | None = Field(
        default=None, validation_alias=AliasChoices("AWS_BEARER_TOKEN_BEDROCK")
    )

    # auto: Groq Whisper when GROQ_API_KEY is set, else OpenAI when OPENAI_API_KEY is set
    # (Whistle as the offline fallback for both), otherwise Whistle on the Mac.
    speech_provider: Literal["auto", "groq", "openai", "whistle", "mock"] = "auto"
    groq_whisper_model: str = "whisper-large-v3-turbo"
    openai_speech_model: str = "gpt-4o-mini-transcribe"
    # Language spoken to Orbito (ISO 639-1); empty lets Whisper detect it.
    speech_language: str | None = "en"

    log_level: str = "INFO"

    @field_validator("host")
    @classmethod
    def _loopback_only(cls, value: str) -> str:
        if value not in {"127.0.0.1", "localhost"}:
            raise ValueError("The backend may only bind to 127.0.0.1")
        return "127.0.0.1"

    @field_validator(
        "bedrock_model_id", "api_token", "aws_region", "bedrock_api_key",
        "groq_api_key", "groq_model_id", "speech_language", "llm_model", "llm_base_url",
        "openai_api_key", "anthropic_api_key", "gemini_api_key", "openrouter_api_key", "custom_api_key",
        mode="before",
    )
    @classmethod
    def _blank_is_none(cls, value: str | None) -> str | None:
        return value.strip() or None if isinstance(value, str) else value


def resolve_api_token(settings: Settings) -> str:
    """Return the shared API token, creating a 0600 token file if needed."""
    if settings.api_token:
        return settings.api_token

    settings.data_dir.mkdir(parents=True, exist_ok=True)
    token_path = settings.data_dir / TOKEN_FILE_NAME
    if token_path.exists():
        token = token_path.read_text().strip()
        if token:
            return token

    token = secrets.token_urlsafe(32)
    fd = os.open(token_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(token)
    return token


@lru_cache
def get_settings() -> Settings:
    return Settings()
