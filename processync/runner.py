"""the worker's main loop and the shape of one job.

the loop: heartbeat (the server says whether we're toggled on), ask the
local governor whether this machine is free, claim one job, do it, hand
back the answer, repeat. pairing does not activate a worker — until the
server's heartbeat says ``enabled``, the loop idles at a slow cadence
and claims nothing.

one job: download the input to a temp file, run the analysis in its
child process while a monitor watches for a reason to yield and a
renewer keeps the lease, post the result or the failure, and delete the
temp file either way. workers hold nothing: the temp file is the whole
of what a job leaves on this machine, and it goes. a job whose result
can't be delivered after retries is reported failed at once (§10) —
the server shouldn't have to wait out a lease to learn the work is
lost. and at startup, temp files left behind by a run that died
mid-job (a kill, a power cut — the exits no finally block survives)
are swept before any new work is claimed.
"""

from __future__ import annotations

import base64
import logging
import platform
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from processync import (
    WORKER_VERSION,
    analysis_runner,
    hear_runner,
    loudness_runner,
    markers_runner,
    thumbs_runner,
)
from processync.awake import KeepAwake
from processync.client import ClientError, ServerClient
from processync.governor import LocalGovernor
from processync.procutil import ProcessTracker

logger = logging.getLogger("processync.runner")

JOB_TYPES = ["analysis", "loudness", "markers", "thumbnails", "hear"]

# job inputs land in the system temp dir under this prefix; it is what
# the startup sweep recognises as ours
TEMP_PREFIX = "processync-"

# a temp file younger than this might belong to a worker that is
# starting alongside us; anything older is a dead run's leftover
STALE_TEMP_MIN_AGE_S = 60.0

# §10: a failed result post is retried with backoff a few times before
# the result is dropped and the job released
RESULT_ATTEMPTS = 3

# a machine that can't do the work asks for none, and tries itself again
# after this long
CHECK_AGAIN_S = 3600.0

# nothing to do for this long: the machine may sleep again
NOTHING_FOR_S = 600.0


# a thumbnails job's sheets live in a temp *directory* under this
# prefix (thumbs_runner's mkdtemp) until its finally removes it — a
# kill mid-job strands the whole directory, sheets and all
THUMBS_TEMP_PREFIX = "processync-thumbs-"


def sweep_stale_temps(temp_dir: Optional[Path] = None, *,
                      now: Optional[float] = None) -> int:
    """delete job temp files left in the temp dir by earlier runs.

    run_job's finally deletes its own temp file on every ordinary exit;
    this is for the exits that never reach a finally — the process was
    killed, the machine lost power. thumbnails temp directories are
    swept on the same terms (same prefix family, same age threshold):
    they are directories, so a files-only sweep walked past them and
    a crashed run's sheets leaked for good. returns how many entries
    (files + directories) were removed."""
    directory = Path(temp_dir) if temp_dir is not None else Path(tempfile.gettempdir())
    moment = time.time() if now is None else now
    removed = 0
    try:
        entries = list(directory.glob(TEMP_PREFIX + "*"))
    except OSError:
        return 0
    for entry in entries:
        try:
            if moment - entry.stat().st_mtime < STALE_TEMP_MIN_AGE_S:
                continue
            if entry.is_file():
                entry.unlink()
                removed += 1
            elif entry.is_dir() and entry.name.startswith(THUMBS_TEMP_PREFIX):
                shutil.rmtree(entry)
                removed += 1
        except OSError:  # somebody else's cleanup, a race, a locked file
            pass
    return removed


# the formats films come in. an ffmpeg can lack any of them: fedora's own is
# built without h.265
FILM_CODECS = ("h264", "hevc", "av1", "vp9", "vp8", "mpeg4", "mpeg2video", "vc1")
_codecs: dict[str, dict[str, bool]] = {}


def video_codecs(ffmpeg: str) -> dict[str, bool]:
    """which of them this ffmpeg can decode, asked once. empty when it
    wouldn't say: the server then hands out anything, and finds out"""
    if ffmpeg not in _codecs:
        try:
            out = subprocess.run([ffmpeg, "-hide_banner", "-decoders"], capture_output=True,  # noqa: S603
                                 timeout=20, stdin=subprocess.DEVNULL).stdout.decode("utf-8", "replace")
        except (OSError, subprocess.SubprocessError):
            return {}
        can = _decoders(out)
        if not can:
            return {}
        _codecs[ffmpeg] = {name: name in can for name in FILM_CODECS}
        missing = [name for name, has in _codecs[ffmpeg].items() if not has]
        if missing:
            logger.warning("this ffmpeg can't read %s, so films in those formats stay with the "
                           "others. a full ffmpeg build can (see the readme)", ", ".join(missing))
    return _codecs[ffmpeg]


