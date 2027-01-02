"""推播引擎第四層卡片內容（純資料）：P0／P1／P2／排程卡的文字組裝。

純函式模組：不依賴 discord 套件、不做 I/O、不呼叫 `now()`；時間由呼叫端傳入，
頁尾一律為「YYYY-MM-DD HH:MM UTC+8」。
`profile` 決定倉位文字、`guard_profile` 決定 MDD 強平門檻文字，兩者預設基準版。缺值或非有限數值不渲染成 nan，
關鍵欄位（進場價、停損價、股數）缺失時直接拒絕出卡（fail-closed）。
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, Optional, TypeGuard

from market_analysis.hy_oas_throttle import (
    RECOVERY_REQUIRED_DAYS,
    HyOasState,
    format_hy_oas_metrics_summary,
    tier_badge,
)
from market_analysis.mdd_guard import MDD_LEVEL_LABELS, MDD_YELLOW_DD, STATE_YELLOW
from market_analysis.push_engine.capital_guard import (
    CH4_DEEP_B_MAX_LOSS_PCT_NAV,
    CH4_DEEP_B_MAX_NOMINAL_PCT,
    CH4_MAX_NOMINAL_PCT,
    MID_PRICE_MAX,
    MID_PRICE_MIN,
    regime_b_line,
)
from market_analysis.push_engine.ch1_mechanisms import PinNoiseResult, RetestPlan
from market_analysis.push_engine.channel3_rs_leader import RS_MAX_ACTIVE
from market_analysis.push_engine.channel4_catalyst_rebound import Ch4Evaluation
from market_analysis.push_engine.clock import format_utc8
from market_analysis.push_engine.correlation_caps import (
    MAX_SUBSECTOR_STOCKS,
    SECTOR_MAX_PCT,
    SUBSECTOR_MAX_PCT,
    CorrelationRoom,
    display_name,
)
from market_analysis.push_engine.entry_geometry import PreFlipHit
from market_analysis.push_engine.exits_positions import (
    CH4_ACTION_TRAILING_STOP,
    Ch4TrailingStopResult,
)
from market_analysis.push_engine.ipo_light_event import (
    IPO_MAX_NOMINAL_PCT_NAV,
    IPO_MAX_RISK_PCT_NAV,
)
from market_analysis.push_engine.common import (
    CH4_ACTION_BREAKEVEN_LOCK,
    CH4_ACTION_LIQUIDATE,
    CH4_ACTION_MACRO_FLATTEN,
    CH4_ACTION_TIME_STOP,
    CH4_MAX_ACTIVE,
    CH4_GAP_SHOCK_PCT,
    CH4_MAX_PAIN_MAX_DEVIATION_PCT,
    CH4_STOP_MAX_PCT,
    MAX_PAIN_MAX_PREMIUM_PCT,
    MAX_PAIN_PREMIUM_EPS,
    EntryEvaluation,
    EntryKind,
    ExitDecision,
    gap_shock_loss_pct_of_nav,
    max_loss_pct_of_nav,
)
from market_analysis.push_engine.position_tiers import (
    CROSS_TIER_OPEN_RISK_MAX_PCT,
    LEGACY_TIER1_MV_MAX_PCT,
    MAX_STOCK_SLOTS,
)
from market_analysis.push_engine.silence_gate import (
    DAILY_CIRCUIT_BREAKER_MAX_TRADES,
)
from market_analysis.regime_allocation import EntryFundingPlan
from market_analysis.regime_profile import (
    REGIME_PROFILE_CONSERVATIVE,
    RegimeRiskProfile,
    yellow_level_label,
)
from market_analysis.spx_flip_buffer import BufferResolution, format_buffer_note

if TYPE_CHECKING:
    from market_analysis.push_engine.router import RegimeDecision

# 成交後掛硬停損的時限（秒）
STOP_PLACEMENT_SECONDS: int = 30
# P1 固定項目數
P1_ITEM_COUNT: int = 6

CC_CANCEL_STOP_LINE: str = "先撤該批百股 STOP MARKET"
ADD_ON_STOP_NOTE: str = "先撤舊單再合併掛單一張最新總股數 STOP MARKET"
TIER2_REGISTRATION_NOTE: str = (
    "成交後請於次一交易日前登記持股與均價；逾期登記不會追蹤 8/21 EMA 退場"
)
TIER2_NO_PYRAMID_NOTE: str = "體制 B 禁止加碼"
# Tier 2 進場子型態的首行標籤
_TIER2_KIND_LABEL: dict[str, str] = {
    "TIER2_BREAKOUT": "Tier 2 高壓縮突破（單檔 ≤ 1.5%）",
    "TIER2_PULLBACK": "Tier 2 多週期回檔（單檔 ≤ 3.0%）",
}
MISSING_TEXT: str = "缺值"
_EPS: float = 1e-9

# 通道 4 單筆硬停損寬度上限（%）
CH4_MAX_STOP_WIDTH_PCT: float = CH4_STOP_MAX_PCT

_CHANNEL_LABEL: dict[str, str] = {
    "CH1": "Tier 1",
    "STAGE0": "第 0 段 A（超跌反轉｜軌道 2A）",
    "RS_LEADER": "RS 龍頭零股",
    "CH4": f"通道 4（<= {CH4_MAX_NOMINAL_PCT:.1f}%／T+3）",
}
# 進場子型態在 P1 合規行附加的標籤
_ENTRY_KIND_TAG: dict[str, str] = {
    "SLOW_BULL_EXEMPT": "慢牛豁免",
    "RETEST": "回踩切入",
    "CH4_DUAL_RESONANCE": "短線雙週期反轉共振",
    "CH4_PEAD": "財報後 PEAD 零股（路徑 C）",
    "IPO_LIGHT_EVENT": "新股輕倉事件例外",
}
# 通道 4 路徑 A 沿用 CH4_DUAL_RESONANCE 型態，但卡片須標示實際准入路徑
_CH4_PATH_A_TAG: str = "日線動能（路徑 A）"
# STO 封頂狀態之繁體中文顯示標籤（明確區分 DTE 雜訊／週內壓力／盤中暫定警示／確認硬封頂）
_STO_CAP_STATUS_LABEL: dict[str, str] = {
    "WEEKLY_PIN_NOISE": "週選釘住雜訊（DTE 0–2，非中線封頂）",
    "INTRAWEEK_PRESSURE": "週內壓力參考（DTE 3–4，非硬封頂）",
    "PROVISIONAL_CAP_WARNING": "盤中暫定封頂警示（不阻擋進場，待盤後與次日 OI 驗證）",
    "PENDING_NEXT_DAY_OI": "盤後仍為 STO，待次日開盤前 OI 增量驗證",
    "CONFIRMED_HARD_CAP": "兩階段確認硬封頂",
    "CLEARED": "已解除封頂警示",
}
# 通道 4 P0 緊急出場動作之繁體中文標題與預設紅字提示
_CH4_P0_ACTION_META: dict[str, tuple[str, str]] = {
    CH4_ACTION_BREAKEVEN_LOCK: (
        "通道 4 保本鎖定",
        "浮盈達標且達 +1R 或 1.0×ATR(1D)，將 STOP MARKET 上移至保本鎖定價（+0.2%）",
    ),
    CH4_ACTION_TIME_STOP: (
        "通道 4 T+3 時間停損",
        "通道 4 持有達 T+3 時間停損上限，立即市價全數出清轉泊 BOXX",
    ),
    CH4_ACTION_LIQUIDATE: (
        "通道 4 強制清倉",
        f"體制 C 或 30 日 MDD 觸及 −{abs(MDD_YELLOW_DD) * 100:.1f}% 強制清倉，立即市價全數出清轉泊 BOXX",
    ),
    CH4_ACTION_MACRO_FLATTEN: (
        "通道 4 總經前夕尾盤平倉",
        "總經 Tier-1 事件前最後正規尾盤未保本，立即市價全數出清轉泊 BOXX",
    ),
}
_BAD_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])[+-]?(nan|inf|infinity)(?![A-Za-z0-9_])", re.I
)


def _is_baseline(profile: RegimeRiskProfile) -> bool:
    return profile.name == REGIME_PROFILE_CONSERVATIVE.name


def _channel_label(channel: str, profile: RegimeRiskProfile) -> str:
    """通道顯示名稱；僅通道 4 的名目上限與持有天數隨參數組變動。"""
    if channel == "CH4" and not _is_baseline(profile):
        return (
            f"通道 4（<= {profile.ch4_max_nominal_pct:.1f}%"
            f"／T+{profile.ch4_max_hold_trading_days}）"
        )
    return _CHANNEL_LABEL.get(channel, channel)


def _ch4_p0_meta(
    action: str, profile: RegimeRiskProfile, guard_profile: RegimeRiskProfile
) -> Optional[tuple[str, str]]:
    """通道 4 P0 標題與紅字；時間停損依 profile，MDD 強平門檻依 guard_profile。"""
    if action == CH4_ACTION_TIME_STOP and not _is_baseline(profile):
        days = profile.ch4_max_hold_trading_days
        return (
            f"通道 4 T+{days} 時間停損",
            f"通道 4 持有達 T+{days} 時間停損上限，立即市價全數出清轉泊 BOXX",
        )
    meta = _CH4_P0_ACTION_META.get(action)
    if action == CH4_ACTION_LIQUIDATE and not _is_baseline(guard_profile):
        assert meta is not None
        line = abs(guard_profile.mdd_yellow_dd) * 100
        return (
            meta[0],
            f"體制 C 或 30 日 MDD 觸及 −{line:.1f}% 強制清倉，立即市價全數出清轉泊 BOXX",
        )
    return meta


class CardRefused(ValueError):
    """資料不合規而拒絕出卡（fail-closed）；程式錯誤（如 naive datetime）仍為一般 ValueError。"""


CardKind = Literal["P0", "P1_ENTRY", "P1_CC", "P2", "SCHEDULE"]


def _finite(value: Optional[float]) -> bool:
    return value is not None and math.isfinite(value)


def _valid_positive_price(value: Optional[float]) -> TypeGuard[float]:
    return (
        value is not None
        and not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
        and value > 0
    )


def _clean(text: str) -> str:
    """把自由文字中的 nan／inf 字樣換成明確的缺值文字。"""
    return _BAD_TOKEN_RE.sub(MISSING_TEXT, text)


def _money(value: Optional[float]) -> str:
    """價格格式 `$201.50`；缺值或非有限值為「缺值」。"""
    if value is None or not math.isfinite(value):
        return MISSING_TEXT
    return f"${value:,.2f}"


def _wall(value: Optional[float]) -> str:
    """牆位格式：整數價位不帶小數（`$200`），否則兩位小數。"""
    if value is None or not math.isfinite(value):
        return MISSING_TEXT
    if float(value).is_integer():
        return f"${value:,.0f}"
    return f"${value:,.2f}"


@dataclass(frozen=True)
class FundingInstruction:
    """資金調度：依籌資方案（現金、BOXX、SPY／QQQ）以限價買入標的。"""

    plan: EntryFundingPlan
    buy_shares: int
    limit_price: float


@dataclass(frozen=True)
class Tier2Compliance:
    """Tier 2 進場卡的額度與閘門附註；百分比皆為佔 NAV 百分點，不含本單。"""

    used_pct: float
    remaining_pct: float
    names: int
    max_names: int
    open_risk_pct: float
    max_risk_pct: float
    positive_periods: tuple[str, ...]
    warnings: tuple[str, ...] = ()
    flags: tuple[str, ...] = ()
    # 全帳戶個股槽位（不含本單）
    stock_slots: Optional[int] = None
    # 體制 B／遲滯警戒態：另列跨層未保本風險與留存舊 Tier 1 市值（皆為百分點，None 為未知）
    cross_tier: bool = False
    cross_tier_risk_pct: Optional[float] = None
    legacy_tier1_mv_pct: Optional[float] = None


@dataclass(frozen=True)
class ComplianceSnapshot:
    """合規檢核所需的帳戶現況。"""

    is_odd_lot: bool
    active_trades_today: int
    has_long_stopout_today: bool
    stage0_count: int
    rs_leader_count: int
    mdd_level: Optional[str] = None
    ch1_slots_used: Optional[int] = None
    ch1_slots_max: Optional[int] = None
    reserve_after_pct: Optional[float] = None
    boxx_floor_pct: Optional[float] = None  # 有值代表個股進場卡
    mid_price: bool = False
    regime_b_total_pct: Optional[float] = None
    ch2_count: Optional[int] = None
    ch3_count: Optional[int] = None
    ch4_count: int = 0
    cash_scenario: Optional[str] = None
    ch4_reserve_available: Optional[bool] = None
    hy_oas_state: Optional[HyOasState] = None
    # 有值代表 Tier 2 進場卡（附「體制 B 禁止加碼」，不列第 0 段與 RS 龍頭零股持有數）
    tier2: Optional[Tier2Compliance] = None
    # 主題／板塊現有權重（不含本單）；None 或豁免標的不列
    correlation: Optional[CorrelationRoom] = None


def correlation_parts(room: Optional[CorrelationRoom]) -> list[str]:
    """合規行的細分主題與板塊現有權重；無分類（含豁免標的）回傳空清單。"""
    if room is None or room.theme is None or room.sector is None:
        return []

    def pct(value: Optional[float]) -> str:
        if value is None or not math.isfinite(value):
            return MISSING_TEXT
        return f"{value * 100:.1f}%"

    return [
        f"細分主題 {display_name(room.theme)} {room.theme_count}/{MAX_SUBSECTOR_STOCKS}"
        f" 檔・{pct(room.theme_pct)}／{SUBSECTOR_MAX_PCT * 100:g}%"
        f"｜板塊 {display_name(room.sector)} {pct(room.sector_pct)}"
        f"／{SECTOR_MAX_PCT * 100:g}%"
    ]


def correlation_label(room: CorrelationRoom) -> str:
    """主題／板塊額度中較緊一側的瓶頸名稱。"""
    theme_pct, sector_pct = room.theme_pct, room.sector_pct
    if (
        theme_pct is not None
        and sector_pct is not None
        and SECTOR_MAX_PCT - sector_pct < SUBSECTOR_MAX_PCT - theme_pct
    ):
        return "GICS 大板塊剩餘額度"
    return "細分主題剩餘額度"


def buffer_note(decision: Optional[RegimeDecision]) -> Optional[str]:
    """各面板緩衝不一致而採最小值時的提示文字；否則 None。"""
    if decision is None or not decision.buffer_fail_safe_applied:
        return None
    return format_buffer_note(
        BufferResolution(
            decision.spx_buffer_pct, True, decision.panel_buffers, source="MIN"
        )
    )


def label_p1_buffer_note(
    card: P1CardPayload, decision: Optional[RegimeDecision]
) -> P1CardPayload:
    """把緩衝不一致提示放在進場卡首行（已含則不重複）。"""
    note = buffer_note(decision)
    if note is None or (card.red_line is not None and note in card.red_line):
        return card
    red_line = note if card.red_line is None else f"{note}｜{card.red_line}"
    return replace(card, red_line=red_line)


def _tier2_slot_part(tier2: Tier2Compliance) -> Optional[str]:
    if tier2.stock_slots is None:
        return None
    text = f"個股槽位 {tier2.stock_slots}/{MAX_STOCK_SLOTS}"
    if not tier2.cross_tier:
        return text

    def pct(value: Optional[float], spec: str) -> str:
        if value is None or not math.isfinite(value):
            return MISSING_TEXT
        return f"{format(value, spec)}%"

    return (
        f"{text}｜跨層 Open Risk {pct(tier2.cross_tier_risk_pct, '.2f')}"
        f"／{CROSS_TIER_OPEN_RISK_MAX_PCT * 100:.2f}%"
        f"｜留存舊 Tier 1 市值 {pct(tier2.legacy_tier1_mv_pct, '.1f')}"
        f"（上限 {LEGACY_TIER1_MV_MAX_PCT * 100:g}%）"
    )


def _tier2_parts(tier2: Tier2Compliance) -> list[str]:
    parts = [
        f"Tier 2 名目已用 {tier2.used_pct:.1f}%／剩餘 {tier2.remaining_pct:.1f}%"
        "（不含本單）",
        f"Tier 2 現有 {tier2.names}/{tier2.max_names} 檔",
        f"Tier 2 開放風險 {tier2.open_risk_pct:.2f}%／{tier2.max_risk_pct:.2f}%",
        f"正向週期 {'／'.join(tier2.positive_periods) or MISSING_TEXT}",
    ]
    slot_part = _tier2_slot_part(tier2)
    if slot_part is not None:
        parts.append(slot_part)
    parts.extend(_clean(text) for text in (*tier2.warnings, *tier2.flags))
    parts.append(TIER2_NO_PYRAMID_NOTE)
    return parts


@dataclass(frozen=True)
class P0CardPayload:
    """P0 緊急風控卡（紅色）；red_line 若有，為描述第一行。"""

    title: str
    red_line: Optional[str]
    lines: tuple[str, ...]
    footer: str
    kind: CardKind = "P0"

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": "P0",
            "title": self.title,
            "red_line": self.red_line,
            "lines": list(self.lines),
            "footer": self.footer,
        }


@dataclass(frozen=True)
class P1CardPayload:
    """P1 准入買點／CC 賣出卡；items 固定 6 項。"""

    title: str
    items: tuple[str, ...]
    red_line: Optional[str]
    footer: str
    kind: CardKind = "P1_ENTRY"

    def __post_init__(self) -> None:
        if len(self.items) != P1_ITEM_COUNT:
            raise ValueError(
                f"P1 卡必須恰有 {P1_ITEM_COUNT} 項，實際 {len(self.items)}"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": "P1",
            "kind": self.kind,
            "title": self.title,
            "items": list(self.items),
            "red_line": self.red_line,
            "footer": self.footer,
        }


@dataclass(frozen=True)
class P2CardPayload:
    """P2 逼近觀察卡（黃色，不下單）。"""

    title: str
    lines: tuple[str, ...]
    footer: str
    kind: CardKind = "P2"

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": "P2",
            "title": self.title,
            "lines": list(self.lines),
            "footer": self.footer,
        }


@dataclass(frozen=True)
class ScheduleCardPayload:
    """排程類卡片（如 BOXX 歸集）。"""

    title: str
    lines: tuple[str, ...]
    footer: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": "SCHEDULE",
            "title": self.title,
            "lines": list(self.lines),
            "footer": self.footer,
        }


def _compliance_line(
    compliance: ComplianceSnapshot,
    *,
    channel: Optional[str],
    premium_pct: Optional[float],
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
    limit_pct: Optional[float] = None,
    exempt_max_pain: bool = False,
) -> str:
    parts: list[str] = []
    tier2 = compliance.tier2
    if tier2 is not None:
        parts.append("Tier 2 禁開 CC / 禁開 -3x")
    elif channel == "CH4" or compliance.is_odd_lot:
        parts.append("零股禁開 CC / 禁開 -3x")
    else:
        parts.append("整股：可評估 CC")
    parts.append(
        f"熔斷 {compliance.active_trades_today}/{DAILY_CIRCUIT_BREAKER_MAX_TRADES}"
    )
    parts.append(f"情境 {compliance.cash_scenario or '未知'}")
    reserve = compliance.ch4_reserve_available
    reserve_text = "未知" if reserve is None else ("可用" if reserve else "已用")
    parts.append(f"通道 4 保留額度：{reserve_text}")
    parts.append(f"同日停損鎖：{compliance.has_long_stopout_today}")
    if tier2 is None:
        parts.append(
            f"第 0 段持有 {compliance.stage0_count}/{profile.stage0_max_tickers}"
        )
        parts.append(f"RS 龍頭零股持有 {compliance.rs_leader_count}/{RS_MAX_ACTIVE}")
    else:
        parts.extend(_tier2_parts(tier2))
    parts.extend(correlation_parts(compliance.correlation))
    if channel == "CH4" and not exempt_max_pain:
        parts.append(f"通道 4 持有 {compliance.ch4_count}/{CH4_MAX_ACTIVE}")
        limit = CH4_MAX_PAIN_MAX_DEVIATION_PCT if limit_pct is None else limit_pct
        if premium_pct is None or not math.isfinite(premium_pct):
            parts.append(f"Max Pain 偏離 {MISSING_TEXT}（≤{limit:.0f}% 無法判定）")
        else:
            verdict = "PASS" if premium_pct <= limit + MAX_PAIN_PREMIUM_EPS else "FAIL"
            parts.append(f"Max Pain 偏離 {premium_pct:+.1f}% (≤{limit:.0f}% {verdict})")
    elif (
        channel is not None
        and channel in MAX_PAIN_MAX_PREMIUM_PCT
        and not exempt_max_pain
    ):
        limit = MAX_PAIN_MAX_PREMIUM_PCT[channel] if limit_pct is None else limit_pct
        if premium_pct is None or not math.isfinite(premium_pct):
            parts.append(f"Max Pain 乖離 {MISSING_TEXT}（≤{limit:.0f}% 無法判定）")
        else:
            verdict = "PASS" if premium_pct <= limit + MAX_PAIN_PREMIUM_EPS else "FAIL"
            parts.append(f"Max Pain 乖離 {premium_pct:+.1f}% (≤{limit:.0f}% {verdict})")
    if channel == "CH1":
        label = MDD_LEVEL_LABELS.get(compliance.mdd_level or "", MISSING_TEXT)
        if compliance.mdd_level == STATE_YELLOW and not _is_baseline(profile):
            label = yellow_level_label(profile)
        parts.append(f"MDD 等級：{label}")
        used, slots_max = compliance.ch1_slots_used, compliance.ch1_slots_max
        if used is not None and slots_max is not None:
            parts.append(f"Tier 1 槽位 {used}/{slots_max}")
        if compliance.mid_price:
            parts.append(f"中價位效率標的（${MID_PRICE_MIN:.0f}–${MID_PRICE_MAX:.0f}）")
    total = compliance.regime_b_total_pct
    if (
        channel in ("STAGE0", "RS_LEADER")
        and total is not None
        and math.isfinite(total)
    ):
        ch2, ch3 = compliance.ch2_count or 0, compliance.ch3_count or 0
        if _is_baseline(profile):
            parts.append(
                regime_b_line(
                    total, ch2, profile.stage0_max_tickers, ch3, RS_MAX_ACTIVE
                )
            )
        else:
            parts.append(
                f"體制 B 雙軌曝險 {total:.1f}% / {profile.regime_b_max_total_pct:.0f}%"
                f"（第 0 段探針: {ch2}/{profile.stage0_max_tickers}"
                f"・RS 龍頭零股: {ch3}/{RS_MAX_ACTIVE}）"
            )
    if (
        compliance.hy_oas_state is not None
        and not compliance.hy_oas_state.data_available
    ):
        parts.append("HY OAS 資料不可用")
    elif compliance.hy_oas_state is not None:
        hy_state = compliance.hy_oas_state
        hy_items: list[str] = [f"HY OAS {tier_badge(hy_state.effective_tier)}"]
        if hy_state.pending_tier is not None and hy_state.consecutive_breach_days == 1:
            hy_items.append("連 1 日達標預警")
        if hy_state.hysteresis_locked:
            hy_items.append(
                f"恢復倒數 {hy_state.recovery_streak_days}/{RECOVERY_REQUIRED_DAYS} 日"
            )
        hy_items.append(format_hy_oas_metrics_summary(hy_state))
        parts.append(" / ".join(hy_items))
    parts.extend(
        entry_reserve_parts(
            compliance.reserve_after_pct,
            compliance.boxx_floor_pct,
            compliance.active_trades_today,
        )
    )
    return " ｜ ".join(parts)


def entry_reserve_parts(
    reserve_after_pct: Optional[float],
    boxx_floor_pct: Optional[float],
    active_trades_today: int,
) -> list[str]:
    """個股進場卡的資金水位與單日額度提示；無下限（非進場卡）回傳空清單。"""
    if boxx_floor_pct is None or not math.isfinite(boxx_floor_pct):
        return []
    after = (
        MISSING_TEXT
        if reserve_after_pct is None or not math.isfinite(reserve_after_pct)
        else f"{reserve_after_pct:.1f}%"
    )
    parts = [
        f"BOXX＋現金 {after}（下限 ≥ {boxx_floor_pct:.0f}%）",
        "整組計 1 筆主動交易",
    ]
    if active_trades_today > 0:
        parts.append("今日已有主動交易：請先更新持股與現金再下單")
    return parts


def _p1_stage_text(
    entry_kind: Optional[EntryKind], stage: Optional[int], stage1_shares: int = 30
) -> str:
    if entry_kind == "IPO_LIGHT_EVENT":
        return (
            f"新股輕倉事件例外（名目 ≤ {IPO_MAX_NOMINAL_PCT_NAV:.1f}% NAV"
            f"／風險 ≤ {IPO_MAX_RISK_PCT_NAV:.2f}% NAV）"
        )
    if entry_kind == "SLOW_BULL_EXEMPT":
        if stage != 1:
            raise CardRefused("慢牛豁免僅適用於第 1 段，拒絕出卡")
        return f"右側第一段慢牛豁免建倉（{stage1_shares} 股）"
    base = f"第 {stage} 段" if stage is not None else "階段未定"
    if entry_kind == "RETEST":
        return f"右側回踩舊 CallWall 限價切入（{base}）"
    return base


def _pin_inline(pin: Optional[PinNoiseResult]) -> str:
    """P1 微結構行的即期釘住附註；不適用／乾淨時為空字串。"""
    if pin is None:
        return ""
    if pin.status == "NOISE":
        monthly = (
            MISSING_TEXT
            if pin.monthly_expiry is None
            else pin.monthly_expiry.isoformat()
        )
        return f" ｜ Ex-Weekly 月線頂牆 {_wall(pin.ex_weekly_call_wall)}（{monthly}）"
    if pin.status == "UNKNOWN":
        return " ｜ 即期釘住資料未知"
    return ""


def _sto_cap_inline(status: Optional[str], strike: Optional[float]) -> str:
    """P1 微結構行的 STO 封頂狀態附註；未設定時為空字串。"""
    if status is None:
        return ""
    clean_status = _clean(status.strip())
    if not clean_status:
        return ""
    label = _STO_CAP_STATUS_LABEL.get(clean_status, clean_status)
    strike_text = (
        f" @ {_wall(strike)}"
        if strike is not None and math.isfinite(strike) and strike > 0
        else ""
    )
    return f" ｜ STO {clean_status}（{label}{strike_text}）"


def funding_sources_text(plan: EntryFundingPlan) -> str:
    """籌資來源文字：使用現金與各檔賣出股數；方案被拒或異常一律拒絕出卡。"""
    if not plan.ok:
        raise CardRefused("籌資方案被拒，拒絕出卡")
    if not math.isfinite(plan.cash_usd) or plan.cash_usd < 0:
        raise CardRefused("籌資現金金額無效，拒絕出卡")
    # 現金為零且有賣單時不列現金段
    cash_text = _money(plan.cash_usd)
    parts = [] if plan.sells and cash_text == _money(0.0) else [f"使用現金 {cash_text}"]
    for order in plan.sells:
        if order.side != "SELL" or order.shares <= 0:
            raise CardRefused("籌資賣單無效，拒絕出卡")
        parts.append(f"賣出 {order.symbol} {order.shares} 股")
    text = " ＋ ".join(parts)
    if plan.cc_locked:
        locked = "、".join(f"{symbol} {shares} 股" for symbol, shares in plan.cc_locked)
        text += f"（CC 鎖定或鎖定狀態未知：{locked}）"
    return text


def _funding_line(funding: FundingInstruction, symbol: str) -> str:
    if funding.buy_shares <= 0:
        raise CardRefused("資金調度股數無效，拒絕出卡")
    if not math.isfinite(funding.limit_price) or funding.limit_price <= 0:
        raise CardRefused("資金調度價格無效，拒絕出卡")
    return (
        f"{funding_sources_text(funding.plan)} → 限價買入 {symbol} "
        f"{funding.buy_shares} 股 @ {_money(funding.limit_price)}"
        "（下單後請先更新持股與現金）"
    )


def _build_tier2_card(
    evaluation: EntryEvaluation,
    *,
    kind_label: str,
    entry: float,
    stop: float,
    generated_at: datetime,
    funding: FundingInstruction,
    compliance: ComplianceSnapshot,
    nav: float,
) -> P1CardPayload:
    """Tier 2 版面：不以末日牆計停利、不列 Max Pain 與 Tier 1 槽位。"""
    ema_21 = evaluation.ema_21
    if compliance.tier2 is None or not _valid_positive_price(ema_21):
        raise CardRefused("Tier 2 額度資訊或 21 EMA 缺失，拒絕出卡")
    symbol = evaluation.symbol
    shares = evaluation.target_shares
    dist_pct = (entry - stop) / entry * 100.0
    basis = f"／{_clean(evaluation.risk_basis)}" if evaluation.risk_basis else ""
    loss_usd = (entry - stop) * shares
    loss_pct = evaluation.max_loss_pct_nav
    if loss_pct is None or not math.isfinite(loss_pct):
        if not (math.isfinite(nav) and nav > 0):
            raise CardRefused("總資產未知，無法計算最大止損佔比，拒絕出卡")
        loss_pct = max_loss_pct_of_nav(shares, entry, stop, nav)
    items = (
        f"{symbol}｜{kind_label}｜{evaluation.priority}｜買入 {shares} 股",
        _funding_line(funding, symbol),
        f"成交後 {STOP_PLACEMENT_SECONDS} 秒內掛 STOP MARKET（GTC_90） @ {_money(stop)}"
        f"（距離 −{dist_pct:.2f}%{basis}） ｜ {TIER2_REGISTRATION_NOTE}",
        "R/R 不適用（不以末日牆計停利）"
        f" ｜ 單筆最大止損 {_money(loss_usd)} ({loss_pct:.2f}%)",
        _compliance_line(compliance, channel=None, premium_pct=None),
        f"現價 {_money(entry)} / 停損價 {_money(stop)} / 21 EMA {_money(ema_21)}",
    )
    return P1CardPayload(
        title=f"[P1 准入買點] {symbol}",
        items=items,
        red_line=None,
        footer=format_utc8(generated_at),
    )


def build_p1_card(
    evaluation: EntryEvaluation,
    *,
    generated_at: datetime,
    funding: FundingInstruction,
    compliance: ComplianceSnapshot,
    nav: float,
    is_add_on: bool,
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
    guard_profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
) -> P1CardPayload:
    """組裝 P1 准入買點卡（固定 6 項）。

    Raises:
        CardRefused: 非 ENTRY、priority 非 P1、進場價／停損價缺失或不合理、
            目標股數非正、資金調度無效，或 funding.buy_shares 與
            evaluation.target_shares 不一致。
    """
    if evaluation.status != "ENTRY":
        raise CardRefused(f"僅 ENTRY 評估可出 P1 卡，實際為 {evaluation.status}")
    entry = evaluation.entry_price
    stop = evaluation.stop_price
    if (
        entry is None
        or stop is None
        or not (math.isfinite(entry) and math.isfinite(stop))
    ):
        raise CardRefused("進場價或停損價缺失，拒絕出卡")
    if entry <= 0 or stop <= 0 or stop >= entry:
        raise CardRefused("停損價必須為正且低於進場價，拒絕出卡")
    if evaluation.target_shares <= 0:
        raise CardRefused("目標股數必須為正，拒絕出卡")

    symbol = evaluation.symbol
    is_ch4 = evaluation.channel == "CH4"
    is_ipo_event = evaluation.entry_kind == "IPO_LIGHT_EVENT"
    if is_ch4 and evaluation.ch4_reduced_sizing:
        eff_nominal = min(profile.ch4_max_nominal_pct, CH4_DEEP_B_MAX_NOMINAL_PCT)
        channel_label = (
            f"通道 4（<= {eff_nominal:.1f}%／T+{profile.ch4_max_hold_trading_days}）"
        )
    else:
        channel_label = _channel_label(evaluation.channel, profile)
    if evaluation.priority != "P1":
        raise CardRefused(f"P1 卡要求 priority 為 P1，實際為 {evaluation.priority}")
    if funding.buy_shares != evaluation.target_shares:
        raise CardRefused(
            f"資金調度買入股數 {funding.buy_shares} 與目標股數 "
            f"{evaluation.target_shares} 不一致，拒絕出卡"
        )
    priority = evaluation.priority
    tier2_label = _TIER2_KIND_LABEL.get(evaluation.entry_kind or "")
    if tier2_label is not None:
        return _build_tier2_card(
            evaluation,
            kind_label=tier2_label,
            entry=entry,
            stop=stop,
            generated_at=generated_at,
            funding=funding,
            compliance=compliance,
            nav=nav,
        )
    if is_ch4:
        bridge_suffix = "｜[高價龍頭跨通道銜接]" if evaluation.high_price_bridge else ""
        item1 = (
            f"{symbol}｜{channel_label}｜{priority}｜"
            f"買入 {evaluation.target_shares} 股{bridge_suffix}"
        )
    elif evaluation.channel == "STAGE0" or (
        evaluation.channel == "RS_LEADER" and evaluation.stage is None
    ):
        # 通道名稱已含段位（STAGE0）或無段位（RS Leader），不另列段位
        item1 = (
            f"{symbol}｜{channel_label}｜{priority}｜買入 {evaluation.target_shares} 股"
        )
    else:
        stage_text = _p1_stage_text(
            evaluation.entry_kind,
            evaluation.stage,
            (
                # 已套用股數上限時，慢牛豁免文字顯示實際建議股數
                evaluation.target_shares
                if evaluation.sizing_note is not None
                else profile.ch1_yellow_stage1_shares
                if compliance.mdd_level == STATE_YELLOW
                else profile.ch1_stage_shares[0]
            ),
        )
        item1 = (
            f"{symbol}｜{channel_label}｜{stage_text}｜{priority}｜"
            f"買入 {evaluation.target_shares} 股"
        )

    item2 = _funding_line(funding, symbol)

    dist_pct = (entry - stop) / entry * 100.0
    basis = f"／{_clean(evaluation.risk_basis)}" if evaluation.risk_basis else ""
    if is_ch4:
        item3 = (
            f"成交後 {STOP_PLACEMENT_SECONDS} 秒內掛 STOP MARKET @ {_money(stop)}"
            f"（距離 −{dist_pct:.2f}%｜停損寬度 <= {CH4_MAX_STOP_WIDTH_PCT:.1f}%{basis}）"
        )
    else:
        item3 = (
            f"成交後 {STOP_PLACEMENT_SECONDS} 秒內掛 STOP MARKET @ {_money(stop)}"
            f"（距離 −{dist_pct:.2f}%{basis}）"
        )

    loss_usd = (entry - stop) * evaluation.target_shares
    if evaluation.max_loss_pct_nav is not None and math.isfinite(
        evaluation.max_loss_pct_nav
    ):
        loss_pct: Optional[float] = evaluation.max_loss_pct_nav
    elif math.isfinite(nav) and nav > 0:
        loss_pct = max_loss_pct_of_nav(evaluation.target_shares, entry, stop, nav)
    else:
        loss_pct = None
    if loss_pct is None and evaluation.entry_kind == "SLOW_BULL_EXEMPT":
        raise CardRefused(
            "慢牛豁免 P1 必須顯示最大止損佔總資產比例，總資產未知，拒絕出卡"
        )
    if loss_pct is None and is_ipo_event:
        raise CardRefused(
            "新股輕倉事件例外 P1 必須顯示最大止損佔總資產比例，總資產未知，拒絕出卡"
        )
    pct_text = MISSING_TEXT if loss_pct is None else f"{loss_pct:.2f}%"
    rr = evaluation.rr
    rr_text = (
        f"R/R = {rr:.2f} : 1"
        if rr is not None and math.isfinite(rr)
        else f"R/R {MISSING_TEXT}"
    )
    if is_ch4:
        gap_notional = evaluation.target_shares * entry
        gap_pct = gap_shock_loss_pct_of_nav(gap_notional, nav)
        gap_text = MISSING_TEXT if gap_pct is None else f"{gap_pct:.2f}%"
        eff_max_loss = (
            min(profile.ch4_max_loss_pct_nav, CH4_DEEP_B_MAX_LOSS_PCT_NAV)
            if evaluation.ch4_reduced_sizing
            else profile.ch4_max_loss_pct_nav
        )
        item4 = (
            f"{rr_text} ｜ 單筆最大止損 {_money(loss_usd)} "
            f"({pct_text}，上限 <= {eff_max_loss:.2f}% NAV)"
            f" ｜ −{CH4_GAP_SHOCK_PCT:.0f}% 跳空損失 {_money(gap_notional * CH4_GAP_SHOCK_PCT / 100.0)}"
            f"（{gap_text} NAV）"
        )
    elif is_ipo_event:
        item4 = (
            f"{rr_text} ｜ 單筆最大止損 {_money(loss_usd)} "
            f"({pct_text}，上限 <= {IPO_MAX_RISK_PCT_NAV:.2f}% NAV)"
        )
    else:
        item4 = f"{rr_text} ｜ 單筆最大止損 {_money(loss_usd)} ({pct_text})"

    if evaluation.sizing_note is not None:
        item4 += f" ｜ {_clean(evaluation.sizing_note)}"

    item5 = _compliance_line(
        compliance,
        channel=evaluation.channel,
        premium_pct=evaluation.max_pain_premium_pct,
        profile=profile,
        limit_pct=evaluation.max_pain_limit_pct,
        exempt_max_pain=is_ipo_event,
    )
    tag = _ENTRY_KIND_TAG.get(evaluation.entry_kind or "")
    if isinstance(evaluation, Ch4Evaluation) and evaluation.momentum_path_a:
        tag = _CH4_PATH_A_TAG
    if tag is not None:
        item5 += f" ｜ {tag}"
    if is_ch4:
        if evaluation.ch4_reduced_sizing:
            item5 += " ｜ 體制 B 深負減半額度"
        if evaluation.high_price_bridge:
            item5 += " ｜ [高價龍頭跨通道銜接]"
        deadline = (evaluation.macro_close_deadline_utc8 or "").strip()
        if deadline:
            item5 += f" ｜ 總經尾盤淨空截止 {_clean(deadline)}"

    if is_ch4 or is_ipo_event:
        micro = [
            f"現價 {_money(entry)}",
            f"Session VWAP {_money(evaluation.session_vwap)}",
            f"上檔壓力牆 {_wall(evaluation.new_call_wall)}",
        ]
    elif (
        evaluation.channel == "STAGE0"
        and evaluation.breakout_wall is None
        and evaluation.new_call_wall is None
    ):
        micro = [
            f"現價 {_money(entry)}",
            f"停損價 {_money(stop)}",
        ]
        if (
            evaluation.reward_per_share is not None
            and math.isfinite(evaluation.reward_per_share)
            and evaluation.reward_per_share > 0
        ):
            micro.append(f"反彈目標 {_money(entry + evaluation.reward_per_share)}")
        if (
            evaluation.session_vwap is not None
            and math.isfinite(evaluation.session_vwap)
            and evaluation.session_vwap > 0
        ):
            micro.append(f"Session VWAP {_money(evaluation.session_vwap)}")
    else:
        micro = [
            f"現價 {_money(entry)}",
            f"原突破牆 {_wall(evaluation.breakout_wall)}",
            f"新頂牆 {_wall(evaluation.new_call_wall)}",
        ]
    item6 = " / ".join(micro)
    if _finite(evaluation.breakout_wall):
        item6 += f" ｜ 尾盤防守線鎖定 {_wall(evaluation.breakout_wall)}"
    item6 += _pin_inline(evaluation.pin_noise)
    item6 += _sto_cap_inline(evaluation.sto_cap_status, evaluation.sto_cap_strike)
    if is_add_on:
        item6 += f" ｜ {ADD_ON_STOP_NOTE}"

    return P1CardPayload(
        title=f"[P1 准入買點] {symbol}",
        items=(item1, item2, item3, item4, item5, item6),
        red_line=None,
        footer=format_utc8(generated_at),
    )


def label_p1_wall_basis(
    card: P1CardPayload, wall_basis: Optional[str]
) -> P1CardPayload:
    """在 P1／CC 賣出卡註明 R/R 與牆距所用的牆位基準（DTE>=5 CallWall）。

    進場卡同時把微結構行的近月牆改標「近月新頂牆」，避免與目標牆混淆。
    `wall_basis` 為 None 時原樣回傳。
    """
    if wall_basis is None:
        return card
    items = list(card.items)
    if card.kind == "P1_CC":
        items[5] += f" ｜ 牆位基準：{_clean(wall_basis)}"
    else:
        items[3] += f" ｜ 目標牆基準：{_clean(wall_basis)}"
        items[5] = items[5].replace("新頂牆 ", "近月新頂牆 ")
    return replace(card, items=tuple(items))


def label_p2_wall_basis(
    card: P2CardPayload, wall_basis: Optional[str]
) -> P2CardPayload:
    """在 Tier 1 P2 觀察卡註明目標牆基準；回踩埋伏的「新 CallWall」改標 DTE≥5。"""
    if wall_basis is None:
        return card
    lines = tuple(
        line.replace("距新 CallWall ", "距 DTE≥5 CallWall ") for line in card.lines
    )
    return replace(card, lines=(*lines, f"目標牆基準：{_clean(wall_basis)}"))


def build_cc_sell_card(
    decision: ExitDecision,
    *,
    generated_at: datetime,
    compliance: ComplianceSnapshot,
    spot: float,
    call_wall: Optional[float],
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
    guard_profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
) -> P1CardPayload:
    """組裝 P1 CC 賣出卡；紅字取自決策的 `red_line`，缺值時退回先撤該批百股停損單。

    欄位為 CC 專屬六項（標的與動作／原因／先撤停損／備註／合規檢核／微結構），
    與 P1 進場卡的六項不同（Lead 已接受此偏離）。

    Raises:
        CardRefused: 決策不可執行、priority 非 P1、動作非 CC_SELL、零股、或現價無效。
    """
    if not decision.should_act or decision.priority != "P1":
        raise CardRefused("CC 賣出卡要求 should_act 為真且 priority 為 P1")
    if decision.action != "CC_SELL":
        raise CardRefused(f"動作 {decision.action} 不是 CC 賣出，拒絕出卡")
    if compliance.is_odd_lot:
        raise CardRefused("零股禁開 CC，拒絕出卡")
    if not math.isfinite(spot) or spot <= 0:
        raise CardRefused("現價無效，拒絕出卡")
    reasons = "；".join(_clean(r) for r in decision.reasons) or "無補充原因"
    notes = "；".join(_clean(n) for n in decision.notes)
    item1 = f"{decision.symbol}｜動作：{_clean(decision.action)}｜{decision.priority}"
    item2 = f"原因：{reasons}"
    item3 = f"{CC_CANCEL_STOP_LINE}，再賣出該批百股的 Covered Call"
    item4 = f"備註：{notes}" if notes else "備註：無"
    item5 = _compliance_line(
        compliance, channel=None, premium_pct=None, profile=profile
    )
    item6 = f"現價 {_money(spot)} / Call 牆 {_wall(call_wall)}"
    return P1CardPayload(
        title=f"[P1 CC 賣出] {decision.symbol}",
        items=(item1, item2, item3, item4, item5, item6),
        red_line=(
            _clean(decision.red_line) if decision.red_line else CC_CANCEL_STOP_LINE
        ),
        footer=format_utc8(generated_at),
        kind="P1_CC",
    )


def build_p0_card(
    decision: ExitDecision,
    generated_at: datetime,
    *,
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
    guard_profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
) -> P0CardPayload:
    """組裝 P0 緊急風控卡；red_line（若有）置於首行，其後為原因與備註。

    Raises:
        CardRefused: should_act 非真或 priority 非 P0。
    """
    if not decision.should_act or decision.priority != "P0":
        raise CardRefused("P0 卡要求 should_act 為真且 priority 為 P0")
    ch4_meta = _ch4_p0_meta(decision.action, profile, guard_profile)
    action_label = ch4_meta[0] if ch4_meta is not None else _clean(decision.action)
    if decision.red_line:
        red_line: Optional[str] = _clean(decision.red_line)
    elif ch4_meta is not None:
        red_line = ch4_meta[1]
    else:
        red_line = None
    lines = tuple(_clean(t) for t in (*decision.reasons, *decision.notes))
    return P0CardPayload(
        title=f"[P0 緊急風控] {decision.symbol}｜{action_label}",
        red_line=red_line,
        lines=lines,
        footer=format_utc8(generated_at),
    )


_STOPOUT_RED_LINE: str = (
    "今日已暫停所有新倉、加碼與 −3x 反向 ETF 買進"
    "（次一交易日 09:30 ET（冬令 22:30／夏令 21:30 UTC+8）開盤重置）"
)
_STOPOUT_LOCK_LINE: str = "同日停損鎖已啟用：Tier 1／第 0 段探針／RS 龍頭零股／通道 4 新倉與加碼推播暫停，−3x 反向 ETF 買進鎖定"
_STOPOUT_EXIT_LINE: str = "出場、停損預警與排程執行卡照常推送"
_STOPOUT_HOLDING_GONE_LINE: str = (
    "帳上已無此持股：若為已成交的舊委託，請以 /remove_order 刪除，"
    "否則每個交易日都會再次鎖定新倉"
)


def build_long_stopout_card(
    symbol: str,
    last_price: Optional[float],
    stop_price: Optional[float],
    generated_at: datetime,
    *,
    holding_gone: bool = False,
) -> P0CardPayload:
    """多頭停損觸價的 P0 卡；缺價格仍出卡（以「缺值」呈現）。

    Raises:
        CardRefused: symbol 為空。
    """
    sym = symbol.strip().upper()
    if not sym:
        raise CardRefused("停損卡要求標的代號")
    lines = [
        f"現價 {_money(last_price)} 已觸及停損 {_money(stop_price)}（STOP 委託）",
        "請至券商確認停損成交，並以 /edit_holding 或 /remove_holding 更新持倉",
        _STOPOUT_LOCK_LINE,
        _STOPOUT_EXIT_LINE,
    ]
    if holding_gone:
        lines.append(_STOPOUT_HOLDING_GONE_LINE)
    return P0CardPayload(
        title=f"[P0 緊急風控] {sym}｜多頭停損觸價（防雙巴鎖）",
        red_line=_STOPOUT_RED_LINE,
        lines=tuple(lines),
        footer=format_utc8(generated_at),
    )


def build_long_stopout_lock_card(generated_at: datetime) -> P0CardPayload:
    """停損鎖已啟用的通用 P0 卡（不含標的與價格）。"""
    return P0CardPayload(
        title="[P0 緊急風控] 多頭停損鎖已啟用（防雙巴鎖）",
        red_line=_STOPOUT_RED_LINE,
        lines=("今日已偵測到多單停損觸價", _STOPOUT_LOCK_LINE, _STOPOUT_EXIT_LINE),
        footer=format_utc8(generated_at),
    )


def build_regime_c_card(
    branch: str,
    lines: Sequence[str],
    red_line: Optional[str],
    generated_at: datetime,
    *,
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
    guard_profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
) -> P0CardPayload:
    """組裝體制 C 的 P0 卡；只吃基本型別，紅字置於首行。"""
    return P0CardPayload(
        title=f"[P0 緊急風控] 體制 C｜{_clean(branch)}",
        red_line=_clean(red_line) if red_line else None,
        lines=tuple(_clean(t) for t in lines),
        footer=format_utc8(generated_at),
    )


def _pct(value: Optional[float], spec: str) -> str:
    """百分比格式；缺值或非有限值為「缺值」。"""
    if value is None or not math.isfinite(value):
        return MISSING_TEXT
    return f"{value:{spec}}%"


def _share_pct(value: Optional[float]) -> str:
    """0–1 占比轉百分比；缺值或非有限值為「缺值」。"""
    return _pct(None if value is None else value * 100.0, ".1f")


def _retest_ambush_lines(
    symbol: str, stage_text: str, plan: RetestPlan
) -> tuple[str, ...]:
    prices = (plan.floor, plan.prev_call_wall, plan.failure_line)
    if not all(math.isfinite(v) and v > 0 for v in prices):
        raise CardRefused("回踩限價區或支撐失效線缺失，拒絕出卡")
    if not (math.isfinite(plan.rr) and math.isfinite(plan.threshold)):
        raise CardRefused("回踩預估 R/R 或門檻缺失，拒絕出卡")
    if plan.floor > plan.prev_call_wall:
        raise CardRefused("回踩限價區下緣不可高於舊 CallWall，拒絕出卡")
    if plan.failure_line >= plan.floor:
        raise CardRefused("支撐失效線必須低於回踩限價區下緣，拒絕出卡")
    if plan.rr < plan.threshold - _EPS:
        raise CardRefused("回踩預估 R/R 低於門檻，拒絕出卡")
    return (
        f"{symbol}｜Tier 1｜{stage_text}｜回踩埋伏預熱（不追高）",
        f"回踩建議限價區 {_money(plan.floor)}–{_money(plan.prev_call_wall)}"
        f"（預估 R/R {plan.rr:.2f}，門檻 {plan.threshold:.2f}）",
        f"預估回踩後距新 CallWall {_wall(plan.current_call_wall)} "
        f"空間 {_pct(plan.upside_pct, '+.2f')}",
        f"支撐失效線 {_money(plan.failure_line)}（跌破即取消埋伏）",
        "價格實質回踩進入區間且未破失效線、重算 R/R 達標後，"
        "升級 P1「右側回踩舊 CallWall 限價切入」",
    )


def _pin_noise_lines(
    symbol: str, stage_text: str, pin: PinNoiseResult
) -> tuple[str, ...]:
    dte = MISSING_TEXT if pin.weekly_dte is None else str(pin.weekly_dte)
    monthly = (
        MISSING_TEXT if pin.monthly_expiry is None else pin.monthly_expiry.isoformat()
    )
    return (
        f"{symbol}｜Tier 1｜{stage_text}｜即期週選釘住觀察（阻擋追高）",
        f"當週即期 CallWall {_wall(pin.weekly_call_wall)}（DTE {dte}｜"
        f"OI 佔比 {_share_pct(pin.weekly_oi_share)}｜"
        f"GEX 佔比 {_share_pct(pin.weekly_gex_share)}）",
        f"剔除週選後月線真實 CallWall {_wall(pin.ex_weekly_call_wall)}"
        f"（空間 {_pct(pin.ex_weekly_upside_pct, '+.2f')}｜目標月線 {monthly}）",
        "週五即期釘住雜訊 → 已列入下週一 OpEx 後重估",
    )


def _sto_provisional_cap_lines(
    evaluation: EntryEvaluation, profile: RegimeRiskProfile
) -> tuple[str, ...]:
    channel_label = _channel_label(evaluation.channel, profile)
    strike_line = (
        "盤中偵測上方履約價出現 STO Call 賣方壓制訊號"
        if evaluation.sto_cap_strike is None
        else f"盤中偵測履約價 {_wall(evaluation.sto_cap_strike)} 出現 STO Call 賣方壓制訊號"
    )
    lines: list[str] = [
        f"{evaluation.symbol}｜{channel_label}｜PROVISIONAL_CAP_WARNING（盤中 STO 暫定封頂警示）",
        strike_line,
        "不直接阻擋當下進場：待盤後（16:15 ET，冬令 05:15／夏令 04:15 UTC+8）方向確認及次日開盤前 OI 增量兩階段驗證",
    ]
    extra = evaluation.notes or evaluation.reasons
    lines.extend(_clean(t) for t in extra)
    return tuple(lines)


def build_p2_card(
    evaluation: EntryEvaluation,
    generated_at: datetime,
    *,
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
    guard_profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
) -> P2CardPayload:
    """組裝 P2 觀察卡（不下單）。

    watch_kind 為回踩埋伏／即期釘住／盤中 STO 暫時壓制警示時輸出專屬版面；
    否則為逼近觀察，文字取自 notes，缺則退回 reasons。

    Raises:
        CardRefused: status 非 WATCH、回踩埋伏缺少計畫或關鍵數值、
            釘住觀察缺少 NOISE 判定，或 STO 暫時壓制警示帶入衝突狀態。
    """
    if evaluation.status != "WATCH":
        raise CardRefused(f"P2 卡要求 status 為 WATCH，實際為 {evaluation.status}")
    symbol = evaluation.symbol
    stage_text = (
        f"第 {evaluation.stage} 段" if evaluation.stage is not None else "階段未定"
    )
    if evaluation.watch_kind == "RETEST_AMBUSH":
        if evaluation.retest is None:
            raise CardRefused("回踩埋伏卡缺少回踩計畫，拒絕出卡")
        title = f"[P2 回踩埋伏預熱] {symbol}"
        lines = _retest_ambush_lines(symbol, stage_text, evaluation.retest)
    elif evaluation.watch_kind == "PIN_NOISE":
        pin = evaluation.pin_noise
        if pin is None or not pin.is_weekly_pin_noise:
            raise CardRefused("即期釘住觀察卡要求釘住判定為 NOISE，拒絕出卡")
        title = f"[P2 即期週選釘住觀察] {symbol}"
        lines = _pin_noise_lines(symbol, stage_text, pin)
    elif evaluation.watch_kind == "STO_PROVISIONAL_CAP":
        if evaluation.sto_cap_status not in (None, "PROVISIONAL_CAP_WARNING"):
            raise CardRefused(
                f"盤中 STO 暫時壓制警示卡不支援狀態 {evaluation.sto_cap_status}，拒絕出卡"
            )
        title = f"[P2 盤中 STO 暫時壓制警示] {symbol}"
        lines = _sto_provisional_cap_lines(evaluation, profile)
    else:
        title = f"[P2 逼近觀察] {symbol}"
        source = evaluation.notes or evaluation.reasons
        lines = tuple(_clean(t) for t in source) or ("無補充說明",)
    return P2CardPayload(title=title, lines=lines, footer=format_utc8(generated_at))


def build_preflip_watch_card(
    symbol: str,
    hit: PreFlipHit,
    spot: float,
    flip: float,
    generated_at: datetime,
) -> P2CardPayload:
    """組裝「蓄力強勢股觀察」P2 卡（Gamma Flip 前哨，僅觀察排序、不下單）。

    Raises:
        CardRefused: 現價或有效 Gamma Flip 缺失或非有限值。
    """
    if not (math.isfinite(spot) and math.isfinite(flip)):
        raise CardRefused("現價或有效 Gamma Flip 缺失，拒絕出卡")
    if not (math.isfinite(hit.dist_pct) and math.isfinite(hit.d_momentum)):
        raise CardRefused("前哨距離或日線動能缺失，拒絕出卡")
    return P2CardPayload(
        title=f"[P2 蓄力強勢股觀察] {symbol.upper()}",
        lines=(
            f"現價 {_money(spot)} 位於有效 Gamma Flip {_money(flip)} "
            f"下方 {hit.dist_pct:.2f}%（< 1.5%）",
            f"日線動能 D = {hit.d_momentum:+.1f}（> +20）",
            "供通道 4 路徑 B 追蹤：站上 Flip 且 65m > 0、15m > 0、"
            "現價 ≥ Session VWAP 後，依通道 4 既有閘門評估",
            "僅觀察排序，不放寬任何進場或停損門檻，不下單",
        ),
        footer=format_utc8(generated_at),
    )


@dataclass(frozen=True)
class StopOrderSummary:
    """使用者對單一標的登記的停損類委託摘要（供保本提醒卡如實描述，不代表有效保護）。"""

    has_sell_stop: bool = False
    max_sell_stop: Optional[float] = None  # 僅 SELL 委託；追蹤停損無觸發價不計
    has_sell_trailing: bool = False
    has_buy_stop: bool = False


def build_breakeven_reminder_card(
    symbol: str,
    *,
    shares: Optional[float],
    avg_cost: Optional[float],
    spot: Optional[float],
    stop_price: Optional[float],
    registered_stop: Optional[float],
    orders: StopOrderSummary,
    pending_add_on: bool,
    generated_at: datetime,
) -> P2CardPayload:
    """組裝「停損上移至保本價」P2 提醒卡（保護性建議、不下單）。

    `registered_stop` 是涵蓋全部股數的有效 STOP MARKET；None 不代表沒有任何停損單，
    其他委託由 `orders` 描述。有高於保本價的賣出停損或任一追蹤停損時，指示改為
    只上移較低者，不得要求撤舊單（避免以較低停損取代較高停損）。

    Raises:
        CardRefused: 標的為空、股數／均價／現價／建議停損價缺失或非正值、沒有浮盈、
            建議停損價不低於現價，或已登記停損價無效。
    """
    sym = symbol.strip().upper()
    if not sym:
        raise CardRefused("保本提醒卡要求標的代號")
    if not (
        _valid_positive_price(shares)
        and _valid_positive_price(avg_cost)
        and _valid_positive_price(spot)
        and _valid_positive_price(stop_price)
    ):
        raise CardRefused("保本提醒卡的股數、均價、現價或停損價缺失，拒絕出卡")
    if not (avg_cost < spot and stop_price < spot):
        raise CardRefused("保本提醒卡要求現價高於均價與建議停損價，拒絕出卡")
    if registered_stop is not None and not _valid_positive_price(registered_stop):
        raise CardRefused("已登記停損價無效，拒絕出卡")

    gain_usd = (spot - avg_cost) * shares
    gain_pct = (spot - avg_cost) / avg_cost * 100.0
    if registered_stop is not None:
        status = (
            f"目前涵蓋全部股數的 STOP MARKET {_money(registered_stop)} "
            "低於保本價（均價 ×1.002）"
        )
    elif orders.has_sell_stop:
        status = (
            "已登記停損類委託，但沒有單張涵蓋全部股數且有效的 STOP MARKET（GTC_90）"
            "（股數不足、分拆掛單、類型或效期不符）"
        )
    else:
        status = "系統查無此標的的賣出停損類委託登記"
        if orders.has_buy_stop:
            status += "（另有停損類委託的登記方向為 BUY，不視為保護，請確認方向）"
    higher = (
        _valid_positive_price(orders.max_sell_stop)
        and orders.max_sell_stop > stop_price + _EPS
    )
    lines = [
        f"{sym}｜持股 {shares:g} 股｜均價 {_money(avg_cost)}",
        f"現價 {_money(spot)}｜未實現獲利 {_money(gain_usd)}（{gain_pct:+.2f}%）",
        status,
    ]
    if higher:
        lines.append(
            f"既有賣出停損最高停損價 {_money(orders.max_sell_stop)} 高於保本價："
            "請勿下調既有保護"
        )
    if orders.has_sell_trailing:
        lines.append(
            "另有賣出追蹤停損委託，系統無法得知其目前停損價位，請勿以更低的停損取代"
        )
    if higher or orders.has_sell_trailing:
        lines.extend(
            (
                f"低於 {_money(stop_price)} 的停損請上移至 {_money(stop_price)}"
                "（均價 ×1.002 保本價）；已高於此價者維持原價",
                f"全部股數以單張 STOP MARKET（GTC_90，不低於 {_money(stop_price)}，且不低於現有各停損）"
                "登記於系統後，即符合浮盈金字塔加碼條件 1",
            )
        )
    else:
        lines.extend(
            (
                f"停損請上移至 {_money(stop_price)}（均價 ×1.002 保本價）",
                "先撤舊單，再掛涵蓋全部股數的 STOP MARKET（GTC_90）並於系統登記",
                "上移後即符合浮盈金字塔加碼條件 1",
            )
        )
    if pending_add_on:
        lines.append("若已依加碼卡掛單，請以加碼卡的股數與停損為準")
    return P2CardPayload(
        title=f"[P2 保本停損上移提醒] {sym}",
        lines=tuple(lines),
        footer=format_utc8(generated_at),
    )


def build_schedule_card(
    title: str,
    lines: Sequence[str],
    generated_at: datetime,
    *,
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
    guard_profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
) -> ScheduleCardPayload:
    """組裝排程卡，例如「[排程] BOXX 歸集」。"""
    return ScheduleCardPayload(
        title=_clean(title),
        lines=tuple(_clean(t) for t in lines),
        footer=format_utc8(generated_at),
    )


def build_ch4_trailing_stop_card(
    result: Ch4TrailingStopResult,
    now_et: datetime,
    *,
    current_stop_price: Optional[float] = None,
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
) -> ScheduleCardPayload:
    """組裝盤後「移動止盈線更新」排程卡（通道 4 已鎖保本後上移至 10MA／近端支撐）。

    Raises:
        ValueError: `now_et` 為 naive datetime（沿用卡片共通規範）。
        CardRefused: 標的為空、未觸發上移、或價格／指標欄位含 NaN／inf／非正值。
    """
    footer = format_utc8(now_et)
    sym = result.decision.symbol.strip().upper()
    if not sym:
        raise CardRefused("移動止盈更新卡要求標的代號")
    if (
        not result.decision.should_act
        or not result.raised
        or result.decision.action != CH4_ACTION_TRAILING_STOP
    ):
        raise CardRefused("通道 4 移動止盈未觸發上移，拒絕出卡")
    if not _valid_positive_price(result.suggested_stop_price):
        raise CardRefused("建議移動止盈價缺失或無效，拒絕出卡")

    for label, val in (
        ("10MA", result.sma_10),
        ("Session VWAP", result.session_vwap),
        ("近端支撐", result.near_support),
        ("目前停損價", current_stop_price),
    ):
        if val is not None and not _valid_positive_price(val):
            raise CardRefused(f"{label} 數值無效，拒絕出卡")

    if (
        current_stop_price is not None
        and result.suggested_stop_price <= current_stop_price + _EPS
    ):
        raise CardRefused("移動止盈目標價未高於目前停損價，拒絕出卡")

    max_days = profile.ch4_max_hold_trading_days
    current_stop_text = (
        _money(current_stop_price) if current_stop_price is not None else "未設定"
    )
    suggested_price = result.suggested_stop_price
    lines: list[str] = [
        f"STOP MARKET 移動止盈線：{current_stop_text} → {_money(suggested_price)}（建議掛單：STOP MARKET {suggested_price:.2f}）",
        f"最新 10MA：{_money(result.sma_10)}｜短線參考 Session VWAP：{_money(result.session_vwap)}",
    ]
    if result.near_support is not None:
        lines.append(f"近端支撐參考：{_money(result.near_support)}")
    lines.append(f"保本鎖已成立，已取消 T+{max_days} 時間停損到期強制平倉")
    if result.decision.reasons:
        lines.append(f"依據：{'；'.join(_clean(r) for r in result.decision.reasons)}")
    lines.append("請於券商撤除舊停損單並重掛最新 STOP MARKET 停損單")

    return ScheduleCardPayload(
        title=f"📈 [盤後掃描] 移動止盈線更新｜通道 4 {sym}",
        lines=tuple(lines),
        footer=footer,
    )
