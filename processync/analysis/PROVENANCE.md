# Provenance — the mirrored analysis code

Everything in this folder except the files marked **new** is a **copy of
SoulSync's own code**, mirrored here so a Processync worker runs the exact
analysis SoulSync runs on its server. A fix to the analysis belongs in
SoulSync first; this folder is refreshed from it.

- Source repo: `Nezreka/SoulSync`
- Source commit: `43aec19bab547199f1d7047100dcef9ab6065553` (dev head)
- Copied: 2026-12-27
- Rule: these files are mirrored from SoulSync and refreshed from it.
  Do not develop them here; adapt only imports and entry points, and
  record every adaptation below.

## Copied files

| Here | From SoulSync | Adaptations |
|---|---|---|
| `features.py` | `core/analysis/features.py` | 3 import lines (below) |
| `isolated.py` | `core/analysis/isolated.py` | import lines, child entry point, memory-cap source, `_serve` catalogue (below) |
| `acceleration.py` | `core/acceleration.py` | none — verbatim |
| `memory_guard.py` | `core/diagnostics/memory_guard.py` | none — verbatim |
| `child_processes.py` | `core/child_processes.py` | logging import only |
| `kernel_cache.py` | `core/analysis/kernel_cache.py` | logging import only |
| `memory_return.py` | `core/memory_return.py` | logging import only |
| `without_compiler.py` | `core/analysis/without_compiler.py` | `core.acceleration` → `processync.analysis.acceleration` |
| `sample_read.py` | `core/sample/analyze.py` | only `_blocks`, `_mono_blocks`, `read_mono_frames` copied — the three functions `features._read_wav` needs |

## New files (written for Processync, not copied)

- `_logging.py` — SoulSync's `utils.logging_config.get_logger` over the
  stdlib; the copied files' only logging dependency.
- `proc.py` — the names `isolated.py` takes from SoulSync's
  `core/background_work/proc.py` (exceptions, `MAX_SUSPENDED`,
  `why_paused`). A worker is never governed by the server, so these are
  shapes, not machinery.
- `server_governor.py` — the constants `isolated.py` takes from SoulSync's
  `core/background_work/governor.py` (`MIN_FREE_MEMORY = 0.08`,
  `LOW_MEMORY`), with their SoulSync values. `get_governor()` raises: the
  worker's local governor (`processync/governor.py`) is the only governor.
- `ffmpeg_locator.py` — `ffmpeg_path()` for `features._ffmpeg`, which in
  SoulSync asks the player transcoder. Here: `$PROCESSYNC_FFMPEG`, else
  `ffmpeg` on the PATH.

## Phase 2 handlers (2026-12-28)

The loudness, markers and thumbnails handlers are also copies of
SoulSync's own code, kept beside (not inside) the analysis mirror
because they are job handlers, not analysis: they live at
`processync/loudness_runner.py`, `processync/markers_runner.py` and
`processync/thumbs_runner.py`. Source: SoulSync dev snapshot
`73c468ed` (the `processync-p2-server` snapshot these were copied from).

| Here | From SoulSync | Adaptations |
|---|---|---|
| `loudness_runner.py`: `measure_loudness`, `_parse_ebur128`, `_low_priority_prefix` | `core/replaygain.py` | the background-governor run (`_background_run`) is replaced by the worker's tracked runner (`processync/procutil.py`), so the local governor can kill ffmpeg on a yield; the result keeps only `integrated_lufs` / `true_peak_db` (the server derives the gains) |
| `markers_runner.py`: fingerprint + envelope code | `core/video/markers/audio.py` | `bg_run` → the tracked runner; `fingerprint()` takes the job's algorithm and never falls back from chromaprint to the built-in one (a failed chromaprint is a failed job); `recap_print` streams the decode in blocks (`_pcm_blocks`, the server's own streaming shape) and re-cuts them into the whole-file path's fingerprint segments, so the pcm held is a block and a segment however long the soundtrack runs, though `_from_blocks` still accumulates a per-frame energies list (~8 MB per hour of audio), so peak memory is the blocks and the segment plus that list — same fingerprint math, same fingerprint, value for value (an earlier worker adaptation decoded the whole soundtrack in memory instead; that note is gone because the adaptation is); the matcher half of the file (candidate shifts, runs, refine) is the server's alone and was not copied |
| `markers_runner.py`: `Frame`, `scan`, `blocks`, `find_credits`, `sharpen` | `core/video/markers/visual.py` | `bg_run` → the tracked runner; `features()` renamed `frame_features()` (it collided with nothing here, the rename just keeps the handler's namespace flat) |
| `markers_runner.py`: `head_window` | `core/video/markers/edl.py` | verbatim |
| `markers_runner.py`: `probe_duration`, the analyze window math | `core/video/markers/service.py` | the source is the input proxy's URL, not a local path or a media-server stream; the job doc's `is_movie` flag is honored the way `service.analyze` honors `ctx.is_movie` — the credits scan spans min(900s, duration×0.4) for a movie vs min(420s, duration×0.4) for an episode (absent flag), `find_credits` gets the real flag, prints are computed only for non-movies (a movie's are all null), and the local 60 s duration floor is mirrored (shorter, or unprobeable, fails the job) |
| `markers_runner.py`: `_ffprobe_for` | `core/player/transcode.py` (`ffprobe_for`) | verbatim |
| `thumbs_runner.py`: `_filters` | `core/player/chapter_thumbs.py` | a `width` parameter (the job's params carry it; the original reads its module constant, which is the same 320 the server sends) |
| `thumbs_runner.py`: `_has_filter`, `_can_tonemap` | `core/player/transcode.py` (`has_filter`, `can_tonemap`) | cache globals renamed; the filter probe runs through the worker's tracked runner instead of a bare `subprocess.run`, so a yield can kill it, and it takes the job's cancellation flag |
| `thumbs_runner.py`: `command`, `generate` | `core/video/preview_thumbs.py` | no destination folder / placement / swap-in (the server places the sheets it receives); geometry from the job's params; the run goes through the tracked runner; sheets are returned as paths for upload instead of being renamed into a `.trickplay` folder |

New in Phase 2 (written for Processync, not copied):

- `processync/procutil.py` — the tracked subprocess runner the three
  handlers share; `kill_all()` is their `kill_current()`.

## Adaptations in the copies

Imports of SoulSync modules that were copied here were repointed from
`core.*` / `utils.*` to `processync.analysis.*`. Beyond that:

- `isolated.py`
  - the child is started as `-m processync.analysis.isolated`
    (was `-m core.analysis.isolated`).
  - the analysis memory cap reads `$PROCESSYNC_ANALYSIS_MEMORY_MB`
    (was the server's `background_work.analysis_memory_mb` setting);
    the default (2048 MB) and the floor (512 MB) are unchanged.
  - `_serve`'s catalogue drops SoulSync's `endless` and `blend`
    analyzers — they are not worker job types. An unknown `what` still
    falls back to `features.analyze`, exactly as the original's
    `how.get(...)` default did.
  - analysis is always run ungoverned (`governed=False` from
    `processync/analysis_runner.py`); the governed branches stay in the
    file, inert, so the copy tracks its source.
- `features.py`
  - `_governed` (the server-governor subprocess runner) stays in the
    file, inert: the worker always passes `runner=features._plain`
    through the copied `isolated._serve`, as SoulSync's own child does.
    Its lazy `core.background_work` imports are SoulSync's and would
    only fail if something called it here.
  - `child_processes.py` still stamps children with the
    `SOULSYNC_SERVER_PID` env var name — it is just the owner's pid
    under a borrowed name, and `end_leftovers` is not used here.
