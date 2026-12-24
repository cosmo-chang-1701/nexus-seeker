"""MDD 紅燈鎖定與逃生閥的推播判定（純函式，不做 I/O）。

紅燈有效時：開倉／加倉（含 −1x／−3x 避險買入）推播一律攔截；出場、減碼、停利與
風險警示照常送出，但賣出後的資金只能轉入現金等價物（BOXX）。
鎖定狀態由呼叫端以 `services.mdd_guard_service.is_red_lockout_active` 讀取
（讀取失敗視為鎖定）。

逃生閥（`services.escape_valve_service.get_escape_valve_entry_block`）只封鎖
新倉／加倉；避險與保護性 Put 照常放行。兩者同時生效時以紅燈規則為準。
"""

from __future__ import annotations

import math
import re
from typing import Any, Mapping, Optional

from market_analysis.dynamic_rollover.regime_hedge_sizing import (
    CASH_EQUIVALENT_SYMBOLS,
    MINUS1X_ETF_SYMBOLS,
    MINUS3X_ETF_SYMBOLS,
)

RED_LOCKOUT_PUSH_BLOCK_REASON = "MDD 紅燈鎖定：禁止新倉推播"
RED_LOCKOUT_EXIT_NOTE = "紅燈鎖定：賣出後資金一律轉入 BOXX"
RED_LOCKOUT_CASH_TARGET = "BOXX"

ESCAPE_VALVE_PUSH_BLOCK_REASON = "逃生閥啟動：禁止新倉推播"
ESCAPE_VALVE_EXIT_NOTE = "逃生閥啟動：賣出後資金一律轉入 BOXX"
# 逃生閥下僅這些指令（實際賣出與輪動觀察卡）需改寫轉入目標
ESCAPE_VALVE_REDIRECT_ACTIONS = frozenset({"LIQUIDATE", "REDUCE", "HOLD"})
_ESCAPE_VALVE_OPENING_ACTIONS = frozenset({"OPEN_PYRAMID", "OPEN_SHORT"})

RED_LOCKOUT_OPENING_ACTIONS = frozenset(
    {
        "OPEN_PYRAMID",
        "OPEN_SHORT",
        "BUY_PROTECTIVE_PUT",
    }
)
_REGIME_HEDGE_ACTIONS = frozenset({"HEDGE_TIER1", "HEDGE_TIER2"})
RED_LOCKOUT_OPENING_SCENARIOS = frozenset(
    {"CORE_DEPLOYMENT", "PYRAMID_ADD", "SHORT_ENTRY"}
)

_CASH_TARGETS = CASH_EQUIVALENT_SYMBOLS | {"CASH"}
_INVERSE_ETF_SYMBOLS = MINUS1X_ETF_SYMBOLS | MINUS3X_ETF_SYMBOLS


def _upper(ins: Mapping[str, Any], key: str) -> str:
    return str(ins.get(key) or "").upper()


def _is_sell_only_regime_hedge(ins: Mapping[str, Any], target: str) -> bool:
    """純減碼／清倉轉入現金等價物且無反向 ETF 買進腿的體制避險卡才可放行。"""
    if target not in _CASH_TARGETS:
        return False
    plan = ins.get("hedge_plan")
    if plan is None:
        return True
    legs = (
        plan.get("legs") if isinstance(plan, Mapping) else getattr(plan, "legs", None)
    )
    return not legs


def red_lockout_block_reason(ins: Mapping[str, Any]) -> Optional[str]:
    """紅燈期間該指令應攔截時回傳原因，可放行回傳 None。"""
    action = _upper(ins, "action")
    scenario = _upper(ins, "scenario")
    target = _upper(ins, "target_core")
    is_opening_hedge = (
        action in _REGIME_HEDGE_ACTIONS and not _is_sell_only_regime_hedge(ins, target)
    )
    if (
        action in RED_LOCKOUT_OPENING_ACTIONS
        or is_opening_hedge
        or scenario in RED_LOCKOUT_OPENING_SCENARIOS
    ):
        return (
            f"{RED_LOCKOUT_PUSH_BLOCK_REASON}"
            f"（{scenario or '未知情境'}／{action or '未知動作'}）"
        )
    if target in _INVERSE_ETF_SYMBOLS and target != _upper(ins, "symbol"):
        return f"{RED_LOCKOUT_PUSH_BLOCK_REASON}（轉入反向 ETF {target}）"
    return None


def escape_valve_block_reason(ins: Mapping[str, Any]) -> Optional[str]:
    """逃生閥期間該指令應攔截時回傳原因；避險、保護性 Put 與 CC 賣出一律放行。"""
    # Covered Call Overlay 掛在 CORE_DEPLOYMENT 情境下，實為賣出建議
    if ins.get("is_covered_call_overlay"):
        return None
    action = _upper(ins, "action")
    scenario = _upper(ins, "scenario")
    if (
        action in _ESCAPE_VALVE_OPENING_ACTIONS
        or scenario in RED_LOCKOUT_OPENING_SCENARIOS
    ):
        return (
            f"{ESCAPE_VALVE_PUSH_BLOCK_REASON}"
            f"（{scenario or '未知情境'}／{action or '未知動作'}）"
        )
    return None


def redirect_exit_instruction(
    ins: Mapping[str, Any], note: str = RED_LOCKOUT_EXIT_NOTE
) -> dict[str, Any]:
    """放行指令的轉入目標若非現金等價物，改為 BOXX；不改股數、停損與時機。"""
    out = dict(ins)
    target = _upper(ins, "target_core")
    if target in {"", "CASH", _upper(ins, "symbol")} | CASH_EQUIVALENT_SYMBOLS:
        return out
    pattern = re.compile(
        rf"(?<![A-Za-z]){re.escape(str(ins['target_core']))}(?![A-Za-z])"
    )
    for key in ("reason", "suggested_strategy"):
        if isinstance(out.get(key), str):
            out[key] = pattern.sub(RED_LOCKOUT_CASH_TARGET, out[key])
    out["reason"] = f"{note}\n{out.get('reason') or ''}"
    out["target_core"] = RED_LOCKOUT_CASH_TARGET
    out["buy_action_label"] = f"轉入 {RED_LOCKOUT_CASH_TARGET}"
    # 這兩欄是針對原轉入目標估算的股數與限價
    out["trigger_condition_text"] = None
    out["limit_price"] = None
    return out


def _positive_price(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return float(value)


def extract_mdd_quotes(
    radar_cache_map: Mapping[str, Any],
) -> dict[str, tuple[float, float]]:
    """雷達快取 → `{SYM: (現價, 報價源前收)}`；任一值無效即略過該標的。"""
    quotes: dict[str, tuple[float, float]] = {}
    for symbol, data in radar_cache_map.items():
        quote = data.get("quote") if isinstance(data, Mapping) else None
        if not isinstance(quote, Mapping):
            continue
        current = _positive_price(quote.get("c"))
        previous = _positive_price(quote.get("pc"))
        if current is not None and previous is not None:
            quotes[str(symbol).upper()] = (current, previous)
    return quotes
