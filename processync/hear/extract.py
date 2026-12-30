"""a song's fingerprint for Hear, with the memory a small machine has.

copied from SoulSync's core/hear/extract.py (PROVENANCE.md). it walks the song
a minute at a time and gives the same bytes as the reference beside it.
"""

from __future__ import annotations

import subprocess
import threading
from typing import List, Optional, Tuple

import numpy as np

from processync.analysis.ffmpeg_locator import ffmpeg_path
from processync.hear import fpv1
from processync.procutil import ProcessTracker, check_cancelled

BLOCK = fpv1.BUCKET_FRAMES * 60          # about a minute
_EDGE = fpv1.PEAK_TIME_RADIUS
_LEAST = fpv1.LOCAL_TIME_RADIUS          # the level around a peak needs this many frames
# MetaSync takes 250,000 landmarks a song, about 70 minutes of music
LONGEST_S = 3600


def _pcm(raw: np.ndarray) -> np.ndarray:
    return raw.astype(np.float32) / 32768.0 if raw.dtype == np.int16 else raw


def landmarks(pcm: np.ndarray, cancel: Optional[threading.Event] = None) -> Tuple[np.ndarray, np.ndarray]:
    """fpv1.extract_landmarks, a block at a time. too short to hear anything in
    it is nothing, not an error"""
    total = 1 + (len(pcm) - fpv1.WINDOW) // fpv1.HOP
    if total < _LEAST:
        return np.empty(0, np.uint32), np.empty(0, np.uint32)
    bins: List[np.ndarray] = []
    frames: List[np.ndarray] = []
    start = 0
    while start < total:
        check_cancelled(cancel)
        # what's left after the last whole block goes with it: a few frames
        # alone have no level of their own to be measured against
        end = total if total - start < BLOCK + _LEAST else start + BLOCK
        a, b = max(0, start - _EDGE), min(total, end + _EDGE)
        mag = fpv1.stft_magnitude(_pcm(pcm[a * fpv1.HOP:(b - 1) * fpv1.HOP + fpv1.WINDOW]))
        peak = fpv1._local_max_mask(mag)[:, start - a:end - a]
        mag = mag[:, start - a:end - a]
        level = fpv1.LOCAL_MEDIAN_MULT * fpv1._local_median(mag)
        peak &= mag > level
        fb, fi = np.nonzero(peak)
        fb, fi = fpv1.select_peaks((fb, fi, mag[peak], level[peak]), end - start)
        bins.append(fb)
        frames.append(fi + start)
        start = end
    return fpv1.landmarks_from_peaks(np.concatenate(bins), np.concatenate(frames))


def decode(path: str, tracker: ProcessTracker, prefix: Optional[list] = None, timeout: float = 600) -> np.ndarray:
    """the file as the 16 bit samples fp v1 is made from. always ffmpeg's: the
    fingerprint is only the same everywhere if the samples are"""
    try:
        res = tracker.run([*(prefix or []), ffmpeg_path(), "-hide_banner", "-loglevel", "error", "-nostdin",
                           "-threads", "1", "-t", str(LONGEST_S), "-i", path, "-map", "0:a:0", "-vn", "-sn", "-dn",
                           "-ac", "1", "-ar", str(fpv1.SAMPLE_RATE), "-f", "s16le", "pipe:1"], timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("ffmpeg took too long to read this song") from exc
    except OSError as exc:
        raise RuntimeError(f"ffmpeg couldn't be started: {exc}") from exc
    out = res.stdout or b""
    if res.returncode != 0 and not out:
        raise RuntimeError((res.stderr or b"").decode("utf-8", "replace")[-300:] or "ffmpeg failed")
    return np.frombuffer(out, dtype="<i2", count=len(out) // 2).astype(np.int16, copy=False)
