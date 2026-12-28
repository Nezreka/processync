"""yielding a running job: the local governor kills the analysis child
through analysis_runner.kill_current, the waiting analyze() must raise
(not retry the song as if it had crashed), and the machinery must be
clean for the next song."""

import threading
import time

import pytest

from processync import analysis_runner
from processync.analysis import isolated

isolated.NEEDS_MB = 64  # see test_roundtrip.py: deployment policy, tight test box


@pytest.fixture()
def song(tmp_path):
    import math
    import struct
    import wave
    path = tmp_path / "long.wav"
    rate = 22050
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"".join(
            struct.pack("<h", int(12000 * math.sin(2 * math.pi * 440.0 * i / rate)))
            for i in range(rate * 60)))
    return str(path)


def test_kill_current_yields_and_recovers(song):
    # a cold child, so the kill lands while it is still starting its song
    # (a warm child can finish a plain sine faster than the sleep below)
    isolated.shutdown()
    box: dict = {}

    def work():
        try:
            analysis_runner.analyze_file(song)
            box["outcome"] = "completed"
        except Exception as exc:  # noqa: BLE001 - the outcome is the assertion's subject
            box["outcome"] = f"error: {type(exc).__name__}"

    thread = threading.Thread(target=work)
    thread.start()
    time.sleep(1.0)
    analysis_runner.kill_current()
    thread.join(timeout=30)
    assert not thread.is_alive()
    assert box["outcome"] == "error: AnalysisError"

    result, blob = analysis_runner.analyze_file(song)
    assert result["feature_version"] == 3
    assert len(blob) == len(result["features"]) * 4
    isolated.shutdown()
