"""no automatic sleep while there's work, and only then (processync/awake.py)"""

import subprocess
import sys
import time

import pytest

from processync import awake
from processync.awake import KeepAwake, linux_command
from processync.client import ClientError
from processync.runner import NOTHING_FOR_S, Runner


def _which(name):
    return f"/usr/bin/{name}"


def test_each_desktop_is_asked_its_own_way():
    assert linux_command("KDE", _which)[:3] == ["/usr/bin/kde-inhibit", "--power", "sh"]
    gnome = linux_command("ubuntu:GNOME", _which)
    assert gnome[0] == "/usr/bin/gnome-session-inhibit" and gnome[gnome.index("--inhibit") + 1] == "suspend"
    # not there, or a desktop nobody asked like that: said, not guessed
    assert linux_command("KDE", lambda name: None) is None
    assert linux_command("sway", _which) is None and linux_command("", _which) is None


class _Awake:
    def __init__(self):
        self.held = False

    def hold(self):
        self.held = True

    def let_go(self):
        self.held = False


class _Server:
    def __init__(self):
        self.enabled, self.jobs, self.away = True, [], False

    def heartbeat(self, **_):
        if self.away:
            raise ClientError("the server couldn't be reached")
        return {"enabled": self.enabled}

    def claim_jobs(self, types, max_jobs=1):
        return self.jobs


class _Governor:
    answer = (True, "idle")

    def can_start_heavy(self):
        return self.answer


@pytest.fixture
def worker(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr("processync.runner.time.monotonic", lambda: clock[0])
    monkeypatch.setattr("processync.runner.analysis_runner.self_check", lambda: None)
    runner = Runner(_Server(), _Governor(), {}, awake=_Awake())
    runner._sleep = lambda seconds: None
    runner.run_jobs = lambda jobs: None
    runner.clock = clock
    return runner


def test_it_stays_up_for_work_and_a_while_after(worker):
    worker.client.jobs = [{"type": "analysis"}]
    worker.run_once()
    assert worker.awake.held
    worker.client.jobs = []
    worker.run_once()
    worker.clock[0] += NOTHING_FOR_S - 1
    worker.run_once()
    assert worker.awake.held        # nothing for a moment isn't nothing
    worker.clock[0] += 2
    worker.run_once()
    assert not worker.awake.held
    worker.client.jobs = [{"type": "analysis"}]
    worker.run_once()
    assert worker.awake.held


def test_it_doesnt_fall_asleep_while_waiting_for_the_quiet(worker):
    """the machine sleeps after a quarter of an hour, and ten minutes of that are ours"""
    worker.governor.answer = (False, "the machine was used 5s ago")
    worker.run_once()
    worker.clock[0] += 3 * NOTHING_FOR_S
    worker.run_once()
    assert worker.awake.held
    # with nothing to do before, that's no reason
    worker.governor.answer = (True, "idle")
    worker.run_once()
    worker.governor.answer = (False, "the machine was used 5s ago")
    worker.clock[0] += NOTHING_FOR_S + 1
    worker.run_once()
    assert not worker.awake.held


@pytest.mark.parametrize("why", ["paused by the owner", "on battery"])
def test_the_owner_and_the_battery_win(worker, why):
    worker.client.jobs = [{"type": "analysis"}]
    worker.run_once()
    worker.governor.answer = (False, why)
    worker.run_once()
    assert not worker.awake.held


def test_switched_off_at_the_server_it_sleeps(worker):
    worker.run_once()
    worker.client.enabled = False
    worker.run_once()
    assert not worker.awake.held


def test_a_server_thats_gone_doesnt_keep_it_up_all_night(worker):
    worker.client.away = True
    rounds = []

    def later(seconds):
        rounds.append(worker.awake.held)
        worker.clock[0] += seconds
        if len(rounds) > 20:
            worker.stop()

    worker._sleep = later
    worker.run_forever()
    assert rounds[0] and not rounds[-1]


# the real thing, with a stand-in for the desktop's tool

@pytest.fixture
def tool(monkeypatch):
    started = []
    real = subprocess.Popen

    def popen(command, **kwargs):
        kwargs.pop("start_new_session", None)
        started.append(real([sys.executable, "-c", tool_does[0]], **kwargs))
        return started[-1]

    tool_does = ["import time; time.sleep(60)"]
    monkeypatch.setattr(awake.sys, "platform", "linux")
    monkeypatch.setattr(awake, "_command", lambda: ["a-tool"])
    monkeypatch.setattr(awake.subprocess, "Popen", popen)
    monkeypatch.setattr(awake.os, "killpg", lambda pid, sig: started[-1].kill(), raising=False)
    started_and = type("T", (), {"started": started, "does": tool_does})
    yield started_and
    for child in started:
        child.kill()
        child.wait()


def test_one_tool_while_held_and_none_after(tool):
    k = KeepAwake()
    k.hold()
    k.hold()
    assert len(tool.started) == 1 and tool.started[0].poll() is None
    k.let_go()
    assert tool.started[0].poll() is not None
    k.hold()
    assert len(tool.started) == 2
    k.let_go()


def test_a_tool_that_ends_at_once_isnt_started_forever(tool):
    tool.does[0] = "pass"
    k = KeepAwake()
    for _ in range(10):
        k.hold()
        if tool.started:
            tool.started[-1].wait(timeout=20)
    assert len(tool.started) == 3


def test_switched_off_nobody_is_asked(tool):
    k = KeepAwake(False)
    k.hold()
    k.let_go()
    assert tool.started == []


@pytest.mark.skipif(not sys.platform.startswith("win"), reason="windows")
def test_windows_takes_it_and_gives_it_back():
    k = KeepAwake()
    k.hold()
    assert k._held
    k.let_go()
    assert not k._held


@pytest.mark.skipif(sys.platform.startswith("win"), reason="needs sh")
def test_the_helper_ends_with_us():
    ended = subprocess.Popen([sys.executable, "-c", "pass"])
    ended.wait()
    began = time.monotonic()
    subprocess.run(["sh", "-c", awake._WHILE_WE_LIVE, "sh", str(ended.pid)], timeout=10, check=False)
    assert time.monotonic() - began < 5
