from __future__ import annotations

import argparse
import os
from pathlib import Path
import signal
import sys
import threading
from typing import List, Optional

from orca_web import __version__
from orca_web.server import OrcaApp, OrcaHTTPServer


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Orca Web — Offline Web ADE for Native Coding Agents")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765)")
    parser.add_argument("--token", default=None, help="Auth token (or ORCA_WEB_TOKEN env)")
    parser.add_argument("--token-file", default=None, help="Path to file containing auth token")
    parser.add_argument("--no-auth", action="store_true", help="Disable token authentication")
    parser.add_argument(
        "--db",
        default=str(Path.home() / ".orca-web" / "orca.db"),
        help="SQLite database path",
    )
    parser.add_argument("--no-tmux", action="store_true", help="Disable tmux session backing")
    return parser


def resolve_auth_token(args: argparse.Namespace) -> Optional[str]:
    if args.token_file:
        raw = Path(args.token_file).expanduser().read_text(encoding="utf-8").strip()
        if not raw:
            raise ValueError(f"Token file is empty: {args.token_file}")
        return raw
    return args.token or os.environ.get("ORCA_WEB_TOKEN")


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    auth_required = not args.no_auth
    token = resolve_auth_token(args) if auth_required else None
    static_dir = str((Path(__file__).resolve().parent / "static").resolve())

    app = OrcaApp(
        db_path=args.db,
        static_dir=static_dir,
        auth_token=token,
        auth_required=auth_required,
        use_tmux=False if args.no_tmux else None,
    )
    server = OrcaHTTPServer((args.host, args.port), app)
    bound_host, bound_port = server.server_address[:2]
    app.set_server_url(bound_host, bound_port)

    def _request_shutdown(_signum: int, _frame: object) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _request_shutdown)
    signal.signal(signal.SIGTERM, _request_shutdown)

    print(f"Orca Web v{__version__} listening on http://{bound_host}:{bound_port}", flush=True)
    if app.auth_required:
        print(f"Auth token: {app.auth_token}", flush=True)
    else:
        print("Auth: DISABLED (--no-auth)", flush=True)
    print(f"tmux backing: {'enabled' if app.pty_manager.use_tmux else 'disabled'}", flush=True)
    print(f"Database: {args.db}", flush=True)

    try:
        server.serve_forever()
    finally:
        server.server_close()
        app.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
