import json
from pathlib import Path

import pytest

from digest.config import ConfigError, load_config, parse_criteria, parse_settings, parse_sources

from .conftest import VALID_FEEDS, VALID_SETTINGS, write_config


def settings_with(**overrides) -> dict:
    """A copy of the valid settings with ``section.key`` overrides applied."""
    data = json.loads(json.dumps(VALID_SETTINGS))
    for dotted, value in overrides.items():
        section, key = dotted.split(".", 1)
        if value is _REMOVE:
            data[section].pop(key, None)
        else:
            data[section][key] = value
    return data


class _Remove:
    pass


_REMOVE = _Remove()


class TestLoadConfig:
    def test_loads_a_valid_tree(self, config_dir: Path):
        config = load_config(config_dir)
        assert config.settings.ollama.scoring_model == "test-scorer"
        assert config.settings.ollama.summary_model == "test-summarizer"
        assert len(config.sources) == 1
        assert "database internals" in config.criteria

    def test_missing_directory(self, tmp_path: Path):
        with pytest.raises(ConfigError, match="config directory not found"):
            load_config(tmp_path / "nope")

    def test_missing_settings_file(self, tmp_path: Path):
        directory = write_config(tmp_path / "config")
        (directory / "settings.yaml").unlink()
        with pytest.raises(ConfigError, match="settings.yaml: file not found"):
            load_config(directory)

    def test_missing_criteria_file(self, tmp_path: Path):
        directory = write_config(tmp_path / "config")
        (directory / "criteria.md").unlink()
        with pytest.raises(ConfigError, match="criteria.md: file not found"):
            load_config(directory)

    def test_invalid_yaml(self, tmp_path: Path):
        directory = write_config(tmp_path / "config")
        (directory / "feeds.yaml").write_text("sources: [unclosed\n")
        with pytest.raises(ConfigError, match="invalid YAML"):
            load_config(directory)

    def test_all_sources_disabled(self, tmp_path: Path):
        feeds = {"sources": [dict(VALID_FEEDS["sources"][0], enabled=False)]}
        directory = write_config(tmp_path / "config", feeds=feeds)
        with pytest.raises(ConfigError, match="every source is disabled"):
            load_config(directory)

    def test_expands_tilde_in_paths(self, tmp_path: Path):
        directory = write_config(
            tmp_path / "config", settings=settings_with(**{"database.path": "~/x/digest.db"})
        )
        assert "~" not in str(load_config(directory).settings.database_path)


class TestParseSettings:
    def test_rejects_non_mapping(self):
        with pytest.raises(ConfigError, match="expected a mapping"):
            parse_settings(["not", "a", "mapping"])

    def test_missing_section(self):
        data = json.loads(json.dumps(VALID_SETTINGS))
        del data["selection"]
        with pytest.raises(ConfigError, match="selection: section is missing"):
            parse_settings(data)

    def test_missing_key_names_the_key(self):
        with pytest.raises(ConfigError, match=r"ollama\.summary_model: required setting is missing"):
            parse_settings(settings_with(**{"ollama.summary_model": _REMOVE}))

    def test_host_must_be_a_url(self):
        with pytest.raises(ConfigError, match="must start with http"):
            parse_settings(settings_with(**{"ollama.host": "localhost:11434"}))

    def test_host_trailing_slash_is_stripped(self):
        parsed = parse_settings(settings_with(**{"ollama.host": "http://localhost:11434/"}))
        assert parsed.ollama.host == "http://localhost:11434"

    def test_empty_model_name(self):
        with pytest.raises(ConfigError, match="expected a non-empty string"):
            parse_settings(settings_with(**{"ollama.scoring_model": "  "}))

    def test_llm_weight_out_of_range(self):
        with pytest.raises(ConfigError, match=r"llm_weight: must be <= 1"):
            parse_settings(settings_with(**{"selection.llm_weight": 1.5}))

    def test_min_score_out_of_range(self):
        with pytest.raises(ConfigError, match=r"min_score: must be >= 0"):
            parse_settings(settings_with(**{"selection.min_score": -0.1}))

    def test_max_articles_must_be_positive(self):
        with pytest.raises(ConfigError, match=r"max_articles: must be >= 1"):
            parse_settings(settings_with(**{"selection.max_articles": 0}))

    def test_max_articles_rejects_a_float(self):
        with pytest.raises(ConfigError, match="expected an integer"):
            parse_settings(settings_with(**{"selection.max_articles": 2.5}))

    def test_bool_is_not_an_integer(self):
        with pytest.raises(ConfigError, match="expected an integer"):
            parse_settings(settings_with(**{"selection.max_articles": True}))

    def test_unknown_notifier(self):
        with pytest.raises(ConfigError, match="notifier: must be one of"):
            parse_settings(settings_with(**{"notifications.notifier": "telegram"}))

    def test_enabled_must_be_boolean(self):
        with pytest.raises(ConfigError, match="expected true or false"):
            parse_settings(settings_with(**{"notifications.enabled": "yes"}))

    def test_unknown_log_level(self):
        with pytest.raises(ConfigError, match="level: must be one of"):
            parse_settings(settings_with(**{"logging.level": "LOUD"}))

    def test_log_level_is_normalized(self):
        assert parse_settings(settings_with(**{"logging.level": "debug"})).logging.level == "DEBUG"

    def test_learned_weight_complements_llm_weight(self):
        parsed = parse_settings(settings_with(**{"selection.llm_weight": 0.6}))
        assert parsed.selection.learned_weight == pytest.approx(0.4)

    def test_required_models_are_deduplicated(self):
        parsed = parse_settings(
            settings_with(**{"ollama.summary_model": "test-scorer"})
        )
        assert parsed.ollama.required_models == ["test-scorer", "test-embedder"]


