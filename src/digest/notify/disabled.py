"""Drops notifications. Used when notifications.enabled is false."""

from __future__ import annotations

import logging
from collections.abc import Sequence

log = logging.getLogger(__name__)


class DisabledNotifier:
    name = "disabled"

    def send(self, messages: Sequence[str]) -> None:
        log.info("Notifications disabled — not sending %d message(s)", len(messages))

    def send_alert(self, text: str) -> None:
        log.info("Notifications disabled — not sending alert: %s", text)
