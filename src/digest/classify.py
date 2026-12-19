"""Classify one article into the taxonomy and extract its entities.

The model fills the subjective fields (domain, layers, severity, who is
affected); everything that can be read deterministically — CVE ids, CVSS
scores — is pulled with regular expressions instead, because a model that
paraphrases a CVE id is worse than no CVE id at all.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

from .extract import truncate
from .ollama import OllamaClient
from .taxonomy import FALLBACK, SEVERITY_ORDER, Taxonomy

log = logging.getLogger(__name__)

ORG_ROLES = ("affected", "vendor", "attacker", "reporter", "regulator", "mentioned")
ACTOR_TYPES = (
    "nation_state", "cybercrime", "ransomware_group", "hacktivist", "insider", "unknown"
)

# Lists are capped so one roundup article cannot dominate a leaderboard.
MAX_ORGS = 8
MAX_PRODUCTS = 6
MAX_ACTORS = 4
MAX_MALWARE = 4
MAX_REGIONS = 4
MAX_TOPICS = 5
# Output tokens; a full answer is ~250. The cap stops a runaway generation.
NUM_PREDICT = 700

CVE_RE = re.compile(r"\bCVE-(\d{4})-(\d{4,7})\b", re.IGNORECASE)
CVSS_RE = re.compile(
    r"CVSS(?:\s*v?[234](?:\.\d)?)?(?:\s+base)?(?:\s+score)?(?:\s+of)?\s*[:=]?\s*\(?(\d{1,2}\.\d)\b",
    re.IGNORECASE,
)
_JUNK_NAMES = {"", "unknown", "n/a", "na", "none", "null", "unnamed", "various", "multiple"}


@dataclass
class Classification:
    """A validated classification, ready to store."""

    single: dict[str, str]                       # facet -> value
    multi: dict[str, list[str]]                  # facet -> values
    organizations: list[tuple[str, str]] = field(default_factory=list)  # (name, role)
    products: list[str] = field(default_factory=list)
    threat_actors: list[tuple[str, str]] = field(default_factory=list)  # (name, type)
    malware: list[str] = field(default_factory=list)
    regions: list[str] = field(default_factory=list)
    topics: list[str] = field(default_factory=list)
    cves: list[str] = field(default_factory=list)
    cvss: float | None = None
    raw: dict[str, Any] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# deterministic extraction
# --------------------------------------------------------------------------- #


def extract_cves(text: str) -> list[str]:
    """Unique CVE ids in order of first appearance, upper-cased."""
    seen: list[str] = []
    for year, number in CVE_RE.findall(text):
        cve = f"CVE-{year}-{number}"
        if cve not in seen:
            seen.append(cve)
    return seen


def extract_cvss(text: str) -> float | None:
    """The highest CVSS score stated in the text, if any."""
    scores = [float(m) for m in CVSS_RE.findall(text)]
    scores = [s for s in scores if 0.0 <= s <= 10.0]
    return max(scores) if scores else None


def severity_from_cvss(cvss: float) -> str:
    if cvss >= 9.0:
        return "critical"
    if cvss >= 7.0:
        return "high"
    if cvss >= 4.0:
        return "medium"
    return "low"


def max_severity(*levels: str) -> str:
    return max(levels, key=SEVERITY_ORDER.index)


# --------------------------------------------------------------------------- #
# prompt and schema
# --------------------------------------------------------------------------- #


def build_schema(taxonomy: Taxonomy) -> dict[str, Any]:
    """JSON schema handed to Ollama so every enum is enforced while decoding."""

    def enum(values: list[str] | tuple[str, ...]) -> dict[str, Any]:
        return {"type": "string", "enum": list(values)}

    def str_list(max_items: int) -> dict[str, Any]:
        return {"type": "array", "items": {"type": "string"}, "maxItems": max_items}

    properties: dict[str, Any] = {}
    for facet in taxonomy.facets.values():
        if facet.multi:
            properties[facet.name] = {"type": "array", "items": enum(facet.allowed)}
        else:
            properties[facet.name] = enum(facet.allowed)

    properties["organizations"] = {
        "type": "array",
        "maxItems": MAX_ORGS,
        "items": {
            "type": "object",
            "properties": {"name": {"type": "string"}, "role": enum(ORG_ROLES)},
            "required": ["name", "role"],
        },
    }
    properties["products"] = str_list(MAX_PRODUCTS)
    properties["threat_actors"] = {
        "type": "array",
        "maxItems": MAX_ACTORS,
        "items": {
            "type": "object",
            "properties": {"name": {"type": "string"}, "type": enum(ACTOR_TYPES)},
            "required": ["name", "type"],
        },
    }
    properties["malware"] = str_list(MAX_MALWARE)
    properties["regions"] = str_list(MAX_REGIONS)
    properties["topics"] = str_list(MAX_TOPICS)

    return {"type": "object", "properties": properties, "required": list(properties)}


def _vocabulary_block(taxonomy: Taxonomy) -> str:
    lines: list[str] = []
    for facet in taxonomy.facets.values():
        kind = "list, may be empty" if facet.multi else "exactly one"
        lines.append(f"{facet.name} ({kind}): {facet.description}")
        for value, description in facet.values.items():
            lines.append(f"  - {value}: {description}")
    return "\n".join(lines)


_PROMPT_HEAD = """You classify news articles for a security and technology trends dashboard.
Read ONE article and fill every field of the JSON answer.

Vocabulary — use only these values:
{vocabulary}

