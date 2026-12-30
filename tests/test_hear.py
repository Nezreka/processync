"""the hear fingerprints: the same bytes SoulSync makes, several songs side by
side, each on its own, and films getting their turn all the same."""

import base64
import hashlib
import json
import shutil
import threading
import time
import wave

import numpy as np
import pytest

from processync import config as config_mod, hear_runner
from processync.client import ClientError
from processync.governor import MAX_SAMPLE_GAP_S, LocalGovernor
from processync.hear import extract, fpv1
from processync.procutil import CancelledError, ProcessTracker
from processync.runner import JOB_TYPES, Runner, WorkerState

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not on PATH")

# the same made-up song and the same digest as SoulSync's tests/test_hear_fpv1.py
SYNTHETIC_BLOB_SHA256 = "c00e60ceb6b71ba1de221154be814fb50f36f53a15ccdf096240be4797c84239"


def _synthetic_pcm() -> np.ndarray:
    rng = np.random.default_rng(7)
    sr = fpv1.SAMPLE_RATE
    chords = [
        [110.0, 165.0, 220.0, 277.0], [98.0, 147.0, 196.0, 247.0],
        [87.0, 131.0, 175.0, 220.0], [110.0, 165.0, 220.0, 262.0],
        [98.0, 147.0, 196.0, 294.0], [87.0, 131.0, 175.0, 262.0],
        [110.0, 165.0, 220.0, 330.0], [98.0, 147.0, 196.0, 247.0],
    ]

    def render(scale: float):
        pieces = []
        for chord in chords:
            ct = np.arange(sr // 2) / sr
            seg = np.zeros(len(ct))
            for f in chord:
                for harm, amp in ((1, 1.0), (2, 0.6), (3, 0.35), (4, 0.2)):
                    seg += amp * np.sin(2 * np.pi * f * scale * harm * ct + harm)
            pieces.append(seg * (0.4 + 0.6 * np.exp(-3 * ct)))
        return pieces

    tone = np.concatenate(render(1.0) + render(1.335))
    return (0.3 * tone + 0.01 * rng.standard_normal(len(tone))).astype(np.float32)


def test_the_bytes_are_soulsyncs():
    hashes, offsets = fpv1.extract_landmarks(_synthetic_pcm())
    assert hashlib.sha256(fpv1.encode_blob(hashes, offsets)).hexdigest() == SYNTHETIC_BLOB_SHA256


def test_a_minute_at_a_time_gives_the_same_bytes():
    loud = np.clip(np.tile(_synthetic_pcm(), 25) * 12000, -32768, 32767).astype(np.int16)
    noise = np.random.default_rng(5).integers(-900, 900, loud.size).astype(np.int16)
    raw = loud + noise
    got = extract.landmarks(raw)
    want = fpv1.extract_landmarks(raw.astype(np.float32) / 32768.0)
    assert len(got[0]) > 2000
    assert np.array_equal(got[0], want[0]) and np.array_equal(got[1], want[1])
    stop = threading.Event()
    stop.set()
    with pytest.raises(CancelledError):
        extract.landmarks(raw, stop)


def _song(path):
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(fpv1.SAMPLE_RATE)
        out.writeframes(np.clip(_synthetic_pcm() * 12000, -32768, 32767).astype("<i2").tobytes())
    return path


class _Free:
    def can_start_heavy(self):
        return True, "idle"

    def should_yield(self):
        return False, ""


class _Server:
    """the four calls a job needs, and what came back"""

    def __init__(self, song, jobs=(), broken=()):
        self.song, self.jobs, self.broken = song, list(jobs), set(broken)
        self.asked, self.results, self.fails = [], {}, {}
        self.posting = self.most_posting = 0
        self.lock = threading.Lock()

    def heartbeat(self, *, capabilities, busy):
        return {"enabled": True}

    def claim_jobs(self, types, max_jobs=1):
        self.asked.append((list(types), max_jobs))
        return self.jobs.pop(0) if self.jobs else []

    def download_input(self, job, dest, **_kw):
        if job["job_id"] in self.broken:
            dest.write_bytes(b"not a song")
        else:
            shutil.copy(self.song, dest)

    def job_heartbeat(self, job_id):
        pass

    def post_result_payload(self, job_id, payload):
        with self.lock:
            self.posting += 1
            self.most_posting = max(self.most_posting, self.posting)
        time.sleep(0.02)
        with self.lock:
            self.posting -= 1
        self.results[job_id] = payload

    def post_fail(self, job_id, error):
        self.fails[job_id] = error


def _job(job_id, kind="hear", **params):
    return {"job_id": job_id, "type": kind, "lease_seconds": 600,
            "item": {"file_id": 1, "track_id": 1}, "input": {"url": f"/api/workers/jobs/{job_id}/input"},
            "params": params or {"format_version": 1}}


def _runner(server, governor=None, **settings):
    runner = Runner(server, governor or _Free(), {**config_mod.DEFAULTS, **settings}, WorkerState())
    runner._fit = True
    runner._sleep = lambda _s: None
    return runner


@needs_ffmpeg
def test_several_songs_side_by_side_and_a_broken_one_is_alone(tmp_path):
    song = _song(tmp_path / "song.wav")
    server = _Server(song, [[_job(f"j{n}") for n in range(5)]], broken=["j2"])
    runner = _runner(server, hear_at_once=5)
    assert runner.run_once() is True
    assert server.asked[0][1] == 5
    assert set(server.results) == {"j0", "j1", "j3", "j4"} and set(server.fails) == {"j2"}
    assert "channel" not in server.fails["j2"]
    want = extract.landmarks(extract.decode(str(song), ProcessTracker()))
    for answer in server.results.values():
        assert answer["hear"]["format_version"] == 1
        assert base64.b64decode(answer["hear"]["blob"]) == fpv1.encode_blob(*want)
    assert server.most_posting == 1     # the server gets them one after the other
    seen = runner.state.snapshot()
    assert (seen["completed"], seen["failed"], seen["mode"], seen["current_job"]) == (4, 1, "idle", None)


@needs_ffmpeg
def test_a_yield_hands_every_song_back_and_never_half_a_one(tmp_path, monkeypatch):
    """ffmpeg that's ended leaves the start of a song behind, and the start of a
    song makes a fine looking fingerprint"""
    song = _song(tmp_path / "song.wav")
    server = _Server(song, [[_job("a"), _job("b"), _job("c")]])

    class Back(_Free):
        def should_yield(self):
            return True, "somebody is using the machine"

    real = extract.decode

    def slow(path, tracker, prefix=None, timeout=600):
        pcm = real(path, tracker, prefix, timeout)
        time.sleep(2.5)     # the wrapper looks every two seconds
        return pcm[: len(pcm) // 2]

    monkeypatch.setattr(extract, "decode", slow)
    _runner(server, Back(), hear_at_once=3).run_once()
    assert server.results == {}
    assert server.fails == {"a": "yielded", "b": "yielded", "c": "yielded"}


def test_a_kind_of_fingerprint_it_does_not_know_is_refused_before_any_work():
    with pytest.raises(hear_runner.HearError, match="needs an update"):
        hear_runner.run_hear(_job("x", format_version=2), "nowhere.flac")


def test_how_many_at_once(monkeypatch):
    for cores, said, want in ((12, 0, 6), (64, 0, 8), (1, 0, 1), (None, 0, 1), (4, 3, 3), (4, 99, 8)):
        monkeypatch.setattr(hear_runner.os, "cpu_count", lambda c=cores: c)
        assert hear_runner.at_once({"hear_at_once": said}) == want, (cores, said)


def test_every_kind_gets_its_share_of_the_time(monkeypatch):
    """in one fixed order a library's worth of songs kept every film waiting"""
    runner = _runner(_Server(None))
    takes = {"analysis": 4.0, "loudness": 10.0, "markers": 60.0, "thumbnails": 400.0, "hear": 4.0}
    spent = dict.fromkeys(takes, 0.0)
    for _ in range(3000):
        order = runner._order()
        kind = order[0]
        spent[kind] += takes[kind]
        runner._took(order, kind, takes[kind])
    assert max(spent.values()) - min(spent.values()) <= 400.0
    # nothing to do for a week isn't a week's head start
    for _ in range(500):
        order = [k for k in runner._order()]
        kind = next(k for k in order if k != "markers")
        runner._took(order, kind, takes[kind])
    turns = []
    for _ in range(12):
        order = runner._order()
        turns.append(order[0])
        runner._took(order, order[0], takes[order[0]])
    assert set(turns) - {"markers"}


def test_an_older_server_gives_one_job_and_a_newer_one_a_list(monkeypatch):
    from processync.client import ServerClient
    client = ServerClient.__new__(ServerClient)
    said = []

    def answer(method, path, obj=None, **_kw):
        said.append(json.loads(json.dumps(obj)))
        return next(answers)

    answers = iter([(200, _job("one", "analysis")), (200, {"jobs": [_job("a"), _job("b"), "junk"]}),
                    (204, None), (500, None)])
    monkeypatch.setattr(client, "request_json", answer, raising=False)
    assert [j["job_id"] for j in client.claim_jobs(JOB_TYPES, 6)] == ["one"]
    assert [j["job_id"] for j in client.claim_jobs(JOB_TYPES, 6)] == ["a", "b"]
    assert client.claim_jobs(JOB_TYPES) == []
    with pytest.raises(ClientError):
        client.claim_jobs(JOB_TYPES)
    assert said[0] == {"types": JOB_TYPES, "max_jobs": 6}


def test_a_long_film_does_not_cost_another_ten_minutes_of_watching(tmp_path):
    """where idle time can't be read (wayland), the cpu is watched quiet for ten
    minutes first. a job longer than the gap allows started that over"""
    clock = [0.0]
    gov = LocalGovernor(tmp_path, dict(config_mod.DEFAULTS), idle_fn=lambda: None, cpu_fn=lambda: 2.0,
                        battery_fn=lambda: False, clock_fn=lambda: clock[0])
    while not gov.can_start_heavy()[0]:
        clock[0] += 15
        assert clock[0] < 700
    for _ in range(300):        # ten minutes of one film
        clock[0] += 2
        assert gov.should_yield() == (False, "")
    assert gov.can_start_heavy()[0] is True
    clock[0] += MAX_SAMPLE_GAP_S * 2    # asleep is still not watching
    assert gov.can_start_heavy()[0] is False
