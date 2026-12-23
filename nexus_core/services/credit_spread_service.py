"""信用利差（ICE BofA OAS）：FRED 抓取＋kv_cache 快取。

供 /market 面板呈現、擠壓影子否決前向紀錄讀取（market_analysis/squeeze_entry/shadow_vetoes.py），
以及 HY OAS 三段式曝險節流閥（services/hy_oas_service.py）使用；
任何抓取失敗皆吞下並回舊值，`get_credit_spreads()` 永不拋例外。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

from database.cache import get_kv_cache_with_age, save_kv_cache
from database.macro_signal_log import load_observations
from market_analysis.hy_oas_throttle import HyOasObservation
from market_analysis.hy_oas_window import HyOasWindow, build_hy_oas_window
from market_analysis.macro_signals import Observation
from services.macro_signal_service import fetch_fred_series
from services.single_flight import SingleFlightManager

logger = logging.getLogger(__name__)

HY_OAS_SERIES = "BAMLH0A0HYM2"
IG_OAS_SERIES = "BAMLC0A0CM"
CREDIT_SPREAD_KV_KEY = "macro_credit_spreads"
_REFRESH_SECONDS = 4 * 3600
_FETCH_TIMEOUT_SECONDS = 8.0
_FAILURE_BACKOFF_SECONDS = 900.0
_CHANGE_LOOKBACK_DAYS = 30
_ET_ZONE = ZoneInfo("America/New_York")

# 最近一次刷新失敗的 time.monotonic()；None 表示未失敗過
_last_failure_at: Optional[float] = None


def _today_et() -> date:
    """以美東市場日作為 FRED 觀測可用日基準。"""
    return datetime.now(_ET_ZONE).date()


def summarize_oas(obs: list[Observation]) -> Optional[dict[str, Any]]:
    """由觀測序列算出 bps、近 1 個月變動（bps）與觀測日；空序列回 None。"""
    if not obs:
        return None
    ordered = sorted(obs, key=lambda o: o.obs_date)
    last = ordered[-1]
    cutoff = last.obs_date - timedelta(days=_CHANGE_LOOKBACK_DAYS)
    ref: Optional[Observation] = None
    for o in ordered:
        if o.obs_date <= cutoff:
            ref = o
    change: Optional[int] = None
    if ref is not None:
        change = round((last.value - ref.value) * 100)
    return {
        "bps": round(last.value * 100),
        "change_1m_bps": change,
        "obs_date": last.obs_date.isoformat(),
    }


def _finite_float(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    converted = float(value)
    return (
        converted if converted == converted and abs(converted) != float("inf") else None
    )


def extract_credit_spread_summary(
    credit_spreads: Optional[Mapping[str, Any]],
) -> dict[str, Optional[float]]:
    """從 get_credit_spreads() 結果萃取出 HY、IG 與 HY−IG 利差摘要（bps）。"""
    hy_side = credit_spreads.get("hy") if isinstance(credit_spreads, Mapping) else None
    ig_side = credit_spreads.get("ig") if isinstance(credit_spreads, Mapping) else None
    hy_map = hy_side if isinstance(hy_side, Mapping) else {}
    ig_map = ig_side if isinstance(ig_side, Mapping) else {}
    hy_oas = _finite_float(hy_map.get("bps"))
    hy_oas_1m = _finite_float(hy_map.get("change_1m_bps"))
    ig_oas = _finite_float(ig_map.get("bps"))
    ig_oas_1m = _finite_float(ig_map.get("change_1m_bps"))
    obs = HyOasObservation(
        hy_oas=hy_oas,
        hy_oas_1m=hy_oas_1m,
        ig_oas=ig_oas,
        ig_oas_1m=ig_oas_1m,
        as_of_date=None,
    )
    return {
        "hy_oas": hy_oas,
        "hy_oas_1m": hy_oas_1m,
        "ig_oas": ig_oas,
        "ig_oas_1m": ig_oas_1m,
        "hy_ig_spread": obs.hy_ig_spread,
        "hy_ig_spread_1m": obs.hy_ig_spread_1m,
    }


async def _fetch_one(series_id: str, today: date) -> Optional[dict[str, Any]]:
    obs = await fetch_fred_series(series_id, today, kind="daily")
    return summarize_oas(obs)


async def _refresh(today: date) -> dict[str, Any]:
    """兩個序列並行抓取；單側失敗該側為 None。兩側皆失敗則拋例外。"""
    results = await asyncio.gather(
        _fetch_one(HY_OAS_SERIES, today),
        _fetch_one(IG_OAS_SERIES, today),
        return_exceptions=True,
    )
    sides: list[Optional[dict[str, Any]]] = []
    errors: list[BaseException] = []
    for series_id, r in zip((HY_OAS_SERIES, IG_OAS_SERIES), results):
        if isinstance(r, BaseException):
            errors.append(r)
            sides.append(None)
            logger.warning(
                f"[CreditSpread] FRED 序列 {series_id} 抓取失敗: {_describe_error(r)}"
            )
        else:
            sides.append(r)
    if sides[0] is None and sides[1] is None:
        raise RuntimeError(
            f"HY／IG 皆無資料: {errors[0]!r}" if errors else "HY／IG 皆無資料"
        )
    return {"hy": sides[0], "ig": sides[1]}


def _describe_error(e: BaseException) -> str:
    """例外型別名＋訊息（訊息為空時省略），避免 TimeoutError() 這類空訊息無從判讀。"""
    msg = str(e).strip()
    return f"{type(e).__name__}: {msg}" if msg else type(e).__name__


def _parse_obs_date(side: Any) -> Optional[date]:
    """解析單側 obs_date；非 dict、缺欄或格式錯誤回 None（視為無效）。"""
    if not isinstance(side, dict):
        return None
    raw = side.get("obs_date")
    if not isinstance(raw, str):
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _merge_one(
    old: Optional[dict[str, Any]],
    new: Optional[dict[str, Any]],
    strict_newer: bool,
) -> Optional[dict[str, Any]]:
    if not isinstance(new, dict):
        return old if isinstance(old, dict) else None
    if not isinstance(old, dict):
        return new
    new_d = _parse_obs_date(new)
    old_d = _parse_obs_date(old)
    if new_d is None:
        # 新側日期無效不得勝出；舊側也無效時才沿用新側（維持原行為）
        return old if old_d is not None else new
    if old_d is None:
        return new
    if strict_newer:
        return new if new_d > old_d else old
    return new if new_d >= old_d else old


def _merge_sides(
    old: Optional[dict[str, Any]],
    fresh: Optional[dict[str, Any]],
    *,
    strict_newer: bool = False,
) -> dict[str, Any]:
    """逐側合併：新側為 None 保留舊側；兩側皆有取 obs_date 較新者（日期無效不得勝出）。

    strict_newer=True 時須嚴格較新才取代（供 DB 退回使用，同日保留舊值）。
    """
    o = old if isinstance(old, dict) else {}
    f = fresh if isinstance(fresh, dict) else {}
    return {
        "hy": _merge_one(o.get("hy"), f.get("hy"), strict_newer),
        "ig": _merge_one(o.get("ig"), f.get("ig"), strict_newer),
    }


async def _db_fallback(old: Optional[dict[str, Any]]) -> dict[str, Any]:
    """網路刷新失敗：讀 macro_series_observation 既有觀測，僅在觀測日較新時取代舊值。

    不寫 kv（避免重設快取 TTL）；讀取失敗回 old。永不拋例外。
    """
    base: dict[str, Any] = {
        "hy": old.get("hy") if isinstance(old, dict) else None,
        "ig": old.get("ig") if isinstance(old, dict) else None,
    }
    try:
        today = _today_et()
        sides: dict[str, Optional[dict[str, Any]]] = {}
        for key, series_id in (("hy", HY_OAS_SERIES), ("ig", IG_OAS_SERIES)):
            try:
                stored = await asyncio.to_thread(load_observations, series_id)
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    f"[CreditSpread] 讀取資料庫序列 {series_id} 失敗，沿用舊值: "
                    f"{_describe_error(e)}"
                )
                sides[key] = None
                continue
            sides[key] = summarize_oas([o for o in stored if o.available_date <= today])
        merged = _merge_sides(base, sides, strict_newer=True)
        adopted = [
            f"{key.upper()}（觀測日 {side.get('obs_date')}）"
            for key, side in merged.items()
            if side is sides.get(key) and side is not None
        ]
        if adopted:
            logger.info(f"[CreditSpread] 改採資料庫較新觀測: {'、'.join(adopted)}")
        return merged
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[CreditSpread] 資料庫退回失敗，沿用舊值: {_describe_error(e)}")
        return base


async def load_hy_oas_window(as_of: Optional[date] = None) -> Optional[HyOasWindow]:
    """讀資料庫觀測建立 HY OAS 近 5 日高點視窗（不抓網路）。

    讀取失敗、歷史不足或過期回 `None`；`as_of` 預設美東今日。
    """
    try:
        stored = await asyncio.to_thread(load_observations, HY_OAS_SERIES)
        return build_hy_oas_window(stored, as_of if as_of is not None else _today_et())
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[CreditSpread] HY OAS 視窗讀取失敗: {_describe_error(e)}")
        return None


async def _refresh_and_store(
    today: date, old: Optional[dict[str, Any]]
) -> dict[str, Any]:
    """抓取＋與舊值逐側合併＋寫入 kv。作為共享任務執行，外層逾時後仍會完成寫入。"""
    global _last_failure_at
    fresh = await _refresh(today)
    merged = _merge_sides(old, fresh)
    await save_kv_cache(CREDIT_SPREAD_KV_KEY, merged)
    _last_failure_at = None
    return merged


async def get_credit_spreads() -> dict[str, Any]:
    """回傳 {"hy": {...}|None, "ig": {...}|None}；永不拋例外。"""
    global _last_failure_at
    started = time.monotonic()
    old: Optional[dict[str, Any]] = None
    try:
        value, age = await asyncio.to_thread(
            get_kv_cache_with_age, CREDIT_SPREAD_KV_KEY
        )
        if isinstance(value, dict):
            old = value
            if (
                age is not None
                and age < _REFRESH_SECONDS
                and isinstance(value.get("hy"), dict)
                and isinstance(value.get("ig"), dict)
            ):
                return value
        if (
            _last_failure_at is not None
            and time.monotonic() - _last_failure_at < _FAILURE_BACKOFF_SECONDS
        ):
            return await _db_fallback(old)
        merged = await asyncio.wait_for(
            SingleFlightManager.run(
                "credit_spread_refresh", _refresh_and_store, _today_et(), old
            ),
            timeout=_FETCH_TIMEOUT_SECONDS,
        )
        return dict(merged)
    except Exception as e:
        _last_failure_at = time.monotonic()
        elapsed = time.monotonic() - started
        task = SingleFlightManager._active_tasks.get("credit_spread_refresh")
        tail = (
            "；背景刷新仍持續，完成後寫入快取"
            if isinstance(e, asyncio.TimeoutError)
            and task is not None
            and not task.done()
            else ""
        )
        logger.warning(
            f"[CreditSpread] 信用利差刷新失敗，改用資料庫觀測或舊值: "
            f"{_describe_error(e)}（耗時 {elapsed:.1f} 秒，上限 "
            f"{_FETCH_TIMEOUT_SECONDS:.1f} 秒）{tail}"
        )
        return await _db_fallback(old)
