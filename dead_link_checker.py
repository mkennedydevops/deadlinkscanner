#!/usr/bin/env python3
"""
Crawl one or more websites and report broken links.

Usage:
    python dead_link_checker.py domains.txt --output-dir ./results
    python dead_link_checker.py --domains www.example.com
    python dead_link_checker.py --domains www.example.com --max-depth 3 --max-total 1000
"""

import argparse
import csv
import json
import os
import re
import sys
import time
import warnings
from concurrent.futures import ThreadPoolExecutor, as_completed
from html.parser import HTMLParser
from threading import Semaphore
from urllib.parse import urljoin, urlparse

import requests
from playwright.sync_api import sync_playwright

# verify=False is used on requests, so silence the matching urllib3 warning.
warnings.filterwarnings("ignore", message="Unverified HTTPS request")

DEFAULTS = {
    "MAX_LINKS_FROM_HOMEPAGE": 200,
    "LINK_CHECK_WORKERS": 8,
    "LINK_CHECK_TIMEOUT": 10,
    "CRAWL_MAX_DEPTH": 5,
    "CRAWL_MAX_PAGES_PER_DEPTH": 100,  # 0 disables the per-depth cap
    "CRAWL_MAX_TOTAL": 1000,
    "PAGE_FETCH_TIMEOUT": 10,
    "PAGE_FETCH_WORKERS": 16,
    "MAX_RETRIES": 2,
    "MAX_CONNECTIONS_PER_HOST": 6,
    "USER_AGENT": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
}

# If HEAD comes back with these, fall through to GET.
HEAD_RETRY_CODES = {405, 501}

# Retry once on these. Includes Cloudflare 520-524 (origin overload/timeout).
TRANSIENT_STATUS_CODES = {408, 429, 502, 503, 504, 520, 521, 522, 523, 524}

# Treated as dead.
DEAD_STATUS_CODES = {404, 410, 451}

# Timeouts are reported separately from "dead" since we can't actually verify them.
TIMEOUT_EXCEPTIONS = (requests.exceptions.ReadTimeout, requests.exceptions.ConnectTimeout, requests.exceptions.Timeout)


def is_dead_status(status):
    """True if the status confirms a broken link."""
    if isinstance(status, int):
        # Standard 5xx is treated as dead. Non-standard codes (e.g. LinkedIn's
        # 999, custom CDN codes ≥ 600) mean "server replied something weird";
        # the URL exists, so we treat it as alive rather than guess.
        if 500 <= status < 600:
            return True
        return status in DEAD_STATUS_CODES
    # Non-int status is an exception class name. Connection failures count as dead;
    # timeouts are handled separately by the caller.
    return True


class LinkParser(HTMLParser):
    """Pulls (href, link_text) pairs out of HTML.

    Skips <a> tags that appear inside <script>, <style>, <template>, or
    <noscript> blocks. Python's html.parser doesn't treat those as opaque
    the way browsers do, so without this filter we'd surface phantom links
    from JSON-LD structured data, JS template strings, or analytics payloads.
    """

    _SKIP_CONTAINERS = {"script", "style", "template", "noscript"}

    def __init__(self):
        super().__init__()
        self.links = []          # finished (href, text) pairs
        self._open_link = None   # {"href": str, "text_parts": [str]} while inside <a>, else None
        self._skip_depth = 0     # nesting depth inside skip-containers; >0 means ignore everything

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP_CONTAINERS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if tag == "a":
            href = dict(attrs).get("href")
            self._open_link = {"href": href, "text_parts": []}

    def handle_endtag(self, tag):
        if tag in self._SKIP_CONTAINERS:
            if self._skip_depth:
                self._skip_depth -= 1
            return
        if self._skip_depth or tag != "a" or self._open_link is None:
            return
        link = self._open_link
        self._open_link = None
        if link["href"] is not None:
            text = " ".join(p for p in link["text_parts"] if p).strip()
            self.links.append((link["href"], text))

    def handle_data(self, data):
        if self._skip_depth or self._open_link is None:
            return
        self._open_link["text_parts"].append(data.strip())

    def error(self, message):
        pass


