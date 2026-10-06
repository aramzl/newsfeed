"""Logging configuration: rotating file handler plus console."""

from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler

from .config import LoggingSettings

_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"


def configure_logging(settings: LoggingSettings, *, console_level: str | None = None) -> None:
    """Attach handlers to the root logger. Safe to call once per process.

    ``console_level`` overrides the console verbosity only; the file always logs
    at the configured level so a quiet terminal still leaves a full trace.
    """
    settings.file.parent.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    for handler in list(root.handlers):
        root.removeHandler(handler)

    formatter = logging.Formatter(_FORMAT)

    file_handler = RotatingFileHandler(
        settings.file,
        maxBytes=settings.max_bytes,
        backupCount=settings.backup_count,
        encoding="utf-8",
    )
    file_handler.setLevel(settings.level)
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)

    console = logging.StreamHandler(sys.stderr)
    console.setLevel(console_level or settings.level)
    console.setFormatter(formatter)
    root.addHandler(console)

    # These are chatty at DEBUG and say nothing we need.
    for noisy in ("httpx", "httpcore", "trafilatura", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
