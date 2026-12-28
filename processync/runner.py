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
import shutil
import socket
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from processync import WORKER_VERSION, analysis_runner
from processync.client import ClientError, ServerClient
from processync.governor import LocalGovernor

logger = logging.getLogger("processync.runner")

JOB_TYPES = ["analysis"]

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


def sweep_stale_temps(temp_dir: Optional[Path] = None, *,
                      now: Optional[float] = None) -> int:
    """delete job temp files left in the temp dir by earlier runs.

    run_job's finally deletes its own temp file on every ordinary exit;
    this is for the exits that never reach a finally — the process was
    killed, the machine lost power. returns how many were removed."""
    directory = Path(temp_dir) if temp_dir is not None else Path(tempfile.gettempdir())
    moment = time.time() if now is None else now
    removed = 0
    try:
        entries = list(directory.glob(TEMP_PREFIX + "*"))
    except OSError:
        return 0
    for entry in entries:
        try:
            if entry.is_file() and moment - entry.stat().st_mtime >= STALE_TEMP_MIN_AGE_S:
                entry.unlink()
                removed += 1
        except OSError:  # somebody else's cleanup, a race, a locked file
            pass
    return removed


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
                 settings: dict[str, Any], state: Optional[WorkerState] = None):
        self.client = client
        self.governor = governor
        self.settings = settings
        self.state = state or WorkerState()
        self._stop = threading.Event()
        self._fit = False
        self._check_after = 0.0
        self._problem = ""

    def stop(self) -> None:
        self._stop.set()

    # ── the loop ────────────────────────────────────────────────────────

    def run_forever(self) -> None:
        swept = sweep_stale_temps()
        if swept:
            logger.info("swept %d leftover job temp file(s) from an earlier run", swept)
        while not self._stop.is_set():
            try:
                self.run_once()
            except ClientError as exc:
                self.state.set("waiting", f"server: {exc}")
                logger.warning("server round failed: %s", exc)
                self._sleep(float(self.settings.get("disabled_heartbeat_seconds", 120.0)))
            except Exception:  # noqa: BLE001 - the loop outlives any one round
                logger.exception("a worker round failed")
                self._sleep(30.0)

    def run_once(self) -> bool:
        """one heartbeat-and-maybe-a-job round. True when a job ran."""
        beat = self.client.heartbeat(capabilities=capabilities(), busy=self.state.current_job is not None)
        self.state.enabled = bool(beat.get("enabled"))
        if not self.state.enabled:
            self.state.set("off", "paired, but not toggled on at the server")
            self._sleep(float(self.settings.get("disabled_heartbeat_seconds", 120.0)))
            return False
        ok, why = self.governor.can_start_heavy()
        if not ok:
            self.state.set("paused" if why.startswith("paused") else "idle", why)
            self._sleep(float(self.settings.get("poll_seconds", 15.0)))
            return False
        if not self._can_work():
            self.state.set("broken", self._problem)
            self._sleep(float(self.settings.get("disabled_heartbeat_seconds", 120.0)))
            return False
        job = self.client.claim_job(JOB_TYPES, max_jobs=1)
        if job is None:
            self.state.set("idle", "nothing to do")
            self._sleep(float(self.settings.get("poll_seconds", 15.0)))
            return False
        self.run_job(job)
        return True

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

    def run_job(self, job: dict[str, Any]) -> None:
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
        self.state.set("working", f"job {job_id}", current_job=job_id)
        tmp: Optional[Path] = None
        try:
            suffix = Path(urlsplit(str(job["input"]["url"])).path).suffix or ".audio"
            with tempfile.NamedTemporaryFile(prefix=TEMP_PREFIX, suffix=suffix,
                                             delete=False) as fh:
                tmp = Path(fh.name)
            lease = float(job.get("lease_seconds") or 600)
            self.client.download_input(
                job, tmp,
                on_heartbeat=lambda: self.client.job_heartbeat(job_id),
                heartbeat_every=max(10.0, lease / 3.0),
                deadline_seconds=max(30.0, lease * 0.75))
            outcome, payload = self._analyze_with_governor(job, tmp)
            if outcome == "done":
                result, blob = payload
                if self._deliver_result(job_id, result, blob):
                    self.state.bump("completed")
                else:
                    self._report_fail(job_id, "the result couldn't be delivered")
                    self.state.bump("failed")
            elif outcome == "yielded":
                self._report_fail(job_id, "yielded")
                self.state.bump("yielded")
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
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)     # workers hold nothing
            self.state.set("idle", "", current_job=None)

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
        """run the analysis in a thread; the calling thread renews the
        lease and watches for a yield. returns ("done", (result, blob)),
        ("yielded", why) or ("failed", error)."""
        box: dict[str, Any] = {}

        def work() -> None:
            try:
                box["value"] = analysis_runner.analyze_file(str(path))
            except Exception as exc:  # noqa: BLE001 - reported as the job's failure
                box["error"] = exc

        thread = threading.Thread(target=work, name="processync-analysis", daemon=True)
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
                    analysis_runner.kill_current()
                    thread.join(timeout=15.0)
                    break
        if yielded is not None:
            return "yielded", yielded
        if "error" in box:
            return "failed", box["error"]
        return "done", box["value"]
