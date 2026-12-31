"""賣 Put 禁令（#387）：`/scan` 與 `/x` 共用的純函式判定。

任一成立即禁賣且不提供合約／口數：負 Gamma（net GEX < 0、現價低於 Gamma Flip
或 PutWall）、GEX 未知、IVR 未知或 > 80、財報 14 日內。缺值一律 fail-closed，
不得以 0.0 冒充。
"""

import math
from typing import Any, Optional

from market_analysis.index_microstructure import estimate_symbol_gamma_flip

SELL_PUT_MAX_IVR = 80.0

REASON_NEG_GAMMA = "負Gamma"
REASON_GEX_UNKNOWN = "GEX未知"
REASON_IVR_UNKNOWN = "IVR未知"
REASON_IVR_HIGH = "IVR>80"
REASON_EARNINGS = "財報14日內"


def _finite(value: Any) -> Optional[float]:
    """有限數值；None、bool、無法轉換或非有限值回傳 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _positive(value: Any) -> Optional[float]:
    f = _finite(value)
    return f if f is not None and f > 0 else None


def evaluate_sell_put_block(
    *, gex: Any, spot: Any, ivr: Any, earnings_within_window: bool
) -> list[str]:
    """回傳禁賣 Put 的繁中原因清單；空清單代表放行。

    gex: `fetch_symbol_gex_metrics` 的原始回應；None 代表讀取失敗或未讀取。
    spot: 現價；缺值時退回 GEX 快照現價，兩者皆缺視為 GEX 未知。
    """
    data: dict = gex if isinstance(gex, dict) else {}
    net_gex = _finite(data.get("net_gex"))
    put_wall = _positive(data.get("put_wall"))
    price = _positive(spot) or _positive(data.get("spot"))

    flips = [_positive(data.get("gamma_flip"))]
    profile = data.get("gex_profile")
    if price is not None and isinstance(profile, dict) and profile:
        try:
            flips.append(_positive(estimate_symbol_gamma_flip(profile, price)))
        except (TypeError, ValueError):
            pass

    negative = net_gex is not None and net_gex < 0
    if price is not None:
        negative = negative or any(
            level is not None and price < level for level in (put_wall, *flips)
        )

    reasons: list[str] = []
    if negative:
        reasons.append(REASON_NEG_GAMMA)
    # 降級沿用的舊快照視為未知；僅 `_rth_locked`（最近 RTH 快照）不算
    stale = bool(data.get("_is_stale_cache"))
    if stale or net_gex is None or put_wall is None or price is None:
        reasons.append(REASON_GEX_UNKNOWN)
    ivr_value = _finite(ivr)
    if ivr_value is None or ivr_value < 0:
        reasons.append(REASON_IVR_UNKNOWN)
    elif ivr_value > SELL_PUT_MAX_IVR:
        reasons.append(REASON_IVR_HIGH)
    if earnings_within_window:
        reasons.append(REASON_EARNINGS)
    return reasons


def format_sell_put_block(reasons: list[str]) -> str:
    """面板用短句。"""
    return f"⛔ 禁賣 Put（{'｜'.join(reasons)}）"
