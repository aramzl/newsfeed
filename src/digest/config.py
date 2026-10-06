"""Loading and validation of the files in ``config/``.

Everything the pipeline needs is resolved here once, at startup, so that a bad
config fails with a readable message instead of an AttributeError three modules
deep.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml

SourceType = Literal["rss", "website"]
NotifierName = Literal["imessage", "console", "disabled"]

_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
_NOTIFIERS = {"imessage", "console", "disabled"}
_SOURCE_TYPES = {"rss", "website"}


class ConfigError(Exception):
    """Raised when the configuration is missing, malformed or out of range."""


@dataclass(frozen=True)
class OllamaSettings:
    host: str
    scoring_model: str
    summary_model: str
    embedding_model: str
    timeout_seconds: float
    max_retries: int

    @property
    def required_models(self) -> list[str]:
        """Models that must be pulled before a run can start."""
        seen: list[str] = []
        for model in (self.scoring_model, self.summary_model, self.embedding_model):
            if model not in seen:
                seen.append(model)
        return seen


@dataclass(frozen=True)
class SelectionSettings:
    max_articles: int
    min_score: float
    lookback_hours: int
    llm_weight: float
    min_ratings_for_learning: int
    top_k_similar: int
    few_shot_examples: int

    @property
    def learned_weight(self) -> float:
        return 1.0 - self.llm_weight


@dataclass(frozen=True)
class SummarySettings:
    max_sentences: int
    max_input_chars: int


@dataclass(frozen=True)
class FetchSettings:
    user_agent: str
    timeout_seconds: float
    max_retries: int
    per_host_delay_seconds: float
    max_links_per_website: int


@dataclass(frozen=True)
class NotificationSettings:
    enabled: bool
    notifier: NotifierName
    shortcut_name: str
    payload_path: Path
    max_chars_per_message: int
    message_delay_seconds: float
    alert_on_failure: bool


@dataclass(frozen=True)
class LoggingSettings:
    level: str
    file: Path
    max_bytes: int
    backup_count: int


@dataclass(frozen=True)
class Settings:
    ollama: OllamaSettings
    selection: SelectionSettings
    summary: SummarySettings
    fetch: FetchSettings
    notifications: NotificationSettings
    logging: LoggingSettings
    database_path: Path


@dataclass(frozen=True)
class Source:
    name: str
    type: SourceType
    url: str
    tags: list[str] = field(default_factory=list)
    enabled: bool = True
    # Some hosts reject the default agent (CISA) or demand a contact address
    # (SEC EDGAR). Overrides fetch.user_agent for this source only.
    user_agent: str | None = None
    # For feeds whose links cannot be scraped (Google News search feeds redirect
    # via JavaScript): judge on the headline alone and do not fetch the page.
    headline_only: bool = False


@dataclass(frozen=True)
class Config:
    settings: Settings
    sources: list[Source]
    criteria: str
    config_dir: Path

    @property
    def enabled_sources(self) -> list[Source]:
        return [s for s in self.sources if s.enabled]


# --------------------------------------------------------------------------- #
# primitive readers
# --------------------------------------------------------------------------- #


def _require_mapping(value: Any, where: str) -> dict[str, Any]:
    if value is None:
        raise ConfigError(f"{where}: section is missing")
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: expected a mapping, got {type(value).__name__}")
    return value


def _get(section: dict[str, Any], key: str, where: str) -> Any:
    if key not in section:
        raise ConfigError(f"{where}.{key}: required setting is missing")
    return section[key]


def _as_str(section: dict[str, Any], key: str, where: str) -> str:
    value = _get(section, key, where)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where}.{key}: expected a non-empty string, got {value!r}")
    return value.strip()


def _as_bool(section: dict[str, Any], key: str, where: str) -> bool:
    value = _get(section, key, where)
    if not isinstance(value, bool):
        raise ConfigError(f"{where}.{key}: expected true or false, got {value!r}")
    return value


def _as_int(
    section: dict[str, Any],
    key: str,
    where: str,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    value = _get(section, key, where)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{where}.{key}: expected an integer, got {value!r}")
    if minimum is not None and value < minimum:
        raise ConfigError(f"{where}.{key}: must be >= {minimum}, got {value}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{where}.{key}: must be <= {maximum}, got {value}")
    return value


def _as_float(
    section: dict[str, Any],
    key: str,
    where: str,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float:
    value = _get(section, key, where)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{where}.{key}: expected a number, got {value!r}")
    value = float(value)
    if minimum is not None and value < minimum:
        raise ConfigError(f"{where}.{key}: must be >= {minimum}, got {value}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{where}.{key}: must be <= {maximum}, got {value}")
    return value


def _as_path(section: dict[str, Any], key: str, where: str) -> Path:
    return Path(_as_str(section, key, where)).expanduser()


def _load_yaml(path: Path) -> Any:
    if not path.exists():
        raise ConfigError(f"{path}: file not found")
    try:
        return yaml.safe_load(path.read_text())
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: invalid YAML — {exc}") from exc


# --------------------------------------------------------------------------- #
# section parsers
# --------------------------------------------------------------------------- #


def _parse_ollama(raw: dict[str, Any]) -> OllamaSettings:
    where = "settings.yaml: ollama"
    section = _require_mapping(raw.get("ollama"), where)
    host = _as_str(section, "host", where)
    if not host.startswith(("http://", "https://")):
        raise ConfigError(f"{where}.host: must start with http:// or https://, got {host!r}")
    return OllamaSettings(
        host=host.rstrip("/"),
        scoring_model=_as_str(section, "scoring_model", where),
        summary_model=_as_str(section, "summary_model", where),
        embedding_model=_as_str(section, "embedding_model", where),
        timeout_seconds=_as_float(section, "timeout_seconds", where, minimum=1),
        max_retries=_as_int(section, "max_retries", where, minimum=0, maximum=10),
    )


def _parse_selection(raw: dict[str, Any]) -> SelectionSettings:
    where = "settings.yaml: selection"
    section = _require_mapping(raw.get("selection"), where)
    return SelectionSettings(
        max_articles=_as_int(section, "max_articles", where, minimum=1),
        min_score=_as_float(section, "min_score", where, minimum=0.0, maximum=1.0),
        lookback_hours=_as_int(section, "lookback_hours", where, minimum=1),
        llm_weight=_as_float(section, "llm_weight", where, minimum=0.0, maximum=1.0),
        min_ratings_for_learning=_as_int(section, "min_ratings_for_learning", where, minimum=0),
        top_k_similar=_as_int(section, "top_k_similar", where, minimum=1),
        few_shot_examples=_as_int(section, "few_shot_examples", where, minimum=0),
    )


def _parse_summary(raw: dict[str, Any]) -> SummarySettings:
    where = "settings.yaml: summary"
    section = _require_mapping(raw.get("summary"), where)
    return SummarySettings(
        max_sentences=_as_int(section, "max_sentences", where, minimum=1, maximum=10),
        max_input_chars=_as_int(section, "max_input_chars", where, minimum=500),
    )


def _parse_fetch(raw: dict[str, Any]) -> FetchSettings:
    where = "settings.yaml: fetch"
    section = _require_mapping(raw.get("fetch"), where)
    return FetchSettings(
        user_agent=_as_str(section, "user_agent", where),
        timeout_seconds=_as_float(section, "timeout_seconds", where, minimum=1),
        max_retries=_as_int(section, "max_retries", where, minimum=0, maximum=10),
        per_host_delay_seconds=_as_float(section, "per_host_delay_seconds", where, minimum=0.0),
        max_links_per_website=_as_int(section, "max_links_per_website", where, minimum=1),
    )


def _parse_notifications(raw: dict[str, Any]) -> NotificationSettings:
    where = "settings.yaml: notifications"
    section = _require_mapping(raw.get("notifications"), where)
    notifier = _as_str(section, "notifier", where)
    if notifier not in _NOTIFIERS:
        raise ConfigError(
            f"{where}.notifier: must be one of {sorted(_NOTIFIERS)}, got {notifier!r}"
        )
    return NotificationSettings(
        enabled=_as_bool(section, "enabled", where),
        notifier=notifier,  # type: ignore[arg-type]
        shortcut_name=_as_str(section, "shortcut_name", where),
        payload_path=_as_path(section, "payload_path", where),
        max_chars_per_message=_as_int(section, "max_chars_per_message", where, minimum=200),
        message_delay_seconds=_as_float(section, "message_delay_seconds", where, minimum=0.0),
        alert_on_failure=_as_bool(section, "alert_on_failure", where),
    )


def _parse_logging(raw: dict[str, Any]) -> LoggingSettings:
    where = "settings.yaml: logging"
    section = _require_mapping(raw.get("logging"), where)
    level = _as_str(section, "level", where).upper()
    if level not in _LOG_LEVELS:
        raise ConfigError(f"{where}.level: must be one of {sorted(_LOG_LEVELS)}, got {level!r}")
    return LoggingSettings(
        level=level,
        file=_as_path(section, "file", where),
        max_bytes=_as_int(section, "max_bytes", where, minimum=1024),
        backup_count=_as_int(section, "backup_count", where, minimum=0),
    )


def parse_settings(raw: Any) -> Settings:
    """Validate the parsed contents of ``settings.yaml``."""
    raw = _require_mapping(raw, "settings.yaml")
    database = _require_mapping(raw.get("database"), "settings.yaml: database")
    return Settings(
        ollama=_parse_ollama(raw),
        selection=_parse_selection(raw),
        summary=_parse_summary(raw),
        fetch=_parse_fetch(raw),
        notifications=_parse_notifications(raw),
        logging=_parse_logging(raw),
        database_path=_as_path(database, "path", "settings.yaml: database"),
    )


def parse_sources(raw: Any) -> list[Source]:
    """Validate the parsed contents of ``feeds.yaml``."""
    raw = _require_mapping(raw, "feeds.yaml")
    entries = raw.get("sources")
    if not isinstance(entries, list) or not entries:
        raise ConfigError("feeds.yaml: `sources` must be a non-empty list")

    sources: list[Source] = []
    seen: set[str] = set()
    for index, entry in enumerate(entries):
        where = f"feeds.yaml: sources[{index}]"
        entry = _require_mapping(entry, where)
        name = _as_str(entry, "name", where)
        if name in seen:
            raise ConfigError(f"{where}.name: duplicate source name {name!r}")
        seen.add(name)

        source_type = _as_str(entry, "type", where)
        if source_type not in _SOURCE_TYPES:
            raise ConfigError(
                f"{where}.type: must be one of {sorted(_SOURCE_TYPES)}, got {source_type!r}"
            )

        url = _as_str(entry, "url", where)
        if not url.startswith(("http://", "https://")):
            raise ConfigError(f"{where}.url: must start with http:// or https://, got {url!r}")

        raw_tags = entry.get("tags", [])
        if raw_tags is None:
            raw_tags = []
        if not isinstance(raw_tags, list) or not all(isinstance(t, str) for t in raw_tags):
            raise ConfigError(f"{where}.tags: expected a list of strings, got {raw_tags!r}")

        enabled = entry.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ConfigError(f"{where}.enabled: expected true or false, got {enabled!r}")

        user_agent = entry.get("user_agent")
        if user_agent is not None and (not isinstance(user_agent, str) or not user_agent.strip()):
            raise ConfigError(
                f"{where}.user_agent: expected a non-empty string, got {user_agent!r}"
            )

        headline_only = entry.get("headline_only", False)
        if not isinstance(headline_only, bool):
            raise ConfigError(
                f"{where}.headline_only: expected true or false, got {headline_only!r}"
            )

        sources.append(
            Source(
                name=name,
                type=source_type,  # type: ignore[arg-type]
                url=url,
                tags=[t.strip() for t in raw_tags],
                enabled=enabled,
                user_agent=user_agent.strip() if user_agent else None,
                headline_only=headline_only,
            )
        )
    return sources


def parse_criteria(text: str) -> str:
    """Validate ``criteria.md``: it is free text, but it must say something."""
    stripped = text.strip()
    if not stripped:
        raise ConfigError("criteria.md: file is empty — it is the selection rubric")
    return stripped


def load_config(config_dir: Path) -> Config:
    """Read and validate every file in ``config_dir``.

    Raises :class:`ConfigError` with a message naming the offending file and key.
    """
    config_dir = config_dir.expanduser()
    if not config_dir.is_dir():
        raise ConfigError(f"{config_dir}: config directory not found")

    settings = parse_settings(_load_yaml(config_dir / "settings.yaml"))
    sources = parse_sources(_load_yaml(config_dir / "feeds.yaml"))

    criteria_path = config_dir / "criteria.md"
    if not criteria_path.exists():
        raise ConfigError(f"{criteria_path}: file not found")
    criteria = parse_criteria(criteria_path.read_text())

    if not any(s.enabled for s in sources):
        raise ConfigError("feeds.yaml: every source is disabled — nothing to fetch")

    return Config(settings=settings, sources=sources, criteria=criteria, config_dir=config_dir)
