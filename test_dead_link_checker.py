"""
Unit tests for dead_link_checker.py

Tests every component: URL utilities, HTML parsing, dead-link classification,
dedup logic, BFS crawl logic (with mocked HTTP/browser), and CSV output.
"""

import csv
import json
import os
import tempfile
from unittest.mock import MagicMock, patch

import pytest

# Import the module under test
from dead_link_checker import (
    DEAD_STATUS_CODES,
    HEAD_RETRY_CODES,
    TRANSIENT_STATUS_CODES,
    LinkParser,
    bare_hostname,
    build_summary,
    check_links_parallel,
    check_single_link,
    crawl_site,
    fetch_page_html,
    is_dead_status,
    load_domains,
    normalize_and_filter,
    normalize_domain,
    normalize_for_dedup,
    parse_links_from_html,
    write_detail_csv,
    write_summary_csv,
)

# ─── Test Config ────────────────────────────────────────────────────────────
TEST_CONFIG = {
    "MAX_LINKS_FROM_HOMEPAGE": 200,
    "LINK_CHECK_WORKERS": 2,
    "LINK_CHECK_TIMEOUT": 3,
    "CRAWL_MAX_DEPTH": 5,
    "CRAWL_MAX_PAGES_PER_DEPTH": 100,
    "CRAWL_MAX_TOTAL": 1000,
    "PAGE_FETCH_TIMEOUT": 5,
    "PAGE_FETCH_WORKERS": 4,
    "MAX_RETRIES": 1,
    "MAX_CONNECTIONS_PER_HOST": 6,
    "USER_AGENT": "TestBot/1.0",
}


# ═══════════════════════════════════════════════════════════════════════════
# 1. is_dead_status
# ═══════════════════════════════════════════════════════════════════════════
class TestIsDeadStatus:
    def test_404_is_dead(self):
        assert is_dead_status(404) is True

    def test_410_is_dead(self):
        assert is_dead_status(410) is True

    def test_451_is_dead(self):
        assert is_dead_status(451) is True

    def test_500_is_dead(self):
        assert is_dead_status(500) is True

    def test_502_is_dead(self):
        assert is_dead_status(502) is True

    def test_503_is_dead(self):
        assert is_dead_status(503) is True

    def test_599_is_dead(self):
        assert is_dead_status(599) is True

    def test_200_is_alive(self):
        assert is_dead_status(200) is False

    def test_301_is_alive(self):
        assert is_dead_status(301) is False

    def test_302_is_alive(self):
        assert is_dead_status(302) is False

    def test_401_is_alive(self):
        assert is_dead_status(401) is False

    def test_403_is_alive(self):
        assert is_dead_status(403) is False

    def test_429_is_alive(self):
        assert is_dead_status(429) is False

    def test_exception_string_is_dead(self):
        assert is_dead_status("ConnectionError") is True

    def test_timeout_string_is_dead(self):
        assert is_dead_status("Timeout") is True

    def test_none_is_dead(self):
        # None is not an int, so treated as exception → dead
        assert is_dead_status(None) is True

    # ── Miscategorization regression tests ──
    def test_999_is_alive(self):
        # LinkedIn returns 999 as anti-bot; the URL still works for users.
        assert is_dead_status(999) is False

    def test_600_is_alive(self):
        # Non-standard codes >= 600 are not real HTTP errors.
        assert is_dead_status(666) is False

    def test_700_is_alive(self):
        assert is_dead_status(700) is False

    def test_520_is_dead_but_retryable(self):
        # Cloudflare 520 is a 5xx so still dead by status, but listed as transient.
        from dead_link_checker import TRANSIENT_STATUS_CODES
        assert is_dead_status(520) is True
        assert 520 in TRANSIENT_STATUS_CODES

    def test_522_in_transient(self):
        from dead_link_checker import TRANSIENT_STATUS_CODES
        assert 522 in TRANSIENT_STATUS_CODES

    def test_524_in_transient(self):
        from dead_link_checker import TRANSIENT_STATUS_CODES
        assert 524 in TRANSIENT_STATUS_CODES


