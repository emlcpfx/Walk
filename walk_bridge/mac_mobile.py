"""Private local TLS endpoint for an iPhone paired using Xcode device services."""
import logging
import os
import threading
from pathlib import Path

import uvicorn
from fastapi.responses import Response

from .config import BridgeConfig
from .server import create_app


def _warmup_kokoro(app) -> None:
    tts = app.state.router.tts
    original_timeout = tts.worker_timeout_sec
    try:
        tts.worker_timeout_sec = max(original_timeout, 60.0)
        tts.warmup()
        tts.synthesize_mp3("Ready.")
    except Exception:
        logging.getLogger(__name__).warning("Kokoro warmup skipped", exc_info=True)
    finally:
        tts.worker_timeout_sec = original_timeout


def main():
    if hasattr(os, "umask"):
        os.umask(0o077)
    home = Path.home()
    root = Path(os.getenv("WALK_MAC_ROOT", home / "Library/Application Support/WalkLocal")).expanduser()
    cfg = BridgeConfig(mobile_only=True, data_dir=root / "mobile",
                       kokoro_python=Path(os.getenv("WALK_KOKORO_PYTHON", root / "kokoro-venv/bin/python")),
                       workspaces_root=Path(os.getenv("WALK_WORKSPACES_ROOT", home / "Developer")))
    app = create_app(cfg, mobile_password=(root / "password").read_text().strip())

    @app.middleware("http")
    async def native_only(request, call_next):
        path = request.url.path
        if request.headers.get("origin") or not (
            path in ("/api/state", "/api/wrist", "/api/mobile/inbox", "/api/playback/control") or
            path.startswith((
                "/api/desktop/",
                "/api/mobile/history/",
                "/api/wrist/",
                "/api/playback/",
                "/api/audio/",
                "/api/direct/sessions/",
            ))
        ):
            return Response(status_code=403)
        return await call_next(request)

    if cfg.kokoro_python.exists():
        threading.Thread(target=_warmup_kokoro, args=(app,), daemon=True).start()

    uvicorn.run(app, host=os.environ["WALK_MAC_ADDRESS"], port=int(os.getenv("WALK_MAC_PORT", "18770")),
                ssl_certfile=str(root / "phone.crt"), ssl_keyfile=str(root / "phone.key"),
                access_log=False)


if __name__ == "__main__":
    main()
