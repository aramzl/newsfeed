"""Notifier construction."""

from __future__ import annotations

import logging

from ..config import NotificationSettings
from .base import Notifier, NotifyError
from .console import ConsoleNotifier
from .disabled import DisabledNotifier
from .imessage import IMessageNotifier

log = logging.getLogger(__name__)

__all__ = [
    "ConsoleNotifier",
    "DisabledNotifier",
    "IMessageNotifier",
    "Notifier",
    "NotifyError",
    "build_notifier",
]


def build_notifier(settings: NotificationSettings, *, force_console: bool = False) -> Notifier:
    """Pick a notifier from config. ``force_console`` implements ``--dry-run``."""
    if force_console:
        return ConsoleNotifier()
    if not settings.enabled or settings.notifier == "disabled":
        return DisabledNotifier()
    if settings.notifier == "console":
        return ConsoleNotifier()
    return IMessageNotifier(
        shortcut_name=settings.shortcut_name,
        payload_path=settings.payload_path,
        delay_seconds=settings.message_delay_seconds,
    )
