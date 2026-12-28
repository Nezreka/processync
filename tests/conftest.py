"""test setup: the repo root goes on sys.path, and on PYTHONPATH too —
the analysis child is a fresh interpreter (python -m
processync.analysis.isolated) and inherits the environment.
"""

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
existing = os.environ.get("PYTHONPATH", "")
if str(ROOT) not in existing.split(os.pathsep):
    os.environ["PYTHONPATH"] = str(ROOT) + (os.pathsep + existing if existing else "")
