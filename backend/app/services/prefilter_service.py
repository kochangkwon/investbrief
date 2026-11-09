"""테마 스캔 결과 사전 필터링.

`scan_single_theme`이 Claude 검증 통과한 종목 중 이미 폭등했거나 시총이
너무 작은 종목을 사전 제외해서 StockAI pipeline_agent의 즉시제외 비율을
줄인다.

F5(재무 리스크): `risk_flags`(DART 공시 기반 네거티브 스크리닝)를 배선.
그룹(A~D) 중 하나라도 "위험" 판정이면 하드 제외. 조회 실패/커버리지 밖은
보수적 통과 (DART 미등록 신규 종목 등).
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Optional

import pandas as pd

from app.collectors import kiwoom_collector, price_collector
from app.database import async_session
from app.services import risk_flags
from app.utils.timezone import today_kst

logger = logging.getLogger(__name__)


# ── 임계값 ──────────────────────────────────────────────────────────
PREFILTER_RSI_MAX = 70.0
PREFILTER_MA20_RATIO_MAX = 1.30      # 현재가 ≤ MA20 × 1.30
# 2026-11-09: 1.50 → 1.05. 피처 스냅샷 647건(6/29~11/9, 통과+제외 전체)의 D+20 수익률(−KOSPI):
#   ma60_ratio ≤0.95 +5.7%p(승률 48%) · 0.95~1.05 +5.3%p · 1.05~1.15 −0.4%p(22%) · 1.15~1.30 −0.9%p · >1.30 −7.8%p(17%).
#   analyze_feature_dataset 홀드아웃에서도 ma60_ratio 상·하위 차 −4.6%p robust(train −4.3/val −3.9).
#   '이미 60일선 위로 5% 넘게 달린 종목'은 뉴스가 늦게 반영된 후보 — 전부 음의 알파. 표본은 약세장(6~11월)이라 1월 재측정.
#   되돌림: 1.50. 측정: stock-investment-program/backend/scripts/show_extension_effect.py
PREFILTER_MA60_RATIO_MAX = 1.05
PREFILTER_5D_RETURN_MAX = 0.30       # 5일 누적 +30% 미만
PREFILTER_MIN_MARKET_CAP = 50_000_000_000  # 500억 원

# 수급 필터 (키움 REST) — 세력이 하락에 베팅 중인 종목 제외
PREFILTER_SHORT_WEIGHT_MAX = 15.0    # 최근 5일 공매도 비중 평균(%) 상한
PREFILTER_LENDING_SURGE_MAX = 1.5    # 대차잔고 급증 배수 상한 (최신/직전평균)
# ── 대형주(시총 ≥ 10조) 전용 임계 (STOCKAI_LARGECAP_TRACK L1, 2026-09-10) ──
# 대형주는 기관 헤지로 공매도·대차가 구조적으로 높아 단일 잣대가 평상시 수치를
# 경고로 읽었다 (실측: 삼성바이오 F8 1.57, 현대차 F7 17.6%, LG이노텍 F8 1.51 —
# 전부 아래 임계로는 통과). F1/F4/F5는 체격 무관 보편 리스크라 무변경.
PREFILTER_LARGECAP_MIN_MCAP = 10_000_000_000_000
PREFILTER_SHORT_WEIGHT_MAX_LARGECAP = 25.0
PREFILTER_LENDING_SURGE_MAX_LARGECAP = 2.0

PREFILTER_CONCURRENCY = 5

# F5 재무 리스크 조회 타임아웃 (DART 3회 호출 — 캐시 시 즉시)
RISK_FLAGS_TIMEOUT_SEC = 25.0


@dataclass
class PrefilterResult:
    """사전 필터 결과 — 통과/제외 여부와 사유, 측정값."""
    code: str
    passed: bool
    reasons: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)


# ── 보조 계산 함수 ──────────────────────────────────────────────────


def _calc_rsi(closes: list[float], period: int = 14) -> Optional[float]:
    """단순 RSI. closes는 오름차순(마지막이 최신). 데이터 부족 시 None."""
    if len(closes) < period + 1:
        return None
    gains: list[float] = []
    losses: list[float] = []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_gain = sum(gains[-period:]) / period
    avg_loss = sum(losses[-period:]) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))


def _calc_ma(closes: list[float], period: int) -> Optional[float]:
    if len(closes) < period:
        return None
    return sum(closes[-period:]) / period


# ── FDR 동기 호출을 스레드풀로 ─────────────────────────────────────


def _fetch_closes_sync(stock_code: str) -> list[float]:
    """직전 180일 종가 (오름차순). 실패/컬럼 누락 시 빈 리스트."""
    end = today_kst()
    start = end - timedelta(days=180)
    df = price_collector.fetch_close_history(stock_code, start=start, end=end)
    if df is None or "Close" not in df.columns:
        return []
    return [float(c) for c in df["Close"].tolist() if pd.notna(c)]


async def _fetch_closes(stock_code: str) -> list[float]:
    return await asyncio.to_thread(_fetch_closes_sync, stock_code)


async def _fetch_market_cap(stock_code: str) -> Optional[int]:
    return await asyncio.to_thread(price_collector.fetch_market_cap, stock_code)


# ── 개별 필터 (순수 함수 — 데이터를 받아 판정) ─────────────────────


def _check_price_filters(
    closes: list[float],
) -> tuple[Optional[bool], list[str], dict[str, Any]]:
    """F1~F4: 가격/이격도/모멘텀.

    반환 (passed, reasons, metrics):
    - 데이터 부족/무효 → (False, [reason], {}) — fail-closed.
      상장 60일 미만 신규주는 RSI·이격·모멘텀을 하나도 측정할 수 없는 채
      통과하는 구멍이었음(변동성 최대 구간). F6(시총)과 동일 정책으로 통일.
    - 위반 1개 이상 → (False, [reasons], metrics)
    - 모두 정상 → (True, [], metrics)
    """
    if not closes or len(closes) < 60:
        return False, ["F1-4: 가격 데이터 부족 (<60일) — 제외 (fail-closed)"], {}

    current = closes[-1]
    if current <= 0:
        return False, ["F1-4: 현재가 무효 — 제외 (fail-closed)"], {}

    metrics: dict[str, Any] = {"current": current}
    fails: list[str] = []

    rsi = _calc_rsi(closes, 14)
    if rsi is not None:
        metrics["rsi"] = round(rsi, 1)
        if rsi >= PREFILTER_RSI_MAX:
            fails.append(f"F1: RSI {rsi:.1f} ≥ {PREFILTER_RSI_MAX}")

    ma20 = _calc_ma(closes, 20)
    if ma20 and ma20 > 0:
        ratio20 = current / ma20
        metrics["ma20_ratio"] = round(ratio20, 3)
        if ratio20 > PREFILTER_MA20_RATIO_MAX:
            fails.append(
                f"F2: MA20 +{(ratio20 - 1) * 100:.0f}% > "
                f"+{(PREFILTER_MA20_RATIO_MAX - 1) * 100:.0f}%"
            )

    ma60 = _calc_ma(closes, 60)
    if ma60 and ma60 > 0:
        ratio60 = current / ma60
        metrics["ma60_ratio"] = round(ratio60, 3)
        if ratio60 > PREFILTER_MA60_RATIO_MAX:
            fails.append(
                f"F3: MA60 +{(ratio60 - 1) * 100:.0f}% > "
                f"+{(PREFILTER_MA60_RATIO_MAX - 1) * 100:.0f}%"
            )

    if len(closes) >= 6 and closes[-6] > 0:
        ret_5d = (current - closes[-6]) / closes[-6]
        metrics["return_5d"] = round(ret_5d, 3)
        if ret_5d > PREFILTER_5D_RETURN_MAX:
            fails.append(
                f"F4: 5일 +{ret_5d * 100:.1f}% > "
                f"+{PREFILTER_5D_RETURN_MAX * 100:.0f}%"
            )

    if fails:
        return False, fails, metrics
    return True, [], metrics


def _check_market_cap_filter(
    mcap: Optional[int],
) -> tuple[Optional[bool], list[str], dict[str, Any]]:
    """F6: 시총 ≥ PREFILTER_MIN_MARKET_CAP.

    정책 (StockAI 매매 파이프라인 입력 기준):
    - mcap == -1 (리스팅에 코드 없음) → 제외 (fail-closed)
    - mcap is None (리스팅 로드 자체 실패) → 제외 (fail-closed) + 경고 로그
      ※ 캐시 도입으로 스캔당 최대 2회 다운로드라 실패 확률이 낮아짐.
        리스팅 실패는 전 종목에 동일 적용되므로 그날 시그널 0건 = 의도된 안전 동작.
    - mcap < 기준 → 제외
    """
    if mcap is None:
        logger.warning("[prefilter] 시총 리스팅 로드 실패 — fail-closed 제외")
        return False, ["F6: 시총 조회 실패 (리스팅 로드 실패) — 제외"], {}
    if mcap == -1:
        return False, ["F6: 리스팅에 종목 없음 — 제외"], {"market_cap": -1}
    if mcap < PREFILTER_MIN_MARKET_CAP:
        return False, [
            f"F6: 시총 {mcap / 1e8:.0f}억 < "
            f"{PREFILTER_MIN_MARKET_CAP / 1e8:.0f}억"
        ], {"market_cap": mcap}
    return True, [], {"market_cap": mcap}


def _check_supply_demand_filter(
    signal: Optional[dict[str, Any]],
    mcap: Optional[int] = None,
) -> tuple[Optional[bool], list[str], dict[str, Any]]:
    """F7~F8: 키움 수급(공매도/대차) 필터.

    - signal None(키 미설정/조회 실패) → (None, [], {}) → 보수적 통과
    - F7: 최근 5일 공매도 비중 ≥ 상한 AND 상승 추세 → 제외
    - F8: 대차잔고 급증(최신/직전평균 ≥ 상한) → 제외
    - 시총 ≥ PREFILTER_LARGECAP_MIN_MCAP: 대형주 임계 적용(F7[L]/F8[L] 표기).
      시총 미확인(None)은 대형주 아님으로 처리 — 완화 미적용(fail-conservative).
    기관·외국인 순매매 등 나머지 값은 메트릭으로만 첨부(하드 필터 아님).
    """
    if not signal:
        return None, [], {}

    largecap = mcap is not None and mcap >= PREFILTER_LARGECAP_MIN_MCAP
    sw_max = PREFILTER_SHORT_WEIGHT_MAX_LARGECAP if largecap else PREFILTER_SHORT_WEIGHT_MAX
    surge_max = PREFILTER_LENDING_SURGE_MAX_LARGECAP if largecap else PREFILTER_LENDING_SURGE_MAX
    tag = "[L]" if largecap else ""

    metrics: dict[str, Any] = dict(signal)
    fails: list[str] = []

    sw5 = signal.get("short_weight_5d")
    if (
        sw5 is not None
        and sw5 >= sw_max
        and signal.get("short_weight_rising")
    ):
        fails.append(
            f"F7{tag}: 공매도비중 {sw5:.1f}% ≥ {sw_max:.0f}% 상승추세"
        )

    surge = signal.get("lending_surge")
    if surge is not None and surge >= surge_max:
        fails.append(
            f"F8{tag}: 대차잔고 급증 ×{surge:.2f} ≥ ×{surge_max}"
        )

    if fails:
        return False, fails, metrics
    return True, [], metrics


# ── F5: 재무 리스크 (DART 네거티브 스크리닝) ────────────────────────


async def _fetch_risk_report(stock_code: str) -> Optional[dict[str, Any]]:
    """risk_flags 리포트 조회. 실패/타임아웃 → None (보수적 통과)."""
    try:
        async with async_session() as session:
            return await asyncio.wait_for(
                risk_flags.get_risk_flags(session, stock_code),
                timeout=RISK_FLAGS_TIMEOUT_SEC,
            )
    except asyncio.TimeoutError:
        logger.warning("[prefilter] %s F5 재무리스크 조회 타임아웃 — 보수적 통과", stock_code)
        return None
    except Exception:
        logger.warning("[prefilter] %s F5 재무리스크 조회 예외 — 보수적 통과", stock_code, exc_info=True)
        return None


def _check_risk_flags_filter(
    report: Optional[dict[str, Any]],
) -> tuple[Optional[bool], list[str], dict[str, Any]]:
    """F5: 재무 리스크 그룹(A~D) 중 "위험" 판정 시 제외.

    - report None(조회 실패/타임아웃) 또는 error(커버리지 밖) → (None, [], {}) 보수적 통과
    - 하나 이상 그룹이 "위험" → 제외
    - "주의" 이하는 통과 (레벨은 메트릭으로 첨부)
    """
    if not report or report.get("error"):
        return None, [], {}

    flags = report.get("flags") or {}
    levels = {name: (g or {}).get("level") for name, g in flags.items()}
    metrics: dict[str, Any] = {"risk_levels": levels}

    # 2026-10-28 실측(8/15~10/10, 10거래일 후 수익률): 사전필터 통과 148건 −4.1%(승률 32%) vs
    #   F5 B그룹(이익-현금 괴리·CAPEX) 단독 거부 57건 +1.4%(승률 51%) — B는 성장·투자기 기업을 걸러내 후보의 더 나은 절반을
    #   버리고 있었다. D(희석) 거부 −5.6%, B+D −5.0%는 필터가 맞음. → 제외는 C(차입)·D(희석) "위험"만, A/B는 메트릭만 첨부.
    danger = [name for name, lv in levels.items() if lv == "위험" and (name.startswith("C_") or name.startswith("D_"))]
    noted = [name for name, lv in levels.items() if lv == "위험" and not (name.startswith("C_") or name.startswith("D_"))]
    if noted:
        metrics["risk_noted"] = noted
    if danger:
        return False, [f"F5: 재무리스크 위험 ({', '.join(danger)})"], metrics
    return True, [], metrics


# ── 통합 진입점 ─────────────────────────────────────────────────────


async def prefilter_stock(stock_code: str) -> PrefilterResult:
    """단일 종목 사전 필터.

    F1~F4(가격/이격/모멘텀) + F5(재무리스크) + F6(시총) + F7~F8(수급)을 적용.
    명백 위반(False)이 하나라도 있으면 제외. F5/F7~F8 조회 실패(None)는 통과,
    F1~F4/F6 데이터 부족은 fail-closed 제외.
    """
    closes_result, mcap_result, supply_result, risk_result = await asyncio.gather(
        _fetch_closes(stock_code),
        _fetch_market_cap(stock_code),
        kiwoom_collector.get_supply_demand_signal(stock_code),
        _fetch_risk_report(stock_code),
        return_exceptions=True,
    )

    if isinstance(closes_result, Exception):
        logger.warning("[prefilter] %s 가격 예외: %s", stock_code, closes_result)
        closes: list[float] = []
    else:
        closes = closes_result

    if isinstance(mcap_result, Exception):
        logger.warning("[prefilter] %s 시총 예외: %s", stock_code, mcap_result)
        mcap: Optional[int] = None
    else:
        mcap = mcap_result

    if isinstance(supply_result, Exception):
        logger.warning("[prefilter] %s 수급 예외: %s", stock_code, supply_result)
        supply: Optional[dict[str, Any]] = None
    else:
        supply = supply_result

    if isinstance(risk_result, Exception):
        logger.warning("[prefilter] %s F5 예외: %s", stock_code, risk_result)
        risk_report: Optional[dict[str, Any]] = None
    else:
        risk_report = risk_result

    price_pass, price_reasons, price_metrics = _check_price_filters(closes)
    mcap_pass, mcap_reasons, mcap_metrics = _check_market_cap_filter(mcap)
    supply_pass, supply_reasons, supply_metrics = _check_supply_demand_filter(supply, mcap)
    risk_pass, risk_reasons, risk_metrics = _check_risk_flags_filter(risk_report)

    explicitly_failed = (
        price_pass is False
        or mcap_pass is False
        or supply_pass is False
        or risk_pass is False
    )
    passed = not explicitly_failed

    return PrefilterResult(
        code=stock_code,
        passed=passed,
        reasons=price_reasons + mcap_reasons + supply_reasons + risk_reasons,
        metrics={**price_metrics, **mcap_metrics, **supply_metrics, **risk_metrics},
    )


async def prefilter_stocks(stock_codes: list[str]) -> dict[str, PrefilterResult]:
    """여러 종목 병렬 필터링 (FDR 부하 고려 — 최대 5건 동시)."""
    if not stock_codes:
        return {}

    semaphore = asyncio.Semaphore(PREFILTER_CONCURRENCY)

    async def _bounded(code: str) -> tuple[str, PrefilterResult]:
        async with semaphore:
            return code, await prefilter_stock(code)

    pairs = await asyncio.gather(*[_bounded(c) for c in stock_codes])
    return dict(pairs)