def _decoders(listing: str) -> set[str]:
    """the codecs `ffmpeg -decoders` can do in software. hevc_cuvid and its like
    are listed on machines that have no such chip"""
    found = set()
    for line in listing.splitlines():
        words = line.split()
        if len(words) < 2 or not words[0].startswith("V") or words[1] == "=":
            continue
        codec = re.search(r"\(codec (\w+)\)", line)
        if codec is None:
            found.add(words[1])
        elif words[1].startswith("lib"):
            found.add(codec.group(1))
    return found


def capabilities() -> dict[str, Any]:
    caps: dict[str, Any] = {
        "hostname": socket.gethostname(),
        "platform": f"{platform.system()} {platform.machine()}".strip(),
        "cpu_count": __import__("os").cpu_count(),
        "worker_version": WORKER_VERSION,
        "job_types": list(JOB_TYPES),
    }
    try:
        from processync.analysis import features
        caps["feature_version"] = features.FEATURE_VERSION
    except Exception:  # noqa: BLE001 - capabilities are a report, not a gate
        pass
    ffmpeg = shutil.which("ffmpeg")
    caps["ffmpeg"] = ffmpeg is not None
    if ffmpeg:
        caps["video_codecs"] = video_codecs(ffmpeg)
    caps["fpcalc"] = shutil.which("fpcalc") is not None
    return caps


