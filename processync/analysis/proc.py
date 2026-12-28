"""minimal stand-in for the parts of SoulSync's core/background_work/proc.py
that the copied isolated.py names (see PROVENANCE.md).

in SoulSync, proc is the server governor's hand: it runs and pauses child
programs on the server's behalf. a Processync worker is never governed by
the server — its own local governor (processync.governor) decides when
work runs and kills the analysis child to yield — so isolated.analyze is
always called with governed=False and none of this is exercised beyond
existing. the exception classes and the constant keep their SoulSync
shapes so the copied code's branches stay honest if one is ever hit.
"""

from __future__ import annotations

from typing import Any

MAX_SUSPENDED = 15 * 60.0


class Stopped(InterruptedError):
    """the program that owns the child is stopping"""


class Parked(InterruptedError):
    """the child was held too long and is ended; its song waits for another time"""


def why_paused(gov: Any, cost: str) -> str:
    """why the governor holds a job of this cost. a worker has no server
    governor, so there is never a reason."""
    return ""
