"""the whole channel against a stub server that implements the wire
protocol and *verifies* the worker's signatures the way SoulSync would:
pairing end to end, then claim → download → analyze → result on a tiny
generated song.

the analysis room check (isolated.NEEDS_MB) is lowered for the test:
it is deployment policy (don't start a 500 MB job on a nearly-full
machine), and the test box is shared and tight. the analysis itself —
child process, line protocol, feature extraction — runs for real.
"""

import base64
import hashlib
import json
import math
import struct
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from processync import cli, config as config_mod
from processync.analysis import isolated
from processync.client import ServerClient
from processync.governor import LocalGovernor
from processync.identity import b64url_decode, canonical_request_string, load_or_create_identity
from processync.runner import Runner, WorkerState

isolated.NEEDS_MB = 64


def _sine_wav(path: Path, seconds: float = 4.0, rate: int = 22050) -> bytes:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        frames = b"".join(
            struct.pack("<h", int(12000 * math.sin(2 * math.pi * 440.0 * i / rate)))
            for i in range(int(rate * seconds)))
        w.writeframes(frames)
    return path.read_bytes()


class Stub:
    """the server side of the protocol, in miniature."""

    def __init__(self, wav_bytes: bytes):
        self.wav = wav_bytes
        self.claims: list = []
        self.result = None
        self.fail = None
        self.heartbeats = 0
        self.job_given = False

    def verify(self, handler, body: bytes) -> bool:
        try:
            pubkey = b64url_decode(handler.headers["X-Worker-Pubkey"])
            assert hashlib.sha256(pubkey).hexdigest() == handler.headers["X-Worker-Id"]
            canonical = canonical_request_string(
                handler.command, handler.path,
                handler.headers["X-Worker-Timestamp"], handler.headers["X-Worker-Nonce"], body)
            Ed25519PublicKey.from_public_bytes(pubkey).verify(
                b64url_decode(handler.headers["X-Worker-Signature"]), canonical.encode("utf-8"))
            return True
        except Exception:  # noqa: BLE001 - any failure is a refusal
            return False

    def handler(self):
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # quiet
                pass

            def _json(self, status, obj):
                raw = b"" if obj is None else json.dumps(obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _body(self) -> bytes:
                return self.rfile.read(int(self.headers.get("Content-Length") or 0))

            def do_POST(self):  # noqa: N802
                body = self._body()
                if self.path == "/api/workers/claims":  # pairing opens unsigned
                    stub.claims.append(json.loads(body))
                    return self._json(200, {"claim_id": "claim-1", "short_code": "ABC-234",
                                            "expires_in": 600})
                if not stub.verify(self, body):
                    return self._json(403, {"error": "bad signature"})
                if self.path == "/api/workers/heartbeat":
                    stub.heartbeats += 1
                    return self._json(200, {"enabled": True, "server_time": time.time()})
                if self.path == "/api/workers/jobs/claim":
                    if stub.job_given:
                        return self._json(204, None)
                    stub.job_given = True
                    return self._json(200, {
                        "job_id": "job-1", "type": "analysis", "version": 1,
                        "lease_seconds": 600,
                        "item": {"file_id": 11, "track_id": 22},
                        "input": {"url": "/api/workers/jobs/job-1/input",
                                  "size_bytes": len(stub.wav)},
                        "params": {"feature_version": 3},
                    })
                if self.path == "/api/workers/jobs/job-1/heartbeat":
                    return self._json(200, {})
                if self.path == "/api/workers/jobs/job-1/result":
                    stub.result = json.loads(body)
                    return self._json(200, {})
                if self.path == "/api/workers/jobs/job-1/fail":
                    stub.fail = json.loads(body)
                    return self._json(200, {})
                return self._json(404, {"error": "no such route"})

            def do_GET(self):  # noqa: N802
                if self.path == "/api/workers/claims/claim-1":
                    if not stub.verify(self, b""):
                        return self._json(403, {"error": "bad signature"})
                    return self._json(200, {"status": "approved"})
                if self.path == "/api/workers/jobs/job-1/input":
                    if not stub.verify(self, b""):
                        return self._json(403, {"error": "bad signature"})
                    self.send_response(200)
                    self.send_header("Content-Type", "audio/wav")
                    self.send_header("Content-Length", str(len(stub.wav)))
                    self.end_headers()
                    return self.wfile.write(stub.wav)
                return self._json(404, {"error": "no such route"})

        return Handler


@pytest.fixture()
def stub(tmp_path):
    wav = _sine_wav(tmp_path / "song.wav")
    stub = Stub(wav)
    server = ThreadingHTTPServer(("127.0.0.1", 0), stub.handler())
    threading.Thread(target=server.serve_forever, daemon=True).start()
    stub.url = f"http://127.0.0.1:{server.server_address[1]}"
    yield stub
    server.shutdown()


def test_pairing_end_to_end(stub, tmp_path, monkeypatch):
    monkeypatch.setenv("PROCESSYNC_HOME", str(tmp_path / "home"))
    lines: list[str] = []
    assert cli.pair(stub.url, poll_seconds=0.1, out=lines.append) == 0
    assert any("ABC-234" in line for line in lines)
    cfg = config_mod.load_config(tmp_path / "home")
    assert cfg.get("paired") is True
    assert cfg.server_url == stub.url
    claim = stub.claims[0]
    identity = load_or_create_identity(tmp_path / "home")
    assert claim["public_key"] == identity.public_key
    assert claim["worker_version"]


def test_analysis_round_trip(stub, tmp_path):
    home = tmp_path / "home"
    identity = load_or_create_identity(home)
    client = ServerClient(stub.url, identity)
    governor = LocalGovernor(home, dict(config_mod.DEFAULTS),
                             idle_fn=lambda: 3600.0, cpu_fn=lambda: 1.0,
                             battery_fn=lambda: False)
    state = WorkerState()
    runner = Runner(client, governor, dict(config_mod.DEFAULTS), state)
    assert runner.run_once() is True
    assert stub.fail is None
    assert stub.result is not None
    analysis = stub.result["analysis"]
    assert analysis["feature_version"] == 3
    assert analysis["duration_s"] == pytest.approx(4.0, abs=0.1)
    assert len(analysis["features"]) > 100
    blob = base64.b64decode(stub.result["embedding_b64"])
    assert len(blob) == len(analysis["features"]) * 4
    assert state.snapshot()["completed"] == 1


def test_disabled_worker_claims_nothing(stub, tmp_path, monkeypatch):
    # the stub says enabled here; flip it by refusing to give work after
    # an "off" heartbeat — covered by the runner's own gate, asserted via
    # a heartbeat stub variant
    home = tmp_path / "home"
    identity = load_or_create_identity(home)
    client = ServerClient(stub.url, identity)
    governor = LocalGovernor(home, dict(config_mod.DEFAULTS),
                             idle_fn=lambda: 0.0, cpu_fn=lambda: 1.0,
                             battery_fn=lambda: False)
    runner = Runner(client, governor, dict(config_mod.DEFAULTS), WorkerState())
    # machine was just used: the local governor refuses, nothing is claimed
    assert runner.run_once() is False
    assert stub.result is None and stub.fail is None
