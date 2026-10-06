from datetime import date

from digest.models import Article, DigestItem, Score
from digest.render import (
    SEPARATOR,
    add_part_labels,
    build_messages,
    format_alert,
    format_digest,
    format_item,
    pack_blocks,
)


def item(position=1, short_id="ab12", title="A title", summary="A summary.", score=0.8):
    return DigestItem(
        short_id=short_id,
        position=position,
        article=Article(
            id=position,
            source_name="Source",
            title=title,
            url_normalized=f"https://example.com/{position}",
            url_original=f"https://example.com/{position}",
            text="body",
        ),
        summary=summary,
        score=Score(llm_score=score, llm_reason="reason", learned_score=None, final_score=score),
    )


class TestFormatItem:
    def test_contains_everything_needed_to_act(self):
        block = format_item(item())
        assert "[ab12]" in block
        assert "A title" in block
        assert "A summary." in block
        assert "https://example.com/1" in block
        assert "Source · 0.80" in block


class TestPackBlocks:
    def test_single_message_when_everything_fits(self):
        assert pack_blocks(["a", "b"], 100) == ["a" + SEPARATOR + "b"]

    def test_splits_at_block_boundaries(self):
        blocks = ["x" * 40, "y" * 40, "z" * 40]
        messages = pack_blocks(blocks, 90)
        assert messages == ["x" * 40 + SEPARATOR + "y" * 40, "z" * 40]

    def test_never_exceeds_the_limit(self):
        blocks = [f"block {i} " + "c" * 30 for i in range(12)]
        for message in pack_blocks(blocks, 120):
            assert len(message) <= 120

    def test_oversized_block_is_hard_wrapped(self):
        messages = pack_blocks(["word " * 100], 100)
        assert len(messages) > 1
        for message in messages:
            assert len(message) <= 100

    def test_oversized_block_prefers_line_boundaries(self):
        block = "\n".join(["line one here", "line two here", "line three here"] * 5)
        messages = pack_blocks([block], 60)
        assert all(not message.startswith(" ") for message in messages)

    def test_empty_blocks_are_skipped(self):
        assert pack_blocks(["a", "", "b"], 100) == ["a" + SEPARATOR + "b"]

    def test_no_blocks(self):
        assert pack_blocks([], 100) == []


class TestAddPartLabels:
    def test_single_message_is_untouched(self):
        assert add_part_labels(["only"]) == ["only"]

    def test_multiple_messages_are_labelled(self):
        labelled = add_part_labels(["a", "b", "c"])
        assert labelled[0].endswith("(1/3)")
        assert labelled[2].endswith("(3/3)")


class TestBuildMessages:
    def test_header_counts_the_items(self):
        messages = build_messages([item(1), item(2, short_id="cd34")], date(2026, 10, 2), 2000)
        assert "2 articles" in messages[0]

    def test_singular_header(self):
        messages = build_messages([item()], date(2026, 10, 2), 2000)
        assert "1 article" in messages[0]

    def test_includes_a_rating_hint(self):
        messages = build_messages([item()], date(2026, 10, 2), 2000)
        assert "digest rate" in " ".join(messages)

    def test_empty_digest_still_sends_one_message(self):
        messages = build_messages([], date(2026, 10, 2), 2000)
        assert len(messages) == 1
        assert "Nothing cleared" in messages[0]

    def test_long_digest_splits_and_labels(self):
        items = [
            item(i, short_id=f"id{i:02d}", summary="A fairly long summary sentence. " * 4)
            for i in range(1, 11)
        ]
        messages = build_messages(items, date(2026, 10, 2), 600)
        assert len(messages) > 1
        assert messages[0].endswith(f"(1/{len(messages)})")

    def test_every_item_survives_splitting(self):
        items = [item(i, short_id=f"id{i:02d}") for i in range(1, 9)]
        joined = " ".join(build_messages(items, date(2026, 10, 2), 300))
        for i in range(1, 9):
            assert f"id{i:02d}" in joined


class TestFormatDigest:
    def test_renders_every_item(self):
        text = format_digest([item(1), item(2, short_id="cd34")], date(2026, 10, 2))
        assert "[ab12]" in text and "[cd34]" in text

    def test_empty(self):
        assert "Nothing cleared" in format_digest([], date(2026, 10, 2))


class TestFormatAlert:
    def test_names_status_errors_and_log(self):
        text = format_alert("partial", ["Feed A: timeout"], "/tmp/digest.log")
        assert "partial" in text
        assert "Feed A: timeout" in text
        assert "/tmp/digest.log" in text

    def test_truncates_a_long_error_list(self):
        text = format_alert("failed", [f"error {i}" for i in range(10)], "/tmp/x.log")
        assert "and 6 more" in text


class TestHeadlineOnlyRendering:
    def test_item_with_no_summary_has_no_blank_line(self):
        block = format_item(item(summary=""))
        assert "\n\n" not in block
        assert "A title" in block
        assert "https://example.com/1" in block

    def test_link_is_still_present_without_a_summary(self):
        messages = build_messages([item(summary="")], date(2026, 10, 2), 2000)
        assert "https://example.com/1" in " ".join(messages)

    def test_source_attribution_survives(self):
        assert "Source · 0.80" in format_item(item(summary=""))
