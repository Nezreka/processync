"""the worker's one conversation: signed HTTP to its paired SoulSync server.

stdlib urllib only — the worker's dependency list is already long enough
(librosa), and this channel needs nothing fancier than JSON posts, one
streaming download, and headers. every request after pairing carries the
five X-Worker-* signature headers (identity.sign_request); the server
verifies them the way it verifies its own signed requests.

the channel talks to the paired server and nobody else (design §4.1):
a request is only ever sent to the origin pairing established. an
absolute URL pointing anywhere else — a poisoned job doc, a compromised
answer — is refused before a socket opens, because the signature
headers are replayable credentials for the few minutes they live.
redirects are not followed on signed calls at all: a 3xx is an answer
the caller sees, never a quiet trip to another host with the signature
headers in tow.
"""

from __future__ import annotations

import json
import shutil
import time
from pathlib import Path
from typing import Any, BinaryIO, Callable, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from processync import WORKER_VERSION
from processync.identity import WorkerIdentity

# a job input that hasn't finished arriving by this deadline is given up
# on, however slowly it is still trickling in
DEFAULT_DOWNLOAD_DEADLINE_S = 600.0


class ClientError(RuntimeError):
    """the server said no, or couldn't be reached. ``status`` is the HTTP
    status when there was one."""

    def __init__(self, message: str, *, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


class _NoRedirect(HTTPRedirectHandler):
    """refuse every redirect: the caller sees the 3xx as the answer."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN202
        return None


def _origin_of(url: str) -> Optional[tuple[str, str, int]]:
    """(scheme, host, port) with default ports filled in, or None when
    the URL has no usable origin."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if not parts.hostname:
        return None
    if port is None:
        port = 443 if parts.scheme == "https" else 80
    return parts.scheme.lower(), parts.hostname.lower(), port


class ServerClient:
    def __init__(self, base_url: str, identity: WorkerIdentity, *, timeout: float = 30.0):
        self.base_url = base_url.rstrip("/")
        self.identity = identity
        self.timeout = timeout
        self._origin = _origin_of(self.base_url)
        if self._origin is None:
            raise ClientError(f"the server address isn't a usable URL: {base_url!r}")
        self._opener = build_opener(_NoRedirect())

    # ── plumbing ────────────────────────────────────────────────────────

    def _check_origin(self, url: str) -> None:
        if _origin_of(url) != self._origin:
            raise ClientError(
                f"refusing to send a signed request away from the paired server: {url!r}")

    def _send(self, method: str, url: str, path: str, body: bytes,
              *, signed: bool, timeout: Optional[float] = None) -> tuple[int, bytes]:
        self._check_origin(url)
        headers = {"Content-Type": "application/json"} if body else {}
        if signed:
            headers.update(self.identity.sign_request(method, path, body))
        req = Request(url, data=body if method != "GET" else None, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=timeout or self.timeout) as res:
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

    def download_input(self, job: dict[str, Any], dest: Path, *,
                       on_heartbeat: Optional[Callable[[], None]] = None,
                       heartbeat_every: float = 30.0,
                       deadline_seconds: Optional[float] = None) -> int:
        """GET the job's input url (signed, streamed) into ``dest``.
        returns the bytes written. the url may be a path on the server
        or an absolute URL *on the paired server's origin* — anything
        pointing elsewhere is refused before a socket opens, since the
        signature headers must never travel to another host.

        the download is on a leash: it stops the moment more bytes have
        arrived than the job promised (plus a small tolerance), it has
        a total deadline however slowly the bytes trickle, and
        ``on_heartbeat`` (the runner's lease renewal) is called as it
        goes, so a big file on a slow link doesn't lose its lease
        mid-download."""
        url = str(job["input"]["url"])
        if url.startswith(("http://", "https://")):
            self._check_origin(url)
            full = url
        elif url.startswith("/"):
            full = self.base_url + url
        else:
            full = self.base_url + "/" + url
        path = urlsplit(full).path
        headers = self.identity.sign_request("GET", path, b"")
        req = Request(full, headers=headers, method="GET")
        raw_expected = job["input"].get("size_bytes")
        expected = int(raw_expected) if raw_expected is not None else None
        # promised size plus tolerance; past this the stream is lying
        cap = None if expected is None else expected + max(65536, expected // 100)
        deadline = time.monotonic() + (deadline_seconds
                                       if deadline_seconds is not None
                                       else DEFAULT_DOWNLOAD_DEADLINE_S)
        written = 0
        last_beat = time.monotonic()
        try:
            with self._opener.open(req, timeout=max(self.timeout, 120.0)) as res, \
                    dest.open("wb") as fh:
                # read1, not read: read() waits for the whole buffer to
                # fill, which on a trickling connection would starve the
                # deadline and heartbeat checks below for minutes
                read_chunk = getattr(res, "read1", res.read)
                while True:
                    chunk = read_chunk(1024 * 256)
                    if not chunk:
                        break
                    written += len(chunk)
                    if cap is not None and written > cap:
                        raise ClientError(
                            f"the job's input ran past its promised size "
                            f"({written} bytes against {expected} promised)")
                    fh.write(chunk)
                    now = time.monotonic()
                    if now > deadline:
                        raise ClientError("the job's input took too long to arrive")
                    if on_heartbeat is not None and now - last_beat >= heartbeat_every:
                        last_beat = now
                        try:
                            on_heartbeat()
                        except Exception:  # noqa: BLE001 - a lost beat mustn't kill
                            pass          # a nearly-done download; the lease's
                                          # fate is decided at the result post
        except HTTPError as exc:
            raise ClientError(f"the job's input couldn't be fetched (status {exc.code})",
                              status=exc.code) from exc
        except URLError as exc:
            raise ClientError(f"the server couldn't be reached: {exc.reason}") from exc
        if expected is not None and written != expected:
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
