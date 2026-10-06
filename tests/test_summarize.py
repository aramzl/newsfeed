
from digest.config import SummarySettings
from digest.models import Article
from digest.summarize import MIN_SUMMARY_INPUT_CHARS, summarize_article

SETTINGS = SummarySettings(max_sentences=3, max_input_chars=4000)


class RecordingClient:
    def __init__(self, response="A generated summary."):
        self.calls = 0
        self._response = response

    def generate(self, model, prompt, temperature=0.0, json_format=False):
        self.calls += 1
        return self._response


def article(text="x", headline_only=False):
    return Article(
        id=1, source_name="S", title="A headline about a thing",
        url_normalized="https://x", url_original="https://x",
        text=text, headline_only=headline_only,
    )


class TestSummarizeArticle:
    def test_headline_only_gets_no_summary_and_no_model_call(self):
        client = RecordingClient()
        assert summarize_article(client, "m", article(headline_only=True), SETTINGS) == ""
        assert client.calls == 0

    def test_thin_text_is_used_verbatim_rather_than_invented(self):
        client = RecordingClient()
        text = "A short factual sentence about the event."
        assert summarize_article(client, "m", article(text=text), SETTINGS) == text
        assert client.calls == 0

    def test_full_article_is_summarized_by_the_model(self):
        client = RecordingClient()
        long_text = "A substantial sentence of real article content. " * 20
        assert len(long_text) >= MIN_SUMMARY_INPUT_CHARS
        assert summarize_article(client, "m", article(text=long_text), SETTINGS) == (
            "A generated summary."
        )
        assert client.calls == 1

    def test_empty_model_output_falls_back_to_the_lead(self):
        client = RecordingClient(response="")
        long_text = "First real sentence. Second real sentence. " * 20
        result = summarize_article(client, "m", article(text=long_text), SETTINGS)
        assert result.startswith("First real sentence.")


from digest.summarize import build_summary_prompt, clean_summary, parse_facets


class TestParseFacets:
    def test_reads_the_three_labels(self):
        facets = parse_facets("New: a thing.\nImpact: broad.\nAction: upgrade to 2.1.")
        assert facets == {"New": "a thing.", "Impact": "broad.", "Action": "upgrade to 2.1."}

    def test_is_case_insensitive(self):
        assert parse_facets("NEW: a thing.")["New"] == "a thing."

    def test_tolerates_markdown_bold(self):
        assert parse_facets("**Action:** patch now.")["Action"] == "patch now."

    def test_joins_wrapped_lines(self):
        facets = parse_facets("New: a long finding\nthat wrapped onto a second line.")
        assert facets["New"] == "a long finding that wrapped onto a second line."

    def test_unlabelled_text_yields_nothing(self):
        assert parse_facets("Just some prose about a thing.") == {}


class TestCleanSummary:
    def test_keeps_the_facets_in_canonical_order(self):
        raw = "Action: upgrade.\nNew: a flaw.\nImpact: everyone."
        assert clean_summary(raw, 2).splitlines() == [
            "New: a flaw.",
            "Impact: everyone.",
            "Action: upgrade.",
        ]

    def test_drops_filler_answers(self):
        raw = "New: a release.\nImpact: minor.\nAction: not stated."
        assert "Action" not in clean_summary(raw, 2)

    def test_drops_a_missing_facet(self):
        assert clean_summary("New: a release.", 2) == "New: a release."

    def test_caps_sentences_per_line(self):
        raw = "New: One. Two. Three.\nImpact: One. Two. Three."
        for line in clean_summary(raw, 2).splitlines():
            assert line.count(".") <= 2

    def test_falls_back_to_prose_when_unlabelled(self):
        assert clean_summary("A plain summary sentence.", 2) == "A plain summary sentence."

    def test_strips_code_fences(self):
        assert clean_summary("```\nNew: a flaw.\n```", 2) == "New: a flaw."

    def test_empty_input(self):
        assert clean_summary("   ", 2) == ""


class TestSummaryPrompt:
    def _prompt(self):
        long_text = "A substantial sentence of real article content. " * 30
        return build_summary_prompt(article(text=long_text), SETTINGS)

    def test_asks_for_all_three_facets(self):
        prompt = self._prompt()
        for label in ("New:", "Impact:", "Action:"):
            assert label in prompt

    def test_makes_the_action_line_mandatory_for_advisories(self):
        prompt = self._prompt()
        assert "REQUIRED" in prompt
        assert "vulnerability" in prompt

    def test_forbids_invented_specifics(self):
        assert "Invent nothing" in self._prompt()

    def test_forbids_filler_answers(self):
        assert "Never write" in self._prompt()

    def test_interpolates_the_sentence_cap(self):
        assert "at most 3 sentence(s)" in build_summary_prompt(
            article(text="x" * 1000), SummarySettings(max_sentences=3, max_input_chars=4000)
        )

    def test_truncates_the_article(self):
        settings = SummarySettings(max_sentences=2, max_input_chars=500)
        assert len(build_summary_prompt(article(text="word " * 5000), settings)) < 2500
