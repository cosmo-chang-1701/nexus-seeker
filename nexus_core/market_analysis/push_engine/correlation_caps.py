"""細分主題／GICS 大板塊相關性上限（僅個股；葉模組，常數唯一來源）。

純函式模組：不做 I/O。比例一律用小數（`0.50` = 50%）、金額為美元。
缺值一律 fail-closed：分類未知的持倉視為同時屬於候選標的的主題與板塊，市值未知即不放行。
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, Optional

from market_analysis.push_engine.position_tiers import SLOT_EXCLUDED_SYMBOLS

MAX_SUBSECTOR_STOCKS: int = 4
SUBSECTOR_MAX_PCT: float = 0.50
SECTOR_MAX_PCT: float = 0.75

REASON_CLASSIFICATION_UNKNOWN = "細分主題／板塊資料未知"
UNCLASSIFIED_NAME = "未分類"

_EPS: float = 1e-9

# 分類名稱（Yahoo sector／industry）的中文顯示；未列者顯示原文
_DISPLAY_NAMES: dict[str, str] = {
    "Technology": "資訊科技",
    "Financial Services": "金融",
    "Energy": "能源",
    "Healthcare": "醫療保健",
    "Consumer Cyclical": "非必需消費",
    "Consumer Defensive": "必需消費",
    "Industrials": "工業",
    "Basic Materials": "原物料",
    "Utilities": "公用事業",
    "Real Estate": "房地產",
    "Communication Services": "通訊服務",
    "Semiconductors": "半導體",
    "Software - Application": "應用軟體",
    "Software - Infrastructure": "基礎軟體",
    "Consumer Electronics": "消費電子",
    "Computer Hardware": "電腦硬體",
    "Communication Equipment": "通訊設備",
    "Internet Content & Information": "網路內容與資訊",
    "Internet Retail": "網路零售",
    "Auto Manufacturers": "汽車製造",
    "Banks - Diversified": "綜合銀行",
    "Capital Markets": "資本市場",
    "Credit Services": "信用服務",
    "Aerospace & Defense": "航太與國防",
    "Biotechnology": "生物科技",
    "Drug Manufacturers - General": "大型製藥",
    "Oil & Gas Integrated": "綜合油氣",
}


def display_name(name: str) -> str:
    """主題／板塊的顯示名稱。"""
    return _DISPLAY_NAMES.get(name, name)


@dataclass(frozen=True)
class CorrelationLot:
    """單一部位；`market_value` 為美元，`exempt` 代表不計入主題與板塊。

    `pending` 代表尚未登記持股（進場卡或實推紀錄）：計入檔數與市值，但不視為已持有。
    """

    symbol: str
    market_value: Optional[float]
    theme: Optional[str]
    sector: Optional[str]
    exempt: bool = False
    pending: bool = False


@dataclass(frozen=True)
class CorrelationRoom:
    """候選標的的剩餘額度。

    `remaining_usd` 為本次可新增名目（美元）：`ok=False` 時為 0，None 僅代表豁免標的不受限。
    `theme_pct`／`sector_pct` 為現有權重（佔 NAV 小數，不含本次）。
    """

    ok: bool
    reasons: tuple[str, ...]
    remaining_usd: Optional[float]
    theme: Optional[str]
    theme_count: int
    theme_pct: Optional[float]
    sector: Optional[str]
    sector_pct: Optional[float]


@dataclass(frozen=True)
class GroupWeight:
    """主題或板塊的現有權重；`locked` 代表鎖定新倉與加碼，`drifted` 代表已超過上限。"""

    kind: Literal["THEME", "SECTOR"]
    name: str
    count: int
    weight_pct: Optional[float]
    locked: bool
    drifted: bool


@dataclass(frozen=True)
class _Position:
    market_value: Optional[float]
    theme: Optional[str]
    sector: Optional[str]
    # 有已登記的持股（任一批非 pending）
    held: bool


def blocked_room(
    reason: str, *, theme: Optional[str] = None, sector: Optional[str] = None
) -> CorrelationRoom:
    """無法計算時的不放行結果。"""
    return CorrelationRoom(False, (reason,), 0.0, theme, 0, None, sector, None)


def exempt_room() -> CorrelationRoom:
    """豁免標的（非個股）：不受主題與板塊限制。"""
    return CorrelationRoom(True, (), None, None, 0, None, None, None)


def _norm(symbol: str) -> str:
    return symbol.strip().upper()


def _valid_positive(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > 0
    )


def _merge(lots: Sequence[CorrelationLot]) -> dict[str, _Position]:
    """同標的多批併為一檔；任一批市值缺值或為 0，該檔市值即未知。"""
    merged: dict[str, _Position] = {}
    for lot in lots:
        symbol = _norm(lot.symbol)
        if lot.exempt or symbol in SLOT_EXCLUDED_SYMBOLS:
            continue
        value = lot.market_value
        known = value is not None and math.isfinite(value) and value != 0
        amount = abs(value) if known and value is not None else None
        prior = merged.get(symbol)
        if prior is not None:
            amount = (
                None
                if amount is None or prior.market_value is None
                else prior.market_value + amount
            )
        merged[symbol] = _Position(
            amount,
            (prior.theme if prior else None) or lot.theme,
            (prior.sector if prior else None) or lot.sector,
            (prior is not None and prior.held) or not lot.pending,
        )
    return merged


def _total(positions: Sequence[_Position]) -> Optional[float]:
    total = 0.0
    for position in positions:
        if position.market_value is None:
            return None
        total += position.market_value
    return total


def evaluate_correlation_room(
    lots: Sequence[CorrelationLot],
    *,
    symbol: str,
    theme: Optional[str],
    sector: Optional[str],
    nav: Optional[float],
) -> CorrelationRoom:
    """symbol 新倉或加碼的主題／板塊剩餘額度。

    檔數上限只豁免已登記持股的加碼（僅受權重限制），候選自身只有待登記卡仍受限；
    任一計入部位市值未知即不放行。
    """
    target = _norm(symbol)
    if target in SLOT_EXCLUDED_SYMBOLS:
        return exempt_room()
    if nav is None or not _valid_positive(nav):
        return blocked_room("NAV 缺失或無效", theme=theme, sector=sector)
    if not theme or not sector:
        return blocked_room(REASON_CLASSIFICATION_UNKNOWN, theme=theme, sector=sector)

    positions = _merge(lots)
    if any(p.market_value is None for p in positions.values()):
        return blocked_room(
            "持倉市值未知，無法計算主題／板塊額度", theme=theme, sector=sector
        )
    theme_members = [
        p
        for name, p in positions.items()
        if name == target or p.theme is None or p.theme == theme
    ]
    sector_members = [
        p
        for name, p in positions.items()
        if name == target or p.sector is None or p.sector == sector
    ]
    theme_value = _total(theme_members) or 0.0
    sector_value = _total(sector_members) or 0.0
    theme_pct = theme_value / nav
    sector_pct = sector_value / nav
    count = len(theme_members)

    reasons: list[str] = []
    own = positions.get(target)
    others = count - (own is not None)
    if (own is None or not own.held) and others >= MAX_SUBSECTOR_STOCKS:
        reasons.append(
            f"細分主題「{display_name(theme)}」已達 {others}/{MAX_SUBSECTOR_STOCKS} 檔"
        )
    if theme_pct >= SUBSECTOR_MAX_PCT - _EPS:
        reasons.append(
            f"細分主題「{display_name(theme)}」權重 {theme_pct * 100:.1f}% "
            f"已達 {SUBSECTOR_MAX_PCT * 100:g}% 上限"
        )
    if sector_pct >= SECTOR_MAX_PCT - _EPS:
        reasons.append(
            f"板塊「{display_name(sector)}」權重 {sector_pct * 100:.1f}% "
            f"已達 {SECTOR_MAX_PCT * 100:g}% 上限"
        )
    remaining = (
        0.0
        if reasons
        else min(
            nav * SUBSECTOR_MAX_PCT - theme_value,
            nav * SECTOR_MAX_PCT - sector_value,
        )
    )
    return CorrelationRoom(
        not reasons,
        tuple(reasons),
        remaining,
        theme,
        count,
        theme_pct,
        sector,
        sector_pct,
    )


def summarize_groups(
    lots: Sequence[CorrelationLot], nav: Optional[float]
) -> tuple[GroupWeight, ...]:
    """各細分主題與板塊的現有權重（主題在前，各依權重由高到低）。

    分類未知的部位列為「未分類」；市值或 NAV 未知的群組權重為 None 且視為鎖定。
    """
    positions = _merge(lots)
    valid_nav = nav if nav is not None and _valid_positive(nav) else None
    groups: list[GroupWeight] = []
    kinds: tuple[tuple[Literal["THEME", "SECTOR"], float], ...] = (
        ("THEME", SUBSECTOR_MAX_PCT),
        ("SECTOR", SECTOR_MAX_PCT),
    )
    for kind, cap in kinds:
        members: dict[Optional[str], list[_Position]] = {}
        for position in positions.values():
            key = position.theme if kind == "THEME" else position.sector
            members.setdefault(key, []).append(position)
        rows: list[GroupWeight] = []
        for name, items in members.items():
            value = _total(items)
            pct = None if value is None or valid_nav is None else value / valid_nav
            capped = name is not None
            rows.append(
                GroupWeight(
                    kind,
                    UNCLASSIFIED_NAME if name is None else name,
                    len(items),
                    pct,
                    locked=capped and (pct is None or pct >= cap - _EPS),
                    drifted=capped and pct is not None and pct > cap + _EPS,
                )
            )
        groups.extend(
            sorted(rows, key=lambda row: (-(row.weight_pct or 0.0), row.name))
        )
    return tuple(groups)
