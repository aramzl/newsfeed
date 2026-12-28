"""Shared fixtures: a valid config tree and stub Ollama/HTTP transports."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import yaml

VALID_SETTINGS: dict = {
    "ollama": {
        "host": "http://localhost:11434",
        "scoring_model": "test-scorer",
        "summary_model": "test-summarizer",
        "embedding_model": "test-embedder",
        "timeout_seconds": 30,
        "max_retries": 0,
    },
    "selection": {
        "max_articles": 3,
        "min_score": 0.5,
        "lookback_hours": 48,
        "llm_weight": 0.7,
        "min_ratings_for_learning": 2,
        "top_k_similar": 2,
        "few_shot_examples": 3,
    },
    "summary": {"max_sentences": 3, "max_input_chars": 4000},
    "fetch": {
        "user_agent": "news-digest-tests/0.1",
        "timeout_seconds": 5,
        "max_retries": 0,
        "per_host_delay_seconds": 0.0,
        "max_links_per_website": 5,
    },
    "notifications": {
        "enabled": True,
        "notifier": "console",
        "shortcut_name": "TestNotify",
        "payload_path": "/tmp/news-digest-test-payload.txt",
        "max_chars_per_message": 1200,
        "message_delay_seconds": 0.0,
        "alert_on_failure": True,
    },
    "logging": {
        "level": "DEBUG",
        "file": "logs/digest.log",
        "max_bytes": 100000,
        "backup_count": 1,
    },
    "database": {"path": "digest.db"},
}

VALID_FEEDS: dict = {
    "sources": [
        {
            "name": "Test Feed",
            "type": "rss",
            "url": "https://feed.example.com/rss",
            "tags": ["testing"],
        }
    ]
}

VALID_CRITERIA = "# Criteria\n\nI care about database internals. I ignore funding news.\n"


def write_config(
    directory: Path,
    *,
    settings: dict | None = None,
    feeds: dict | None = None,
    criteria: str | None = None,
) -> Path:
    """Write a config tree, defaulting to a valid one."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "settings.yaml").write_text(
        yaml.safe_dump(settings if settings is not None else VALID_SETTINGS)
    )
    (directory / "feeds.yaml").write_text(
        yaml.safe_dump(feeds if feeds is not None else VALID_FEEDS)
    )
    (directory / "criteria.md").write_text(
        criteria if criteria is not None else VALID_CRITERIA
    )
    return directory


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    """A valid config directory with DB and log paths inside tmp_path."""
    settings = json.loads(json.dumps(VALID_SETTINGS))
    settings["database"]["path"] = str(tmp_path / "digest.db")
    settings["logging"]["file"] = str(tmp_path / "logs" / "digest.log")
    settings["notifications"]["payload_path"] = str(tmp_path / "payload.txt")
    return write_config(tmp_path / "config", settings=settings)


def ollama_transport(
    *,
    models: list[str] | None = None,
    score: float = 0.9,
    reason: str = "on topic",
    summary: str = "A short factual summary. It has two sentences.",
    embedding: list[float] | None = None,
    classification: dict | None = None,
    incidents: dict | None = None,
    calls: list | None = None,
) -> httpx.MockTransport:
    """A stub Ollama server covering /api/tags, /api/generate and /api/embed.

    A request whose ``format`` is a JSON schema (structured output) is a
    classification and gets ``classification``. ``calls`` records the kind of
    every request, in order.
    """
    classification = classification if classification is not None else CLASSIFICATION
    models = models or ["test-scorer:latest", "test-summarizer:latest", "test-embedder:latest"]
    embedding = embedding or [0.1, 0.2, 0.3, 0.4]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": m} for m in models]})
        if request.url.path == "/api/embed":
            if calls is not None:
                calls.append("embed")
            return httpx.Response(200, json={"embeddings": [embedding]})
        if request.url.path == "/api/generate":
            payload = json.loads(request.content)
            if isinstance(payload.get("format"), dict):
                if "incidents" in payload["format"].get("properties", {}):
                    if calls is not None:
                        calls.append("incidents")
                    answer = incidents if incidents is not None else INCIDENTS
                    return httpx.Response(200, json={"response": json.dumps(answer)})
                if calls is not None:
                    calls.append("classify")
                return httpx.Response(200, json={"response": json.dumps(classification)})
            if calls is not None:
                calls.append("score" if payload.get("format") == "json" else "summarize")
            if payload.get("format") == "json":
                body = json.dumps({"score": score, "reason": reason})
            else:
                body = summary
            return httpx.Response(200, json={"response": body})
        return httpx.Response(404, json={"error": "not found"})

    return httpx.MockTransport(handler)


