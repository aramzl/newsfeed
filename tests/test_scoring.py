import math

import pytest

from digest.models import Article
from digest.ollama import OllamaError
from digest.scoring import (
    build_relevance_prompt,
    combine_scores,
    llm_relevance,
    normalize_llm_score,
)


def article(title="Postgres vacuum internals", text="Long body text about vacuum."):
    return Article(
        id=1,
        source_name="Example Blog",
        title=title,
        url_normalized="https://example.com/a",
        url_original="https://example.com/a",
        text=text,
    )


class TestCombineScores:
    def test_llm_only_when_learned_is_absent(self):
        assert combine_scores(0.8, None, llm_weight=0.7) == 0.8

    def test_weighted_blend(self):
        assert combine_scores(1.0, 0.0, llm_weight=0.7) == pytest.approx(0.7)
        assert combine_scores(0.0, 1.0, llm_weight=0.7) == pytest.approx(0.3)

    def test_midpoint(self):
        assert combine_scores(0.6, 0.4, llm_weight=0.5) == pytest.approx(0.5)

    def test_full_llm_weight_ignores_learned(self):
        assert combine_scores(0.9, 0.1, llm_weight=1.0) == pytest.approx(0.9)

    def test_zero_llm_weight_uses_only_learned(self):
        assert combine_scores(0.9, 0.1, llm_weight=0.0) == pytest.approx(0.1)

    def test_result_is_clamped(self):
        assert combine_scores(5.0, None, llm_weight=0.7) == 1.0
        assert combine_scores(-5.0, None, llm_weight=0.7) == 0.0

    def test_out_of_range_weight_is_clamped(self):
        assert combine_scores(1.0, 0.0, llm_weight=3.0) == pytest.approx(1.0)
        assert combine_scores(1.0, 0.0, llm_weight=-3.0) == pytest.approx(0.0)


class TestNormalizeLlmScore:
    def test_passes_through_unit_range(self):
        assert normalize_llm_score(0.55) == 0.55

    def test_accepts_string_number(self):
        assert normalize_llm_score("0.4") == pytest.approx(0.4)

    def test_rescales_zero_to_ten_scale(self):
        assert normalize_llm_score(7) == pytest.approx(0.7)

    def test_rescales_percentage(self):
        assert normalize_llm_score(85) == pytest.approx(0.85)

    def test_clamps_above_range(self):
        assert normalize_llm_score(500) == 1.0

    def test_clamps_negative(self):
        assert normalize_llm_score(-2) == 0.0

    def test_boundaries_are_not_rescaled(self):
        assert normalize_llm_score(1) == 1.0
        assert normalize_llm_score(0) == 0.0

    def test_rejects_non_numeric(self):
        with pytest.raises(ValueError):
            normalize_llm_score("very relevant")

    def test_rejects_nan(self):
        with pytest.raises(ValueError):
            normalize_llm_score(math.nan)


class TestBuildRelevancePrompt:
    def test_includes_criteria_and_article(self):
        prompt = build_relevance_prompt("I like databases.", article())
        assert "I like databases." in prompt
        assert "Postgres vacuum internals" in prompt
        assert "Example Blog" in prompt

    def test_omits_example_section_without_examples(self):
        assert "rated recently" not in build_relevance_prompt("c", article())

    def test_includes_few_shot_examples(self):
        prompt = build_relevance_prompt(
            "c", article(), examples=[("Great piece", "Blog", "good"), ("Junk", "Site", "bad")]
        )
        assert "[GOOD] Great piece (Blog)" in prompt
        assert "[BAD] Junk (Site)" in prompt

    def test_includes_tags(self):
        assert "databases, sql" in build_relevance_prompt(
            "c", article(), tags=["databases", "sql"]
        )

    def test_truncates_long_body(self):
        prompt = build_relevance_prompt("c", article(text="x" * 10_000))
        assert len(prompt) < 6_000


class FakeClient:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def generate_json(self, model, prompt, temperature=0.0):
        self.calls.append((model, prompt))
        return self.payload


class TestLlmRelevance:
    def test_returns_score_and_reason(self):
        client = FakeClient({"score": 0.82, "reason": "Matches the database interest."})
        score, reason = llm_relevance(client, "m", "criteria", article())
        assert score == pytest.approx(0.82)
        assert reason == "Matches the database interest."

    def test_uses_the_configured_model(self):
        client = FakeClient({"score": 0.5, "reason": "ok"})
        llm_relevance(client, "my-model:7b", "criteria", article())
        assert client.calls[0][0] == "my-model:7b"

    def test_missing_score_is_an_error(self):
        with pytest.raises(OllamaError):
            llm_relevance(FakeClient({"reason": "forgot the score"}), "m", "c", article())

    def test_missing_reason_gets_a_placeholder(self):
        _, reason = llm_relevance(FakeClient({"score": 0.3}), "m", "c", article())
        assert reason == "no reason given"


class TestCriteriaAuthority:
    """The criteria file must be able to override the prompt's own defaults."""

    def test_prompt_defers_to_criteria_scoring_bands(self):
        prompt = build_relevance_prompt("My own 0-1 bands are …", article())
        assert "follow those" in prompt

    def test_prompt_allows_extra_output_fields(self):
        prompt = build_relevance_prompt("Also return a topic field.", article())
        assert "further fields" in prompt

    def test_extra_fields_in_the_response_are_ignored(self):
        """A criteria file asking for a `topic` field must not break scoring."""
        client = FakeClient({"score": 0.82, "reason": "primary source", "topic": "iam"})
        score, reason = llm_relevance(client, "m", "criteria", article())
        assert score == pytest.approx(0.82)
        assert reason == "primary source"
