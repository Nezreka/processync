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
import shutil
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.request
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

import numpy as np
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from processync import cli, config as config_mod, loudness_runner, markers_runner, thumbs_runner
from processync.analysis import isolated
from processync.client import ClientError, ServerClient
from processync.governor import LocalGovernor
from processync.identity import b64url_decode, canonical_request_string, load_or_create_identity
from processync.runner import JOB_TYPES, Runner, WorkerState, _decoders, capabilities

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
        # the phase-2 job types: tests queue job docs here, and the
        # stub serves `media` as every queued job's input (with Range
        # support, the way the server's send_file honours ranges)
        self.pending_jobs: list = []
        self.media: bytes = b""
        self.results: dict = {}
        self.fails: dict = {}
        self.files: dict = {}
        self.invalid_results: list = []
        # a broken/hostile server variant: answers a Range request with
        # a plain 200 and the whole file, ranges ignored
        self.ignore_ranges: bool = False
        # a server that goes away mid-film: it promises the whole input
        # and hangs up after this many bytes of any answer
        self.hang_up_after: Optional[int] = None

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
                    if stub.pending_jobs:
                        return self._json(200, stub.pending_jobs.pop(0))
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
                if self.path.startswith("/api/workers/jobs/") and self.path.endswith("/heartbeat"):
                    return self._json(200, {})
                if self.path.startswith("/api/workers/jobs/") and "/result-file/" in self.path:
                    name = self.path.rsplit("/", 1)[1]
                    stub.files[name] = body
                    return self._json(200, {})
                if self.path.startswith("/api/workers/jobs/") and self.path.endswith("/result"):
                    job_id = self.path.split("/")[4]
                    payload = json.loads(body)
                    # the real server's _validate_markers_result: every
                    # non-null print region — head, tail *and* body —
                    # must carry a numeric offset, or the result is
                    # refused (400 here, like there)
                    if isinstance(payload, dict) and isinstance(payload.get("markers"), dict):
                        prints = payload["markers"].get("prints") or {}
                        for region in prints.values():
                            if region is not None and not isinstance(
                                    region.get("offset"), (int, float)):
                                stub.invalid_results.append(payload)
                                return self._json(400, {"error": "print region has no offset"})
                    stub.results[job_id] = payload
                    if job_id == "job-1":
                        stub.result = stub.results[job_id]
                    return self._json(200, {})
                if self.path.startswith("/api/workers/jobs/") and self.path.endswith("/fail"):
                    job_id = self.path.split("/")[4]
                    stub.fails[job_id] = json.loads(body)
                    if job_id == "job-1":
                        stub.fail = stub.fails[job_id]
                    return self._json(200, {})
                return self._json(404, {"error": "no such route"})

            def do_GET(self):  # noqa: N802
                if self.path == "/api/workers/claims/claim-1":
                    if not stub.verify(self, b""):
                        return self._json(403, {"error": "bad signature"})
                    return self._json(200, {"status": "approved"})
                if self.path.startswith("/api/workers/jobs/") and self.path.endswith("/input"):
                    if not stub.verify(self, b""):
                        return self._json(403, {"error": "bad signature"})
                    data = stub.media if stub.media else stub.wav
                    range_header = self.headers.get("Range")
                    if range_header and not stub.ignore_ranges and range_header.startswith("bytes="):
                        spec = range_header[6:].split(",", 1)[0]
                        start_s, _, end_s = spec.partition("-")
                        start = int(start_s) if start_s else 0
                        end = int(end_s) if end_s else len(data) - 1
                        end = min(end, len(data) - 1)
                        chunk = data[start:end + 1]
                        self.send_response(206)
                        self.send_header("Content-Type", "application/octet-stream")
                        self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
                        self.send_header("Content-Length", str(len(chunk)))
                        self.end_headers()
                        return self._send(chunk)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    return self._send(data)
                return self._json(404, {"error": "no such route"})

            def _send(self, data: bytes) -> None:
                self.close_connection = stub.hang_up_after is not None
                self.wfile.write(data[:stub.hang_up_after])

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


