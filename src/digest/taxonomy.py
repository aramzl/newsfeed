"""The classification vocabulary in ``config/taxonomy.yaml``.

Facets are closed vocabularies so that counts on the dashboard mean something:
the model is constrained to these values and anything else is folded into
``other`` (single-valued facets) or dropped (multi-valued facets).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

# Facets the classifier and the dashboard depend on by name.
REQUIRED_FACETS = (
    "domain",
    "article_type",
    "attack_layers",
    "actions",
    "impacts",
    "sectors",
    "severity",
    "exploited_in_wild",
    "patch_available",
)

# Fallback when a single-valued facet comes back with something unknown.
FALLBACK = {
    "domain": "other",
    "article_type": "other",
    "severity": "info",
    "exploited_in_wild": "unknown",
    "patch_available": "unknown",
}

SEVERITY_ORDER = ("info", "low", "medium", "high", "critical")

_SUFFIX_RE = re.compile(
    r"\b(incorporated|inc|corporation|corp|company|co|ltd|limited|llc|plc|gmbh|ag|sa|"
    r"holdings|group)\b\.?$",
    re.IGNORECASE,
)
_NON_WORD_RE = re.compile(r"[^0-9a-z]+")


class TaxonomyError(Exception):
    """The taxonomy file is malformed."""


@dataclass(frozen=True)
class Facet:
    name: str
    description: str
    multi: bool
    values: dict[str, str]  # value -> description

    @property
    def allowed(self) -> list[str]:
        return list(self.values)


@dataclass(frozen=True)
class Taxonomy:
    version: int
    facets: dict[str, Facet]
    aliases: dict[str, str] = field(default_factory=dict)  # entity key -> canonical name

    def facet(self, name: str) -> Facet:
        return self.facets[name]

    @property
    def multi_facets(self) -> list[Facet]:
        return [f for f in self.facets.values() if f.multi]

    @property
    def single_facets(self) -> list[Facet]:
        return [f for f in self.facets.values() if not f.multi]

    def canonical_name(self, name: str) -> tuple[str, str]:
        """``(key, display name)`` for an organization or product name."""
        key = entity_key(name)
        return key, self.aliases.get(key, name.strip())


def entity_key(name: str) -> str:
    """Case-, punctuation- and suffix-insensitive key for an entity name."""
    cleaned = name.strip()
    for _ in range(2):  # "Foo Holdings Inc."
        cleaned = _SUFFIX_RE.sub("", cleaned).strip(" ,.")
    return _NON_WORD_RE.sub(" ", cleaned.lower()).strip()


def parse_taxonomy(raw: Any) -> Taxonomy:
    if not isinstance(raw, dict):
        raise TaxonomyError("taxonomy.yaml: expected a mapping at the top level")
    version = raw.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise TaxonomyError(f"taxonomy.yaml: version must be a positive integer, got {version!r}")

    raw_facets = raw.get("facets")
    if not isinstance(raw_facets, dict):
        raise TaxonomyError("taxonomy.yaml: `facets` must be a mapping")

    facets: dict[str, Facet] = {}
    for name, body in raw_facets.items():
        where = f"taxonomy.yaml: facets.{name}"
        if not isinstance(body, dict):
            raise TaxonomyError(f"{where}: expected a mapping")
        values = body.get("values")
        if not isinstance(values, dict) or not values:
            raise TaxonomyError(f"{where}.values: must be a non-empty mapping")
        multi = body.get("multi", False)
        if not isinstance(multi, bool):
            raise TaxonomyError(f"{where}.multi: expected true or false")
        facets[str(name)] = Facet(
            name=str(name),
            description=str(body.get("description") or ""),
            multi=multi,
            values={str(k): str(v or "") for k, v in values.items()},
        )

    missing = [name for name in REQUIRED_FACETS if name not in facets]
    if missing:
        raise TaxonomyError(f"taxonomy.yaml: missing required facet(s): {', '.join(missing)}")
    for name, fallback in FALLBACK.items():
        if fallback not in facets[name].values:
            raise TaxonomyError(
                f"taxonomy.yaml: facets.{name} must include the value {fallback!r}"
            )
    if list(facets["severity"].values) and set(facets["severity"].values) != set(SEVERITY_ORDER):
        raise TaxonomyError(
            f"taxonomy.yaml: facets.severity values must be exactly {list(SEVERITY_ORDER)}"
        )

    aliases: dict[str, str] = {}
    raw_aliases = raw.get("aliases") or {}
    if not isinstance(raw_aliases, dict):
        raise TaxonomyError("taxonomy.yaml: `aliases` must be a mapping")
    for canonical, spellings in raw_aliases.items():
        canonical = str(canonical).strip()
        aliases[entity_key(canonical)] = canonical
        for spelling in spellings or []:
            aliases[entity_key(str(spelling))] = canonical

    return Taxonomy(version=version, facets=facets, aliases=aliases)
