import httpx
import pytest

from digest.config import FetchSettings, Source
from digest.http import FetchError, HttpFetcher
from digest.sources import fetch_source
from digest.sources.rss import parse_feed
from digest.sources.website import (
    discover_article_links,
    discover_feed_url,
    looks_like_article,
)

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


class TestParseFeed:
    def test_parses_entries(self):
        xml = b"""<?xml version="1.0"?><rss version="2.0"><channel>
        <item><title>First</title><link>https://a.example/1</link>
        <description>Body</description></item>
        </channel></rss>"""
        items = parse_feed(xml, "Src")
        assert len(items) == 1
        assert items[0].title == "First"
        assert items[0].url == "https://a.example/1"
        assert items[0].feed_content == "Body"

    def test_prefers_the_longest_content_block(self):
        xml = b"""<?xml version="1.0"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <entry><title>T</title><link href="https://a.example/1"/>
            <summary>short</summary>
            <content type="html">a much longer body than the summary</content>
          </entry>
        </feed>"""
        items = parse_feed(xml, "Src")
        assert items[0].feed_content == "a much longer body than the summary"

    def test_skips_entries_without_a_link_or_title(self):
        xml = b"""<?xml version="1.0"?><rss version="2.0"><channel>
        <item><title>No link</title></item>
        <item><link>https://a.example/2</link></item>
        <item><title>Good</title><link>https://a.example/3</link></item>
        </channel></rss>"""
        assert [item.title for item in parse_feed(xml, "Src")] == ["Good"]

    def test_parses_publication_date(self):
        xml = b"""<?xml version="1.0"?><rss version="2.0"><channel>
        <item><title>T</title><link>https://a.example/1</link>
        <pubDate>Tue, 30 Sep 2026 12:00:00 GMT</pubDate></item>
        </channel></rss>"""
        assert parse_feed(xml, "Src")[0].published_at.year == 2026

    def test_unparseable_feed_raises(self):
        with pytest.raises(ValueError, match="unparseable feed"):
            parse_feed(b"\x00\x01 not a feed at all", "Src")


class TestDiscoverFeedUrl:
    def test_finds_an_rss_alternate_link(self):
        html = (
            '<html><head><link rel="alternate" type="application/rss+xml" '
            'href="/feed.xml"></head><body></body></html>'
        )
        assert discover_feed_url(html, "https://a.example/news") == "https://a.example/feed.xml"

    def test_finds_an_atom_alternate_link(self):
        html = (
            '<html><head><link rel="alternate" type="application/atom+xml" '
            'href="https://a.example/atom"></head></html>'
        )
        assert discover_feed_url(html, "https://a.example/news") == "https://a.example/atom"

    def test_ignores_non_feed_alternates(self):
        html = '<html><head><link rel="alternate" type="text/html" href="/fr/"></head></html>'
        assert discover_feed_url(html, "https://a.example/news") is None

    def test_no_links_at_all(self):
        assert discover_feed_url("<html><body>hi</body></html>", "https://a.example") is None


class TestLooksLikeArticle:
    page = "https://news.example.com/section"

    def test_accepts_a_dated_path(self):
        assert looks_like_article("https://news.example.com/2026/10/02/story", self.page)

    def test_accepts_a_nested_slug(self):
        assert looks_like_article("https://news.example.com/tech/big-story", self.page)

    def test_accepts_a_single_slug_with_a_hyphen(self):
        assert looks_like_article("https://news.example.com/big-story", self.page)

    def test_rejects_the_home_page(self):
        assert not looks_like_article("https://news.example.com/", self.page)

    def test_rejects_another_domain(self):
        assert not looks_like_article("https://other.example/tech/story", self.page)

    def test_accepts_a_subdomain_of_the_page(self):
        assert looks_like_article("https://blog.news.example.com/a/b", self.page)

    def test_rejects_navigation_paths(self):
        for path in ("/tag/python", "/category/news", "/author/jane", "/about/team"):
            assert not looks_like_article(f"https://news.example.com{path}", self.page)

    def test_rejects_assets(self):
        assert not looks_like_article("https://news.example.com/img/a/b.jpg", self.page)

    def test_rejects_non_http_schemes(self):
        assert not looks_like_article("mailto:editor@news.example.com", self.page)


