"""What the extractor reads out of an article about a cyber attack.

The model fills the fields; everything it says is then checked here. Values
outside a vocabulary fall back to ``unknown``, numbers that cannot be true are
dropped, dates are only accepted in ISO form and never in the future, and AI
involvement is only kept as ``confirmed`` when the article actually talks
about AI. The vocabularies are documented in the README.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from ..extract import truncate
from . import countries

log = logging.getLogger(__name__)

# Bump when a vocabulary or the prompt changes meaning, then run
# `digest attacks run --no-fetch --reextract` to redo older articles.
SCHEMA_VERSION = 1

MAX_INCIDENTS_PER_ARTICLE = 3
REANCHOR_DAYS = 60  # see anchor_year
NUM_PREDICT = 1200  # a three-incident answer is ~900 tokens

VICTIM_TYPES = {
    "company": "A business, private or listed",
    "government_agency": "A national, regional or city government body, military or police",
    "public_institution": "Public hospital, school, university, library, court, transit authority",
    "nonprofit": "Charity, NGO, foundation, religious or political organization",
    "individuals": "Private individuals targeted directly (not through an organization)",
    "multiple_organizations": "A campaign that hit many organizations",
    "unknown": "Not stated",
}

SECTORS = {
    "government": "Government, public sector, military, defense",
    "finance": "Banks, payments, insurance, crypto exchanges",
    "healthcare": "Hospitals, clinics, pharma, health insurers",
    "technology": "Software, SaaS, cloud, IT services, hardware",
    "telecom": "Telecom operators and ISPs",
    "retail": "Retail, e-commerce, consumer brands, food chains",
    "education": "Schools, universities, research institutes",
    "energy_utilities": "Energy, oil and gas, water, power grids",
    "manufacturing": "Manufacturing, industrial, automotive production",
    "transportation": "Airlines, airports, shipping, logistics, rail",
    "media": "Media, publishing, entertainment, gaming",
    "legal_professional": "Law firms, consultancies, accounting",
    "hospitality": "Hotels, travel, casinos, restaurants",
    "nonprofit": "Charities, NGOs, religious organizations",
    "consumer": "End users broadly",
    "other": "None of the above",
    "unknown": "Not stated",
}

ATTACK_TYPES = {
    "ransomware": "Data encrypted and/or ransom demanded by a ransomware operation",
    "data_breach": "Unauthorized access to and theft or exposure of data",
    "data_extortion": "Data stolen and extortion without encryption",
    "ddos": "Distributed denial of service",
    "phishing_bec": "Phishing campaign or business email compromise",
    "account_takeover": "Accounts hijacked (credential stuffing, session theft)",
    "supply_chain": "Compromise through a vendor, software update or package",
    "espionage": "State or corporate spying, long-term intrusion",
    "wiper_destructive": "Data wiped or systems destroyed",
    "malware": "Malware infection not covered above (infostealer, RAT, botnet)",
    "defacement": "Website defaced",
    "crypto_theft_fraud": "Cryptocurrency theft, fraud, financial scam",
    "insider": "Malicious or negligent insider",
    "unauthorized_access": "Intrusion with no stated data theft",
    "vulnerability_exploitation": "Mass exploitation of a vulnerability against this victim",
    "other": "None of the above",
    "unknown": "Not stated",
}

INITIAL_VECTORS = {
    "phishing": "Phishing email, SMS or voice",
    "stolen_credentials": "Stolen, leaked or reused credentials, infostealer logs",
    "vulnerability_exploitation": "Exploiting a software or device vulnerability",
    "third_party_vendor": "Through a supplier, contractor or SaaS provider",
    "misconfiguration": "Exposed database, open bucket, misconfigured service",
    "social_engineering_helpdesk": "Help-desk or MFA-reset social engineering",
    "brute_force": "Password spraying or brute force",
    "malicious_package": "Malicious dependency, extension or update",
    "insider": "An insider",
    "physical": "Physical access or device theft",
    "unknown": "Not stated",
}

ACTOR_TYPES = {
    "nation_state": "Government-backed group",
    "cybercrime": "Financially motivated criminal group",
    "ransomware_group": "Ransomware operation or affiliate",
    "hacktivist": "Politically motivated group",
    "insider": "Insider",
    "unknown": "Not stated",
}

ATTRIBUTION = {
    "claimed": "The attacker claimed it (leak site, statement)",
    "attributed": "Attributed by the victim, a government or a security firm",
    "suspected": "Suspected or speculated",
    "unknown": "No attribution",
}

IMPACT_LEVELS = {
    "critical": "Critical infrastructure or emergency services down, >1M people or records, "
                "loss of life risk, or >$10M loss",
    "high": "Major outage of a large organization, >100k records, or a national agency hit",
    "medium": "Limited outage or breach, contained quickly",
    "low": "Minor, attempted or blocked attack",
    "unknown": "Not enough detail to judge",
}

IMPACTS = {
    "data_stolen": "Data was taken",
    "data_encrypted": "Data or systems were encrypted",
    "data_leaked_published": "Stolen data was published or sold",
    "service_outage": "A service or website went down",
    "operational_disruption": "Business operations disrupted (production, flights, care)",
    "financial_loss": "Money lost, stolen or paid",
    "physical_safety": "Physical or patient safety affected",
    "privacy_exposure": "Personal data of individuals exposed",
    "reputational": "Reputational harm stated",
}

DATA_TYPES = {
    "personal_info": "Names, addresses, phone numbers, emails",
    "financial": "Bank or card data",
    "health": "Medical or health records",
    "credentials": "Passwords, tokens, keys",
    "government_ids": "SSNs, passports, national ID numbers",
    "intellectual_property": "Designs, trade secrets",
    "source_code": "Source code",
    "classified_government": "Classified or sensitive government data",
    "customer_records": "Customer records broadly",
    "employee_records": "Employee or HR data",
    "communications": "Emails, messages, call records",
}

YES_NO = {"yes": "Yes", "no": "No", "unknown": "Not stated"}

STATUSES = {
    "ongoing": "Still under way or systems still down",
    "contained": "Contained, recovery in progress",
    "recovered": "Systems restored",
    "unknown": "Not stated",
}

CONFIRMATIONS = {
    "confirmed_by_victim": "The victim confirmed it",
    "claimed_by_attacker": "Only the attacker's claim",
    "reported_by_third_party": "Reported by researchers, media or authorities",
    "unknown": "Not stated",
}

AI_INVOLVEMENT = {
    "confirmed": "The article states AI was used in or targeted by the attack",
    "suspected": "The article says AI use is suspected or likely",
    "none": "The article does not connect AI to this attack",
}

AI_ROLES = {
    "ai_generated_phishing": "Phishing or lures written or translated with AI",
    "deepfake_voice_video": "Deepfake voice or video impersonation",
    "ai_assisted_malware": "Malware written, improved or run with AI",
    "ai_recon_exploitation": "AI used for reconnaissance, vulnerability finding or exploitation",
    "ai_agent_abuse": "An attacker ran or hijacked an autonomous AI agent",
    "attack_on_ai_system": "An AI model, AI platform or AI vendor was the target",
    "prompt_injection": "Prompt injection or jailbreak against an AI system",
    "ai_tool_data_exposure": "Data leaked through an AI tool or AI service",
    "ai_used_unspecified": "The article says attackers used AI but not how",
    "ai_in_defense": "AI used by the defenders to detect or respond",
}

# Multi-valued facets stored in incident_labels.
MULTI_FACETS = ("attack_types", "impacts", "data_types", "ai_roles", "countries")

IMPACT_ORDER = ("unknown", "low", "medium", "high", "critical")
AI_ORDER = ("none", "suspected", "confirmed")

# The article has to say something about AI before "confirmed" is believed.
AI_TERMS_RE = re.compile(
    r"\b(AI|A\.I\.|artificial intelligence|LLMs?|large language models?|generative|GenAI|"
    r"deep ?fakes?|chat ?bots?|ChatGPT|GPT-?\d*|OpenAI|Claude|Anthropic|Gemini|Copilot|"
    r"machine learning|ML model|neural|agentic|AI agents?|voice clon\w*|synthetic (voice|media)|"
    r"KI|künstliche Intelligenz|intelligence artificielle|inteligencia artificial)\b",
    re.IGNORECASE,
)
_DATE_RE = re.compile(r"^(\d{4})(?:-(\d{2}))?(?:-(\d{2}))?$")
_JUNK_NAMES = {"", "unknown", "n/a", "na", "none", "null", "unnamed", "various", "multiple",
               "not stated", "undisclosed", "unspecified", "an unnamed company"}
_SPACE_RE = re.compile(r"\s+")
_GENERIC_ACTOR_RE = re.compile(
    # Up to three descriptive words, then a generic noun. "Group" and "Gang" are
    # left out: "Lazarus Group" is a name.
    r"^([\w-]+ ){0,3}(hackers?|attackers?|threat actors?|cybercriminals?|criminals?|"
    r"intruders?|scammers?|fraudsters?)$",
    re.IGNORECASE,
)


@dataclass
class IncidentReport:
    """One incident as one article describes it, validated."""

    victim_name: str | None
    victim_type: str
    sector: str
    country: str | None
    countries: list[str]
    attack_type: str
    attack_types: list[str]
    initial_vector: str
    threat_actor: str | None
    actor_type: str
    attribution: str
    attacker_country: str | None
    attack_date: str | None
    disclosed_date: str | None
    impact_level: str
    impacts: list[str]
    data_types: list[str]
    records_affected: int | None
    people_affected: int | None
    downtime_days: float | None
    financial_loss_usd: int | None
    ransom_demand_usd: int | None
    ransom_paid: str
    status: str
    confirmation: str
    ai_involvement: str
    ai_roles: list[str]
    ai_description: str | None
    ai_evidence: str | None
    ai_evidence_verified: bool
    summary: str | None
    impact_summary: str | None
    raw: dict[str, Any] = field(default_factory=dict)

    def labels(self) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        for facet in MULTI_FACETS:
            out.extend((facet, value) for value in getattr(self, facet))
        return out


# --------------------------------------------------------------------------- #
# schema and prompt
# --------------------------------------------------------------------------- #


def _enum(values) -> dict[str, Any]:
    return {"type": "string", "enum": list(values)}


def _enum_list(values, max_items: int | None = None) -> dict[str, Any]:
    spec: dict[str, Any] = {"type": "array", "items": _enum(values)}
    if max_items:
        spec["maxItems"] = max_items
    return spec


def build_schema() -> dict[str, Any]:
    """JSON schema handed to Ollama; every vocabulary is enforced while decoding."""
    country_codes = [*countries.CODES, "unknown"]
    incident = {
        "type": "object",
        "properties": {
            "victim_name": {"type": "string"},
            "victim_type": _enum(VICTIM_TYPES),
            "sector": _enum(SECTORS),
            "country": _enum(country_codes),
            "other_countries": _enum_list(countries.CODES, 8),
            "attack_type": _enum(ATTACK_TYPES),
            "attack_types": _enum_list(ATTACK_TYPES, 4),
            "initial_vector": _enum(INITIAL_VECTORS),
            "threat_actor": {"type": "string"},
            "actor_type": _enum(ACTOR_TYPES),
            "attribution": _enum(ATTRIBUTION),
            "attacker_country": _enum(country_codes),
            "attack_date": {"type": "string"},
            "disclosed_date": {"type": "string"},
            "impact_level": _enum(IMPACT_LEVELS),
            "impacts": _enum_list(IMPACTS),
            "data_types": _enum_list(DATA_TYPES),
            "records_affected": {"type": "integer"},
            "people_affected": {"type": "integer"},
            "downtime_days": {"type": "number"},
            "financial_loss_usd": {"type": "integer"},
            "ransom_demand_usd": {"type": "integer"},
            "ransom_paid": _enum(YES_NO),
            "status": _enum(STATUSES),
            "confirmation": _enum(CONFIRMATIONS),
            "ai_involvement": _enum(AI_INVOLVEMENT),
            "ai_roles": _enum_list(AI_ROLES),
            "ai_description": {"type": "string"},
            "ai_evidence": {"type": "string"},
            "summary": {"type": "string"},
            "impact_summary": {"type": "string"},
        },
    }
    incident["required"] = list(incident["properties"])
    return {
        "type": "object",
        "properties": {
            "is_attack_report": {"type": "boolean"},
            "incidents": {"type": "array", "items": incident,
                          "maxItems": MAX_INCIDENTS_PER_ARTICLE},
        },
        "required": ["is_attack_report", "incidents"],
    }


def _block(title: str, values: dict[str, str]) -> str:
    return title + "\n" + "\n".join(f"  - {k}: {v}" for k, v in values.items())


_PROMPT_HEAD = """You extract structured records of real cyber attacks from news articles,
for a worldwide cyber attack tracker. Read ONE article.

