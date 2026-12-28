"""the thumbnails handler: seek-preview sheets for one video file the
worker never holds — ffmpeg reads it through the runner's loopback
input proxy, the sheets are made in a temp dir, uploaded one by one,
and the temp dir goes.

the ffmpeg command and the two-pass shape are SoulSync's own
(``core/video/preview_thumbs.py``: ``command`` / ``generate``, with
``_filters`` from ``core/player/chapter_thumbs.py`` and ``_can_tonemap``
from ``core/player/transcode.py``), copied — see
``processync/analysis/PROVENANCE.md``. adaptations: no destination
folder, no beside/data placement and no swap-in (the server places the
sheets it receives); the run goes through this worker's tracked runner
so a local yield can kill it; and the sheet geometry comes from the
job's params (the server sends the preview_thumbs constants).

``kill_current()`` ends the ffmpeg in flight: that is how the local
governor yields the job.
"""

from __future__ import annotations

import hashlib
import math
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from processync.analysis.ffmpeg_locator import ffmpeg_path
from processync.markers_runner import low_priority
from processync.procutil import ProcessTracker, check_cancelled

_tracker = ProcessTracker()

WIDTH, COLS, ROWS, INTERVAL_S = 320, 10, 10, 10


class ThumbsError(RuntimeError):
    """ffmpeg couldn't make this file's sheets."""


def kill_current() -> None:
    _tracker.kill_all()


# ── copied from SoulSync core/player/chapter_thumbs.py ──────────────────

def _filters(hdr: bool, tonemap: bool, width: int = WIDTH) -> str:
    chain = []
    if hdr and tonemap:
        chain.append("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
                     "tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv")
    # square pixels first (an anamorphic dvd), then 320 wide
    chain.append("scale='trunc(iw*sar/2)*2':ih,setsar=1")
    chain.append(f"scale={width}:-2:flags=lanczos")
    chain.append("format=rgb24")
    return ",".join(chain)


# ── copied from SoulSync core/player/transcode.py ───────────────────────

_filters_cache: Dict[Any, Any] = {}
_filter_sets: Dict[str, set] = {}
_filters_lock = threading.Lock()


def _has_filter(ffmpeg: str, name: str,
                cancel: Optional[threading.Event] = None) -> bool:
    """is this ffmpeg built with that filter (zscale needs libzimg), asked once.
    a failed or timed-out probe isn't cached, so one transient hiccup never
    disables tone mapping until the server restarts.

    adaptation: the probe runs through this worker's tracked runner,
    not a bare subprocess.run — a yield can kill it mid-probe, and the
    cancellation flag is checked before it starts."""
    check_cancelled(cancel)
    key = (ffmpeg, name)
    with _filters_lock:
        if key in _filters_cache:
            return _filters_cache[key]
        known = _filter_sets.get(ffmpeg)
    if known is None:
        try:
            res = _tracker.run([ffmpeg, "-hide_banner", "-filters"], timeout=20)
            if res.returncode != 0 or not res.stdout:
                return False
            text = res.stdout.decode("utf-8", "replace")
            parsed = {line.split()[1] for line in text.splitlines() if len(line.split()) >= 2}
        except Exception:  # noqa: BLE001 - can't tell: no, and don't poison the cache
            return False
        with _filters_lock:
            _filter_sets[ffmpeg] = parsed
            known = parsed
    answer = name in known
    with _filters_lock:
        _filters_cache[key] = answer
    return answer


def _can_tonemap(ffmpeg: str, cancel: Optional[threading.Event] = None) -> bool:
    """can this ffmpeg tone map HDR to SDR: the chain needs zscale (which
    reads the HDR picture) and the tonemap filter (which maps it) both —
    one without the other is a command ffmpeg refuses"""
    return _has_filter(ffmpeg, "zscale", cancel=cancel) and _has_filter(
        ffmpeg, "tonemap", cancel=cancel)


# ── copied from SoulSync core/video/preview_thumbs.py ───────────────────

def command(ffmpeg: str, video_path: str, out_dir: Path, *, hdr: bool = False,
            tonemap: bool = False, skip: str = "bidir", width: int = WIDTH,
            cols: int = COLS, rows: int = ROWS, interval_s: int = INTERVAL_S) -> list:
    chain = _filters(hdr, tonemap, width).replace(",format=rgb24", "")
    vf = f"fps=1/{interval_s},{chain},tile={cols}x{rows}"
    return [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-threads", "1",
            "-skip_frame", skip, "-i", video_path, "-map", "0:v:0", "-an", "-sn", "-dn",
            "-vf", vf, "-q:v", "6", "-start_number", "0", str(out_dir / "%d.jpg")]