class TestDiscoverArticleLinks:
    def test_collects_links_with_usable_titles(self):
        html = """<html><body>
          <a href="/tech/a-long-enough-headline">A long enough headline here</a>
          <a href="/tech/another-one">Another headline that is long</a>
        </body></html>"""
        links = discover_article_links(html, "https://news.example.com/", 10)
        assert len(links) == 2
        assert links[0][1] == "A long enough headline here"

    def test_skips_short_link_text(self):
        html = '<html><body><a href="/tech/story">more</a></body></html>'
        assert discover_article_links(html, "https://news.example.com/", 10) == []

    def test_deduplicates_and_strips_fragments(self):
        html = """<html><body>
          <a href="/tech/story-one">The first long headline</a>
          <a href="/tech/story-one#comments">The first long headline</a>
        </body></html>"""
        assert len(discover_article_links(html, "https://news.example.com/", 10)) == 1

    def test_respects_the_limit(self):
        anchors = "".join(
            f'<a href="/tech/story-{i}">Headline number {i} is long enough</a>' for i in range(10)
        )
        links = discover_article_links(f"<html><body>{anchors}</body></html>",
                                      "https://news.example.com/", 3)
        assert len(links) == 3

    def test_resolves_relative_urls(self):
        html = '<html><body><a href="story-one-here">A long enough headline</a></body></html>'
        links = discover_article_links(html, "https://news.example.com/tech/", 10)
        assert links[0][0] == "https://news.example.com/tech/story-one-here"

    def test_malformed_html_returns_nothing(self):
        assert discover_article_links("", "https://news.example.com/", 10) == []


class TestFetchSource:
    def test_rss_source(self):
        xml = """<?xml version="1.0"?><rss version="2.0"><channel>
        <item><title>Story</title><link>https://a.example/1</link></item>
        </channel></rss>"""

        with fetcher(lambda request: httpx.Response(200, text=xml)) as client:
            result = fetch_source(
                Source(name="S", type="rss", url="https://a.example/feed"), client, FETCH_SETTINGS
            )
        assert result.ok
        assert len(result.items) == 1

    def test_failure_is_returned_not_raised(self):
        def refuse(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused", request=request)

        with fetcher(refuse) as client:
            result = fetch_source(
                Source(name="S", type="rss", url="https://a.example/feed"), client, FETCH_SETTINGS
            )
        assert not result.ok
        assert "refused" in result.error
        assert result.items == []

    def test_website_source_prefers_a_declared_feed(self):
        feed_xml = """<?xml version="1.0"?><rss version="2.0"><channel>
        <item><title>From the feed</title><link>https://a.example/1</link></item>
        </channel></rss>"""
        page_html = (
            '<html><head><link rel="alternate" type="application/rss+xml" href="/feed.xml">'
            '</head><body><a href="/tech/scraped-story">A scraped headline here</a>'
            "</body></html>"
        )

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/feed.xml":
                return httpx.Response(200, text=feed_xml)
            return httpx.Response(200, text=page_html)

        with fetcher(handler) as client:
            result = fetch_source(
                Source(name="S", type="website", url="https://a.example/news"),
                client,
                FETCH_SETTINGS,
            )
        assert [item.title for item in result.items] == ["From the feed"]

    def test_website_source_falls_back_to_scraping(self):
        page_html = (
            '<html><body><a href="/tech/scraped-story">A scraped headline here</a></body></html>'
        )
        with fetcher(lambda request: httpx.Response(200, text=page_html)) as client:
            result = fetch_source(
                Source(name="S", type="website", url="https://a.example/news"),
                client,
                FETCH_SETTINGS,
            )
        assert [item.title for item in result.items] == ["A scraped headline here"]


class TestHttpFetcher:
    def test_retries_then_succeeds(self):
        attempts = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            attempts["n"] += 1
            if attempts["n"] == 1:
                return httpx.Response(503)
            return httpx.Response(200, text="ok")

        settings = FetchSettings(**{**FETCH_SETTINGS.__dict__, "max_retries": 1})
        client = HttpFetcher(
            settings,
            client=httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True),
        )
        with client:
            assert client.get_text("https://a.example/x") == "ok"
        assert attempts["n"] == 2

    def test_does_not_retry_a_404(self):
        attempts = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            attempts["n"] += 1
            return httpx.Response(404)

        settings = FetchSettings(**{**FETCH_SETTINGS.__dict__, "max_retries": 2})
        client = HttpFetcher(
            settings,
            client=httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True),
        )
        with client, pytest.raises(FetchError, match="HTTP 404"):
            client.get("https://a.example/missing")
        assert attempts["n"] == 1

    def test_sends_the_configured_user_agent(self):
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["ua"] = request.headers.get("user-agent")
            return httpx.Response(200, text="ok")

        with HttpFetcher(FETCH_SETTINGS) as client:
            client._client = httpx.Client(
                transport=httpx.MockTransport(handler),
                headers={"User-Agent": FETCH_SETTINGS.user_agent},
            )
            client.get("https://a.example/x")
        assert seen["ua"] == "tests/0.1"


