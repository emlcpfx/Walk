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
            wav = np.concatenate(chunks, axis=0)
            sf.write(str(out_wav), wav, 24000)
            resp = {"ok": True, "wav": str(out_wav), "seconds": round(len(wav) / 24000.0, 2)}
        except Exception as exc:
            resp = {"ok": False, "error": str(exc)}
        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
