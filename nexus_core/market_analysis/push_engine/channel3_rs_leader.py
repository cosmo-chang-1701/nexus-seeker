"""推播引擎通道 3：獨立強勢股小倉突擊（RS Leader），僅體制 B、11:30–15:20 ET。

純函式模組：不做 I/O、不讀資料庫、不呼叫 `now()`；時間由呼叫端傳入。
「逼近觀察」（P2 WATCH）可於任何時間由純評估器產生；實際推播延後至輸入轉接層。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime
from typing import Optional

from market_analysis.push_engine.capital_guard import (
    boxx_after_buy_pct,
    check_regime_b_cap,
)
from market_analysis.push_engine.clock import CONFIRMATION_WINDOW_ET, is_within, to_et
from market_analysis.push_engine.common import (
    DataQuality,
    EntryEvaluation,
    EntryStatus,
    MomentumSnapshot,
    evaluate_common_vetoes,
    max_loss_pct_of_nav,
    shares_for_capital_pct,
)
from market_analysis.push_engine.router import RegimeDecision

RS_MAX_ACTIVE: int = 1
RS_MAX_CAPITAL_PCT: float = 10.0
RS_RISK_ATR15_MULT: float = 2.0
RS_RISK_MIN_PCT: float = 2.0
RS_RISK_MAX_PCT: float = 10.0
RS_MAX_LOSS_PCT_NAV: float = 1.0
RS_P2_APPROACH_PCT: float = 2.0
_EPS: float = 1e-9

_P2_NOTE: str = (
    "若 11:30 ET（冬令 00:30／夏令 23:30 UTC+8）後放量突破且新 CallWall 上移、"
    "停損寬度 ≤ 10%，將自動升級為通道 3 P1"
)
_RISK_NOTES: tuple[str, ...] = (
    "單檔上限 10% NAV、最多持有 1 檔",
    "零股不得開 CC／−3x，且不得向下攤平",
)


@dataclass(frozen=True)
class Ch3Inputs:
    """通道 3 評估輸入。"""

    symbol: str
    spot: float
    nav: float
    atr_15m: Optional[float]
    original_call_wall: Optional[float]
    new_call_wall: Optional[float]
    volume_breakout: bool
    momentum: MomentumSnapshot
    max_pain: Optional[float]
    earnings_date: Optional[date]
    quality: DataQuality
    rs_leader_active_ticker: Optional[str]
    # 以下為體制 B 合併檢核輸入；None 表示未知（阻擋），確實沒有時傳 ()
    stage0_pcts: Optional[tuple[float, ...]] = None
    boxx_shares: Optional[float] = None
    boxx_price: Optional[float] = None
    open_stop_loss_pcts: Optional[tuple[Optional[float], ...]] = None


def _result(
    inputs: Ch3Inputs,
    status: EntryStatus,
    reasons: tuple[str, ...],
    *,
    notes: tuple[str, ...] = (),
    priority: Optional[str] = None,
    premium: Optional[float] = None,
) -> EntryEvaluation:
    """組裝非 ENTRY 的結果。"""
    return EntryEvaluation(
        channel="RS_LEADER",
        symbol=inputs.symbol,
        status=status,
        priority=priority,
        stage=None,
        target_shares=0,
        target_capital_pct=None,
        entry_price=None,
        stop_price=None,
        risk_per_share=None,
        reward_per_share=None,
        rr=None,
        max_loss_pct_nav=None,
        max_pain_premium_pct=premium,
        breakout_wall=None,
        new_call_wall=None,
        reasons=reasons,
        notes=notes,
    )


def _valid(value: Optional[float]) -> bool:
    return value is not None and math.isfinite(value) and value > 0


def evaluate_channel3(
    inputs: Ch3Inputs, regime: RegimeDecision, now: datetime
) -> EntryEvaluation:
    """評估通道 3 進場；回傳 ENTRY／WATCH／VETOED／BLOCKED。"""
    if not regime.allow_channel3:
        return _result(
            inputs, "BLOCKED", (f"體制 {regime.regime} 不開放通道 3（僅體制 B）",)
        )
    active = inputs.rs_leader_active_ticker
    if active is not None:
        return _result(
            inputs,
            "BLOCKED",
            (f"已持有 RS Leader {active}（最多 {RS_MAX_ACTIVE} 檔）",),
        )

    spot = inputs.spot
    if not (math.isfinite(spot) and spot > 0):
        return _result(inputs, "VETOED", ("資料否決：現價無效",))

    in_window = is_within(now, CONFIRMATION_WINDOW_ET)
    lock1 = inputs.momentum.all_positive("w", "d3", "d")
    cw = inputs.original_call_wall
    new_cw = inputs.new_call_wall

    if not lock1:
        return _result(inputs, "VETOED", ("鎖 1 未過：W／3D／D 動能未全為正",))
    if not _valid(cw):
        return _result(inputs, "VETOED", ("資料否決：原 CallWall 缺失或無效",))
    assert cw is not None

    broke = inputs.volume_breakout and spot > cw
    if not broke:
        gap_pct = (cw - spot) / cw * 100.0
        if 0.0 < gap_pct <= RS_P2_APPROACH_PCT + _EPS:
            return _result(
                inputs,
                "WATCH",
                (
                    f"逼近觀察：現價低於原 CallWall {gap_pct:.2f}%（≤ {RS_P2_APPROACH_PCT:.1f}%）",
                ),
                notes=(_P2_NOTE,),
                priority="P2",
            )
        return _result(inputs, "VETOED", ("鎖 2 未過：尚未放量突破原 CallWall",))

    if not in_window:
        return _result(inputs, "BLOCKED", ("不在通道 3 進場時窗（11:30–15:20 ET）",))

    if not (_valid(new_cw) and new_cw is not None and new_cw > cw and new_cw > spot):
        return _result(inputs, "VETOED", ("鎖 2 未過：新 CallWall 未上移或未高於現價",))

    veto = evaluate_common_vetoes(
        "RS_LEADER",
        spot=spot,
        max_pain=inputs.max_pain,
        earnings_date=inputs.earnings_date,
        today_et=to_et(now).date(),
        quality=inputs.quality,
    )
    if not veto.passed:
        return _result(
            inputs,
            "VETOED",
            veto.reasons,
            notes=veto.notes,
            premium=veto.max_pain_premium_pct,
        )

    atr = inputs.atr_15m
    if not _valid(atr):
        return _result(
            inputs,
            "VETOED",
            ("資料否決：15 分 ATR 缺失或無效",),
            notes=veto.notes,
            premium=veto.max_pain_premium_pct,
        )
    assert atr is not None
    risk = max(RS_RISK_ATR15_MULT * atr, RS_RISK_MIN_PCT / 100.0 * spot)
    if risk > RS_RISK_MAX_PCT / 100.0 * spot + _EPS:
        return _result(
            inputs,
            "VETOED",
            (f"停損寬度 {risk / spot * 100.0:.2f}% 超過上限 {RS_RISK_MAX_PCT:.1f}%",),
            notes=veto.notes,
            premium=veto.max_pain_premium_pct,
        )

    cap_shares = shares_for_capital_pct(inputs.nav, RS_MAX_CAPITAL_PCT, spot)
    loss_shares = (
        int(math.floor(inputs.nav * RS_MAX_LOSS_PCT_NAV / 100.0 / risk))
        if math.isfinite(inputs.nav) and inputs.nav > 0
        else 0
    )
    shares = min(cap_shares, loss_shares)
    if shares <= 0:
        return _result(
            inputs,
            "VETOED",
            ("可買股數為 0（NAV 不足以滿足 10% 資金與 1% 風險上限）",),
            notes=veto.notes,
            premium=veto.max_pain_premium_pct,
        )

    stop = spot - risk
    candidate_pct = shares * spot / inputs.nav * 100.0
    max_loss = max_loss_pct_of_nav(shares, spot, stop, inputs.nav)
    cap = check_regime_b_cap(
        inputs.stage0_pcts,
        0.0,  # 已持有 RS Leader 者於前段即阻擋
        candidate_pct,
        boxx_after_pct=boxx_after_buy_pct(
            inputs.boxx_shares, inputs.boxx_price, shares * spot, inputs.nav
        ),
        existing_stop_loss_pcts=inputs.open_stop_loss_pcts,
        candidate_stop_loss_pct=max_loss,
    )
    if not cap.allowed:
        return _result(
            inputs,
            "BLOCKED",
            cap.reasons,
            notes=veto.notes,
            premium=veto.max_pain_premium_pct,
        )
    return EntryEvaluation(
        channel="RS_LEADER",
        symbol=inputs.symbol,
        status="ENTRY",
        priority="P1",
        stage=None,
        target_shares=shares,
        target_capital_pct=candidate_pct,
        entry_price=spot,
        stop_price=stop,
        risk_per_share=risk,
        reward_per_share=None,
        rr=None,
        max_loss_pct_nav=max_loss,
        max_pain_premium_pct=veto.max_pain_premium_pct,
        breakout_wall=cw,
        new_call_wall=new_cw,
        reasons=("通道 3 三道鎖皆過：放量突破原 CallWall 且新 CallWall 上移",),
        notes=_RISK_NOTES + veto.notes,
        risk_basis=f"max({RS_RISK_ATR15_MULT:.1f}×ATR15, {RS_RISK_MIN_PCT:.1f}%×現價)",
    )
