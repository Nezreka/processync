"""the markers handler: audio fingerprints (head / tail / body) and the
credits the picture shows, for one video file the worker never holds —
ffmpeg reads it through the runner's loopback input proxy.

the fingerprint and visual code is SoulSync's own
(``core/video/markers/audio.py`` and ``core/video/markers/visual.py``,
plus ``head_window`` from ``core/video/markers/edl.py`` and
``probe_duration`` from ``core/video/markers/service.py``), copied —
see ``processync/analysis/PROVENANCE.md``. adaptations: the server's
background governor (``bg_run``) is replaced by this worker's tracked
runner, so a local yield can kill the subprocess; the source is the
proxy URL instead of a local path (the server code already tolerates
URL sources via ffmpeg, and the argv shapes are unchanged); and the
fingerprint algorithm is pinned by the job's params — chromaprint
demanded without fpcalc on this machine fails the job fast, and the
built-in algorithm is used for ``soulsync`` jobs even when fpcalc
exists. the server's version falls back from chromaprint to its own
fingerprint when fpcalc can't; a worker never silently substitutes
another algorithm, because two files only ever compare fingerprints
of the same algorithm.

``kill_current()`` ends the subprocess in flight: that is how the
local governor yields the job.
"""

from __future__ import annotations

import base64
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import numpy as np

from processync.analysis.ffmpeg_locator import ffmpeg_path
from processync.procutil import ProcessTracker, check_cancelled

_tracker = ProcessTracker()


class MarkersError(RuntimeError):
    """this worker can't do this markers job as specified."""


def kill_current() -> None:
    _tracker.kill_all()


# ── copied from SoulSync core/video/markers/audio.py ────────────────────

RATE = 11025
HOP = 1365                      # samples per item, chromaprint's own hop (4096 * 1/3)
STEP = HOP / RATE               # 0.1238 s
ENV_HZ = 75                      # 147 samples a value at 11025 Hz: 13 ms


@dataclass
class Print:
    """a region's fingerprint: ``fp[i]`` covers ``offset + i * step``"""

    fp: np.ndarray
    offset: float
    step: float
    algo: str
    env: Optional[np.ndarray] = None   # uint8, ENV_HZ per second, from ``offset``

    def time(self, index: float) -> float:
        return self.offset + index * self.step


def low_priority() -> List[str]:
    """a prefix that keeps the analysis out of everyone's way"""
    if os.name != "posix":
        return []
    out: List[str] = []
    if shutil.which("nice"):
        out += ["nice", "-n", "19"]
    if shutil.which("ionice"):
        out += ["ionice", "-c", "3"]
    return out


def fpcalc_path() -> Optional[str]:
    return shutil.which("fpcalc")


