# niblit_tools/scrapy_search.py
"""
Scrapy-based web search engine for Niblit.

Provides :class:`ScrapySearchEngine`, a synchronous wrapper around a Scrapy
spider that scrapes DuckDuckGo HTML search results without requiring any
external API key.

Architecture::

    ScrapySearchEngine.search(query)
         │
         ▼
    subprocess: scrapy runspider _NiblitSearchSpider
         │  (JSON lines written to stdout)
         ▼
    [{"title": ..., "url": ..., "snippet": ...}, ...]

The spider is serialised as a self-contained Python script and executed in a
child process to avoid Twisted-reactor restart limitations.

Usage::

    from niblit_tools.scrapy_search import ScrapySearchEngine
    engine = ScrapySearchEngine()
    results = engine.search("python asyncio", category="web")
    # → {"results": [{"title": ..., "url": ..., "snippet": ...}]}
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import tempfile
import textwrap
from typing import Any, Dict, List

try:
    import scrapy  # noqa: F401
    _SCRAPY_AVAILABLE = True
except ImportError:  # pragma: no cover
    _SCRAPY_AVAILABLE = False

logger = logging.getLogger("Niblit.ScrapySearch")

# ── configurable defaults ────────────────────────────────────────────────────
_DEFAULT_MAX_RESULTS = int(os.getenv("SCRAPY_MAX_RESULTS", "10"))
_DEFAULT_TIMEOUT = int(os.getenv("SCRAPY_TIMEOUT", "20"))  # seconds per search

# ── spider source (injected as a temp file and run via subprocess) ────────────
_SPIDER_SOURCE = textwrap.dedent("""\
    import json
    import os
    import sys
    import scrapy
    from scrapy.crawler import CrawlerProcess
    from scrapy.utils.log import configure_logging

    configure_logging({{"LOG_ENABLED": False}})

    QUERY    = {query!r}
    CATEGORY = {category!r}
    MAX      = {max_results!r}

    _items = []

    class DuckDuckGoSpider(scrapy.Spider):
        name = "ddg"
        # Tuned for one polite, reliable request per search. The previous settings
        # used a bot user agent and no throttling, which DuckDuckGo answered with
        # empty result pages. Delays and retries are env-tunable.
        custom_settings = {{
            "LOG_ENABLED": False,
            "ROBOTSTXT_OBEY": False,
            "REQUEST_FINGERPRINTER_IMPLEMENTATION": "2.7",
            "DOWNLOAD_TIMEOUT": int(os.getenv("SCRAPY_DOWNLOAD_TIMEOUT", "15")),
            "DOWNLOAD_DELAY": float(os.getenv("SCRAPY_DOWNLOAD_DELAY", "1.0")),
            "CONCURRENT_REQUESTS": 1,
            "CONCURRENT_REQUESTS_PER_DOMAIN": 1,
            "RETRY_ENABLED": True,
            "RETRY_TIMES": int(os.getenv("SCRAPY_RETRY_TIMES", "2")),
            "RETRY_HTTP_CODES": [429, 500, 502, 503, 504],
            "AUTOTHROTTLE_ENABLED": True,
            "AUTOTHROTTLE_START_DELAY": 0.5,
            "AUTOTHROTTLE_MAX_DELAY": float(os.getenv("SCRAPY_MAX_DELAY", "5")),
            "AUTOTHROTTLE_TARGET_CONCURRENCY": 1.0,
            "COOKIES_ENABLED": False,
            "USER_AGENT": os.getenv(
                "SCRAPY_USER_AGENT",
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            ),
            "DEFAULT_REQUEST_HEADERS": {{
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "en-GB,en;q=0.9",
            }},
        }}

        def _build_request(self):
            from urllib.parse import urlencode
            if CATEGORY == "news":
                url = "https://duckduckgo.com/html/?" + urlencode({{"q": QUERY, "ia": "news"}})
            else:
                url = "https://html.duckduckgo.com/html/?" + urlencode({{"q": QUERY}})
            return scrapy.Request(url, callback=self.parse, errback=self.errback_handler)

        # Scrapy below 2.13 calls start_requests(); 2.13 and later await start().
        # Both are defined so this spider runs on either version.
        def start_requests(self):
            yield self._build_request()

        async def start(self):
            yield self._build_request()

        def errback_handler(self, failure):
            pass

        def parse(self, response):
            seen = set()
            count = 0
            # DuckDuckGo HTML result selectors
            for result in response.css("div.result, div.web-result"):
                if count >= MAX:
                    break
                title_el = (result.css("a.result__a") or
                             result.css("h2.result__title a") or
                             result.css("a"))
                title = title_el.css("::text").get(default="").strip()
                url   = title_el.attrib.get("href", "").strip()
                if "uddg=" in url:
                    # DuckDuckGo wraps each hit in a redirect; unwrap it so the
                    # caller fetches the real page instead of duckduckgo.com.
                    from urllib.parse import urlparse, parse_qs, unquote
                    wrapped = parse_qs(urlparse(url).query).get("uddg")
                    if wrapped:
                        url = unquote(wrapped[0])
                snip  = (result.css("a.result__snippet::text").get() or
                         result.css(".result__snippet::text").get() or
                         result.css("span::text").get() or "").strip()
                if not url or url in seen:
                    continue
                seen.add(url)
                if title or snip:
                    _items.append({{"title": title, "url": url, "snippet": snip}})
                    count += 1

    process = CrawlerProcess()
    process.crawl(DuckDuckGoSpider)
    process.start()

    print(json.dumps(_items))