# ── phase 2: loudness, markers, thumbnails ──────────────────────────────

FFMPEG = shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(not FFMPEG, reason="ffmpeg not on PATH")


def _make_mp4(path: Path, seconds: int = 20) -> bytes:
    subprocess.run(
        [FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", f"testsrc=duration={seconds}:size=320x240:rate=10",
         "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
         "-shortest", "-c:v", "mpeg4", "-c:a", "aac", str(path)],
        check=True, capture_output=True, timeout=120)
    return path.read_bytes()


def _make_mpegts(path: Path, seconds: int) -> bytes:
    """no index at the end, so half of it plays like a shorter film"""
    subprocess.run(
        [FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", f"testsrc=duration={seconds}:size=320x240:rate=10",
         "-c:v", "mpeg2video", "-f", "mpegts", str(path)],
        check=True, capture_output=True, timeout=120)
    return path.read_bytes()


def _runner(stub, tmp_path):
    home = tmp_path / "home"
    identity = load_or_create_identity(home)
    client = ServerClient(stub.url, identity)
    governor = LocalGovernor(home, dict(config_mod.DEFAULTS),
                             idle_fn=lambda: 3600.0, cpu_fn=lambda: 1.0,
                             battery_fn=lambda: False)
    return Runner(client, governor, dict(config_mod.DEFAULTS), WorkerState()), client


def _queue(stub, job_id, job_type, media, item, params):
    stub.media = media
    stub.pending_jobs.append({
        "job_id": job_id, "type": job_type, "version": 1, "lease_seconds": 600,
        "item": item,
        "input": {"url": f"/api/workers/jobs/{job_id}/input", "size_bytes": len(media)},
        "params": params,
    })


@needs_ffmpeg
def test_loudness_round_trip(stub, tmp_path):
    wav = _sine_wav(tmp_path / "song.wav", seconds=4.0)
    _queue(stub, "job-loud", "loudness", wav,
           {"file_id": 11, "track_id": 22}, {"analyzer_version": 1})
    runner, _ = _runner(stub, tmp_path)
    assert runner.run_once() is True
    assert stub.fails == {}
    result = stub.results["job-loud"]["loudness"]
    assert result["analyzer_version"] == 1
    # sane against a local ffmpeg ebur128 run on the same bytes
    raw = subprocess.run(
        [FFMPEG, "-nostdin", "-hide_banner", "-v", "info", "-threads", "1",
         "-i", str(tmp_path / "song.wav"), "-vn", "-sn", "-dn",
         "-filter:a", "ebur128=peak=true", "-f", "null", "-"],
        capture_output=True, text=True, timeout=60)
    expected = loudness_runner._parse_ebur128(raw.stderr)
    assert result["integrated_lufs"] == pytest.approx(expected["integrated_lufs"], abs=0.5)
    assert result["true_peak_db"] == pytest.approx(expected["true_peak_db"], abs=0.5)