is_attack_report: true only if the article reports a specific cyber attack, breach or
intrusion against a named or clearly described victim (company, institution, government,
people). False for vulnerability disclosures with no victim, product news, opinion,
how-to articles, arrests or policy news with no new attack, and market reports.
If false, return an empty incidents list.

incidents: one entry per distinct victim the article reports on (at most {max_incidents}),
most important first. A campaign hitting many organizations is ONE entry with
victim_type multiple_organizations, unless the article details individual victims.

Fields of each incident:
  victim_name: the organization as commonly named ("Marks & Spencer", "City of Omaha"),
    or "" if not named. Never the news outlet, never the attacker.
  country: ISO 3166-1 alpha-2 code of the victim's country ("US", "GB", "DE", "JP"),
    or "unknown". other_countries: further countries affected.
  attacker_country: ISO code of the country the attackers are attributed to, or "unknown".
  threat_actor: the named group or actor ("Scattered Spider", "Qilin", "APT28"), or "".
  attack_date: when the attack happened or began, ISO "YYYY-MM-DD", or "YYYY-MM" or "YYYY"
    if only that is known; "" if not stated. Resolve relative dates ("last week",
    "on Christmas Eve") to their most recent occurrence on or before the publish date.
  disclosed_date: when it was first made public, same format, or "".
  records_affected: data records exposed; people_affected: individuals affected. Numbers
    stated in the article, else -1. Never a count of organizations, systems or accounts
    of companies ("50 firms" is not 50 records).
  downtime_days: days systems were down, else -1.
  financial_loss_usd, ransom_demand_usd: in US dollars (convert other currencies roughly),
    else -1.
  summary: one factual sentence: who was attacked, how, and when.
  impact_summary: one sentence on the consequences, "" if none are stated.

