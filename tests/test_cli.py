from pathlib import Path

import yaml
from typer.testing import CliRunner

from digest import db
from digest.cli import app

from .conftest import write_config

runner = CliRunner()


def invoke(*args):
    return runner.invoke(app, list(args))


def seeded_digest(config_dir: Path) -> str:
    """A database with one run and one rateable digest item."""
    settings = yaml.safe_load((config_dir / "settings.yaml").read_text())
    conn = db.connect(Path(settings["database"]["path"]))
    db.migrate(conn)
    article_id = db.insert_article(
        conn,
        url_normalized="https://example.com/a",
        url_original="https://example.com/a",
        title="A stored article",
        title_fingerprint="fp",
        source_name="Test Feed",
        author=None,
        published_at=None,
        extracted_text="body",
        content_hash="hash",
    )
    run_id = db.start_run(conn)
    db.insert_summary(conn, run_id, article_id, "A stored summary.", "test-summarizer")
    db.insert_digest_item(conn, "ab12", run_id, article_id, 1)
    db.finish_run(conn, run_id, status="success", counts=_Counts(), error_summary=None)
    conn.close()
    return "ab12"


class _Counts:
    fetched = 1
    new = 1
    selected = 1
    summarized = 1


class TestConfigOption:
    """Every command must accept --config; typer options are easy to misplace."""

    def test_status_accepts_config(self, config_dir: Path):
        assert invoke("status", "--config", str(config_dir)).exit_code == 0

    def test_show_accepts_config(self, config_dir: Path):
        seeded_digest(config_dir)
        assert invoke("show", "--config", str(config_dir)).exit_code == 0

    def test_rate_accepts_config(self, config_dir: Path):
        short_id = seeded_digest(config_dir)
        assert invoke("rate", short_id, "good", "--config", str(config_dir)).exit_code == 0

    def test_short_form_is_accepted(self, config_dir: Path):
        assert invoke("status", "-c", str(config_dir)).exit_code == 0


class TestBadConfig:
    def test_missing_directory_exits_two(self, tmp_path: Path):
        result = invoke("status", "--config", str(tmp_path / "absent"))
        assert result.exit_code == 2
        assert "Configuration error" in result.output

    def test_invalid_setting_is_explained(self, tmp_path: Path):
        settings = yaml.safe_load((write_config(tmp_path / "c") / "settings.yaml").read_text())
        settings["selection"]["llm_weight"] = 4
        (tmp_path / "c" / "settings.yaml").write_text(yaml.safe_dump(settings))

        result = invoke("status", "--config", str(tmp_path / "c"))
        assert result.exit_code == 2
        assert "llm_weight" in result.output


class TestStatus:
    def test_reports_an_empty_history(self, config_dir: Path):
        result = invoke("status", "--config", str(config_dir))
        assert "No runs recorded yet." in result.output

    def test_lists_a_run(self, config_dir: Path):
        seeded_digest(config_dir)
        result = invoke("status", "--config", str(config_dir))
        assert "success" in result.output
        assert "Log:" in result.output


class TestShow:
    def test_nothing_to_show(self, config_dir: Path):
        result = invoke("show", "--config", str(config_dir))
        assert result.exit_code == 1
        assert "No digest has been produced yet." in result.output

    def test_renders_a_stored_digest(self, config_dir: Path):
        seeded_digest(config_dir)
        result = invoke("show", "--config", str(config_dir))
        assert "[ab12]" in result.output
        assert "A stored article" in result.output
        assert "A stored summary." in result.output

    def test_rejects_a_bad_date(self, config_dir: Path):
        result = invoke("show", "--date", "02-10-2026", "--config", str(config_dir))
        assert result.exit_code == 2
        assert "expected YYYY-MM-DD" in result.output

    def test_missing_date_is_reported(self, config_dir: Path):
        seeded_digest(config_dir)
        result = invoke("show", "--date", "2020-01-01", "--config", str(config_dir))
        assert result.exit_code == 1
        assert "No digest found" in result.output


class TestRate:
    def test_records_a_rating(self, config_dir: Path):
        short_id = seeded_digest(config_dir)
        result = invoke("rate", short_id, "good", "--config", str(config_dir))
        assert result.exit_code == 0
        assert "Recorded good" in result.output
        assert "learned signal not active yet" in result.output

    def test_unknown_id_exits_two(self, config_dir: Path):
        seeded_digest(config_dir)
        result = invoke("rate", "zzzz", "good", "--config", str(config_dir))
        assert result.exit_code == 2
        assert "no digest item" in result.output

    def test_invalid_rating_exits_two(self, config_dir: Path):
        short_id = seeded_digest(config_dir)
        result = invoke("rate", short_id, "maybe", "--config", str(config_dir))
        assert result.exit_code == 2
        assert "rating must be one of" in result.output

    def test_missing_arguments_explain_the_usage(self, config_dir: Path):
        result = invoke("rate", "--config", str(config_dir))
        assert result.exit_code == 2
        assert "--last" in result.output

    def test_interactive_pass_records_answers(self, config_dir: Path):
        seeded_digest(config_dir)
        result = runner.invoke(
            app, ["rate", "--last", "--config", str(config_dir)], input="g\n"
        )
        assert result.exit_code == 0
        assert "recorded good" in result.output

    def test_interactive_pass_can_skip(self, config_dir: Path):
        seeded_digest(config_dir)
        result = runner.invoke(
            app, ["rate", "--last", "--config", str(config_dir)], input="s\n"
        )
        assert "skipped" in result.output
        assert "0/2 rated" in result.output

    def test_interactive_pass_with_no_digest(self, config_dir: Path):
        result = invoke("rate", "--last", "--config", str(config_dir))
        assert "No digest has been produced yet." in result.output


class TestQuietReports:
    """Report commands print their own output; log lines must not mix in."""

    def test_status_output_has_no_log_lines(self, config_dir: Path):
        seeded_digest(config_dir)
        result = invoke("status", "--config", str(config_dir))
        assert "[INFO]" not in result.output
        assert "Applying migration" not in result.output

    def test_show_output_has_no_log_lines(self, config_dir: Path):
        seeded_digest(config_dir)
        result = invoke("show", "--config", str(config_dir))
        assert "[INFO]" not in result.output

    def test_the_log_file_still_records_the_migration(self, config_dir: Path):
        import yaml

        invoke("status", "--config", str(config_dir))
        log_path = Path(yaml.safe_load((config_dir / "settings.yaml").read_text())["logging"]["file"])
        assert "Applying migration" in log_path.read_text()
