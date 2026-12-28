"""the local status page: http://127.0.0.1:8799 while the worker runs.

the universal UI — a Docker install has no tray, so this page is where
the machine's owner sees what the worker is doing and pauses it. plain
stdlib http.server, no external assets, bound to loopback only.

loopback alone is not an access control: any web page the owner has
open can POST to 127.0.0.1, and a DNS-rebinding site can read it. so
every request must arrive with a loopback Host header, and every
state-changing POST must carry the per-run token the page itself hands
out (and, when the browser sends one, a loopback Origin). without
that, "the owner outranks the server" would mean "any site the owner
visits outranks the owner" — a cross-site POST could lift an
indefinite pause.
"""

from __future__ import annotations

import html
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlsplit

from processync import config as config_mod
from processync.identity import WorkerIdentity
from processync.runner import WorkerState

# hosts a request may claim to be for; anything else is a rebinding
# attempt or a proxy's confusion, and is refused
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

# the longest pause the page will set: a week. (the CLI takes what the
# owner types; the page's form fields are not the owner typing.)
MAX_PAUSE_HOURS = 24.0 * 7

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
<input type="hidden" name="token" value="{token}">
<input type="hidden" name="hours" value="1"><button>Pause 1 hour</button></form>
<form method="post" action="/pause" style="display:inline">
<input type="hidden" name="token" value="{token}">
<input type="hidden" name="hours" value="24"><button>Pause a day</button></form>
<form method="post" action="/pause" style="display:inline">
<input type="hidden" name="token" value="{token}">
<input type="hidden" name="indefinite" value="1"><button>Pause until resumed</button></form>
<form method="post" action="/resume" style="display:inline">
<input type="hidden" name="token" value="{token}"><button>Resume</button></form>
</p>
</body></html>"""


def _host_allowed(host_header: Optional[str]) -> bool:
    """is this Host header one of loopback's names? the port is the
    client's business; the name is not."""
    if not host_header:
        return False
    host = host_header.strip()
    if host.startswith("["):
        name = host[1:].split("]", 1)[0]
    else:
        name = host.rsplit(":", 1)[0] if ":" in host else host
    return name.lower() in _LOOPBACK_HOSTS


def _handler(home: Path, state: WorkerState, identity: WorkerIdentity,
             server_url: str, token: str) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:  # quiet
            pass

        def _refuse(self, status: int, words: str) -> None:
            body = words.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802 - http.server's name
            if not _host_allowed(self.headers.get("Host")):
                return self._refuse(403, "this page only answers to loopback hosts")
            snap = state.snapshot()
            pause = config_mod.read_pause(home)
            if pause is None:
                paused = "no"
            elif pause.get("mode") == "indefinite":
                paused = "yes, until resumed"
            else:
                paused = f"yes, until {time.strftime('%H:%M', time.localtime(float(pause['until'])))}"
            body = _PAGE.format(
                token=html.escape(token),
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
            if not _host_allowed(self.headers.get("Host")):
                return self._refuse(403, "this page only answers to loopback hosts")
            origin = self.headers.get("Origin")
            if origin is not None and urlsplit(origin).hostname not in _LOOPBACK_HOSTS:
                return self._refuse(403, "cross-site requests can't change the worker")
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return self._refuse(400, "a bad content length")
            form = parse_qs(self.rfile.read(length).decode("utf-8")) if length else {}
            given = (form.get("token") or [""])[0]
            if not secrets.compare_digest(given, token):
                return self._refuse(403, "this form didn't come from the status page")
            if self.path == "/pause":
                if form.get("indefinite"):
                    config_mod.set_pause(home, indefinite=True)
                else:
                    try:
                        hours = float((form.get("hours") or ["1"])[0])
                    except ValueError:
                        return self._refuse(400, "pause hours must be a number")
                    if not 0.0 < hours <= MAX_PAUSE_HOURS:
                        return self._refuse(400, "a pause from this page is at most a week")
                    config_mod.set_pause(home, hours=hours)
            elif self.path == "/resume":
                config_mod.clear_pause(home)
            else:
                return self._refuse(404, "no such action")
            self.send_response(303)
            self.send_header("Location", "/")
            self.end_headers()

    return Handler


def serve(home: Path, state: WorkerState, identity: WorkerIdentity,
          server_url: str, port: int) -> ThreadingHTTPServer:
    """start the status page on a daemon thread; returns the server.
    the per-run form token is on it as ``status_token`` — for the page's
    own forms (and the tests); it is never written anywhere."""
    token = secrets.token_urlsafe(24)
    server = ThreadingHTTPServer(("127.0.0.1", port),
                                 _handler(home, state, identity, server_url, token))
    server.status_token = token  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, name="processync-status", daemon=True)
    thread.start()
    return server
