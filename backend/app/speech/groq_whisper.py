"""Cloud speech-to-text through an OpenAI-compatible transcription API.

Groq (Whisper large-v3-turbo) or OpenAI (gpt-4o-mini-transcribe / whisper-1): much more
accurate than the on-device Whistle model on accents and app names. The audio is sent to
that provider and is not stored by Orbito. The names of the installed apps are passed as
a vocabulary hint, so "Chrome" isn't heard as "Crown". If the provider can't be reached,
`FallbackRecognizer` uses Whistle on the Mac instead.
"""

from __future__ import annotations

import logging
import re
from functools import lru_cache
from pathlib import Path

import httpx

from app.speech.base import SpeechError, SpeechRecognizer, Transcription, check_wav

log = logging.getLogger(__name__)

BASE_URL = "https://api.groq.com/openai/v1"
OPENAI_BASE_URL = "https://api.openai.com/v1"
_APP_DIRS = ["/Applications", "/System/Applications", "/System/Applications/Utilities",
             str(Path.home() / "Applications")]
_PROMPT_LIMIT = 600  # Whisper reads only the last ~224 tokens of a prompt
# Whisper invents text for noise and silence; such segments have low confidence.
_MIN_AVG_LOGPROB = -1.0
_MAX_NO_SPEECH_PROB = 0.6


@lru_cache(maxsize=1)
def installed_app_names() -> tuple[str, ...]:
    names = set()
    for directory in _APP_DIRS:
        try:
            names.update(p.stem for p in Path(directory).iterdir() if p.suffix == ".app")
        except OSError:
            continue
    return tuple(sorted(names, key=len))  # short names first, so more fit in the hint


def vocabulary_hint() -> str:
    # Only names: example sentences in the prompt make Whisper invent or repeat them.
    hint = "Apps: "
    for name in installed_app_names():
        if len(hint) + len(name) + 2 > _PROMPT_LIMIT:
            break
        hint += name + ", "
    return hint.rstrip(", ") + "."


class CloudWhisperRecognizer:
    def __init__(self, api_key: str, model_id: str, language: str | None = "en",
                 timeout_seconds: float = 20, client: httpx.Client | None = None, *,
                 base_url: str = BASE_URL, name: str = "groq-whisper", label: str = "Groq") -> None:
        self.name = name
        self._label = label
        self._model_id = model_id
        self._language = language
        self._client = client or httpx.Client(
            base_url=base_url,
            timeout=httpx.Timeout(timeout_seconds, connect=5),
            headers={"Authorization": f"Bearer {api_key}"},
        )

    def transcribe(self, wav_bytes: bytes) -> Transcription:
        check_wav(wav_bytes)
        # Only Whisper models return per-segment confidence (verbose_json).
        response_format = "verbose_json" if "whisper" in self._model_id else "json"
        data = {"model": self._model_id, "response_format": response_format, "temperature": "0",
                "prompt": vocabulary_hint()}
        if self._language:
            data["language"] = self._language
        try:
            response = self._client.post("/audio/transcriptions", data=data,
                                         files={"file": ("speech.wav", wav_bytes, "audio/wav")})
        except httpx.HTTPError as exc:
            log.warning("speech_unreachable", extra={"provider": self.name, "error": type(exc).__name__})
            raise SpeechError(f"Couldn't reach {self._label} for speech recognition.") from exc
        if response.status_code != 200:
            log.warning("speech_failed", extra={"provider": self.name, "status": response.status_code})
            if response.status_code == 401:
                raise SpeechError(f"{self._label} rejected the API key. Check it in Settings → AI provider.")
            if response.status_code == 429:
                raise SpeechError(f"{self._label}'s speech rate limit was reached. Try again in a moment.")
            raise SpeechError(f"{self._label} speech recognition failed (HTTP {response.status_code}).")
        try:
            text = confident_text(response.json())
        except (ValueError, TypeError, KeyError) as exc:
            raise SpeechError(f"{self._label} returned an unreadable transcription.") from exc
        return Transcription(text=text, language=self._language, provider=self.name)


class GroqWhisperRecognizer(CloudWhisperRecognizer):
    pass


def openai_recognizer(api_key: str, model_id: str, language: str | None) -> CloudWhisperRecognizer:
    return CloudWhisperRecognizer(api_key, model_id, language, base_url=OPENAI_BASE_URL,
                                  name="openai-transcribe", label="OpenAI")


def confident_text(result: dict) -> str:
    """The transcript without low-confidence segments and with echoed repeats removed
    ("Open calculator. Open calculator." becomes "Open calculator.")."""
    segments = result.get("segments")
    if segments is None:
        parts = [str(result.get("text", ""))]
    else:
        parts = [str(s.get("text", "")) for s in segments
                 if s.get("avg_logprob", 0) >= _MIN_AVG_LOGPROB
                 and s.get("no_speech_prob", 0) <= _MAX_NO_SPEECH_PROB]
    sentences = re.split(r"(?<=[.!?])\s+", " ".join(p.strip() for p in parts).strip())
    kept: list[str] = []
    for sentence in sentences:
        if not kept or sentence.lower().strip(" .!?") != kept[-1].lower().strip(" .!?"):
            kept.append(sentence)
    return " ".join(kept).strip()


class FallbackRecognizer:
    """Uses `primary`, and `fallback` whenever the primary fails (e.g. offline)."""

    def __init__(self, primary: SpeechRecognizer, fallback: SpeechRecognizer) -> None:
        self.primary = primary
        self.fallback = fallback
        self.name = primary.name

    def transcribe(self, wav_bytes: bytes) -> Transcription:
        try:
            return self.primary.transcribe(wav_bytes)
        except SpeechError:
            log.warning("speech_fallback", extra={"to": self.fallback.name})
            return self.fallback.transcribe(wav_bytes)
