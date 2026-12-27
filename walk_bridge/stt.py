"""Local faster-whisper Speech-to-Text module (zero API keys)."""

from __future__ import annotations

import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Optional

from .config import BridgeConfig


class LocalWhisperSTT:
    """Lazy-loads faster-whisper locally and transcodes browser audio via ffmpeg."""

    def __init__(self, config: BridgeConfig) -> None:
        self.config = config
        self._model = None
        self._lock = threading.Lock()

    def _ensure_model(self):
        if self._model is not None:
            return self._model
        with self._lock:
            if self._model is not None:
                return self._model
            from faster_whisper import WhisperModel

            device = self.config.whisper_device
            compute = self.config.whisper_compute_type
            if device == "auto":
                try:
                    import ctranslate2

                    if ctranslate2.get_cuda_device_count() > 0:
                        device = "cuda"
                        compute = "float16"
                    else:
                        device = "cpu"
                        compute = "int8"
                except Exception:
                    device = "cpu"
                    compute = "int8"

            try:
                self._model = WhisperModel(self.config.whisper_model, device=device, compute_type=compute)
            except Exception:
                self._model = WhisperModel(self.config.whisper_model, device="cpu", compute_type="int8")
            return self._model

    def warmup(self) -> None:
        self._ensure_model()

    def transcribe_bytes(self, audio_bytes: bytes, filename_hint: str = "clip.webm") -> str:
        if not audio_bytes or len(audio_bytes) < 400:
            return ""
        raw_suffix = (Path(filename_hint).suffix or ".webm").lower()
        suffix = raw_suffix if raw_suffix in {".webm", ".mp4", ".m4a", ".wav", ".ogg", ".aac"} else ".webm"
        with tempfile.TemporaryDirectory(prefix="walk_stt_") as tmpdir:
            src_path = Path(tmpdir) / f"input{suffix}"
            wav_path = Path(tmpdir) / "normalized.wav"
            src_path.write_bytes(audio_bytes)

            proc = subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    str(src_path),
                    "-ac",
                    "1",
                    "-ar",
                    "16000",
                    "-f",
                    "wav",
                    str(wav_path),
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if proc.returncode != 0 or not wav_path.exists() or wav_path.stat().st_size < 1000:
                raise RuntimeError(f"ffmpeg decode failed: {(proc.stderr or proc.stdout)[-240:]}")

            model = self._ensure_model()
            segments, _ = model.transcribe(
                str(wav_path),
                language="en",
                vad_filter=True,
                beam_size=1,
            )
            text = " ".join(seg.text.strip() for seg in segments if seg.text and seg.text.strip()).strip()
            return text
