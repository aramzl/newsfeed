import httpx

from digest.config import FetchSettings
from digest.extract import html_to_text, truncate
from digest.http import HttpFetcher
from digest.models import FetchedItem

FETCH_SETTINGS = FetchSettings(
    user_agent="tests/0.1",
    timeout_seconds=5,
    max_retries=0,
    per_host_delay_seconds=0.0,
    max_links_per_website=5,
)


def fetcher(handler) -> HttpFetcher:
    return HttpFetcher(
        FETCH_SETTINGS,
        client=httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True),
    )


class TestHtmlToText:
    def test_strips_tags(self):
        assert html_to_text("<p>Hello <b>world</b></p>") == "Hello world"

    def test_collapses_whitespace(self):
        assert html_to_text("a\n\n   b") == "a b"

    def test_plain_text_passes_through(self):
        assert html_to_text("already plain") == "already plain"

    def test_empty(self):
        assert html_to_text("") == ""


class TestTruncate:
    def test_short_text_is_untouched(self):
        assert truncate("short", 100) == "short"

    def test_long_text_is_cut_and_marked(self):
        result = truncate("word " * 100, 50)
        assert len(result) <= 52
        assert result.endswith("…")

    def test_cuts_at_a_word_boundary(self):
        assert not truncate("alpha beta gamma delta epsilon", 20).replace(" …", "").endswith("del")


class TestExtractText:
    def test_uses_long_feed_content_without_fetching(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("should not fetch the page")

        from digest.extract import extract_text

        item = FetchedItem(
            source_name="S",
            title="T",
            url="https://a.example/1",
            feed_content="<p>" + ("Substantial sentence of content. " * 60) + "</p>",
        )
        with fetcher(handler) as client:
            text = extract_text(item, client, 10_000)
        assert text and "Substantial sentence" in text

    def test_fetches_the_page_when_the_feed_is_a_teaser(self):
        page = (
            "<html><body><article><p>"
            + ("A real paragraph of article content here. " * 40)
            + "</p></article></body></html>"
        )
        from digest.extract import extract_text

        item = FetchedItem(
            source_name="S",
            title="T",
            url="https://a.example/1",
            feed_content="Read more...",
        )
        with fetcher(lambda request: httpx.Response(200, text=page)) as client:
            text = extract_text(item, client, 10_000)
        assert text and "real paragraph" in text

    def test_returns_none_when_nothing_is_usable(self):
        from digest.extract import extract_text

        item = FetchedItem(source_name="S", title="T", url="https://a.example/1", feed_content="")
        with fetcher(lambda request: httpx.Response(200, text="<html><body></body></html>")) as c:
            assert extract_text(item, c, 10_000) is None

    def test_falls_back_to_a_teaser_when_the_page_fails(self):
        from digest.extract import extract_text

        teaser = "A teaser long enough to be worth keeping. " * 10
        item = FetchedItem(
            source_name="S", title="T", url="https://a.example/1", feed_content=teaser
        )

        def broken(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused", request=request)

        with fetcher(broken) as client:
            text = extract_text(item, client, 10_000)
        assert text and "teaser" in text

    def test_respects_the_truncation_limit(self):
        from digest.extract import extract_text

        item = FetchedItem(
            source_name="S",
            title="T",
            url="https://a.example/1",
            feed_content="word " * 2000,
        )
        with fetcher(lambda request: httpx.Response(200, text="")) as client:
            text = extract_text(item, client, 500)
        assert len(text) <= 505


class TestHeadlineOnly:
    def test_never_fetches_the_page(self):
        from digest.extract import extract_text

        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("headline_only must not fetch the page")

        item = FetchedItem(
            source_name="Google News — X",
            title="Rigetti Signs $100M Agreement - Reuters",
            url="https://news.google.com/rss/articles/CBMiabc",
            feed_content='<a href="https://news.google.com/x">Rigetti Signs $100M Agreement</a>'
            "<font>Reuters</font>",
        )
        with fetcher(handler) as client:
            text = extract_text(item, client, 10_000, headline_only=True)
        assert text is not None
        assert "Rigetti Signs $100M Agreement" in text

    def test_adds_the_publisher_when_the_snippet_differs(self):
        from digest.extract import headline_text

        item = FetchedItem(
            source_name="S",
            title="Headline here",
            url="https://x",
            feed_content="Headline here Some Publisher",
        )
        assert "Some Publisher" in headline_text(item)

    def test_does_not_duplicate_a_snippet_matching_the_title(self):
        from digest.extract import headline_text

        item = FetchedItem(
            source_name="S", title="Headline here", url="https://x", feed_content="Headline"
        )
        assert headline_text(item) == "Headline here"

    def test_never_returns_none(self):
        from digest.extract import extract_text

        item = FetchedItem(source_name="S", title="Just a headline", url="https://x")
        with fetcher(lambda r: httpx.Response(500)) as client:
            assert extract_text(item, client, 10_000, headline_only=True) == "Just a headline"
