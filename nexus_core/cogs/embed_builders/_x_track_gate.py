"""/x 全局追蹤閘門（🚦 判定）與主版面事件過濾。

純函式 leaf 模組：不做 I/O、不讀 DB／網路／時鐘（時間以 tte_hours 由呼叫端傳入）。
所有推薦與依據文字皆由呼叫端傳入的當下數據決定，模組內不寫死標的、履約價或名次。
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Mapping, Optional, Sequence

from market_analysis.uoa_telemetry import is_uoa_direction_flipped
from market_analysis.x_guards import (
    EARNINGS_LOCK_HOURS,
    LABEL_AWAITING_DATA,
    LABEL_BELOW_VWAP,
    LABEL_CACHE_STALE,
    LABEL_DATA_DEGRADED,
    LABEL_MACRO_OVERRIDE,
    TEXT_STO_HARD_CAP,
    earnings_tier,
    is_awaiting_data_only_reasons,
    is_below_vwap,
    is_cache_stale_only_reasons,
)

# PRE_CALIBRATION：2.5 天，Golden 要求非農 2.2d 也阻擋
GATE_EVENT_WINDOW_HOURS: float = 60.0
# 主版面只顯示 ≤3 天的關鍵事件
MAIN_EVENT_MAX_DAYS: float = 3.0
# IVR 樣本累積中是否阻擋（D6）
IVR_ACCUMULATION_BLOCKS: bool = False
# 與 squeeze_entry.rules.MAX_STOP_WIDTH_PCT 對齊：停損寬度超過 8.0% 淘汰
STOP_WIDTH_MAX_PCT: float = 8.0
# 非 Whale_Hedge 且未跌破履約價的 PUT BTO 賣壓門檻
HEAVY_PUT_BTO_MIN_VOLUME: int = 5000

_HOURS_PER_DAY: float = 24.0
_MOMENTUM_TIMEFRAMES: tuple[str, ...] = ("W", "3D")
_BULL_PREMISE_FAILED_PREFIX: str = "⏸️ 多頭前提不成立"

_LABEL_WATCH: str = "⏸ 觀察名單"
_LABEL_TRACK: str = "✅ 追蹤名單"
_REASON_BULL_PREMISE: str = "現貨多頭前提不成立"
_REASON_IV_OFF_HOURS: str = "期權快取（上次盤中 IV）"
_REASON_GEX_STALE: str = "GEX 沿用舊快照"
_NAME_EARNINGS: str = "財報"
_BADGE_OPTION_CACHE: str = "期權快取"
_BADGE_IV_FAILED: str = "IV 抓取失敗：僅停開新單腿期權，現貨不受影響"
# 進場檢核頁籤未被阻擋時的獨立提示，以及取代開倉建議的文字
IV_FAILED_NOTE: str = f"ℹ️ {_BADGE_IV_FAILED}"
TEXT_IV_OPTION_HALT: str = "⏸ 停開新單腿期權（IV 抓取失敗）"
# 保護性對沖豁免停開，僅加註權利金風險
TEXT_IV_HEDGE_WARNING: str = "IV 資料缺失，權利金可能偏貴"
_STOP_CAP_EPS: float = 1e-9


@dataclass(frozen=True)
class KeyEvent:
    name: str  # 短名：非農／CPI／FOMC／ISM／PCE／財報
    tte_hours: float

    @property
    def days_text(self) -> str:
        return f"{self.tte_hours / _HOURS_PER_DAY:.1f}d"


_FOMC_KEYWORDS_RAW: tuple[str, ...] = ("利率決議", "利率決策", "聯邦基金利率")
_FOMC_KEYWORDS_UPPER: tuple[str, ...] = (
    "FOMC",
    "INTEREST RATE DECISION",
    "FED DECISION",
    "FEDERAL FUNDS RATE",
)
_FOMC_EXCLUDE_RAW: tuple[str, ...] = ("紀要", "記者會")
_FOMC_EXCLUDE_UPPER: tuple[str, ...] = ("MINUTES",)


def _is_fomc(raw: str, upper: str) -> bool:
    """利率決議類事件；會議紀要與記者會不計入。"""
    if any(k in raw for k in _FOMC_EXCLUDE_RAW) or any(
        k in upper for k in _FOMC_EXCLUDE_UPPER
    ):
        return False
    return any(k in raw for k in _FOMC_KEYWORDS_RAW) or any(
        k in upper for k in _FOMC_KEYWORDS_UPPER
    )


def _short_name(raw: str) -> Optional[str]:
    """將事件名稱對應為短名；不關注的事件回 None。"""
    upper = raw.upper()
    is_adp = "小非農" in raw or "ADP" in upper
    if not is_adp and (
        "非農" in raw
        or "NONFARM" in upper
        or "NON-FARM" in upper
        or "NON FARM" in upper
    ):
        return "非農"
    if "ISM" in upper:
        return "ISM"
    if "CPI" in upper:
        return "CPI"
    if _is_fomc(raw, upper):
        return "FOMC"
    if "PCE" in upper:
        return "PCE"
    return None


def _is_earnings(cat: Any) -> bool:
    if getattr(cat, "type", "") == "EARNINGS":
        return True
    return hasattr(cat, "date") and not hasattr(cat, "event")


def key_events(catalysts: Optional[Sequence[Any]]) -> list[KeyEvent]:
    """收集尚未發生的關鍵事件；同短名只留最近一筆，依 tte_hours 升冪。"""
    nearest: dict[str, float] = {}
    for cat in catalysts or []:
        tte = getattr(cat, "tte_hours", None)
        if tte is None or tte < 0:
            continue
        if _is_earnings(cat):
            if getattr(cat, "is_released", False):
                continue
            name: Optional[str] = _NAME_EARNINGS
        else:
            name = _short_name(str(getattr(cat, "event", "") or ""))
        if name is None:
            continue
        tte_f = float(tte)
        if name not in nearest or tte_f < nearest[name]:
            nearest[name] = tte_f
    events = [KeyEvent(name=n, tte_hours=t) for n, t in nearest.items()]
    events.sort(key=lambda e: e.tte_hours)
    return events


def main_layout_events(
    catalysts: Optional[Sequence[Any]], max_days: float = MAIN_EVENT_MAX_DAYS
) -> list[KeyEvent]:
    return events_within(catalysts, max_days * _HOURS_PER_DAY)


def format_event_warnings(events: Sequence[KeyEvent]) -> str:
    return "、".join(f"{e.name} ({e.days_text})" for e in events)


def events_within(catalysts: Optional[Sequence[Any]], hours: float) -> list[KeyEvent]:
    return [e for e in key_events(catalysts) if e.tte_hours <= hours]


@dataclass(frozen=True)
class ChannelRouteGate:
    """/x 路由到的通道（CH1／CH4）之閘門輸入。百分比為百分點。"""

    channel: str
    momentum_exempt: bool
    path_reason: Optional[str]
    stop_width_pct: Optional[float]
    stop_cap_pct: float
    rr: Optional[float]
    rr_min: float
    room_pct: Optional[float]
    room_min: float
    # 無法驗證天花板等資料缺口（fail-closed 阻擋）；同欄亦承載 CH4 持倉上限阻擋
    data_gap: Optional[str] = None
    # 幾何葉節點以量化前原始距離判定（與實盤一致），不得改用量化後寬度比較
    too_wide: bool = False
    # 通道 4 Max Pain 否決文字（含缺值／降級）；通過為 None
    max_pain_reason: Optional[str] = None

    @property
    def label(self) -> str:
        return "Tier 1" if self.channel == "CH1" else "通道 4"


@dataclass(frozen=True)
class TrackGateInput:
    matrix: Optional[Mapping[str, Any]]
    squeeze_reason: Optional[str]
    catalysts: Optional[Sequence[Any]]
    gex_stale: bool
    iv_source: Optional[str]
    iv_rank: Optional[float]
    iv_history_count: int
    iv_history_required: int
    volume_pcr: Optional[float]
    # 呼叫端依當下數據組出的「符合優先追蹤」依據文字；None＝不符合
    priority_basis: Optional[str]
    spot: Optional[float] = None
    net_gex: Optional[float] = None
    gamma_flip: Optional[float] = None
    session_vwap: Optional[float] = None
    intraday: bool = False
    uoa: Optional[Sequence[Any]] = None
    squeeze_stop_pct: Optional[float] = None
    data_degraded_reasons: tuple[str, ...] = ()
    macro_override: bool = False
    macro_label: Optional[str] = None
    # 呼叫端只傳「現價上方的 CONFIRMED_HARD_CAP」履約價
    sto_hard_cap: Optional[float] = None
    earnings_lock_hours: float = EARNINGS_LOCK_HOURS
    channel_route: Optional[ChannelRouteGate] = None
    ignore_option_cache: bool = False


@dataclass(frozen=True)
class TrackGateVerdict:
    blocked: bool
    reasons: tuple[str, ...]
    label: str
    momentum_reason: Optional[str]
    # 僅資訊提示，不影響 blocked／label
    info_badges: tuple[str, ...] = ()
    # IV 抓取失敗：不影響 blocked／現貨判定，只停開新單腿期權
    iv_failed: bool = False

    def line(self) -> str:
        text = f"🚦 判定: {self.label}"
        if self.blocked:
            text += f"（阻擋：{'｜'.join(self.reasons)}）"
        return text + "".join(f"｜ℹ️ {b}" for b in self.info_badges)


def _finite_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _entry_field(entry: Any, key: str) -> Any:
    if isinstance(entry, Mapping):
        return entry.get(key)
    return getattr(entry, key, None)


def _momentum_reason(inp: TrackGateInput) -> Optional[str]:
    route = inp.channel_route
    if route is not None and route.channel == "CH4":
        # 通道 4：動能只看路徑 A／B；W／3D 與多頭前提不再阻擋
        if route.momentum_exempt:
            return None
        return route.path_reason or "通道 4 動能路徑未過"
    weak: list[str] = []
    matrix = inp.matrix or {}
    for tf in _MOMENTUM_TIMEFRAMES:
        state = matrix.get(tf)
        if state is None:
            continue
        value = _finite_float(_entry_field(state, "momentum_value"))
        if value is not None and value < 0:
            weak.append(tf)
    if len(weak) == len(_MOMENTUM_TIMEFRAMES):
        return "/".join(weak) + " 動能轉弱"
    if weak:
        return f"{weak[0]} 動能轉弱"
    if (inp.squeeze_reason or "").startswith(_BULL_PREMISE_FAILED_PREFIX):
        return _REASON_BULL_PREMISE
    return None


def _short_gamma_reason(inp: TrackGateInput) -> Optional[str]:
    net_gex = _finite_float(inp.net_gex)
    spot = _finite_float(inp.spot)
    flip = _finite_float(inp.gamma_flip)
    below_flip = (
        spot is not None
        and spot > 0.0
        and flip is not None
        and flip > 0.0
        and spot < flip
    )
    if (net_gex is not None and net_gex < 0.0) or below_flip:
        return "負 Gamma（嚴禁右側追多，僅限第 0 段探針左側試單）"
    return None


def _intraday_m15_reason(inp: TrackGateInput) -> Optional[str]:
    if not inp.intraday:
        return None
    state = (inp.matrix or {}).get("15m")
    if state is None:
        return None
    value = _finite_float(_entry_field(state, "momentum_value"))
    if value is not None and value < 0.0:
        return "15m 動能轉負"
    return None


def _intraday_vwap_reason(inp: TrackGateInput) -> Optional[str]:
    if inp.intraday and is_below_vwap(inp.spot, inp.session_vwap):
        return "現價低於 VWAP（待尾盤站回 VWAP 評估）"
    return None


def _heavy_put_bto_reason(inp: TrackGateInput) -> Optional[str]:
    for entry in inp.uoa or ():
        if is_uoa_direction_flipped(entry):
            continue
        opt_type = str(_entry_field(entry, "type") or "").upper()
        action = str(_entry_field(entry, "action") or "").upper()
        breached = bool(_entry_field(entry, "level_breached"))
        intent = str(_entry_field(entry, "intent") or "")
        vol = _finite_float(_entry_field(entry, "volume"))
        if (
            opt_type == "PUT"
            and "BTO" in action
            and not breached
            and "Whale_Hedge" not in intent
            and vol is not None
            and vol >= HEAVY_PUT_BTO_MIN_VOLUME
        ):
            return "大額 Put BTO 賣壓"
    return None


def _wide_stop_reason(inp: TrackGateInput) -> Optional[str]:
    route = inp.channel_route
    if route is not None:
        width = _finite_float(route.stop_width_pct)
        if route.too_wide:
            shown = "--" if width is None else f"{width:.2f}%"
            return f"停損過寬 {shown} > {route.stop_cap_pct:.1f}%"
        return None
    stop_pct = _finite_float(inp.squeeze_stop_pct)
    if stop_pct is not None and stop_pct > STOP_WIDTH_MAX_PCT:
        return f"停損過寬 {stop_pct:.1f}% > {STOP_WIDTH_MAX_PCT:.1f}%"
    return None


def _route_rr_reason(inp: TrackGateInput) -> Optional[str]:
    """通道首牆 R/R 與上檔空間；缺值一律 fail-closed。"""
    route = inp.channel_route
    if route is None:
        return None
    parts: list[str] = []
    rr = _finite_float(route.rr)
    if rr is None:
        parts.append("首牆 R/R 無法計算")
    elif rr < route.rr_min - _STOP_CAP_EPS:
        parts.append(f"首牆 R/R {rr:.2f}x < {route.rr_min:.2f}x")
    room = _finite_float(route.room_pct)
    if room is not None and room < route.room_min - _STOP_CAP_EPS:
        parts.append(f"空間 {room:.2f}% < {route.room_min:.1f}%")
    if route.data_gap:
        parts.append(route.data_gap)
    return f"{route.label} {'／'.join(parts)}" if parts else None


def _route_max_pain_reason(inp: TrackGateInput) -> Optional[str]:
    return None if inp.channel_route is None else inp.channel_route.max_pain_reason


def _event_reason(inp: TrackGateInput) -> Optional[str]:
    """財報走分級（僅 LOCK 阻擋）；其他事件維持 GATE_EVENT_WINDOW_HOURS 窗。"""
    parts: list[str] = []
    for e in key_events(inp.catalysts):
        if e.name == _NAME_EARNINGS:
            tier = earnings_tier(e.tte_hours, lock_hours=inp.earnings_lock_hours)
            if tier is not None and tier.kind == "LOCK":
                parts.append(tier.text)
        elif e.tte_hours <= GATE_EVENT_WINDOW_HOURS:
            parts.append(f"{e.name} {e.days_text}")
    return "／".join(parts) or None


def _degraded_reason(inp: TrackGateInput) -> Optional[str]:
    if not inp.data_degraded_reasons:
        return None
    joined = "／".join(inp.data_degraded_reasons)
    if is_cache_stale_only_reasons(inp.data_degraded_reasons):
        return f"快取逾時（{joined}）"
    if is_awaiting_data_only_reasons(inp.data_degraded_reasons):
        return f"等待補抓（{joined}）"
    return f"數據降級（{joined}）"


def _macro_reason(inp: TrackGateInput) -> Optional[str]:
    if not inp.macro_override:
        return None
    return f"宏觀負 Gamma（{inp.macro_label or '未知'}）"


def _sto_reason(inp: TrackGateInput) -> Optional[str]:
    cap = _finite_float(inp.sto_hard_cap)
    if cap is None or cap <= 0.0:
        return None
    return f"{TEXT_STO_HARD_CAP} ${cap:g}"


def _ivr_missing(inp: TrackGateInput) -> bool:
    """IVR 缺失；樣本累積期不算缺失（除非 IVR_ACCUMULATION_BLOCKS）。"""
    accumulating = (
        inp.iv_rank is None and 0 < inp.iv_history_count < inp.iv_history_required
    )
    return inp.iv_rank is None and (not accumulating or IVR_ACCUMULATION_BLOCKS)


def _iv_failed(inp: TrackGateInput) -> bool:
    """IV 抓取失敗：只停開新單腿期權，不阻擋現貨追蹤判定。"""
    if inp.iv_source in ("UNAVAILABLE", "HV_PROXY", None):
        return True
    if inp.iv_source == "STORED_IV" and inp.intraday:
        return True
    return _ivr_missing(inp)


def _data_reason(inp: TrackGateInput) -> Optional[str]:
    if (
        inp.iv_source == "STORED_IV"
        and not inp.intraday
        and not inp.ignore_option_cache
    ):
        return _REASON_IV_OFF_HOURS
    # 數據降級原因已列出 GEX 時不重複揭露
    if inp.gex_stale and not any(
        r.startswith("GEX ") for r in inp.data_degraded_reasons
    ):
        return _REASON_GEX_STALE
    if inp.volume_pcr is None:
        return "關鍵欄位缺失（Vol PCR）"
    return None


def evaluate_track_gate(inp: TrackGateInput) -> TrackGateVerdict:
    momentum = _momentum_reason(inp)
    vwap_reason = _intraday_vwap_reason(inp)
    candidates = (
        _degraded_reason(inp),
        _macro_reason(inp),
        momentum,
        _short_gamma_reason(inp),
        _intraday_m15_reason(inp),
        vwap_reason,
        _sto_reason(inp),
        _heavy_put_bto_reason(inp),
        _wide_stop_reason(inp),
        _route_rr_reason(inp),
        _route_max_pain_reason(inp),
        _event_reason(inp),
        _data_reason(inp),
    )
    reasons = tuple(r for r in candidates if r)
    if inp.data_degraded_reasons:
        if is_cache_stale_only_reasons(inp.data_degraded_reasons):
            label = LABEL_CACHE_STALE
        elif is_awaiting_data_only_reasons(inp.data_degraded_reasons):
            label = LABEL_AWAITING_DATA
        else:
            label = LABEL_DATA_DEGRADED
    elif inp.macro_override:
        label = LABEL_MACRO_OVERRIDE
    elif vwap_reason:
        label = LABEL_BELOW_VWAP
    elif reasons:
        label = _LABEL_WATCH
    elif inp.priority_basis:
        label = f"🥇 優先追蹤（{inp.priority_basis}）"
    else:
        label = _LABEL_TRACK
    badges: list[str] = []
    iv_failed = _iv_failed(inp)
    if iv_failed:
        badges.append(_BADGE_IV_FAILED)
    if inp.ignore_option_cache and inp.iv_source == "STORED_IV" and not inp.intraday:
        badges.append(_BADGE_OPTION_CACHE)
    return TrackGateVerdict(
        blocked=bool(reasons),
        reasons=reasons,
        label=label,
        momentum_reason=momentum,
        info_badges=tuple(badges),
        iv_failed=iv_failed,
    )
