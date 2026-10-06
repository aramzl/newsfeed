"""iMessage delivery via a macOS Shortcut.

Adapted from the working integration in the storypark project: the message body
is written to a file on disk and a Shortcut is invoked with `shortcuts run`.
The Shortcut `cat`s that file in a Run Shell Script action and passes the result
to Send Message, so the recipient lives inside the Shortcut and no phone number
or Apple ID is stored here.

The Shortcut must exist before this works — see the README.
"""

from __future__ import annotations

import logging
import subprocess
import time
from collections.abc import Sequence
from pathlib import Path

from .base import NotifyError

log = logging.getLogger(__name__)

SHORTCUT_TIMEOUT_SECONDS = 60

# Messages intermittently refuses a send that follows close behind another with
# "There was a problem with the app"; the same send succeeds moments later.
RETRY_DELAYS_SECONDS = (2.0, 5.0)

# Substrings that mean the Shortcut itself is wrong, so a retry cannot help.
PERMANENT_ERROR_MARKERS = ("find shortcut", "no shortcut", "not found")


class _ShortcutFailure(NotifyError):
    """A failed `shortcuts run`, carrying whether another attempt is worthwhile."""

    def __init__(self, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.retryable = retryable


class IMessageNotifier:
    """Sends each message by writing it to ``payload_path`` and running a Shortcut."""

    name = "imessage"

    def __init__(
        self,
        *,
        shortcut_name: str,
        payload_path: Path,
        delay_seconds: float = 3.0,
    ) -> None:
        self._shortcut_name = shortcut_name
        self._payload_path = payload_path
        self._delay_seconds = delay_seconds

    def _invoke(self) -> None:
        """Run the Shortcut once over whatever is currently in the payload file."""
        try:
            subprocess.run(
                ["shortcuts", "run", self._shortcut_name],
                check=True,
                capture_output=True,
                text=True,
                timeout=SHORTCUT_TIMEOUT_SECONDS,
            )
        except FileNotFoundError as exc:
            raise _ShortcutFailure(
                "`shortcuts` command not found — this notifier needs macOS",
                retryable=False,
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise _ShortcutFailure(
                f"Shortcut {self._shortcut_name!r} timed out after "
                f"{SHORTCUT_TIMEOUT_SECONDS}s",
                retryable=True,
            ) from exc
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or exc.stdout or "").strip()
            permanent = any(
                marker in detail.lower() for marker in PERMANENT_ERROR_MARKERS
            )
            raise _ShortcutFailure(
                f"Shortcut {self._shortcut_name!r} failed (exit {exc.returncode}): {detail}. "
                "Check that it exists in Shortcuts.app and that Messages access is allowed.",
                retryable=not permanent,
            ) from exc

    def _run_shortcut(self, text: str) -> None:
        """Write the payload and run the Shortcut, retrying transient failures."""
        self._payload_path.parent.mkdir(parents=True, exist_ok=True)
        self._payload_path.write_text(text, encoding="utf-8")

        attempts = len(RETRY_DELAYS_SECONDS) + 1
        for attempt in range(1, attempts + 1):
            try:
                self._invoke()
                return
            except _ShortcutFailure as exc:
                if attempt == attempts or not exc.retryable:
                    raise
                delay = RETRY_DELAYS_SECONDS[attempt - 1]
                log.warning(
                    "Shortcut run failed (attempt %d/%d), retrying in %.0fs: %s",
                    attempt,
                    attempts,
                    delay,
                    exc,
                )
                time.sleep(delay)

    def send(self, messages: Sequence[str]) -> None:
        """Send each chunk in order, pausing between them so they arrive in sequence."""
        for index, message in enumerate(messages, start=1):
            log.info("Sending iMessage %d/%d (%d chars)", index, len(messages), len(message))
            self._run_shortcut(message)
            if index < len(messages) and self._delay_seconds > 0:
                time.sleep(self._delay_seconds)

    def send_alert(self, text: str) -> None:
        """Best-effort alert — a failure here is logged, not raised."""
        try:
            self._run_shortcut(text)
            log.info("Sent failure alert via iMessage")
        except NotifyError as exc:
            log.error("Could not send failure alert: %s", exc)