CLASSIFICATION: dict = {
    "domain": "security",
    "article_type": "active_exploitation",
    "attack_layers": ["network", "identity_auth"],
    "actions": ["exploitation"],
    "impacts": ["rce"],
    "sectors": ["technology"],
    "severity": "high",
    "exploited_in_wild": "yes",
    "patch_available": "yes",
    "organizations": [{"name": "Fortinet Inc.", "role": "vendor"},
                      {"name": "Acme Corp", "role": "affected"}],
    "products": ["Fortinet FortiWeb"],
    "threat_actors": [{"name": "Volt Typhoon", "type": "nation_state"}],
    "malware": [],
    "regions": ["United States"],
    "topics": ["edge devices"],
}

INCIDENT: dict = {
    "victim_name": "Acme Hospital",
    "victim_type": "public_institution",
    "sector": "healthcare",
    "country": "DE",
    "other_countries": ["AT"],
    "attack_type": "ransomware",
    "attack_types": ["ransomware", "data_breach"],
    "initial_vector": "phishing",
    "threat_actor": "Qilin",
    "actor_type": "unknown",
    "attribution": "claimed",
    "attacker_country": "unknown",
    "attack_date": "2026-12-20",
    "disclosed_date": "",
    "impact_level": "medium",
    "impacts": ["data_encrypted", "service_outage"],
    "data_types": ["health"],
    "records_affected": 250000,
    "people_affected": -1,
    "downtime_days": 3,
    "financial_loss_usd": -1,
    "ransom_demand_usd": 2000000,
    "ransom_paid": "no",
    "status": "contained",
    "confirmation": "confirmed_by_victim",
    "ai_involvement": "confirmed",
    "ai_roles": ["ai_generated_phishing"],
    "ai_description": "The phishing lure was written with an AI chatbot.",
    "ai_evidence": "the lure was written with ChatGPT",
    "summary": "Acme Hospital in Germany was hit by Qilin ransomware after a phishing email.",
    "impact_summary": "Emergency care was diverted for three days.",
}

INCIDENTS: dict = {"is_attack_report": True, "incidents": [INCIDENT]}

SHIPPED_TAXONOMY = Path(__file__).resolve().parents[1] / "config" / "taxonomy.yaml"


def with_taxonomy(config_dir: Path) -> Path:
    """Copy the shipped taxonomy into a test config directory."""
    (config_dir / "taxonomy.yaml").write_text(SHIPPED_TAXONOMY.read_text())
    return config_dir


FEED_XML = """<?xml version="1.0"?>
<rss version="2.0"><channel>
  <title>Test Feed</title>
  <item>
    <title>Inside the Postgres vacuum</title>
    <link>https://example.com/vacuum?utm_source=rss</link>
    <pubDate>{pubdate}</pubDate>
    <description>{body}</description>
  </item>
  <item>
    <title>Series B funding for a dog app</title>
    <link>https://example.com/dogs</link>
    <pubDate>{pubdate}</pubDate>
    <description>{body}</description>
  </item>
</channel></rss>
"""


def web_transport(feed_xml: str) -> httpx.MockTransport:
    """A stub web server: the feed URL returns ``feed_xml``, pages return HTML."""

    def handler(request: httpx.Request) -> httpx.Response:
        if "feed.example.com" in request.url.host:
            return httpx.Response(
                200, text=feed_xml, headers={"content-type": "application/rss+xml"}
            )
        article_html = (
            "<html><body><article><h1>Article</h1>"
            + "<p>" + ("Sentence about the subject with real detail. " * 40) + "</p>"
            "</article></body></html>"
        )
        return httpx.Response(200, text=article_html, headers={"content-type": "text/html"})

    return httpx.MockTransport(handler)