class WorkerState:
    """what the status page shows. one lock, plain fields."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.mode = "starting"      # off | idle | working | paused | waiting | broken
        self.detail = ""
        self.current_job: Optional[str] = None
        self.completed = 0
        self.failed = 0
        self.yielded = 0
        self.enabled: Optional[bool] = None

    def set(self, mode: str, detail: str = "", current_job: Optional[str] = None) -> None:
        with self._lock:
            self.mode = mode
            self.detail = detail
            self.current_job = current_job

    def bump(self, field: str) -> None:
        with self._lock:
            setattr(self, field, getattr(self, field) + 1)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {"mode": self.mode, "detail": self.detail,
                    "current_job": self.current_job, "completed": self.completed,
                    "failed": self.failed, "yielded": self.yielded,
                    "enabled": self.enabled}


class Runner:
    def __init__(self, client: ServerClient, governor: LocalGovernor,
                 settings: dict[str, Any], state: Optional[WorkerState] = None,
                 awake: Optional[KeepAwake] = None):
        self.client = client
        self.governor = governor
        self.settings = settings
        self.state = state or WorkerState()
        self.awake = awake or KeepAwake(False)
        self._nothing_since: Optional[float] = None
        self._stop = threading.Event()
        self._fit = False
        self._check_after = 0.0
        self._problem = ""
        self._spent = dict.fromkeys(JOB_TYPES, 0.0)
        self._one_at_the_door = threading.Lock()

    def stop(self) -> None:
        self._stop.set()

    # ── the loop ────────────────────────────────────────────────────────

    def run_forever(self) -> None:
        swept = sweep_stale_temps()
        if swept:
            logger.info("swept %d leftover job temp file(s) from an earlier run", swept)
        failed = 0
        while not self._stop.is_set():
            try:
                self.run_once()
                failed = 0
            except ClientError as exc:
                self.state.set("waiting", f"server: {exc}")
                logger.warning("server round failed: %s", exc)
                self._stay_up(False)
                # a hiccup is over in a moment, a server that's off isn't
                longest = float(self.settings.get("disabled_heartbeat_seconds", 120.0))
                self._sleep(min(longest, 10.0 * 2 ** min(failed, 6)))
                failed += 1
            except Exception:  # noqa: BLE001 - the loop outlives any one round
                logger.exception("a worker round failed")
                self._sleep(30.0)

    def run_once(self) -> bool:
        """one heartbeat-and-maybe-a-job round. True when a job ran."""
        beat = self.client.heartbeat(capabilities=capabilities(), busy=self.state.current_job is not None)
        self.state.enabled = bool(beat.get("enabled"))
        if not self.state.enabled:
            self.state.set("off", "paired, but not toggled on at the server")
            self.awake.let_go()
            self._sleep(float(self.settings.get("disabled_heartbeat_seconds", 120.0)))
            return False
        ok, why = self.governor.can_start_heavy()
        if not ok:
            self.state.set("paused" if why.startswith("paused") else "idle", why)
            if why.startswith(("paused", "on battery")):
                self.awake.let_go()
            else:
                self._stay_up(self._nothing_since is None)
            self._sleep(float(self.settings.get("poll_seconds", 15.0)))
            return False
        if not self._can_work():
            self.state.set("broken", self._problem)
            self.awake.let_go()
            self._sleep(float(self.settings.get("disabled_heartbeat_seconds", 120.0)))
            return False
        order = self._order()
        jobs = self.client.claim_jobs(order, max_jobs=hear_runner.at_once(self.settings))
        if not jobs:
            self.state.set("idle", "nothing to do")
            self._stay_up(False)
            self._sleep(float(self.settings.get("poll_seconds", 15.0)))
            return False
        self._stay_up(True)
        began = time.monotonic()
        self.run_jobs(jobs)
        self._took(order, str(jobs[0].get("type") or "analysis"), time.monotonic() - began)
        return True

    def _stay_up(self, work: bool) -> None:
        """``work``: there is some, or nobody has asked yet. a server that had
        nothing a moment ago may have something in a minute, so the machine is
        only let go after a while of nothing"""
        now = time.monotonic()
        if work:
            self._nothing_since = None
        elif self._nothing_since is None:
            self._nothing_since = now
        if self._nothing_since is None or now - self._nothing_since < NOTHING_FOR_S:
            self.awake.hold()
        else:
            self.awake.let_go()

    # the server gives the first kind on the list that has something to do. in
    # one fixed order a library's worth of songs kept every film waiting for
    # weeks, so the kind that had the least of this machine's time goes first

    def _order(self) -> list[str]:
        return sorted(JOB_TYPES, key=lambda kind: self._spent[kind])

    def _took(self, order: list[str], kind: str, seconds: float) -> None:
        if kind not in self._spent:
            return
        before = self._spent[kind]
        for other in order[:order.index(kind)]:
            # it was asked for first and there was none. it doesn't save up
            # turns while it has nothing to do
            self._spent[other] = max(self._spent[other], before)
        self._spent[kind] = before + seconds

    def _can_work(self) -> bool:
        """one made-up song before the first real one. every real song a
        broken install fails is a mark against that song at the server."""
        if self._fit:
            return True
        now = time.monotonic()
        if self._problem and now < self._check_after:
            return False
        self.state.set("working", "testing this machine with a made-up song")
        try:
            analysis_runner.self_check()
        except Exception as exc:  # noqa: BLE001 - whatever it is, no songs
            self._problem = f"this machine can't analyse songs: {exc}"
            self._check_after = now + CHECK_AGAIN_S
            logger.error("%s. asking for none until that's fixed", self._problem)
            return False
        self._fit, self._problem = True, ""
        logger.info("the test song worked, ready for real ones")
        return True

    def _sleep(self, seconds: float) -> None:
        self._stop.wait(max(1.0, seconds))

    # ── one job ─────────────────────────────────────────────────────────

    def run_jobs(self, jobs: list[dict[str, Any]]) -> None:
        """one job, or several short ones side by side. each is its own: one
        that fails or yields takes none of the others with it"""
        if len(jobs) == 1:
            return self.run_job(jobs[0])
        self.state.set("working", f"{len(jobs)} songs at once", current_job=str(jobs[0].get("job_id")))
        try:
            threads = [threading.Thread(target=self._one, args=(job,), name="processync-side", daemon=True)
                       for job in jobs]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        finally:
            self.state.set("idle", "", current_job=None)

    def run_job(self, job: dict[str, Any]) -> None:
        self.state.set("working", f"job {job.get('job_id') if isinstance(job, dict) else ''}",
                       current_job=str(job.get("job_id")) if isinstance(job, dict) else None)
        try:
            self._one(job)
        finally:
            self.state.set("idle", "", current_job=None)

    def _one(self, job: dict[str, Any]) -> None:
        # a job doc is server output, and server output can be malformed.
        # nothing in here may raise out of the guarded region: a doc with
        # missing fields used to wedge the state at "working" forever,
        # because the field reads sat before the try. without a job_id
        # there is nothing to report against, so the doc is just refused.
        raw_id = job.get("job_id") if isinstance(job, dict) else None
        if raw_id is None:
            logger.warning("refusing a job doc with no job_id: %r", job)
            self.state.bump("failed")
            return
        job_id = str(raw_id)
        try:
            # a doc with no type is an analysis job (the original shape);
            # a type we don't know is refused cleanly, before any input
            # is pulled or any tool is started
            job_type = str(job.get("type") or "analysis")
            if job_type not in JOB_TYPES:
                self._report_fail(job_id, f"unknown job type: {job_type!r}")
                self.state.bump("failed")
                return
            outcome, payload = self._execute(job, job_type)
            if outcome == "done":
                if self._deliver(job_id, payload):
                    self.state.bump("completed")
                else:
                    self._report_fail(job_id, "the result couldn't be delivered")
                    self.state.bump("failed")
            elif outcome == "yielded":
                self._report_fail(job_id, "yielded")
                self.state.bump("yielded")
            elif isinstance(payload, ClientError):
                raise payload  # on the way there or back: not the file's fault
            else:
                self._report_fail(job_id, str(payload))
                self.state.bump("failed")
        except ClientError as exc:
            logger.warning("job %s lost to the server channel: %s", job_id, exc)
            self._report_fail(job_id, f"the worker's channel failed: {exc}")
            self.state.bump("failed")
        except Exception as exc:  # noqa: BLE001 - a malformed job doc lands here
            logger.warning("job %s couldn't be carried out: %s", job_id, exc)
            self._report_fail(job_id, f"the job couldn't be carried out: {exc}")
            self.state.bump("failed")

    def _execute(self, job: dict[str, Any], job_type: str) -> tuple[str, Any]:
        """dispatch one job to its handler, under the lease-renewal +
        governor-yield machinery every handler shares. returns the
        wrapper's (outcome, payload): on "done" the payload is a
        delivery — ("analysis", result, blob) for an analysis job,
        ("payload", result dict) for the rest.

        analysis, loudness and hear pull the whole input to a temp file
        (audio is small, and these handlers read a local file); markers
        and thumbnails stream it through the loopback input proxy
        instead, so a film is never held on this machine."""
        job_id = str(job["job_id"])
        if job_type in ("analysis", "loudness", "hear"):
            suffix = Path(urlsplit(str(job["input"]["url"])).path).suffix or ".audio"
            with tempfile.NamedTemporaryFile(prefix=TEMP_PREFIX, suffix=suffix,
                                             delete=False) as fh:
                tmp = Path(fh.name)
            try:
                lease = float(job.get("lease_seconds") or 600)
                self.client.download_input(
                    job, tmp,
                    on_heartbeat=lambda: self.client.job_heartbeat(job_id),
                    heartbeat_every=max(10.0, lease / 3.0),
                    deadline_seconds=max(30.0, lease * 0.75))
                if job_type == "analysis":
                    def work(cancel: threading.Event) -> Any:
                        result, blob = analysis_runner.analyze_file(str(tmp))
                        return "analysis", result, blob
                    return self._run_with_governor(job, work, analysis_runner.kill_current)
                if job_type == "hear":
                    tracker = ProcessTracker()
                    return self._run_with_governor(
                        job, lambda cancel: ("hear", hear_runner.run_hear(
                            job, str(tmp), cancel=cancel, tracker=tracker)),
                        tracker.kill_all)
                return self._run_with_governor(
                    job, lambda cancel: ("payload", loudness_runner.run_loudness(
                        job, str(tmp), cancel=cancel)),
                    loudness_runner.kill_current)
            finally:
                tmp.unlink(missing_ok=True)     # workers hold nothing
        if job_type == "markers":
            def work_markers(cancel: threading.Event) -> Any:
                with self.client.input_proxy(job) as source:
                    return "payload", markers_runner.run_markers(job, source, cancel=cancel)
            return self._run_with_governor(job, work_markers, markers_runner.kill_current)

        def work_thumbs(cancel: threading.Event) -> Any:
            with self.client.input_proxy(job) as source:
                return "payload", thumbs_runner.run_thumbnails(
                    job, source, self.client, cancel=cancel)
        return self._run_with_governor(job, work_thumbs, thumbs_runner.kill_current)

    def _deliver(self, job_id: str, delivery: Any) -> bool:
        kind = delivery[0]
        if kind == "analysis":
            _, result, blob = delivery
            return self._deliver_result(job_id, result, blob)
        _, payload = delivery
        if kind == "hear":
            # they finish together, and the server passes each one on: a queue
            # here, not one in there
            with self._one_at_the_door:
                return self._deliver_payload(job_id, payload)
        return self._deliver_payload(job_id, payload)

    def _deliver_payload(self, job_id: str, payload: Any) -> bool:
        for attempt in range(RESULT_ATTEMPTS):
            try:
                self.client.post_result_payload(job_id, payload)
                return True
            except ClientError as exc:
                logger.warning("delivering job %s failed (attempt %d of %d): %s",
                               job_id, attempt + 1, RESULT_ATTEMPTS, exc)
                if attempt + 1 < RESULT_ATTEMPTS:
                    self._sleep(2.0 * (attempt + 1))
        return False

    def _deliver_result(self, job_id: str, result: Any, blob: bytes) -> bool:
        """post the result, retrying with backoff (§10). True when the
        server has it; False when the result is dropped — the caller
        then releases the job at once instead of leaving the server to
        wait out the lease. a 3xx answer is a failure like any other:
        the client doesn't follow redirects, so a redirected result is
        a result that never landed."""
        encoded = base64.b64encode(blob).decode("ascii")
        for attempt in range(RESULT_ATTEMPTS):
            try:
                self.client.post_result(job_id, analysis=result, embedding_b64=encoded)
                return True
            except ClientError as exc:
                logger.warning("delivering job %s failed (attempt %d of %d): %s",
                               job_id, attempt + 1, RESULT_ATTEMPTS, exc)
                if attempt + 1 < RESULT_ATTEMPTS:
                    self._sleep(2.0 * (attempt + 1))
        return False

    def _report_fail(self, job_id: str, error: str) -> None:
        """tell the server the job is released, best-effort: if the
        channel is down the lease expiry says it for us, a few minutes
        later."""
        try:
            self.client.post_fail(job_id, error)
        except ClientError as exc:
            logger.warning("reporting job %s failed couldn't be done either: %s",
                           job_id, exc)

    def _analyze_with_governor(self, job: dict[str, Any], path: Path) -> tuple[str, Any]:
        """the analysis through the shared wrapper (kept for its name)."""
        def work(cancel: threading.Event) -> Any:
            result, blob = analysis_runner.analyze_file(str(path))
            return result, blob
        return self._run_with_governor(job, work, analysis_runner.kill_current)

    def _run_with_governor(self, job: dict[str, Any], work_fn: Any, kill_fn: Any) -> tuple[str, Any]:
        """run ``work_fn(cancel)`` in a thread; the calling thread renews
        the lease and watches for a yield. on a yield it sets the job's
        cooperative cancellation flag *and* ends the handler's
        subprocess (``kill_fn``): the subprocess stages die by the kill,
        the non-subprocess stages (numpy fingerprint/envelope work, the
        sheet upload loop, the filter probe) poll the flag between
        chunks and stop themselves — there is nothing else that can
        stop them.

        no outcome is reported until the work thread has actually
        finished: the join after a yield has no give-up timeout. the
        chunk-polling stages make that wait bounded, and it is what
        keeps a yielded job's thread (and its loopback input proxy)
        from outliving the job — and keeps the loop from claiming the
        next job while the previous one still lives. returns
        ("done", work_fn's value), ("yielded", why) or
        ("failed", error). every handler wraps in this — the lease and
        the yield are the worker's contract, whatever the job type."""
        box: dict[str, Any] = {}
        cancel = threading.Event()

        def work() -> None:
            try:
                box["value"] = work_fn(cancel)
            except Exception as exc:  # noqa: BLE001 - reported as the job's failure
                box["error"] = exc

        thread = threading.Thread(target=work, name="processync-job", daemon=True)
        thread.start()
        lease = float(job.get("lease_seconds") or 600)
        renew_every = max(10.0, lease / 3.0)
        last_renew = time.monotonic()
        yielded: Optional[str] = None
        while thread.is_alive():
            thread.join(timeout=2.0)
            if thread.is_alive():
                now = time.monotonic()
                if now - last_renew >= renew_every:
                    last_renew = now
                    try:
                        self.client.job_heartbeat(str(job["job_id"]))
                    except ClientError as exc:
                        logger.warning("lease renewal failed: %s", exc)
                give_up, why = self.governor.should_yield()
                if give_up:
                    yielded = why
                    cancel.set()
                    kill_fn()
                    # no timeout: "yielded" is only true once the work
                    # thread is dead (see the docstring)
                    thread.join()
                    break
        if yielded is not None:
            return "yielded", yielded
        if "error" in box:
            return "failed", box["error"]
        return "done", box["value"]
