"""推播引擎出場／避險／CC 純規則：−3x 無條件清倉、體制 C 下游分派、CC 賣出／平倉、BOXX 閒置現金歸倉。

純函式模組：不做 I/O、不讀資料庫、不呼叫 `now()`、不呼叫 `get_safety_payout_threshold()`
（保留金由呼叫端傳入）。所有輸入皆 fail-closed：NaN／None／inf／負值一律視為無效，
不拋例外、不憑空觸發任何動作，並於 notes 註明哪項條件因資料無效而未判定。
"""

from __future__ import annotations

import math
import numbers
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, Optional

from market_analysis.dynamic_rollover.regime_hedge_sizing import (
    CORE_HEDGE_MIN_SHARES,
    HEDGE_MODE_NET_DELTA_RANGE_PCT,
    MINUS3X_ETF_SYMBOLS,
    NET_DELTA_FLOOR_PCT,
    STOP_SHORT_MAX_INVERSE_PCT,
    STOP_SHORT_SOXS_MAX_PCT,
    STOP_SHORT_SOXS_MIN_PCT,
    evaluate_minus3x_exit,
)
from market_analysis.push_engine.common import ExitDecision
from market_analysis.push_engine.router import compute_spx_buffer_pct

# ── 常數 ─────────────────────────────────────────────────────────────
_EPS: float = 1e-9

# −3x ETF 對應的底層標的（計畫 Q11）
MINUS3X_UNDERLYING: dict[str, str] = {"SQQQ": "QQQ", "SPXU": "SPY", "SOXS": "SOXX"}
# 緩衝回到此值（含）以上即無條件清倉
MINUS3X_EXIT_MIN_BUFFER_PCT: float = -1.0
# 核心持倉 −3x 佔 NAV 區間（規格③）
CORE_HEDGE_MINUS3X_MIN_PCT: float = 10.0
CORE_HEDGE_MINUS3X_MAX_PCT: float = 35.0
# CC 平倉：獲利門檻（計畫 Q12）、DTE 上限、財報前小時數上限
CC_CLOSE_PROFIT_PCT: float = 50.0
CC_CLOSE_MAX_DTE: int = 14
CC_CLOSE_EARNINGS_HOURS: float = 48.0
# CC 賣出：現價須落在 CallWall 下方此百分比內（計畫 Q26）
CC_SELL_WALL_PROXIMITY_PCT: float = 1.5
# BOXX 歸倉：最小超額現金
BOXX_SWEEP_MIN_EXCESS: float = 500.0

_MINUS3X_NEXT_DAY_NOTE: str = (
    "次日 09:55 ET（冬令 22:55／夏令 21:55 UTC+8）重推提醒，"
    "10:00 ET（冬令 23:00／夏令 22:00 UTC+8）開盤穩定後無條件全數清倉轉回 BOXX"
)
_CC_CLOSE_NOTE: str = "嚴禁 Roll Down 凹單"
CC_STOP_RESTORE_WARNING: str = (
    "平倉釋放現貨後，立即重新掛回該批 100 股之 `STOP MARKET` 硬停損單"
)
_CC_SELL_RED_LINE: str = "下單前必先撤銷該批百股之 STOP MARKET 硬停損單，嚴守一券一用"
_CC_CORE_RED_LINE: str = (
    "須先平倉／買回該口 Covered Call 釋放現貨，始得執行現貨減倉轉 BOXX"
)

DispatchBranch = Literal["BLOCKED_STOPOUT", "ODD_LOT_ONLY", "CORE_HEDGE", "PURE_SHORT"]