def parse_links_from_html(html, base_url):
    """Return [(absolute_url, link_text), ...] for every usable <a href> in html."""
    parser = LinkParser() #parse data, send to normalize 
    try:
        parser.feed(html)
    except Exception:
        pass
    results = []
    for href, text in parser.links:
        url = normalize_and_filter(href, base_url)
        if url:
            results.append((url, text))
    return results


_SKIP_SCHEMES = {"mailto", "tel", "javascript", "data", "ftp"}


def normalize_and_filter(href, base_url):
    #i.e don't rescan checked links 
    """Resolve href against base_url. Returns the absolute URL or None if unusable."""
    if not href:
        return None
    href = href.strip()
    if href.startswith("#"):
        return None
    parsed = urlparse(href)
    if parsed.scheme and parsed.scheme.lower() in _SKIP_SCHEMES:
        return None
    absolute = urljoin(base_url, href)
    abs_parsed = urlparse(absolute)
    if abs_parsed.scheme not in ("http", "https"):
        return None
    return absolute.split("#")[0]


def normalize_for_dedup(url):
    """Lowercase scheme+host and strip trailing slash so equivalent URLs collide."""
    parsed = urlparse(url)
    normalized = parsed._replace(
        scheme=parsed.scheme.lower(), 
        netloc=parsed.netloc.lower(),
    ).geturl()
    return normalized.rstrip("/")


def bare_hostname(url):
    """Return the host without 'www.' or port. Used to decide if two URLs are same-site."""
    parsed = urlparse(url)
    host = parsed.netloc.lower().split(":")[0]
    if host.startswith("www."):
        host = host[4:]
    return host


def normalize_domain(domain):
    """Trim whitespace and prepend https:// if no scheme is present."""
    domain = domain.strip()
    if not domain:
        return None
    if not re.match(r"^https?://", domain, re.IGNORECASE):
        domain = "https://" + domain
    return domain


_host_semaphores = {}
_host_sem_lock = Semaphore(1)


def _get_host_semaphore(url, config):
    """One semaphore per host, used to cap concurrent connections to that host."""
    host = urlparse(url).netloc.lower()
    max_conn = config.get("MAX_CONNECTIONS_PER_HOST", 6)
    if host not in _host_semaphores:
        _host_sem_lock.acquire()
        try:
            if host not in _host_semaphores:
                _host_semaphores[host] = Semaphore(max_conn)
        finally:
            _host_sem_lock.release()
    return _host_semaphores[host]


def _build_headers(config, source_url=None):
    """Build request headers; include Referer when we know the source page."""
    headers = {
        "User-Agent": config["USER_AGENT"],
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.5",
    }
    if source_url:
        headers["Referer"] = source_url
    return headers


