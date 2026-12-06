"""The slice of the openai-whisper API that bot_core.py uses, backed by whisper.cpp.

bot_core.py needs only three things: ``load_model(name)``, ``load_audio(path)``
(it only takes ``len()`` of the result, to get the duration) and
``model.transcribe(path)["text"]``. Keeping that interface means bot_core.py
changes one import line and its tests, which patch ``bot_core.whisper``, still
work. Needs ``ffmpeg`` and ``whisper-cli`` on PATH (both static binaries in the
image) and downloads ggml models into WHISPER_MODEL_DIR (mount it as a volume).
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import urllib.request
import wave
from pathlib import Path

SAMPLE_RATE = 16000
MODEL_DIR = Path(os.environ.get("WHISPER_MODEL_DIR", "/app/models"))
MODEL_URL = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/{file}"
# openai-whisper auto-detects the language; whisper-cli defaults to English.
LANGUAGE = os.environ.get("WHISPER_LANGUAGE", "auto")
# NUM_WORKERS jobs may run at once, so give each a share of the CPUs this process may use.
_CPUS = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 2
THREADS = int(os.environ.get("WHISPER_THREADS", "0")) or max(
    1, _CPUS // int(os.environ.get("NUM_WORKERS", "2"))
)


def _to_wav16k(src: str, dst: str) -> None:
    subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", src,
         "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le", dst],
        check=True, capture_output=True,
    )


class _Samples:
    """Stands in for whisper.load_audio()'s array: bot_core only calls len() on it."""

    def __init__(self, count: int) -> None:
        self._count = count

    def __len__(self) -> int:
        return self._count


def load_audio(path: str) -> _Samples:
    """Decode like whisper.load_audio (16 kHz mono) and report the sample count."""
    with tempfile.TemporaryDirectory() as tmp:
        wav = os.path.join(tmp, "audio.wav")
        _to_wav16k(path, wav)
        with wave.open(wav) as w:
            return _Samples(w.getnframes())


class Model:
    def __init__(self, path: Path) -> None:
        self.path = path

    def transcribe(self, audio_path: str) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            wav = os.path.join(tmp, "audio.wav")
            _to_wav16k(audio_path, wav)
            prefix = os.path.join(tmp, "out")
            subprocess.run(
                ["whisper-cli", "-m", str(self.path), "-f", wav, "-l", LANGUAGE,
                 "-t", str(THREADS), "-np", "-otxt", "-of", prefix],
                check=True, capture_output=True,
            )
            lines = Path(prefix + ".txt").read_text(encoding="utf-8").splitlines()
        return {"text": " ".join(line.strip() for line in lines if line.strip())}


def _download(url: str, dest: Path) -> None:
    """Fetch into a temp file beside dest, then rename it: never a half-written model."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".part")
    try:
        with os.fdopen(fd, "wb") as out, urllib.request.urlopen(url, timeout=60) as resp:
            shutil.copyfileobj(resp, out, 1 << 20)
        os.replace(tmp, dest)
    except BaseException:
        os.unlink(tmp)
        raise


# openai-whisper names whose ggml file is named differently
_ALIASES = {"large": "large-v3", "turbo": "large-v3-turbo"}


def model_file(name: str) -> str:
    """Map an openai-whisper model name to its ggml file name ("base" -> "ggml-base.bin")."""
    if name.startswith("ggml-"):
        return name if name.endswith(".bin") else f"{name}.bin"
    return f"ggml-{_ALIASES.get(name, name)}.bin"


def load_model(name: str) -> Model:
    """Accept a model name ("base", "small", "tiny.en", ...) or a path to a ggml .bin."""
    given = Path(name).expanduser()
    if given.is_file():
        return Model(given)
    file = model_file(name)
    path = MODEL_DIR / file
    if not path.is_file():
        _download(MODEL_URL.format(file=file), path)
    return Model(path)
