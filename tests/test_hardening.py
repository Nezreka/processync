"""the hostile-review fixes, client and runner side: the channel talks
to the paired server only, downloads are on a leash, results are
delivered honestly or the job is released, malformed job docs can't
wedge the worker, dead runs' temp files are swept, and the pause file
is written atomically.
"""

import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from processync import cli, client as client_mod, config as config_mod
from processync.client import ClientError, ServerClient
from processync.identity import load_or_create_identity
from processync.runner import Runner, WorkerState, sweep_stale_temps


# ── a recording stub server ─────────────────────────────────────────────

class _Stub:
    """routes are callables(handler) the test installs; every request
    is recorded first."""

    def __init__(self):
        self.requests: list[tuple[str, str, dict]] = []
        self.routes: dict[tuple[str, str], object] = {}
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _go(self):
                stub.requests.append((self.command, self.path, dict(self.headers)))
                fn = stub.routes.get((self.command, self.path))
                if fn is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                fn(self)

            do_GET = _go   # noqa: N815 - http.server's names
            do_POST = _go  # noqa: N815

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def stop(self):
        self.server.shutdown()

    def hits(self, path: str) -> int:
        return sum(1 for _, p, _ in self.requests if p == path)


def _send_bytes(handler, body: bytes, status: int = 200):
    handler.send_response(status)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


@pytest.fixture()
def stub():
    s = _Stub()
    yield s
    s.stop()


@pytest.fixture()
def other():
    s = _Stub()
    yield s
    s.stop()


def _client(tmp_path, url):
    identity = load_or_create_identity(tmp_path / "home")
    return ServerClient(url, identity)


def _job(url, size=4):
    return {"job_id": "j1", "input": {"url": url, "size_bytes": size}}


# ── MAJOR 2: the channel talks to the paired server only ────────────────

def test_cross_host_input_url_is_refused_before_any_request(stub, other, tmp_path):
    def serve(handler):
        _send_bytes(handler, b"data")
    other.routes[("GET", "/api/workers/jobs/j1/input")] = serve
    client = _client(tmp_path, stub.url)
    job = _job(f"{other.url}/api/workers/jobs/j1/input")
    with pytest.raises(ClientError, match="paired server"):
        client.download_input(job, tmp_path / "out.bin")
    assert other.requests == []          # not one byte was asked for
    assert not (tmp_path / "out.bin").exists()


def test_same_origin_absolute_input_url_is_fetched(stub, tmp_path):
    def serve(handler):
        _send_bytes(handler, b"data")
    stub.routes[("GET", "/api/workers/jobs/j1/input")] = serve
    client = _client(tmp_path, stub.url)
    dest = tmp_path / "out.bin"
    assert client.download_input(_job(f"{stub.url}/api/workers/jobs/j1/input"), dest) == 4
    assert dest.read_bytes() == b"data"


def test_redirect_on_result_post_is_a_failure_not_a_success(stub, tmp_path):
    def bounce(handler):
        handler.rfile.read(int(handler.headers.get("Content-Length") or 0))
        handler.send_response(302)
        handler.send_header("Location", "/landed")
        handler.end_headers()

    def landed(handler):
        _send_bytes(handler, b"{}")
    stub.routes[("POST", "/api/workers/jobs/j1/result")] = bounce
    stub.routes[("GET", "/landed")] = landed
    client = _client(tmp_path, stub.url)
    with pytest.raises(ClientError):
        client.post_result("j1", analysis={}, embedding_b64="")
    assert stub.hits("/landed") == 0     # the redirect was never followed


def test_redirect_never_forwards_signature_headers(stub, other, tmp_path):
    def bounce(handler):
        handler.rfile.read(int(handler.headers.get("Content-Length") or 0))
        handler.send_response(302)
        handler.send_header("Location", f"{other.url}/stolen")
        handler.end_headers()
    stub.routes[("POST", "/api/workers/heartbeat")] = bounce
    client = _client(tmp_path, stub.url)
    status, _ = client.request_json("POST", "/api/workers/heartbeat", {})
    assert status == 302                 # the caller sees the 3xx...
    assert other.requests == []          # ...and nothing travelled onward


# ── MINOR 1: the download is on a leash ─────────────────────────────────