class TestParseSources:
    def test_parses_a_source(self):
        sources = parse_sources(VALID_FEEDS)
        assert sources[0].name == "Test Feed"
        assert sources[0].enabled is True
        assert sources[0].tags == ["testing"]

    def test_defaults_tags_and_enabled(self):
        sources = parse_sources(
            {"sources": [{"name": "A", "type": "rss", "url": "https://a.example/feed"}]}
        )
        assert sources[0].tags == []
        assert sources[0].enabled is True

    def test_empty_list_is_rejected(self):
        with pytest.raises(ConfigError, match="non-empty list"):
            parse_sources({"sources": []})

    def test_missing_sources_key(self):
        with pytest.raises(ConfigError, match="non-empty list"):
            parse_sources({})

    def test_unknown_type(self):
        with pytest.raises(ConfigError, match=r"sources\[0\]\.type: must be one of"):
            parse_sources({"sources": [{"name": "A", "type": "gopher", "url": "https://a.example"}]})

    def test_bad_url(self):
        with pytest.raises(ConfigError, match=r"sources\[0\]\.url: must start with http"):
            parse_sources({"sources": [{"name": "A", "type": "rss", "url": "a.example/feed"}]})

    def test_duplicate_names(self):
        entry = {"name": "A", "type": "rss", "url": "https://a.example/feed"}
        with pytest.raises(ConfigError, match="duplicate source name"):
            parse_sources({"sources": [entry, dict(entry)]})

    def test_tags_must_be_strings(self):
        with pytest.raises(ConfigError, match="expected a list of strings"):
            parse_sources(
                {"sources": [{"name": "A", "type": "rss", "url": "https://a.example", "tags": [1]}]}
            )

    def test_index_in_error_points_at_the_bad_entry(self):
        good = {"name": "A", "type": "rss", "url": "https://a.example/feed"}
        bad = {"name": "B", "type": "rss"}
        with pytest.raises(ConfigError, match=r"sources\[1\]\.url"):
            parse_sources({"sources": [good, bad]})


class TestParseCriteria:
    def test_keeps_the_text(self):
        assert parse_criteria("  I like X.  ") == "I like X."

    def test_empty_is_rejected(self):
        with pytest.raises(ConfigError, match="selection rubric"):
            parse_criteria("   \n  ")


class TestSourceUserAgent:
    def test_defaults_to_none(self):
        sources = parse_sources(
            {"sources": [{"name": "A", "type": "rss", "url": "https://a.example/feed"}]}
        )
        assert sources[0].user_agent is None

    def test_is_parsed_and_stripped(self):
        sources = parse_sources(
            {
                "sources": [
                    {
                        "name": "A",
                        "type": "rss",
                        "url": "https://a.example/feed",
                        "user_agent": "  python-httpx/0.28.1  ",
                    }
                ]
            }
        )
        assert sources[0].user_agent == "python-httpx/0.28.1"

    def test_empty_string_is_rejected(self):
        with pytest.raises(ConfigError, match=r"user_agent: expected a non-empty string"):
            parse_sources(
                {
                    "sources": [
                        {"name": "A", "type": "rss", "url": "https://a.example", "user_agent": "  "}
                    ]
                }
            )

    def test_non_string_is_rejected(self):
        with pytest.raises(ConfigError, match="user_agent"):
            parse_sources(
                {
                    "sources": [
                        {"name": "A", "type": "rss", "url": "https://a.example", "user_agent": 7}
                    ]
                }
            )


class TestShippedConfig:
    """The real config/ tree must stay loadable."""

    def test_project_config_loads(self):
        config = load_config(Path(__file__).resolve().parents[1] / "config")
        assert config.sources
        assert config.enabled_sources
        names = [s.name for s in config.sources]
        assert len(names) == len(set(names))


class TestHeadlineOnlyFlag:
    def test_defaults_to_false(self):
        sources = parse_sources(
            {"sources": [{"name": "A", "type": "rss", "url": "https://a.example/feed"}]}
        )
        assert sources[0].headline_only is False

    def test_is_parsed(self):
        sources = parse_sources(
            {
                "sources": [
                    {
                        "name": "A",
                        "type": "rss",
                        "url": "https://a.example/feed",
                        "headline_only": True,
                    }
                ]
            }
        )
        assert sources[0].headline_only is True

    def test_non_boolean_is_rejected(self):
        with pytest.raises(ConfigError, match="headline_only: expected true or false"):
            parse_sources(
                {
                    "sources": [
                        {
                            "name": "A",
                            "type": "rss",
                            "url": "https://a.example",
                            "headline_only": "yes",
                        }
                    ]
                }
            )