def _decode_command(ffmpeg, source, start, length, rate):
    cmd = low_priority() + [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-threads", "1"]
    if start > 0:
        cmd += ["-ss", f"{start:.3f}"]
    if length is not None:
        cmd += ["-t", f"{length:.3f}"]
    cmd += ["-i", source, "-map", "0:a:0", "-vn", "-sn", "-ac", "1", "-ar", str(rate),
            "-f", "s16le", "pipe:1"]
    return cmd


def decode(ffmpeg: str, source: str, start: float, length: Optional[float],
           rate: int = RATE, timeout: float = 900) -> np.ndarray:
    """mono 16-bit pcm of [start, start + length) (length None: to the end)"""
    cmd = _decode_command(ffmpeg, source, start, length, rate)
    # through the tracked runner: a local yield kills it mid-file
    res = _tracker.run(cmd, timeout=timeout)
    if res.returncode != 0 and not res.stdout:
        raise RuntimeError((res.stderr or b"").decode("utf-8", "replace")[-300:] or "ffmpeg failed")
    raw = res.stdout[: len(res.stdout) // 2 * 2]
    return np.frombuffer(raw, dtype="<i2")


def chromaprint(fpcalc: str, pcm: np.ndarray, rate: int = RATE) -> Optional[np.ndarray]:
    """chromaprint's raw fingerprint of some pcm, or None if fpcalc can't"""
    if pcm.size < rate * 3:
        return None
    seconds = int(pcm.size / rate) + 2
    cmd = low_priority() + [fpcalc, "-raw", "-rate", str(rate), "-channels", "1",
                            "-format", "s16le", "-length", str(seconds), "-"]
    try:
        res = _tracker.run(cmd, timeout=300,
                           input_data=memoryview(pcm.astype("<i2", copy=False)).cast("B").tobytes())
    except (OSError, subprocess.SubprocessError):
        return None
    return _parse_chromaprint(res.stdout)


def _parse_chromaprint(raw: bytes) -> Optional[np.ndarray]:
    for line in raw.decode("ascii", "replace").splitlines():
        if line.startswith("FINGERPRINT="):
            try:
                vals = [int(v) & 0xFFFFFFFF for v in line[12:].split(",") if v.strip()]
            except ValueError:
                return None
            return np.array(vals, dtype=np.uint32) if vals else None
    return None


_FRAME = 8192                   # 0.74 s: long windows keep the bits steady when two
_BANDS = np.geomspace(300.0, 2000.0, 34)   # files' frames don't line up to the sample
_SMOOTH = 3


def own_fingerprint(pcm: np.ndarray, rate: int = RATE,
                    cancel: Optional[threading.Event] = None) -> np.ndarray:
    """one uint32 per HOP samples, from band-energy changes (pure numpy).
    log energies over long, smoothed windows: the same sound read half a
    step later still gives (nearly) the same bits."""
    width = _FRAME + 511 * HOP
    return _from_blocks((pcm[i:i + width] for i in range(0, pcm.size, 512 * HOP)),
                        rate, cancel=cancel)


def _from_blocks(blocks, rate: int, cancel: Optional[threading.Event] = None) -> np.ndarray:
    window = np.hanning(_FRAME).astype(np.float32)
    freqs = np.fft.rfftfreq(_FRAME, 1.0 / rate)
    bins = np.digitize(freqs, _BANDS) - 1
    bands = np.zeros((freqs.size, 33), dtype=np.float32)
    for b in range(33):
        bands[bins == b, b] = 1.0
    energies = []
    for pcm in blocks:
        # a block at a time is the yield polling point: there is no
        # subprocess to kill in here, so the stage stops itself
        check_cancelled(cancel)
        if pcm.size < _FRAME:
            break
        x = np.multiply(pcm, 1.0 / 32768, dtype=np.float32)
        frames = np.lib.stride_tricks.sliding_window_view(x, _FRAME)[::HOP]
        power = np.abs(np.fft.rfft(frames * window, axis=1)) ** 2
        energies.append(np.log(power @ bands + 1e-9).astype(np.float64))
        del power
    if not energies or sum(len(e) for e in energies) < 2:
        return np.zeros(0, dtype=np.uint32)
    # Smooth once across batch boundaries, exactly as in the in-memory path.
    energy = np.concatenate(energies)
    del energies
    if _SMOOTH > 1:
        kernel = np.ones(_SMOOTH) / _SMOOTH
        pad = np.pad(energy, ((_SMOOTH // 2, _SMOOTH // 2), (0, 0)), mode="edge")
        energy = np.stack([np.convolve(pad[:, b], kernel, "valid") for b in range(33)], axis=1)
    diff = energy[:, :-1] - energy[:, 1:]
    bits = (diff[1:] - diff[:-1]) > 0
    weights = (1 << np.arange(32, dtype=np.uint64))
    vals = (bits.astype(np.uint64) * weights[None, :]).sum(axis=1)
    return np.concatenate([[0], vals]).astype(np.uint32)


def envelope(pcm: np.ndarray, rate: int = RATE, hz: int = ENV_HZ,
             cancel: Optional[threading.Event] = None) -> np.ndarray:
    """loudness every 1/hz s as dBFS + 100, 0..100 (uint8)"""
    win = rate // hz
    n = pcm.size // win
    out = np.zeros(n, dtype=np.uint8)
    # a block at a time: the sound as floats, twice, was 55 MB for the first
    # eleven minutes and 230 for 45, in the server's own memory (#2936)
    for i in range(0, n, 4096):
        check_cancelled(cancel)     # the yield polling point, as above
        x = pcm[i * win: min(n, i + 4096) * win].astype(np.float32).reshape(-1, win) / 32768.0
        db = 20 * np.log10(np.sqrt(np.mean(x * x, axis=1) + 1e-12))
        out[i:i + 4096] = np.clip(np.round(db + 100), 0, 100).astype(np.uint8)
    return out


def fingerprint(pcm: np.ndarray, offset: float, algo: str,
                fpcalc: Optional[str],
                cancel: Optional[threading.Event] = None) -> Optional[Print]:
    """the region's fingerprint and envelope, in the job's algorithm
    only. chromaprint that fpcalc can't produce is a failure, not a
    quiet fall back to the built-in algorithm (see the module docstring)."""
    if pcm.size < RATE * 3:
        return None
    env = envelope(pcm, cancel=cancel)
    if algo == "chromaprint":
        fp = chromaprint(fpcalc, pcm) if fpcalc else None
        if fp is None or fp.size <= 8:
            raise MarkersError("fpcalc couldn't fingerprint this audio")
        return Print(fp, offset, STEP, "chromaprint", env)
    fp = own_fingerprint(pcm, cancel=cancel)
    if fp.size < 8:
        return None
    return Print(fp, offset, STEP, "soulsync", env)


_PCM_BLOCK_SAMPLES = 262144     # 0.5 MB of s16le per streamed block


def _pcm_blocks(ffmpeg: str, source: str, cancel: Optional[threading.Event] = None,
                stats: Optional[Dict[str, int]] = None):
    """the decode of the whole soundtrack, streamed: yields mono pcm
    blocks of at most ``_PCM_BLOCK_SAMPLES`` samples, the way the
    server's ``audio._pcm_blocks`` streams its decode through a pipe —
    a whole episode never sits in memory (the whole-file decode this
    replaces peaked past 500 MB on a 3h soundtrack: the pcm bytes, the
    ndarray and the chromaprint copy all at once). the decode process
    is registered with the tracker, so a yield's kill ends it, and the
    cancellation flag is polled between blocks. ``stats["samples"]``
    counts what was yielded."""
    cmd = _decode_command(ffmpeg, source, 0.0, None, RATE)
    proc = subprocess.Popen(  # noqa: S603 - our own argv, no shell
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
    _tracker.register(proc)
    leftover = b""
    total = 0
    deadline = time.monotonic() + 3600.0     # decode()'s old timeout, kept
    try:
        while True:
            check_cancelled(cancel)
            if time.monotonic() > deadline:
                raise RuntimeError("ffmpeg took too long decoding the soundtrack")
            raw = proc.stdout.read(_PCM_BLOCK_SAMPLES * 2) if proc.stdout else b""
            if not raw:
                break
            raw = leftover + raw
            even = len(raw) // 2 * 2
            leftover = raw[even:]
            if even:
                block = np.frombuffer(raw[:even], dtype="<i2").copy()
                total += block.size
                if stats is not None:
                    stats["samples"] = total
                yield block
    except BaseException:
        proc.kill()
        raise
    finally:
        _tracker.unregister(proc)
    err = proc.stderr.read() if proc.stderr else b""
    if proc.wait() != 0 and total == 0:
        raise RuntimeError((err or b"").decode("utf-8", "replace")[-300:] or "ffmpeg failed")


def _fingerprint_segments(blocks, cancel: Optional[threading.Event] = None):
    """re-cut streamed pcm blocks into own_fingerprint's segments:
    a segment of ``_FRAME + 511 * HOP`` samples starting every
    ``512 * HOP``, exactly the slices the whole-file path hands
    ``_from_blocks`` — so the streamed fingerprint is the whole-file
    fingerprint, value for value. only one segment and one block are
    ever held."""
    width = _FRAME + 511 * HOP
    step = 512 * HOP
    buf = np.zeros(0, dtype="<i2")
    for block in blocks:
        check_cancelled(cancel)
        buf = np.concatenate([buf, block]) if buf.size else block
        while buf.size >= width:
            yield buf[:width]
            buf = buf[step:]
    if buf.size:
        yield buf


def _recap_chromaprint(ffmpeg: str, source: str, fpcalc: Optional[str],
                       cancel: Optional[threading.Event] = None) -> Optional[Print]:
    """the chromaprint body print, streamed: the decode's blocks are
    fed to fpcalc's stdin as they arrive, so neither the pcm nor a
    copy of it is ever held whole. fpcalc's -length is a cap, so it is
    given the probed duration with margin (the whole-file path sized
    it from the pcm it held)."""
    if not fpcalc:
        raise MarkersError("fpcalc couldn't fingerprint this audio")
    duration = probe_duration(_ffprobe_for(ffmpeg), source)
    seconds = int(duration) + 5 if duration else 36000
    cmd = low_priority() + [fpcalc, "-raw", "-rate", str(RATE), "-channels", "1",
                            "-format", "s16le", "-length", str(seconds), "-"]
    proc = subprocess.Popen(  # noqa: S603 - our own argv, no shell
        cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    _tracker.register(proc)
    stats: Dict[str, int] = {}
    try:
        for block in _pcm_blocks(ffmpeg, source, cancel=cancel, stats=stats):
            check_cancelled(cancel)
            proc.stdin.write(block.astype("<i2", copy=False).tobytes())
        proc.stdin.close()
        out = proc.stdout.read() if proc.stdout else b""
        proc.wait()
    except OSError as exc:      # fpcalc died mid-feed (a broken pipe)
        proc.kill()
        raise MarkersError("fpcalc couldn't fingerprint this audio") from exc
    except BaseException:
        proc.kill()
        raise
    finally:
        _tracker.unregister(proc)
    if stats.get("samples", 0) < RATE * 3:
        return None
    fp = _parse_chromaprint(out)
    if fp is None or fp.size <= 8:
        raise MarkersError("fpcalc couldn't fingerprint this audio")
    return Print(fp, 0.0, STEP, "chromaprint")


def recap_print(ffmpeg: str, source: str, algo: str, fpcalc: Optional[str],
                cancel: Optional[threading.Event] = None) -> Optional[Print]:
    """the whole soundtrack's fingerprint, for recaps. no envelope.

    the decode is streamed in blocks (``_pcm_blocks``, the server's
    own shape), so the pcm held is a block and a fingerprint segment
    however long the soundtrack runs; ``_from_blocks`` still
    accumulates a per-frame energies list (about 8 MB per hour of
    audio), so peak memory is the blocks and the segment plus that
    list. the fingerprint math — and so the fingerprint — is the
    whole-file path's, value for value."""
    if algo == "chromaprint":
        return _recap_chromaprint(ffmpeg, source, fpcalc, cancel=cancel)
    stats: Dict[str, int] = {}
    fp = _from_blocks(
        _fingerprint_segments(_pcm_blocks(ffmpeg, source, cancel=cancel, stats=stats),
                              cancel=cancel),
        RATE, cancel=cancel)
    if stats.get("samples", 0) < RATE * 3:
        return None
    if fp.size < 8:
        return None
    return Print(fp, 0.0, STEP, "soulsync")


# ── copied from SoulSync core/video/markers/edl.py ──────────────────────

def head_window(duration: Optional[float]) -> float:
    """where an intro can start: the first quarter, at most ten minutes"""
    if not duration or duration <= 0:
        return 600.0
    return min(600.0, duration * 0.25)


# ── copied from SoulSync core/video/markers/service.py ──────────────────

def probe_duration(ffprobe: str, source: str) -> Optional[float]:
    try:
        out = _tracker.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", source],
            timeout=60).stdout.decode("utf-8", "replace").strip()
        v = float(out.splitlines()[0]) if out else 0.0
        return v if v > 0 else None
    except (OSError, ValueError, subprocess.SubprocessError, IndexError):
        return None


def _ffprobe_for(ffmpeg: str) -> str:
    """ffprobe sits beside ffmpeg in every build we ship or find
    (SoulSync core/player/transcode.py: ffprobe_for)."""
    folder, name = os.path.split(ffmpeg)
    probe = name.lower().replace("ffmpeg", "ffprobe")
    return os.path.join(folder, probe) if folder else probe


# ── copied from SoulSync core/video/markers/visual.py ───────────────────

W, H = 64, 36
_PTS = re.compile(r"pts_time:\s*(-?[\d.]+)")


@dataclass
class Frame:
    t: float
    mean: float
    std: float
    dark: float      # share of pixels under 40
    bright: float    # share of pixels over 150

    @property
    def black(self) -> bool:
        return self.mean < 16 and self.bright < 0.002

    @property
    def credits_like(self) -> bool:
        if self.black:
            return True
        if self.dark >= 0.78 and self.bright <= 0.18:
            return True              # text on black, a roll or a card
        return self.std < 7.0        # a plain card (any colour, low detail)


def frame_features(pixels: np.ndarray, t: float) -> Frame:
    px = pixels.astype(np.float32)
    return Frame(t, float(px.mean()), float(px.std()), float((px < 40).mean()),
                 float((px > 150).mean()))


def scan(ffmpeg: str, source: str, start: float, length: float, keyframes_only: bool = True,
         timeout: float = 900) -> List[Frame]:
    """the frames of [start, start + length), small and grey, with their times"""
    cmd = low_priority() + [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "info", "-threads", "1"]
    if keyframes_only:
        cmd += ["-skip_frame", "nokey"]
    cmd += ["-ss", f"{max(0.0, start):.3f}", "-t", f"{length:.3f}", "-copyts", "-i", source,
            "-map", "0:v:0", "-an", "-sn", "-dn",
            "-vf", f"scale={W}:{H},format=gray,showinfo", "-fps_mode", "passthrough",
            "-f", "rawvideo", "pipe:1"]
    res = _tracker.run(cmd, timeout=timeout)
    if res.returncode != 0 and not res.stdout:
        raise RuntimeError((res.stderr or b"").decode("utf-8", "replace")[-300:] or "ffmpeg failed")
    times = [float(x) for x in _PTS.findall(res.stderr.decode("utf-8", "replace"))]
    size = W * H
    n = min(len(times), len(res.stdout) // size)
    raw = np.frombuffer(res.stdout, count=n * size, dtype=np.uint8).reshape(n, size)
    return _frames(raw, times)


def _frames(raw: np.ndarray, times: List[float]) -> List[Frame]:
    """Reduce up to 128 frames together, retaining float32 mean and std."""
    frames = []
    for start in range(0, len(raw), 128):
        px = raw[start:start + 128].astype(np.float32)
        values = (px.mean(axis=1), px.std(axis=1), (px < 40).mean(axis=1), (px > 150).mean(axis=1))
        frames.extend(Frame(times[start + i], float(m), float(s), float(d), float(b))
                      for i, (m, s, d, b) in enumerate(zip(*values, strict=True)))
    return frames


@dataclass
class Block:
    start: float
    end: float
    frames: int
    like: int

    @property
    def length(self) -> float:
        return self.end - self.start


def blocks(frames: List[Frame], max_gap: float = 12.0) -> List[Block]:
    """runs of credit-like frames; one odd frame inside a run (a logo, a
    bright card) doesn't break it"""
    out: List[Block] = []
    cur: Optional[Block] = None
    misses = 0
    last_like_t = None
    for f in frames:
        if f.credits_like:
            if cur is not None and last_like_t is not None and f.t - last_like_t <= max_gap and misses <= 1:
                cur.end = f.t
                cur.frames += 1 + misses
                cur.like += 1
            else:
                if cur is not None:
                    out.append(cur)
                cur = Block(f.t, f.t, 1, 1)
            misses = 0
            last_like_t = f.t
        else:
            misses += 1
            if cur is not None and misses > 1:
                out.append(cur)
                cur = None
    if cur is not None:
        out.append(cur)
    # a block reaches until the next frame after its last one
    times = [f.t for f in frames]
    for b in out:
        later = [t for t in times if t > b.end]
        b.end = later[0] if later else b.end
    return out


def find_credits(frames: List[Frame], duration: float, is_movie: bool) -> Optional[Dict[str, Any]]:
    """{start, end, post_credits?, confidence} or None"""
    if not frames or not duration:
        return None
    min_len = 30.0 if is_movie else 15.0
    scene_max = 300.0 if is_movie else 150.0
    end_of_file = max(duration, frames[-1].t)
    bs = [b for b in blocks(frames) if b.length >= 4.0]
    if not bs:
        return None
    last = bs[-1]
    post = None
    if last.end >= end_of_file - 25.0:
        main = last
        # walk back over short breaks (a logo) and one scene between two blocks
        i = len(bs) - 2
        while i >= 0:
            prev = bs[i]
            gap = main.start - prev.end
            if gap <= 20.0:
                main = Block(prev.start, main.end, prev.frames + main.frames, prev.like + main.like)
                i -= 1
                continue
            if post is None and gap <= scene_max and prev.length >= min_len and gap >= 5.0:
                post = (prev.end, main.start)
                main = Block(prev.start, main.end, prev.frames + main.frames, prev.like + main.like)
                i -= 1
                continue
            break
        if post is not None:
            # the credits are the block before the scene; the scene ends at the later block
            credits = Block(main.start, post[0], 0, 0)
        else:
            credits = main
    elif last.length >= min_len and 5.0 <= end_of_file - last.end <= scene_max:
        credits = last
        post = (last.end, end_of_file)
    else:
        return None
    if credits.length < min_len:
        return None
    if credits.start < duration * (0.6 if is_movie else 0.55):
        return None
    span = [f for f in frames if credits.start <= f.t < credits.end]
    share = (sum(1 for f in span if f.credits_like) / len(span)) if span else 0.0
    if share < 0.8:
        return None
    conf = 0.55 + 0.3 * min(1.0, credits.length / 90.0) + (0.1 if share > 0.95 else 0.0)
    out: Dict[str, Any] = {"start": round(credits.start, 3),
                           "end": round(post[0] if post else end_of_file, 3),
                           "confidence": round(min(conf, 0.9), 2)}
    if post:
        out["post_credits"] = [round(post[0], 3), round(post[1], 3)]
    return out


def sharpen(frames: List[Frame], near: float) -> Optional[float]:
    """the first frame (of every frame around ``near``) from which the
    picture stays credit-like; the fade to black before it if there is one"""
    if not frames:
        return None
    like = [f.credits_like for f in frames]
    # the earliest frame after which at least 90% of what's left is credit-like
    best = None
    for i in range(len(frames)):
        rest = like[i:]
        if rest and like[i] and sum(rest) / len(rest) >= 0.9:
            best = i
            break
    if best is None:
        return None
    # walk back over a fade (black frames just before)
    while best > 0 and frames[best - 1].black:
        best -= 1
    t = frames[best].t
    return round(t, 3) if abs(t - near) <= 10 else None


# ── the handler ─────────────────────────────────────────────────────────

def _b64(arr: np.ndarray, dtype: str) -> str:
    """a print blob the way the server's markers store keeps it: the raw
    little-endian array, base64'd (audio.to_blob's shape)."""
    return base64.b64encode(np.asarray(arr).astype(dtype).tobytes()).decode("ascii")


def _print_payload(p: Optional[Print], *, body: bool = False) -> Optional[Dict[str, Any]]:
    if p is None:
        return None
    if body:
        # the server's _validate_markers_result requires a numeric
        # offset on *every* region, the body print included (its local
        # Print carries offset 0.0) — dropping it here got every recaps
        # result rejected by the real server
        return {"fp_b64": _b64(p.fp, "<u4"), "offset": p.offset}
    return {"fp_b64": _b64(p.fp, "<u4"),
            "env_b64": _b64(p.env, "u1") if p.env is not None else None,
            "offset": p.offset}


def run_markers(job: dict[str, Any], source: str,
                cancel: Optional[threading.Event] = None) -> dict[str, Any]:
    """the job's result payload: ``{markers: {duration, algo, prints,
    visual}}`` for the file at ``source`` (the input proxy's URL).

    the window math is service.analyze's: head = 0..min(duration,
    head_window + 150s), tail = the last min(420s, 25%), body = the
    whole file, only when the job asks for recaps — and, exactly as
    there, prints are computed only for non-movies (a movie job is the
    visual scan alone) and a file under 60s (or of unprobeable length)
    fails the job. the job's ``is_movie`` param (absent is an episode,
    as on the server) drives the credits scan the way
    service.analyze's ``ctx.is_movie`` does: its span and the flag
    handed to ``find_credits``."""
    params = job.get("params") or {}
    is_movie = bool(params.get("is_movie"))
    algo = str(params.get("algo") or "soulsync")
    if algo not in ("chromaprint", "soulsync"):
        raise MarkersError(f"unknown fingerprint algorithm: {algo!r}")
    fpcalc = fpcalc_path()
    if algo == "chromaprint" and not fpcalc:
        # fail fast, before a byte is decoded: this machine cannot do
        # the job as specified, and no other algorithm may stand in
        raise MarkersError("this job needs the chromaprint algorithm, but fpcalc is not installed "
                           "on this worker")
    recaps = bool(params.get("recaps"))
    ffmpeg = ffmpeg_path() or "ffmpeg"
    duration = probe_duration(_ffprobe_for(ffmpeg), source)
    if not duration:
        raise MarkersError("couldn't tell how long the file is")
    if duration < 60.0:
        # service.analyze refuses these too: under a minute there is
        # nothing to fingerprint or scan, and the local path fails the
        # job rather than storing prints of a fragment
        raise MarkersError(
            f"the file is too short for markers analysis ({duration:.1f}s; "
            "the local path needs at least 60s)")
    prints: Dict[str, Optional[Print]] = {"head": None, "tail": None, "body": None}
    if not is_movie:
        # service.analyze computes prints only for non-movies; a movie
        # job is the visual scan alone, its prints all null
        head_len = min(duration, head_window(duration) + 150.0)
        prints["head"] = fingerprint(decode(ffmpeg, source, 0.0, head_len), 0.0, algo, fpcalc,
                                     cancel=cancel)
        tail_len = min(420.0, duration * 0.25)
        t0 = max(0.0, duration - tail_len)
        prints["tail"] = fingerprint(decode(ffmpeg, source, t0, tail_len), t0, algo, fpcalc,
                                     cancel=cancel)
        if recaps:
            prints["body"] = recap_print(ffmpeg, source, algo, fpcalc, cancel=cancel)
    visual = None
    span = min(900.0 if is_movie else 420.0, duration * 0.4)
    if span > 0:
        frames = scan(ffmpeg, source, duration - span, span + 5, keyframes_only=True)
        visual = find_credits(frames, duration, is_movie)
        if visual:
            try:
                near = float(visual["start"])
                fine = scan(ffmpeg, source, near - 8.0, 12.0, keyframes_only=False, timeout=300)
                sharp = sharpen(fine, near)
                if sharp is not None:
                    visual["start"] = sharp
                    visual["sharpened"] = True
            except Exception:  # noqa: BLE001 - the keyframe answer stands
                pass
    made = prints["head"] or prints["tail"] or prints["body"]
    return {"markers": {
        "duration": round(duration, 3),
        "algo": made.algo if made else None,
        "prints": {
            "head": _print_payload(prints["head"]),
            "tail": _print_payload(prints["tail"]),
            "body": _print_payload(prints["body"], body=True),
        },
        "visual": visual,
    }}