def test_download_stops_at_the_promised_size(stub, tmp_path):
    def flood(handler):
        handler.send_response(200)
        handler.send_header("Content-Length", str(5 * 1024 * 1024))
        handler.end_headers()
        try:
            for _ in range(80):
                handler.wfile.write(b"x" * 65536)
        except (BrokenPipeError, ConnectionResetError):
            pass
    stub.routes[("GET", "/api/workers/jobs/j1/input")] = flood
    client = _client(tmp_path, stub.url)
    dest = tmp_path / "out.bin"
    with pytest.raises(ClientError, match="promised size"):
        client.download_input(_job("/api/workers/jobs/j1/input", size=1000), dest)
    # the cap is 1000 + 65536 tolerance, and the overshoot chunk that
    # trips it is never written
    assert dest.stat().st_size <= 1000 + 65536


def test_download_without_a_promised_size_still_has_a_hard_cap(stub, tmp_path, monkeypatch):
    monkeypatch.setattr(client_mod, "MAX_DOWNLOAD_BYTES", 100_000)

    def flood(handler):
        handler.send_response(200)
        handler.send_header("Content-Length", str(5 * 1024 * 1024))
        handler.end_headers()
        try:
            for _ in range(80):
                handler.wfile.write(b"x" * 65536)
        except (BrokenPipeError, ConnectionResetError):
            pass
    stub.routes[("GET", "/api/workers/jobs/j1/input")] = flood
    client = _client(tmp_path, stub.url)
    dest = tmp_path / "out.bin"
    job = {"job_id": "j1", "input": {"url": "/api/workers/jobs/j1/input"}}   # no size_bytes
    with pytest.raises(ClientError, match="hard cap"):
        client.download_input(job, dest)
    assert dest.stat().st_size <= 100_000


def test_download_has_a_total_deadline_and_renews_the_lease(stub, tmp_path):
    def trickle(handler):
        handler.send_response(200)
        handler.send_header("Content-Length", str(1024 * 1024))
        handler.end_headers()
        try:
            for _ in range(200):
                handler.wfile.write(b"x")
                handler.wfile.flush()
                time.sleep(0.15)
        except (BrokenPipeError, ConnectionResetError):
            pass
    stub.routes[("GET", "/api/workers/jobs/j1/input")] = trickle
    client = _client(tmp_path, stub.url)
    beats: list[float] = []
    with pytest.raises(ClientError, match="too long"):
        client.download_input(_job("/api/workers/jobs/j1/input", size=1024 * 1024),
                              tmp_path / "out.bin",
                              on_heartbeat=lambda: beats.append(time.monotonic()),
                              heartbeat_every=0.1, deadline_seconds=0.55)
    assert beats  # the lease was renewed while the bytes trickled


# ── MINOR 2 + 3: the runner is honest and can't be wedged ───────────────

class _FakeClient:
    def __init__(self, result_failures: int = 0):
        self.result_failures = result_failures
        self.result_posts = 0
        self.fail_posts: list[tuple[str, str]] = []

    def download_input(self, job, dest, **kwargs):
        Path(dest).write_bytes(b"song")
        return 4

    def job_heartbeat(self, job_id):
        pass

    def post_result(self, job_id, *, analysis, embedding_b64):
        self.result_posts += 1
        if self.result_posts <= self.result_failures:
            raise ClientError("the server is having a moment")

    def post_fail(self, job_id, error):
        self.fail_posts.append((job_id, error))


class _FakeGovernor:
    def can_start_heavy(self):
        return True, "idle"

    def should_yield(self):
        return False, ""


def _runner(client, monkeypatch):
    runner = Runner(client, _FakeGovernor(), {}, WorkerState())
    runner._sleep = lambda seconds: None  # the backoff is not the test
    monkeypatch.setattr("processync.runner.analysis_runner.analyze_file",
                        lambda path: ({"ok": True}, b"\x00\x01"))
    return runner


def _good_job():
    return {"job_id": "j9", "lease_seconds": 600,
            "input": {"url": "/api/workers/jobs/j9/input", "size_bytes": 4}}


def test_result_post_retries_then_completes(monkeypatch):
    client = _FakeClient(result_failures=2)
    runner = _runner(client, monkeypatch)
    runner.run_job(_good_job())
    assert client.result_posts == 3
    snap = runner.state.snapshot()
    assert snap["completed"] == 1 and snap["failed"] == 0
    assert client.fail_posts == []


def test_undeliverable_result_releases_the_job_at_once(monkeypatch):
    client = _FakeClient(result_failures=99)
    runner = _runner(client, monkeypatch)
    runner.run_job(_good_job())
    snap = runner.state.snapshot()
    assert snap["completed"] == 0 and snap["failed"] == 1
    assert client.fail_posts and "delivered" in client.fail_posts[0][1]