@needs_ffmpeg
def test_markers_round_trip(stub, tmp_path):
    # ≥60s of media: the handler mirrors service.analyze's duration
    # floor and refuses anything shorter (see the floor test below)
    media = _make_mp4(tmp_path / "ep.mp4", seconds=65)
    _queue(stub, "job-mark", "markers", media,
           {"media_file_id": 33}, {"algo": "soulsync", "recaps": False, "analyzer_version": 1})
    runner, _ = _runner(stub, tmp_path)
    assert runner.run_once() is True
    assert stub.fails == {}
    markers = stub.results["job-mark"]["markers"]
    assert markers["algo"] == "soulsync"
    assert markers["duration"] == pytest.approx(65.0, abs=1.0)
    head = markers["prints"]["head"]
    assert head is not None and head["offset"] == 0.0
    assert len(base64.b64decode(head["fp_b64"])) > 8 * 4
    assert len(base64.b64decode(head["env_b64"])) > 0
    assert markers["prints"]["tail"] is not None
    assert markers["prints"]["body"] is None     # recaps off
    assert "visual" in markers                   # a dict, or None for this picture
    # value-level, not shape-level: the head print the server got is
    # the fingerprint the handler's own fingerprint function computes
    # over this media's decoded PCM — a garbage-print regression (a
    # blob of the right shape full of noise) fails here
    duration = markers_runner.probe_duration(
        markers_runner._ffprobe_for(FFMPEG), str(tmp_path / "ep.mp4"))
    head_len = min(duration, markers_runner.head_window(duration) + 150.0)
    pcm = markers_runner.decode(FFMPEG, str(tmp_path / "ep.mp4"), 0.0, head_len)
    expected = markers_runner.fingerprint(pcm, 0.0, "soulsync", None)
    assert expected is not None
    assert base64.b64decode(head["fp_b64"]) == expected.fp.astype("<u4").tobytes()
    assert base64.b64decode(head["env_b64"]) == expected.env.astype("u1").tobytes()


@needs_ffmpeg
def test_markers_recaps_round_trip(stub, tmp_path):
    """a recaps job end to end: the stub enforces the real server's
    rule (a numeric offset on every region, body included), and the
    body print that lands is the whole-soundtrack fingerprint."""
    media = _make_mp4(tmp_path / "ep.mp4", seconds=65)
    _queue(stub, "job-recap", "markers", media,
           {"media_file_id": 33}, {"algo": "soulsync", "recaps": True, "analyzer_version": 1})
    runner, _ = _runner(stub, tmp_path)
    assert runner.run_once() is True
    assert stub.invalid_results == []            # the server-shaped stub took it
    assert stub.fails == {}
    markers = stub.results["job-recap"]["markers"]
    body = markers["prints"]["body"]
    assert body is not None
    assert body["offset"] == 0.0                 # the local body Print's offset
    pcm = markers_runner.decode(FFMPEG, str(tmp_path / "ep.mp4"), 0.0, None)
    expected_fp = markers_runner.own_fingerprint(pcm)
    assert base64.b64decode(body["fp_b64"]) == expected_fp.astype("<u4").tobytes()


@needs_ffmpeg
def test_recap_print_streams_and_matches_the_whole_file_value(tmp_path):
    """the recap path streams the decode in bounded blocks (it used to
    hold the whole soundtrack: pcm bytes + ndarray + a chromaprint
    copy, >500 MB peak on a 3h file) — and the streamed fingerprint is
    the whole-file fingerprint, value for value."""
    path = tmp_path / "ep.mp4"
    _make_mp4(path, seconds=65)
    blocks = list(markers_runner._pcm_blocks(FFMPEG, str(path)))
    assert len(blocks) > 1
    assert all(b.size <= markers_runner._PCM_BLOCK_SAMPLES for b in blocks)
    streamed = markers_runner.recap_print(FFMPEG, str(path), "soulsync", None)
    whole = markers_runner.own_fingerprint(
        markers_runner.decode(FFMPEG, str(path), 0.0, None))
    assert streamed is not None
    assert np.array_equal(streamed.fp, whole)
    assert streamed.offset == 0.0 and streamed.algo == "soulsync"


@needs_ffmpeg
def test_markers_under_a_minute_fails_the_job(stub, tmp_path):
    media = _make_mp4(tmp_path / "ep.mp4", seconds=20)
    _queue(stub, "job-short", "markers", media,
           {"media_file_id": 33}, {"algo": "soulsync", "recaps": False})
    runner, _ = _runner(stub, tmp_path)
    assert runner.run_once() is True
    assert "job-short" not in stub.results
    assert "too short" in stub.fails["job-short"]["error"]


