from digest.timing import RunTimer, Stage


class TestStage:
    def test_aggregates(self):
        s = Stage("x")
        for v in (1.0, 2.0, 3.0):
            s.add(v)
        assert s.count == 3
        assert s.total == 6.0
        assert s.mean == 2.0
        assert s.slowest == 3.0

    def test_quantiles(self):
        s = Stage("x")
        for v in range(1, 101):
            s.add(float(v))
        # Nearest-rank: p50 of 1..100 lands on the 50th or 51st value.
        assert 50.0 <= s.quantile(0.5) <= 51.0
        assert s.quantile(0.95) >= 95.0
        assert s.quantile(0.0) == 1.0
        assert s.quantile(1.0) == 100.0

    def test_empty_stage_is_safe(self):
        s = Stage("x")
        assert (s.count, s.total, s.mean, s.slowest) == (0, 0.0, 0.0, 0.0)
        assert s.quantile(0.5) == 0.0
        assert s.drift() is None

    def test_drift_needs_enough_samples(self):
        s = Stage("x")
        for _ in range(9):
            s.add(1.0)
        assert s.drift() is None

    def test_drift_detects_a_slowdown(self):
        s = Stage("x")
        for _ in range(10):
            s.add(1.0)
        for _ in range(10):
            s.add(4.0)
        assert s.drift() == 4.0

    def test_drift_is_flat_for_a_steady_stage(self):
        s = Stage("x")
        for _ in range(20):
            s.add(2.0)
        assert s.drift() == 1.0


class TestRunTimer:
    def test_time_records_and_reports_elapsed(self):
        timer = RunTimer()
        with timer.time("work") as handle:
            pass
        assert handle.seconds >= 0.0
        assert timer.stages[0].name == "work"
        assert timer.stages[0].count == 1

    def test_records_even_when_the_block_raises(self):
        timer = RunTimer()
        try:
            with timer.time("work"):
                raise ValueError("boom")
        except ValueError:
            pass
        assert timer.total("work") >= 0.0
        assert timer.stages[0].count == 1

    def test_summary_orders_by_total_descending(self):
        timer = RunTimer()
        timer.record("small", 1.0)
        timer.record("big", 100.0)
        rows = timer.summary_lines()
        assert "big" in rows[2]
        assert "small" in rows[3]

    def test_summary_is_empty_without_samples(self):
        assert RunTimer().summary_lines() == []

    def test_json_carries_every_stage(self):
        import json

        timer = RunTimer()
        timer.record("a", 1.0)
        timer.record("b", 2.0)
        data = json.loads(timer.as_json())
        assert set(data) == {"a", "b"}
        assert data["b"]["total_s"] == 2.0

    def test_total_of_an_unknown_stage_is_zero(self):
        assert RunTimer().total("nope") == 0.0