def test_malformed_job_doc_cannot_wedge_the_worker(monkeypatch):
    client = _FakeClient()
    runner = _runner(client, monkeypatch)
    runner.run_job({"job_id": "bad1"})   # no input doc at all
    snap = runner.state.snapshot()
    assert snap["mode"] == "idle" and snap["current_job"] is None
    assert snap["failed"] == 1
    assert client.fail_posts and client.fail_posts[0][0] == "bad1"


def test_job_doc_without_an_id_is_refused_quietly(monkeypatch):
    client = _FakeClient()
    runner = _runner(client, monkeypatch)
    runner.run_job({"input": {"url": "/x"}})
    assert runner.state.snapshot()["failed"] == 1
    assert client.fail_posts == []       # nothing to report against


# ── MINOR 4: a dead run's songs are swept at startup ────────────────────

def test_startup_sweep_removes_only_stale_worker_temps(tmp_path):
    stale = tmp_path / "processync-dead-run.flac"
    stale.write_bytes(b"a whole song")
    old = time.time() - 3600
    os.utime(stale, (old, old))
    fresh = tmp_path / "processync-starting-now.flac"
    fresh.write_bytes(b"not ours to take")
    foreign = tmp_path / "unrelated.txt"
    foreign.write_bytes(b"keep")
    os.utime(foreign, (old, old))
    assert sweep_stale_temps(tmp_path) == 1
    assert not stale.exists()
    assert fresh.exists() and foreign.exists()


def test_startup_sweep_removes_stale_thumbnails_directories(tmp_path):
    # a thumbnails job killed mid-run strands its whole temp directory
    # (mkdtemp, sheets inside); the sweep must take the stale directory
    # and leave a fresh one — a younger directory may belong to a
    # worker starting alongside us
    old = time.time() - 3600
    stale_dir = tmp_path / "processync-thumbs-deadrun"
    stale_dir.mkdir()
    (stale_dir / "0.jpg").write_bytes(b"a sheet")
    os.utime(stale_dir, (old, old))
    fresh_dir = tmp_path / "processync-thumbs-starting"
    fresh_dir.mkdir()
    (fresh_dir / "0.jpg").write_bytes(b"in flight")
    foreign_dir = tmp_path / "processync-not-thumbs"
    foreign_dir.mkdir()
    os.utime(foreign_dir, (old, old))
    assert sweep_stale_temps(tmp_path) == 1
    assert not stale_dir.exists()
    assert (fresh_dir / "0.jpg").exists()
    assert foreign_dir.exists()          # only the thumbs shape is ours to take


# ── MINOR 5: the pause file is written atomically ───────────────────────

def test_pause_writes_are_never_torn(tmp_path):
    # writers only ever set a pause; a reader must therefore always see
    # one. a torn read parses as "not paused" — the old bare write_text
    # produced those under concurrency; tmp+replace cannot.
    stop = threading.Event()
    torn: list[int] = []

    def writer():
        while not stop.is_set():
            config_mod.set_pause(tmp_path, hours=1)

    def reader():
        while not stop.is_set():
            if config_mod.read_pause(tmp_path) is None:
                torn.append(1)

    config_mod.set_pause(tmp_path, hours=1)
    threads = [threading.Thread(target=writer), threading.Thread(target=reader)]
    for t in threads:
        t.start()
    time.sleep(1.0)
    stop.set()
    for t in threads:
        t.join()
    assert torn == []
    assert config_mod.is_paused(tmp_path)
    assert not (tmp_path / "pause.tmp").exists()


# ── NIT: status is a look, not a first run ──────────────────────────────

def test_status_does_not_mint_an_identity(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    monkeypatch.setenv("PROCESSYNC_HOME", str(home))
    assert cli.main(["status"]) == 0
    assert "none yet" in capsys.readouterr().out
    assert not (home / "worker_key").exists()


def test_a_server_that_was_away_for_a_moment_is_asked_again_soon(monkeypatch):
    """it restarts for an update, or this machine just woke up: that's over in a moment"""
    from processync.client import ClientError
    from processync.runner import Runner
    runner = Runner(None, None, {})
    slept, rounds = [], iter([False] * 8 + [True, False, None])

    def once():
        ok = next(rounds)
        if ok is None:
            runner.stop()
        if not ok:
            raise ClientError("the server couldn't be reached: timed out")

    monkeypatch.setattr(runner, "run_once", once)
    monkeypatch.setattr(runner, "_sleep", slept.append)
    runner.run_forever()
    assert slept[:5] == [10, 20, 40, 80, 120] and slept[7] == 120
    assert slept[8] == 10       # it answered in between