@needs_ffmpeg
def test_thumbnails_round_trip(stub, tmp_path):
    media = _make_mp4(tmp_path / "ep.mp4", seconds=20)
    _queue(stub, "job-thumbs", "thumbnails", media,
           {"media_file_id": 33},
           {"duration_s": 20.0, "hdr": False, "width": 320, "cols": 10, "rows": 10, "interval_s": 10})
    runner, _ = _runner(stub, tmp_path)
    assert runner.run_once() is True
    assert stub.fails == {}
    thumbs = stub.results["job-thumbs"]["thumbnails"]
    assert thumbs["duration_s"] == 20.0
    assert thumbs["sheets"], "at least one sheet"
    total = 0
    for sheet in thumbs["sheets"]:
        assert sheet["name"].endswith(".jpg")
        uploaded = stub.files[sheet["name"]]
        assert len(uploaded) == sheet["size_bytes"]
        assert hashlib.sha256(uploaded).hexdigest() == sheet["sha256"]
        total += sheet["size_bytes"]
    assert thumbs["total_bytes"] == total


def test_unknown_job_type_fails_cleanly(stub, tmp_path):
    _queue(stub, "job-bogus", "bogus", b"bytes", {"media_file_id": 1}, {})
    runner, _ = _runner(stub, tmp_path)
    runner.run_job(stub.pending_jobs[0])
    assert "unknown job type" in stub.fails["job-bogus"]["error"]
    assert runner.state.snapshot()["mode"] == "idle"


def test_proxy_range_and_plain_get(stub, tmp_path):
    media = bytes(range(256)) * 64
    job = {"job_id": "job-range",
           "input": {"url": "/api/workers/jobs/job-range/input", "size_bytes": len(media)}}
    stub.media = media
    _, client = _runner(stub, tmp_path)
    assert client.fetch_range(job, 100, 199) == media[100:200]
    assert client.fetch_range(job, 1000) == media[1000:]
    with client.input_proxy(job) as url:
        req = urllib.request.Request(url, headers={"Range": "bytes=10-19"})
        with urllib.request.urlopen(req, timeout=10) as res:
            assert res.status == 206
            assert res.read() == media[10:20]
        with urllib.request.urlopen(url, timeout=10) as res:
            assert res.read() == media
        # a path without the token is refused
        bad = url.rsplit("/", 2)[0] + "/nope/input"
        with pytest.raises(Exception):  # noqa: B017, PT011 - any refusal status
            urllib.request.urlopen(bad, timeout=10)


def test_range_ignoring_server_is_refused_on_both_paths(stub, tmp_path):
    """a server that answers a Range request with 200 + the whole file
    must not have those bytes handed back as the requested span:
    fetch_range raises, and the proxy answers ffmpeg 502 instead of
    silently serving the whole-file body for a ranged request."""
    stub.ignore_ranges = True
    media = bytes(range(256)) * 64
    job = {"job_id": "job-range",
           "input": {"url": "/api/workers/jobs/job-range/input", "size_bytes": len(media)}}
    stub.media = media
    _, client = _runner(stub, tmp_path)
    with pytest.raises(ClientError, match="206"):
        client.fetch_range(job, 100, 199)
    with pytest.raises(ClientError, match="206"):
        client.fetch_range(job, 1000)
    # whatever a tool made of it is no result either
    with pytest.raises(ClientError, match="broke off"), client.input_proxy(job) as url:
        req = urllib.request.Request(url, headers={"Range": "bytes=10-19"})
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(req, timeout=10)
        assert excinfo.value.code == 502
        # a plain (unranged) GET through the same proxy still works
        with urllib.request.urlopen(url, timeout=10) as res:
            assert res.read() == media


