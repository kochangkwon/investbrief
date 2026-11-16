"""종목 검색 (네이버 증권 자동완성)"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import httpx

logger = logging.getLogger(__name__)

NAVER_AC_URL = "https://ac.stock.naver.com/ac"

# 2026-11-16: 연결 재사용.
# 종전엔 호출마다 새 AsyncClient(= DNS 조회 + TCP + TLS)를 열었다. 테마 스캔은 이 함수를 스캔당 약 9,000회 부르는데,
# macOS 27.2.1 업데이트(11/12) 뒤 DNS 조회가 매번 약 0.1초 걸리면서 건당 52ms → 166ms, 스캔이 12분 → 31~37분으로 늘었다
# (StockAI 08:30 배치가 스캔 완료를 기다리다 건너뜀). 클라이언트 하나를 재사용하면 건당 약 15ms.
# 호출 간 최소 간격을 둬 네이버에 보내는 속도는 종전(초당 약 19건)과 비슷한 수준으로 유지한다.
_MIN_INTERVAL_SEC = 0.03
_client: httpx.AsyncClient | None = None
_client_loop: asyncio.AbstractEventLoop | None = None
_last_call = 0.0


def _get_client() -> httpx.AsyncClient:
    """이벤트 루프당 1개의 재사용 클라이언트. 루프가 바뀌었거나(스크립트의 asyncio.run) 닫혔으면 새로 만든다."""
    global _client, _client_loop
    loop = asyncio.get_running_loop()
    if _client is None or _client.is_closed or _client_loop is not loop:
        _client = httpx.AsyncClient(
            timeout=5,
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=2, keepalive_expiry=30),
        )
        _client_loop = loop
    return _client


async def _reset_client() -> None:
    global _client
    c, _client = _client, None
    if c is not None:
        try:
            await c.aclose()
        except Exception:
            pass


async def _get(params: dict[str, str]) -> httpx.Response:
    """재사용 연결로 조회. 끊긴 keep-alive 등 전송 오류는 새 연결로 1회만 재시도."""
    global _last_call
    wait = _MIN_INTERVAL_SEC - (time.monotonic() - _last_call)
    if wait > 0:
        await asyncio.sleep(wait)
    try:
        resp = await _get_client().get(NAVER_AC_URL, params=params)
    except httpx.TransportError:
        await _reset_client()
        resp = await _get_client().get(NAVER_AC_URL, params=params)
    finally:
        _last_call = time.monotonic()
    resp.raise_for_status()
    return resp


async def search_stocks(query: str, limit: int = 10) -> list[dict[str, Any]]:
    """종목명/코드로 검색"""
    if not query.strip():
        return []

    params = {"q": query, "target": "stock"}
    try:
        resp = await _get(params)

        data = resp.json()
        results = []
        for item in data.get("items", []):
            if item.get("nationCode") != "KOR":
                continue
            results.append({
                "stock_name": item["name"],
                "stock_code": item["code"],
                "market": item.get("typeName", ""),
            })
            if len(results) >= limit:
                break
        return results
    except Exception:
        logger.exception("종목 검색 실패: %s", query)
        return []
