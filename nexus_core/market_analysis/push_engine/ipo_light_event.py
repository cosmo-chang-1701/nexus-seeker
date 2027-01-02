"""新股輕倉事件例外（IPO / New-Listing Light-Position Event Exception）純函式評估器。

專為上市未滿 60 個交易日的大型／超大型新股（市值 ≥ $10B、非 ETF）提供受嚴格上限保護的
事件例外評估路徑，避免標準 W／3D／D 動能閘門將新股無條件阻擋。

本模組為純函式葉模組：零 I/O、零資料庫、零 `now()`、零通知；日期與市場資料一律由呼叫端傳入。
所有缺值、非有限數值、非正值與超限情境一律 fail-closed。
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Literal, Optional, TypeGuard

from market_analysis.hy_oas_throttle import TIER_SYSTEMIC, HyOasTier
from market_analysis.mdd_guard import MDD_STATES, STATE_RED
from market_analysis.push_engine.clock import CONFIRMATION_WINDOW_ET, is_within
from market_analysis.push_engine.common import (
    EARNINGS_LOCK_DAYS,
    GEX_MAX_AGE_MINUTES,
    DataQuality,
    EntryEvaluation,
    EntryStatus,
    MomentumSnapshot,
    max_loss_pct_of_nav,
    risk_reward_ratio,
)
from market_analysis.push_engine.entry_geometry import effective_ceiling, room_pct
from market_analysis.push_engine.position_tiers import SLOT_EXCLUDED_SYMBOLS
from market_analysis.push_engine.router import RegimeDecision
from market_analysis.push_engine.sto_cap import StoCapRecord

# 上市交易日上限：須符合 1 <= listing_trading_days < 60
IPO_MAX_LISTING_TRADING_DAYS: int = 60
# 市值門檻（單位：百萬美元；Finnhub company_profile2.marketCapitalization 為百萬美元，10,000 = $10B）
IPO_MIN_MARKET_CAP_MILLIONS_USD: float = 10_000.0
# 單筆名目金額上限（% NAV）
IPO_MAX_NOMINAL_PCT_NAV: float = 1.5
# 單筆最大停損虧損上限（% NAV）
IPO_MAX_RISK_PCT_NAV: float = 0.15
# 上檔有效壓力牆最小空間（%）
IPO_MIN_CALL_WALL_ROOM_PCT: float = 2.0
# 15 分鐘已收盤 K 棒同時段相對成交量（RVOL）下限
IPO_MIN_RVOL_15M: float = 1.5
# 盤中 15 分鐘 ATR 停損倍數與寬度上下限（%）
IPO_STOP_ATR15_MULT: float = 2.5
IPO_STOP_MIN_PCT: float = 2.0
IPO_STOP_MAX_PCT: float = 8.0

_EPS: float = 1e-9
_CENT_EPS: float = 1e-7
_FLOOR_EPS: float = 1e-7
_PROBE_WALL_MULT: float = 1000.0
_ROOM_WALL_MISSING: str = "DTE≥5 CallWall 缺值（fail-closed）"

IpoStopBasis = Literal["ATR15", "MIN_PCT"]

_BOTTLENECK_LABELS: dict[str, str] = {
    "nominal": f"名目上限 {IPO_MAX_NOMINAL_PCT_NAV:.1f}% NAV",
    "risk": f"風險上限 {IPO_MAX_RISK_PCT_NAV:.2f}% NAV",
    "correlation": "主題／板塊剩餘額度",
}


@dataclass(frozen=True)
class IpoLightInputs:
    """新股輕倉事件例外評估輸入；缺值一律以 None 表示（fail-closed）。"""

    symbol: str
    spot: Optional[float]
    atr_15m: Optional[float]
    session_vwap: Optional[float]
    rvol_15m: Optional[float]
    momentum: MomentumSnapshot
    listing_trading_days: Optional[int]
    market_cap_millions_usd: Optional[float]
    is_etf: bool
    room_call_wall: Optional[float]
    trade_date: date
    earnings_date: Optional[date]
    quality: DataQuality
    nav: Optional[float]
    mdd_level: Optional[str]
    hy_oas_available: bool = False
    hy_oas_tier: Optional[HyOasTier] = None
    sto_cap_records: tuple[StoCapRecord, ...] = ()
    correlation_remaining_usd: Optional[float] = None
    room_wall_gap: str = ""


@dataclass(frozen=True)
class IpoLightStop:
    """新股盤中 15m ATR 停損幾何結果。"""

    spot: float
    stop_price: float
    risk_per_share: float
    width_pct: float
    basis: IpoStopBasis


@dataclass(frozen=True)
class IpoLightSizingResult:
    """新股雙重上限股數試算結果；不可下單時 shares 為 0 且 reason 非空。"""

    shares: int
    notional: float
    risk: float
    nominal_pct_nav: Optional[float]
    risk_pct_nav: Optional[float]
    bottleneck: Optional[str]
    reason: Optional[str]


def _finite(value: object) -> TypeGuard[float]:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _positive(value: object) -> TypeGuard[float]:
    return _finite(value) and value > 0


def count_listing_trading_days(
    ipo_date: Optional[date],
    trade_date: date,
    is_trading_day: Callable[[date], bool],
) -> Optional[int]:
    """計算區間 [ipo_date, trade_date] 內的 NYSE 交易日數，達上限即提早中止。

    從 `trade_date` 往回掃描至 `ipo_date`，避免數十年前的老股票落出交易日曆範圍；
    一旦計數達到 `IPO_MAX_LISTING_TRADING_DAYS` 即短路回傳上限值。
    `ipo_date` 為 None 或晚於 `trade_date` 時回傳 None。
    """
    if ipo_date is None or ipo_date > trade_date:
        return None
    count = 0
    cursor = trade_date
    while cursor >= ipo_date:
        if is_trading_day(cursor):
            count += 1
            if count >= IPO_MAX_LISTING_TRADING_DAYS:
                return IPO_MAX_LISTING_TRADING_DAYS
        cursor -= timedelta(days=1)
    return count


def compute_ipo_stop(
    spot: Optional[float],
    atr_15m: Optional[float],
) -> Optional[IpoLightStop]:
    """計算新股盤中 15m ATR 硬停損價（無條件進位到分）。

    停損距離 = max(2.5 × ATR15, 現價 × 2.0%)；若寬度 > 8.0%、或任一輸入無效、
    或進位後停損無法滿足 0 < stop < spot，一律回傳 None（fail-closed）。
    """
    if not (_positive(spot) and _positive(atr_15m)):
        return None
    atr_dist = IPO_STOP_ATR15_MULT * atr_15m
    min_dist = spot * IPO_STOP_MIN_PCT / 100.0
    raw_dist = max(atr_dist, min_dist)
    raw_width_pct = raw_dist / spot * 100.0
    if raw_width_pct > IPO_STOP_MAX_PCT + _EPS:
        return None
    raw_stop = spot - raw_dist
    stop_price = math.ceil(raw_stop * 100.0 - _CENT_EPS) / 100.0
    if not 0 < stop_price < spot:
        return None
    risk_per_share = spot - stop_price
    width_pct = risk_per_share / spot * 100.0
    if width_pct > IPO_STOP_MAX_PCT + _EPS:
        return None
    basis: IpoStopBasis = "ATR15" if atr_dist >= min_dist else "MIN_PCT"
    return IpoLightStop(
        spot=spot,
        stop_price=stop_price,
        risk_per_share=risk_per_share,
        width_pct=width_pct,
        basis=basis,
    )


def _unsized(reason: str) -> IpoLightSizingResult:
    return IpoLightSizingResult(
        shares=0,
        notional=0.0,
        risk=0.0,
        nominal_pct_nav=None,
        risk_pct_nav=None,
        bottleneck=None,
        reason=reason,
    )


def size_ipo_light_order(
    nav: Optional[float],
    entry_price: Optional[float],
    stop_price: Optional[float],
    *,
    max_nominal_pct_nav: float = IPO_MAX_NOMINAL_PCT_NAV,
    max_risk_pct_nav: float = IPO_MAX_RISK_PCT_NAV,
    correlation_remaining_usd: Optional[float] = None,
) -> IpoLightSizingResult:
    """以名目上限、風險上限與主題／板塊剩餘額度計算新股輕倉股數（無條件捨去）。

    任一必填輸入缺值、非有限、非正、stop >= entry，或換算股數 < 1，皆 fail-closed 回傳 0 股。
    """
    if not (
        _positive(nav)
        and _positive(entry_price)
        and _positive(stop_price)
        and _positive(max_nominal_pct_nav)
        and _positive(max_risk_pct_nav)
    ):
        return _unsized("新股倉位輸入缺失或無效（fail-closed）")
    if stop_price >= entry_price:
        return _unsized("新股停損價須低於進場價（fail-closed）")

    risk_per_share = entry_price - stop_price
    raw_candidates: list[tuple[str, float]] = [
        ("nominal", nav * max_nominal_pct_nav / 100.0 / entry_price),
        ("risk", nav * max_risk_pct_nav / 100.0 / risk_per_share),
    ]
    if correlation_remaining_usd is not None:
        if not _positive(correlation_remaining_usd):
            return _unsized("主題／板塊剩餘額度不足或無效（fail-closed）")
        raw_candidates.append(("correlation", correlation_remaining_usd / entry_price))

    floored: list[tuple[str, int]] = []
    for key, raw_value in raw_candidates:
        if not math.isfinite(raw_value):
            return _unsized("新股股數計算異常（非有限值，fail-closed）")
        floored.append((key, max(0, math.floor(raw_value + _FLOOR_EPS))))

    bottleneck_key, shares = min(floored, key=lambda item: item[1])
    bottleneck_label = _BOTTLENECK_LABELS.get(bottleneck_key, bottleneck_key)
    # 若 _FLOOR_EPS 容差讓捨去結果剛好踩過 _EPS 上限，逐股下修以保留合法最大股數
    while shares > 0:
        notional = shares * entry_price
        risk = shares * risk_per_share
        nominal_pct = notional / nav * 100.0
        risk_pct = risk / nav * 100.0
        if (
            nominal_pct <= max_nominal_pct_nav + _EPS
            and risk_pct <= max_risk_pct_nav + _EPS
        ):
            break
        shares -= 1
    if shares < 1:
        return _unsized(f"新股可買股數不足 1 股（受限於{bottleneck_label}）")

    notional = shares * entry_price
    risk = shares * risk_per_share
    nominal_pct = notional / nav * 100.0
    risk_pct = risk / nav * 100.0

    return IpoLightSizingResult(
        shares=shares,
        notional=notional,
        risk=risk,
        nominal_pct_nav=nominal_pct,
        risk_pct_nav=risk_pct,
        bottleneck=bottleneck_key,
        reason=None,
    )


def _result(
    inputs: IpoLightInputs,
    status: EntryStatus,
    reasons: list[str],
    notes: list[str],
    *,
    shares: int = 0,
    capital_pct: Optional[float] = None,
    stop_price: Optional[float] = None,
    risk_per_share: Optional[float] = None,
    reward_per_share: Optional[float] = None,
    rr: Optional[float] = None,
    loss_pct_nav: Optional[float] = None,
    ceiling: Optional[float] = None,
    risk_basis: Optional[str] = None,
    sizing_note: Optional[str] = None,
) -> EntryEvaluation:
    is_entry = status == "ENTRY"
    return EntryEvaluation(
        channel="CH1",
        symbol=inputs.symbol,
        status=status,
        priority="P1" if is_entry else None,
        stage=1 if is_entry else None,
        target_shares=shares if is_entry else 0,
        target_capital_pct=capital_pct if is_entry else None,
        entry_price=inputs.spot if is_entry else None,
        stop_price=stop_price if is_entry else None,
        risk_per_share=risk_per_share if is_entry else None,
        reward_per_share=reward_per_share if is_entry else None,
        rr=rr if is_entry else None,
        max_loss_pct_nav=loss_pct_nav if is_entry else None,
        max_pain_premium_pct=None,
        breakout_wall=None,
        new_call_wall=ceiling,
        reasons=tuple(reasons),
        notes=tuple(notes),
        risk_basis=risk_basis if is_entry else None,
        entry_kind="IPO_LIGHT_EVENT" if is_entry else None,
        session_vwap=inputs.session_vwap,
        sizing_note=sizing_note if is_entry else None,
    )


def _evaluate(
    inputs: IpoLightInputs,
    regime: RegimeDecision,
    now: datetime,
) -> tuple[EntryEvaluation, bool]:
    """回傳（評估結果, 非牆位條件是否全數通過因而需要載入 DTE≥5 CallWall）。"""
    if regime.regime != "A" or not regime.allow_channel1:
        return (
            _result(
                inputs,
                "BLOCKED",
                [f"新股輕倉事件例外僅限體制 A 且允許 Tier 1（目前 {regime.regime}）"],
                [],
            ),
            False,
        )
    if not is_within(now, CONFIRMATION_WINDOW_ET):
        return (
            _result(
                inputs,
                "BLOCKED",
                ["不在確認期進場時窗（11:30–15:20 ET）"],
                [],
            ),
            False,
        )

    non_wall_reasons: list[str] = []
    notes: list[str] = []

    if inputs.mdd_level not in MDD_STATES:
        non_wall_reasons.append("MDD 等級未知（fail-closed）")
    elif inputs.mdd_level == STATE_RED:
        non_wall_reasons.append("MDD 紅燈鎖定期間禁止新股輕倉進場")

    if not inputs.hy_oas_available or inputs.hy_oas_tier is None:
        non_wall_reasons.append("HY OAS 信用利差資料不可用（fail-closed）")
    elif inputs.hy_oas_tier == TIER_SYSTEMIC:
        non_wall_reasons.append("HY OAS 系統性壓力期間禁止新股輕倉進場")

    if inputs.earnings_date is not None:
        days = (inputs.earnings_date - inputs.trade_date).days
        if 0 <= days <= EARNINGS_LOCK_DAYS:
            non_wall_reasons.append(
                f"財報隔離：距財報 {days} 天（≤ {EARNINGS_LOCK_DAYS} 天 ≈ 48 小時內）"
            )
    else:
        notes.append("財報日未知，放行（請自行確認）")

    quality = inputs.quality
    if quality.using_cached_data:
        non_wall_reasons.append("資料否決：使用快取資料，非即時快照")
    if (
        quality.gex_age_minutes is None
        or not _finite(quality.gex_age_minutes)
        or quality.gex_age_minutes < 0
    ):
        non_wall_reasons.append("資料否決：GEX 資料年齡未知或無效")
    elif quality.gex_age_minutes > GEX_MAX_AGE_MINUTES:
        non_wall_reasons.append(
            f"資料否決：GEX 資料已過期 {quality.gex_age_minutes:.1f} 分鐘"
            f"（上限 {GEX_MAX_AGE_MINUTES:.0f} 分鐘）"
        )
    if not quality.micro_15m_available:
        non_wall_reasons.append("資料否決：15 分 K 微觀資料不可用")

    normalized_symbol = inputs.symbol.strip().upper()
    if inputs.is_etf or normalized_symbol in SLOT_EXCLUDED_SYMBOLS:
        non_wall_reasons.append("資格否決：ETF 或排除標的不可適用新股輕倉例外")

    age = inputs.listing_trading_days
    if (
        age is None
        or isinstance(age, bool)
        or not (1 <= age < IPO_MAX_LISTING_TRADING_DAYS)
    ):
        non_wall_reasons.append(
            f"資格否決：上市交易日數須為 1–{IPO_MAX_LISTING_TRADING_DAYS - 1} 日（實際 {age!r}）"
        )

    cap = inputs.market_cap_millions_usd
    if not _finite(cap) or cap < IPO_MIN_MARKET_CAP_MILLIONS_USD - _EPS:
        non_wall_reasons.append(
            f"資格否決：市值須 ≥ ${IPO_MIN_MARKET_CAP_MILLIONS_USD:,.0f}M（實際 {cap!r}）"
        )

    # 明確忽略 W／3D／D，僅要求 65m 動能大於 0
    m65 = inputs.momentum.m65
    if not _positive(m65):
        non_wall_reasons.append("進場條件 1 未過：65m 擠壓動能須 > 0")

    spot = inputs.spot
    vwap = inputs.session_vwap
    if not _positive(spot):
        non_wall_reasons.append("資料否決：現價缺失或無效")
    elif not _positive(vwap):
        non_wall_reasons.append("進場條件 2 未過：Session VWAP 缺失或無效")
    elif spot < vwap - _EPS:
        non_wall_reasons.append(
            f"進場條件 2 未過：現價 ${spot:.2f} 低於 Session VWAP ${vwap:.2f}"
        )

    rvol = inputs.rvol_15m
    if not _finite(rvol) or rvol < IPO_MIN_RVOL_15M - _EPS:
        non_wall_reasons.append(
            f"進場條件 4 未過：15m 同時段 RVOL 須 ≥ {IPO_MIN_RVOL_15M:.1f}x（實際 {rvol!r}）"
        )

    stop: Optional[IpoLightStop] = None
    sizing: Optional[IpoLightSizingResult] = None
    if _positive(spot):
        stop = compute_ipo_stop(spot, inputs.atr_15m)
        if stop is None:
            non_wall_reasons.append(
                f"停損幾何否決：ATR15 停損無法計算或寬度超過 {IPO_STOP_MAX_PCT:.1f}%"
            )
        else:
            sizing = size_ipo_light_order(
                inputs.nav,
                spot,
                stop.stop_price,
                correlation_remaining_usd=inputs.correlation_remaining_usd,
            )
            if sizing.shares < 1:
                non_wall_reasons.append(sizing.reason or "新股可買股數不足 1 股")

    wall_reasons: list[str] = []
    ceiling: Optional[float] = None
    if _positive(spot):
        ceiling = effective_ceiling(
            inputs.room_call_wall,
            inputs.sto_cap_records,
            spot,
            as_of=inputs.trade_date,
        )
        if ceiling is None:
            wall_reasons.append(inputs.room_wall_gap or _ROOM_WALL_MISSING)
        else:
            wall_room = room_pct(spot, ceiling)
            if wall_room is None or wall_room < IPO_MIN_CALL_WALL_ROOM_PCT - _EPS:
                room_text = "缺值" if wall_room is None else f"{wall_room:.2f}%"
                wall_reasons.append(
                    f"進場條件 3 未過：上檔壓力牆空間 {room_text} < {IPO_MIN_CALL_WALL_ROOM_PCT:.1f}%"
                )

    all_reasons = non_wall_reasons + wall_reasons
    needs_wall = not non_wall_reasons
    if (
        all_reasons
        or stop is None
        or sizing is None
        or not _positive(spot)
        or ceiling is None
    ):
        return _result(
            inputs, "VETOED", all_reasons, notes, ceiling=ceiling
        ), needs_wall

    reward = ceiling - spot
    risk = spot - stop.stop_price
    rr = risk_reward_ratio(reward, risk)
    loss_pct = (
        max_loss_pct_of_nav(sizing.shares, spot, stop.stop_price, inputs.nav)
        if _positive(inputs.nav)
        else None
    )
    risk_basis = (
        f"新股盤中停損 max({IPO_STOP_ATR15_MULT:.1f}×ATR15, 現價×{IPO_STOP_MIN_PCT:.1f}%)"
        f"，寬度 {stop.width_pct:.2f}%（上限 {IPO_STOP_MAX_PCT:.1f}%）"
    )
    bottleneck_label = (
        _BOTTLENECK_LABELS.get(sizing.bottleneck, sizing.bottleneck)
        if sizing.bottleneck is not None
        else "未知上限"
    )
    sizing_note = (
        f"受限於{bottleneck_label}｜名目 {sizing.nominal_pct_nav:.2f}% NAV"
        f"（上限 {IPO_MAX_NOMINAL_PCT_NAV:.1f}%）"
        if sizing.nominal_pct_nav is not None
        else f"受限於{bottleneck_label}"
    )
    notes.append("新股豁免 Max Pain 與 W／3D／D 門檻（輕倉事件例外）")
    return (
        _result(
            inputs,
            "ENTRY",
            [
                f"新股輕倉事件例外成立（上市 {age} 交易日、市值 ${cap:,.0f}M、65m > 0、"
                f"站穩 VWAP、RVOL {rvol:.2f}x、上檔空間 ≥ {IPO_MIN_CALL_WALL_ROOM_PCT:.1f}%）"
            ],
            notes,
            shares=sizing.shares,
            capital_pct=sizing.nominal_pct_nav,
            stop_price=stop.stop_price,
            risk_per_share=risk,
            reward_per_share=reward,
            rr=rr,
            loss_pct_nav=loss_pct,
            ceiling=ceiling,
            risk_basis=risk_basis,
            sizing_note=sizing_note,
        ),
        True,
    )


def ipo_needs_room_wall(
    inputs: IpoLightInputs,
    regime: RegimeDecision,
    now: datetime,
) -> bool:
    """牆位以外的新股條件是否全數通過（僅此時才載入 DTE≥5 CallWall）。

    以極遠 CallWall 試算；若確認 STO 硬封頂或其他非牆位條件已擋下，
    回傳 False，避免不必要的期權鏈查詢。
    """
    if not _positive(inputs.spot):
        return False
    probe = replace(
        inputs,
        room_call_wall=inputs.spot * _PROBE_WALL_MULT,
        room_wall_gap="",
    )
    evaluation, non_wall_ok = _evaluate(probe, regime, now)
    return non_wall_ok and evaluation.status == "ENTRY"


def evaluate_ipo_light_event(
    inputs: IpoLightInputs,
    regime: RegimeDecision,
    now: datetime,
) -> EntryEvaluation:
    """評估新股輕倉事件例外進場條件，回傳 BLOCKED／VETOED／ENTRY。"""
    return _evaluate(inputs, regime, now)[0]