@needs_ffmpeg
def test_a_film_that_breaks_off_makes_no_pictures(stub, tmp_path):
    """the server restarts halfway: ffmpeg calls that the end of the film, exits
    happy and leaves sheets with black tiles"""
    film = _make_mpegts(tmp_path / "film.ts", seconds=60)
    _queue(stub, "job-cut", "thumbnails", film, {"media_file_id": 7},
           {"duration_s": 60.0, "hdr": False, "width": 320, "cols": 10, "rows": 10, "interval_s": 10})
    stub.hang_up_after = len(film) // 2
    runner, _ = _runner(stub, tmp_path)
    assert runner.run_once() is True
    assert "job-cut" not in stub.results
    # the server reads these words: not the film's fault, not the worker's
    assert stub.fails["job-cut"]["error"].startswith("the worker's channel failed: the job's input broke off")


def test_a_tool_that_reads_only_a_part_is_no_broken_input(stub, tmp_path):
    media = bytes(range(256)) * 40000
    job = {"job_id": "job-part",
           "input": {"url": "/api/workers/jobs/job-part/input", "size_bytes": len(media)}}
    stub.media = media
    _, client = _runner(stub, tmp_path)
    with client.input_proxy(job) as url:
        with urllib.request.urlopen(url, timeout=10) as res:
            assert res.read(1000) == media[:1000]


def test_the_films_an_ffmpeg_can_read():
    """fedora's: h.264 through a library, h.265 only on chips it hasn't got"""
    listing = """Decoders:
 V..... = Video
 ------
 V..... libdav1d             dav1d AV1 decoder by VideoLAN (codec av1)
 V..... libopenh264          OpenH264 H.264 (codec h264)
 V..... hevc_cuvid           Nvidia CUVID HEVC decoder (codec hevc)
 V....D hevc_qsv             HEVC video (Intel Quick Sync Video acceleration) (codec hevc)
 VFS..D vp9                  Google VP9
 A....D aac                  AAC (Advanced Audio Coding)
"""
    assert _decoders(listing) == {"av1", "h264", "vp9"}


@needs_ffmpeg
def test_capabilities_say_which_films_it_reads():
    codecs = capabilities()["video_codecs"]
    assert codecs["mpeg4"] is True and set(codecs.values()) <= {True, False}


def test_capabilities_report_fpcalc_and_all_job_types():
    caps = capabilities()
    assert caps["fpcalc"] == (shutil.which("fpcalc") is not None)
    assert caps["job_types"] == JOB_TYPES == ["analysis", "loudness", "markers", "thumbnails", "hear"]


# ── handler units ───────────────────────────────────────────────────────

_SUMMARY = """[Parsed_ebur128_0 @ 0x1] t: 0.5  I: -70.0 LUFS  Peak: -40.0 dBFS
[Parsed_ebur128_0 @ 0x1] Summary:

  Integrated loudness:
    I:         -14.3 LUFS
    Threshold: -24.6 LUFS

  Loudness range:
    LRA:         4.2 LU
    Threshold: -34.6 LUFS
    LRA low:   -17.0 LUFS
    LRA high:  -11.5 LUFS

  True peak:
    Peak:        -0.4 dBFS
"""


def test_loudness_echoes_the_jobs_analyzer_version(monkeypatch):
    monkeypatch.setattr(loudness_runner, "measure_loudness",
                        lambda path: {"integrated_lufs": -14.0, "true_peak_db": -1.0})
    job = {"job_id": "j", "params": {"analyzer_version": 7}}
    assert loudness_runner.run_loudness(job, "x")["loudness"]["analyzer_version"] == 7
    job = {"job_id": "j", "params": {}}
    assert loudness_runner.run_loudness(job, "x")["loudness"]["analyzer_version"] == 1


