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

import hashlib
import http.client
import json
import re
import secrets
import shutil
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterator, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from processync import WORKER_VERSION
from processync.identity import WorkerIdentity

# a job input that hasn't finished arriving by this deadline is given up
# on, however slowly it is still trickling in
DEFAULT_DOWNLOAD_DEADLINE_S = 600.0

# the size leash for a job that promises no size at all: generous (no
# honest job input comes near it), but a bad server can't fill the
# disk inside the download deadline just by never ending the stream
MAX_DOWNLOAD_BYTES = 4 * 1024 * 1024 * 1024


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

    def claim_jobs(self, types: list[str], max_jobs: int = 1) -> list[dict[str, Any]]:
        """POST /api/workers/jobs/claim → the job docs: one, several of the
        short kind, or none (204: nothing for us right now). a server from
        before that kind always answers with one."""
        status, body = self.request_json("POST", "/api/workers/jobs/claim",
                                         {"types": list(types), "max_jobs": max_jobs})
        if status == 204:
            return []
        if status != 200 or not isinstance(body, dict):
            raise ClientError(f"claiming work was refused (status {status})", status=status)
        jobs = body.get("jobs")
        return [j for j in jobs if isinstance(j, dict)] if isinstance(jobs, list) else [body]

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
        # promised size plus tolerance; past this the stream is lying.
        # no promised size still gets a leash: the hard cap above
        cap = MAX_DOWNLOAD_BYTES if expected is None else expected + max(65536, expected // 100)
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
                    if written > cap:
                        if expected is not None:
                            raise ClientError(
                                f"the job's input ran past its promised size "
                                f"({written} bytes against {expected} promised)")
                        raise ClientError(
                            f"the job's input ran past the worker's hard cap "
                            f"({written} bytes against a {cap}-byte cap, no size promised)")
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

    def post_result_payload(self, job_id: str, payload: dict[str, Any]) -> None:
        """POST an arbitrary result payload dict as the job's result —
        the shape each job type's own section of the protocol defines."""
        status, _ = self.request_json("POST", f"/api/workers/jobs/{job_id}/result",
                                      payload, timeout=120.0)
        if status != 200:
            raise ClientError(f"the result was refused (status {status})", status=status)

    def post_result(self, job_id: str, *, analysis: dict[str, Any], embedding_b64: str) -> None:
        self.post_result_payload(job_id, {"analysis": analysis, "embedding_b64": embedding_b64})

    # ── result files (thumbnails sheets) ────────────────────────────────

    def upload_result_file(self, job_id: str, name: str, path: Path) -> None:
        """POST /api/workers/jobs/<id>/result-file/<name> with the file
        itself as the raw signed request body (no JSON, no multipart),
        streamed off disk in chunks. the signature is over the file's
        SHA-256, hashed in a first pass so the body never has to sit in
        memory whole."""
        if not re.fullmatch(r"\d+\.jpg", name):
            raise ClientError(f"a result file name must look like 0.jpg: {name!r}")
        path = Path(path)
        size = path.stat().st_size
        digest = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 256), b""):
                digest.update(chunk)
        route = f"/api/workers/jobs/{job_id}/result-file/{name}"
        url = self.base_url + route
        self._check_origin(url)
        timestamp = str(int(time.time()))
        nonce = secrets.token_hex(16)
        canonical = "\n".join(("POST", route, timestamp, nonce, digest.hexdigest()))
        headers = {
            "Content-Type": "image/jpeg",
            "Content-Length": str(size),
            "X-Worker-Id": self.identity.lookup_id,
            "X-Worker-Pubkey": self.identity.public_key,
            "X-Worker-Signature": self.identity.sign(canonical),
            "X-Worker-Timestamp": timestamp,
            "X-Worker-Nonce": nonce,
        }
        parts = urlsplit(url)
        conn_cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
        conn = conn_cls(parts.hostname, parts.port, timeout=max(self.timeout, 120.0))
        try:
            conn.putrequest("POST", route)
            for key, value in headers.items():
                conn.putheader(key, value)
            conn.endheaders()
            with path.open("rb") as fh:
                for chunk in iter(lambda: fh.read(1024 * 256), b""):
                    conn.send(chunk)
            res = conn.getresponse()
            res.read()
            status = res.status
        except (OSError, http.client.HTTPException) as exc:
            raise ClientError(f"the result file couldn't be sent: {exc}") from exc
        finally:
            conn.close()
        if status != 200:
            raise ClientError(f"the result file was refused (status {status})", status=status)

    # ── ranged input + the loopback proxy ───────────────────────────────

    def _resolve_input_url(self, job: dict[str, Any]) -> tuple[str, str]:
        """(full url, signed path) for a job's input, origin-checked the
        same way download_input checks it."""
        url = str(job["input"]["url"])
        if url.startswith(("http://", "https://")):
            self._check_origin(url)
            full = url
        elif url.startswith("/"):
            full = self.base_url + url
        else:
            full = self.base_url + "/" + url
        return full, urlsplit(full).path

    def open_input_stream(self, job: dict[str, Any], *, range_header: Optional[str] = None,
                          method: str = "GET"):
        """a signed GET of the job's input (a Range header when given),
        returned as (status, headers, body-file). redirects are refused
        like everywhere else on this channel: a 3xx comes back as an
        HTTPError, whose body and headers stand in for the response."""
        full, path = self._resolve_input_url(job)
        headers = self.identity.sign_request(method, path, b"")
        if range_header:
            headers["Range"] = range_header
        req = Request(full, headers=headers, method=method)
        try:
            res = self._opener.open(req, timeout=max(self.timeout, 120.0))
            return res.status, res.headers, res
        except HTTPError as exc:
            return exc.code, exc.headers, exc
        except URLError as exc:
            raise ClientError(f"the server couldn't be reached: {exc.reason}") from exc

    def fetch_range(self, job: dict[str, Any], start: int, end: Optional[int] = None) -> bytes:
        """the job input's bytes [start, end] (inclusive; to the end when
        ``end`` is None), via one signed ranged GET.

        a server that ignores the Range header answers 200 with the
        whole file — handing those bytes back as if they were the
        requested span would corrupt anything built on them, so the
        answer is only accepted as a 206 whose Content-Range matches
        the request and whose length is exactly the span it describes
        (for a closed range, exactly the requested span)."""
        range_header = f"bytes={start}-" if end is None else f"bytes={start}-{end}"
        status, headers, body = self.open_input_stream(job, range_header=range_header)
        try:
            data = body.read()
        finally:
            body.close()
        if status != 206:
            raise ClientError(
                f"the ranged fetch wasn't honoured (status {status}, not 206)",
                status=status)
        match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+|\*)", (headers.get("Content-Range") or "").strip())
        if match is None:
            raise ClientError("the ranged fetch came back without a usable Content-Range")
        got_start, got_end = int(match.group(1)), int(match.group(2))
        total = None if match.group(3) == "*" else int(match.group(3))
        if got_start != start or got_end < got_start:
            raise ClientError(
                f"the ranged fetch's Content-Range ({got_start}-{got_end}) "
                f"doesn't cover the requested span (from {start})")
        if end is not None and (got_end != end or len(data) != end - start + 1):
            raise ClientError(
                f"the ranged fetch returned {len(data)} bytes for the requested "
                f"span {start}-{end}")
        if end is None and (len(data) != got_end - got_start + 1
                            or (total is not None and got_end != total - 1)):
            raise ClientError(
                f"the ranged fetch returned {len(data)} bytes for the span "
                f"{got_start}-{got_end} it described")
        return data

    @contextmanager
    def input_proxy(self, job: dict[str, Any]) -> Iterator[str]:
        """serve the job's input to local tools (ffmpeg / ffprobe) over
        loopback while the job runs, and only while it runs.

        yields a URL on 127.0.0.1 with an unguessable token path. a GET
        with a Range header becomes a signed ranged GET against the
        job's input URL (the server honours ranges); a plain GET
        streams from offset 0. the proxy binds loopback only, answers
        nothing without the token, and talks only to the paired server
        (every forwarded request goes through open_input_stream's
        origin check)."""
        client = self
        # ffmpeg takes a stream that breaks off for the end of the film and
        # exits happy. whatever was made of one that did is worth nothing
        broken: list[str] = []
        token = secrets.token_urlsafe(32)
        suffix = Path(urlsplit(str(job["input"]["url"])).path).suffix or ""
        route = f"/{token}/input{suffix}"

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # quiet
                pass

            def _serve(self, send_body: bool) -> None:
                if urlsplit(self.path).path != route:
                    self.send_response(404)
                    self.end_headers()
                    return
                try:
                    status, headers, body = client.open_input_stream(
                        job, range_header=self.headers.get("Range"),
                        method="GET" if send_body else "HEAD")
                except ClientError as exc:
                    broken.append(str(exc))
                    self.send_response(502)
                    self.end_headers()
                    return
                if self.headers.get("Range") and status == 416:
                    # asked for what's past the end: an answer, not a fault
                    body.close()
                    self.send_response(416)
                    self.end_headers()
                    return
                if status >= 400:
                    broken.append(f"the server answered {status}")
                if self.headers.get("Range") and (
                        status != 206 or not headers.get("Content-Range")):
                    # a ranged request the server didn't honour: the
                    # body behind this status is the whole file from
                    # offset 0, and serving it would hand ffmpeg the
                    # wrong bytes as if they were the span it asked
                    # for. an honest 502 beats silent corruption.
                    body.close()
                    broken.append(f"a range wasn't honoured (status {status})")
                    self.send_response(502)
                    self.end_headers()
                    return
                promised, sent = headers.get("Content-Length"), 0
                try:
                    self.send_response(status)
                    for key in ("Content-Length", "Content-Range", "Accept-Ranges", "Content-Type"):
                        if headers.get(key) is not None:
                            self.send_header(key, headers[key])
                    self.end_headers()
                    if send_body:
                        read_chunk = getattr(body, "read1", body.read)
                        while True:
                            try:
                                chunk = read_chunk(1024 * 256)
                            except (OSError, http.client.HTTPException) as exc:
                                broken.append(f"it stopped after {sent} bytes: {exc}")
                                self.close_connection = True
                                break
                            if not chunk:
                                if promised is not None and sent < int(promised):
                                    broken.append(f"it stopped after {sent} of {promised} bytes")
                                    self.close_connection = True
                                break
                            self.wfile.write(chunk)
                            sent += len(chunk)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass            # the tool stopped reading; the job goes on
                finally:
                    body.close()

            def do_GET(self):  # noqa: N802
                self._serve(True)

            def do_HEAD(self):  # noqa: N802
                self._serve(False)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, name="processync-input-proxy",
                                  daemon=True)
        thread.start()
        try:
            try:
                yield f"http://127.0.0.1:{server.server_address[1]}{route}"
            except Exception as exc:
                if broken:
                    raise ClientError(f"the job's input broke off: {broken[0]}") from exc
                raise
            if broken:
                raise ClientError(f"the job's input broke off: {broken[0]}")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5.0)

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
