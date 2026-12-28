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

from .envfile import expand, load_env
from .taxonomy import Taxonomy, TaxonomyError, parse_taxonomy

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
    # Task prefixes some embedding models expect (nomic-embed-text does).
    embedding_document_prefix: str = ""
    embedding_query_prefix: str = ""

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
class KevSettings:
    enabled: bool = True
    url: str = (
        "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"
    )
    # cisa.gov 403s unrecognised agents; see the CISA source in feeds.yaml.
    user_agent: str | None = "python-httpx/0.28.1"
    # A download with fewer entries than this fraction of the stored catalog is
    # treated as truncated and ignored.
    min_fraction: float = 0.9


@dataclass(frozen=True)
class AnalyticsSettings:
    enabled: bool = True
    classify_model: str | None = None      # defaults to ollama.scoring_model
    classify_text_chars: int = 3000
    backlog_per_run: int = 25              # unclassified older articles per daily run
    cluster_threshold: float = 0.87
    cluster_window_days: int = 7
    dashboard_host: str = "127.0.0.1"
    dashboard_port: int = 8765
    kev: KevSettings = field(default_factory=KevSettings)


@dataclass(frozen=True)
class AttackSettings:
    """The separate cyber attack search (config/attacks.yaml) and its extraction."""

    enabled: bool = True
    run_with_digest: bool = True          # sweep after the daily digest's enrichment
    lookback_hours: int = 72              # attack items older than this are not stored
    extract_model: str | None = None      # defaults to ollama.scoring_model
    extract_text_chars: int = 4000
    max_per_run: int = 150                # articles read for incidents per sweep
    include_digest_articles: bool = True  # also read incident-shaped digest articles
    classify: bool = True                 # classify sweep articles into the taxonomy too
    merge_window_days: int = 45           # same victim within this = same incident


@dataclass(frozen=True)
class Settings:
    ollama: OllamaSettings
    selection: SelectionSettings
    summary: SummarySettings
    fetch: FetchSettings
    notifications: NotificationSettings
    logging: LoggingSettings
    database_path: Path
    analytics: AnalyticsSettings = field(default_factory=AnalyticsSettings)
    attacks: AttackSettings = field(default_factory=AttackSettings)

    @property
    def classify_model(self) -> str:
        return self.analytics.classify_model or self.ollama.scoring_model

    @property
    def extract_model(self) -> str:
        return self.attacks.extract_model or self.ollama.scoring_model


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
    # Keep only the first N items of each fetch (broad search feeds return 100).
    max_items: int | None = None


@dataclass(frozen=True)
class Config:
    settings: Settings
    sources: list[Source]
    criteria: str
    config_dir: Path
    # None when config/taxonomy.yaml is absent: classification is then skipped.
    taxonomy: Taxonomy | None = None
    # The cyber attack search, from config/attacks.yaml; empty when it is absent.
    attack_sources: list[Source] = field(default_factory=list)

    @property
    def enabled_sources(self) -> list[Source]:
        return [s for s in self.sources if s.enabled]

    @property
    def enabled_attack_sources(self) -> list[Source]:
        return [s for s in self.attack_sources if s.enabled]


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


def _load_yaml(path: Path, env: dict[str, str] | None = None) -> Any:
    """Parse a YAML file; with ``env``, ``${NAME}`` placeholders are filled first."""
    if not path.exists():
        raise ConfigError(f"{path}: file not found")
    text = path.read_text()
    if env is not None:
        text = expand(text, env)
    try:
        return yaml.safe_load(text)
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
    embedding_model = _as_str(section, "embedding_model", where)
    is_nomic = embedding_model.startswith("nomic-embed")
    return OllamaSettings(
        host=host.rstrip("/"),
        scoring_model=_as_str(section, "scoring_model", where),
        summary_model=_as_str(section, "summary_model", where),
        embedding_model=embedding_model,
        timeout_seconds=_as_float(section, "timeout_seconds", where, minimum=1),
        max_retries=_as_int(section, "max_retries", where, minimum=0, maximum=10),
        embedding_document_prefix=_optional_str(
            section, "embedding_document_prefix", "search_document: " if is_nomic else ""
        ),
        embedding_query_prefix=_optional_str(
            section, "embedding_query_prefix", "search_query: " if is_nomic else ""
        ),
    )


def _optional_str(section: dict[str, Any], key: str, default: str) -> str:
    value = section.get(key, default)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ConfigError(f"settings.yaml: {key}: expected a string, got {value!r}")
    return value


def _with_default(section: dict[str, Any], key: str, default: Any) -> dict[str, Any]:
    return section if key in section else {**section, key: default}


