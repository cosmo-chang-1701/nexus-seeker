"""DTE >= 5 近月 CallWall 的純函式。

不做任何 I/O、不讀資料庫、不看時鐘。任何資料缺漏一律回傳 None（fail-closed），
不以其他牆位替代。
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from typing import Optional

# 排除 DTE<5 的末日期權：其 gamma 暴衝會蓋過真正的牆位（與 MAGNET_MIN_DTE 一致）
DTE5_WALL_MIN_DTE: int = 5
# 只看近月：超過 45 天的遠月部位對短線壓力影響有限
DTE5_WALL_MAX_DTE: int = 45
# 限制每個標的的期權鏈請求數，避免拖垮限流閘門
DTE5_WALL_MAX_EXPIRIES: int = 4


@dataclass(frozen=True)
class Dte5Wall:
    """DTE >= 5 近月 CallWall 的計算結果。"""

    symbol: str
    call_wall: float
    # 該牆位跨到期日彙總的 Call GEX
    wall_gex: float
    spot: float
    trade_date: date
    expiries: tuple[date, ...]


def select_dte5_expiries(expiries: Iterable[str], trade_date: date) -> tuple[date, ...]:
    """挑出 DTE（日曆日）介於 5 至 45 的到期日，由近到遠取前 4 個。"""
    selected: set[date] = set()
    for text in expiries:
        try:
            expiry = date.fromisoformat(str(text))
        except ValueError:
            continue
        if DTE5_WALL_MIN_DTE <= (expiry - trade_date).days <= DTE5_WALL_MAX_DTE:
            selected.add(expiry)
    return tuple(sorted(selected)[:DTE5_WALL_MAX_EXPIRIES])


def call_wall_from_gex(profile: Mapping[float, float], spot: float) -> Optional[float]:
    """回傳 spot 以上（含）彙總 Call GEX 最大且 > 0 的履約價；同值取較低者。"""
    if not math.isfinite(spot) or spot <= 0:
        return None
    candidates = [
        (strike, gex)
        for strike, gex in profile.items()
        if strike >= spot and math.isfinite(gex) and gex > 0
    ]
    if not candidates:
        return None
    return min(candidates, key=lambda item: (-item[1], item[0]))[0]
