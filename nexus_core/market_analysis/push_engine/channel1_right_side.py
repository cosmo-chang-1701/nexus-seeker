"""Tier 1（右側三段式建倉，僅體制 A）純函式評估器。

不做 I/O、不讀系統時間；`now` 由呼叫端傳入。本模組獨立於既有擠壓進場路徑，
不改動任何既有閘門。段位由 `held_stage` 決定：None／0 → 第一段（0 段持股補齊至 30 股）、
1 → 第二段、2 → 第三段。各段股數取自 `profile.ch1_stage_shares`（省略時為基準組 30／40／30，
以下股數以基準組為例）；第二、三段另以累計目標扣除現有持股為上限，跨參數組加碼不超過一手。
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Optional

from market_analysis.push_engine.ch1_mechanisms import (
    SLOW_BULL_EXEMPT_MIN_RR,
    SLOW_BULL_EXEMPT_ROOM_PCT,
    PinNoiseResult,
    RetestPlan,
    compute_retest,
    empty_pin_result,
    is_pin_weekday,
    slow_bull_stage1_exempt,
)
from market_analysis.push_engine.clock import CONFIRMATION_WINDOW_ET, is_within, to_et
from market_analysis.push_engine.common import (
    MAX_PAIN_MAX_PREMIUM_PCT,
    DataQuality,
    EntryEvaluation,
    EntryKind,
    EntryStatus,
    MomentumSnapshot,
    WatchKind,
    evaluate_common_vetoes,
    risk_reward_ratio,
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
# 探測「僅差牆位幾何」用的極遠牆倍數
_PROBE_WALL_MULT: float = 1000.0
_ROOM_WALL_MISSING = "DTE≥5 CallWall 缺值（fail-closed）"
_EPS: float = 1e-9
_INFO_STO_LABELS: dict[str, tuple[int, str]] = {
    "PENDING_NEXT_DAY_OI": (0, "STO 待次日 OI 驗證"),
    "PROVISIONAL_CAP_WARNING": (1, "STO 暫定封頂警示"),
    "INTRAWEEK_PRESSURE": (2, "STO 週內壓力參考"),
    "WEEKLY_PIN_NOISE": (3, "STO 短週期釘住雜訊"),
}


@dataclass(frozen=True)
class Ch1Inputs:
    """Tier 1 評估輸入；價位缺失以 None 表示（fail-closed）。"""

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
    prev_call_wall: Optional[float] = None  # 第一段：前一日 CallWall（僅慢牛 creep 用）
    gex_profile: Optional[Mapping[float, float]] = None
    # None：週四／週五視為 UNKNOWN，其他日視為 NOT_APPLICABLE
    pin_noise: Optional[PinNoiseResult] = None
    retest_old_wall: Optional[float] = None  # 第一段回踩用的舊 CallWall
    sto_cap_records: tuple[StoCapRecord, ...] = ()
    session_vwap: Optional[float] = None
    has_heavy_put_bto: bool = False
    # True：空間／上限／R/R 與回踩目標改用 `room_wall`（DTE>=5 CallWall）；
    # `call_wall`／`new_call_wall` 仍供突破偵測（偽突破鎖、慢牛、段位條件）。
    use_room_wall: bool = False
    room_wall: Optional[float] = None
    room_wall_gap: str = ""  # `room_wall` 缺值時的否決原因


def _resolve_sto_cap(
    records: tuple[StoCapRecord, ...],
    sto_cap_price: Optional[float],
    spot: float,
) -> tuple[Optional[float], Optional[str], Optional[float], list[str]]:
    """解析 STO 封頂紀錄；僅 CONFIRMED_HARD_CAP 與顯式硬上限可封頂，其餘僅作備註。"""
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
                0
                if math.isfinite(r.strike) and math.isfinite(spot) and r.strike > spot
                else 1,
                r.strike if math.isfinite(r.strike) else math.inf,
                r.expiry,
            ),
        )
        sto_cap_status = rep.status
        sto_cap_strike = rep.strike if math.isfinite(rep.strike) else None

    return hard_cap, sto_cap_status, sto_cap_strike, sto_notes


def _ok(value: Optional[float]) -> bool:
    return value is not None and not isinstance(value, bool) and math.isfinite(value)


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
    entry_kind: Optional[EntryKind] = None,
    watch_kind: Optional[WatchKind] = None,
    slow_bull_exempt: bool = False,
    retest: Optional[RetestPlan] = None,
    pin_noise: Optional[PinNoiseResult] = None,
    sto_cap_status: Optional[str] = None,
    sto_cap_strike: Optional[float] = None,
) -> EntryEvaluation:
    entry = status == "ENTRY"
    priority = "P1" if entry else ("P2" if status == "WATCH" else None)
    return EntryEvaluation(
        channel="CH1",
        symbol=inputs.symbol,
        status=status,
        priority=priority,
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
        max_pain_limit_pct=MAX_PAIN_MAX_PREMIUM_PCT["CH1"],
        breakout_wall=inputs.original_call_wall if stage == 2 else None,
        new_call_wall=new_cw,
        reasons=tuple(reasons),
        notes=tuple(notes),
        entry_kind=entry_kind if entry else None,
        watch_kind=watch_kind if status == "WATCH" else None,
        slow_bull_exempt=slow_bull_exempt,
        retest=retest,
        pin_noise=pin_noise,
        sto_cap_status=sto_cap_status,
        sto_cap_strike=sto_cap_strike,
    )


def _stage_of(held_stage: Optional[int]) -> Optional[int]:
    """持有段位 → 本次評估的目標段位；已滿倉（3）或段位無效回 None。"""
    if held_stage is None or held_stage == 0:
        return 1
    if held_stage in (1, 2):
        return held_stage + 1
    return None


def _check_stage1(
    i: Ch1Inputs,
    rr: Optional[float],
    strict_mode: bool,
    notes: list[str],
    *,
    min_rr: float,
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
) -> tuple[list[str], list[str], int]:
    """第一段專屬條件；回傳（全部失敗原因, 其中的幾何原因, 目標股數）。"""
    fails: list[str] = []
    geometry: list[str] = []
    m = i.momentum
    if not m.all_positive("w", "d3", "m65"):
        fails.append("第一段動能：W、3D、65m 須皆 > 0")
    if m.d is None or not math.isfinite(m.d) or not (m.d > 0):
        fails.append("第一段動能：日線 D 須 > 0")
    elif m.d_color == "Golden":
        notes.append("日線 D 為 Golden（> 0 放行，僅備註）")
    if not i.uoa_call_sweep_ladder:
        fails.append("缺少 ATM／微 OTM Call 掃單階梯（UOA）")
    threshold = CH1_STRICT_MIN_RR if strict_mode else min_rr
    if rr is None or rr < threshold - _EPS:
        geometry.append(f"R/R 不足：需 ≥ {threshold:.2f}（實際 {_fmt(rr)}）")
        fails.append(geometry[-1])
    strict_ok = rr is not None and rr >= CH1_STRICT_MIN_RR - _EPS
    notes.append(
        f"嚴格模式（R/R ≥ {CH1_STRICT_MIN_RR:.2f}）"
        + ("通過" if strict_ok else "未通過")
    )
    stage1_shares = profile.ch1_stage_shares[0]
    target = stage1_shares
    if i.held_stage == 0:
        if not _ok(i.stage0_avg_cost) or not i.spot > (i.stage0_avg_cost or 0.0):
            fails.append("0→1 鎖：現價須高於第 0 段均價（或均價缺失）")
        if i.held_shares >= stage1_shares:
            fails.append(f"第 0 段持股已達 {stage1_shares} 股，無需補齊")
        target = stage1_shares - max(i.held_shares, 0)
    return fails, geometry, target


def _fmt(v: Optional[float]) -> str:
    return "無" if v is None else f"{v:.2f}"


def _check_stage2(i: Ch1Inputs, rr: Optional[float]) -> tuple[list[str], list[str]]:
    """第二段專屬條件；回傳（全部失敗原因, 其中的幾何原因）。"""
    fails: list[str] = []
    geometry: list[str] = []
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
        geometry.append("第二段：現價須站上原 CallWall")
        fails.append(geometry[-1])
    if rr is None or rr < CH1_STAGE2_MIN_RR - _EPS:
        geometry.append(
            f"第二段 R/R 不足：需 ≥ {CH1_STAGE2_MIN_RR:.2f}（實際 {_fmt(rr)}）"
        )
        fails.append(geometry[-1])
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
    return fails, geometry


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


def _resolve_pin(i: Ch1Inputs, now: datetime) -> Optional[PinNoiseResult]:
    """呼叫端未提供時：週四／週五推定 UNKNOWN，其他日回 None（不適用）。"""
    if i.pin_noise is not None:
        return i.pin_noise
    if is_pin_weekday(to_et(now).date()):
        return empty_pin_result("UNKNOWN", "即期釘住資料未提供")
    return None


def evaluate_channel1(
    inputs: Ch1Inputs,
    regime: RegimeDecision,
    now: datetime,
    *,
    strict_mode: bool = False,
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
) -> EntryEvaluation:
    """評估 Tier 1 進場。

    回傳 BLOCKED（體制／時窗）、VETOED（鎖）、WATCH（回踩預熱／釘住雜訊）或 ENTRY。
    """
    return _evaluate(inputs, regime, now, strict_mode=strict_mode, profile=profile)[0]


def ch1_needs_room_wall(
    inputs: Ch1Inputs,
    regime: RegimeDecision,
    now: datetime,
    *,
    strict_mode: bool = False,
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
) -> bool:
    """牆位以外的閘門是否全過（僅此時才值得載入 DTE>=5 CallWall）。

    以極遠牆試算；False 時任何牆位都不可能得到 ENTRY／WATCH。
    """
    probe = replace(
        inputs, use_room_wall=True, room_wall=inputs.spot * _PROBE_WALL_MULT
    )
    return _evaluate(probe, regime, now, strict_mode=strict_mode, profile=profile)[1]


def _evaluate(
    inputs: Ch1Inputs,
    regime: RegimeDecision,
    now: datetime,
    *,
    strict_mode: bool,
    profile: RegimeRiskProfile,
) -> tuple[EntryEvaluation, bool]:
    """回傳（評估結果, 否決原因是否只剩幾何類）。"""
    i = inputs
    pin = _resolve_pin(i, now)
    if regime.regime != "A" or not regime.allow_channel1:
        return (
            _result(
                i,
                "BLOCKED",
                [f"Tier 1 僅限體制 A（目前 {regime.regime}）"],
                [],
                pin_noise=pin,
            ),
            False,
        )
    if not is_within(now, CONFIRMATION_WINDOW_ET):
        return (
            _result(
                i,
                "BLOCKED",
                ["不在 Tier 1 進場時窗（11:30–15:20 ET）"],
                [],
                pin_noise=pin,
            ),
            False,
        )

    stage = _stage_of(i.held_stage)
    if stage is None:
        return (
            _result(
                i, "BLOCKED", ["已滿倉／段位無效，Tier 1 不再加碼"], [], pin_noise=pin
            ),
            False,
        )
    reasons: list[str] = []
    notes: list[str] = []
    geometry: list[str] = []  # reasons 中屬於「幾何」的子集

    exempt_active = (
        stage == 1
        and not strict_mode
        and slow_bull_stage1_exempt(
            w=i.momentum.w,
            d3=i.momentum.d3,
            d=i.momentum.d,
            spot=i.spot,
            stock_gamma_flip=i.stock_gamma_flip,
            current_call_wall=i.call_wall,
            prev_call_wall=i.prev_call_wall,
            squeeze_status=i.momentum.d_squeeze_status,
        ).exempt
    )
    min_room_pct = SLOW_BULL_EXEMPT_ROOM_PCT if exempt_active else CH1_WALL_MIN_ROOM_PCT
    min_rr = SLOW_BULL_EXEMPT_MIN_RR if exempt_active else CH1_MIN_RR
    if exempt_active:
        notes.append(
            "慢牛豁免啟用：牆距門檻 1.0%、R/R 門檻 0.60"
            "（實際最小空間受 2% 風險下限約束為 1.2%）"
        )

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

    if (
        not _ok(i.stock_gamma_flip)
        or (i.stock_gamma_flip or 0.0) <= 0
        or not i.spot > (i.stock_gamma_flip or 0.0)
    ):
        reasons.append("現價未站上個股 Gamma Flip（或 Flip 缺失）")
    if (
        i.session_vwap is None
        or not _ok(i.session_vwap)
        or i.session_vwap <= 0
        or i.spot < i.session_vwap - _EPS
    ):
        reasons.append("現價低於當日 VWAP（或 VWAP 缺失／無效）")
    if i.momentum.m15 is not None and (
        isinstance(i.momentum.m15, bool)
        or not math.isfinite(i.momentum.m15)
        or i.momentum.m15 <= 0
    ):
        reasons.append("15 分鐘動能（15m）須 > 0")
    if i.has_heavy_put_bto is True:
        reasons.append("偵測到重倉 Put BTO 空方流，禁止右側進場")

    hard_sto_cap, sto_cap_status, sto_cap_strike, sto_notes = _resolve_sto_cap(
        i.sto_cap_records, i.sto_cap_price, i.spot
    )
    notes.extend(sto_notes)

    # 段位對應的目標牆：第二、三段以新 CallWall 計算空間與報酬。
    # 註：貼牆無空間鎖為前置否決，原文未排除第三段，故第三段維持套用。
    # 第三段的 0.5% 牆緩衝恆被 1.5% 牆距鎖涵蓋（冗餘但保留，對應 spec 兩條文字）。
    edge_wall = i.new_call_wall if stage >= 2 else i.call_wall
    wall = i.room_wall if i.use_room_wall else edge_wall
    caps: list[float] = [
        v for v in (wall, hard_sto_cap) if v is not None and math.isfinite(v)
    ]
    # 近月牆缺值時偽突破鎖無法判定，故兩道牆都須有值
    target_px = min(caps) if caps and _ok(wall) and _ok(edge_wall) else None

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

    room_pct: Optional[float] = None
    reward: Optional[float] = None
    risk: Optional[float] = None
    rr: Optional[float] = None
    stop: Optional[float] = None
    if i.use_room_wall and not _ok(i.room_wall):
        reasons.append(i.room_wall_gap or _ROOM_WALL_MISSING)
    elif target_px is None or not math.isfinite(i.spot) or i.spot <= 0:
        reasons.append("CallWall／現價缺失，無法計算空間")
    if target_px is not None and math.isfinite(i.spot) and i.spot > 0:
        reward = target_px - i.spot
        room_pct = reward / i.spot * 100.0
        if room_pct < min_room_pct - _EPS:
            geometry.append(
                f"牆距鎖：到牆／STO 上限空間 {room_pct:.2f}% < {min_room_pct}%"
            )
            reasons.append(geometry[-1])
        if reward <= 0:
            geometry.append("報酬 ≤ 0")
            reasons.append(geometry[-1])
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

    target = profile.ch1_stage_shares[stage - 1]
    if stage >= 2:
        # 跨參數組加碼：不得超過本段累計目標扣除現有持股
        cumulative = sum(profile.ch1_stage_shares[:stage])
        target = min(target, max(0, cumulative - i.held_shares))
        if target <= 0:
            reasons.append(f"持股已達第 {stage} 段累計目標 {cumulative} 股，無需加碼")
    if stage == 1:
        f, g, target = _check_stage1(
            i, rr, strict_mode, notes, min_rr=min_rr, profile=profile
        )
        reasons.extend(f)
        geometry.extend(g)
    elif stage == 2:
        f, g = _check_stage2(i, rr)
        reasons.extend(f)
        geometry.extend(g)
    else:
        reasons.extend(_check_stage3(i))
        if not regime.unlock_aggressive_equity:
            reasons.append(
                "第三段：尚未解鎖積極多頭額度（unlock_aggressive_equity 為否）"
            )
        if i.merged_stop_price is not None and math.isfinite(i.merged_stop_price):
            stop = i.merged_stop_price
            # 第三段停損取合併停損，風險與停損保持一致。
            risk = i.spot - i.merged_stop_price
            # R/R 須以同一個（合併停損）風險重算；第三段只回報、不據以判定。
            rr = None if reward is None else risk_reward_ratio(reward, risk)
            if (
                math.isfinite(i.spot)
                and i.spot > 0
                and risk > CH1_RISK_MAX_PCT / 100.0 * i.spot + _EPS
            ):
                reasons.append(
                    f"第三段風險 {risk / i.spot * 100:.2f}% > {CH1_RISK_MAX_PCT}% 上限"
                )

    status: EntryStatus = "VETOED"
    entry_kind: Optional[EntryKind] = None
    watch_kind: Optional[WatchKind] = None
    plan: Optional[RetestPlan] = None
    other = [r for r in reasons if r not in geometry]
    if not reasons:
        if target > 0:
            status = "ENTRY"
            # 豁免成立且常態門檻會失敗時，才標記為豁免進場。
            needed_exemption = exempt_active and (
                room_pct is None
                or room_pct < CH1_WALL_MIN_ROOM_PCT - _EPS
                or rr is None
                or rr < CH1_MIN_RR - _EPS
            )
            entry_kind = "SLOW_BULL_EXEMPT" if needed_exemption else "STANDARD"
    elif not other and stage in (1, 2):
        pin_status = "NOT_APPLICABLE" if pin is None else pin.status
        if pin_status == "NOISE":
            status, watch_kind = "WATCH", "PIN_NOISE"
        elif pin_status == "UNKNOWN":
            reasons.append(
                "即期釘住狀態未知（週四／週五 fail-closed），不出回踩／釘住卡"
            )
        elif strict_mode and stage == 1:
            notes.append("strict 模式不適用回踩路徑")
        else:
            # 回踩目標同樣受已確認 STO 硬封頂上限約束（暫定警示／短週期不封頂）。
            retest_wall = wall
            if (
                retest_wall is not None
                and hard_sto_cap is not None
                and math.isfinite(hard_sto_cap)
            ):
                retest_wall = min(retest_wall, hard_sto_cap)
            retest = compute_retest(
                stage=stage,
                spot=i.spot,
                prev_call_wall=(
                    i.retest_old_wall if stage == 1 else i.original_call_wall
                ),
                current_call_wall=retest_wall,
                gex_profile=i.gex_profile,
                atr_15m=i.atr_15m,
                volume_breakout=i.volume_breakout,
                risk_atr_mult=CH1_RISK_ATR15_MULT,
                risk_min_pct=CH1_RISK_MIN_PCT,
                risk_max_pct=CH1_RISK_MAX_PCT,
                min_room_pct=CH1_WALL_MIN_ROOM_PCT,
            )
            plan = retest.plan
            if retest.kind == "ENTRY" and plan is not None:
                status, entry_kind = "ENTRY", "RETEST"
                reasons = []
                stop, risk = plan.live_stop, plan.live_risk
                reward, rr = plan.live_reward, plan.live_rr
            elif retest.kind == "AMBUSH":
                status, watch_kind = "WATCH", "RETEST_AMBUSH"
            else:
                notes.extend(retest.reasons)
    result = _result(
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
        entry_kind=entry_kind,
        watch_kind=watch_kind,
        slow_bull_exempt=exempt_active,
        retest=plan,
        pin_noise=pin,
        sto_cap_status=sto_cap_status,
        sto_cap_strike=sto_cap_strike,
    )
    return result, not other
