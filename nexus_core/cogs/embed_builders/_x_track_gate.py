"""/x 全局追蹤閘門（🚦 判定）與主版面事件過濾。

純函式 leaf 模組：不做 I/O、不讀 DB／網路／時鐘（時間以 tte_hours 由呼叫端傳入）。
所有推薦與依據文字皆由呼叫端傳入的當下數據決定，模組內不寫死標的、履約價或名次。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence

# PRE_CALIBRATION：2.5 天，Golden 要求非農 2.2d 也阻擋
GATE_EVENT_WINDOW_HOURS: float = 60.0
# 主版面只顯示 ≤3 天的關鍵事件
MAIN_EVENT_MAX_DAYS: float = 3.0
# IVR 樣本累積中是否阻擋（D6）
IVR_ACCUMULATION_BLOCKS: bool = False

_HOURS_PER_DAY: float = 24.0
_MOMENTUM_TIMEFRAMES: tuple[str, ...] = ("W", "3D")
_BULL_PREMISE_FAILED_PREFIX: str = "⏸️ 多頭前提不成立"
_STALE_IV_SOURCES: frozenset[Optional[str]] = frozenset(
    {"STORED_IV", "HV_PROXY", "UNAVAILABLE", None}
)

_LABEL_WATCH: str = "⏸ 觀察名單"
_LABEL_TRACK: str = "✅ 追蹤名單"
_REASON_BULL_PREMISE: str = "現貨多頭前提不成立"
_REASON_OPTION_CACHE: str = "期權快取"
_NAME_EARNINGS: str = "財報"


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


@dataclass(frozen=True)
class TrackGateVerdict:
    blocked: bool
    reasons: tuple[str, ...]
    label: str
    momentum_reason: Optional[str]

    def line(self) -> str:
        if self.blocked:
            return f"🚦 判定: {self.label}（阻擋：{'｜'.join(self.reasons)}）"
        return f"🚦 判定: {self.label}"


def _momentum_reason(inp: TrackGateInput) -> Optional[str]:
    weak: list[str] = []
    matrix = inp.matrix or {}
    for tf in _MOMENTUM_TIMEFRAMES:
        state = matrix.get(tf)
        if state is None:
            continue
        value = getattr(state, "momentum_value", None)
        if value is not None and value < 0:
            weak.append(tf)
    if len(weak) == len(_MOMENTUM_TIMEFRAMES):
        return "/".join(weak) + " 動能轉弱"
    if weak:
        return f"{weak[0]} 動能轉弱"
    if (inp.squeeze_reason or "").startswith(_BULL_PREMISE_FAILED_PREFIX):
        return _REASON_BULL_PREMISE
    return None


def _event_reason(inp: TrackGateInput) -> Optional[str]:
    events = events_within(inp.catalysts, GATE_EVENT_WINDOW_HOURS)
    if not events:
        return None
    return "／".join(f"{e.name} {e.days_text}" for e in events)


def _data_reason(inp: TrackGateInput) -> Optional[str]:
    if inp.gex_stale or inp.iv_source in _STALE_IV_SOURCES:
        return _REASON_OPTION_CACHE
    missing: list[str] = []
    accumulating = (
        inp.iv_rank is None and 0 < inp.iv_history_count < inp.iv_history_required
    )
    if inp.iv_rank is None and (not accumulating or IVR_ACCUMULATION_BLOCKS):
        missing.append("IVR")
    if inp.volume_pcr is None:
        missing.append("Vol PCR")
    if missing:
        return f"關鍵欄位缺失（{'／'.join(missing)}）"
    return None


def evaluate_track_gate(inp: TrackGateInput) -> TrackGateVerdict:
    momentum = _momentum_reason(inp)
    reasons = tuple(r for r in (momentum, _event_reason(inp), _data_reason(inp)) if r)
    if reasons:
        label = _LABEL_WATCH
    elif inp.priority_basis:
        label = f"🥇 優先追蹤（{inp.priority_basis}）"
    else:
        label = _LABEL_TRACK
    return TrackGateVerdict(
        blocked=bool(reasons),
        reasons=reasons,
        label=label,
        momentum_reason=momentum,
    )
