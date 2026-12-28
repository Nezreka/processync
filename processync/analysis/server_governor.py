"""minimal stand-in for the names the copied isolated.py takes from
SoulSync's core/background_work/governor.py (see PROVENANCE.md).

the constant values are SoulSync's own (governor.py lines 65-68 at the
base commit). get_governor exists only so a governed call fails loudly:
a Processync worker's analysis is always ungoverned — the worker's local
governor (processync.governor) is the only governor there is.
"""

from __future__ import annotations

from typing import Any

MIN_FREE_MEMORY = 0.08    # share of ram that must stay free for heavy work
LOW_MEMORY = "the server is low on memory"


def get_governor() -> Any:
    raise RuntimeError(
        "a Processync worker has no server governor; "
        "analysis here runs ungoverned under the local governor")
