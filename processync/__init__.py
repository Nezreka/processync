"""Processync — a companion worker for SoulSync.

Pairs to one household SoulSync server, and when this machine is idle,
takes heavy background jobs (song analysis first) off the server's
hands. The server stays the only brain; a worker is extra CPU/GPU and
holds nothing.
"""

__version__ = "0.2.0"
WORKER_VERSION = __version__
