"""Short, factual summaries of the selected articles.

Each summary answers three questions — what is new, who it affects, and what to
do about it. The third exists because a security advisory without its patched
version is an alert you cannot act on.
"""

from __future__ import annotations

import logging
import re

from .config import SummarySettings
from .extract import truncate
from .models import Article
from .ollama import OllamaClient

log = logging.getLogger(__name__)

_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")

# Below this much article text there is nothing to compress, and asking a model
# to produce prose from a headline invites invention.
MIN_SUMMARY_INPUT_CHARS = 400

FACETS = ("New", "Impact", "Action")

_FACET_RE = re.compile(
    # Tolerates "New:", "**New:**" and "**New**:" alike.
    r"^\s*[*_]*\s*(new|impact|action)\s*[*_]*\s*:\s*[*_]*\s*(.*?)\s*$",
    re.IGNORECASE,
)

# Models tend to fill a facet they cannot answer rather than omit the line.
_NON_ANSWERS = frozenset(
    {
        "n/a",
        "na",
        "none",
        "none stated",
        "not stated",
        "not specified",
        "not applicable",
        "not mentioned",
        "unknown",
        "unclear",
        "no action",
        "no action required",
        "no action stated",
        "no action needed",
    }
)

_PROMPT_TEMPLATE = """Summarize this article for a daily digest read on a phone.

Write these three lines and nothing else, each at most {max_sentences} sentence(s):

New: the specific thing that is new, named — what was found, released, changed or announced.
Impact: who or what is affected and how badly — scope, affected versions, severity, and whether it is being exploited.
Action: what the reader should do — the exact patched version, mitigation, workaround, migration step, or deadline.

Rules:
- Use only facts stated in the article. Invent nothing: no version numbers, CVE
  ids, severities or dates the article does not give.
- Omit a line entirely if the article does not support it. Never write
  "not stated", "none" or "unknown".
- If this is a vulnerability, advisory, breach, patch or deprecation, the Action
  line is REQUIRED whenever the article names a fix or mitigation. Give the
  exact version or the concrete steps, not "update to the latest version".
- Name specifics wherever the article does: CVE ids, CVSS scores, version
  numbers, dates, product names, counts.
- No hype words. No "This article discusses". No markdown, bullets or bold.

Title: {title}
Source: {source}

Article:
---
{text}
---

The three lines:"""


def trim_sentences(text: str, max_sentences: int) -> str:
    """Keep at most ``max_sentences`` sentences, tidying stray whitespace."""
    collapsed = " ".join(text.split())
    if not collapsed:
        return ""
    sentences = _SENTENCE_END.split(collapsed)
    return " ".join(sentences[:max_sentences]).strip()


def _strip_wrappers(raw: str) -> str:
    """Remove the fences, quotes and preambles models wrap output in."""
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"\n?```$", "", text).strip()
    if len(text) > 1 and text[0] == text[-1] == '"':
        text = text[1:-1].strip()
    return re.sub(r"^(summary|tl;dr)\s*:\s*", "", text, flags=re.IGNORECASE).strip()


def _is_non_answer(body: str) -> bool:
    return body.strip().rstrip(".").lower() in _NON_ANSWERS


def parse_facets(text: str) -> dict[str, str]:
    """Pull the labelled lines out of a response, joining wrapped lines."""
    facets: dict[str, str] = {}
    current: str | None = None
    for line in text.splitlines():
        match = _FACET_RE.match(line)
        if match:
            current = match.group(1).capitalize()
            facets[current] = match.group(2).strip()
        elif current and line.strip():
            facets[current] = f"{facets[current]} {line.strip()}".strip()
    return facets


def clean_summary(raw: str, max_sentences: int) -> str:
    """Normalise a response into the New/Impact/Action lines.

    A model that ignores the format still gets its prose used: an article should
    not lose its summary over a formatting miss.
    """
    text = _strip_wrappers(raw)
    if not text:
        return ""

    facets = parse_facets(text)
    if not facets:
        return trim_sentences(text, max_sentences)

    lines = [
        f"{name}: {body}"
        for name in FACETS
        if (body := trim_sentences(facets.get(name, ""), max_sentences))
        and not _is_non_answer(body)
    ]
    return "\n".join(lines)


def build_summary_prompt(article: Article, settings: SummarySettings) -> str:
    return _PROMPT_TEMPLATE.format(
        max_sentences=settings.max_sentences,
        title=article.title,
        source=article.source_name,
        text=truncate(article.text, settings.max_input_chars),
    )


def summarize_article(
    client: OllamaClient, model: str, article: Article, settings: SummarySettings
) -> str:
    """Summarize one article, or return ``""`` when there is nothing to summarize.

    Headline-only articles get no summary at all: the digest shows the headline
    and the link, which is honest, rather than prose the model made up.
    """
    if article.headline_only:
        log.debug("No summary for %r: headline-only source", article.title)
        return ""
    if len(article.text) < MIN_SUMMARY_INPUT_CHARS:
        log.debug("Using the text verbatim for %r: too short to summarize", article.title)
        return trim_sentences(article.text, settings.max_sentences)

    raw = client.generate(model, build_summary_prompt(article, settings), temperature=0.2)
    summary = clean_summary(raw, settings.max_sentences)
    if not summary:
        log.warning("Empty summary for %r — falling back to the article lead", article.title)
        summary = trim_sentences(article.text, settings.max_sentences)
    return summary