def check_single_link(url, source_url, link_text, depth, config):
    """Check one URL and return a result dict.

    Tries HEAD first, falls back to GET if the server rejects HEAD or returns
    a transient 5xx/429. Connection errors are retried once then marked dead.
    Timeouts are reported as 'Timeout' (unverified, not dead).
    """
    #can add fields here if need data expansion 
    result = {
        "source_url": source_url,
        "expected_url": url,
        "actual_url": url,
        "status": None,
        "depth": depth,
        "link_text": link_text,
        "is_dead": False,
        "is_timeout": False,
    }
    headers = _build_headers(config, source_url)
    sem = _get_host_semaphore(url, config)
    max_retries = config.get("MAX_RETRIES", 2)

    def _do_request(method, attempt=0):
        try:
            sem.acquire()
            try:
                resp = requests.request(
                    method,
                    url,
                    headers=headers,
                    timeout=config["LINK_CHECK_TIMEOUT"],
                    allow_redirects=True,
                    verify=False,
                    stream=True,
                )
            finally:
                sem.release()

            # Server rejected HEAD; reissue as GET.
            if method == "HEAD" and resp.status_code in HEAD_RETRY_CODES:
                resp.close()
                return _do_request("GET", attempt)

            # Some servers (Box.com, certain CDNs) return a dead status on HEAD
            # for files that exist. Verify any HEAD-reported "dead" with a GET.
            if method == "HEAD" and is_dead_status(resp.status_code):
                resp.close()
                return _do_request("GET", attempt)

            # Transient failure; retry once as GET.
            if (
                resp.status_code in TRANSIENT_STATUS_CODES
                and attempt < max_retries
            ):
                resp.close()
                time.sleep(0.5)
                return _do_request("GET", attempt + 1)

            result["status"] = resp.status_code
            result["actual_url"] = resp.url
            result["is_dead"] = is_dead_status(resp.status_code)
            resp.close()

        except TIMEOUT_EXCEPTIONS:
            # Don't retry timeouts; they just compound the wait on slow hosts.
            result["status"] = "Timeout"
            result["is_dead"] = False
            result["is_timeout"] = True

        except requests.RequestException as exc:
            # Connection refused, DNS failure, etc. Retry once, then give up.
            if attempt < max_retries:
                time.sleep(0.5)
                return _do_request("GET", attempt + 1)
            result["status"] = type(exc).__name__
            result["is_dead"] = True

    _do_request("HEAD")
    return result


def check_links_parallel(links, source_url, depth, config):
    """Run check_single_link across a batch of (url, text) pairs in parallel."""
    if not links:
        return []
    workers = min(config["LINK_CHECK_WORKERS"], len(links))
    results = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {}
        for url, text in links:
            fut = pool.submit(check_single_link, url, source_url, text, depth, config)
            futures[fut] = (url, text)
        for fut in as_completed(futures):
            try:
                results.append(fut.result())
            except Exception:
                url, text = futures[fut]
                results.append({
                    "source_url": source_url,
                    "expected_url": url,
                    "actual_url": url,
                    "status": "UnknownError",
                    "depth": depth,
                    "link_text": text,
                    "is_dead": True,
                    "is_timeout": False,
                })
    return results


def fetch_page_html(url, config):
    """GET the page and return its HTML, or None if the fetch failed."""
    headers = {"User-Agent": config["USER_AGENT"]}
    try:
        resp = requests.get(
            url,
            headers=headers,
            timeout=config["PAGE_FETCH_TIMEOUT"],
            allow_redirects=True,
            verify=False,
        )
        if resp.status_code == 200:
            return resp.text
    except requests.RequestException:
        pass
    return None


def fetch_child_links_parallel(pages, config, progress_callback=None):
    """For each URL in pages, download it and extract its links.

    Returns {page_url: [(child_url, link_text), ...]}.
    """
    results = {}
    if not pages:
        return results
    workers = min(config.get("PAGE_FETCH_WORKERS", 16), len(pages))
    done_count = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        future_to_url = {}
        for page_url in pages:
            fut = pool.submit(fetch_page_html, page_url, config)
            future_to_url[fut] = page_url
        for fut in as_completed(future_to_url):
            page_url = future_to_url[fut]
            try:
                html = fut.result()
                if html:
                    results[page_url] = parse_links_from_html(html, page_url)
                else:
                    results[page_url] = []
            except Exception:
                results[page_url] = []
            done_count += 1
            if progress_callback:
                progress_callback(done_count, len(pages))
    return results


