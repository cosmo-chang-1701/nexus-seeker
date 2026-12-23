"""推播引擎通道 3：獨立強勢股小倉突擊（RS Leader），僅體制 B、11:30–15:20 ET。

純函式模組：不做 I/O、不讀資料庫、不呼叫 `now()`；時間由呼叫端傳入。
「逼近觀察」（P2 WATCH）可於任何時間由純評估器產生；實際推播延後至輸入轉接層。
資金、停損寬度與虧損上限取自 `profile`（省略時為基準組）。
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
from market_analysis.push_engine.sto_cap import (
    StoCapRecord,
    effective_confirmed_sto_cap,
)
from market_analysis.regime_profile import (
    REGIME_PROFILE_CONSERVATIVE,
    RegimeRiskProfile,
)

RS_MAX_ACTIVE: int = 1
RS_MAX_CAPITAL_PCT: float = 10.0
RS_RISK_ATR15_MULT: float = 2.0
RS_RISK_MIN_PCT: float = 2.0
RS_RISK_MAX_PCT: float = 10.0
RS_MAX_LOSS_PCT_NAV: float = 1.0
RS_P2_APPROACH_PCT: float = 2.0
RS_MIN_STO_CAP_ROOM_PCT: float = 2.0
_EPS: float = 1e-9
_INFO_STO_LABELS: dict[str, tuple[int, str]] = {
    "PENDING_NEXT_DAY_OI": (0, "STO 待次日 OI 驗證"),
    "PROVISIONAL_CAP_WARNING": (1, "STO 暫定封頂警示"),
    "INTRAWEEK_PRESSURE": (2, "STO 週內壓力參考"),
    "WEEKLY_PIN_NOISE": (3, "STO 短週期釘住雜訊"),
}


def _p2_note(profile: RegimeRiskProfile) -> str:
    return (
        "若 11:30 ET（冬令 00:30／夏令 23:30 UTC+8）後放量突破且新 CallWall 上移、"
        f"停損寬度 ≤ {profile.rs_risk_max_pct:g}%，將自動升級為通道 3 P1"
    )


def _risk_notes(profile: RegimeRiskProfile) -> tuple[str, ...]:
    return (
        f"單檔上限 {profile.rs_max_capital_pct:g}% NAV、最多持有 {RS_MAX_ACTIVE} 檔",
        "零股不得開 CC／−3x，且不得向下攤平",
    )


_P2_NOTE: str = _p2_note(REGIME_PROFILE_CONSERVATIVE)
_RISK_NOTES: tuple[str, ...] = _risk_notes(REGIME_PROFILE_CONSERVATIVE)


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
    sto_cap_price: Optional[float] = None
    sto_cap_records: tuple[StoCapRecord, ...] = ()
    stock_gamma_flip: Optional[float] = None
    session_vwap: Optional[float] = None
    has_heavy_put_bto: bool = False


def _resolve_sto_cap(
    records: tuple[StoCapRecord, ...],
    sto_cap_price: Optional[float],
    spot: float,
) -> tuple[Optional[float], Optional[str], Optional[float], list[str]]:
    """解析 STO 封頂紀錄；僅 CONFIRMED_HARD_CAP 與顯式硬上限可約束上限，其餘僅作備註。"""
    confirmed = effective_confirmed_sto_cap(records, spot)
    hard_candidates: list[float] = []
    if (
        sto_cap_price is not None
        and not isinstance(sto_cap_price, bool)
        and math.isfinite(sto_cap_price)
        and sto_cap_price > 0
    ):
        hard_candidates.append(sto_cap_price)
    if confirmed is not None:
        hard_candidates.append(confirmed.strike)
    hard_cap: Optional[float] = min(hard_candidates) if hard_candidates else None

    sto_notes: list[str] = []
    if confirmed is not None:
        sto_notes.append(
            f"確認 STO 硬封頂 ${confirmed.strike:.2f}（{confirmed.expiry}）納入上限評估"
        )

    spot_ok = math.isfinite(spot) and spot > 0
    info_records = [
        r
        for r in records
        if r.status in _INFO_STO_LABELS
        and (not spot_ok or (math.isfinite(r.strike) and r.strike > spot))
    ]
    for rec in info_records:
        _, label = _INFO_STO_LABELS[rec.status]
        sto_notes.append(
            f"{label}（${rec.strike:.2f}／{rec.expiry}）：未升級為確認硬封頂，不阻擋進場"
        )

    sto_cap_status: Optional[str] = None
    sto_cap_strike: Optional[float] = None
    if hard_cap is not None:
        sto_cap_status = "CONFIRMED_HARD_CAP"
        sto_cap_strike = hard_cap
    elif info_records:
        rep = min(
            info_records,
            key=lambda r: (
                _INFO_STO_LABELS[r.status][0],
                0 if math.isfinite(r.strike) and r.strike > spot else 1,
                r.strike if math.isfinite(r.strike) else math.inf,
                r.expiry,
            ),
        )
        sto_cap_status = rep.status
        sto_cap_strike = rep.strike if math.isfinite(rep.strike) else None

    return hard_cap, sto_cap_status, sto_cap_strike, sto_notes


def _result(
    inputs: Ch3Inputs,
    status: EntryStatus,
    reasons: tuple[str, ...],
    *,
    notes: tuple[str, ...] = (),
    priority: Optional[str] = None,
    premium: Optional[float] = None,
    sto_cap_status: Optional[str] = None,
    sto_cap_strike: Optional[float] = None,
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
        sto_cap_status=sto_cap_status,
        sto_cap_strike=sto_cap_strike,
    )


def _valid(value: Optional[float]) -> bool:
    return (
        value is not None
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > 0
    )


def evaluate_channel3(
    inputs: Ch3Inputs,
    regime: RegimeDecision,
    now: datetime,
    *,
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
) -> EntryEvaluation:
    """評估通道 3 進場；回傳 ENTRY／WATCH／VETOED／BLOCKED。

    擴張組 15% 資金 × 7.5% 最寬停損 = 1.125% > 1.1% NAV，故停損寬度 > 7.33% 時
    虧損上限綁定（股數由虧損上限決定），其下由資金上限綁定。
    """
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

    hard_sto_cap, sto_cap_status, sto_cap_strike, sto_notes = _resolve_sto_cap(
        inputs.sto_cap_records, inputs.sto_cap_price, spot
    )
    sto_notes_t = tuple(sto_notes)

    in_window = is_within(now, CONFIRMATION_WINDOW_ET)
    # 鎖 1 嚴格依數值 > 0 判定，不受日線擠壓「⚪ 解除」／「Release」影響
    lock1 = inputs.momentum.all_positive("w", "d3", "d")
    cw = inputs.original_call_wall
    new_cw = inputs.new_call_wall

    if not lock1:
        return _result(
            inputs,
            "VETOED",
            ("鎖 1 未過：W／3D／D 動能未全為正",),
            notes=sto_notes_t,
            sto_cap_status=sto_cap_status,
            sto_cap_strike=sto_cap_strike,
        )
    if not _valid(cw):
        return _result(
            inputs,
            "VETOED",
            ("資料否決：原 CallWall 缺失或無效",),
            notes=sto_notes_t,
            sto_cap_status=sto_cap_status,
            sto_cap_strike=sto_cap_strike,
        )
    assert cw is not None

    broke = inputs.volume_breakout and spot > cw
    if not broke:
        gap_pct = (cw - spot) / cw * 100.0
        if 0.0 < gap_pct <= RS_P2_APPROACH_PCT + _EPS:
            # 逼近觀察同樣須先通過共通否決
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
                    notes=veto.notes + sto_notes_t,
                    premium=veto.max_pain_premium_pct,
                    sto_cap_status=sto_cap_status,
                    sto_cap_strike=sto_cap_strike,
                )
            return _result(
                inputs,
                "WATCH",
                (
                    f"逼近觀察：現價低於原 CallWall {gap_pct:.2f}%（≤ {RS_P2_APPROACH_PCT:.1f}%）",
                ),
                notes=(_p2_note(profile),) + veto.notes + sto_notes_t,
                priority="P2",
                sto_cap_status=sto_cap_status,
                sto_cap_strike=sto_cap_strike,
            )
        return _result(
            inputs,
            "VETOED",
            ("鎖 2 未過：尚未放量突破原 CallWall",),
            notes=sto_notes_t,
            sto_cap_status=sto_cap_status,
            sto_cap_strike=sto_cap_strike,
        )

    if not in_window:
        return _result(
            inputs,
            "BLOCKED",
            ("不在通道 3 進場時窗（11:30–15:20 ET）",),
            notes=sto_notes_t,
            sto_cap_status=sto_cap_status,
            sto_cap_strike=sto_cap_strike,
        )

    if not (_valid(new_cw) and new_cw is not None and new_cw > cw and new_cw > spot):
        return _result(
            inputs,
            "VETOED",
            ("鎖 2 未過：新 CallWall 未上移或未高於現價",),
            notes=sto_notes_t,
            sto_cap_status=sto_cap_status,
            sto_cap_strike=sto_cap_strike,
        )

    if hard_sto_cap is not None:
        if hard_sto_cap <= spot:
            return _result(
                inputs,
                "VETOED",
                (f"確認 STO 硬封頂 ${hard_sto_cap:.2f} ≤ 現價，無上行空間",),
                notes=sto_notes_t,
                sto_cap_status=sto_cap_status,
                sto_cap_strike=sto_cap_strike,
            )
        effective_upper_cap = min(new_cw, hard_sto_cap)
        sto_room_pct = (hard_sto_cap - spot) / spot * 100.0
        if sto_room_pct < RS_MIN_STO_CAP_ROOM_PCT - _EPS:
            return _result(
                inputs,
                "VETOED",
                (
                    f"確認 STO 硬封頂 ${hard_sto_cap:.2f} 上行空間 {sto_room_pct:.2f}% "
                    f"< {RS_MIN_STO_CAP_ROOM_PCT:.1f}%",
                ),
                notes=sto_notes_t,
                sto_cap_status=sto_cap_status,
                sto_cap_strike=sto_cap_strike,
            )
        if effective_upper_cap < new_cw:
            sto_notes_t = sto_notes_t + (
                f"有效上限受確認 STO 硬封頂 ${hard_sto_cap:.2f} 約束"
                f"（空間 {sto_room_pct:.2f}%，低於新 CallWall ${new_cw:.2f}）",
            )

    veto = evaluate_common_vetoes(
        "RS_LEADER",
        spot=spot,
        max_pain=inputs.max_pain,
        earnings_date=inputs.earnings_date,
        today_et=to_et(now).date(),
        quality=inputs.quality,
    )
    all_notes = veto.notes + sto_notes_t
    if not veto.passed:
        return _result(
            inputs,
            "VETOED",
            veto.reasons,
            notes=all_notes,
            premium=veto.max_pain_premium_pct,
            sto_cap_status=sto_cap_status,
            sto_cap_strike=sto_cap_strike,
        )

    if inputs.stock_gamma_flip is not None and (
        not _valid(inputs.stock_gamma_flip) or spot <= inputs.stock_gamma_flip
    ):
        return _result(
            inputs,
            "VETOED",
            ("現價未站上個股 Gamma Flip（或 Flip 無效）",),
            notes=all_notes,
            premium=veto.max_pain_premium_pct,
            sto_cap_status=sto_cap_status,
            sto_cap_strike=sto_cap_strike,
        )
    if (
        inputs.session_vwap is None
        or not _valid(inputs.session_vwap)
        or spot < inputs.session_vwap - _EPS
    ):
        return _result(
            inputs,
            "VETOED",
            ("現價低於當日 VWAP（或 VWAP 缺失／無效）",),
            notes=all_notes,
            premium=veto.max_pain_premium_pct,
            sto_cap_status=sto_cap_status,
            sto_cap_strike=sto_cap_strike,
        )
    if inputs.momentum.m15 is not None and (
        isinstance(inputs.momentum.m15, bool)
        or not math.isfinite(inputs.momentum.m15)
        or inputs.momentum.m15 <= 0
    ):
        return _result(
            inputs,
            "VETOED",
            ("15 分鐘動能（15m）須 > 0",),
            notes=all_notes,
            premium=veto.max_pain_premium_pct,
            sto_cap_status=sto_cap_status,
            sto_cap_strike=sto_cap_strike,
        )
    if inputs.has_heavy_put_bto is True:
        return _result(
            inputs,
            "VETOED",
            ("偵測到重倉 Put BTO 空方流，禁止右側進場",),
            notes=all_notes,
            premium=veto.max_pain_premium_pct,
            sto_cap_status=sto_cap_status,
            sto_cap_strike=sto_cap_strike,
        )

    atr = inputs.atr_15m
    if not _valid(atr):
        return _result(
            inputs,
            "VETOED",
            ("資料否決：15 分 ATR 缺失或無效",),
            notes=all_notes,
            premium=veto.max_pain_premium_pct,
            sto_cap_status=sto_cap_status,
            sto_cap_strike=sto_cap_strike,
        )
    assert atr is not None
    risk = max(RS_RISK_ATR15_MULT * atr, RS_RISK_MIN_PCT / 100.0 * spot)
    if risk > profile.rs_risk_max_pct / 100.0 * spot + _EPS:
        return _result(
            inputs,
            "VETOED",
            (
                f"停損寬度 {risk / spot * 100.0:.2f}% 超過上限 "
                f"{profile.rs_risk_max_pct:.1f}%",
            ),
            notes=all_notes,
            premium=veto.max_pain_premium_pct,
            sto_cap_status=sto_cap_status,
            sto_cap_strike=sto_cap_strike,
        )

    cap_shares = shares_for_capital_pct(inputs.nav, profile.rs_max_capital_pct, spot)
    loss_shares = (
        int(math.floor(inputs.nav * profile.rs_max_loss_pct_nav / 100.0 / risk))
        if math.isfinite(inputs.nav) and inputs.nav > 0
        else 0
    )
    shares = min(cap_shares, loss_shares)
    if shares <= 0:
        return _result(
            inputs,
            "VETOED",
            (
                f"可買股數為 0（NAV 不足以滿足 {profile.rs_max_capital_pct:g}% 資金與 "
                f"{profile.rs_max_loss_pct_nav:g}% 風險上限）",
            ),
            notes=all_notes,
            premium=veto.max_pain_premium_pct,
            sto_cap_status=sto_cap_status,
            sto_cap_strike=sto_cap_strike,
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
        profile=profile,
    )
    if not cap.allowed:
        return _result(
            inputs,
            "BLOCKED",
            cap.reasons,
            notes=all_notes,
            premium=veto.max_pain_premium_pct,
            sto_cap_status=sto_cap_status,
            sto_cap_strike=sto_cap_strike,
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
        notes=_risk_notes(profile) + all_notes,
        risk_basis=f"max({RS_RISK_ATR15_MULT:.1f}×ATR15, {RS_RISK_MIN_PCT:.1f}%×現價)",
        sto_cap_status=sto_cap_status,
        sto_cap_strike=sto_cap_strike,
    )
