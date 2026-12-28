"""mono reading for soundfile, copied from SoulSync's core/sample/analyze.py
(see PROVENANCE.md). only the three functions features._read_wav needs."""

from __future__ import annotations

from typing import Any, Tuple
def _blocks(audio, frames, dtype):
    for start in range(0, frames, _BLOCK_FRAMES):
        count = min(_BLOCK_FRAMES, frames - start)
        block = audio.read(count, dtype=dtype, always_2d=True)
        if len(block) != count:
            raise RuntimeError("short audio read")
        yield start, block


def _mono_blocks(audio, frames):
    """Downmix a block at a time so the multichannel track never has to fit."""
    for start, block in _blocks(audio, frames, "float32"):
        if audio.channels == 1:
            mono = block[:, 0]
        elif audio.channels == 2:
            # A vector addition avoids a separate reduction per stereo frame.
            mono = (block[:, 0] + block[:, 1]) * 0.5
        else:
            mono = block.mean(axis=1)
        yield start, mono


def read_mono_frames(audio, frames: int):
    """Read from the current position of an open SoundFile."""
    import numpy as np

    mono = np.empty(frames, dtype=np.float32)
    for start, block in _mono_blocks(audio, frames):
        mono[start:start + len(block)] = block
    return mono
