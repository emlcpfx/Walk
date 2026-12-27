"""Private mobile instance. Credentials come from the per-user Windows launcher."""
import os
from pathlib import Path
import uvicorn
from .config import BridgeConfig
from .server import create_app

if __name__ == "__main__":
    if hasattr(os, "umask"):
        os.umask(0o077)
    root = Path(os.environ["LOCALAPPDATA"]) / "WalkVoice"
    cfg = BridgeConfig(data_dir=root / "mobile", mobile_only=True, host="127.0.0.1", port=18768)
    password = os.environ.pop("WALK_PHONE_PASSWORD")
    key = os.environ.pop("WALK_PAIR_KEY")
    app = create_app(cfg, mobile_password=password, pairing_key=key)
    uvicorn.run(app, host=cfg.host, port=cfg.port, access_log=False)