AI involvement — document it carefully:
  ai_involvement: "confirmed" only if the article says AI was used by the attackers, was the
    target, or leaked the data; "suspected" if it says AI use is suspected or likely;
    otherwise "none". Never infer AI use the article does not mention.
    An attack on an AI company, AI platform or AI model (an AI lab, a chatbot or AI
    coding service) is "confirmed" with the role attack_on_ai_system.
  ai_roles: how AI was involved (empty if none). Pick the specific role the article
    describes; use ai_used_unspecified when it only says attackers "used AI".
  ai_description: one sentence on how AI was involved, "" if none.
  ai_evidence: the shortest exact quote from the article that shows the AI involvement,
    copied word for word, "" if none.

{vocabulary}

Rules:
- Use only facts stated in the article. Use "unknown", "" or -1 rather than guess.
- Write every text field in English, even when the article is in another language.
"""

_PROMPT_TAIL = """
Article:
Source: {source}
Published: {published}
Title: {title}
{text_block}
Reply with the JSON object only."""


def build_prompt_head() -> str:
    """The fixed part of every prompt; it comes first so Ollama's prefix cache
    holds it across a batch."""
    vocab = "\n".join([
        "Vocabularies — use only these values:",
        _block("victim_type:", VICTIM_TYPES),
        _block("sector:", SECTORS),
        _block("attack_type (the main one) and attack_types (all that apply):", ATTACK_TYPES),
        _block("initial_vector:", INITIAL_VECTORS),
        _block("actor_type:", ACTOR_TYPES),
        _block("attribution:", ATTRIBUTION),
        _block("impact_level:", IMPACT_LEVELS),
        _block("impacts:", IMPACTS),
        _block("data_types:", DATA_TYPES),
        _block("ransom_paid:", YES_NO),
        _block("status:", STATUSES),
        _block("confirmation:", CONFIRMATIONS),
        _block("ai_involvement:", AI_INVOLVEMENT),
        _block("ai_roles:", AI_ROLES),
    ])
    return _PROMPT_HEAD.format(max_incidents=MAX_INCIDENTS_PER_ARTICLE, vocabulary=vocab)


def build_prompt(head: str, *, source: str, title: str, published: str | None, text: str,
                 headline_only: bool, max_chars: int) -> str:
    if headline_only or not text.strip():
        text_block = "Only the headline is available; extract what it states and leave the rest unknown.\n"
    else:
        text_block = f"Text (may be truncated):\n---\n{truncate(text, max_chars)}\n---\n"
    return head + _PROMPT_TAIL.format(source=source, published=published or "unknown",
                                      title=title, text_block=text_block)


# --------------------------------------------------------------------------- #
# validation
# --------------------------------------------------------------------------- #


def _choice(value: Any, vocabulary: dict[str, str], fallback: str = "unknown") -> str:
    text = str(value or "").strip().lower()
    return text if text in vocabulary else fallback


def _choices(value: Any, vocabulary: dict[str, str]) -> list[str]:
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        text = str(item or "").strip().lower()
        if text in vocabulary and text not in out:
            out.append(text)
    return out


def _text(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    text = _SPACE_RE.sub(" ", value).strip()
    if not text or text.lower() in _JUNK_NAMES:
        return None
    return text[:limit]


def _name(value: Any) -> str | None:
    text = _text(value, 120)
    if text is None:
        return None
    text = text.strip(" .,;:\"'")
    return text if text and text.lower() not in _JUNK_NAMES else None


def _count(value: Any, maximum: float = 1e10) -> int | None:
    """A positive whole number, or None. Strings like "1.2 million" are not parsed:
    the schema asks for integers, so a string means the model was confused."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value <= 0 or value > maximum:
        return None
    return int(value)