def load_homepage_links(start_url, config, playwright_browser):
    """Open start_url in a headless browser and pull links from the rendered DOM.

    Returns (final_url, [(url, link_text), ...]) or (None, []) on failure.
    """
    page = None
    try:
        page = playwright_browser.new_page(
            user_agent=config["USER_AGENT"],
            viewport={"width": 1920, "height": 1080},
            ignore_https_errors=True,
        )
        page.goto(start_url, wait_until="domcontentloaded", timeout=30000)
        # Give late-running JS a moment to wire up nav links.
        page.wait_for_timeout(2000)

        final_url = page.url

        raw_links = page.eval_on_selector_all(
            "a[href]",
            """elements => elements.map(el => ({
                href: el.href,
                text: (el.innerText || el.textContent || '').trim().substring(0, 200)
            }))""",
        )

        links = []
        seen = set()
        for item in raw_links:
            href = item.get("href", "")
            text = item.get("text", "")
            url = normalize_and_filter(href, final_url)
            if url:
                dedup_key = normalize_for_dedup(url)
                if dedup_key not in seen:
                    seen.add(dedup_key)
                    links.append((url, text))
                    if len(links) >= config["MAX_LINKS_FROM_HOMEPAGE"]:
                        break

        return final_url, links
    except Exception as exc:
        print(f"    [!] Browser error loading {start_url}: {type(exc).__name__}: {exc}")
        return None, []
    finally:
        if page:
            try:
                page.close()
            except Exception:
                pass


def try_load_homepage(domain_url, config, browser):
    """Attempt the homepage with several scheme/www variations.

    Order: https://host, https://www.host, http://host, http://www.host.
    Returns (final_url, links) or (None, []) if every attempt fails.
    """
    parsed = urlparse(domain_url)
    host = parsed.netloc or parsed.path
    host_no_www = host.removeprefix("www.")
    host_with_www = "www." + host_no_www if not host.startswith("www.") else host

    attempts = [
        f"https://{host}",
        f"https://{host_with_www}",
        f"http://{host}",
        f"http://{host_with_www}",
    ]
    seen = set()
    unique_attempts = []
    for a in attempts:
        if a not in seen:
            seen.add(a)
            unique_attempts.append(a)

    for attempt_url in unique_attempts:
        print(f"    Trying: {attempt_url}")
        final_url, links = load_homepage_links(attempt_url, config, browser)
        if final_url is not None:
            print(f"    Loaded: {final_url} ({len(links)} links found)")
            return final_url, links
        print(f"    Failed: {attempt_url}")

    return None, []


