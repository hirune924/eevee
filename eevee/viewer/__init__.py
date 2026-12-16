"""Open the local research viewer in a browser."""

import argparse
import socket
import webbrowser
from pathlib import Path

import uvicorn

from ..language import add_language_option
from .app import create_app


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="eevee view", description="Inspect current and saved Eevee studies.")
    parser.add_argument("--cwd", type=Path, default=Path.cwd(), help="project containing the Eevee research")
    add_language_option(parser)
    parser.add_argument("--port", type=int, default=0, help="local port (0 chooses an available port)")
    parser.add_argument("--no-open", action="store_true", help="print the URL and leave the browser closed")
    args = parser.parse_args(argv)
    project = args.cwd.expanduser().resolve()
    if not project.is_dir():
        parser.error(f"No such project directory: {project}")
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")

    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind(("127.0.0.1", args.port))
            listener.listen(128)
        except OSError as error:
            parser.error(str(error))
        url = f"http://127.0.0.1:{listener.getsockname()[1]}/"
        print(f"Eevee viewer: {url}  (Ctrl+C to stop)", flush=True)
        if not args.no_open:
            try:
                webbrowser.open(url)
            except webbrowser.Error:
                pass  # The printed URL remains available.
        app = create_app(project, language=args.language)
        server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="warning"))
        server.run(sockets=[listener])
    return 0
