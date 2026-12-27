"""P00-T04 / COND-PRIV-01: speech transcription privacy hotfix.

Loads the agent module by file path (the advisor and finagent backends both use a top-level
``app`` package, so a normal import would collide) with the Azure Speech SDK stubbed, so the
test needs no credentials, audio device or network.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict

import pytest

AGENT_FILE = Path(__file__).resolve().parents[1] / "app" / "agents" / "speech_transcription_agent.py"
AUDIO_LOGGING = "SpeechServiceConnection_EnableAudioLogging"


class _SpeechConfig:
    def __init__(self, subscription: str, region: str) -> None:
        self.props: Dict[str, str] = {}
        self.speech_recognition_language = ""

    def request_word_level_timestamps(self) -> None: ...
    def set_profanity(self, *_: Any) -> None: ...
    def set_service_property(self, **_: Any) -> None: ...

    def set_property(self, prop: Any, value: str) -> None:
        self.props[str(prop)] = value


class _Recognizer:
    def __init__(self, **_: Any) -> None:
        self.properties = SimpleNamespace(props={}, set_property=lambda p, v: self.properties.props.__setitem__(str(p), v))


def _install_stubs(monkeypatch: pytest.MonkeyPatch) -> None:
    speech = types.ModuleType("azure.cognitiveservices.speech")
    speech.SpeechConfig = _SpeechConfig  # type: ignore[attr-defined]
    speech.SpeechRecognizer = _Recognizer  # type: ignore[attr-defined]
    speech.AudioConfig = lambda **_: object()  # type: ignore[attr-defined]
    speech.ResultReason = SimpleNamespace(RecognizedSpeech=1)  # type: ignore[attr-defined]
    speech.CancellationReason = SimpleNamespace(Error=1)  # type: ignore[attr-defined]
    speech.PropertyId = SimpleNamespace(  # type: ignore[attr-defined]
        SpeechServiceConnection_EnableAudioLogging=AUDIO_LOGGING,
        SpeechServiceConnection_RecoLanguage="RecoLanguage",
        SpeechServiceResponse_JsonResult="JsonResult",
    )
    speech.OutputFormat = SimpleNamespace(Detailed=1)  # type: ignore[attr-defined]
    speech.ProfanityOption = SimpleNamespace(Masked=1)  # type: ignore[attr-defined]
    speech.ServicePropertyChannel = SimpleNamespace(UriQueryParameter=1)  # type: ignore[attr-defined]
    speech.audio = SimpleNamespace(AudioStreamFormat=lambda **_: 1, PushAudioInputStream=lambda *_: 1)  # type: ignore[attr-defined]
    for name in ("azure", "azure.cognitiveservices"):
        monkeypatch.setitem(sys.modules, name, sys.modules.get(name) or types.ModuleType(name))
    monkeypatch.setitem(sys.modules, "azure.cognitiveservices.speech", speech)

    if importlib.util.find_spec("agent_framework") is None:  # legacy build has it; CI-light may not
        af = types.ModuleType("agent_framework")

        class _BaseAgent:
            def __init__(self, name: str = "", description: str = "", **_: Any) -> None:
                self.name, self.description = name, description

        for attr in ("ChatMessage", "Role", "TextContent", "AgentRunResponse", "AgentRunResponseUpdate", "AgentThread"):
            setattr(af, attr, type(attr, (), {"__init__": lambda self, *a, **k: None}))
        af.BaseAgent = _BaseAgent  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "agent_framework", af)


@pytest.fixture
def agent_module(monkeypatch: pytest.MonkeyPatch):
    _install_stubs(monkeypatch)
    spec = importlib.util.spec_from_file_location("speech_transcription_agent_under_test", AGENT_FILE)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ADVISOR_ALLOW_LOCAL_RAW_TRANSCRIPT_SAVE", raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)


def _make_agent(module, tmp_path: Path):
    settings = SimpleNamespace(
        AZURE_SPEECH_KEY="k", AZURE_SPEECH_REGION="eastus", azure_speech_language="en-US",
        data_directory=str(tmp_path), enable_speaker_diarization=True,
    )
    return module.SpeechTranscriptionAgent(settings)


RESULT = {"session_id": "s1", "full_transcription": "my SSN is 123-45-6789", "transcription_segments": []}


def test_service_side_audio_logging_is_disabled_at_construction(agent_module, tmp_path: Path) -> None:
    agent = _make_agent(agent_module, tmp_path)
    assert agent.speech_config.props[AUDIO_LOGGING] == "false"


def test_diarization_does_not_reenable_audio_logging(agent_module, tmp_path: Path) -> None:
    agent = _make_agent(agent_module, tmp_path)
    recognizer = _Recognizer()
    agent._enable_speaker_diarization(recognizer)
    assert recognizer.properties.props[AUDIO_LOGGING] == "false"


def test_raw_transcript_writer_is_removed(agent_module, tmp_path: Path) -> None:
    """COND-PRIV-01: the raw local transcript writer is deleted, not merely gated."""
    agent = _make_agent(agent_module, tmp_path)
    assert not hasattr(agent, "_save_transcription")
    assert not hasattr(agent, "_raw_transcript_save_allowed")
    source = AGENT_FILE.read_text(encoding="utf-8")
    assert "json.dump(" not in source
    assert "ADVISOR_ALLOW_LOCAL_RAW_TRANSCRIPT_SAVE" not in source
    assert list(tmp_path.iterdir()) == []  # no data directory side effects


@pytest.mark.parametrize("flag", [False, None, 0, "true", 1])
def test_live_capture_requires_recording_notice(agent_module, tmp_path: Path, flag: Any) -> None:
    agent = _make_agent(agent_module, tmp_path)
    with pytest.raises(agent_module.RecordingNoticeRequired):
        agent.create_continuous_recognizer(object(), recording_notice_acknowledged=flag)


def test_live_capture_default_is_fail_closed(agent_module, tmp_path: Path) -> None:
    agent = _make_agent(agent_module, tmp_path)
    with pytest.raises(agent_module.RecordingNoticeRequired):
        agent.create_continuous_recognizer(object())


def test_live_capture_allowed_when_notice_acknowledged(agent_module, tmp_path: Path) -> None:
    agent = _make_agent(agent_module, tmp_path)
    recognizer = agent.create_continuous_recognizer(object(), recording_notice_acknowledged=True)
    assert recognizer is not None
    assert recognizer.properties.props[AUDIO_LOGGING] == "false"