def _finite(value: object) -> Optional[float]:
    """有限數值轉 float；None、bool、NaN、inf 或非數值回傳 None。"""
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, numbers.Real):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def _share_count(value: object) -> Optional[int]:
    """非負整數值（int 或整數值的有限 float）回傳股數；其餘（NaN、負值、小數）為 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, numbers.Integral):
        count = int(value)
        return count if count >= 0 else None
    if isinstance(value, numbers.Real):
        number = float(value)
        if math.isfinite(number) and number.is_integer():
            return int(number) if number >= 0 else None
    return None


def _valid_int(value: object) -> Optional[int]:
    """非 bool 的整數回傳其值，否則 None。"""
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, numbers.Integral):
        return None
    return int(value)


# ── F4.1 −3x 無條件清倉 ──────────────────────────────────────────────
def evaluate_minus3x_liquidation(
    symbol: str,
    holding_trading_days: Optional[float],
    vts_ratio: Optional[float],
    spy_spot: Optional[float],
    gamma_flip: Optional[float],
    underlying_d_momentum: Optional[float],
) -> ExitDecision:
    """−3x 持倉無條件清倉判定（P0）。

    先呼叫既有 `evaluate_minus3x_exit`（VTS < 1.00／持有 ≥ 10 日／現貨 ≥ Flip），
    再加上兩條：緩衝 ≥ −1.0%、底層日線 SQZ 動能 > 0。任一成立即觸發，
    並排程次日 09:55 ET 重推。無效資料的條件不判定（不觸發）並於 notes 註明。
    """
    sym = symbol.upper() if isinstance(symbol, str) else ""
    if sym not in MINUS3X_ETF_SYMBOLS:
        return ExitDecision(
            symbol=sym,
            action="HOLD",
            priority="NONE",
            should_act=False,
            reasons=(),
            notes=("非 −3x 反向 ETF，不適用無條件清倉規則",),
        )

    # 先清洗輸入再交給既有判定：VTS 須有限且 > 0、持有日數須為非負整數值，否則視為缺失
    vts_clean = _finite(vts_ratio)
    if vts_clean is not None and vts_clean <= 0.0:
        vts_clean = None
    days_clean = _share_count(holding_trading_days)
    spot_clean = _finite(spy_spot)
    flip_clean = _finite(gamma_flip)
    base = evaluate_minus3x_exit(sym, days_clean, vts_clean, spot_clean, flip_clean)
    reasons: list[str] = list(base.reasons)
    notes: list[str] = []

    # 注意：緩衝 ≥ 0 時，上方「收復 Gamma Flip」與此處緩衝原因為重疊涵蓋（後者範圍較廣），會同時列出
    buffer = compute_spx_buffer_pct(spot_clean, flip_clean)
    if buffer is None:
        notes.append("資料無效：SPY 緩衝無法計算，緩衝條件未判定")
    elif buffer >= MINUS3X_EXIT_MIN_BUFFER_PCT - _EPS:
        reasons.append(
            f"SPY 緩衝 {buffer:+.2f}% ≥ {MINUS3X_EXIT_MIN_BUFFER_PCT:+.1f}%"
            "（已回到淺負 Gamma 區以內，−3x 不得續抱）"
        )

    underlying = MINUS3X_UNDERLYING[sym]
    momentum = _finite(underlying_d_momentum)
    if momentum is None:
        notes.append(f"資料無效：{underlying} 日線 SQZ 動能缺失，動能條件未判定")
    elif momentum > 0.0:
        reasons.append(
            f"{underlying} 日線 SQZ 動能 {momentum:+.4f} > 0（空方動能已翻正）"
        )

    if days_clean is None:
        notes.append("資料無效：持有交易日數缺失、為負或非整數，10 日上限條件未判定")
    if vts_clean is None:
        notes.append("資料無效：VTS 缺失、非有限或 ≤ 0，VTS 條件未判定")

    if not reasons:
        return ExitDecision(
            symbol=sym,
            action="HOLD",
            priority="NONE",
            should_act=False,
            reasons=(),
            notes=tuple(notes),
        )
    return ExitDecision(
        symbol=sym,
        action="LIQUIDATE_MINUS3X",
        priority="P0",
        should_act=True,
        reasons=tuple(reasons),
        notes=(_MINUS3X_NEXT_DAY_NOTE, *notes),
        schedule_next_day=True,
    )


# ── F4.2 體制 C 下游分派 ─────────────────────────────────────────────
@dataclass(frozen=True)
class HoldingView:
    """現貨持倉檢視。"""

    symbol: str
    shares: float
    market_value: float
    has_active_cc: Optional[bool]
    channel: Optional[str] = None
    allow_covered_call: Optional[bool] = None
    allow_inverse_3x: Optional[bool] = None


def _is_ch4_holding(h: HoldingView) -> bool:
    """通道 4（CH4）或明確禁止 −3x 對沖的持倉。"""
    return str(h.channel or "").strip().upper() == "CH4" or h.allow_inverse_3x is False


@dataclass(frozen=True)
class RegimeCDispatch:
    """體制 C 下游分派結果。

    `minus3x_band_pct` 為 SQQQ／SPXU 的 NAV 區間；PURE_SHORT 下的 SOXS 區間（25–30%）
    不適用該欄位，僅寫在 `lines`。
    """

    branch: DispatchBranch
    minus3x_allowed: bool
    minus3x_band_pct: Optional[tuple[float, float]]
    lines: tuple[str, ...]
    red_line: Optional[str] = None


def dispatch_regime_c(
    holdings: Sequence[HoldingView],
    has_long_stopout_today: object,
    systemic_no_basis_divergence: object,
) -> RegimeCDispatch:
    """體制 C 下游分派：停損日封鎖 → 僅零股 → 核心對沖 → 純空頭。

    `has_long_stopout_today` 僅明確為 `False` 才往下判斷（None／未知值一律視為已停損而封鎖）；
    `systemic_no_basis_divergence` 僅 `is True` 才開放 −3x。任一持倉股數無效（NaN、負值、
    非整數）時視為資料未知，不得開放 −3x。明確的 0 股代表空手。
    """
    counts = [(h, _share_count(h.shares)) for h in holdings]
    unknown = any(c is None for _, c in counts)
    longs = [(h, c) for h, c in counts if c is not None and c > 0]
    ch4_holdings = [h for h, c in counts if _is_ch4_holding(h) and (c is None or c > 0)]
    core = [
        h
        for h, c in longs
        if c is not None and c >= CORE_HEDGE_MIN_SHARES and not _is_ch4_holding(h)
    ]

    ch4_line: Optional[str] = None
    if ch4_holdings:
        ch4_syms = "、".join(
            sorted({h.symbol.upper() for h in ch4_holdings if h.symbol})
        )
        ch4_line = (
            f"通道 4 零股（{ch4_syms}）立即清倉轉泊 BOXX（嚴禁 −3x 對沖）"
            if ch4_syms
            else "通道 4 零股立即清倉轉泊 BOXX（嚴禁 −3x 對沖）"
        )

    # CC 紅字候選：核心持倉與股數未知的持倉（通道 4 或禁止 CC 者不列入紅字候選）
    unknown_holdings = [h for h, c in counts if c is None]
    cc_candidates = [
        h
        for h in [*core, *unknown_holdings]
        if not _is_ch4_holding(h) and h.allow_covered_call is not False
    ]
    red_line = (
        _CC_CORE_RED_LINE
        if any(h.has_active_cc is not False for h in cc_candidates)
        else None
    )

    if has_long_stopout_today is not False:
        stopout_lines: list[str] = ["當日已有多頭停損：嚴禁 −3x，僅允許清倉轉泊 BOXX"]
        if ch4_line is not None:
            stopout_lines.append(ch4_line)
        return RegimeCDispatch(
            branch="BLOCKED_STOPOUT",
            minus3x_allowed=False,
            minus3x_band_pct=None,
            lines=tuple(stopout_lines),
            red_line=red_line,
        )

    if (longs or unknown) and not core:
        if unknown:
            lines = ["資料未知：先核對持股後再轉泊 BOXX（禁 −3x）"]
        else:
            lines = ["清倉零股轉泊 BOXX（當日不得再追空）"]
        if ch4_line is not None:
            lines.append(ch4_line)
        return RegimeCDispatch(
            branch="ODD_LOT_ONLY",
            minus3x_allowed=False,
            minus3x_band_pct=None,
            lines=tuple(lines),
            red_line=red_line,
        )

    if core:
        allowed = systemic_no_basis_divergence is True and not unknown
        lines = [
            "① 優先直接減碼現貨轉泊 BOXX",
            "② 其次個股單腳 Protective Put",
        ]
        if allowed:
            lo, hi = HEDGE_MODE_NET_DELTA_RANGE_PCT
            lines.append(
                f"③ 確認為無基差背離之系統性拋售，−3x 佔 NAV "
                f"{CORE_HEDGE_MINUS3X_MIN_PCT:.0f}%–{CORE_HEDGE_MINUS3X_MAX_PCT:.0f}%，"
                f"目標淨 Delta {lo:.0f}% 至 {hi:.0f}%"
            )
        elif unknown:
            lines.append("③ 資料無效：部分持倉股數未知，−3x 禁止")
        else:
            lines.append("③ 未確認無基差背離，−3x 禁止")
        if ch4_line is not None:
            lines.append(ch4_line)
        return RegimeCDispatch(
            branch="CORE_HEDGE",
            minus3x_allowed=allowed,
            minus3x_band_pct=(
                (CORE_HEDGE_MINUS3X_MIN_PCT, CORE_HEDGE_MINUS3X_MAX_PCT)
                if allowed
                else None
            ),
            lines=tuple(lines),
            red_line=red_line,
        )

    return RegimeCDispatch(
        branch="PURE_SHORT",
        minus3x_allowed=True,
        minus3x_band_pct=(0.0, STOP_SHORT_MAX_INVERSE_PCT),
        lines=(
            f"SQQQ／SPXU 上限 {STOP_SHORT_MAX_INVERSE_PCT:.0f}% NAV"
            f"（其餘 {100.0 - STOP_SHORT_MAX_INVERSE_PCT:.0f}% 以上泊入 BOXX）",
            f"SOXS {STOP_SHORT_SOXS_MIN_PCT:.0f}%–{STOP_SHORT_SOXS_MAX_PCT:.0f}% NAV"
            f"（{100.0 - STOP_SHORT_SOXS_MAX_PCT:.0f}%–{100.0 - STOP_SHORT_SOXS_MIN_PCT:.0f}% 泊入 BOXX）",
            f"等效淨 Delta 不得低於 {NET_DELTA_FLOOR_PCT:.0f}%",
        ),
    )


# ── F4.4 CC 賣出／平倉 ───────────────────────────────────────────────
def evaluate_cc_sell(
    symbol: str,
    unlock_full_cc: bool,
    shares: float,
    spot: Optional[float],
    call_wall: Optional[float],
    *,
    channel: Optional[str] = None,
    allow_covered_call: Optional[bool] = None,
) -> ExitDecision:
    """CC 賣出（P1）：已解鎖完整 CC、≥ 100 股，且現價在 CallWall 下方 1.5% 以內（通道 4 零股嚴禁）。"""
    sym = symbol.upper() if isinstance(symbol, str) else ""
    if str(channel or "").strip().upper() == "CH4" or allow_covered_call is False:
        return ExitDecision(
            symbol=sym,
            action="HOLD",
            priority="NONE",
            should_act=False,
            reasons=("通道 4 零股嚴禁賣出 Covered Call",),
        )
    hold = ExitDecision(sym, "HOLD", "NONE", False, ())
    if unlock_full_cc is not True:
        return hold
    share_count = _share_count(shares)
    if share_count is None or share_count < CORE_HEDGE_MIN_SHARES:
        return hold
    spot_f = _finite(spot)
    wall_f = _finite(call_wall)
    if spot_f is None or wall_f is None or spot_f <= 0.0 or wall_f <= 0.0:
        return hold
    gap_pct = (wall_f - spot_f) / wall_f * 100.0
    if gap_pct < -_EPS or gap_pct > CC_SELL_WALL_PROXIMITY_PCT + _EPS:
        return hold
    return ExitDecision(
        symbol=sym,
        action="CC_SELL",
        priority="P1",
        should_act=True,
        reasons=(
            f"已解鎖完整 CC，持股 {share_count} 股 ≥ {CORE_HEDGE_MIN_SHARES}，"
            f"現價 ${spot_f:.2f} 距 CallWall ${wall_f:.2f} 下方 {gap_pct:.2f}%"
            f"（≤ {CC_SELL_WALL_PROXIMITY_PCT:.1f}%）",
        ),
        red_line=_CC_SELL_RED_LINE,
    )


def evaluate_cc_close(
    symbol: str,
    profit_pct: Optional[float],
    dte: Optional[int],
    hours_to_earnings: Optional[float],
) -> ExitDecision:
    """CC 平倉（P0）：獲利 ≥ 50%、DTE ≤ 14 或距財報 ≤ 48 小時，任一成立。

    無效條件不判定（不觸發）並於 notes 註明；財報已過（小時數為負）不觸發。
    """
    sym = symbol.upper() if isinstance(symbol, str) else ""
    reasons: list[str] = []
    notes: list[str] = []

    profit = _finite(profit_pct)
    if profit is None:
        notes.append("資料無效：獲利百分比缺失，獲利條件未判定")
    elif profit >= CC_CLOSE_PROFIT_PCT - _EPS:
        reasons.append(f"獲利 {profit:.1f}% ≥ {CC_CLOSE_PROFIT_PCT:.0f}%")

    dte_value = _valid_int(dte)
    if dte_value is None or dte_value < 0:
        notes.append("資料無效：DTE 缺失或為負，DTE 條件未判定")
    elif dte_value <= CC_CLOSE_MAX_DTE:
        reasons.append(f"DTE {dte_value} ≤ {CC_CLOSE_MAX_DTE}")

    hours = _finite(hours_to_earnings)
    if hours is None:
        notes.append("資料無效：距財報小時數缺失，財報條件未判定")
    elif 0.0 <= hours <= CC_CLOSE_EARNINGS_HOURS + _EPS:
        reasons.append(f"距財報 {hours:.1f} 小時 ≤ {CC_CLOSE_EARNINGS_HOURS:.0f} 小時")

    if not reasons:
        return ExitDecision(sym, "HOLD", "NONE", False, (), tuple(notes))
    return ExitDecision(
        symbol=sym,
        action="CC_CLOSE",
        priority="P0",
        should_act=True,
        reasons=tuple(reasons),
        notes=(_CC_CLOSE_NOTE, *notes),
        red_line=CC_STOP_RESTORE_WARNING,
    )


# ── F4.5 BOXX 閒置現金歸倉 ───────────────────────────────────────────
@dataclass(frozen=True)
class BoxxSweep:
    """BOXX 歸倉建議。"""

    excess_cash: float
    shares: int
    limit_price: float


def compute_boxx_sweep(
    available_cash: Optional[float],
    reserve: Optional[float],
    boxx_price: Optional[float],
    min_excess: float = BOXX_SWEEP_MIN_EXCESS,
) -> Optional[BoxxSweep]:
    """超額現金 = 可用現金 − 保留金；≥ min_excess 且可買 ≥ 1 股 BOXX 才歸倉，否則 None。"""
    cash = _finite(available_cash)
    reserve_f = _finite(reserve)
    price = _finite(boxx_price)
    threshold = _finite(min_excess)
    if cash is None or reserve_f is None or price is None or threshold is None:
        return None
    if cash < 0.0 or reserve_f < 0.0 or price <= 0.0 or threshold < 0.0:
        return None
    excess = cash - reserve_f
    if excess < threshold - _EPS or excess <= 0.0:
        return None
    shares = int(math.floor(excess / price + _EPS))
    if shares < 1:
        return None
    return BoxxSweep(excess_cash=excess, shares=shares, limit_price=price)
