"""국내 증시 개장일 판단 — 주말·공휴일·근로자의 날·연말 휴장일(12/31) 제외.

휴장일에 돌 필요가 없는 스케줄 잡(일일 테마 스캔 등)의 가드로 쓴다.
`holidays` 패키지를 못 불러오면 주말·고정 휴장일만 가린다(그 밖의 날은 개장일로 본다).
"""
from __future__ import annotations

from datetime import date
from typing import Optional

from app.utils.timezone import today_kst

try:
    import holidays as _holidays

    _KR_HOLIDAYS = _holidays.KR(years=range(2025, 2031))
except Exception:  # 패키지 없음/초기화 실패 — 주말·고정 휴장일만 판단
    _KR_HOLIDAYS = None


def is_market_open_day(d: Optional[date] = None) -> bool:
    """국내 증시가 열리는 날이면 True (KST 기준, d 생략 시 오늘)."""
    if d is None:
        d = today_kst()
    if d.weekday() >= 5:
        return False
    if (d.month, d.day) in ((5, 1), (12, 31)):  # 근로자의 날 · 연말 휴장일
        return False
    if _KR_HOLIDAYS is not None and d in _KR_HOLIDAYS:
        return False
    return True
