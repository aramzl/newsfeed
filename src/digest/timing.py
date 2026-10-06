"""Per-stage timing for one run.

Phase totals alone cannot tell a progressively slowing run (thermal throttling)
from a uniformly slow one (contention), so every sample is kept and the summary
reports the spread as well as the total.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field


@dataclass
class Elapsed:
    """Handle yielded by :meth:`RunTimer.time`, readable after the block."""

    seconds: float = 0.0


@dataclass
class Stage:
    name: str
    samples: list[float] = field(default_factory=list)

    def add(self, seconds: float) -> None:
        self.samples.append(seconds)

    @property
    def count(self) -> int:
        return len(self.samples)

    @property
    def total(self) -> float:
        return sum(self.samples)

    @property
    def mean(self) -> float:
        return self.total / self.count if self.samples else 0.0

    def quantile(self, fraction: float) -> float:
        """Nearest-rank quantile; the sample count here is small."""
        if not self.samples:
            return 0.0
        ordered = sorted(self.samples)
        index = min(len(ordered) - 1, round(fraction * (len(ordered) - 1)))
        return ordered[index]

    @property
    def slowest(self) -> float:
        return max(self.samples) if self.samples else 0.0

    def drift(self) -> float | None:
        """Mean of the last fifth over the mean of the first fifth.

        Above ~1.5 the stage got slower as the run went on, which points at the
        machine rather than the workload.
        """
        if self.count < 10:
            return None
        bucket = max(2, self.count // 5)
        first = self.samples[:bucket]
        last = self.samples[-bucket:]
        head = sum(first) / len(first)
        if head == 0:
            return None
        return (sum(last) / len(last)) / head


class RunTimer:
    """Collects stage timings and renders them for the log and the database."""

    def __init__(self) -> None:
        self._stages: dict[str, Stage] = {}

    def record(self, name: str, seconds: float) -> None:
        self._stages.setdefault(name, Stage(name)).add(seconds)

    @contextmanager
    def time(self, name: str) -> Iterator[Elapsed]:
        """Time a block, recording it under ``name``.

        The yielded handle carries the duration, so the caller can log it
        per item without timing the work twice.
        """
        handle = Elapsed()
        start = time.monotonic()
        try:
            yield handle
        finally:
            handle.seconds = time.monotonic() - start
            self.record(name, handle.seconds)

    @property
    def stages(self) -> list[Stage]:
        return list(self._stages.values())

    def total(self, name: str) -> float:
        stage = self._stages.get(name)
        return stage.total if stage else 0.0

    def summary_lines(self) -> list[str]:
        """A fixed-width table, one row per stage, widest total first."""
        if not self._stages:
            return []
        header = (
            f"{'stage':<14}{'n':>5}{'total':>10}{'mean':>9}"
            f"{'p50':>8}{'p95':>8}{'max':>8}{'drift':>8}"
        )
        rows = [header, "-" * len(header)]
        for stage in sorted(self._stages.values(), key=lambda s: s.total, reverse=True):
            drift = stage.drift()
            rows.append(
                f"{stage.name:<14}{stage.count:>5}"
                f"{_fmt(stage.total):>10}{_fmt(stage.mean):>9}"
                f"{_fmt(stage.quantile(0.5)):>8}{_fmt(stage.quantile(0.95)):>8}"
                f"{_fmt(stage.slowest):>8}"
                f"{(f'{drift:.2f}x' if drift is not None else '-'):>8}"
            )
        return rows

    def as_json(self) -> str:
        """Compact record for the ``runs`` table."""
        return json.dumps(
            {
                stage.name: {
                    "n": stage.count,
                    "total_s": round(stage.total, 2),
                    "mean_s": round(stage.mean, 3),
                    "p95_s": round(stage.quantile(0.95), 3),
                    "max_s": round(stage.slowest, 3),
                    "drift": round(stage.drift(), 2) if stage.drift() is not None else None,
                }
                for stage in self._stages.values()
            },
            sort_keys=True,
        )


def _fmt(seconds: float) -> str:
    if seconds >= 600:
        return f"{seconds / 60:.0f}m"
    if seconds >= 10:
        return f"{seconds:.0f}s"
    return f"{seconds:.2f}s"