# ═══════════════════════════════════════════════════════════════════════════
# 1b. HEAD-says-dead retried with GET (Box.com regression)
# ═══════════════════════════════════════════════════════════════════════════
class TestHeadDeadRetriedWithGet:
    @patch("dead_link_checker.requests.request")
    def test_head_404_get_200_is_alive(self, mock_request):
        """Box.com case: HEAD says 404 but GET says 200. Should be alive."""
        head_resp = MagicMock()
        head_resp.status_code = 404
        get_resp = MagicMock()
        get_resp.status_code = 200
        get_resp.url = "https://example.com/file.pdf"
        mock_request.side_effect = [head_resp, get_resp]

        result = check_single_link(
            "https://example.com/file.pdf", "https://example.com",
            "PDF", 0, TEST_CONFIG
        )
        assert result["status"] == 200
        assert result["is_dead"] is False
        assert mock_request.call_count == 2
        assert mock_request.call_args_list[0][0][0] == "HEAD"
        assert mock_request.call_args_list[1][0][0] == "GET"

    @patch("dead_link_checker.requests.request")
    def test_head_404_get_404_stays_dead(self, mock_request):
        """Real dead link: both HEAD and GET return 404. Stays dead."""
        resp_404 = MagicMock()
        resp_404.status_code = 404
        resp_404.url = "https://example.com/missing"
        mock_request.return_value = resp_404

        result = check_single_link(
            "https://example.com/missing", "https://example.com",
            "Missing", 0, TEST_CONFIG
        )
        assert result["status"] == 404
        assert result["is_dead"] is True
        assert mock_request.call_count == 2  # HEAD then GET

    @patch("dead_link_checker.requests.request")
    def test_head_500_get_200_is_alive(self, mock_request):
        """HEAD 500 but GET 200 (some misconfigured servers). Should be alive."""
        head_resp = MagicMock()
        head_resp.status_code = 500
        get_resp = MagicMock()
        get_resp.status_code = 200
        get_resp.url = "https://example.com/page"
        mock_request.side_effect = [head_resp, get_resp]

        result = check_single_link(
            "https://example.com/page", "https://example.com",
            "Page", 0, TEST_CONFIG
        )
        assert result["status"] == 200
        assert result["is_dead"] is False

    @patch("dead_link_checker.requests.request")
    def test_head_999_no_unnecessary_get(self, mock_request):
        """LinkedIn 999 on HEAD is not dead, so no GET retry needed."""
        resp_999 = MagicMock()
        resp_999.status_code = 999
        resp_999.url = "https://linkedin.com/in/someone"
        mock_request.return_value = resp_999

        result = check_single_link(
            "https://linkedin.com/in/someone", "https://example.com",
            "Profile", 0, TEST_CONFIG
        )
        assert result["status"] == 999
        assert result["is_dead"] is False
        # Only one call — no retry because 999 is not "dead"
        assert mock_request.call_count == 1


# ═══════════════════════════════════════════════════════════════════════════
# 2. normalize_and_filter
# ═══════════════════════════════════════════════════════════════════════════
class TestNormalizeAndFilter:
    BASE = "https://www.example.com/page/"

    def test_relative_url(self):
        result = normalize_and_filter("about", self.BASE)
        assert result == "https://www.example.com/page/about"

    def test_absolute_url(self):
        result = normalize_and_filter("https://other.com/test", self.BASE)
        assert result == "https://other.com/test"

    def test_root_relative(self):
        result = normalize_and_filter("/contact", self.BASE)
        assert result == "https://www.example.com/contact"

    def test_strips_fragment(self):
        result = normalize_and_filter("/page#section", self.BASE)
        assert result == "https://www.example.com/page"

    def test_skip_anchor_only(self):
        assert normalize_and_filter("#top", self.BASE) is None

    def test_skip_mailto(self):
        assert normalize_and_filter("mailto:test@test.com", self.BASE) is None

    def test_skip_tel(self):
        assert normalize_and_filter("tel:+1234567890", self.BASE) is None

    def test_skip_javascript(self):
        assert normalize_and_filter("javascript:void(0)", self.BASE) is None

    def test_skip_data_scheme(self):
        assert normalize_and_filter("data:text/html,hello", self.BASE) is None

    def test_skip_ftp(self):
        assert normalize_and_filter("ftp://files.example.com/doc", self.BASE) is None

    def test_empty_href(self):
        assert normalize_and_filter("", self.BASE) is None

    def test_none_href(self):
        assert normalize_and_filter(None, self.BASE) is None

    def test_whitespace_stripped(self):
        result = normalize_and_filter("  /about  ", self.BASE)
        assert result == "https://www.example.com/about"

    def test_http_url_passes(self):
        result = normalize_and_filter("http://example.com/page", self.BASE)
        assert result == "http://example.com/page"


# ═══════════════════════════════════════════════════════════════════════════
# 3. normalize_for_dedup
# ═══════════════════════════════════════════════════════════════════════════
class TestNormalizeForDedup:
    def test_strips_trailing_slash(self):
        assert normalize_for_dedup("https://example.com/") == "https://example.com"

    def test_lowercases_scheme_and_host(self):
        result = normalize_for_dedup("HTTPS://WWW.EXAMPLE.COM/Page")
        assert result == "https://www.example.com/Page"

    def test_preserves_path_case(self):
        result = normalize_for_dedup("https://example.com/About-Us")
        assert result == "https://example.com/About-Us"

    def test_same_url_deduplicates(self):
        a = normalize_for_dedup("https://Example.com/path/")
        b = normalize_for_dedup("https://example.com/path")
        assert a == b

    def test_different_paths_differ(self):
        a = normalize_for_dedup("https://example.com/a")
        b = normalize_for_dedup("https://example.com/b")
        assert a != b


