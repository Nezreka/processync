"""the loudness handler: one local audio file in, its integrated
loudness and true peak out.

the measurement is SoulSync's own (``core/replaygain.py``:
``measure_loudness`` + ``_parse_ebur128`` + ``_low_priority_prefix``,
copied — see ``processync/analysis/PROVENANCE.md``). the worker reports
only the two scalars; the server derives the ReplayGain gains from
them, the way it derives them from its own measurements.

the run goes through a tracked ffmpeg, so ``kill_current()`` ends it:
that is how the local governor yields the job.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import threading
from typing import Any, Dict, Optional

from processync.procutil import ProcessTracker, check_cancelled

_tracker = ProcessTracker()


class LoudnessError(RuntimeError):
    """ffmpeg couldn't measure this file (it said why)."""


def kill_current() -> None:
    """end the measurement in flight, wherever it is. safe to call when
    nothing is running."""
    _tracker.kill_all()


# ── copied from SoulSync core/replaygain.py ─────────────────────────────

def _parse_ebur128(stderr: str) -> Optional[Dict[str, float]]:
    """the Summary block's integrated loudness, true peak and loudness range"""

    # ebur128 emits two kinds of output:
    #   (a) Per-window progress lines like
    #       "[Parsed_ebur128_0 @ ...] t: 0.5 ... I: -70.0 LUFS ..."
    #       — the "I:" here is the PARTIAL integrated loudness up to that
    #       window. The very first window of nearly any track is silent
    #       (intro fade-in / encoder padding) and reads ~-70 LUFS.
    #   (b) A final "Summary:" block like:
    #         Summary:
    #           Integrated loudness:
    #             I:         -14.3 LUFS
    #           ...
    #           True peak:
    #             Peak:        -0.4 dBFS
    #
    # The OLD code used ``re.search('I:\\s+...')`` which returned the FIRST
    # match — i.e. the first per-window partial reading. For nearly every
    # track that came back as ~-70 LUFS, producing gain = -18 - (-70) =
    # +52.00 dB on EVERY track. (User report: "all tracks seem to get
    # the same track_gain ... +52.00 dB".)
    #
    # Fix: anchor parsing to the Summary block so we always read the
    # final integrated value, never a per-window partial.
    summary_idx = stderr.rfind('Summary:')
    if summary_idx >= 0:
        summary_block = stderr[summary_idx:]
        lufs_values = re.findall(r'I:\s+([-\d.]+)\s+LUFS', summary_block)
        peak_matches = re.findall(r'Peak:\s+([-\d.]+)\s+dBFS', summary_block)
    else:
        # No Summary block in the output (truncated / unexpected ffmpeg
        # version). Defensive fallback to the LAST per-window reading,
        # which is at least closer to the final integrated value than
        # the first window (which is always silence).
        lufs_values = re.findall(r'I:\s+([-\d.]+)\s+LUFS', stderr)
        peak_matches = re.findall(r'Peak:\s+([-\d.]+)\s+dBFS', stderr)

    if not lufs_values:
        return None

    integrated_lufs = float(lufs_values[-1])

    if peak_matches:
        true_peak_dbfs = max(float(v) for v in peak_matches)
    else:
        # Fall back to 0 dBFS peak if not available
        true_peak_dbfs = 0.0

    lra = None
    if summary_idx >= 0:
        lra_values = re.findall(r'LRA:\s+([-\d.]+)\s+LU\b', stderr[summary_idx:])
        if lra_values:
            lra = float(lra_values[0])
    return {'integrated_lufs': integrated_lufs, 'true_peak_db': true_peak_dbfs, 'lra': lra}


def _low_priority_prefix() -> list:
    """nice 19 and idle io where the box has them: a background measurement
    never competes with playback, a scan or an import"""
    import os
    if os.name != 'posix':
        return []
    prefix = []
    if shutil.which('ionice'):
        prefix += ['ionice', '-c3']
    if shutil.which('nice'):
        prefix += ['nice', '-n', '19']
    return prefix


def measure_loudness(file_path: str, *, audio_stream: Optional[int] = None,
                     timeout: float = 120, low_priority: bool = True) -> Dict[str, Optional[float]]:
    """ebur128 on one audio stream of a file: one thread, no video
    decoded, low priority. ``audio_stream`` picks the nth audio stream;
    None takes ffmpeg's pick. returns {integrated_lufs, true_peak_db,
    lra}. raises like the original: FileNotFoundError when ffmpeg is
    missing, RuntimeError on failure — silence (≤−69 LUFS) included.

    adaptation: SoulSync runs ffmpeg through its background governor
    (core/background_work); here the tracked runner above stands in, so
    a local yield can kill the process."""
    cmd = (_low_priority_prefix() if low_priority else []) + [
        'ffmpeg', '-nostdin', '-hide_banner', '-v', 'info', '-threads', '1',
        '-i', file_path, '-vn', '-sn', '-dn',
    ]
    if audio_stream is not None:
        cmd += ['-map', f'0:a:{int(audio_stream)}']
    cmd += ['-filter:a', 'ebur128=peak=true', '-f', 'null', '-']
    try:
        result = _tracker.run(cmd, timeout=timeout)
    except FileNotFoundError as exc:
        raise FileNotFoundError("ffmpeg not found on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("ffmpeg timed out measuring loudness") from exc
    stderr = (result.stderr or b'').decode('utf-8', 'replace')
    parsed = _parse_ebur128(stderr)
    if parsed is None:
        raise RuntimeError(f"ffmpeg couldn't measure this file (exit {result.returncode})")
    # silence reads -70 LUFS: no gain can level it, and +52 dB would be a disaster
    if parsed['integrated_lufs'] <= -69.0:
        raise RuntimeError("the audio is silent")
    return parsed


# ── the handler ─────────────────────────────────────────────────────────

def run_loudness(job: dict[str, Any], path: str,
                 cancel: Optional[threading.Event] = None) -> dict[str, Any]:
    """the job's result payload: ``{loudness: {...}}``, the two scalars
    only — no gains (the server derives those). the measurement itself
    is one tracked ffmpeg (kill_current ends it); the flag is checked
    before it starts."""
    check_cancelled(cancel)
    # echo the job's analyzer version, don't hardcode one: the server
    # asked for a specific analyzer and reads the version back to know
    # what produced the numbers
    raw_version = (job.get("params") or {}).get("analyzer_version", 1)
    try:
        version = int(raw_version)
    except (TypeError, ValueError):
        raise LoudnessError(f"bad analyzer_version: {raw_version!r}") from None
    try:
        parsed = measure_loudness(path)
    except (RuntimeError, FileNotFoundError) as exc:
        raise LoudnessError(str(exc)) from exc
    return {"loudness": {
        "integrated_lufs": parsed["integrated_lufs"],
        "true_peak_db": parsed["true_peak_db"],
        "analyzer_version": version,
    }}
