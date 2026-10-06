"""Prints the digest to stdout instead of sending it. Used by --dry-run."""

from __future__ import annotations

import logging
from collections.abc import Sequence

log = logging.getLogger(__name__)


class ConsoleNotifier:
    name = "console"

    def send(self, messages: Sequence[str]) -> None:
        for index, message in enumerate(messages, start=1):
            if len(messages) > 1:
                print(f"\n--- message {index}/{len(messages)} ---")
            print(message)

    def send_alert(self, text: str) -> None:
        print(f"\n--- alert ---\n{text}")
