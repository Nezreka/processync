"""the local status page: http://127.0.0.1:8799 while the worker runs.

the universal UI — a Docker install has no tray, so this page is where
the machine's owner sees what the worker is doing and pauses it. plain
stdlib http.server, no external assets, bound to loopback only.
"""

from __future__ import annotations

import html
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from processync import config as config_mod
from processync.identity import WorkerIdentity
from processync.runner import WorkerState

_PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>Processync</title>
<style>
body {{ font-family: system-ui, sans-serif; margin: 2rem auto; max-width: 34rem; padding: 0 1rem; }}
h1 {{ font-size: 1.3rem; }} .mode {{ font-weight: 600; }}
table {{ border-collapse: collapse; }} td {{ padding: 0.15rem 1rem 0.15rem 0; }}
button {{ margin-right: 0.5rem; padding: 0.4rem 0.9rem; }}
</style></head><body>
<h1>Processync</h1>
<p>Worker <code>{fingerprint}</code> for <code>{server}</code></p>
<p class="mode">{mode}</p>
<p>{detail}</p>
<table>
<tr><td>Server has this worker</td><td>{enabled}</td></tr>
<tr><td>Current job</td><td>{current_job}</td></tr>
<tr><td>Jobs completed</td><td>{completed}</td></tr>
<tr><td>Jobs yielded</td><td>{yielded}</td></tr>
<tr><td>Jobs failed</td><td>{failed}</td></tr>
<tr><td>Paused</td><td>{paused}</td></tr>
</table>
<p>
<form method="post" action="/pause" style="display:inline">
<input type="hidden" name="hours" value="1"><button>Pause 1 hour</button></form>
<form method="post" action="/pause" style="display:inline">
<input type="hidden" name="hours" value="24"><button>Pause a day</button></form>
<form method="post" action="/pause" style="display:inline">
<input type="hidden" name="indefinite" value="1"><button>Pause until resumed</button></form>
<form method="post" action="/resume" style="display:inline"><button>Resume</button></form>
</p>
</body></html>"""


def _handler(home: Path, state: WorkerState, identity: WorkerIdentity,
             server_url: str) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:  # quiet
            pass

        def do_GET(self) -> None:  # noqa: N802 - http.server's name
            snap = state.snapshot()
            pause = config_mod.read_pause(home)
            if pause is None:
                paused = "no"
            elif pause.get("mode") == "indefinite":
                paused = "yes, until resumed"
            else:
                paused = f"yes, until {time.strftime('%H:%M', time.localtime(float(pause['until'])))}"
            body = _PAGE.format(
                fingerprint=html.escape(identity.fingerprint),
                server=html.escape(server_url or "(not paired)"),
                mode=html.escape(str(snap["mode"])),
                detail=html.escape(str(snap["detail"] or "")),
                enabled="on" if snap["enabled"] else ("off" if snap["enabled"] is not None else "unknown"),
                current_job=html.escape(str(snap["current_job"] or "—")),
                completed=snap["completed"], yielded=snap["yielded"], failed=snap["failed"],
                paused=html.escape(paused),
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802 - http.server's name
            length = int(self.headers.get("Content-Length") or 0)
            form = parse_qs(self.rfile.read(length).decode("utf-8")) if length else {}
            if self.path == "/pause":
                if form.get("indefinite"):
                    config_mod.set_pause(home, indefinite=True)
                else:
                    hours = float((form.get("hours") or ["1"])[0])
                    config_mod.set_pause(home, hours=hours)
            elif self.path == "/resume":
                config_mod.clear_pause(home)
            self.send_response(303)
            self.send_header("Location", "/")
            self.end_headers()

    return Handler


def serve(home: Path, state: WorkerState, identity: WorkerIdentity,
          server_url: str, port: int) -> ThreadingHTTPServer:
    """start the status page on a daemon thread; returns the server."""
    server = ThreadingHTTPServer(("127.0.0.1", port), _handler(home, state, identity, server_url))
    thread = threading.Thread(target=server.serve_forever, name="processync-status", daemon=True)
    thread.start()
    return server