# ═══════════════════════════════════════════════════════════════════════════
# 4. bare_hostname
# ═══════════════════════════════════════════════════════════════════════════
class TestBareHostname:
    def test_strips_www(self):
        assert bare_hostname("https://www.example.com/page") == "example.com"

    def test_no_www(self):
        assert bare_hostname("https://example.com/page") == "example.com"

    def test_subdomain_preserved(self):
        assert bare_hostname("https://blog.example.com") == "blog.example.com"

    def test_www_subdomain(self):
        # www.blog.example.com → blog.example.com
        assert bare_hostname("https://www.blog.example.com") == "blog.example.com"

    def test_port_stripped(self):
        assert bare_hostname("https://example.com:8080/page") == "example.com"

    def test_uppercase_lowered(self):
        assert bare_hostname("https://WWW.EXAMPLE.COM") == "example.com"

    def test_widget_domain_not_mangled(self):
        """Regression: lstrip('www.') would mangle domains starting with 'w'."""
        assert bare_hostname("https://www.widgets.com") == "widgets.com"


# ═══════════════════════════════════════════════════════════════════════════
# 5. normalize_domain
# ═══════════════════════════════════════════════════════════════════════════
class TestNormalizeDomain:
    def test_adds_https(self):
        assert normalize_domain("example.com") == "https://example.com"

    def test_preserves_https(self):
        assert normalize_domain("https://example.com") == "https://example.com"

    def test_preserves_http(self):
        assert normalize_domain("http://example.com") == "http://example.com"

    def test_strips_whitespace(self):
        assert normalize_domain("  example.com  ") == "https://example.com"

    def test_empty_returns_none(self):
        assert normalize_domain("") is None

    def test_whitespace_only_returns_none(self):
        assert normalize_domain("   ") is None


# ═══════════════════════════════════════════════════════════════════════════
# 6. LinkParser / parse_links_from_html
# ═══════════════════════════════════════════════════════════════════════════
class TestLinkParser:
    def test_basic_link(self):
        html = '<a href="/about">About Us</a>'
        links = parse_links_from_html(html, "https://example.com")
        assert len(links) == 1
        assert links[0] == ("https://example.com/about", "About Us")

    def test_multiple_links(self):
        html = """
        <a href="/a">Link A</a>
        <a href="/b">Link B</a>
        <a href="/c">Link C</a>
        """
        links = parse_links_from_html(html, "https://example.com")
        assert len(links) == 3

    def test_nested_tags_in_link(self):
        html = '<a href="/team"><span>Our</span> <em>Team</em></a>'
        links = parse_links_from_html(html, "https://example.com")
        assert len(links) == 1
        assert links[0][1] == "Our Team"

    def test_link_with_no_text(self):
        html = '<a href="/img"><img src="pic.jpg"/></a>'
        links = parse_links_from_html(html, "https://example.com")
        assert len(links) == 1
        assert links[0][0] == "https://example.com/img"
        assert links[0][1] == ""

    def test_mailto_filtered_out(self):
        html = '<a href="mailto:test@test.com">Email</a>'
        links = parse_links_from_html(html, "https://example.com")
        assert len(links) == 0

    def test_anchor_only_filtered(self):
        html = '<a href="#section">Jump</a>'
        links = parse_links_from_html(html, "https://example.com")
        assert len(links) == 0

    def test_no_href_attribute(self):
        html = '<a name="anchor">No href</a>'
        links = parse_links_from_html(html, "https://example.com")
        assert len(links) == 0

    def test_relative_url_resolved(self):
        html = '<a href="sub/page">Sub</a>'
        links = parse_links_from_html(html, "https://example.com/dir/")
        assert links[0][0] == "https://example.com/dir/sub/page"

    def test_absolute_url_preserved(self):
        html = '<a href="https://other.com/page">Other</a>'
        links = parse_links_from_html(html, "https://example.com")
        assert links[0][0] == "https://other.com/page"

    def test_malformed_html_no_crash(self):
        html = '<a href="/ok">OK<a href="/broken">'
        links = parse_links_from_html(html, "https://example.com")
        # Should not crash, may extract partial results
        assert isinstance(links, list)

    def test_empty_html(self):
        links = parse_links_from_html("", "https://example.com")
        assert links == []

    # ── Phantom-link regression tests (Dan Bednar feedback) ──
    def test_anchors_in_script_tags_ignored(self):
        """JSON-LD or JS-template anchors must not be picked up as real links."""
        html = """
        <html><body>
          <a href="/real-page">Real Link</a>
          <script type="application/ld+json">
            {"url": "https://example.com/phantom1"}
            <a href="/phantom2">Inside Script</a>
          </script>
        </body></html>
        """
        links = parse_links_from_html(html, "https://example.com")
        urls = [u for u, _ in links]
        assert "https://example.com/real-page" in urls
        assert "https://example.com/phantom2" not in urls

    def test_anchors_in_style_tags_ignored(self):
        html = '<style>a[href="/css-phantom"] { color: red; }</style><a href="/real">R</a>'
        # style content shouldn't matter, but make sure real link still found
        links = parse_links_from_html(html, "https://example.com")
        urls = [u for u, _ in links]
        assert "https://example.com/real" in urls
        assert "https://example.com/css-phantom" not in urls

    def test_anchors_in_noscript_ignored(self):
        html = '<noscript><a href="/noscript-phantom">x</a></noscript><a href="/real">R</a>'
        links = parse_links_from_html(html, "https://example.com")
        urls = [u for u, _ in links]
        assert "https://example.com/real" in urls
        assert "https://example.com/noscript-phantom" not in urls

    def test_anchors_in_template_ignored(self):
        html = '<template><a href="/template-phantom">x</a></template><a href="/real">R</a>'
        links = parse_links_from_html(html, "https://example.com")
        urls = [u for u, _ in links]
        assert "https://example.com/real" in urls
        assert "https://example.com/template-phantom" not in urls

    def test_real_link_after_script_still_found(self):
        """Make sure skip-tracking resets after </script>."""
        html = """
        <a href="/before">Before</a>
        <script>var x = '<a href="/inside">'</script>
        <a href="/after">After</a>
        """
        links = parse_links_from_html(html, "https://example.com")
        urls = [u for u, _ in links]
        assert "https://example.com/before" in urls
        assert "https://example.com/after" in urls
        assert "https://example.com/inside" not in urls