""")


# ─────────────────────────────────────────────────────────────────────────────
# ScrapySearchEngine
# ─────────────────────────────────────────────────────────────────────────────

class ScrapySearchEngine:
    """Synchronous Scrapy-backed search engine.

    Scrapes DuckDuckGo HTML results — no API key required.  Each call spins up
    a short-lived subprocess to work around Twisted's single-reactor limitation.

    Args:
        max_results: Maximum number of results to return per query.
        timeout:     Per-query subprocess timeout in seconds.
    """

    def __init__(
        self,
        max_results: int = _DEFAULT_MAX_RESULTS,
        timeout: int = _DEFAULT_TIMEOUT,
    ) -> None:
        self.max_results = max_results
        self.timeout = timeout

    def is_configured(self) -> bool:
        """Always ``True`` — DuckDuckGo scraping needs no API key or config."""
        return True

    def search(
        self,
        query: str,
        category: str = "web",
        engine: str = "auto",   # accepted for interface compat, ignored
        time_range: str = "day",  # accepted for interface compat, ignored
    ) -> Dict[str, Any]:
        """Scrape DuckDuckGo for *query* and return a normalised result dict.

        Args:
            query:      Search query string.
            category:   ``"web"`` (default) or ``"news"``.
            engine:     Ignored (kept for interface compatibility).
            time_range: Ignored (kept for interface compatibility).

        Returns:
            ``{"results": [{"title": str, "url": str, "snippet": str}, ...]}``
            or ``{"results": [], "error": str}`` on failure.
        """
        try:
            items = self._run_spider(query, category)
            return {"results": items}
        except Exception as exc:
            logger.error("[ScrapySearch] search failed: %s", exc)
            return {"results": [], "error": str(exc)}

    # ── internals ────────────────────────────────────────────────────────────

    def _run_spider(self, query: str, category: str) -> List[Dict[str, Any]]:
        """Execute the DuckDuckGo spider in a subprocess and return its items."""
        source = _SPIDER_SOURCE.format(
            query=query,
            category=category,
            max_results=self.max_results,
        )

        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".py",
            delete=False,
            prefix="niblit_spider_",
        ) as tmp:
            tmp.write(source)
            spider_path = tmp.name

        try:
            proc = subprocess.run(
                [sys.executable, spider_path],
                capture_output=True,
                text=True,
                timeout=self.timeout,
            )
            if proc.returncode != 0:
                logger.debug("[ScrapySearch] spider stderr: %s", proc.stderr[:500])

            stdout = proc.stdout.strip()
            if not stdout:
                return []

            # The spider prints one JSON array on the last line
            last_line = stdout.splitlines()[-1]
            items = json.loads(last_line)
            return items if isinstance(items, list) else []
        except subprocess.TimeoutExpired:
            logger.warning("[ScrapySearch] spider timed out after %ds", self.timeout)
            return []
        except json.JSONDecodeError as exc:
            logger.warning("[ScrapySearch] JSON parse failed: %s", exc)
            return []
        finally:
            try:
                os.unlink(spider_path)
            except OSError:
                pass


if __name__ == "__main__":
    print('Running scrapy_search.py')
