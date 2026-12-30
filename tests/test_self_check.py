"""the made-up song before the first real one: a machine that can't do
the work never takes a song (a newer librosa failed every one of them)."""

import tomllib
from pathlib import Path

from processync import analysis_runner
from processync.runner import CHECK_AGAIN_S, Runner, WorkerState


class _Client:
    def __init__(self):
        self.claims = 0

    def heartbeat(self, *, capabilities, busy):
        return {"enabled": True}

    def claim_jobs(self, types, max_jobs=1):
        self.claims += 1
        return []


class _Free:
    def can_start_heavy(self):
        return True, "idle"


def _runner(monkeypatch, check):
    runner = Runner(_Client(), _Free(), {}, WorkerState())
    runner._sleep = lambda seconds: None
    monkeypatch.setattr("processync.runner.analysis_runner.self_check", check)
    return runner


def test_this_install_can_do_the_work():
    analysis_runner.self_check()


def test_a_broken_machine_takes_no_song_and_says_why(monkeypatch):
    tried = []

    def broken():
        tried.append(1)
        raise analysis_runner.AnalysisError("_cabs2() takes 1 positional argument but 2 were given")

    runner = _runner(monkeypatch, broken)
    clock = [1000.0]
    monkeypatch.setattr("processync.runner.time.monotonic", lambda: clock[0])
    for _ in range(3):
        assert runner.run_once() is False
    seen = runner.state.snapshot()
    assert (seen["mode"], runner.client.claims, len(tried)) == ("broken", 0, 1)
    assert "_cabs2" in seen["detail"]

    # put right meanwhile: it tries itself again and goes on
    clock[0] += CHECK_AGAIN_S + 1
    monkeypatch.setattr("processync.runner.analysis_runner.self_check", lambda: None)
    runner.run_once()
    assert runner.client.claims == 1


def test_a_good_machine_is_tested_once(monkeypatch):
    tried = []
    runner = _runner(monkeypatch, lambda: tried.append(1))
    for _ in range(3):
        runner.run_once()
    assert (len(tried), runner.client.claims) == (1, 3)


def test_librosa_is_one_exact_version():
    known = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    assert [d for d in known["project"]["dependencies"] if d.startswith("librosa")] == ["librosa==0.11.0"]


def test_the_made_up_song_is_not_left_behind(tmp_path, monkeypatch):
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    analysis_runner.self_check()
    assert len(list(tmp_path.glob("processync-*"))) == 0