# ═══════════════════════════════════════════════════════════════════════════
# 7. check_single_link (mocked HTTP)
# ═══════════════════════════════════════════════════════════════════════════
class TestCheckSingleLink:
    @patch("dead_link_checker.requests.request")
    def test_200_ok(self, mock_request):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.url = "https://example.com/page"
        mock_request.return_value = mock_resp

        result = check_single_link(
            "https://example.com/page", "https://example.com",
            "Page", 0, TEST_CONFIG
        )
        assert result["status"] == 200
        assert result["is_dead"] is False
        assert result["actual_url"] == "https://example.com/page"

    @patch("dead_link_checker.requests.request")
    def test_head_first(self, mock_request):
        """Verify HEAD is tried before GET (industry standard)."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.url = "https://example.com/page"
        mock_request.return_value = mock_resp

        check_single_link(
            "https://example.com/page", "https://example.com",
            "Page", 0, TEST_CONFIG
        )
        # First call should be HEAD
        first_call = mock_request.call_args_list[0]
        assert first_call[0][0] == "HEAD"

    @patch("dead_link_checker.requests.request")
    def test_head_405_retries_with_get(self, mock_request):
        """If HEAD returns 405, retry with GET."""
        head_resp = MagicMock()
        head_resp.status_code = 405
        get_resp = MagicMock()
        get_resp.status_code = 200
        get_resp.url = "https://example.com/page"
        mock_request.side_effect = [head_resp, get_resp]

        result = check_single_link(
            "https://example.com/page", "https://example.com",
            "Page", 0, TEST_CONFIG
        )
        assert result["status"] == 200
        assert result["is_dead"] is False
        assert mock_request.call_count == 2
        assert mock_request.call_args_list[0][0][0] == "HEAD"
        assert mock_request.call_args_list[1][0][0] == "GET"

    @patch("dead_link_checker.requests.request")
    def test_transient_502_retries(self, mock_request):
        """Transient 502 should be retried once."""
        first_resp = MagicMock()
        first_resp.status_code = 502
        second_resp = MagicMock()
        second_resp.status_code = 200
        second_resp.url = "https://example.com/page"
        mock_request.side_effect = [first_resp, second_resp]

        result = check_single_link(
            "https://example.com/page", "https://example.com",
            "Page", 0, {**TEST_CONFIG, "MAX_RETRIES": 1}
        )
        assert result["status"] == 200
        assert result["is_dead"] is False

    @patch("dead_link_checker.requests.request")
    def test_connection_error_retries_then_dead(self, mock_request):
        """Connection error retries once, then marks dead."""
        import requests as req
        mock_request.side_effect = req.ConnectionError("DNS failed")

        result = check_single_link(
            "https://nonexistent.invalid", "https://example.com",
            "Bad", 0, TEST_CONFIG
        )
        assert result["status"] == "ConnectionError"
        assert result["is_dead"] is True
        # HEAD + 1 retry = 2 calls
        assert mock_request.call_count == 2

    @patch("dead_link_checker.requests.request")
    def test_404_dead(self, mock_request):
        mock_resp = MagicMock()
        mock_resp.status_code = 404
        mock_resp.url = "https://example.com/missing"
        mock_request.return_value = mock_resp

        result = check_single_link(
            "https://example.com/missing", "https://example.com",
            "Missing", 0, TEST_CONFIG
        )
        assert result["status"] == 404
        assert result["is_dead"] is True

    @patch("dead_link_checker.requests.request")
    def test_500_dead(self, mock_request):
        """500 is transient — retries once, if still 500, marks dead."""
        mock_resp = MagicMock()
        mock_resp.status_code = 500
        mock_resp.url = "https://example.com/error"
        mock_request.return_value = mock_resp

        result = check_single_link(
            "https://example.com/error", "https://example.com",
            "Error", 1, TEST_CONFIG
        )
        assert result["status"] == 500
        assert result["is_dead"] is True

    @patch("dead_link_checker.requests.request")
    def test_403_alive(self, mock_request):
        mock_resp = MagicMock()
        mock_resp.status_code = 403
        mock_resp.url = "https://example.com/private"
        mock_request.return_value = mock_resp

        result = check_single_link(
            "https://example.com/private", "https://example.com",
            "Private", 0, TEST_CONFIG
        )
        assert result["status"] == 403
        assert result["is_dead"] is False

    @patch("dead_link_checker.requests.request")
    def test_redirect_captured(self, mock_request):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.url = "https://example.com/new-page"
        mock_request.return_value = mock_resp

        result = check_single_link(
            "https://example.com/old-page", "https://example.com",
            "Old", 0, TEST_CONFIG
        )
        assert result["expected_url"] == "https://example.com/old-page"
        assert result["actual_url"] == "https://example.com/new-page"
        assert result["is_dead"] is False

    @patch("dead_link_checker.requests.request")
    def test_timeout_no_retry_marks_timeout(self, mock_request):
        import requests as req
        mock_request.side_effect = req.Timeout("timed out")

        result = check_single_link(
            "https://slow.example.com", "https://example.com",
            "Slow", 0, TEST_CONFIG
        )
        assert result["status"] == "Timeout"
        assert result["is_dead"] is False
        assert result["is_timeout"] is True
        # Timeouts should NOT retry — just 1 HEAD call
        assert mock_request.call_count == 1

    @patch("dead_link_checker.requests.request")
    def test_verify_false_and_stream_true(self, mock_request):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.url = "https://example.com"
        mock_request.return_value = mock_resp

        check_single_link(
            "https://example.com", "https://example.com",
            "Home", 0, TEST_CONFIG
        )
        _, kwargs = mock_request.call_args
        assert kwargs["verify"] is False
        assert kwargs["stream"] is True
        assert kwargs["allow_redirects"] is True

    @patch("dead_link_checker.requests.request")
    def test_sends_referer_header(self, mock_request):
        """Verify Referer header is sent (industry standard)."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.url = "https://example.com/page"
        mock_request.return_value = mock_resp

        check_single_link(
            "https://example.com/page", "https://example.com/source",
            "Page", 0, TEST_CONFIG
        )
        _, kwargs = mock_request.call_args
        assert kwargs["headers"]["Referer"] == "https://example.com/source"

    @patch("dead_link_checker.requests.request")
    def test_sends_accept_header(self, mock_request):
        """Verify Accept header is sent."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.url = "https://example.com/page"
        mock_request.return_value = mock_resp

        check_single_link(
            "https://example.com/page", "https://example.com",
            "Page", 0, TEST_CONFIG
        )
        _, kwargs = mock_request.call_args
        assert "Accept" in kwargs["headers"]

    @patch("dead_link_checker.requests.request")
    def test_result_fields_complete(self, mock_request):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.url = "https://example.com"
        mock_request.return_value = mock_resp

        result = check_single_link(
            "https://example.com", "https://src.com",
            "Home", 2, TEST_CONFIG
        )
        assert set(result.keys()) == {
            "source_url", "expected_url", "actual_url",
            "status", "depth", "link_text", "is_dead", "is_timeout"
        }
        assert result["source_url"] == "https://src.com"
        assert result["depth"] == 2
        assert result["link_text"] == "Home"

    @patch("dead_link_checker.requests.request")
    def test_no_retry_when_retries_zero(self, mock_request):
        """With MAX_RETRIES=0, no retries on transient errors."""
        import requests as req
        mock_request.side_effect = req.ConnectionError("fail")

        result = check_single_link(
            "https://example.com", "https://example.com",
            "Home", 0, {**TEST_CONFIG, "MAX_RETRIES": 0}
        )
        assert result["is_dead"] is True
        # HEAD only, no retry
        assert mock_request.call_count == 1


# ═══════════════════════════════════════════════════════════════════════════
# 8. check_links_parallel
# ═══════════════════════════════════════════════════════════════════════════
class TestCheckLinksParallel:
    @patch("dead_link_checker.requests.request")
    def test_parallel_returns_all(self, mock_request):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.url = "https://example.com"
        mock_request.return_value = mock_resp

        links = [
            ("https://example.com/a", "A"),
            ("https://example.com/b", "B"),
            ("https://example.com/c", "C"),
        ]
        results = check_links_parallel(links, "https://example.com", 0, TEST_CONFIG)
        assert len(results) == 3

    def test_empty_batch(self):
        results = check_links_parallel([], "https://example.com", 0, TEST_CONFIG)
        assert results == []


# ═══════════════════════════════════════════════════════════════════════════
# 9. fetch_page_html
# ═══════════════════════════════════════════════════════════════════════════
class TestFetchPageHtml:
    @patch("dead_link_checker.requests.get")
    def test_success(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = "<html><body>Hello</body></html>"
        mock_get.return_value = mock_resp

        html = fetch_page_html("https://example.com", TEST_CONFIG)
        assert html == "<html><body>Hello</body></html>"

    @patch("dead_link_checker.requests.get")
    def test_non_200_returns_none(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.status_code = 404
        mock_get.return_value = mock_resp

        assert fetch_page_html("https://example.com/nope", TEST_CONFIG) is None

    @patch("dead_link_checker.requests.get")
    def test_exception_returns_none(self, mock_get):
        import requests as req
        mock_get.side_effect = req.ConnectionError()

        assert fetch_page_html("https://bad.example.com", TEST_CONFIG) is None


# ═══════════════════════════════════════════════════════════════════════════
# 10. build_summary
# ═══════════════════════════════════════════════════════════════════════════
class TestBuildSummary:
    def test_all_alive(self):
        results = [
            {"status": 200, "is_dead": False, "depth": 0,
             "expected_url": "https://example.com/a", "link_text": "A"},
            {"status": 200, "is_dead": False, "depth": 1,
             "expected_url": "https://example.com/b", "link_text": "B"},
        ]
        summary = build_summary("example.com", results)
        assert summary["dead_link_count"] == 0
        assert summary["total_links_crawled"] == 2
        assert summary["crawl_depth"] == 1
        assert json.loads(summary["dead_link_details"]) == []

    def test_with_dead_links(self):
        results = [
            {"status": 200, "is_dead": False, "depth": 0,
             "expected_url": "https://example.com/a", "link_text": "A"},
            {"status": 404, "is_dead": True, "depth": 0,
             "expected_url": "https://example.com/broken", "link_text": "Broken"},
            {"status": "ConnectionError", "is_dead": True, "depth": 1,
             "expected_url": "https://example.com/down", "link_text": ""},
        ]
        summary = build_summary("example.com", results)
        assert summary["dead_link_count"] == 2
        assert summary["total_links_crawled"] == 3
        details = json.loads(summary["dead_link_details"])
        assert len(details) == 2
        assert "404" in details[0]
        assert "Broken" in details[0]

    def test_empty_results(self):
        summary = build_summary("example.com", [])
        assert summary["dead_link_count"] == 0
        assert summary["total_links_crawled"] == 0
        assert summary["crawl_depth"] == 0


# ═══════════════════════════════════════════════════════════════════════════
# 11. CSV Output
# ═══════════════════════════════════════════════════════════════════════════
class TestCSVOutput:
    def test_detail_csv(self, tmp_path):
        rows = [
            {"domain": "example.com", "source_url": "https://example.com",
             "expected_url": "https://example.com/a", "actual_url": "https://example.com/a",
             "status": 200, "depth": 0, "link_text": "A", "is_dead": False},
            {"domain": "example.com", "source_url": "https://example.com",
             "expected_url": "https://example.com/b", "actual_url": "https://example.com/b",
             "status": 404, "depth": 0, "link_text": "B", "is_dead": True},
        ]
        path = str(tmp_path / "detail.csv")
        write_detail_csv(rows, path)

        with open(path, "r", encoding="utf-8") as f:
            reader = list(csv.DictReader(f))
        assert len(reader) == 2
        assert reader[0]["status"] == "200"
        assert reader[1]["is_dead"] == "True"

    def test_summary_csv(self, tmp_path):
        rows = [
            {"domain": "example.com", "dead_link_count": 1,
             "total_links_crawled": 10, "crawl_depth": 2,
             "dead_link_details": '["404 | /broken | Old"]'},
        ]
        path = str(tmp_path / "summary.csv")
        write_summary_csv(rows, path)

        with open(path, "r", encoding="utf-8") as f:
            reader = list(csv.DictReader(f))
        assert len(reader) == 1
        assert reader[0]["dead_link_count"] == "1"


# ═══════════════════════════════════════════════════════════════════════════
# 12. load_domains
# ═══════════════════════════════════════════════════════════════════════════
class TestLoadDomains:
    def test_from_file(self, tmp_path):
        f = tmp_path / "domains.txt"
        f.write_text("example.com\ntest.org\n# comment\n\n")
        args = MagicMock()
        args.domains_file = str(f)
        args.domains = None
        domains = load_domains(args)
        assert domains == ["example.com", "test.org"]

    def test_from_cli_args(self):
        args = MagicMock()
        args.domains_file = None
        args.domains = ["example.com", "test.org"]
        domains = load_domains(args)
        assert domains == ["example.com", "test.org"]

    def test_combined(self, tmp_path):
        f = tmp_path / "domains.txt"
        f.write_text("file-domain.com\n")
        args = MagicMock()
        args.domains_file = str(f)
        args.domains = ["cli-domain.com"]
        domains = load_domains(args)
        assert domains == ["file-domain.com", "cli-domain.com"]

    def test_missing_file_exits(self):
        args = MagicMock()
        args.domains_file = "/nonexistent/file.txt"
        args.domains = None
        with pytest.raises(SystemExit):
            load_domains(args)

    def test_no_domains_exits(self):
        args = MagicMock()
        args.domains_file = None
        args.domains = None
        with pytest.raises(SystemExit):
            load_domains(args)


# ═══════════════════════════════════════════════════════════════════════════
# 13. crawl_site BFS logic (fully mocked)
# ═══════════════════════════════════════════════════════════════════════════
class TestCrawlSiteBFS:
    """Test the BFS crawl logic with mocked browser and HTTP to verify
    that dedup, depth traversal, and total cap all work correctly."""

    def _make_mock_browser(self, homepage_links):
        """Create a mock browser that returns the given links from the homepage."""
        mock_browser = MagicMock()
        mock_page = MagicMock()
        mock_browser.new_page.return_value = mock_page
        mock_page.url = "https://example.com"
        mock_page.eval_on_selector_all.return_value = [
            {"href": url, "text": text} for url, text in homepage_links
        ]
        return mock_browser

    @patch("dead_link_checker.fetch_child_links_parallel")
    @patch("dead_link_checker.requests.request")
    def test_respects_total_cap(self, mock_request, mock_fetch_children):
        """Verify the crawler stops at CRAWL_MAX_TOTAL."""
        # Generate 30 homepage links
        homepage_links = [
            (f"https://example.com/page{i}", f"Page {i}") for i in range(30)
        ]
        mock_browser = self._make_mock_browser(homepage_links)

        # Mock must return the actual requested URL so expand dedup works
        def fake_request(method, url, **kwargs):
            resp = MagicMock()
            resp.status_code = 200
            resp.url = url
            return resp
        mock_request.side_effect = fake_request

        # Each expanded page returns 20 child links
        def fake_fetch(pages, config, progress_callback=None):
            result = {}
            for page_url in pages:
                # Generate unique child URLs per page
                import hashlib
                h = hashlib.md5(page_url.encode()).hexdigest()[:6]
                result[page_url] = [
                    (f"https://example.com/child-{h}-{i}", f"Child {i}")
                    for i in range(20)
                ]
            return result
        mock_fetch_children.side_effect = fake_fetch

        config = {**TEST_CONFIG, "CRAWL_MAX_TOTAL": 50, "CRAWL_MAX_DEPTH": 3}
        results = crawl_site("example.com", config, mock_browser)

        # Should not exceed the cap
        assert len(results) <= 50

    @patch("dead_link_checker.fetch_child_links_parallel")
    @patch("dead_link_checker.requests.request")
    def test_dedup_prevents_rechecking(self, mock_request, mock_fetch_children):
        """Verify that duplicate URLs are not checked twice."""
        homepage_links = [
            ("https://example.com/a", "A"),
            ("https://example.com/b", "B"),
        ]
        mock_browser = self._make_mock_browser(homepage_links)

        def fake_request(method, url, **kwargs):
            resp = MagicMock()
            resp.status_code = 200
            resp.url = url
            return resp
        mock_request.side_effect = fake_request

        # Child pages return duplicates of homepage links
        mock_fetch_children.return_value = {
            "https://example.com/a": [
                ("https://example.com/a", "A again"),  # duplicate
                ("https://example.com/b", "B again"),  # duplicate
                ("https://example.com/c", "C"),         # new
            ],
        }

        config = {**TEST_CONFIG, "CRAWL_MAX_DEPTH": 1, "CRAWL_MAX_PAGES_PER_DEPTH": 5}
        results = crawl_site("example.com", config, mock_browser)

        checked_urls = [r["expected_url"] for r in results]
        # /a and /b should appear only once each, /c once at depth 1
        assert checked_urls.count("https://example.com/a") == 1
        assert checked_urls.count("https://example.com/b") == 1
        assert checked_urls.count("https://example.com/c") == 1

    @patch("dead_link_checker.fetch_child_links_parallel")
    @patch("dead_link_checker.requests.request")
    def test_dead_links_not_expanded(self, mock_request, mock_fetch_children):
        """Dead links should not be followed for expansion."""
        homepage_links = [
            ("https://example.com/alive", "Alive"),
            ("https://example.com/dead", "Dead"),
        ]
        mock_browser = self._make_mock_browser(homepage_links)

        def fake_request(method, url, **kwargs):
            resp = MagicMock()
            if "dead" in url:
                resp.status_code = 404
                resp.url = url
            else:
                resp.status_code = 200
                resp.url = url
            return resp
        mock_request.side_effect = fake_request

        mock_fetch_children.return_value = {
            "https://example.com/alive": [
                ("https://example.com/child", "Child"),
            ],
        }

        config = {**TEST_CONFIG, "CRAWL_MAX_DEPTH": 1}
        results = crawl_site("example.com", config, mock_browser)

        # fetch_child_links_parallel should NOT have been called with the dead URL
        call_args = mock_fetch_children.call_args
        expanded_pages = call_args[0][0]
        assert "https://example.com/dead" not in expanded_pages

    @patch("dead_link_checker.fetch_child_links_parallel")
    @patch("dead_link_checker.requests.request")
    def test_external_links_not_expanded(self, mock_request, mock_fetch_children):
        """Links to external domains should be checked but not expanded."""
        homepage_links = [
            ("https://example.com/internal", "Internal"),
            ("https://external.com/page", "External"),
        ]
        mock_browser = self._make_mock_browser(homepage_links)

        def fake_request(method, url, **kwargs):
            resp = MagicMock()
            resp.status_code = 200
            resp.url = url
            return resp
        mock_request.side_effect = fake_request

        mock_fetch_children.return_value = {
            "https://example.com/internal": [],
        }

        config = {**TEST_CONFIG, "CRAWL_MAX_DEPTH": 1}
        results = crawl_site("example.com", config, mock_browser)

        # External link should be checked (in results)
        checked_urls = [r["expected_url"] for r in results]
        assert "https://external.com/page" in checked_urls

        # But not expanded
        call_args = mock_fetch_children.call_args
        expanded_pages = call_args[0][0]
        assert "https://external.com/page" not in expanded_pages

    @patch("dead_link_checker.requests.request")
    def test_depth_0_only(self, mock_request):
        """With max_depth=0, only homepage links are checked, no expansion."""
        homepage_links = [
            ("https://example.com/a", "A"),
            ("https://example.com/b", "B"),
        ]
        mock_browser = self._make_mock_browser(homepage_links)

        def fake_request(method, url, **kwargs):
            resp = MagicMock()
            resp.status_code = 200
            resp.url = url
            return resp
        mock_request.side_effect = fake_request

        config = {**TEST_CONFIG, "CRAWL_MAX_DEPTH": 0}
        results = crawl_site("example.com", config, mock_browser)

        assert len(results) == 2
        assert all(r["depth"] == 0 for r in results)


# ═══════════════════════════════════════════════════════════════════════════
# 14. Regression: lstrip vs removeprefix
# ═══════════════════════════════════════════════════════════════════════════
class TestLstripRegression:
    """Verify that the lstrip('www.') bug is fixed — domains like
    'www.widgets.com' must not be mangled to 'idgets.com'."""

    def test_bare_hostname_widgets(self):
        assert bare_hostname("https://www.widgets.com") == "widgets.com"

    def test_bare_hostname_weather(self):
        assert bare_hostname("https://www.weather.gov") == "weather.gov"

    def test_bare_hostname_worldbank(self):
        assert bare_hostname("https://www.worldbank.org") == "worldbank.org"

    def test_bare_hostname_no_www(self):
        assert bare_hostname("https://widgets.com") == "widgets.com"


# ═══════════════════════════════════════════════════════════════════════════
# 15. Total cap reaches 1000
# ═══════════════════════════════════════════════════════════════════════════
class TestTotalCapReaches1000:
    """Verify the crawler can actually reach 1000 checked links when
    enough links are available (not stopped short by pre-trim bug)."""

    @patch("dead_link_checker.fetch_child_links_parallel")
    @patch("dead_link_checker.requests.request")
    def test_reaches_1000_cap(self, mock_request, mock_fetch_children):
        # 100 homepage links
        homepage_links = [
            (f"https://example.com/hp-{i}", f"HP {i}") for i in range(100)
        ]
        mock_browser = MagicMock()
        mock_page = MagicMock()
        mock_browser.new_page.return_value = mock_page
        mock_page.url = "https://example.com"
        mock_page.eval_on_selector_all.return_value = [
            {"href": url, "text": text} for url, text in homepage_links
        ]

        # Mock must return the actual requested URL so expand dedup works
        def fake_request(method, url, **kwargs):
            resp = MagicMock()
            resp.status_code = 200
            resp.url = url  # Return the URL that was requested
            return resp
        mock_request.side_effect = fake_request

        _call_count = [0]

        def fake_fetch(pages, config, progress_callback=None):
            _call_count[0] += 1
            result = {}
            for page_url in pages:
                # Each page has 50 unique children
                result[page_url] = [
                    (f"https://example.com/d{_call_count[0]}-{page_url.split('/')[-1]}-c{i}", f"Child {i}")
                    for i in range(50)
                ]
            return result
        mock_fetch_children.side_effect = fake_fetch

        config = {
            **TEST_CONFIG,
            "CRAWL_MAX_TOTAL": 1000,
            "CRAWL_MAX_DEPTH": 5,
            "CRAWL_MAX_PAGES_PER_DEPTH": 100,
            "MAX_LINKS_FROM_HOMEPAGE": 200,
        }
        results = crawl_site("example.com", config, mock_browser)

        # Should reach exactly 1000 (the cap)
        assert len(results) == 1000
