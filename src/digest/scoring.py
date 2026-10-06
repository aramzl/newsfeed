"""Relevance scoring: an LLM judgement against criteria.md, plus the learned signal."""

from __future__ import annotations

import logging
import math

from .config import SelectionSettings
from .extract import truncate
from .models import Article, Score
from .ollama import OllamaClient, OllamaError

log = logging.getLogger(__name__)

# How much of the article body the scoring model sees. Relevance is usually
# clear from the opening; the full text goes to the summarizer instead.
SCORING_TEXT_CHARS = 2500

_PROMPT_TEMPLATE = """You are filtering a personal news digest. Judge how well ONE article \
matches the reader's stated interests.

The reader's criteria, verbatim:
---
{criteria}
---
{examples}
Article under review:
Source: {source}{tags}
Title: {title}
Text (may be truncated):
---
{text}
---

Score how well this article matches the criteria, from 0.0 to 1.0. If the
criteria above define their own scoring bands, follow those. Otherwise:
  0.0 = explicitly something the reader asked to ignore
  0.5 = plausibly interesting but not clearly within the criteria
  1.0 = squarely what the reader asked for

Judge only against the criteria above. Do not reward hype, urgency, or popularity.

Reply with JSON only. It must contain at least
{{"score": <number 0.0-1.0>, "reason": "<one short sentence>"}};
include any further fields the criteria ask for."""


def _format_examples(examples: list[tuple[str, str, str]]) -> str:
    """Recent ratings as few-shot context, or an empty string when there are none."""
    if not examples:
        return ""
    lines = [
        f"- [{rating.upper()}] {title} ({source})" for title, source, rating in examples
    ]
    return (
        "\nArticles the reader rated recently, as extra signal about their taste:\n"
        + "\n".join(lines)
        + "\n"
    )


def normalize_llm_score(raw: object) -> float:
    """Coerce a model's score into ``[0, 1]``.

    Models occasionally answer on a 0–10 or 0–100 scale despite the instruction;
    rescale those rather than throwing the article away.
    """
    try:
        value = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ValueError(f"score is not a number: {raw!r}") from None

    if not math.isfinite(value):
        raise ValueError(f"score is not finite: {raw!r}")

    if 1.0 < value <= 10.0:
        log.debug("Rescaling score %s from an apparent 0-10 scale", value)
        value /= 10.0
    elif 10.0 < value <= 100.0:
        log.debug("Rescaling score %s from an apparent 0-100 scale", value)
        value /= 100.0

    return max(0.0, min(1.0, value))


def combine_scores(
    llm_score: float, learned_score: float | None, llm_weight: float
) -> float:
    """Weighted blend of the two signals, clamped to ``[0, 1]``.

    With no learned signal the LLM score stands alone — it is not diluted
    towards a neutral 0.5 by a signal that does not exist yet.
    """
    llm_weight = max(0.0, min(1.0, llm_weight))
    if learned_score is None:
        return max(0.0, min(1.0, llm_score))
    blended = llm_weight * llm_score + (1.0 - llm_weight) * learned_score
    return max(0.0, min(1.0, blended))


def build_relevance_prompt(
    criteria: str,
    article: Article,
    *,
    tags: list[str] | None = None,
    examples: list[tuple[str, str, str]] | None = None,
) -> str:
    tag_line = f"\nSource tags: {', '.join(tags)}" if tags else ""
    return _PROMPT_TEMPLATE.format(
        criteria=criteria,
        examples=_format_examples(examples or []),
        source=article.source_name,
        tags=tag_line,
        title=article.title,
        text=truncate(article.text, SCORING_TEXT_CHARS),
    )


def llm_relevance(
    client: OllamaClient,
    model: str,
    criteria: str,
    article: Article,
    *,
    tags: list[str] | None = None,
    examples: list[tuple[str, str, str]] | None = None,
) -> tuple[float, str]:
    """Ask the scoring model for a score and a one-line reason."""
    prompt = build_relevance_prompt(criteria, article, tags=tags, examples=examples)
    payload = client.generate_json(model, prompt)

    if "score" not in payload:
        raise OllamaError(f"relevance response has no `score` field: {payload!r}")
    score = normalize_llm_score(payload["score"])
    reason = str(payload.get("reason") or "").strip() or "no reason given"
    return score, reason


def score_article(
    client: OllamaClient,
    model: str,
    criteria: str,
    article: Article,
    learned: float | None,
    settings: SelectionSettings,
    *,
    tags: list[str] | None = None,
    examples: list[tuple[str, str, str]] | None = None,
) -> Score:
    """Full relevance verdict for one article."""
    llm_score, reason = llm_relevance(
        client, model, criteria, article, tags=tags, examples=examples
    )
    final = combine_scores(llm_score, learned, settings.llm_weight)
    return Score(
        llm_score=llm_score, llm_reason=reason, learned_score=learned, final_score=final
    )
