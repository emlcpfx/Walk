"""Warm local Kokoro-82M TTS manager (reuses existing kokoro_venv, zero API keys)."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
import uuid
from pathlib import Path
from typing import Optional

from .config import BridgeConfig


def _norm_path(path: Path | str) -> str:
    try:
        return os.path.normcase(str(Path(path).resolve()))
    except OSError:
        return os.path.normcase(str(path))


class LocalKokoroTTS:
    """Keeps Kokoro-82M warm in a child process inside kokoro_venv for sub-second synthesis."""

    def __init__(self, config: BridgeConfig, *, worker_timeout_sec: Optional[float] = None) -> None:
        self.config = config
        self.worker_timeout_sec = float(
            worker_timeout_sec
            if worker_timeout_sec is not None
            else getattr(config, "kokoro_timeout_sec", 30.0)
        )
        self._proc: Optional[subprocess.Popen[str]] = None
        self._lock = threading.Lock()
        self._worker_script = Path(__file__).resolve().with_name("kokoro_worker.py")

    def _readline_with_timeout(self, proc: subprocess.Popen[str], timeout_sec: float) -> str:
        """Read one line from ``proc.stdout`` without deadlocking if the worker hangs."""
        assert proc.stdout is not None
        result_q: queue.Queue[tuple[bool, str | BaseException]] = queue.Queue(maxsize=1)

        def _reader() -> None:
            try:
                assert proc.stdout is not None
                line = proc.stdout.readline()
                result_q.put((True, line))
            except BaseException as exc:  # pragma: no cover - defensive
                result_q.put((False, exc))

        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        try:
            ok, payload = result_q.get(timeout=max(0.01, float(timeout_sec)))
        except queue.Empty as exc:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=2.0)
            except (OSError, subprocess.TimeoutExpired):
                pass
            self._proc = None
            raise TimeoutError(f"Kokoro worker timed out after {timeout_sec}s") from exc

        if not ok:
            assert isinstance(payload, BaseException)
            raise RuntimeError(f"Kokoro worker read failed: {payload}") from payload
        return str(payload)

    def _start_worker(self) -> subprocess.Popen[str]:
        if not self.config.kokoro_python.exists():
            raise RuntimeError(f"Kokoro Python not found at {self.config.kokoro_python}")
        proc = subprocess.Popen(
            [str(self.config.kokoro_python), str(self._worker_script)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        ready_line = self._readline_with_timeout(proc, self.worker_timeout_sec)
        if not ready_line:
            err = proc.stderr.read() if proc.stderr else ""
            raise RuntimeError(f"Kokoro worker failed to start: {err[-300:]}")
        info = json.loads(ready_line)
        if not info.get("ready"):
            raise RuntimeError(f"Unexpected Kokoro worker handshake: {info}")
        return proc

    def _ensure_worker(self) -> subprocess.Popen[str]:
        if self._proc is None or self._proc.poll() is not None:
            self._proc = self._start_worker()
        return self._proc

    def warmup(self) -> None:
        with self._lock:
            self._ensure_worker()

    def synthesize_mp3(
        self,
        text: str,
        voice: Optional[str] = None,
        speed: Optional[float] = None,
        *,
        protected_paths: Optional[set[str]] = None,
    ) -> Path:
        """Synthesize text to a compact MP3 file in audio_cache_dir and return its Path."""
        lines = [" ".join(line.split()) for line in text.splitlines()]
        clean_text = "\n".join(line for line in lines if line).strip()
        if not clean_text:
            raise ValueError("Cannot synthesize empty text")

        clip_id = uuid.uuid4().hex[:12]
        wav_path = self.config.audio_cache_dir / f"{clip_id}.wav"
        mp3_path = self.config.audio_cache_dir / f"{clip_id}.mp3"

        with self._lock:
            proc = self._ensure_worker()
            assert proc.stdin is not None and proc.stdout is not None
            req = {
                "text": clean_text,
                "out_wav": str(wav_path),
                "voice": voice or self.config.kokoro_voice,
                "speed": speed or self.config.kokoro_speed,
            }
            proc.stdin.write(json.dumps(req) + "\n")
            proc.stdin.flush()
            resp_line = self._readline_with_timeout(proc, self.worker_timeout_sec)
            if not resp_line:
                self._proc = None
                raise RuntimeError("Kokoro worker exited unexpectedly")
            resp = json.loads(resp_line)
            if not resp.get("ok"):
                raise RuntimeError(f"Kokoro synthesis failed: {resp.get('error')}")

        ff = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(wav_path),
                "-ac",
                "1",
                "-ar",
                "24000",
                "-codec:a",
                "libmp3lame",
                "-b:a",
                "48k",
                str(mp3_path),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        wav_path.unlink(missing_ok=True)
        if ff.returncode != 0 or not mp3_path.exists():
            raise RuntimeError(f"MP3 encode failed: {(ff.stderr or ff.stdout)[-240:]}")

        self._prune_cache(keep=40, protected_paths=protected_paths)
        return mp3_path

    def _prune_cache(
        self,
        max_files: int = 40,
        *,
        keep: Optional[int] = None,
        protected_paths: Optional[set[str]] = None,
    ) -> None:
        limit = max(0, int(keep if keep is not None else max_files))
        protected_norm = {_norm_path(p) for p in (protected_paths or set()) if p}
        if not self.config.audio_cache_dir.exists():
            return
        files = sorted(
            self.config.audio_cache_dir.glob("*.mp3"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for idx, old in enumerate(files):
            if idx < limit:
                continue
            if _norm_path(old) in protected_norm:
                continue
            old.unlink(missing_ok=True)

    def shutdown(self) -> None:
        with self._lock:
            if self._proc and self._proc.poll() is None:
                self._proc.terminate()
                self._proc = None
