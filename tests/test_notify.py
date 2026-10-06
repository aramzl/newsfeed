import subprocess
from pathlib import Path

import pytest

from digest.config import NotificationSettings
from digest.notify import build_notifier
from digest.notify.base import NotifyError
from digest.notify.console import ConsoleNotifier
from digest.notify.disabled import DisabledNotifier
from digest.notify.imessage import IMessageNotifier


def settings(**overrides) -> NotificationSettings:
    base = {
        "enabled": True,
        "notifier": "imessage",
        "shortcut_name": "TestNotify",
        "payload_path": Path("/tmp/news-digest-test.txt"),
        "max_chars_per_message": 1200,
        "message_delay_seconds": 0.0,
        "alert_on_failure": True,
    }
    base.update(overrides)
    return NotificationSettings(**base)


class TestBuildNotifier:
    def test_imessage_by_default(self):
        assert isinstance(build_notifier(settings()), IMessageNotifier)

    def test_dry_run_forces_console(self):
        assert isinstance(build_notifier(settings(), force_console=True), ConsoleNotifier)

    def test_disabled_when_turned_off(self):
        assert isinstance(build_notifier(settings(enabled=False)), DisabledNotifier)

    def test_console_when_configured(self):
        assert isinstance(build_notifier(settings(notifier="console")), ConsoleNotifier)

    def test_disabled_notifier_name(self):
        assert isinstance(build_notifier(settings(notifier="disabled")), DisabledNotifier)


class FakeRun:
    """Stands in for subprocess.run, failing the first ``fail_times`` calls."""

    def __init__(self, fail_times: int = 0, *, stderr: str = "There was a problem with the app.",
                 exc: type[Exception] | None = None) -> None:
        self.calls = 0
        self._fail_times = fail_times
        self._stderr = stderr
        self._exc = exc

    def __call__(self, args, **kwargs):
        self.calls += 1
        if self.calls <= self._fail_times:
            if self._exc is subprocess.TimeoutExpired:
                raise subprocess.TimeoutExpired(args, 60)
            if self._exc is FileNotFoundError:
                raise FileNotFoundError("shortcuts")
            raise subprocess.CalledProcessError(1, args, output="", stderr=self._stderr)
        return subprocess.CompletedProcess(args, 0, "", "")


@pytest.fixture
def notifier(tmp_path: Path) -> IMessageNotifier:
    return IMessageNotifier(
        shortcut_name="TestNotify",
        payload_path=tmp_path / "payload.txt",
        delay_seconds=0.0,
    )


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    """Retry backoff must not slow the suite."""
    monkeypatch.setattr("digest.notify.imessage.time.sleep", lambda _s: None)


class TestIMessageSend:
    def test_writes_the_payload_and_runs_the_shortcut(self, notifier, monkeypatch, tmp_path):
        fake = FakeRun()
        monkeypatch.setattr(subprocess, "run", fake)

        notifier.send(["hello there"])

        assert fake.calls == 1
        assert (tmp_path / "payload.txt").read_text() == "hello there"

    def test_sends_every_chunk_in_order(self, notifier, monkeypatch, tmp_path):
        written: list[str] = []
        original = Path.write_text

        def record(self, text, **kwargs):
            written.append(text)
            return original(self, text, **kwargs)

        monkeypatch.setattr(subprocess, "run", FakeRun())
        monkeypatch.setattr(Path, "write_text", record)

        notifier.send(["first", "second", "third"])
        assert written == ["first", "second", "third"]

    def test_retries_a_transient_failure(self, notifier, monkeypatch):
        """Messages refusing a rapid second send must not lose the message."""
        fake = FakeRun(fail_times=1)
        monkeypatch.setattr(subprocess, "run", fake)

        notifier.send(["hello"])
        assert fake.calls == 2

    def test_retries_twice_before_giving_up(self, notifier, monkeypatch):
        fake = FakeRun(fail_times=99)
        monkeypatch.setattr(subprocess, "run", fake)

        with pytest.raises(NotifyError, match="There was a problem"):
            notifier.send(["hello"])
        assert fake.calls == 3

    def test_a_missing_shortcut_is_not_retried(self, notifier, monkeypatch):
        fake = FakeRun(fail_times=99, stderr="Error: Couldn't find shortcut.")
        monkeypatch.setattr(subprocess, "run", fake)

        with pytest.raises(NotifyError, match="Couldn't find shortcut"):
            notifier.send(["hello"])
        assert fake.calls == 1

    def test_a_missing_shortcuts_binary_is_not_retried(self, notifier, monkeypatch):
        fake = FakeRun(fail_times=99, exc=FileNotFoundError)
        monkeypatch.setattr(subprocess, "run", fake)

        with pytest.raises(NotifyError, match="needs macOS"):
            notifier.send(["hello"])
        assert fake.calls == 1

    def test_a_timeout_is_retried(self, notifier, monkeypatch):
        fake = FakeRun(fail_times=1, exc=subprocess.TimeoutExpired)
        monkeypatch.setattr(subprocess, "run", fake)

        notifier.send(["hello"])
        assert fake.calls == 2

    def test_error_message_names_the_shortcut(self, notifier, monkeypatch):
        monkeypatch.setattr(subprocess, "run", FakeRun(fail_times=99))
        with pytest.raises(NotifyError, match="'TestNotify'"):
            notifier.send(["hello"])


class TestIMessageAlert:
    def test_alert_never_raises(self, notifier, monkeypatch):
        monkeypatch.setattr(subprocess, "run", FakeRun(fail_times=99))
        notifier.send_alert("something broke")  # must not raise

    def test_alert_is_sent(self, notifier, monkeypatch, tmp_path):
        monkeypatch.setattr(subprocess, "run", FakeRun())
        notifier.send_alert("something broke")
        assert (tmp_path / "payload.txt").read_text() == "something broke"


class TestOtherNotifiers:
    def test_console_prints_each_message(self, capsys):
        ConsoleNotifier().send(["one", "two"])
        out = capsys.readouterr().out
        assert "one" in out and "two" in out
        assert "message 1/2" in out

    def test_console_single_message_has_no_header(self, capsys):
        ConsoleNotifier().send(["only"])
        assert "message 1/1" not in capsys.readouterr().out

    def test_disabled_sends_nothing(self, capsys):
        DisabledNotifier().send(["ignored"])
        assert capsys.readouterr().out == ""
