"""where ffmpeg is, for the copied features.py (see PROVENANCE.md).

SoulSync asks its player transcoder (core/player/transcode.ffmpeg_path);
a worker has no player, so: the PROCESSYNC_FFMPEG env var when set, else
ffmpeg on the PATH, else the plain name and let the OS say no.
"""

from __future__ import annotations

import os
import shutil
from typing import Optional


def ffmpeg_path() -> Optional[str]:
    return os.environ.get("PROCESSYNC_FFMPEG") or shutil.which("ffmpeg") or "ffmpeg"
