"""Unit tests for whisper_cpp.py, the whisper.cpp-backed stand-in for openai-whisper.

ffmpeg, whisper-cli and the network are all faked, so these run anywhere.
"""
import io
import os
import wave
from pathlib import Path

import pytest

import whisper_cpp


def _write_wav(path, frames, rate=16000):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * frames)


@pytest.mark.parametrize(
    "name, expected",
    [
        ("base", "ggml-base.bin"),
        ("tiny.en", "ggml-tiny.en.bin"),
        ("large", "ggml-large-v3.bin"),
        ("turbo", "ggml-large-v3-turbo.bin"),
        ("large-v2", "ggml-large-v2.bin"),
        ("ggml-small.bin", "ggml-small.bin"),
        ("ggml-small", "ggml-small.bin"),
    ],
)
def test_model_file_maps_openai_names(name, expected):
    assert whisper_cpp.model_file(name) == expected


def test_load_model_accepts_existing_path(tmp_path):
    model = tmp_path / "custom.bin"
    model.write_bytes(b"x")
    assert whisper_cpp.load_model(str(model)).path == model


def test_load_model_downloads_once(tmp_path, monkeypatch):
    monkeypatch.setattr(whisper_cpp, "MODEL_DIR", tmp_path)
    calls = []

    def fake_download(url, dest):
        calls.append(url)
        dest.write_bytes(b"model")

    monkeypatch.setattr(whisper_cpp, "_download", fake_download)
    first = whisper_cpp.load_model("base")
    second = whisper_cpp.load_model("base")
    assert first.path == second.path == tmp_path / "ggml-base.bin"
    assert calls == [whisper_cpp.MODEL_URL.format(file="ggml-base.bin")]


def test_download_is_atomic(tmp_path, monkeypatch):
    dest = tmp_path / "ggml-base.bin"

    class Broken(io.BytesIO):
        def read(self, *args):
            raise OSError("connection reset")

    monkeypatch.setattr(whisper_cpp.urllib.request, "urlopen", lambda url, timeout: Broken())
    with pytest.raises(OSError):
        whisper_cpp._download("https://example.invalid/model", dest)
    assert list(tmp_path.iterdir()) == []  # no partial model, no leftover temp file

    monkeypatch.setattr(whisper_cpp.urllib.request, "urlopen", lambda url, timeout: io.BytesIO(b"weights"))
    whisper_cpp._download("https://example.invalid/model", dest)
    assert dest.read_bytes() == b"weights"
    assert list(tmp_path.iterdir()) == [dest]


def test_load_audio_reports_sample_count(monkeypatch):
    monkeypatch.setattr(whisper_cpp, "_to_wav16k", lambda src, dst: _write_wav(dst, 48000))
    audio = whisper_cpp.load_audio("voice.ogg")
    assert len(audio) == 48000
    assert len(audio) / whisper_cpp.SAMPLE_RATE == 3.0  # how bot_core.py computes the duration


def test_transcribe_runs_whisper_cli_and_joins_lines(tmp_path, monkeypatch):
    seen = {}

    def fake_run(cmd, check, capture_output):
        assert check and capture_output
        if cmd[0] == "ffmpeg":
            _write_wav(cmd[cmd.index("-c:a") + 2], 1600)
        else:
            seen["cmd"] = cmd
            Path(cmd[cmd.index("-of") + 1] + ".txt").write_text(" Hello there.\n\n General Kenobi. \n", encoding="utf-8")

    monkeypatch.setattr(whisper_cpp.subprocess, "run", fake_run)
    monkeypatch.setattr(whisper_cpp, "LANGUAGE", "auto")
    monkeypatch.setattr(whisper_cpp, "THREADS", 3)
    result = whisper_cpp.Model(tmp_path / "ggml-base.bin").transcribe("voice.ogg")

    assert result == {"text": "Hello there. General Kenobi."}
    cmd = seen["cmd"]
    assert cmd[0] == "whisper-cli"
    assert cmd[cmd.index("-m") + 1] == str(tmp_path / "ggml-base.bin")
    assert cmd[cmd.index("-l") + 1] == "auto"
    assert cmd[cmd.index("-t") + 1] == "3"


def test_transcribe_propagates_whisper_cli_failure(tmp_path, monkeypatch):
    import subprocess

    def fake_run(cmd, check, capture_output):
        if cmd[0] == "ffmpeg":
            _write_wav(cmd[cmd.index("-c:a") + 2], 1600)
        else:
            raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(whisper_cpp.subprocess, "run", fake_run)
    with pytest.raises(subprocess.CalledProcessError):
        whisper_cpp.Model(tmp_path / "m.bin").transcribe("voice.ogg")


def test_threads_default_shares_cpus_between_workers(monkeypatch):
    import importlib

    monkeypatch.delenv("WHISPER_THREADS", raising=False)
    monkeypatch.setenv("NUM_WORKERS", "2")
    monkeypatch.setattr(os, "sched_getaffinity", lambda pid: set(range(8)), raising=False)
    try:
        assert importlib.reload(whisper_cpp).THREADS == 4
        monkeypatch.setenv("WHISPER_THREADS", "1")
        assert importlib.reload(whisper_cpp).THREADS == 1
    finally:
        monkeypatch.undo()
        importlib.reload(whisper_cpp)
