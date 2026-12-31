"""RSS 요청 헤더(403 방지) + 미국 10년물 네이버 폴백 등록."""
import asyncio
from unittest.mock import patch

from app.collectors import market_collector, news_collector, price_collector

_RSS = """<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
<item><title>기사 1</title><link>https://example.com/1</link><pubDate>Thu, 31 Dec 2026 08:00:00 +0900</pubDate></item>
</channel></rss>"""


def _run(coro):
    """현재 이벤트 루프를 건드리지 않고 실행 (asyncio.run은 끝에 현재 루프를 비워
    get_event_loop()를 쓰는 다른 테스트를 깨뜨린다)."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class _Resp:
    text = _RSS

    def raise_for_status(self):
        return None


class _Client:
    seen: dict = {}

    def __init__(self, **kwargs):
        _Client.seen = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url):
        return _Resp()


def test_rss_headers_identify_as_reader():
    ua = news_collector.RSS_HEADERS["User-Agent"]
    assert "InvestBriefRSS" in ua
    assert "Chrome" not in ua and "Safari" not in ua  # 브라우저 위장 금지
    assert "xml" in news_collector.RSS_HEADERS["Accept"]


def test_fetch_rss_sends_headers_and_parses():
    with patch.object(news_collector.httpx, "AsyncClient", _Client):
        items = _run(news_collector._fetch_rss("테스트", "https://example.com/rss"))
    assert _Client.seen.get("headers") == news_collector.RSS_HEADERS
    assert _Client.seen.get("follow_redirects") is True
    assert items and items[0]["title"] == "기사 1" and items[0]["source"] == "테스트"


def test_us10y_registered_for_naver_fallback():
    assert "us10y" in market_collector.NAVER_FALLBACK_KEYS
    assert "us10y" in price_collector._NAVER_GLOBAL_CANDIDATES