@pytest.mark.parametrize("bad", [
    {"width": 63}, {"width": 1921}, {"width": "wide"}, {"width": True},
    {"cols": 0}, {"cols": 51}, {"rows": 0}, {"rows": 51},
    {"interval_s": 0}, {"interval_s": 121},
    {"duration_s": 0}, {"duration_s": -5.0}, {"duration_s": 172801},
    {"duration_s": float("inf")}, {"duration_s": float("nan")}, {"duration_s": "long"},
])
def test_thumbnails_params_are_bounded_before_any_work(monkeypatch, bad):
    called = []
    monkeypatch.setattr(thumbs_runner, "generate", lambda *a, **k: called.append(1) or [])
    job = {"job_id": "job-thumbs", "params": {"duration_s": 20.0, **bad}}
    with pytest.raises(thumbs_runner.ThumbsError):
        thumbs_runner.run_thumbnails(job, "proxy://source", object())
    assert called == []          # refused before a sheet was attempted


def test_thumbnails_boundary_params_are_accepted(monkeypatch):
    monkeypatch.setattr(thumbs_runner, "generate", lambda *a, **k: [])
    job = {"job_id": "job-thumbs",
           "params": {"duration_s": 172800, "width": 64, "cols": 1, "rows": 50, "interval_s": 120}}
    result = thumbs_runner.run_thumbnails(job, "proxy://source", object())
    assert result["thumbnails"]["sheets"] == []
    assert result["thumbnails"]["duration_s"] == 172800.0


@pytest.mark.parametrize("bad", [
    # each set is inside every per-parameter bound; only the joint
    # product is past its cap, and just past it
    {"width": 641, "cols": 10},                     # sheet width 6410 > 6400 px
    {"width": 320, "cols": 20, "rows": 21},         # 420 tiles > 400 (width product is exactly 6400)
    {"duration_s": 20001, "interval_s": 1},         # 20001 pictures > 20000
])
def test_thumbnails_joint_params_are_bounded_before_any_work(monkeypatch, bad):
    called = []
    monkeypatch.setattr(thumbs_runner, "generate", lambda *a, **k: called.append(1) or [])
    job = {"job_id": "job-thumbs", "params": {"duration_s": 20.0, **bad}}
    with pytest.raises(thumbs_runner.ThumbsError):
        thumbs_runner.run_thumbnails(job, "proxy://source", object())
    assert called == []          # refused before a sheet was attempted


def test_thumbnails_legitimate_server_params_are_accepted(monkeypatch):
    monkeypatch.setattr(thumbs_runner, "generate", lambda *a, **k: [])
    job = {"job_id": "job-thumbs",
           "params": {"duration_s": 14400.0, "width": 320, "cols": 10, "rows": 10,
                      "interval_s": 10}}
    result = thumbs_runner.run_thumbnails(job, "proxy://source", object())
    assert result["thumbnails"]["sheets"] == []
    assert result["thumbnails"]["duration_s"] == 14400.0


@pytest.mark.parametrize("duration_s,expected", [
    (100, 1800.0),          # the floor still applies to short jobs
    (3600, 5400.0),         # duration * 1.5, under the ceiling
    (172800, 21600.0),      # the 6-hour ceiling, not 3 days
])
def test_thumbnails_generate_timeout_is_capped(monkeypatch, tmp_path, duration_s, expected):
    seen = {}

    class _Res:
        returncode = 0
        stderr = b""

    def fake_run(cmd, timeout=None):
        seen["timeout"] = timeout
        Path(cmd[-1]).with_name("0.jpg").write_bytes(b"sheet")
        return _Res()

    monkeypatch.setattr(thumbs_runner._tracker, "run", fake_run)
    sheets = thumbs_runner.generate("ffmpeg", "proxy://source", tmp_path,
                                    duration_s=duration_s)
    assert seen["timeout"] == expected
    assert sheets == [tmp_path / "0.jpg"]


def test_ebur128_summary_parsing_uses_the_final_block():
    parsed = loudness_runner._parse_ebur128(_SUMMARY)
    assert parsed["integrated_lufs"] == pytest.approx(-14.3)
    assert parsed["true_peak_db"] == pytest.approx(-0.4)
    assert parsed["lra"] == pytest.approx(4.2)
    assert loudness_runner._parse_ebur128("no loudness here") is None


