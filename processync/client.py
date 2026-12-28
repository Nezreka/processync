"""the worker's one conversation: signed HTTP to its paired SoulSync server.

stdlib urllib only — the worker's dependency list is already long enough
(librosa), and this channel needs nothing fancier than JSON posts, one
streaming download, and headers. every request after pairing carries the
five X-Worker-* signature headers (identity.sign_request); the server
verifies them the way it verifies its own signed requests.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any, BinaryIO, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from processync import WORKER_VERSION
from processync.identity import WorkerIdentity


class ClientError(RuntimeError):
    """the server said no, or couldn't be reached. ``status`` is the HTTP
    status when there was one."""

    def __init__(self, message: str, *, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


class ServerClient:
    def __init__(self, base_url: str, identity: WorkerIdentity, *, timeout: float = 30.0):
        self.base_url = base_url.rstrip("/")
        self.identity = identity
        self.timeout = timeout

    # ── plumbing ────────────────────────────────────────────────────────

    def _send(self, method: str, url: str, path: str, body: bytes,
              *, signed: bool, timeout: Optional[float] = None) -> tuple[int, bytes]:
        headers = {"Content-Type": "application/json"} if body else {}
        if signed:
            headers.update(self.identity.sign_request(method, path, body))
        req = Request(url, data=body if method != "GET" else None, headers=headers, method=method)
        try:
            with urlopen(req, timeout=timeout or self.timeout) as res:  # noqa: S310 - the paired server's URL
                return res.status, res.read()
        except HTTPError as exc:
            return exc.code, exc.read()
        except URLError as exc:
            raise ClientError(f"the server couldn't be reached: {exc.reason}") from exc

    def request_json(self, method: str, path: str, obj: Any = None, *,
                     signed: bool = True, timeout: Optional[float] = None) -> tuple[int, Any]:
        body = b"" if obj is None else json.dumps(obj).encode("utf-8")
        status, raw = self._send(method, self.base_url + path, path, body,
                                 signed=signed, timeout=timeout)
        if not raw:
            return status, None
        try:
            return status, json.loads(raw)
        except ValueError:
            raise ClientError(f"the server answered {status} with something that isn't json",
                              status=status) from None

    # ── pairing ─────────────────────────────────────────────────────────

    def open_claim(self, *, hostname: str, platform: str) -> dict[str, Any]:
        """POST /api/workers/claims (unsigned — there is nothing to verify
        yet; the claim is bound to the public key it carries)."""
        status, body = self.request_json("POST", "/api/workers/claims", {
            "public_key": self.identity.public_key,
            "hostname": hostname,
            "platform": platform,
            "worker_version": WORKER_VERSION,
        }, signed=False)
        if status != 200 or not isinstance(body, dict):
            raise ClientError(f"the server wouldn't open a pairing claim (status {status})",
                              status=status)
        return body

    def poll_claim(self, claim_id: str) -> dict[str, Any]:
        """GET /api/workers/claims/<id> (signed) → {"status": ...}"""
        status, body = self.request_json("GET", f"/api/workers/claims/{claim_id}")
        if status != 200 or not isinstance(body, dict):
            raise ClientError(f"the pairing claim couldn't be read (status {status})",
                              status=status)
        return body

    # ── the runtime channel ─────────────────────────────────────────────

    def heartbeat(self, *, capabilities: dict[str, Any], busy: bool) -> dict[str, Any]:
        status, body = self.request_json("POST", "/api/workers/heartbeat", {
            "worker_version": WORKER_VERSION,
            "capabilities": capabilities,
            "busy": busy,
        })
        if status != 200 or not isinstance(body, dict):
            raise ClientError(f"the heartbeat was refused (status {status})", status=status)
        return body

    def claim_job(self, types: list[str], max_jobs: int = 1) -> Optional[dict[str, Any]]:
        """POST /api/workers/jobs/claim → a job doc, or None (204: nothing
        for us right now)."""
        status, body = self.request_json("POST", "/api/workers/jobs/claim",
                                         {"types": list(types), "max": max_jobs})
        if status == 204:
            return None
        if status != 200 or not isinstance(body, dict):
            raise ClientError(f"claiming work was refused (status {status})", status=status)
        return body

    def job_heartbeat(self, job_id: str) -> None:
        status, _ = self.request_json("POST", f"/api/workers/jobs/{job_id}/heartbeat", {})
        if status != 200:
            raise ClientError(f"the job heartbeat was refused (status {status})", status=status)

    def download_input(self, job: dict[str, Any], dest: Path) -> int:
        """GET the job's input url (signed, streamed) into ``dest``.
        returns the bytes written. the url may be absolute or a path on
        the server; the signature covers the path either way."""
        url = str(job["input"]["url"])
        full = url if url.startswith(("http://", "https://")) else self.base_url + url
        path = urlsplit(full).path
        headers = self.identity.sign_request("GET", path, b"")
        req = Request(full, headers=headers, method="GET")
        written = 0
        try:
            with urlopen(req, timeout=max(self.timeout, 120.0)) as res, dest.open("wb") as fh:  # noqa: S310
                while True:
                    chunk = res.read(1024 * 256)
                    if not chunk:
                        break
                    fh.write(chunk)
                    written += len(chunk)
        except HTTPError as exc:
            raise ClientError(f"the job's input couldn't be fetched (status {exc.code})",
                              status=exc.code) from exc
        except URLError as exc:
            raise ClientError(f"the server couldn't be reached: {exc.reason}") from exc
        expected = job["input"].get("size_bytes")
        if expected is not None and written != int(expected):
            raise ClientError(f"the job's input arrived short: {written} of {expected} bytes")
        return written

    def post_result(self, job_id: str, *, analysis: dict[str, Any], embedding_b64: str) -> None:
        status, _ = self.request_json("POST", f"/api/workers/jobs/{job_id}/result",
                                      {"analysis": analysis, "embedding_b64": embedding_b64},
                                      timeout=120.0)
        if status != 200:
            raise ClientError(f"the result was refused (status {status})", status=status)

    def post_fail(self, job_id: str, error: str) -> None:
        status, _ = self.request_json("POST", f"/api/workers/jobs/{job_id}/fail",
                                      {"error": str(error)[:300]})
        if status != 200:
            raise ClientError(f"the failure report was refused (status {status})", status=status)


def stream_to_file(res: BinaryIO, dest: Path) -> int:
    """copy a response body to a file (kept tiny and separate for tests)."""
    with dest.open("wb") as fh:
        shutil.copyfileobj(res, fh)
    return dest.stat().st_size
