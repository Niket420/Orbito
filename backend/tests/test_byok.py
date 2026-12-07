"""Bring your own key: every planner provider and cloud speech choice."""

import json

import httpx
import pytest

from app.agent.planner import DEFAULT_MODELS, build_llm_provider
from app.config import Settings
from app.llm.anthropic import AnthropicProvider
from app.llm.base import LLMAuthError, LLMResponseError
from app.llm.openai_compat import PRESETS, OpenAICompatibleProvider
from app.main import build_speech
from app.speech.groq_whisper import openai_recognizer
from tests.test_agent_mode import wav_bytes

KEY_VARS = ("GROQ_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
            "OPENROUTER_API_KEY", "AWS_BEARER_TOKEN_BEDROCK", "AWS_ACCESS_KEY_ID", "AWS_PROFILE")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for var in KEY_VARS:
        monkeypatch.delenv(var, raising=False)
    for var in ("ORBITO_LLM_PROVIDER", "ORBITO_LLM_MODEL", "ORBITO_LLM_BASE_URL", "ORBITO_SPEECH_PROVIDER"):
        monkeypatch.delenv(var, raising=False)


def settings(**kw):
    return Settings(_env_file=None, bedrock_model_id=None, **kw)


PLAN = {"summary": "Open Notes", "actions": [{"type": "open_application",
                                              "parameters": {"application_name": "Notes"}}]}


# ----- choosing a provider -------------------------------------------------------

@pytest.mark.parametrize("name, key_var", [
    ("openai", "OPENAI_API_KEY"), ("anthropic", "ANTHROPIC_API_KEY"), ("gemini", "GEMINI_API_KEY"),
    ("openrouter", "OPENROUTER_API_KEY"), ("groq", "GROQ_API_KEY"),
])
def test_each_provider_builds_with_its_key(name, key_var):
    provider = build_llm_provider(settings(llm_provider=name, **{key_var: "sk-SECRET"}))
    assert provider.name == name
    assert provider._model_id == DEFAULT_MODELS[name]


def test_model_override_and_missing_key():
    provider = build_llm_provider(settings(llm_provider="openai", OPENAI_API_KEY="k", llm_model="gpt-x"))
    assert provider._model_id == "gpt-x"
    with pytest.raises(RuntimeError):
        build_llm_provider(settings(llm_provider="anthropic"))  # chosen, but no key


def test_auto_picks_the_first_key_it_finds():
    assert build_llm_provider(settings(GEMINI_API_KEY="g")).name == "gemini"
    assert build_llm_provider(settings(GEMINI_API_KEY="g", ANTHROPIC_API_KEY="a")).name == "anthropic"


def test_custom_server_needs_a_base_url_but_no_key():
    with pytest.raises(RuntimeError):
        build_llm_provider(settings(llm_provider="custom", llm_model="llama3"))
    provider = build_llm_provider(settings(llm_provider="custom", llm_model="llama3",
                                           llm_base_url="http://localhost:11434/v1/"))
    assert provider.name == "custom"
    assert "authorization" not in provider._client.headers


def test_keys_never_show_in_settings_repr():
    s = settings(OPENAI_API_KEY="sk-SECRET1", ANTHROPIC_API_KEY="sk-ant-SECRET2")
    assert "SECRET" not in repr(s)


# ----- OpenAI-compatible -----------------------------------------------------------

def _compat(handler, name="openai"):
    base_url, label = PRESETS[name]
    client = httpx.Client(base_url=base_url, transport=httpx.MockTransport(handler))
    return OpenAICompatibleProvider("k", "m", base_url, name, label, client=client)


def _tool_call(plan):
    message = {"tool_calls": [{"id": "1", "type": "function",
                               "function": {"name": "propose_plan", "arguments": json.dumps(plan)}}]}
    return httpx.Response(200, json={"choices": [{"message": message}]})


def test_gemini_uses_its_openai_compatible_path():
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return _tool_call(PLAN)

    assert _compat(handler, "gemini").propose_plan("hi") == PLAN
    assert seen == ["https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"]


def test_retries_without_temperature_when_the_model_rejects_it():
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        if "temperature" in bodies[-1]:
            return httpx.Response(400, json={"error": {"message": "Unsupported value: 'temperature'"}})
        return _tool_call(PLAN)

    assert _compat(handler).propose_plan("hi") == PLAN
    assert len(bodies) == 2 and "temperature" not in bodies[1]


def test_errors_name_the_provider():
    with pytest.raises(LLMAuthError, match="OpenRouter"):
        _compat(lambda r: httpx.Response(401), "openrouter").propose_plan("hi")


# ----- Anthropic ------------------------------------------------------------------

def _anthropic(handler):
    client = httpx.Client(base_url="https://api.anthropic.com/v1", transport=httpx.MockTransport(handler))
    return AnthropicProvider("k", "claude-test", client=client)


def test_anthropic_forces_the_plan_tool():
    seen = {}

    def handler(request):
        seen.update(json.loads(request.content))
        return httpx.Response(200, json={"content": [
            {"type": "tool_use", "id": "t", "name": "propose_plan", "input": PLAN}]})

    assert _anthropic(handler).propose_plan("open notes") == PLAN
    assert seen["tool_choice"] == {"type": "tool", "name": "propose_plan"}
    assert seen["tools"][0]["input_schema"]["type"] == "object"
    assert seen["system"]


def test_anthropic_answer_and_errors(monkeypatch):
    monkeypatch.setattr("app.llm.anthropic.time.sleep", lambda s: None)
    reply = httpx.Response(200, json={"content": [{"type": "text", "text": "It's 42."}]})
    assert _anthropic(lambda r: reply).answer("q", None) == "It's 42."
    with pytest.raises(LLMAuthError):
        _anthropic(lambda r: httpx.Response(401, json={"error": {"type": "authentication_error"}})).propose_plan("x")
    with pytest.raises(LLMResponseError):
        _anthropic(lambda r: httpx.Response(200, json={"content": []})).propose_plan("x")


# ----- speech -------------------------------------------------------------------

def test_openai_speech_uses_json_for_non_whisper_models():
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["body"] = request.content
        return httpx.Response(200, json={"text": "Open Safari."})

    rec = openai_recognizer("k", "gpt-4o-mini-transcribe", "en")
    rec._client = httpx.Client(base_url="https://api.openai.com/v1", transport=httpx.MockTransport(handler))
    result = rec.transcribe(wav_bytes())
    assert result.text == "Open Safari." and result.provider == "openai-transcribe"
    assert seen["url"] == "https://api.openai.com/v1/audio/transcriptions"
    assert b'name="response_format"\r\n\r\njson' in seen["body"]


def test_speech_choice():
    assert build_speech(settings(OPENAI_API_KEY="k"), None).name == "openai-transcribe"
    assert build_speech(settings(OPENAI_API_KEY="k", GROQ_API_KEY="g"), None).name == "groq-whisper"
    assert build_speech(settings(OPENAI_API_KEY="k", GROQ_API_KEY="g", speech_provider="openai"),
                        None).name == "openai-transcribe"
    with pytest.raises(RuntimeError):
        build_speech(settings(speech_provider="openai"), None)