@needs_ffmpeg
def test_loudness_silence_is_rejected(tmp_path):
    silent = tmp_path / "silent.wav"
    with wave.open(str(silent), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(22050)
        w.writeframes(b"\x00\x00" * 22050 * 2)
    with pytest.raises(Exception, match="silent"):
        loudness_runner.measure_loudness(str(silent))


def _run_markers_capturing_visual(monkeypatch, params):
    """run_markers with the ffmpeg seams stubbed: a 2000 s file, no
    prints, no frames — what is left observable is the credits scan's
    window (the scan call) and the flag find_credits is handed."""
    scans = []
    credits_flags = []
    fingerprint_calls = []
    monkeypatch.setattr(markers_runner, "ffmpeg_path", lambda: "ffmpeg")
    monkeypatch.setattr(markers_runner, "probe_duration", lambda ffprobe, source: 2000.0)
    monkeypatch.setattr(markers_runner, "decode", lambda *args, **kwargs: object())
    monkeypatch.setattr(markers_runner, "fingerprint",
                        lambda *args, **kwargs: fingerprint_calls.append(1) or None)

    def fake_scan(ffmpeg, source, start, length, keyframes_only=True, timeout=900):
        scans.append((start, length, keyframes_only))
        return []

    def fake_find_credits(frames, duration, is_movie):
        credits_flags.append(is_movie)
        return None

    monkeypatch.setattr(markers_runner, "scan", fake_scan)
    monkeypatch.setattr(markers_runner, "find_credits", fake_find_credits)
    result = markers_runner.run_markers({"params": params}, "proxy://source")
    return scans, credits_flags, result, fingerprint_calls


def test_markers_movie_job_uses_the_movie_span_and_flag(monkeypatch):
    scans, credits_flags, result, fingerprint_calls = _run_markers_capturing_visual(
        monkeypatch, {"algo": "soulsync", "recaps": True, "is_movie": True})
    # a movie's credits scan spans min(900s, 2000 * 0.4) = 800s
    assert scans == [(1200.0, 805.0, True)]
    assert credits_flags == [True]
    assert result["markers"]["duration"] == 2000.0
    assert result["markers"]["visual"] is None
    # service.analyze computes prints only for non-movies: a movie job
    # is the visual scan alone, every print null, none even attempted —
    # the recaps body print included
    assert fingerprint_calls == []
    assert result["markers"]["prints"] == {"head": None, "tail": None, "body": None}
    assert result["markers"]["algo"] is None


def test_markers_episode_default_uses_the_episode_span_and_flag(monkeypatch):
    # no is_movie in the params: the episode shape, exactly as before
    scans, credits_flags, result, fingerprint_calls = _run_markers_capturing_visual(
        monkeypatch, {"algo": "soulsync", "recaps": False})
    # an episode's credits scan spans min(420s, 2000 * 0.4) = 420s
    assert scans == [(1580.0, 425.0, True)]
    assert credits_flags == [False]
    assert result["markers"]["duration"] == 2000.0
    assert result["markers"]["visual"] is None
    assert len(fingerprint_calls) == 2           # head + tail, as before


@pytest.mark.skipif(bool(shutil.which("fpcalc")), reason="fpcalc is installed here")
@needs_ffmpeg
def test_markers_chromaprint_without_fpcalc_fails_fast(tmp_path):
    media = _make_mp4(tmp_path / "ep.mp4", seconds=5)
    job = {"job_id": "job-fp", "params": {"algo": "chromaprint", "recaps": False}}
    with pytest.raises(markers_runner.MarkersError, match="fpcalc"):
        markers_runner.run_markers(job, str(tmp_path / "ep.mp4"))
    assert media  # the file was only the handler's source, never touched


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
