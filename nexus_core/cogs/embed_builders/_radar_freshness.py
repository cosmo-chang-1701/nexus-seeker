"""雷達掃描列的資料時效判定（純函式，不做 I/O、不建 embed）。

供雷達 embed 的 🕓／🌙 標示與更新按鈕共用同一套判定。
"""

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Optional

from cogs.embed_builders._core import format_cache_age_suffix
from market_analysis.x_guards import UOA_MAX_AGE_SECONDS

# 尚無任何快取紀錄（尚未輪詢），並非過期
_REASON_UNPOLLED: str = "待補抓"

# 固定收益標的不讀 Max Pain
FIXED_INCOME_SYMBOLS: frozenset[str] = frozenset({"BOXX", "BIL", "SHV"})


@dataclass(frozen=True)
class StaleSource:
    """單一過期／降級的資料來源。"""

    label: str  # "GEX" | "UOA" | "MP"
    age_seconds: Optional[float]  # None = 年齡不明
    degraded: bool = False  # True → 顯示「降級」而非年齡
    reason: Optional[str] = None  # 有值時直接顯示原因（缺失／抓取失敗／待補抓）


@dataclass(frozen=True)
class RowFreshness:
    """單一掃描列的資料時效判定結果。"""

    sources: tuple[StaleSource, ...]
    is_premarket: bool
    is_genuine_degradation: bool  # MP 過期／降級、斷路器、GEX 缺失或 UOA 抓取失敗
    mp_degraded: bool = False  # MP 過期／降級或採 Volume 推算（非固定收益）

    @property
    def is_stale(self) -> bool:
        return bool(self.sources)

    @property
    def has_cache_stale(self) -> bool:
        """任一來源為快取逾時（非降級，亦非尚未補抓）。"""
        return any(not s.degraded and s.reason is None for s in self.sources)

    @property
    def has_unpolled(self) -> bool:
        """任一來源尚未輪詢、等待背景補抓。"""
        return any(s.reason == _REASON_UNPOLLED for s in self.sources)

    @property
    def is_benign_premarket(self) -> bool:
        """非交易時段的單純年齡過期（屬正常現象）。"""
        return self.is_stale and self.is_premarket and not self.is_genuine_degradation

    def compact_note(self) -> str:
        """逐來源的精簡註記，例如「GEX 52分鐘前/MP 降級」。"""
        return "/".join(_source_note(s) for s in self.sources)

    def expired_note(self) -> str:
        """僅列快取逾時的來源，不含尚未補抓者。"""
        return "/".join(
            _source_note(s) for s in self.sources if not s.degraded and s.reason is None
        )


def _source_note(source: StaleSource) -> str:
    if source.reason is not None:
        return f"{source.label} {source.reason}"
    if source.degraded:
        return f"{source.label} 降級"
    age = source.age_seconds
    if age is not None and age >= 0:
        # 此處只呈現已逾時的來源：進位到整分鐘，避免印成門檻值本身
        age = math.ceil(age / 60) * 60
    suffix = format_cache_age_suffix(age)
    # suffix 形如「 (更新於N分鐘前)」；年齡不明時為空字串
    _, marker, tail = suffix.partition("更新於")
    age_text = tail.rstrip(")") if marker else "時間不明"
    return f"{source.label} {age_text}"


def assess_radar_row(
    r: Mapping[str, Any], *, suppress_off_session_gex: bool = True
) -> RowFreshness:
    """判定掃描列各資料來源是否過期／降級；缺鍵一律視為無異常。

    ``suppress_off_session_gex``：列明確帶 ``is_rth=False``（且非盤前良性過期）時，
    不列 GEX 快取逾時／缺失來源；收盤快照不合格（``gex_rth_snapshot_ok=False``）時
    仍列出，與戰術欄一致。UOA 與 MP 不受影響。更新按鈕的判定傳 False。

    列帶 ``is_rth=True`` 時不採 IV 快取的盤前旗標：盤前預熱的快取在盤中 IV 降級時
    不會被覆寫，旗標可能殘留。缺鍵、None 或 False 時沿用旗標。
    """
    iv_metrics: Any = r.get("iv_metrics")
    is_premarket = False
    if iv_metrics is not None:
        if hasattr(iv_metrics, "is_premarket"):
            is_premarket = bool(iv_metrics.is_premarket)
        elif isinstance(iv_metrics, dict):
            is_premarket = bool(iv_metrics.get("is_premarket", False))
    if r.get("is_rth") is True:
        is_premarket = False

    # 盤前列維持原本的 🌙 呈現；其餘明確非 RTH（盤後）不標示 GEX
    suppress_gex = (
        suppress_off_session_gex
        and not is_premarket
        and r.get("is_rth") is not None
        and not bool(r["is_rth"])
        and r.get("gex_rth_snapshot_ok") is not False
    )

    sources: list[StaleSource] = []
    is_fixed_income = str(r.get("symbol") or "").upper() in FIXED_INCOME_SYMBOLS

    gex_metrics = r.get("gex_metrics")
    if not isinstance(gex_metrics, dict):
        gex_metrics = r.get("gex_profile_data")
    # 固定收益標的沒有 GEX 曝險屬正常，不視為缺失
    gex_missing = bool(
        r.get("gex_missing")
        and not is_premarket
        and not is_fixed_income
        and not suppress_gex
    )
    if gex_missing:
        sources.append(StaleSource("GEX", None, degraded=True, reason="缺失"))
    elif (
        not suppress_gex
        and isinstance(gex_metrics, dict)
        and gex_metrics.get("_is_stale_cache")
    ):
        gex_age = (r.get("_freshness") or {}).get("gex_age_seconds")
        sources.append(StaleSource("GEX", gex_age))

    uoa_failed = bool(r.get("uoa_fetch_failed") and not is_premarket)
    uoa_age = r.get("uoa_age_seconds")
    if uoa_failed:
        sources.append(StaleSource("UOA", None, degraded=True, reason="抓取失敗"))
    elif r.get("uoa_unpolled") and not is_premarket:
        sources.append(StaleSource("UOA", None, reason=_REASON_UNPOLLED))
    elif uoa_age is not None and uoa_age > UOA_MAX_AGE_SECONDS:
        sources.append(StaleSource("UOA", uoa_age))

    mp_flagged = False
    circuit_breaker = False
    mp_data = r.get("max_pain")
    if not is_fixed_income and isinstance(mp_data, dict):
        circuit_breaker = bool(mp_data.get("circuit_breaker_triggered", False))
        mp_flagged = bool(
            mp_data.get("is_stale", False)
            or mp_data.get("is_degraded", False)
            or mp_data.get("calculation_mode", "OI") == "Volume"
        )
    if mp_flagged:
        # MP 重算失敗回退舊值時 updated_at 會被蓋為現在，年齡不可信
        sources.append(StaleSource("MP", None, degraded=True))

    return RowFreshness(
        sources=tuple(sources),
        is_premarket=is_premarket,
        is_genuine_degradation=(
            mp_flagged or circuit_breaker or gex_missing or uoa_failed
        ),
        mp_degraded=mp_flagged,
    )
