"""stand-in for SoulSync's utils.logging_config.get_logger (see
PROVENANCE.md): the copied modules ask for a logger by name, and the
stdlib is all a worker needs."""

from __future__ import annotations

import logging


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