def _days(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(float(value), 1) if 0 < value <= 3650 else None


def parse_partial_date(value: Any, *, latest: date) -> str | None:
    """``YYYY``, ``YYYY-MM`` or ``YYYY-MM-DD`` if valid and not after ``latest``."""
    if not isinstance(value, str):
        return None
    match = _DATE_RE.match(value.strip())
    if not match:
        return None
    year, month, day = match.groups()
    try:
        start = date(int(year), int(month or 1), int(day or 1))
    except ValueError:
        return None
    if start.year < 1990 or start > latest:
        return None
    return value.strip()


def anchor_year(value: str | None, *, text: str, latest: date) -> str | None:
    """Fix a year the article never states.

    "On Christmas Eve" in a headline published in December 2026 means 2026, but
    models often write the previous year. When the article does not mention the
    year given, move the date to its most recent occurrence on or before
    ``latest``, if that is within ``REANCHOR_DAYS``.
    """
    if not value or value[:4] in text:
        return value
    match = _DATE_RE.match(value)
    if not match or not match.group(2):
        return value  # a bare year with no month cannot be re-anchored
    month, day = int(match.group(2)), int(match.group(3) or 1)
    for year in (latest.year, latest.year - 1):
        try:
            candidate = date(year, month, day)
        except ValueError:
            continue
        if candidate <= latest:
            # Only recent references ("on Christmas Eve") are re-anchored; a date
            # that would land months back ("last March") keeps the model's year.
            if (latest - candidate).days <= REANCHOR_DAYS:
                return f"{year}{value[4:]}"
            return value
    return value


def _normalize_quote(text: str) -> str:
    return _SPACE_RE.sub(" ", re.sub(r"[\u2018\u2019\u201c\u201d\"'`]", "", text)).strip().lower()


def quote_in_text(quote: str, text: str) -> bool:
    """Whether ``quote`` appears in ``text``, ignoring case, quotes and spacing."""
    needle = _normalize_quote(quote)
    return len(needle) >= 8 and needle in _normalize_quote(text)


def validate_incident(payload: dict[str, Any], *, article_text: str, latest: date,
                      publisher: str | None = None) -> IncidentReport | None:
    """Coerce one model incident into the vocabularies. None if it is not usable."""
    victim = _name(payload.get("victim_name"))
    if victim and publisher and victim.lower() == publisher.lower():
        victim = None
    summary = _text(payload.get("summary"), 400)
    if victim is None and summary is None:
        return None  # nothing to say about it

    country = countries.normalize_code(payload.get("country"))
    other = [c for c in (countries.normalize_code(v) for v in payload.get("other_countries") or [])
             if c and c != country]
    all_countries = list(dict.fromkeys([c for c in [country, *other] if c]))[:8]

    attack_types = _choices(payload.get("attack_types"), ATTACK_TYPES)
    attack_type = _choice(payload.get("attack_type"), ATTACK_TYPES)
    if attack_type == "unknown" and attack_types:
        attack_type = attack_types[0]
    if attack_type not in ("unknown", "other") and attack_type not in attack_types:
        attack_types.insert(0, attack_type)
    attack_types = [t for t in attack_types if t not in ("unknown",)][:4]

    actor = _name(payload.get("threat_actor"))
    if actor and _GENERIC_ACTOR_RE.search(actor):
        actor = None  # "North Korean hackers" describes an actor; it does not name one
    actor_type = _choice(payload.get("actor_type"), ACTOR_TYPES)
    attribution = _choice(payload.get("attribution"), ATTRIBUTION)
    if actor is None:
        attribution = "unknown" if attribution in ("claimed", "attributed") else attribution
    if attack_type == "ransomware" and actor and actor_type == "unknown":
        actor_type = "ransomware_group"

    records = _count(payload.get("records_affected"))
    people = _count(payload.get("people_affected"))
    loss = _count(payload.get("financial_loss_usd"), 1e12)
    ransom = _count(payload.get("ransom_demand_usd"), 1e10)

    impact_level = _choice(payload.get("impact_level"), IMPACT_LEVELS)
    scale = max(records or 0, people or 0)
    floor = "unknown"
    if scale >= 1_000_000 or (loss or 0) >= 10_000_000:
        floor = "critical"
    elif scale >= 100_000 or (loss or 0) >= 1_000_000:
        floor = "high"
    impact_level = max(impact_level, floor, key=IMPACT_ORDER.index)

    impacts = _choices(payload.get("impacts"), IMPACTS)
    data_types = _choices(payload.get("data_types"), DATA_TYPES)

    ai = _choice(payload.get("ai_involvement"), AI_INVOLVEMENT, "none")
    ai_roles = _choices(payload.get("ai_roles"), AI_ROLES)
    ai_description = _text(payload.get("ai_description"), 400)
    ai_evidence = _text(payload.get("ai_evidence"), 400)
    mentions_ai = bool(AI_TERMS_RE.search(article_text))
    verified = bool(ai_evidence and quote_in_text(ai_evidence, article_text))
    if ai != "none" and not mentions_ai:
        # The article never mentions AI: the model made it up.
        log.debug("Dropping AI involvement for %r: the article never mentions AI", victim)
        ai, ai_roles, ai_description, ai_evidence, verified = "none", [], None, None, False
    elif ai == "confirmed" and not verified:
        # It mentions AI, but the quote offered as proof is not in the article.
        ai = "suspected"
    if ai == "none":
        ai_roles, ai_description, ai_evidence, verified = [], None, None, False
    elif ai_roles == ["ai_in_defense"]:
        # Defenders using AI is documented but is not AI involvement in the attack.
        ai = "none"

    return IncidentReport(
        victim_name=victim,
        victim_type=_choice(payload.get("victim_type"), VICTIM_TYPES),
        sector=_choice(payload.get("sector"), SECTORS),
        country=country,
        countries=all_countries,
        attack_type=attack_type,
        attack_types=attack_types,
        initial_vector=_choice(payload.get("initial_vector"), INITIAL_VECTORS),
        threat_actor=actor,
        actor_type=actor_type,
        attribution=attribution,
        attacker_country=countries.normalize_code(payload.get("attacker_country")),
        attack_date=anchor_year(parse_partial_date(payload.get("attack_date"), latest=latest),
                                text=article_text, latest=latest),
        disclosed_date=anchor_year(
            parse_partial_date(payload.get("disclosed_date"), latest=latest),
            text=article_text, latest=latest),
        impact_level=impact_level,
        impacts=impacts,
        data_types=data_types,
        records_affected=records,
        people_affected=people,
        downtime_days=_days(payload.get("downtime_days")),
        financial_loss_usd=loss,
        ransom_demand_usd=ransom,
        ransom_paid=_choice(payload.get("ransom_paid"), YES_NO),
        status=_choice(payload.get("status"), STATUSES),
        confirmation=_choice(payload.get("confirmation"), CONFIRMATIONS),
        ai_involvement=ai,
        ai_roles=ai_roles,
        ai_description=ai_description,
        ai_evidence=ai_evidence,
        ai_evidence_verified=verified,
        summary=summary,
        impact_summary=_text(payload.get("impact_summary"), 400),
        raw=payload,
    )


def validate(payload: dict[str, Any], *, article_text: str, latest: date,
             publisher: str | None = None) -> list[IncidentReport]:
    """Every usable incident in a model answer; empty when it is not an attack report."""
    if not isinstance(payload, dict) or payload.get("is_attack_report") is False:
        return []
    raw = payload.get("incidents")
    if not isinstance(raw, list):
        return []
    reports: list[IncidentReport] = []
    seen: set[str] = set()
    for entry in raw[:MAX_INCIDENTS_PER_ARTICLE]:
        if not isinstance(entry, dict):
            continue
        report = validate_incident(entry, article_text=article_text, latest=latest,
                                   publisher=publisher)
        if report is None:
            continue
        key = (report.victim_name or "").lower()
        if key and key in seen:
            continue
        seen.add(key)
        reports.append(report)
    return reports
