"""APScheduler — 스케줄 관리"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import delete

from app.config import settings
from app.database import async_session
from app.models.brief import DailyBrief
from app.services import ai_summarizer, brief_service, daily_report_service, telegram_service, theme_discovery_service, theme_radar_service, watchlist_service
from app.services.theme_alert_analytics import send_monthly_alert_report
from app.services.theme_alert_tracker import update_alert_returns_for_target
from app.utils.market_calendar import is_market_open_day
from app.utils.timezone import now_kst_naive, today_kst

KST = ZoneInfo("Asia/Seoul")
logger = logging.getLogger(__name__)

scheduler = AsyncIOScheduler(timezone=KST)


def _is_weekday() -> bool:
    """평일 여부 (KST 기준, 토/일 제외)"""
    return datetime.now(KST).weekday() < 5

# 위험진단이 성립하려면 반드시 필요한 축 (개수보다 이게 본질)
ESSENTIAL_GLOBAL_KEYS = ("vix", "usdkrw")


def _global_market_alert_text(global_market: dict | None) -> str | None:
    """글로벌 수집 상태 → 경보 문구 (없으면 None). 순수 함수 — 테스트용 분리.

    P3: 개수 기준(n<5)은 yfinance 상시 실패 환경에서 매일 발동해 알림 피로를
    유발했다. "몇 종 받았나"가 아니라 "위험진단이 가능한가"로 판정한다.
    """
    gm = global_market or {}
    if not gm:
        return (
            "🛑 글로벌 시장 수집 전멸 — 브리프가 글로벌 데이터 없이 발송됨 "
            "(VIX·환율 리스크 시그널 침묵 중)"
        )
    missing = [k for k in ESSENTIAL_GLOBAL_KEYS if k not in gm]
    if missing:
        label = {"vix": "VIX", "usdkrw": "환율"}
        names = ", ".join(label.get(k, k) for k in missing)
        return (
            f"⚠️ 위험진단 축 결손: {names} 없음 — 시장 위험 모드 판정불가 "
            f"(수집 {len(gm)}/10종)"
        )
    return None  # 필수 축 확보 — 개수 부족은 로그만


async def _alert_global_market_failure(global_market: dict | None) -> None:
    """글로벌 시장 수집 실패 운영 경보 (F2 + P3 임계값 재설계).

    2026-08-10~08-14 yfinance 장애 5거래일을 아무도 모르고 지나간 재발 방지.
    필수 축(VIX·환율)이 확보되면 침묵한다.
    """
    text = _global_market_alert_text(global_market)
    if text:
        await telegram_service.send_text(text)
    else:
        logger.info(
            "글로벌 시장 필수 축 확보 (%d/10종) — 경보 없음",
            len(global_market or {}),
        )


async def _alert_flow_fallback(flow: dict | None) -> None:
    """수급 폴백/전체실패 시 운영 경보 (§7.2). 성공(krx)은 침묵.

    + KRX 비밀번호 만료 임박(80일↑) 선제 알림 — 성공 중이어도 보낸다.
    """
    try:
        from app.collectors.investor_flow_collector import krx_password_expiry_notice
        notice = krx_password_expiry_notice()
        if notice:
            await telegram_service.send_text(notice)
    except Exception:
        logger.warning("KRX 비밀번호 만료 알림 실패", exc_info=True)

    source = (flow or {}).get("source")
    if not flow or source is None:
        from app.collectors.investor_flow_collector import krx_reason_text, load_last_krx_error
        err = load_last_krx_error() or {}
        await telegram_service.send_text(
            "🛑 수급 전 소스 실패 — 브리프는 수급 없이 발송됨\n"
            f"원인: {krx_reason_text(err.get('reason'))}\n진단: /flow"
        )
    elif source != "krx":
        label = {"naver": "네이버", "cache": "전일 캐시"}.get(source, source)
        reason = flow.get("krx_reason") or "KRX 조회 실패"
        await telegram_service.send_text(
            f"⚠️ 수급 폴백 {label} (기준일 {flow.get('trade_date', '?')})\n"
            f"원인: {reason}\n진단: /flow"
        )


async def _generate_and_send():
    """매일 아침 브리프 생성 + 텔레그램 발송 — 주말·휴장일(공휴일·연말 휴장)은 건너뛴다."""
    if not _is_weekday():
        logger.info("스케줄: 주말 — 모닝브리프 스킵")
        return
    if not is_market_open_day():
        logger.info("스케줄: 휴장일 — 모닝브리프 스킵")
        return
    logger.info("스케줄: 모닝브리프 생성 시작")
    try:
        async with async_session() as session:
            existing = await brief_service.get_brief_by_date(session, today_kst())
            if existing:
                if existing.sent_at:
                    logger.info("스케줄: 오늘 브리프 이미 발송됨, 스킵")
                    return
                logger.info("스케줄: 오늘 브리프 존재, 미발송 → 발송 진행")
                sent = await telegram_service.send_brief(existing)
                if sent:
                    existing.sent_at = now_kst_naive()
                    await session.commit()
                    logger.info("스케줄: 기존 브리프 재발송 성공")
                else:
                    logger.error("스케줄: 기존 브리프 재발송 실패 — sent_at 기록 보류")
                    await telegram_service.send_text(
                        "⚠️ 모닝브리프 발송에 실패했습니다. 다음 스케줄에 재시도합니다."
                    )
                return

            brief = await brief_service.generate_daily_brief(session)
            sent = await telegram_service.send_brief(brief)
            if sent:
                brief.sent_at = now_kst_naive()
                await session.commit()
                logger.info("스케줄: 모닝브리프 완료")
                await _alert_flow_fallback(brief.investor_flow)
                await _alert_global_market_failure(brief.global_market)
            else:
                logger.error(
                    "스케줄: 모닝브리프 발송 실패 (id=%s) — sent_at 기록 보류, 다음 스케줄에 재시도",
                    brief.id,
                )
                await telegram_service.send_text(
                    "⚠️ 모닝브리프 발송에 실패했습니다. 다음 스케줄에 재시도합니다."
                )
    except Exception:
        logger.exception("스케줄: 모닝브리프 생성 실패")
        await telegram_service.send_text("⚠️ 모닝브리프 생성 중 오류가 발생했습니다.")


async def _send_us_market():
    """평일 미국 시장 동향 발송 (모닝브리프와 분리)"""
    if not _is_weekday():
        logger.info("스케줄: 주말 — 미국 시장 발송 스킵")
        return
    logger.info("스케줄: 미국 시장 동향 발송 시작")
    try:
        sent = await telegram_service.send_us_market_brief()
        if sent:
            logger.info("스케줄: 미국 시장 발송 완료")
        else:
            logger.info("스케줄: 미국 시장 데이터 없음 — 발송 스킵")
    except Exception:
        logger.exception("스케줄: 미국 시장 발송 실패")


async def _midday_watchlist_check():
    """12:00 점심 — 관심종목 변동 알림"""
    if not _is_weekday():
        logger.info("스케줄: 주말 — 점심 체크 스킵")
        return
    logger.info("스케줄: 점심 관심종목 체크 시작")
    try:
        async with async_session() as session:
            items = await watchlist_service.check_watchlist(session)

        if not items:
            logger.info("스케줄: 관심종목 없음, 알림 건너뜀")
            return

        # 주목할 만한 변동이 있는 종목만 필터
        alerts: list[str] = []
        for w in items:
            parts: list[str] = []

            # 가격 변동 ±2% 이상
            price = w.get("price")
            if price and abs(price["change_pct"]) >= 2.0:
                sign = "+" if price["change_pct"] > 0 else ""
                parts.append(f"주가 {sign}{price['change_pct']:.1f}%")

            # 뉴스 있음
            if w.get("news"):
                parts.append(f"뉴스 {len(w['news'])}건")

            # 공시 있음
            if w.get("disclosures"):
                parts.append(f"공시 {len(w['disclosures'])}건")

            if parts:
                alerts.append(f"• <b>{w['stock_name']}</b>: {' | '.join(parts)}")

        if not alerts:
            logger.info("스케줄: 주목할 변동 없음")
            return

        msg = "🔔 <b>점심 관심종목 알림</b>\n\n" + "\n".join(alerts)
        await telegram_service.send_text(msg)
        logger.info("스케줄: 점심 알림 발송 (%d종목)", len(alerts))

    except Exception:
        logger.exception("스케줄: 점심 체크 실패")
        await telegram_service.send_text("⚠️ 점심 관심종목 체크 중 오류가 발생했습니다.")


DROP_THRESHOLD_PCT = -5.0  # 전일 대비 이 % 이하로 하락하면 급락 알림
_drop_alert_sent: dict[str, date] = {}  # stock_code -> 마지막 알림 발송일 (종목당 하루 1회 쿨다운)


async def _intraday_drop_check():
    """장중 30분 — 관심종목 급락 감지 + AI 이슈 분석 알림 (평일 09:00~15:30)"""
    if not _is_weekday():
        return
    logger.info("스케줄: 장중 급락 체크 시작")
    try:
        async with async_session() as session:
            drops = await watchlist_service.detect_price_drops(session, DROP_THRESHOLD_PCT)

        if not drops:
            return

        today = datetime.now(KST).date()
        for d in drops:
            code = d["stock_code"]
            # 종목당 하루 1회 쿨다운 (30분 폴링 중복 알림 방지)
            if _drop_alert_sent.get(code) == today:
                continue

            price = d["price"]
            analysis = await ai_summarizer.analyze_price_drop(
                stock_name=d["stock_name"],
                stock_code=code,
                change_pct=price["change_pct"],
                current_price=price["close"],
                news_items=d["news"],
                disclosure_items=d["disclosures"],
            )

            msg = (
                f"🚨 <b>급락 감지 — {telegram_service.escape_html(d['stock_name'])}</b>\n"
                f"현재가 {int(price['close']):,}원 ({price['change_pct']:.1f}%)\n\n"
                + telegram_service.escape_html(analysis)
            )

            # 관련 뉴스 링크 (최대 2건)
            links = [
                f'• <a href="{n["link"]}">{telegram_service.escape_html(n["title"][:40])}</a>'
                for n in d["news"][:2] if n.get("link")
            ]
            if links:
                msg += "\n\n📰 관련 뉴스\n" + "\n".join(links)

            sent = await telegram_service.send_text(msg)
            if sent:
                _drop_alert_sent[code] = today
                logger.info(
                    "스케줄: 급락 알림 발송 — %s (%.1f%%)",
                    d["stock_name"], price["change_pct"],
                )
            else:
                logger.error("스케줄: 급락 알림 발송 실패 — %s", d["stock_name"])

    except Exception:
        logger.exception("스케줄: 장중 급락 체크 실패")


async def _daily_report():
    """16:30 장 마감 후 관심종목 일일 리포트"""
    logger.info("스케줄: 일일 리포트 시작")
    try:
        await daily_report_service.send_daily_report()
    except Exception:
        logger.exception("스케줄: 일일 리포트 실패")
        await telegram_service.send_text("⚠️ 일일 리포트 생성 중 오류가 발생했습니다.")


async def _daily_theme_scan():
    """평일 매일 테마 선행 스캐너 (08:10 KST) — 휴장일(공휴일·연말 휴장)은 건너뛴다.

    수동 실행(/theme-scan)은 이 가드를 거치지 않는다.
    """
    if not is_market_open_day():
        logger.info("일일 테마 스캔 건너뜀 — 휴장일")
        return
    logger.info("일일 테마 스캔 시작")
    await telegram_service.send_text("🔍 테마 스캔 시작")
    try:
        results = await theme_radar_service.scan_all_themes()
        total_new = sum(results.values())
        logger.info("일일 테마 스캔 완료 — 신규 감지 %d건: %s", total_new, results)
        hit_lines = [
            f"• {telegram_service.escape_html(name)}: {count}건"
            for name, count in results.items() if count
        ]
        detail = "\n" + "\n".join(hit_lines) if hit_lines else ""
        # 검증 실패(미판정)는 조용히 소거하지 않고 표기 — 장애/무재료 구분 가능하게
        verify_failed = theme_radar_service.last_scan_stats.get("verify_failed", 0)
        fail_note = (
            f"\n⚠️ 검증 실패(미판정) {verify_failed}건 — 다음 스캔에서 재시도"
            if verify_failed else ""
        )
        await telegram_service.send_text(
            f"✅ 테마 스캔 완료 — 신규 감지 {total_new}건{detail}{fail_note}"
        )
        # 픽커 체이닝: 스캔 완료 직후 실행 (기존 08:25 고정 크론은 스캔이
        # 6.6~11.9분 걸려 레이스가 있었음 — 지연 시 어제 후보 발송 위험)
        await _stock_picker_run()
    except Exception:
        logger.exception("일일 테마 스캔 실패")
        await telegram_service.send_text("⚠️ 테마 스캔 중 오류가 발생했습니다.")


async def _weekly_theme_discovery():
    """주 1회 테마 정리 + 아카이브 기반 발굴·자동 등록 (매주 월요일 07:45)

    정리를 먼저 돌려야 활성 테마 총 상한(MAX_ACTIVE_THEMES)이 그 주의 신규
    등록 여유로 정확히 반영된다.
    """
    cleaned: list[str] = []

    # 1) 휴면 테마 비활성화 (42일 무감지 + 생성 42일 경과 — 계절성 테마 보호)
    try:
        cleaned += await theme_discovery_service.deactivate_stale_themes()
    except Exception:
        logger.exception("휴면 테마 정리 실패")

    # 2) 저수율 테마 비활성화 (수율 5% 미만 AND 30일 수혜주 0건)
    try:
        cleaned += await theme_discovery_service.retire_low_yield_themes()
    except Exception:
        logger.exception("저수율 테마 정리 실패")

    # 3) 임시 초과석 해소 — 전 테마 14일 관찰 후 생산성 꼴찌를 빼 상한(15)으로 복귀
    try:
        overflow = await theme_discovery_service.resolve_overflow_themes()
        if overflow:
            await telegram_service.send_text(
                f"🧪 임시 초과 해소: {', '.join(overflow)} 비활성화 "
                f"(생산성 꼴찌 · 되돌리기: /theme-on \"테마명\")"
            )
    except Exception:
        logger.exception("임시 초과 해소 실패")

    if cleaned:
        await telegram_service.send_text(
            f"🧹 테마 {len(cleaned)}건 비활성화: "
            f"{', '.join(cleaned)} (되돌리기: /theme-on \"테마명\")"
        )
        logger.info("테마 %d건 비활성화: %s", len(cleaned), cleaned)

    # 4) 발굴 + 신규 테마 자동 등록 (리포트 내부에서 상한·교체·임시초과 적용)
    logger.info("주간 테마 발굴 시작")
    try:
        await theme_discovery_service.send_weekly_theme_report()
        logger.info("주간 테마 발굴 완료")
    except Exception:
        logger.exception("주간 테마 발굴 실패")


from pathlib import Path

# "오를 종목" 피처 검증 자동 실행 — 최초 1회 + 이후 90일마다 재검증 (P4-1).
# 마커 파일에 마지막 검증일(ISO)을 기록한다. 기존 "영구 동결"은 국면이 바뀌어도
# 신호가 고정되는 문제였음.
FEATURE_VALIDATION_TARGET = date(2026, 9, 11)
REVALIDATION_INTERVAL_DAYS = 90
_FEATURE_VALIDATION_MARKER = Path(__file__).resolve().parents[2] / ".feature_validation_done"


def _last_validation_date() -> Optional[date]:
    """마커의 마지막 검증일. 없거나 파싱 실패 시 None."""
    try:
        return date.fromisoformat(_FEATURE_VALIDATION_MARKER.read_text().strip())
    except (OSError, ValueError):
        return None


async def _feature_validation_check():
    """목표일 이후 매일 게이트 체크 → 충분하면 분석·발송. 90일마다 재검증."""
    is_revalidation = _FEATURE_VALIDATION_MARKER.exists()
    if is_revalidation:
        last = _last_validation_date()
        if last and (today_kst() - last).days < REVALIDATION_INTERVAL_DAYS:
            return
        # 마커 파싱 실패(last None)면 안전하게 재검증 진행
    if today_kst() < FEATURE_VALIDATION_TARGET:
        return
    try:
        from app.services import feature_validation_service as fv
        from app.services import stock_picker_service as sp
        result = await fv.analyze()
        if not result.get("ready"):
            logger.info("피처 검증 대기: %s", result.get("reason"))
            return
        old_features = {s["feature"] for s in sp.load_signals()}
        # 양수·robust 신호를 픽커 설정으로 저장 (없으면 빈 리스트 → 픽커 무동작)
        signals = fv.extract_picker_signals(result)
        sp.save_signals(signals, validated_at=today_kst().isoformat())
        await telegram_service.send_text(fv.format_report(result))
        new_features = {s["feature"] for s in signals}
        if is_revalidation:
            if old_features != new_features:
                added = sorted(new_features - old_features)
                removed = sorted(old_features - new_features)
                await telegram_service.send_text(
                    "🔄 분기 재검증 — 픽커 신호 변경:\n"
                    + (f"  + 추가: {', '.join(added)}\n" if added else "")
                    + (f"  − 제거: {', '.join(removed)}" if removed else "")
                )
            else:
                logger.info("분기 재검증: 신호 구성 유지 (%d개)", len(signals))
        elif signals:
            await telegram_service.send_text(
                f"✅ 양수·robust 신호 {len(signals)}개 발견 → 내일부터 '오를 종목 후보' 자동 발송."
            )
        else:
            await telegram_service.send_text(
                "ℹ️ 양수·robust 신호 없음 → '오를 종목 후보'는 보류(방어 필터는 유지)."
            )
        _FEATURE_VALIDATION_MARKER.write_text(today_kst().isoformat())
        logger.info("피처 검증 분석 발송 완료 (N=%d, 신호=%d, 재검증=%s)",
                    result["n"], len(signals), is_revalidation)
    except Exception:
        logger.exception("피처 검증 자동 분석 실패")


async def _stock_picker_run():
    """매일 스캔 후 — 검증 신호가 있으면 당일 통과 종목 점수화·후보 발송 (없으면 no-op)."""
    try:
        from app.services import stock_picker_service as sp
        await sp.run_and_send()
    except Exception:
        logger.exception("스케줄: 오를 종목 후보 픽커 실패")


async def _track_alert_returns_30d():
    try:
        await update_alert_returns_for_target(30)
    except Exception:
        logger.exception("스케줄: D+30 알림 가격 추적 실패")


async def _track_alert_returns_60d():
    try:
        await update_alert_returns_for_target(60)
    except Exception:
        logger.exception("스케줄: D+60 알림 가격 추적 실패")


async def _track_alert_returns_90d():
    try:
        await update_alert_returns_for_target(90)
    except Exception:
        logger.exception("스케줄: D+90 알림 가격 추적 실패")


async def _monthly_alert_report():
    try:
        await send_monthly_alert_report()
    except Exception:
        logger.exception("스케줄: 월간 테마 알림 리포트 실패")


async def _cleanup_old_data():
    """180일 이전 데이터 삭제 — 테마 발굴용 누적 데이터 확보"""
    try:
        cutoff = today_kst() - timedelta(days=180)
        async with async_session() as session:
            result = await session.execute(
                delete(DailyBrief).where(DailyBrief.date < cutoff)
            )
            await session.commit()
            if result.rowcount > 0:
                logger.info("스케줄: %d건 오래된 브리프 삭제", result.rowcount)
    except Exception:
        logger.exception("스케줄: 데이터 정리 실패")


def start_scheduler():
    """스케줄러 시작"""
    # 구버전 job ID 잔재 정리 (영속 jobstore 사용 시 안전장치 — 1회용)
    try:
        scheduler.remove_job("weekly_theme_scan")
        logger.info("구 job 'weekly_theme_scan' 제거")
    except Exception:
        pass  # 없으면 정상

    hour = settings.brief_send_hour

    scheduler.add_job(_generate_and_send, "cron", day_of_week="mon-fri", hour=hour, minute=settings.brief_send_minute, id="morning_brief", replace_existing=True)
    scheduler.add_job(
        _send_us_market, "cron",
        day_of_week="mon-fri",
        hour=settings.us_market_send_hour, minute=settings.us_market_send_minute,
        id="us_market_brief", replace_existing=True, misfire_grace_time=300,
    )
    scheduler.add_job(_midday_watchlist_check, "cron", day_of_week="mon-fri", hour=12, minute=0, id="midday_check", replace_existing=True)
    scheduler.add_job(
        _intraday_drop_check, "cron",
        day_of_week="mon-fri", hour="9-15", minute="0,30",  # 09:00~15:30 30분 간격
        id="intraday_drop_check", replace_existing=True, misfire_grace_time=120,
    )
    scheduler.add_job(
        _daily_report, "cron", hour=16, minute=30,
        id="daily_report", day_of_week="mon-fri",
    )
    scheduler.add_job(
        _daily_theme_scan, "cron",
        day_of_week=settings.theme_scan_days,  # 2026-11-26: 평일 매일 → 주 1회(기본 mon). config.theme_scan_days
        hour=8, minute=10,
        id="daily_theme_scan",
        replace_existing=True,
        misfire_grace_time=300,  # 서버 재시작 등으로 5분 내 늦어져도 재시도 허용
    )
    scheduler.add_job(
        _weekly_theme_discovery, "cron",
        day_of_week="mon", hour=7, minute=45,
        id="weekly_theme_discovery",
        replace_existing=True,
        misfire_grace_time=3600,  # 서버 부팅 지연 대비 (일요일 서버 중지 환경)
    )
    scheduler.add_job(_cleanup_old_data, "cron", day_of_week="mon-fri", hour=18, minute=0, id="cleanup", replace_existing=True)

    # "오를 종목" 피처 검증 — 목표일 이후 매일 체크, 충분하면 1회 자동 분석·발송
    scheduler.add_job(
        _feature_validation_check, "cron", day_of_week="mon-fri", hour=18, minute=35,
        id="feature_validation_check", replace_existing=True, misfire_grace_time=3600,
    )
    # 오를 종목 후보 픽커 — 별도 크론 없이 _daily_theme_scan 완료 직후 체이닝
    # (고정 08:25는 스캔 소요 6.6~11.9분과 레이스 — run_and_send 내부에도
    #  "오늘 스캔 completed + 오늘자 스냅샷" 신선도 가드가 있다)

    # ── v3 Phase 3: 테마 알림 D+30/60/90 가격 추적 (평일 18:05/15/25) ──
    scheduler.add_job(
        _track_alert_returns_30d, "cron", day_of_week="mon-fri", hour=18, minute=5,
        id="theme_alert_returns_30d", replace_existing=True, misfire_grace_time=3600,
    )
    scheduler.add_job(
        _track_alert_returns_60d, "cron", day_of_week="mon-fri", hour=18, minute=15,
        id="theme_alert_returns_60d", replace_existing=True, misfire_grace_time=3600,
    )
    scheduler.add_job(
        _track_alert_returns_90d, "cron", day_of_week="mon-fri", hour=18, minute=25,
        id="theme_alert_returns_90d", replace_existing=True, misfire_grace_time=3600,
    )
    # ── v3 Phase 4: 월간 리포트 (매월 1일 09:10) ──
    scheduler.add_job(
        _monthly_alert_report, "cron", day=1, hour=9, minute=10,
        id="theme_alert_monthly_report", replace_existing=True, misfire_grace_time=3600 * 24,
    )

    scheduler.start()
    logger.info(
        "스케줄러 시작: %02d:%02d 브리프 | 평일 %02d:%02d 미국시장 | 12:00 점심체크 | 평일 09:00~15:30 급락체크(30분) | 16:30 일일리포트 | 평일 08:10 일일테마스캔 | 일 09:00 테마발굴 | 18:00 정리",
        hour, settings.brief_send_minute,
        settings.us_market_send_hour, settings.us_market_send_minute,
    )


def stop_scheduler():
    """스케줄러 종료"""
    if scheduler.running:
        scheduler.shutdown(wait=False)
        logger.info("스케줄러 종료")
