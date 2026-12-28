"""Personal settings in .env and ${NAME} placeholders in the config files."""

from __future__ import annotations

import re
from pathlib import Path

from digest.config import load_config
from digest.envfile import expand, parse_env

ROOT = Path(__file__).resolve().parents[1]


def test_parse_env_handles_quotes_comments_and_export():
    env = parse_env(
        '# comment\n\nDIGEST_READER="a reader"\nexport LABEL=com.example.x  # trailing\n'
        "SINGLE='it is # not a comment'\nnot a line\n"
    )
    assert env == {"DIGEST_READER": "a reader", "LABEL": "com.example.x",
                   "SINGLE": "it is # not a comment"}


def test_expand_with_defaults_and_unknown_names():
    assert expand("for ${R:-someone}", {}) == "for someone"
    assert expand("for ${R:-someone}", {"R": "Ada"}) == "for Ada"
    assert expand("keep ${UNSET_DIGEST_TEST_NAME}", {}) == "keep ${UNSET_DIGEST_TEST_NAME}"


def test_criteria_reads_the_reader_from_dot_env(config_dir):
    (config_dir / "criteria.md").write_text("A digest for ${DIGEST_READER:-a reader}.\n")
    assert load_config(config_dir).criteria == "A digest for a reader."
    (config_dir.parent / ".env").write_text('DIGEST_READER="a security architect"\n')
    assert load_config(config_dir).criteria == "A digest for a security architect."


def test_environment_variables_win_over_dot_env(config_dir, monkeypatch):
    (config_dir / "criteria.md").write_text("For ${DIGEST_READER}.\n")
    (config_dir.parent / ".env").write_text("DIGEST_READER=from-file\n")
    monkeypatch.setenv("DIGEST_READER", "from-env")
    assert load_config(config_dir).criteria == "For from-env."


def test_feeds_can_use_placeholders(config_dir):
    import yaml

    (config_dir.parent / ".env").write_text("SEC_CONTACT_EMAIL=me@example.com\n")
    (config_dir / "feeds.yaml").write_text(yaml.safe_dump({"sources": [{
        "name": "SEC", "type": "rss", "url": "https://feed.example.com/x",
        "user_agent": "news-digest/0.1 (${SEC_CONTACT_EMAIL})"}]}))
    assert load_config(config_dir).sources[0].user_agent == "news-digest/0.1 (me@example.com)"


def test_shipped_files_hold_nothing_personal():
    """The tracked config and launchd template carry placeholders, not values."""
    template = (ROOT / "launchd" / "news-digest.plist.template").read_text()
    assert set(re.findall(r"\{\{(\w+)\}\}", template)) == {
        "LABEL", "PROJECT_DIR", "HOME", "HOUR", "MINUTE"}
    assert "/Users/" not in template
    assert "${DIGEST_READER" in (ROOT / "config" / "criteria.md").read_text()
    example = parse_env((ROOT / ".env.example").read_text())
    assert {"DIGEST_READER", "LAUNCHD_LABEL", "LAUNCHD_HOUR", "LAUNCHD_MINUTE"} <= set(example)
    assert ".env" in (ROOT / ".gitignore").read_text().split()
