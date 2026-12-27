"""CLI entrypoint for Walk Voice Bridge."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import uvicorn

from .config import BridgeConfig, _parse_allowed_session_ids
from .server import create_app


def main() -> None:
    ap = argparse.ArgumentParser(description="Run the Walk Voice Bridge local server.")
    ap.add_argument("--host", default=os.environ.get("WALK_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("WALK_PORT", "8766")))
    ap.add_argument("--data-dir", default=os.environ.get("WALK_DATA_DIR", ""))
    ap.add_argument(
        "--allowed-session-id",
        action="append",
        default=[],
        help="Optional external_session_id allowlist (repeatable or comma-separated).",
    )
    args = ap.parse_args()

    cfg_kwargs: dict[str, object] = {"host": args.host, "port": args.port}
    if args.data_dir:
        cfg_kwargs["data_dir"] = Path(args.data_dir).expanduser().resolve()
    if args.allowed_session_id:
        cfg_kwargs["allowed_session_ids"] = _parse_allowed_session_ids(args.allowed_session_id)
    cfg = BridgeConfig(**cfg_kwargs)  # type: ignore[arg-type]
    app = create_app(cfg)
    uvicorn.run(app, host=cfg.host, port=cfg.port, log_level="info")


if __name__ == "__main__":
    main()
