"""The notifier seam: swap or disable delivery without touching the pipeline."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol


class NotifyError(Exception):
    """Delivery failed."""


class Notifier(Protocol):
    """Anything that can deliver a digest and a failure alert."""

    name: str

    def send(self, messages: Sequence[str]) -> None:
        """Deliver the digest, already split into phone-sized chunks."""
        ...

    def send_alert(self, text: str) -> None:
        """Deliver a short failure alert. Must not raise."""
        ...
