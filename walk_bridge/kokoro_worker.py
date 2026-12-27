"""Persistent Kokoro-82M worker script executed inside the existing kokoro_venv.

Reads one JSON request per line from stdin:
  {"text": "...", "out_wav": "...", "voice": "am_michael", "speed": 1.12}
Writes one JSON response per line to stdout:
  {"ok": true, "wav": "...", "seconds": 3.4}
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import soundfile as sf
from kokoro import KPipeline

REPO_ID = "hexgrad/Kokoro-82M"


def _trim_and_join_chunks(
    chunks: list[np.ndarray],
    sample_rate: int = 24000,
    threshold: float = 0.004,
) -> np.ndarray:
    """Trim excessive leading/trailing silence from Kokoro chunks and join naturally."""
    lead_pad = int(0.04 * sample_rate)
    trail_pad = int(0.06 * sample_rate)
    inter_pause = np.zeros(int(0.14 * sample_rate), dtype=np.float32)
    final_pad = np.zeros(int(0.10 * sample_rate), dtype=np.float32)

    trimmed: list[np.ndarray] = []
    for chunk in chunks:
        arr = np.asarray(chunk, dtype=np.float32)
        if arr.size == 0:
            continue
        voiced = np.where(np.abs(arr) > threshold)[0]
        if voiced.size == 0:
            continue
        start = max(0, int(voiced[0]) - lead_pad)
        end = min(arr.size, int(voiced[-1]) + 1 + trail_pad)
        trimmed.append(arr[start:end])

    if not trimmed:
        return np.concatenate(chunks, axis=0)

    parts: list[np.ndarray] = []
    for idx, piece in enumerate(trimmed):
        if idx > 0:
            parts.append(inter_pause)
        parts.append(piece)
    parts.append(final_pad)
    return np.concatenate(parts, axis=0)


def main() -> None:
    pipeline = KPipeline(lang_code="a", repo_id=REPO_ID)
    sys.stdout.write(json.dumps({"ready": True}) + "\n")
    sys.stdout.flush()

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            text = str(req.get("text", "")).strip()
            out_wav = Path(req["out_wav"])
            voice = str(req.get("voice", "am_michael"))
            speed = float(req.get("speed", 1.12))
            if not text:
                raise ValueError("Empty text")
            out_wav.parent.mkdir(parents=True, exist_ok=True)
            chunks = []
            for _, _, audio in pipeline(text, voice=voice, speed=speed, split_pattern=r"\n+"):
                if audio is not None and len(audio) > 0:
                    chunks.append(np.asarray(audio, dtype=np.float32))
            if not chunks:
                raise RuntimeError("Kokoro produced no audio chunks")
            wav = _trim_and_join_chunks(chunks, sample_rate=24000)
            sf.write(str(out_wav), wav, 24000)
            resp = {"ok": True, "wav": str(out_wav), "seconds": round(len(wav) / 24000.0, 2)}
        except Exception as exc:
            resp = {"ok": False, "error": str(exc)}
        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
