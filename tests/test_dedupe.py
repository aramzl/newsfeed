from digest.dedupe import (
    content_hash,
    is_near_duplicate,
    normalize_url,
    title_fingerprint,
    title_similarity,
)


class TestNormalizeUrl:
    def test_strips_utm_parameters(self):
        assert (
            normalize_url("https://example.com/post?utm_source=rss&utm_medium=email")
            == "https://example.com/post"
        )

    def test_strips_other_tracking_parameters(self):
        assert normalize_url("https://example.com/a?fbclid=xyz&gclid=abc") == "https://example.com/a"

    def test_keeps_meaningful_parameters(self):
        assert normalize_url("https://example.com/items?id=42") == "https://example.com/items?id=42"

    def test_keeps_meaningful_parameter_alongside_tracking(self):
        assert (
            normalize_url("https://example.com/items?id=42&utm_campaign=x")
            == "https://example.com/items?id=42"
        )

    def test_sorts_query_parameters(self):
        assert (
            normalize_url("https://example.com/a?b=2&a=1") == "https://example.com/a?a=1&b=2"
        )

    def test_drops_fragment(self):
        assert normalize_url("https://example.com/a#section") == "https://example.com/a"

    def test_lowercases_host_and_drops_www(self):
        assert normalize_url("HTTPS://WWW.Example.COM/Path") == "https://example.com/Path"

    def test_preserves_path_case(self):
        assert normalize_url("https://example.com/CaseSensitive") == "https://example.com/CaseSensitive"

    def test_strips_trailing_slash(self):
        assert normalize_url("https://example.com/a/") == "https://example.com/a"

    def test_keeps_root_slash(self):
        assert normalize_url("https://example.com") == "https://example.com/"

    def test_keeps_nondefault_port(self):
        assert normalize_url("http://example.com:8080/a") == "http://example.com:8080/a"

    def test_drops_default_port(self):
        assert normalize_url("https://example.com:443/a") == "https://example.com/a"

    def test_empty_url(self):
        assert normalize_url("   ") == ""

    def test_two_decorated_urls_for_one_article_collide(self):
        a = normalize_url("https://www.example.com/story?utm_source=twitter#top")
        b = normalize_url("https://example.com/story/?fbclid=123")
        assert a == b


class TestTitleFingerprint:
    def test_identical_titles_match(self):
        assert title_fingerprint("Rust 1.80 released") == title_fingerprint("Rust 1.80 released")

    def test_ignores_punctuation_and_case(self):
        assert title_fingerprint("Rust 1.80 Released!") == title_fingerprint("rust 1 80 released")

    def test_ignores_stopwords_and_word_order(self):
        assert title_fingerprint("The fall of the empire") == title_fingerprint("Empire fall")

    def test_different_titles_differ(self):
        assert title_fingerprint("Rust released") != title_fingerprint("Go released")

    def test_handles_title_of_only_stopwords(self):
        assert title_fingerprint("the and of") == title_fingerprint("the and of")


class TestTitleSimilarity:
    def test_identical(self):
        assert title_similarity("one two three", "one two three") == 1.0

    def test_disjoint(self):
        assert title_similarity("alpha beta", "gamma delta") == 0.0

    def test_partial_overlap(self):
        assert 0.0 < title_similarity("apple orange pear", "apple orange grape") < 1.0

    def test_empty_title(self):
        assert title_similarity("", "anything here") == 0.0


class TestIsNearDuplicate:
    def test_detects_reworded_headline(self):
        others = ["Apple announces new M5 chip for MacBook Pro"]
        assert is_near_duplicate("Apple announces the new M5 chip for MacBook Pro", others)

    def test_ignores_unrelated_headline(self):
        assert not is_near_duplicate("Bank of England holds rates", ["Apple announces M5 chip"])

    def test_empty_candidate_list(self):
        assert not is_near_duplicate("Anything", [])

    def test_threshold_is_respected(self):
        others = ["alpha beta gamma delta"]
        assert is_near_duplicate("alpha beta gamma epsilon", others, threshold=0.5)
        assert not is_near_duplicate("alpha beta gamma epsilon", others, threshold=0.9)


class TestContentHash:
    def test_whitespace_insensitive(self):
        assert content_hash("a  b\n c") == content_hash("a b c")

    def test_different_text_differs(self):
        assert content_hash("hello") != content_hash("world")