def generate(ffmpeg: str, video_path: str, out_dir: Path, *, duration_s: Any = None,
             hdr: bool = False, width: int = WIDTH, cols: int = COLS, rows: int = ROWS,
             interval_s: int = INTERVAL_S,
             cancel: Optional[threading.Event] = None) -> List[Path]:
    """make the sheets into ``out_dir`` and return their paths: b-frames
    skipped first, keyframes only on failure, exactly like the original."""
    tonemap = bool(hdr and _can_tonemap(ffmpeg, cancel=cancel))
    # paused time doesn't count; a 3 hour 4k film on a slow box still
    # finishes — but the allowance is capped at 6 hours, so a huge
    # (yet in-bounds) duration can't license a multi-day ffmpeg run
    timeout = max(1800.0, min((duration_s or 3600) * 1.5, 21600.0))
    res = None
    for skip in ("bidir", "nokey"):
        check_cancelled(cancel)
        for old in out_dir.glob("*.jpg"):
            old.unlink()
        res = _tracker.run(low_priority() + command(
            ffmpeg, video_path, out_dir, hdr=hdr, tonemap=tonemap, skip=skip,
            width=width, cols=cols, rows=rows, interval_s=interval_s), timeout=timeout)
        if res.returncode == 0 and any(out_dir.glob("*.jpg")):
            break
    sheets = sorted(out_dir.glob("*.jpg"))
    if res is None or res.returncode != 0 or not sheets:
        err = (res.stderr or b"").decode("utf-8", "replace")[-300:] if res is not None else ""
        raise ThumbsError(err or "no pictures came out")
    return sheets


# ── the handler ─────────────────────────────────────────────────────────

def _int_param(params: Dict[str, Any], name: str, default: int, lo: int, hi: int) -> int:
    """one bounded integer job param. the real server pins these
    (320/10/10/10), but a job doc is server output and server output
    can be wrong or hostile: an unbounded width/cols/rows/interval is
    a disk-and-cpu bomb built to order, so anything outside the sane
    envelope fails the job before any work happens."""
    raw = params.get(name)
    if raw is None:
        return default
    if isinstance(raw, bool) or (isinstance(raw, float) and not raw.is_integer()):
        raise ThumbsError(f"thumbnails {name} must be an integer, got {raw!r}")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ThumbsError(f"thumbnails {name} must be an integer, got {raw!r}") from None
    if not lo <= value <= hi:
        raise ThumbsError(f"thumbnails {name} must be between {lo} and {hi}, got {value}")
    return value


def _duration_param(params: Dict[str, Any]) -> Optional[float]:
    raw = params.get("duration_s")
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ThumbsError(f"thumbnails duration_s must be a number, got {raw!r}")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ThumbsError(f"thumbnails duration_s must be a number, got {raw!r}") from None
    if not math.isfinite(value) or not 0.0 < value <= 172800.0:
        raise ThumbsError(
            f"thumbnails duration_s must be finite and within (0, 172800], got {value}")
    return value


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 256), b""):
            digest.update(chunk)
    return digest.hexdigest()


def run_thumbnails(job: dict[str, Any], source: str, client: Any,
                   cancel: Optional[threading.Event] = None) -> dict[str, Any]:
    """the job's result payload: generate the sheets, upload each one,
    then ``{thumbnails: {sheets: [{name, size_bytes, sha256}],
    total_bytes, duration_s}}``. the temp dir is removed either way."""
    params = job.get("params") or {}
    job_id = str(job["job_id"])
    # every param is validated before a temp dir is made or a tool is
    # started (see _int_param): refuse the job, don't improvise
    duration_s = _duration_param(params)
    width = _int_param(params, "width", WIDTH, 64, 1920)
    cols = _int_param(params, "cols", COLS, 1, 50)
    rows = _int_param(params, "rows", ROWS, 1, 50)
    interval_s = _int_param(params, "interval_s", INTERVAL_S, 1, 120)
    # the per-parameter bounds above are not enough on their own: the
    # products are the bomb (1920 wide × 50 cols is a 96,000 px sheet,
    # 50 × 50 is 2,500 tiles of it, a 2-day duration at a 1 s interval
    # is 172,800 pictures), so the joint sizes are bounded too. the
    # real server's sheets are 3200 px wide, 100 tiles, and a 4-hour
    # video at its 10 s interval is 1,440 pictures — nowhere near here
    if width * cols > 6400:
        raise ThumbsError(
            f"thumbnails width * cols must be at most 6400, got {width} * {cols}")
    if cols * rows > 400:
        raise ThumbsError(
            f"thumbnails cols * rows must be at most 400, got {cols} * {rows}")
    if duration_s is not None and duration_s / interval_s > 20000:
        raise ThumbsError(
            f"thumbnails duration_s / interval_s must be at most 20000, "
            f"got {duration_s} / {interval_s}")
    ffmpeg = ffmpeg_path() or "ffmpeg"
    tmp = Path(tempfile.mkdtemp(prefix="processync-thumbs-"))
    try:
        sheets = generate(
            ffmpeg, source, tmp,
            duration_s=duration_s,
            hdr=bool(params.get("hdr")),
            width=width,
            cols=cols,
            rows=rows,
            interval_s=interval_s,
            cancel=cancel)
        manifest = []
        total = 0
        for sheet in sheets:
            # the yield polling point for the upload stage: uploading
            # is this worker's own loop, no subprocess to kill, and a
            # released job must not keep receiving sheets
            check_cancelled(cancel)
            size = sheet.stat().st_size
            manifest.append({"name": sheet.name, "size_bytes": size, "sha256": _sha256(sheet)})
            total += size
            client.upload_result_file(job_id, sheet.name, sheet)
        return {"thumbnails": {"sheets": manifest, "total_bytes": total, "duration_s": duration_s}}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)     # workers hold nothing
