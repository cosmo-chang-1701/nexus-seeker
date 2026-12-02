"""通道 1（右側三段式建倉，僅體制 A）純函式評估器。

不做 I/O、不讀系統時間；`now` 由呼叫端傳入。本模組獨立於既有擠壓進場路徑，
不改動任何既有閘門。段位由 `held_stage` 決定：None／0 → 第一段（0 段持股補齊至 30 股）、
1 → 第二段、2 → 第三段。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime
from typing import Optional

from market_analysis.push_engine.clock import CONFIRMATION_WINDOW_ET, is_within, to_et
from market_analysis.push_engine.common import (
    DataQuality,
    EntryEvaluation,
    EntryStatus,
    MomentumSnapshot,
    evaluate_common_vetoes,
    risk_reward_ratio,
)
from market_analysis.push_engine.router import RegimeDecision

CH1_FULL_SHARES: int = 100
CH1_STAGE_SHARES: dict[int, int] = {1: 30, 2: 40, 3: 30}
CH1_MIN_RR: float = 1.50
CH1_STRICT_MIN_RR: float = 2.20
CH1_STAGE2_MIN_RR: float = 2.20
CH1_RISK_ATR15_MULT: float = 2.5
CH1_RISK_MIN_PCT: float = 2.0
CH1_RISK_MAX_PCT: float = 8.0
CH1_WALL_MIN_ROOM_PCT: float = 1.5
CH1_SKEW_PCTL_MAX: float = 90.0
CH1_ADD_MIN_GAIN_RATIO: float = 1.01
CH1_ADD_ATR15_MULT: float = 0.5
CH1_STAGE3_WALL_BUFFER_PCT: float = 0.5
_EPS: float = 1e-9


@dataclass(frozen=True)
class Ch1Inputs:
    """通道 1 評估輸入；價位缺失以 None 表示（fail-closed）。"""

    symbol: str
    spot: float
    atr_15m: Optional[float]
    call_wall: Optional[float]
    sto_cap_price: Optional[float]
    structure_invalidation: Optional[float]
    stock_gamma_flip: Optional[float]
    skew_percentile: Optional[float]
    call_wall_reanchored_up: bool
    uoa_call_sweep_ladder: bool
    momentum: MomentumSnapshot
    max_pain: Optional[float]
    earnings_date: Optional[date]
    quality: DataQuality
    held_stage: Optional[int] = None
    held_shares: int = 0
    stage0_avg_cost: Optional[float] = None
    stage1_avg_cost: Optional[float] = None
    total_avg_cost: Optional[float] = None
    original_call_wall: Optional[float] = None
    new_call_wall: Optional[float] = None
    volume_breakout: bool = False
    old_wall_flipped_to_support: bool = False
    merged_stop_price: Optional[float] = None


def _ok(value: Optional[float]) -> bool:
    return value is not None and math.isfinite(value)


def _result(
    inputs: Ch1Inputs,
    status: EntryStatus,
    reasons: list[str],
    notes: list[str],
    *,
    stage: Optional[int] = None,
    target_shares: int = 0,
    stop: Optional[float] = None,
    risk: Optional[float] = None,
    reward: Optional[float] = None,
    rr: Optional[float] = None,
    premium: Optional[float] = None,
    new_cw: Optional[float] = None,
) -> EntryEvaluation:
    entry = status == "ENTRY"
    return EntryEvaluation(
        channel="CH1",
        symbol=inputs.symbol,
        status=status,
        priority="P1" if entry else None,
        stage=stage,
        target_shares=target_shares if entry else 0,
        target_capital_pct=None,
        entry_price=inputs.spot if entry else None,
        stop_price=stop if entry else None,
        risk_per_share=risk,
        reward_per_share=reward,
        rr=rr,
        max_loss_pct_nav=None,
        max_pain_premium_pct=premium,
        breakout_wall=inputs.original_call_wall if stage == 2 else None,
        new_call_wall=new_cw,
        reasons=tuple(reasons),
        notes=tuple(notes),
    )


def _stage_of(held_stage: Optional[int]) -> Optional[int]:
    """持有段位 → 本次評估的目標段位；已滿倉（3）或段位無效回 None。"""
    if held_stage is None or held_stage == 0:
        return 1
    if held_stage in (1, 2):
        return held_stage + 1
    return None


def _check_stage1(
    i: Ch1Inputs, rr: Optional[float], strict_mode: bool, notes: list[str]
) -> tuple[list[str], int]:
    """第一段專屬條件；回傳（失敗原因, 目標股數）。"""
    fails: list[str] = []
    m = i.momentum
    if not m.all_positive("w", "d3", "m65"):
        fails.append("第一段動能：W、3D、65m 須皆 > 0")
    if m.d is None or not (m.d >= 0):
        fails.append("第一段動能：日線 D 須 ≥ 0")
    elif m.d_color == "Golden":
        notes.append("日線 D 為 Golden（≥ 0 放行，僅備註）")
    if not _ok(i.stock_gamma_flip) or not i.spot > (i.stock_gamma_flip or 0.0):
        fails.append("現價未站上個股 Gamma Flip（或 Flip 缺失）")
    if not i.uoa_call_sweep_ladder:
        fails.append("缺少 ATM／微 OTM Call 掃單階梯（UOA）")
    threshold = CH1_STRICT_MIN_RR if strict_mode else CH1_MIN_RR
    if rr is None or rr < threshold - _EPS:
        fails.append(f"R/R 不足：需 ≥ {threshold:.2f}（實際 {_fmt(rr)}）")
    strict_ok = rr is not None and rr >= CH1_STRICT_MIN_RR - _EPS
    notes.append(
        f"嚴格模式（R/R ≥ {CH1_STRICT_MIN_RR:.2f}）"
        + ("通過" if strict_ok else "未通過")
    )
    target = CH1_STAGE_SHARES[1]
    if i.held_stage == 0:
        if not _ok(i.stage0_avg_cost) or not i.spot > (i.stage0_avg_cost or 0.0):
            fails.append("0→1 鎖：現價須高於第 0 段均價（或均價缺失）")
        if i.held_shares >= CH1_STAGE_SHARES[1]:
            fails.append(f"第 0 段持股已達 {CH1_STAGE_SHARES[1]} 股，無需補齊")
        target = CH1_STAGE_SHARES[1] - max(i.held_shares, 0)
    return fails, target


def _fmt(v: Optional[float]) -> str:
    return "無" if v is None else f"{v:.2f}"


def _check_stage2(i: Ch1Inputs, rr: Optional[float]) -> list[str]:
    fails: list[str] = []
    if not i.volume_breakout:
        fails.append("第二段：未出現帶量突破原 CallWall")
    if not i.old_wall_flipped_to_support:
        fails.append("第二段：原牆尚未翻為最大正 GEX 支撐")
    ocw, ncw = i.original_call_wall, i.new_call_wall
    if not (_ok(ocw) and _ok(ncw) and (ncw or 0.0) > (ocw or 0.0)):
        fails.append("第二段：新 CallWall 須高於原 CallWall")
    if not (_ok(ncw) and (ncw or 0.0) > i.spot):
        fails.append("第二段：新 CallWall 須高於現價")
    if _ok(ocw) and not i.spot > (ocw or 0.0):
        fails.append("第二段：現價須站上原 CallWall")
    if rr is None or rr < CH1_STAGE2_MIN_RR - _EPS:
        fails.append(
            f"第二段 R/R 不足：需 ≥ {CH1_STAGE2_MIN_RR:.2f}（實際 {_fmt(rr)}）"
        )
    if not i.momentum.d_expanding:
        fails.append("第二段：日線 D 須 > 0 且擴張")
    avg = i.stage1_avg_cost
    if not _ok(avg):
        fails.append("1→2 鎖：第一段均價缺失")
    else:
        a = avg or 0.0
        by_ratio = i.spot >= a * CH1_ADD_MIN_GAIN_RATIO - _EPS
        by_atr = (
            _ok(i.atr_15m)
            and i.spot >= a + CH1_ADD_ATR15_MULT * (i.atr_15m or 0.0) - _EPS
        )
        if not (by_ratio or by_atr):
            fails.append("1→2 鎖：現價須 ≥ 第一段均價 ×1.01 或 +0.5×ATR15")
    return fails


def _check_stage3(i: Ch1Inputs) -> list[str]:
    fails: list[str] = []
    ncw = i.new_call_wall
    if not _ok(ncw):
        fails.append("第三段：新 CallWall 缺失")
    elif i.spot >= (ncw or 0.0) * (1 - CH1_STAGE3_WALL_BUFFER_PCT / 100.0):
        fails.append(
            f"第三段：現價須低於新 CallWall × (1 − {CH1_STAGE3_WALL_BUFFER_PCT}%)"
        )
    avg = i.total_avg_cost
    if not _ok(avg) or not i.spot > (avg or 0.0):
        fails.append("2→3 鎖：現價須高於總均價（或均價缺失）")
    ms = i.merged_stop_price
    if not _ok(ms) or not _ok(avg) or (ms or 0.0) < (avg or 0.0) - _EPS:
        fails.append("2→3 鎖：合併後新停損須 ≥ 總均價（或缺失）")
    return fails


def evaluate_channel1(
    inputs: Ch1Inputs,
    regime: RegimeDecision,
    now: datetime,
    *,
    strict_mode: bool = False,
) -> EntryEvaluation:
    """評估通道 1 進場；回傳 BLOCKED（體制／時窗）、VETOED（鎖）或 ENTRY。"""
    i = inputs
    if regime.regime != "A" or not regime.allow_channel1:
        return _result(i, "BLOCKED", [f"通道 1 僅限體制 A（目前 {regime.regime}）"], [])
    if not is_within(now, CONFIRMATION_WINDOW_ET):
        return _result(i, "BLOCKED", ["不在通道 1 進場時窗（11:30–15:20 ET）"], [])

    stage = _stage_of(i.held_stage)
    if stage is None:
        return _result(i, "BLOCKED", ["已滿倉／段位無效，通道 1 不再加碼"], [])
    reasons: list[str] = []
    notes: list[str] = []

    veto = evaluate_common_vetoes(
        "CH1",
        spot=i.spot,
        max_pain=i.max_pain,
        earnings_date=i.earnings_date,
        today_et=to_et(now).date(),
        quality=i.quality,
    )
    reasons.extend(veto.reasons)
    notes.extend(veto.notes)
    premium = veto.max_pain_premium_pct

    # 段位對應的目標牆：第二、三段以新 CallWall 計算空間與報酬。
    # 註：貼牆無空間鎖為前置否決，原文未排除第三段，故第三段維持套用。
    # 第三段的 0.5% 牆緩衝恆被 1.5% 牆距鎖涵蓋（冗餘但保留，對應 spec 兩條文字）。
    wall = i.new_call_wall if stage >= 2 else i.call_wall
    caps: list[float] = [
        v for v in (wall, i.sto_cap_price) if v is not None and math.isfinite(v)
    ]
    target_px = min(caps) if caps and _ok(wall) else None

    # 偽突破鎖：尚未站上 CallWall 前，Skew 百分位 > 90 否決。
    lock_wall = (
        i.original_call_wall
        if stage == 2 and _ok(i.original_call_wall)
        else i.call_wall
    )
    if _ok(lock_wall) and i.spot <= (lock_wall or 0.0) and stage != 3:
        exempt = (
            _ok(i.stock_gamma_flip)
            and i.spot >= (i.stock_gamma_flip or 0.0)
            and i.call_wall_reanchored_up
        )
        if not _ok(i.skew_percentile):
            reasons.append("偽突破鎖：Skew 百分位缺失")
        elif (i.skew_percentile or 0.0) > CH1_SKEW_PCTL_MAX and not exempt:
            reasons.append(
                f"偽突破鎖：Skew 百分位 {i.skew_percentile:.0f} > {CH1_SKEW_PCTL_MAX:.0f}"
            )

    reward: Optional[float] = None
    risk: Optional[float] = None
    rr: Optional[float] = None
    stop: Optional[float] = None
    if target_px is None or not math.isfinite(i.spot) or i.spot <= 0:
        reasons.append("CallWall／現價缺失，無法計算空間")
    else:
        reward = target_px - i.spot
        room_pct = reward / i.spot * 100.0
        if room_pct < CH1_WALL_MIN_ROOM_PCT - _EPS:
            reasons.append(
                f"牆距鎖：到牆／STO 上限空間 {room_pct:.2f}% < {CH1_WALL_MIN_ROOM_PCT}%"
            )
        if reward <= 0:
            reasons.append("報酬 ≤ 0")
    if not _ok(i.atr_15m) or (i.atr_15m or 0.0) <= 0:
        reasons.append("ATR15 缺失，無法計算風險")
    elif i.structure_invalidation is None or not math.isfinite(
        i.structure_invalidation
    ):
        reasons.append("結構失效線缺失，無法計算風險")
    elif math.isfinite(i.spot) and i.spot > 0:
        risk = max(
            CH1_RISK_ATR15_MULT * (i.atr_15m or 0.0),
            CH1_RISK_MIN_PCT / 100.0 * i.spot,
            i.spot - i.structure_invalidation,
        )
        if risk > CH1_RISK_MAX_PCT / 100.0 * i.spot + _EPS:
            reasons.append(
                f"風險 {risk / i.spot * 100:.2f}% > {CH1_RISK_MAX_PCT}% 上限"
            )
        stop = i.spot - risk
    if reward is not None and risk is not None:
        rr = risk_reward_ratio(reward, risk)

    target = CH1_STAGE_SHARES[stage]
    if stage == 1:
        f, target = _check_stage1(i, rr, strict_mode, notes)
        reasons.extend(f)
    elif stage == 2:
        reasons.extend(_check_stage2(i, rr))
    else:
        reasons.extend(_check_stage3(i))
        if not regime.unlock_full_cc:
            reasons.append("第三段：尚未解鎖完整 CC（unlock_full_cc 為否）")
        if i.merged_stop_price is not None and math.isfinite(i.merged_stop_price):
            stop = i.merged_stop_price
            # 第三段停損取合併停損，風險與停損保持一致。
            risk = i.spot - i.merged_stop_price

    status: EntryStatus = "VETOED" if reasons else "ENTRY"
    if status == "ENTRY" and stage == 1 and target <= 0:
        status = "VETOED"
    return _result(
        i,
        status,
        reasons,
        notes,
        stage=stage,
        target_shares=target,
        stop=stop,
        risk=risk,
        reward=reward,
        rr=rr,
        premium=premium,
        new_cw=i.new_call_wall if stage >= 2 else None,
    )