def crawl_site(domain, config, browser):
    """BFS crawl one domain. Returns the flat list of per-link check results."""
    print(f"\n{'='*70}")
    print(f"  CRAWLING: {domain}")
    print(f"{'='*70}")

    domain_url = normalize_domain(domain)
    if not domain_url:
        print(f"  [!] Invalid domain: {domain}")
        return []

    homepage_url, homepage_links = try_load_homepage(domain_url, config, browser)
    if homepage_url is None:
        print(f"  [!] Could not load any variation of {domain}")
        return []

    home_hostname = bare_hostname(homepage_url)
    all_results = []
    visited = set()
    visited.add(normalize_for_dedup(homepage_url))
    total_checked = 0

    # current_batch holds the next wave to check: [(url, link_text, source_url), ...]
    current_batch = [(url, text, homepage_url) for url, text in homepage_links]

    for depth in range(config["CRAWL_MAX_DEPTH"] + 1):
        if not current_batch:
            print(f"\n  Depth {depth}: No links to check. Stopping.")
            break

        remaining = config["CRAWL_MAX_TOTAL"] - total_checked
        if remaining <= 0:
            print(f"\n  Reached total link cap ({config['CRAWL_MAX_TOTAL']}). Stopping.")
            break

        depth_start = time.time()
        print(f"\n  Depth {depth}: Processing {len(current_batch)} candidate links...")

        # Check phase: drop already-visited URLs, then cap to remaining budget.
        links_to_check = []
        for url, text, source in current_batch:
            dedup_key = normalize_for_dedup(url)
            if dedup_key not in visited:
                links_to_check.append((url, text, source))
                visited.add(dedup_key)
                if len(links_to_check) >= remaining:
                    break

        if not links_to_check:
            print(f"    All links already visited. Skipping.")
            break

        print(f"    Checking {len(links_to_check)} links (after dedup)...")

        # Group by source page so we keep accurate source_url attribution.
        check_results = []
        source_groups = {}
        for url, text, source in links_to_check:
            source_groups.setdefault(source, []).append((url, text))

        check_count_so_far = 0
        total_to_check = len(links_to_check)
        next_pct_threshold = 10
        for source, link_list in source_groups.items():
            results = check_links_parallel(link_list, source, depth, config)
            check_count_so_far += len(results)
            check_results.extend(results)
            pct = int(check_count_so_far / total_to_check * 100)
            if pct >= next_pct_threshold or check_count_so_far == total_to_check:
                print(f"      Progress: {check_count_so_far}/{total_to_check} links checked ({pct}%)", flush=True)
                next_pct_threshold = (pct // 10 + 1) * 10

        total_checked += len(check_results)
        all_results.extend(check_results)

        dead_count = sum(1 for r in check_results if r["is_dead"])
        timeout_count = sum(1 for r in check_results if r.get("is_timeout"))
        elapsed = time.time() - depth_start
        status_parts = [f"Checked: {len(check_results)}"]
        if dead_count:
            status_parts.append(f"Dead: {dead_count}")
        if timeout_count:
            status_parts.append(f"Timeout: {timeout_count}")
        status_parts.append(f"Total so far: {total_checked}")
        status_parts.append(f"{elapsed:.1f}s")
        print(f"    {' | '.join(status_parts)}")

        # Expand phase: pick same-site, non-dead URLs to crawl into next round.
        if depth < config["CRAWL_MAX_DEPTH"]:
            expand_candidates = []
            expanded_dedup = set()
            for r in check_results:
                if r["is_dead"]:
                    continue
                link_url = r["actual_url"] or r["expected_url"]
                if bare_hostname(link_url) != home_hostname:
                    continue
                dedup_key = normalize_for_dedup(link_url)
                if dedup_key not in expanded_dedup:
                    expanded_dedup.add(dedup_key)
                    expand_candidates.append(link_url)

            # 0 means "no per-depth cap".
            max_expand = config["CRAWL_MAX_PAGES_PER_DEPTH"]
            if max_expand > 0:
                expand_candidates = expand_candidates[:max_expand]

            if not expand_candidates:
                print(f"    No internal pages to expand at depth {depth}.")
                current_batch = []
                continue

            print(f"    Expanding {len(expand_candidates)} internal pages for depth {depth + 1}...")

            _next_fetch_pct = [20]
            def _fetch_progress(done, total):
                pct = int(done / total * 100)
                if pct >= _next_fetch_pct[0] or done == total:
                    _next_fetch_pct[0] = (pct // 20 + 1) * 20
                    print(f"      Fetched: {done}/{total} pages ({pct}%)", flush=True)

            expand_start = time.time()
            child_links_map = fetch_child_links_parallel(expand_candidates, config, progress_callback=_fetch_progress)
            expand_elapsed = time.time() - expand_start

            next_batch = []
            for page_url, child_links in child_links_map.items():
                for child_url, child_text in child_links:
                    dedup_key = normalize_for_dedup(child_url)
                    if dedup_key not in visited:
                        next_batch.append((child_url, child_text, page_url))
                        # visited is updated in the check phase, not here.

            print(f"    Found {len(next_batch)} new links for depth {depth + 1} ({expand_elapsed:.1f}s)")
            current_batch = next_batch
        else:
            current_batch = []

    dead_total = sum(1 for r in all_results if r["is_dead"])
    timeout_total = sum(1 for r in all_results if r.get("is_timeout"))
    done_parts = [f"{total_checked} links checked", f"{dead_total} dead links found"]
    if timeout_total:
        done_parts.append(f"{timeout_total} timed out")
    print(f"\n  DONE: {domain} — {', '.join(done_parts)}")
    return all_results


_WORD_RE = re.compile(r"[a-z0-9]+")
# Stopwords + generic words that show up in link text but rarely in slugs.
# Filtering them out avoids spurious "matches" like the word "the" appearing in a URL.
_TEXT_STOPWORDS = {
    "the", "and", "for", "with", "from", "into", "our", "your", "this", "that",
    "more", "see", "view", "read", "click", "here", "learn", "about", "page",
    "home", "new", "all", "get", "now",
}


def _redirected_flag(expected_url, actual_url):
    """True if the server sent the request to a different URL than we asked for.

    Compares post-normalization (case/trailing slash) so trivial differences
    don't show up as redirects.
    """
    if not expected_url or not actual_url:
        return False
    return normalize_for_dedup(expected_url) != normalize_for_dedup(actual_url)


def _link_text_matches_url(link_text, url):
    """Heuristic: does the visible link text relate to the destination URL?

    Returns "" if there's no link text to compare (image links, icon-only nav).
    Returns True if any meaningful word (>=4 chars, not a stopword) from the
    link text appears in the URL's path. Returns False otherwise.

    Use case: a card titled "AMPP Italy Conference" pointing at
    /trade-shows/industrial-valve-summit-ivs/ is suspicious — the visible
    text doesn't match the destination, suggesting a wrong href in the HTML.
    """
    if not link_text or not link_text.strip():
        return ""
    text_words = {
        w for w in _WORD_RE.findall(link_text.lower())
        if len(w) >= 4 and w not in _TEXT_STOPWORDS
    }
    if not text_words:
        return ""
    path_blob = urlparse(url).path.lower()
    path_tokens = set(_WORD_RE.findall(path_blob))
    return bool(text_words & path_tokens)


def _enrich_row(r):
    """Add `redirected` and `text_matches_url` triage columns to a result row."""
    final_url = r.get("actual_url") or r.get("expected_url") or ""
    return {
        **r,
        "redirected": _redirected_flag(r.get("expected_url"), r.get("actual_url")),
        "text_matches_url": _link_text_matches_url(r.get("link_text", ""), final_url),
    }


def write_detail_csv(all_data, output_path):
    """Write one row per link checked."""
    fieldnames = ["domain", "source_url", "expected_url", "actual_url",
                  "status", "depth", "link_text", "is_dead", "is_timeout",
                  "redirected", "text_matches_url"]
    with open(output_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in all_data:
            writer.writerow(_enrich_row(row))
    print(f"\nDetail CSV written: {output_path} ({len(all_data)} rows)")


def write_dead_links_csv(all_data, output_path):
    """Write dead links plus timeouts (a 'needs attention' list).

    Timeouts are included because a server that hangs forever is usually
    broken; we'd rather flag a slow-but-alive site for review than miss a
    real dead link. The 'category' column makes it obvious which is which.

    Two extra triage columns:
      - redirected:        True if actual_url != expected_url (the linked page
                           bounced us to a different URL that then failed).
                           Tells you "the link itself works; the target it
                           redirects to is broken."
      - text_matches_url:  True/False/"" — does the visible link text mention
                           anything from the destination URL? False is a hint
                           that the page's HTML has a wrong href (e.g. card
                           title points to an unrelated internal page).
    """
    flagged_rows = []
    for r in all_data:
        if r.get("is_dead"):
            flagged_rows.append({**_enrich_row(r), "category": "Dead"})
        elif r.get("is_timeout"):
            flagged_rows.append({**_enrich_row(r), "category": "Timeout"})

    fieldnames = ["domain", "category", "source_url", "expected_url", "actual_url",
                  "status", "depth", "link_text", "redirected", "text_matches_url"]
    with open(output_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in flagged_rows:
            writer.writerow(row)
    print(f"Dead links CSV written: {output_path} ({len(flagged_rows)} rows)")


def write_timeout_csv(all_data, output_path):
    """Write the links that timed out and couldn't be verified."""
    timeout_rows = [r for r in all_data if r.get("is_timeout")]
    if not timeout_rows:
        return
    fieldnames = ["domain", "source_url", "expected_url", "actual_url",
                  "status", "depth", "link_text"]
    with open(output_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in timeout_rows:
            writer.writerow(row)
    print(f"Timeout links CSV written: {output_path} ({len(timeout_rows)} rows)")


def write_summary_csv(summary_data, output_path):
    """Write one summary row per domain."""
    fieldnames = ["domain", "dead_link_count", "timeout_count", "total_links_crawled",
                  "crawl_depth", "dead_link_details"]
    with open(output_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in summary_data:
            writer.writerow(row)
    print(f"Summary CSV written: {output_path} ({len(summary_data)} rows)")


def build_summary(domain, results):
    """Roll up a domain's per-link results into a single summary row."""
    dead_links = [r for r in results if r["is_dead"]]
    timeout_links = [r for r in results if r.get("is_timeout")]
    max_depth = max((r["depth"] for r in results), default=0)

    dead_details = []
    for r in dead_links:
        text = r["link_text"] or ""
        detail = f"{r['status']} | {r['expected_url']} | {text}"
        dead_details.append(detail)

    return {
        "domain": domain,
        "dead_link_count": len(dead_links),
        "timeout_count": len(timeout_links),
        "total_links_crawled": len(results),
        "crawl_depth": max_depth,
        "dead_link_details": json.dumps(dead_details),
    }


def parse_args():
    parser = argparse.ArgumentParser(
        description="Dead Link Checker — Crawl websites and find broken links.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python dead_link_checker.py domains.txt
  python dead_link_checker.py --domains www.example.com
  python dead_link_checker.py --domains www.example.com --max-depth 3 --max-total 1000
  python dead_link_checker.py domains.txt --output-dir ./results
        """,
    )
    parser.add_argument(
        "domains_file",
        nargs="?",
        help="Path to a text file with one domain per line.",
    )
    parser.add_argument(
        "--domains", "-d",
        nargs="+",
        help="One or more domain names to check (e.g., www.example.com).",
    )
    parser.add_argument(
        "--output-dir", "-o",
        default="./results",
        help="Directory for output CSV files (default: ./results).",
    )
    parser.add_argument(
        "--max-depth",
        type=int,
        default=DEFAULTS["CRAWL_MAX_DEPTH"],
        help=f"Maximum crawl depth (default: {DEFAULTS['CRAWL_MAX_DEPTH']}).",
    )
    parser.add_argument(
        "--max-total",
        type=int,
        default=DEFAULTS["CRAWL_MAX_TOTAL"],
        help=f"Max total links to check per site (default: {DEFAULTS['CRAWL_MAX_TOTAL']}).",
    )
    parser.add_argument(
        "--max-homepage-links",
        type=int,
        default=DEFAULTS["MAX_LINKS_FROM_HOMEPAGE"],
        help=f"Max links to extract from homepage (default: {DEFAULTS['MAX_LINKS_FROM_HOMEPAGE']}).",
    )
    parser.add_argument(
        "--max-pages-per-depth",
        type=int,
        default=DEFAULTS["CRAWL_MAX_PAGES_PER_DEPTH"],
        help=f"Max pages to expand per depth level (default: {DEFAULTS['CRAWL_MAX_PAGES_PER_DEPTH']}).",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=DEFAULTS["LINK_CHECK_WORKERS"],
        help=f"Parallel workers for link checking (default: {DEFAULTS['LINK_CHECK_WORKERS']}).",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULTS["LINK_CHECK_TIMEOUT"],
        help=f"Timeout in seconds per HTTP request (default: {DEFAULTS['LINK_CHECK_TIMEOUT']}).",
    )
    return parser.parse_args()


def load_domains(args):
    """Read domains from the file and/or --domains flags."""
    domains = []
    if args.domains_file:
        if not os.path.isfile(args.domains_file):
            print(f"Error: File not found: {args.domains_file}")
            sys.exit(1)
        with open(args.domains_file, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#"):
                    domains.append(line)
    if args.domains:
        domains.extend(args.domains)
    if not domains:
        print("Error: No domains provided. Use a file or --domains flag.")
        sys.exit(1)
    return domains


def main():
    args = parse_args()
    domains = load_domains(args)

    config = {
        "MAX_LINKS_FROM_HOMEPAGE": args.max_homepage_links,
        "LINK_CHECK_WORKERS": args.workers,
        "LINK_CHECK_TIMEOUT": args.timeout,
        "CRAWL_MAX_DEPTH": args.max_depth,
        "CRAWL_MAX_PAGES_PER_DEPTH": args.max_pages_per_depth,
        "CRAWL_MAX_TOTAL": args.max_total,
        "PAGE_FETCH_TIMEOUT": DEFAULTS["PAGE_FETCH_TIMEOUT"],
        "PAGE_FETCH_WORKERS": DEFAULTS["PAGE_FETCH_WORKERS"],
        "MAX_RETRIES": DEFAULTS["MAX_RETRIES"],
        "MAX_CONNECTIONS_PER_HOST": DEFAULTS["MAX_CONNECTIONS_PER_HOST"],
        "USER_AGENT": DEFAULTS["USER_AGENT"],
    }

    os.makedirs(args.output_dir, exist_ok=True)

    timestamp = time.strftime("%Y%m%d_%H%M%S")

    def _slug(domain):
        """Turn a domain into a filename-safe token (www.dap.com -> www_dap_com)."""
        s = domain.strip().lower()
        for prefix in ("https://", "http://"):
            if s.startswith(prefix):
                s = s[len(prefix):]
        s = s.rstrip("/")
        return re.sub(r"[^a-z0-9]+", "_", s).strip("_") or "site"

    print("=" * 70)
    print("  DEAD LINK CHECKER")
    print("=" * 70)
    print(f"  Domains:           {len(domains)}")
    print(f"  Max depth:         {config['CRAWL_MAX_DEPTH']}")
    print(f"  Max total links:   {config['CRAWL_MAX_TOTAL']}")
    print(f"  Workers:           {config['LINK_CHECK_WORKERS']}")
    print(f"  Output dir:        {args.output_dir}")
    print("=" * 70)

    all_detail_rows = []
    all_summaries = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)

        for domain in domains:
            results = crawl_site(domain, config, browser)

            # Tag every result row with the domain it came from.
            bare_domain = domain.strip()
            if bare_domain.startswith("http://"):
                bare_domain = bare_domain[7:]
            elif bare_domain.startswith("https://"):
                bare_domain = bare_domain[8:]

            for r in results:
                r["domain"] = bare_domain

            # Write per-domain CSVs so each scan has its own files.
            slug = _slug(domain)
            write_detail_csv(results, os.path.join(args.output_dir, f"detail_{slug}_{timestamp}.csv"))
            write_dead_links_csv(results, os.path.join(args.output_dir, f"dead_links_{slug}_{timestamp}.csv"))
            write_timeout_csv(results, os.path.join(args.output_dir, f"timeout_links_{slug}_{timestamp}.csv"))

            all_detail_rows.extend(results)
            all_summaries.append(build_summary(bare_domain, results))

        browser.close()

    # Combined summary across all domains in this run.
    summary_slug = _slug(domains[0]) if len(domains) == 1 else "multi"
    summary_path = os.path.join(args.output_dir, f"summary_{summary_slug}_{timestamp}.csv")
    write_summary_csv(all_summaries, summary_path)

    print("\n" + "=" * 70)
    print("  FINAL SUMMARY")
    print("=" * 70)
    total_dead = sum(s["dead_link_count"] for s in all_summaries)
    total_timeout = sum(s.get("timeout_count", 0) for s in all_summaries)
    total_checked = sum(s["total_links_crawled"] for s in all_summaries)
    for s in all_summaries:
        parts = [f"{s['total_links_crawled']:>5} checked"]
        if s["dead_link_count"]:
            parts.append(f"{s['dead_link_count']} DEAD")
        if s.get("timeout_count"):
            parts.append(f"{s['timeout_count']} TIMEOUT")
        if not s["dead_link_count"] and not s.get("timeout_count"):
            parts.append("CLEAN")
        print(f"  {s['domain']:40s} {' | '.join(parts)}")
    summary_parts = [f"{total_checked} links checked", f"{total_dead} dead links found"]
    if total_timeout:
        summary_parts.append(f"{total_timeout} timed out")
    print(f"\n  TOTAL: {', '.join(summary_parts)}")
    print("=" * 70)


if __name__ == "__main__":
    main()
