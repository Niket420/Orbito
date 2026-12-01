import json

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.speech.mock import MockSpeechRecognizer
from app.speech.voice_stream import CHUNK, Mode, VoiceStream
from tests.conftest import TOKEN, make_manager


class FakeScorer:
    """Returns scores from a queue; 0 once it runs out."""

    def __init__(self, scores=()):
        self.scores = list(scores)
        self.resets = 0

    def score(self, chunk):
        return self.scores.pop(0) if self.scores else 0.0

    def reset(self):
        self.resets += 1


def chunks(n: int) -> bytes:
    return np.zeros(CHUNK * n, dtype="<i2").tobytes()


def test_command_ends_after_a_pause():
    # 5 chunks of speech, then silence until the end-of-speech pause (0.9 s ≈ 12 chunks).
    stream = VoiceStream(FakeScorer([0.9] * 5))
    stream.set_mode(Mode.COMMAND)
    assert stream.feed(chunks(10)) == []
    events = stream.feed(chunks(10))
    assert [e.kind for e in events] == ["utterance"]
    assert len(events[0].audio) == CHUNK * 17  # everything up to the pause
    assert stream.mode == Mode.IDLE


def test_silence_only_reports_no_speech():
    stream = VoiceStream(FakeScorer())
    stream.set_mode(Mode.COMMAND)
    events = stream.feed(chunks(80))  # > 6 s
    assert [e.kind for e in events] == ["no_speech"]


def test_finish_ends_the_command_immediately():
    stream = VoiceStream(FakeScorer([0.9] * 5))
    stream.set_mode(Mode.COMMAND)
    stream.feed(chunks(5))
    assert [e.kind for e in stream.finish()] == ["utterance"]


def test_a_short_burst_is_not_a_command():
    # 2 chunks (0.16 s) of "speech", like a cough or a click, then silence.
    stream = VoiceStream(FakeScorer([0.9, 0.9]))
    stream.set_mode(Mode.COMMAND)
    assert [e.kind for e in stream.feed(chunks(20))] == ["no_speech"]


def test_hold_ignores_pauses_until_finish():
    # Speech, a long pause (well past the 0.9 s end-of-speech pause), more speech.
    stream = VoiceStream(FakeScorer([0.9] * 5 + [0.0] * 40 + [0.9] * 5))
    stream.set_mode(Mode.HOLD)
    assert stream.feed(chunks(50)) == []
    assert stream.mode == Mode.HOLD
    events = stream.finish()
    assert [e.kind for e in events] == ["utterance"]
    assert len(events[0].audio) == CHUNK * 50  # nothing cut at the pause
    assert stream.mode == Mode.IDLE


def test_hold_never_gives_up_on_silence():
    stream = VoiceStream(FakeScorer())
    stream.set_mode(Mode.HOLD)
    assert stream.feed(chunks(100)) == []  # 8 s of silence, still holding
    assert [e.kind for e in stream.finish()] == ["no_speech"]  # released without speaking


def test_hold_has_a_safety_limit():
    stream = VoiceStream(FakeScorer([0.9] * 1000))
    stream.set_mode(Mode.HOLD)
    assert [e.kind for e in stream.feed(chunks(760))] == ["utterance"]  # > 60 s


def test_idle_ignores_audio():
    stream = VoiceStream(FakeScorer([0.9] * 50))
    assert stream.feed(chunks(30)) == []
    assert stream.mode == Mode.IDLE


# --- WebSocket ---------------------------------------------------------------------


@pytest.fixture
def voice_client():
    def factory():
        return VoiceStream(FakeScorer([0.9] * 5))

    app = create_app(settings=Settings(_env_file=None), task_manager=make_manager(),
                     speech_recognizer=MockSpeechRecognizer(), api_token=TOKEN, voice_factory=factory)
    return TestClient(app, base_url="http://127.0.0.1")


def test_stream_requires_the_token(voice_client):
    from starlette.websockets import WebSocketDisconnect

    with pytest.raises(WebSocketDisconnect):
        with voice_client.websocket_connect("ws://127.0.0.1/voice/stream") as ws:
            ws.receive_json()


def test_stream_transcribes_a_command(voice_client):
    headers = {"Authorization": f"Bearer {TOKEN}"}
    with voice_client.websocket_connect("ws://127.0.0.1/voice/stream", headers=headers) as ws:
        ready = ws.receive_json()
        assert ready == {"type": "ready"}
        ws.send_text(json.dumps({"mode": "command"}))
        ws.send_bytes(chunks(20))
        assert ws.receive_json() == {"type": "transcribing"}
        transcript = ws.receive_json()
        assert transcript["type"] == "transcript" and transcript["text"]
