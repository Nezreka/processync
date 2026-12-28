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
of what a job leaves on this machine, and it goes.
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
        self.mode = "starting"      # off | idle | working | paused | waiting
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

    def stop(self) -> None:
        self._stop.set()

    # ── the loop ────────────────────────────────────────────────────────

    def run_forever(self) -> None:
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
        job = self.client.claim_job(JOB_TYPES, max_jobs=1)
        if job is None:
            self.state.set("idle", "nothing to do")
            self._sleep(float(self.settings.get("poll_seconds", 15.0)))
            return False
        self.run_job(job)
        return True

    def _sleep(self, seconds: float) -> None:
        self._stop.wait(max(1.0, seconds))

    # ── one job ─────────────────────────────────────────────────────────

    def run_job(self, job: dict[str, Any]) -> None:
        job_id = str(job["job_id"])
        self.state.set("working", f"job {job_id}", current_job=job_id)
        suffix = Path(urlsplit(str(job["input"]["url"])).path).suffix or ".audio"
        tmp: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile(prefix="processync-", suffix=suffix,
                                             delete=False) as fh:
                tmp = Path(fh.name)
            self.client.download_input(job, tmp)
            outcome, payload = self._analyze_with_governor(job, tmp)
            if outcome == "done":
                result, blob = payload
                self.client.post_result(job_id, analysis=result,
                                        embedding_b64=base64.b64encode(blob).decode("ascii"))
                self.state.bump("completed")
            elif outcome == "yielded":
                self.client.post_fail(job_id, "yielded")
                self.state.bump("yielded")
            else:
                self.client.post_fail(job_id, str(payload))
                self.state.bump("failed")
        except ClientError as exc:
            logger.warning("job %s lost to the server channel: %s", job_id, exc)
            self.state.bump("failed")
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)     # workers hold nothing
            self.state.set("idle", "", current_job=None)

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