def _parse_analytics(raw: dict[str, Any]) -> AnalyticsSettings:
    """Optional section; every key has a default so older configs keep working."""
    where = "settings.yaml: analytics"
    section = raw.get("analytics") or {}
    if not isinstance(section, dict):
        raise ConfigError(f"{where}: expected a mapping")
    d = AnalyticsSettings()

    def get(kind, key, default, **bounds):
        return kind(_with_default(section, key, default), key, where, **bounds)

    model = section.get("classify_model")
    if model is not None and (not isinstance(model, str) or not model.strip()):
        raise ConfigError(f"{where}.classify_model: expected a non-empty string")

    kev_raw = section.get("kev") or {}
    if not isinstance(kev_raw, dict):
        raise ConfigError(f"{where}.kev: expected a mapping")
    kd = KevSettings()
    kev_where = f"{where}.kev"
    kev_url = _as_str(_with_default(kev_raw, "url", kd.url), "url", kev_where)
    if not kev_url.startswith(("http://", "https://")):
        raise ConfigError(f"{kev_where}.url: must start with http:// or https://")
    kev_agent = kev_raw.get("user_agent", kd.user_agent)
    if kev_agent is not None and (not isinstance(kev_agent, str) or not kev_agent.strip()):
        raise ConfigError(f"{kev_where}.user_agent: expected a non-empty string or null")
    kev = KevSettings(
        enabled=_as_bool(_with_default(kev_raw, "enabled", kd.enabled), "enabled", kev_where),
        url=kev_url,
        user_agent=kev_agent,
        min_fraction=_as_float(
            _with_default(kev_raw, "min_fraction", kd.min_fraction),
            "min_fraction", kev_where, minimum=0.0, maximum=1.0,
        ),
    )

    return AnalyticsSettings(
        enabled=get(_as_bool, "enabled", d.enabled),
        classify_model=model.strip() if model else None,
        classify_text_chars=get(_as_int, "classify_text_chars", d.classify_text_chars,
                                minimum=200),
        backlog_per_run=get(_as_int, "backlog_per_run", d.backlog_per_run, minimum=0),
        cluster_threshold=get(_as_float, "cluster_threshold", d.cluster_threshold,
                              minimum=0.0, maximum=1.0),
        cluster_window_days=get(_as_int, "cluster_window_days", d.cluster_window_days,
                                minimum=1),
        dashboard_host=get(_as_str, "dashboard_host", d.dashboard_host),
        dashboard_port=get(_as_int, "dashboard_port", d.dashboard_port, minimum=1,
                           maximum=65535),
        kev=kev,
    )


def _parse_attacks(raw: dict[str, Any]) -> AttackSettings:
    """Optional section; every key has a default."""
    where = "settings.yaml: attacks"
    section = raw.get("attacks") or {}
    if not isinstance(section, dict):
        raise ConfigError(f"{where}: expected a mapping")
    d = AttackSettings()

    def get(kind, key, default, **bounds):
        return kind(_with_default(section, key, default), key, where, **bounds)

    model = section.get("extract_model")
    if model is not None and (not isinstance(model, str) or not model.strip()):
        raise ConfigError(f"{where}.extract_model: expected a non-empty string")
    return AttackSettings(
        enabled=get(_as_bool, "enabled", d.enabled),
        run_with_digest=get(_as_bool, "run_with_digest", d.run_with_digest),
        lookback_hours=get(_as_int, "lookback_hours", d.lookback_hours, minimum=1),
        extract_model=model.strip() if model else None,
        extract_text_chars=get(_as_int, "extract_text_chars", d.extract_text_chars,
                               minimum=200),
        max_per_run=get(_as_int, "max_per_run", d.max_per_run, minimum=0),
        include_digest_articles=get(_as_bool, "include_digest_articles",
                                    d.include_digest_articles),
        classify=get(_as_bool, "classify", d.classify),
        merge_window_days=get(_as_int, "merge_window_days", d.merge_window_days, minimum=1,
                              maximum=365),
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
        analytics=_parse_analytics(raw),
        attacks=_parse_attacks(raw),
    )


def parse_sources(raw: Any, filename: str = "feeds.yaml") -> list[Source]:
    """Validate the parsed contents of ``feeds.yaml`` (or ``attacks.yaml``)."""
    raw = _require_mapping(raw, filename)
    entries = raw.get("sources")
    if not isinstance(entries, list) or not entries:
        raise ConfigError(f"{filename}: `sources` must be a non-empty list")

    sources: list[Source] = []
    seen: set[str] = set()
    for index, entry in enumerate(entries):
        where = f"{filename}: sources[{index}]"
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

        max_items = entry.get("max_items")
        if max_items is not None and (
            isinstance(max_items, bool) or not isinstance(max_items, int) or max_items < 1
        ):
            raise ConfigError(f"{where}.max_items: expected a positive integer, got {max_items!r}")

        sources.append(
            Source(
                name=name,
                type=source_type,  # type: ignore[arg-type]
                url=url,
                tags=[t.strip() for t in raw_tags],
                enabled=enabled,
                user_agent=user_agent.strip() if user_agent else None,
                headline_only=headline_only,
                max_items=max_items,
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

    # Personal values (who the reader is, contact addresses) live in a
    # gitignored .env next to the config directory; see .env.example.
    env = load_env(config_dir.parent / ".env")

    settings = parse_settings(_load_yaml(config_dir / "settings.yaml"))
    sources = parse_sources(_load_yaml(config_dir / "feeds.yaml", env))

    criteria_path = config_dir / "criteria.md"
    if not criteria_path.exists():
        raise ConfigError(f"{criteria_path}: file not found")
    criteria = parse_criteria(expand(criteria_path.read_text(), env))

    if not any(s.enabled for s in sources):
        raise ConfigError("feeds.yaml: every source is disabled — nothing to fetch")

    taxonomy = None
    taxonomy_path = config_dir / "taxonomy.yaml"
    if taxonomy_path.exists():
        try:
            taxonomy = parse_taxonomy(_load_yaml(taxonomy_path))
        except TaxonomyError as exc:
            raise ConfigError(str(exc)) from exc

    attack_sources: list[Source] = []
    attacks_path = config_dir / "attacks.yaml"
    if attacks_path.exists():
        attack_sources = parse_sources(_load_yaml(attacks_path, env), "attacks.yaml")
        clashes = sorted({s.name for s in sources} & {s.name for s in attack_sources})
        if clashes:
            raise ConfigError(
                f"attacks.yaml: source name(s) also used in feeds.yaml: {', '.join(clashes)}"
            )

    return Config(
        settings=settings,
        sources=sources,
        criteria=criteria,
        config_dir=config_dir,
        taxonomy=taxonomy,
        attack_sources=attack_sources,
    )
