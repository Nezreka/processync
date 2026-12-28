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
