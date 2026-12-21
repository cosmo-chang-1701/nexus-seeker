"""月線 OpEx 判定與最近週選／月線痛點挑選（leaf 模組）。

月線 OpEx＝當月第三個週五；若該日 NYSE 休市則提前到前一個交易日。
假日一律透過 `market_time.is_nyse_trading_day`，不自建假日表。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Literal, Mapping, Optional

from market_time import is_nyse_trading_day

ExpiryClass = Literal["月線 OpEx", "週選"]

# 四巫日（Quadruple Witching）：3、6、9、12 月第三個週五（休市則提前）
QUAD_WITCHING_MONTHS: frozenset[int] = frozenset({3, 6, 9, 12})
SPECIAL_SETTLEMENT_TAG: str = "[特殊結算／指數調整日｜尾盤結構與日常分開統計]"
# 可擴充之特殊結算／指數調整日映射（ISO 日期 -> 描述）
SPECIAL_SETTLEMENT_DATES: dict[str, str] = {
    "2026-12-18": "四巫日 + Nasdaq-100 調整",
}


@dataclass(frozen=True)
class SpecialSettlementInfo:
    """特殊結算／指數調整日標記資訊。"""

    trade_date: str
    description: str
    is_quad_witching: bool
    tag: str = SPECIAL_SETTLEMENT_TAG

    @property
    def formatted_label(self) -> str:
        return f"{self.tag}（{self.description}）"

    def to_dict(self) -> dict[str, Any]:
        return {
            "trade_date": self.trade_date,
            "description": self.description,
            "is_quad_witching": self.is_quad_witching,
            "tag": self.tag,
            "formatted_label": self.formatted_label,
        }


# 已結算判定比照 max_pain.py：到期日當天美東時間 >= 此時視為已結算。
_EXPIRY_SETTLE_HOUR_ET = 16  # PRE_CALIBRATION
_FRIDAY = 4


def monthly_opex_date(year: int, month: int) -> date:
    """第三個週五；若休市則往前找最近的交易日。"""
    first = date(year, month, 1)
    offset = (_FRIDAY - first.weekday()) % 7
    d = first + timedelta(days=offset + 14)
    while not is_nyse_trading_day(d):
        d -= timedelta(days=1)
    return d


def _to_date(expiry: date | str | None) -> Optional[date]:
    if expiry is None:
        return None
    if isinstance(expiry, datetime):
        return expiry.date()
    if isinstance(expiry, date):
        return expiry
    try:
        return datetime.strptime(str(expiry), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def is_monthly_opex(expiry: date | str) -> bool:
    """是否為月線 OpEx；無法解析回 False。"""
    d = _to_date(expiry)
    if d is None:
        return False
    return d == monthly_opex_date(d.year, d.month)


def is_quad_witching_date(day: date | str) -> bool:
    """是否為四巫日（3/6/9/12 月之月線 OpEx）；無法解析回 False。"""
    d = _to_date(day)
    if d is None or d.month not in QUAD_WITCHING_MONTHS:
        return False
    return d == monthly_opex_date(d.year, d.month)


def get_special_settlement_info(
    day: date | str | None,
    *,
    extra_dates: Optional[Mapping[str, str]] = None,
) -> Optional[SpecialSettlementInfo]:
    """判斷指定日期是否為特殊結算／指數調整日，否則回傳 None。"""
    d = _to_date(day)
    if d is None:
        return None
    iso = d.isoformat()
    quad = is_quad_witching_date(d)
    description: Optional[str] = None
    if extra_dates is not None and iso in extra_dates:
        description = extra_dates[iso]
    elif iso in SPECIAL_SETTLEMENT_DATES:
        description = SPECIAL_SETTLEMENT_DATES[iso]

    if description is not None:
        return SpecialSettlementInfo(
            trade_date=iso,
            description=description,
            is_quad_witching=quad,
        )
    if quad:
        return SpecialSettlementInfo(
            trade_date=iso,
            description="四巫日",
            is_quad_witching=True,
        )
    return None


def classify_expiry(expiry: date | str) -> ExpiryClass:
    return "月線 OpEx" if is_monthly_opex(expiry) else "週選"


def nearest_weekly_and_monthly(
    month_max_pains: Any, now_ny: datetime
) -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]]]:
    """(最近一檔未結算非月線, 最近一檔未結算月線)，皆需 max_pain > 0；回傳原 dict。"""
    if not isinstance(month_max_pains, (list, tuple)):
        return None, None
    today = now_ny.date()
    weekly: Optional[tuple[date, dict[str, Any]]] = None
    monthly: Optional[tuple[date, dict[str, Any]]] = None
    for item in month_max_pains:
        if not isinstance(item, dict):
            continue
        exp = _to_date(str(item.get("expiry", "")))
        if exp is None:
            continue
        try:
            mp = float(item.get("max_pain") or 0.0)
        except (TypeError, ValueError):
            continue
        if mp <= 0:
            continue
        dte = (exp - today).days
        if dte < 0:
            continue
        if dte == 0 and now_ny.hour >= _EXPIRY_SETTLE_HOUR_ET:
            continue
        if is_monthly_opex(exp):
            if monthly is None or exp < monthly[0]:
                monthly = (exp, item)
        elif weekly is None or exp < weekly[0]:
            weekly = (exp, item)
    return (
        weekly[1] if weekly else None,
        monthly[1] if monthly else None,
    )


def pain_label(item: Mapping[str, Any]) -> str:
    """痛點標籤：月線 → 「月線 OpEx MM-DD」；週五週選 → 「週五痛點」；其他 → 「MM-DD 週選痛點」。"""
    exp = _to_date(str(item.get("expiry", "")))
    if exp is None:
        return "週選痛點"
    mmdd = exp.strftime("%m-%d")
    if is_monthly_opex(exp):
        return f"月線 OpEx {mmdd}"
    if exp.weekday() == _FRIDAY:
        return "週五痛點"
    return f"{mmdd} 週選痛點"
