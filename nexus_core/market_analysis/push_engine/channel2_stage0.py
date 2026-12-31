"""推播引擎通道 2：第 0 段 A 超跌反轉探針（軌道 2A；僅體制 B、15:20–15:40 ET）。

純函式模組：不做 I/O、不讀資料庫、不呼叫 `now()`，時間由呼叫端傳入。
與 `dynamic_rollover/left_side_entry.py` 的左側閘門為不同規則集，互不影響。
部位上限取自 `profile`（省略時為基準組）。

校準規則：盤中殺幅須 ≥ 1.2×ATR1D 且觸及支撐。停損分兩層：寬度 8.0% 與 R/R
否決沿用「低點下移 2.0%」的否決用停損；實際停損（股數、風險、卡片）為
max(低點, 現價×0.965)，寬度不超過 3.5%。
紅線：VTS 未知或 > 1.00、HY OAS 不可用或達減碼／系統性壓力、MDD 非正常燈號一律不出卡。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime
from typing import Optional

from market_analysis.hy_oas_throttle import TIER_CAUTION, TIER_NORMAL, HyOasTier
from market_analysis.mdd_guard import STATE_NORMAL
from market_analysis.push_engine.capital_guard import (
    check_regime_b_cap,
)
from market_analysis.push_engine.clock import TAIL_WINDOW_ET, is_within, to_et
from market_analysis.push_engine.common import (
    MAX_PAIN_MAX_PREMIUM_PCT,
    DataQuality,
    EntryEvaluation,
    EntryStatus,
    MomentumSnapshot,
    evaluate_common_vetoes,
    max_loss_pct_of_nav,
    risk_reward_ratio,
)
from market_analysis.push_engine.router import RegimeDecision
from market_analysis.regime_profile import (
    REGIME_PROFILE_CONSERVATIVE,
    RegimeRiskProfile,
)
from market_analysis.rsi_reentry import WEEKLY_RSI_OVERSOLD

STAGE0_MAX_TICKERS: int = 1
STAGE0_MAX_TOTAL_PCT: float = 2.5
STAGE0_MAX_SINGLE_PCT: float = 2.5
STAGE0_TARGET_SHARES_MIN: int = 10
STAGE0_TARGET_SHARES_MAX: int = 15
STAGE0_PIN_ATR1D_MULT: float = 1.2
STAGE0_STOP_MAX_PCT: float = 8.0
STAGE0_STOP_BUFFER_PCT: float = 2.0
STAGE0_STOP_BUFFER_MIN_PCT: float = 1.5  # 僅記錄規格範圍下界，計算不使用
STAGE0_MAX_LOSS_PCT_NAV: float = 0.2
STAGE0_MIN_REBOUND_RR: float = 1.5
# 實際停損距現價的最大寬度（%）
STAGE0_STOP_CAP_PCT: float = 3.5
# VTS 期限結構上限；嚴格大於即封鎖
STAGE0_MAX_VTS_RATIO: float = 1.0
# 放行的 HY OAS 層級；其餘（含未知）一律封鎖
_ALLOWED_HY_TIERS: tuple[HyOasTier, ...] = (TIER_NORMAL, TIER_CAUTION)
# PRE_CALIBRATION：20 日 LVN 低於盤中低點超過此幅度即視為射程外，停損不採用。
# 注意：忽略遠端 LVN 會拉高停損價，R/R 與股數因此上升（可能放行原本否決的訊號）；
# 股數仍受單筆虧損與名目上限限制。
STAGE0_LVN_MAX_BELOW_LOW_PCT: float = 1.5

_PRIORITY: str = "P1"
_STAGE: int = 0
_LOSS_EPS: float = 1e-9
# 門檻比較容差：避免恰好在門檻的值被浮點誤差擋下
_CMP_EPS: float = 1e-9


@dataclass(frozen=True)
class Ch2Inputs:
    """通道 2 評估輸入。active_stage0 為 (代號, 資金佔 NAV %) 的現有第 0 段持倉。"""

    symbol: str
    spot: float
    nav: float
    prev_close: float
    today_open: float
    intraday_low: float
    atr_1d: float
    touched_support: bool
    support_label: Optional[str]
    upper_target: Optional[float]
    lvn_lower_edge: Optional[float]
    session_vwap: Optional[float]
    tail_reversal_candle: bool
    momentum: MomentumSnapshot
    weekly_rsi: Optional[float]
    is_fundamental_blowup: bool
    max_pain: Optional[float]
    earnings_date: Optional[date]
    quality: DataQuality
    active_stage0: tuple[tuple[str, float], ...] = ()
    # 以下為體制 B 合併檢核輸入；None 表示未知（阻擋），確實沒有時傳 0.0／()
    rs_leader_pct: Optional[float] = None
    open_stop_loss_pcts: Optional[tuple[Optional[float], ...]] = None
    # 以下為紅線輸入；None 表示未知（阻擋）
    vts_ratio: Optional[float] = None
    hy_oas_tier: Optional[HyOasTier] = None
    mdd_level: Optional[str] = None


def _red_line_blocks(inputs: Ch2Inputs) -> list[str]:
    """VTS、HY OAS、MDD 紅線；任一未知即封鎖。"""
    blocked: list[str] = []
    vts = inputs.vts_ratio
    if vts is None or not math.isfinite(vts) or vts <= 0:
        blocked.append("VTS 未知，第 0 段探針不開倉（fail-closed）")
    elif vts > STAGE0_MAX_VTS_RATIO:
        blocked.append(f"VTS {vts:.2f} > {STAGE0_MAX_VTS_RATIO:.2f}，期限結構倒掛")
    if inputs.hy_oas_tier is None:
        blocked.append("HY OAS 狀態未知，第 0 段探針不開倉（fail-closed）")
    elif inputs.hy_oas_tier not in _ALLOWED_HY_TIERS:
        blocked.append("HY OAS 已達減碼／系統性壓力，第 0 段探針不開倉")
    if inputs.mdd_level is None:
        blocked.append("帳戶回撤燈號未知，第 0 段探針不開倉（fail-closed）")
    elif inputs.mdd_level != STATE_NORMAL:
        blocked.append("帳戶回撤非正常狀態，第 0 段探針不開倉")
    return blocked


def _result(
    inputs: Ch2Inputs,
    status: EntryStatus,
    reasons: list[str],
    notes: list[str],
    *,
    premium: Optional[float] = None,
    shares: int = 0,
    capital_pct: Optional[float] = None,
    stop: Optional[float] = None,
    risk: Optional[float] = None,
    reward: Optional[float] = None,
    rr: Optional[float] = None,
    max_loss: Optional[float] = None,
) -> EntryEvaluation:
    entry = status == "ENTRY"
    return EntryEvaluation(
        channel="STAGE0",
        symbol=inputs.symbol,
        status=status,
        priority=_PRIORITY if entry else None,
        stage=_STAGE if entry else None,
        target_shares=shares if entry else 0,
        target_capital_pct=capital_pct if entry else None,
        entry_price=inputs.spot if entry else None,
        stop_price=stop if entry else None,
        risk_per_share=risk,
        reward_per_share=reward,
        rr=rr,
        max_loss_pct_nav=max_loss if entry else None,
        max_pain_premium_pct=premium,
        max_pain_limit_pct=MAX_PAIN_MAX_PREMIUM_PCT["STAGE0"],
        breakout_wall=None,
        new_call_wall=None,
        reasons=tuple(reasons),
        notes=tuple(notes),
    )


def _finite(*values: Optional[float]) -> bool:
    return all(v is not None and math.isfinite(v) for v in values)


def evaluate_channel2(
    inputs: Ch2Inputs,
    regime: RegimeDecision,
    now: datetime,
    *,
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
) -> EntryEvaluation:
    """評估通道 2 第 0 段試單：先擋（BLOCKED），再否決（VETOED），最後算股數與停損。

    基準組與擴張組的第 0 段上限相同（1 檔、2.5% NAV、0.20% 停損虧損），探針不放大。
    """
    blocked: list[str] = []
    if not is_within(now, TAIL_WINDOW_ET):
        blocked.append("非通道 2 進場時窗（15:20–15:40 ET）")
    if not regime.allow_channel2:
        blocked.append(f"體制 {regime.regime} 不開放通道 2（僅體制 B）")
    held = {sym for sym, _ in inputs.active_stage0}
    if inputs.symbol in held:
        blocked.append("已持有第 0 段部位，禁止攤平")
    elif len(held) >= profile.stage0_max_tickers:
        blocked.append(f"第 0 段持有標的已達 {profile.stage0_max_tickers} 檔，自動靜音")
    blocked.extend(_red_line_blocks(inputs))
    if blocked:
        return _result(inputs, "BLOCKED", blocked, [])

    today_et = to_et(now).date()
    veto = evaluate_common_vetoes(
        "STAGE0",
        spot=inputs.spot,
        max_pain=inputs.max_pain,
        earnings_date=inputs.earnings_date,
        today_et=today_et,
        quality=inputs.quality,
    )
    reasons: list[str] = list(veto.reasons)
    notes: list[str] = list(veto.notes)

    if not _finite(
        inputs.spot, inputs.nav, inputs.prev_close, inputs.today_open
    ) or not (_finite(inputs.intraday_low, inputs.atr_1d)):
        reasons.append("資料否決：價格、NAV 或 ATR 無效")
        return _result(
            inputs, "VETOED", reasons, notes, premium=veto.max_pain_premium_pct
        )
    if any(not math.isfinite(p) or p < 0 for _, p in inputs.active_stage0):
        reasons.append("資料否決：現有第 0 段持倉佔比無效（非有限值或為負）")
        return _result(
            inputs, "VETOED", reasons, notes, premium=veto.max_pain_premium_pct
        )
    if inputs.spot <= 0 or inputs.nav <= 0 or inputs.atr_1d <= 0:
        reasons.append("資料否決：現價、NAV 或 ATR 非正")
        return _result(
            inputs, "VETOED", reasons, notes, premium=veto.max_pain_premium_pct
        )

    # 鎖 1：動能轉正或週線超賣，且非財報／基本面爆雷
    w_ok = inputs.momentum.w is not None and inputs.momentum.w > 0
    rsi_ok = inputs.weekly_rsi is not None and inputs.weekly_rsi <= WEEKLY_RSI_OVERSOLD
    if not (w_ok or rsi_ok):
        reasons.append(f"鎖 1：W 動能未轉正且週線 RSI 未 ≤ {WEEKLY_RSI_OVERSOLD:.0f}")
    if inputs.is_fundamental_blowup:
        reasons.append("鎖 1：財報／基本面爆雷，不接刀")

    # 鎖 2：殺幅 ≥ 1.2×ATR、觸及支撐、反彈空間足夠
    drop = max(inputs.prev_close, inputs.today_open) - inputs.intraday_low
    need = STAGE0_PIN_ATR1D_MULT * inputs.atr_1d
    if drop < need - _CMP_EPS:
        reasons.append(
            f"鎖 2：盤中殺幅 {drop:.2f} < {STAGE0_PIN_ATR1D_MULT}×ATR1D（{need:.2f}）"
        )
    if not inputs.touched_support:
        reasons.append("鎖 2：未觸及支撐（20 日 LVN／季線／STO PUT 牆）")

    # 鎖 3：尾盤反轉 K 且站上 VWAP
    if not inputs.tail_reversal_candle:
        reasons.append("鎖 3：尾盤無放量長下影或陽線反轉")
    if (
        not _finite(inputs.session_vwap)
        or isinstance(inputs.session_vwap, bool)
        or (inputs.session_vwap or 0.0) <= 0
        or inputs.spot < (inputs.session_vwap or 0.0)
    ):
        reasons.append("鎖 3：現價未站上當日 VWAP")

    # 停損與風險
    base_low = inputs.intraday_low
    if inputs.lvn_lower_edge is not None and math.isfinite(inputs.lvn_lower_edge):
        lvn_floor = inputs.intraday_low * (1.0 - STAGE0_LVN_MAX_BELOW_LOW_PCT / 100.0)
        if inputs.lvn_lower_edge >= lvn_floor - _CMP_EPS:
            base_low = min(base_low, inputs.lvn_lower_edge)
        else:
            notes.append(
                f"20 日 LVN 低於盤中低點逾 {STAGE0_LVN_MAX_BELOW_LOW_PCT:g}%（射程外），停損不採用"
            )
    # 否決用停損：R/R 與寬度否決只看它，收緊後的實際停損不得讓被否決的訊號通過
    veto_stop = base_low * (1.0 - STAGE0_STOP_BUFFER_PCT / 100.0)
    veto_risk = inputs.spot - veto_stop
    reward: Optional[float] = None
    veto_rr: Optional[float] = None
    if inputs.upper_target is not None and math.isfinite(inputs.upper_target):
        reward = inputs.upper_target - inputs.spot
        veto_rr = risk_reward_ratio(reward, veto_risk)
    if veto_rr is None or veto_rr < STAGE0_MIN_REBOUND_RR - _CMP_EPS:
        rr_txt = "無法計算" if veto_rr is None else f"{veto_rr:.2f}"
        reasons.append(
            f"鎖 2：反彈空間不足，R/R {rr_txt} < {STAGE0_MIN_REBOUND_RR:.2f}"
        )
    # 實際停損：股數、風險與卡片一律用它
    stop = max(base_low, inputs.spot * (1.0 - STAGE0_STOP_CAP_PCT / 100.0))
    risk = inputs.spot - stop
    rr: Optional[float] = None
    if reward is not None:
        rr = risk_reward_ratio(reward, risk)
    if risk <= 0:
        reasons.append("停損價不低於現價，無法計算風險")
    if veto_risk > 0:
        width_pct = veto_risk / inputs.spot * 100.0
        if width_pct > STAGE0_STOP_MAX_PCT + _CMP_EPS:
            reasons.append(
                f"停損寬度 {width_pct:.2f}% 超過上限 {STAGE0_STOP_MAX_PCT:.1f}%，放棄本筆訊號"
            )

    # 部位大小
    shares = 0
    pct = 0.0
    if risk > 0:
        single_cap = math.floor(
            inputs.nav * profile.stage0_max_single_pct / 100.0 / inputs.spot
        )
        total_used = sum(p for _, p in inputs.active_stage0)
        total_cap = math.floor(
            max(profile.stage0_max_total_pct - total_used, 0.0)
            / 100.0
            * inputs.nav
            / inputs.spot
            + _LOSS_EPS
        )
        loss_cap = math.floor(
            inputs.nav * profile.stage0_max_loss_pct_nav / 100.0 / risk
        )
        shares = min(STAGE0_TARGET_SHARES_MAX, single_cap, total_cap, loss_cap)
        while shares > 0 and (
            max_loss_pct_of_nav(shares, inputs.spot, stop, inputs.nav)
            > profile.stage0_max_loss_pct_nav + _LOSS_EPS
        ):
            shares -= 1
        if shares < 1:
            reasons.append(
                f"部位否決：受單筆 {profile.stage0_max_single_pct:g}%／"
                f"總 {profile.stage0_max_total_pct:g}%／"
                f"虧損 {profile.stage0_max_loss_pct_nav:g}% NAV 上限，可買股數 < 1"
            )
        else:
            pct = shares * inputs.spot / inputs.nav * 100.0

    if reasons or shares < 1:
        return _result(
            inputs,
            "VETOED",
            reasons,
            notes,
            premium=veto.max_pain_premium_pct,
            risk=veto_risk if veto_risk > 0 else None,
            reward=reward,
            rr=veto_rr,
        )

    assert rr is not None
    max_loss = max_loss_pct_of_nav(shares, inputs.spot, stop, inputs.nav)
    cap = check_regime_b_cap(
        tuple(p for _, p in inputs.active_stage0),
        inputs.rs_leader_pct,
        pct,
        existing_stop_loss_pcts=inputs.open_stop_loss_pcts,
        candidate_stop_loss_pct=max_loss,
        profile=profile,
    )
    if not cap.allowed:
        return _result(
            inputs,
            "BLOCKED",
            list(cap.reasons),
            notes,
            premium=veto.max_pain_premium_pct,
            risk=risk,
            reward=reward,
            rr=rr,
        )
    if shares < STAGE0_TARGET_SHARES_MIN:
        notes.append(
            f"股數 {shares} 低於目標下限 {STAGE0_TARGET_SHARES_MIN}（受上限壓縮）"
        )
    notes.append("零股部位不得開 CC 或 −3x")
    support = inputs.support_label or "支撐"
    return _result(
        inputs,
        "ENTRY",
        [f"第 0 段試單：觸及{support}，尾盤反轉且站上 VWAP，R/R {rr:.2f}"],
        notes,
        premium=veto.max_pain_premium_pct,
        shares=shares,
        capital_pct=pct,
        stop=stop,
        risk=risk,
        reward=reward,
        rr=rr,
        max_loss=max_loss,
    )