class TestPerSourceUserAgent:
    def test_override_is_sent_for_an_rss_source(self):
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["ua"] = request.headers.get("user-agent")
            return httpx.Response(200, text='<?xml version="1.0"?><rss><channel></channel></rss>')

        source = Source(
            name="S", type="rss", url="https://a.example/feed", user_agent="python-httpx/0.28.1"
        )
        with HttpFetcher(
            FETCH_SETTINGS,
            client=httpx.Client(
                transport=httpx.MockTransport(handler),
                headers={"User-Agent": FETCH_SETTINGS.user_agent},
                follow_redirects=True,
            ),
        ) as client:
            fetch_source(source, client, FETCH_SETTINGS)

        assert seen["ua"] == "python-httpx/0.28.1"

    def test_default_agent_is_used_without_an_override(self):
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["ua"] = request.headers.get("user-agent")
            return httpx.Response(200, text='<?xml version="1.0"?><rss><channel></channel></rss>')

        source = Source(name="S", type="rss", url="https://a.example/feed")
        with HttpFetcher(
            FETCH_SETTINGS,
            client=httpx.Client(
                transport=httpx.MockTransport(handler),
                headers={"User-Agent": FETCH_SETTINGS.user_agent},
                follow_redirects=True,
            ),
        ) as client:
            fetch_source(source, client, FETCH_SETTINGS)

        assert seen["ua"] == "tests/0.1"

    def test_override_applies_to_a_discovered_feed(self):
        agents: list[str] = []
        page = (
            '<html><head><link rel="alternate" type="application/rss+xml" href="/feed.xml">'
            "</head></html>"
        )

        def handler(request: httpx.Request) -> httpx.Response:
            agents.append(request.headers.get("user-agent"))
            if request.url.path == "/feed.xml":
                return httpx.Response(200, text='<?xml version="1.0"?><rss><channel></channel></rss>')
            return httpx.Response(200, text=page)

        source = Source(
            name="S", type="website", url="https://a.example/news", user_agent="custom/1.0"
        )
        with HttpFetcher(
            FETCH_SETTINGS,
            client=httpx.Client(
                transport=httpx.MockTransport(handler),
                headers={"User-Agent": FETCH_SETTINGS.user_agent},
                follow_redirects=True,
            ),
        ) as client:
            fetch_source(source, client, FETCH_SETTINGS)

        assert agents == ["custom/1.0", "custom/1.0"]
