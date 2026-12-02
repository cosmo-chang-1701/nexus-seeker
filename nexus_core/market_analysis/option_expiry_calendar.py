"""月線 OpEx 判定與最近週選／月線痛點挑選（leaf 模組）。

月線 OpEx＝當月第三個週五；若該日 NYSE 休市則提前到前一個交易日。
假日一律透過 `market_time.is_nyse_trading_day`，不自建假日表。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Literal, Mapping, Optional

from market_time import is_nyse_trading_day

ExpiryClass = Literal["月線 OpEx", "週選"]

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


def _to_date(expiry: date | str) -> Optional[date]:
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