Entities:
  organizations: companies, agencies or projects the article is about, each with a role:
    affected (breached, vulnerable product owner, victim), vendor (ships the fix or the
    product discussed), attacker (an organization the attack is attributed to),
    reporter (researchers or firm that disclosed it), regulator (government body acting),
    mentioned (anything else that matters). Use the common short name ("Microsoft",
    not "Microsoft Corporation"). Do not list the news outlet that published the article.
  products: affected or discussed products, "Vendor Product" form ("Fortinet FortiWeb").
  threat_actors: named groups or actors with their type. Never invent a name.
  malware: named malware, ransomware or tool families.
  regions: countries or regions affected or involved.
  topics: up to 5 short lowercase tags for what the article is about
    (e.g. "logical qubits", "ml-kem migration", "oauth token theft").

Rules:
- Use only facts stated in the article. Leave a list empty rather than guess.
- For articles that are not about security, leave attack_layers, actions and impacts
  empty and set severity to info.
- severity describes the issue for defenders, not how exciting the news is.
"""

_PROMPT_TAIL = """
Article:
Source: {source}
Title: {title}
{text_block}
Reply with the JSON object only."""


def build_prompt_head(taxonomy: Taxonomy) -> str:
    """The fixed part of every prompt. It comes first so Ollama's prefix cache
    holds it across a whole classification batch."""
    return _PROMPT_HEAD.format(vocabulary=_vocabulary_block(taxonomy))


def build_prompt(
    head: str, *, source: str, title: str, text: str, headline_only: bool, max_chars: int
) -> str:
    if headline_only or not text.strip():
        text_block = "Only the headline is available; classify from it alone.\n"
    else:
        text_block = f"Text (may be truncated):\n---\n{truncate(text, max_chars)}\n---\n"
    return head + _PROMPT_TAIL.format(source=source, title=title, text_block=text_block)


# --------------------------------------------------------------------------- #
# validation
# --------------------------------------------------------------------------- #


def _clean_name(value: Any, limit: int = 80) -> str | None:
    if not isinstance(value, str):
        return None
    name = " ".join(value.split()).strip(" .,;:\"'")
    if name.lower() in _JUNK_NAMES or len(name) > limit:
        return None
    return name


def _unique(items: list[Any]) -> list[Any]:
    seen: list[Any] = []
    for item in items:
        if item not in seen:
            seen.append(item)
    return seen


def validate(
    payload: dict[str, Any], taxonomy: Taxonomy, *, publisher: str | None = None
) -> Classification:
    """Coerce a model answer into the vocabulary. Never raises on bad values."""
    single: dict[str, str] = {}
    for facet in taxonomy.single_facets:
        value = str(payload.get(facet.name) or "").strip().lower()
        if value not in facet.values:
            fallback = FALLBACK.get(facet.name, facet.allowed[-1])
            if value:
                log.debug("Unknown %s %r; using %r", facet.name, value, fallback)
            value = fallback
        single[facet.name] = value

    multi: dict[str, list[str]] = {}
    for facet in taxonomy.multi_facets:
        raw = payload.get(facet.name) or []
        values = [str(v).strip().lower() for v in raw if isinstance(v, str)] if isinstance(
            raw, list) else []
        multi[facet.name] = _unique([v for v in values if v in facet.values])

    publisher_key = (publisher or "").lower()
    organizations: list[tuple[str, str]] = []
    for entry in payload.get("organizations") or []:
        if not isinstance(entry, dict):
            continue
        name = _clean_name(entry.get("name"))
        role = str(entry.get("role") or "mentioned").lower()
        if not name:
            continue
        if publisher_key and name.lower() == publisher_key:
            continue  # the outlet itself
        organizations.append((name, role if role in ORG_ROLES else "mentioned"))

    threat_actors: list[tuple[str, str]] = []
    for entry in payload.get("threat_actors") or []:
        if not isinstance(entry, dict):
            continue
        name = _clean_name(entry.get("name"))
        kind = str(entry.get("type") or "unknown").lower()
        if name:
            threat_actors.append((name, kind if kind in ACTOR_TYPES else "unknown"))

    def names(key: str, cap: int, limit: int = 80) -> list[str]:
        raw = payload.get(key) or []
        if not isinstance(raw, list):
            return []
        return _unique([n for n in (_clean_name(v, limit) for v in raw) if n])[:cap]

    return Classification(
        single=single,
        multi=multi,
        organizations=_unique(organizations)[:MAX_ORGS],
        products=names("products", MAX_PRODUCTS),
        threat_actors=_unique(threat_actors)[:MAX_ACTORS],
        malware=names("malware", MAX_MALWARE),
        regions=names("regions", MAX_REGIONS, 40),
        topics=_unique([t.lower().replace("_", " ") for t in names("topics", MAX_TOPICS, 40)]),
        raw=payload,
    )


def apply_deterministic(classification: Classification, text: str) -> Classification:
    """Add regex-extracted CVEs and CVSS, and let a stated CVSS raise severity."""
    classification.cves = extract_cves(text)
    classification.cvss = extract_cvss(text)
    if classification.cvss is not None:
        classification.single["severity"] = max_severity(
            classification.single["severity"], severity_from_cvss(classification.cvss)
        )
    if classification.single["exploited_in_wild"] == "yes":
        classification.single["severity"] = max_severity(
            classification.single["severity"], "high"
        )
    return classification


def classify_article(
    client: OllamaClient,
    model: str,
    taxonomy: Taxonomy,
    *,
    prompt_head: str,
    schema: dict[str, Any],
    source: str,
    title: str,
    text: str,
    headline_only: bool,
    max_chars: int,
) -> Classification:
    prompt = build_prompt(
        prompt_head,
        source=source,
        title=title,
        text=text,
        headline_only=headline_only,
        max_chars=max_chars,
    )
    payload = client.generate_structured(model, prompt, schema, num_predict=NUM_PREDICT)
    classification = validate(payload, taxonomy, publisher=source)
    return apply_deterministic(classification, f"{title}\n{text}")
