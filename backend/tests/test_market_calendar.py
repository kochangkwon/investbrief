"""개장일 판단 + 일일 테마 스캔의 휴장일 가드."""
import asyncio
from datetime import date
from unittest.mock import AsyncMock, patch

import pytest

from app.services import scheduler
from app.utils.market_calendar import is_market_open_day


def _run(coro):
    """현재 이벤트 루프를 건드리지 않고 실행 (asyncio.run은 끝에 현재 루프를 비워
    get_event_loop()를 쓰는 다른 테스트를 깨뜨린다)."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


@pytest.mark.parametrize(
    "d, expected",
    [
        (date(2026, 12, 24), True),   # 평일
        (date(2026, 12, 25), False),  # 성탄절
        (date(2026, 12, 26), False),  # 토요일
        (date(2026, 12, 28), True),   # 월요일
        (date(2026, 12, 31), False),  # 연말 휴장일
        (date(2027, 1, 1), False),    # 신정
        (date(2026, 5, 1), False),    # 근로자의 날
    ],
)
def test_is_market_open_day(d, expected):
    assert is_market_open_day(d) is expected


def test_daily_theme_scan_skips_on_closed_day():
    with patch.object(scheduler, "is_market_open_day", return_value=False), \
         patch.object(scheduler.telegram_service, "send_text", new=AsyncMock()) as send, \
         patch.object(scheduler.theme_radar_service, "scan_all_themes", new=AsyncMock()) as scan, \
         patch.object(scheduler, "_stock_picker_run", new=AsyncMock()) as picker:
        _run(scheduler._daily_theme_scan())
    send.assert_not_called()
    scan.assert_not_called()
    picker.assert_not_called()


def test_daily_theme_scan_runs_on_open_day():
    with patch.object(scheduler, "is_market_open_day", return_value=True), \
         patch.object(scheduler.telegram_service, "send_text", new=AsyncMock()) as send, \
         patch.object(scheduler.telegram_service, "escape_html", side_effect=lambda x: x), \
         patch.object(scheduler.theme_radar_service, "scan_all_themes", new=AsyncMock(return_value={})) as scan, \
         patch.object(scheduler, "_stock_picker_run", new=AsyncMock()) as picker:
        _run(scheduler._daily_theme_scan())
    scan.assert_awaited_once()
    picker.assert_awaited_once()
    assert send.await_count == 2



def test_morning_brief_skips_on_closed_day():
    with patch.object(scheduler, "_is_weekday", return_value=True), \
         patch.object(scheduler, "is_market_open_day", return_value=False), \
         patch.object(scheduler.brief_service, "get_brief_by_date", new=AsyncMock()) as get_brief, \
         patch.object(scheduler.telegram_service, "send_text", new=AsyncMock()) as send_text, \
         patch.object(scheduler.telegram_service, "send_brief", new=AsyncMock()) as send_brief:
        _run(scheduler._generate_and_send())
    get_brief.assert_not_called()
    send_text.assert_not_called()
    send_brief.assert_not_called()
