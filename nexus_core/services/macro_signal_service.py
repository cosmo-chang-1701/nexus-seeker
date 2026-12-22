"""總經訊號乾跑記錄：抓取 → 計算 → 寫入資料庫。**只記錄、不推播、不影響任何建議。**

每個交易日 16:15 ET 由 `cogs/trading/after_market.py` 呼叫 `run_macro_signal_job()`：
1. 從 FRED 抓取候選總經序列，以 INSERT OR IGNORE 寫入 `macro_series_observation`
   （事後修正時保留首次所見值）；
2. 以「當天已公布」的觀測（`available_date <= 今天`）計算各指標
   （`market_analysis/macro_signals.py`）；
3. 取 VIX／VIX3M 與固定科技池、VOO 的日線，計算 VIX 期限結構與科技池相對強弱；
4. 判定原始三態、以最近 5 個交易日確認，寫入 `macro_signal_log` 與 `macro_regime_log`。

任何一步失敗只記 log，不拋出、不影響同一排程的其他任務。
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import math
from datetime import date, datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

import config
from database.macro_signal_log import (
    load_observations,
    load_recent_regimes,
    store_observations,
    write_daily_log,
)
from market_analysis.macro_signals import (
    CONFIRM_DAYS,
    FED_HIKE_JUMP_PP,
    FIN_STRESS_THRESHOLD,
    FRED_SERIES,
    RATE_LOOKBACK_OBS,
    REAL_YIELD_JUMP_PP,
    SAHM_THRESHOLD,
    TWO_YEAR_JUMP_PP,
    Indicator,
    IndicatorReading,
    MacroState,
    Observation,
    SeriesKind,
    available_date_for,
    change_over,
    claims_surge,
    classify_raw,
    confirm_state,
    credit_spread_widen,
    level_at_least,
    spread_widen,
    tech_relative_weak,
    usable,
    vix_term_inversion,
)
from services.http_gate import gated_request
from services.single_flight import SingleFlightManager

logger = logging.getLogger(__name__)

FRED_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv"
FRED_SERIES_API_URL = "https://fred.stlouisfed.org/graph/api/series/"
FRED_API_URL = "https://api.stlouisfed.org/fred/series/observations"
_FRED_OBSERVATION_TZ = ZoneInfo("America/Chicago")
# 每次只抓最近 3 年：足以涵蓋 126 個交易日變化、52 週低點與 Sahm；已存的觀測不會被覆寫
FRED_LOOKBACK_DAYS = 3 * 365
# 例外：提領跑道的通膨基準月可早於 3 年（docs/risk_portfolio/05），CPI 抓全史
# （月資料約 950 筆，已存觀測走 INSERT OR IGNORE，重抓成本可忽略）
FRED_FULL_HISTORY_START: dict[str, date] = {"CPIAUCSL": date(1947, 1, 1)}
FRED_TIMEOUT_SECONDS = 20.0
# 科技池相對強弱需要 63 個交易日，取 6 個月日線即可
TECH_HISTORY_PERIOD = "6mo"
# 與既有 1GB VPS 慣例一致的歷史 K 線並行上限
_HISTORY_CONCURRENCY = 3


def parse_fred_csv(text: str) -> list[tuple[date, float]]:
    """解析 fredgraph.csv；缺值（"."、空字串）略過。欄名兼容 `DATE` 與 `observation_date`。"""
    out: list[tuple[date, float]] = []
    reader = csv.reader(io.StringIO(text))
    header = next(reader, None)
    if header is None:
        return out
    for row in reader:
        if len(row) < 2:
            continue
        raw_date, raw_value = row[0].strip(), row[1].strip()
        if not raw_value or raw_value == ".":
            continue
        try:
            out.append((date.fromisoformat(raw_date), float(raw_value)))
        except ValueError:
            continue
    return out


def _redact_fred_secret(text: str, api_key: str) -> str:
    """移除錯誤訊息中的 FRED api_key，避免連帶 URL 查詢字串寫入 log。"""
    if not api_key:
        return text
    from urllib.parse import quote

    redacted = text.replace(api_key, "***")
    encoded = quote(api_key, safe="")
    if encoded and encoded != api_key:
        redacted = redacted.replace(encoded, "***")
    return redacted


def parse_fred_series_json(
    text: str, *, min_date: Optional[date] = None
) -> list[tuple[date, float]]:
    """解析 FRED JSON（官方 `/fred/series/observations` 或圖表 `/graph/api/series/`）。

    缺值（"."、null、非有限）略過。
    """
    payload = json.loads(text)
    if not isinstance(payload, dict):
        raise ValueError("FRED series JSON 必須為物件")
    obs_groups = payload.get("observations")
    if not isinstance(obs_groups, list):
        raise ValueError("FRED series JSON 缺少 observations")
    if not obs_groups:
        return []

    out: list[tuple[date, float]] = []
    # 官方 FRED API 格式: [{"date": "YYYY-MM-DD", "value": "3.71"}, ...]
    if isinstance(obs_groups[0], dict):
        for item in obs_groups:
            if not isinstance(item, dict):
                continue
            raw_date = item.get("date")
            raw_val = item.get("value")
            if (
                not isinstance(raw_date, str)
                or raw_val is None
                or isinstance(raw_val, bool)
            ):
                continue
            raw_str = str(raw_val).strip()
            if not raw_str or raw_str == ".":
                continue
            try:
                obs_date = date.fromisoformat(raw_date.strip())
                val = float(raw_str)
            except ValueError:
                continue
            if not math.isfinite(val):
                continue
            if min_date is not None and obs_date < min_date:
                continue
            out.append((obs_date, val))
        return out

    # 圖表 JSON 格式: [[[ts_ms, val], ...]]
    if not isinstance(obs_groups[0], list):
        raise ValueError("FRED series JSON observations 格式錯誤")

    for entry in obs_groups[0]:
        if not isinstance(entry, (list, tuple)) or len(entry) < 2:
            continue
        raw_ts, raw_val = entry[0], entry[1]
        if (
            raw_ts is None
            or isinstance(raw_ts, bool)
            or raw_val is None
            or isinstance(raw_val, bool)
        ):
            continue
        try:
            ts_ms = float(raw_ts)
            val = float(raw_val)
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(ts_ms) and math.isfinite(val)):
            continue
        try:
            obs_date = datetime.fromtimestamp(
                ts_ms / 1000.0, tz=_FRED_OBSERVATION_TZ
            ).date()
        except (OverflowError, OSError, ValueError):
            continue
        if min_date is not None and obs_date < min_date:
            continue
        out.append((obs_date, val))
    return out


def parse_fred_payload(
    text: str, *, min_date: Optional[date] = None
) -> list[tuple[date, float]]:
    """依內容自動分派 FRED 圖表 JSON 或傳統 CSV 解析。"""
    if text.lstrip().startswith("{"):
        return parse_fred_series_json(text, min_date=min_date)
    return parse_fred_csv(text)


async def _download_fred(series_id: str, start: date) -> str:
    import httpx
    from services.rate_gate import RateGateError

    api_key = str(getattr(config, "FRED_API_KEY", "") or "").strip()
    if api_key:
        url = FRED_API_URL
        params = {
            "series_id": series_id,
            "api_key": api_key,
            "file_type": "json",
            "observation_start": start.isoformat(),
        }
    else:
        url = FRED_SERIES_API_URL
        params = {"id": series_id, "obs": "true"}

    async with httpx.AsyncClient(timeout=FRED_TIMEOUT_SECONDS) as client:
        try:
            resp = await gated_request(
                "fred",
                client,
                "GET",
                url,
                endpoint="fredgraph",
                params=params,
            )
            resp.raise_for_status()
            return str(resp.text)
        except RateGateError:
            raise
        except Exception as e:
            if api_key:
                safe_msg = _redact_fred_secret(str(e), api_key)
                raise RuntimeError(f"{type(e).__name__}: {safe_msg}") from None
            raise


async def fetch_fred_series(
    series_id: str, today: date, kind: Optional[SeriesKind] = None
) -> list[Observation]:
    """抓取 FRED 序列並附上各觀測的可用日（前視防護）。

    `kind` 未指定時必須能在 `FRED_SERIES` 查到發布節奏；查不到即拋 `ValueError`
    （在下載前），避免未註冊序列被默默套用 daily 可用日而產生前視偏差。
    """
    if kind is not None:
        eff_kind: SeriesKind = kind
    elif series_id in FRED_SERIES:
        eff_kind = FRED_SERIES[series_id]
    else:
        raise ValueError(
            f"FRED 序列 {series_id} 未在 FRED_SERIES 註冊發布節奏，請明確傳入 kind"
        )
    start = FRED_FULL_HISTORY_START.get(
        series_id, today - timedelta(days=FRED_LOOKBACK_DAYS)
    )
    text = await SingleFlightManager.run(
        f"fred_series:{series_id}:{start.isoformat()}", _download_fred, series_id, start
    )
    return [
        Observation(d, v, available_date_for(eff_kind, d))
        for d, v in parse_fred_payload(str(text), min_date=start)
    ]


async def refresh_fred_observations(today: date) -> dict[str, int]:
    """抓取全部 FRED 序列並寫入（INSERT OR IGNORE）；單一序列失敗不影響其他序列。"""
    inserted: dict[str, int] = {}
    for series_id in FRED_SERIES:
        try:
            obs = await fetch_fred_series(series_id, today)
            inserted[series_id] = await store_observations(series_id, obs, today)
        except Exception as e:
            logger.warning(f"[MacroSignal] FRED {series_id} 抓取或寫入失敗: {e}")
    return inserted


def _closes(df: Any, today: date) -> list[float]:
    """日線收盤（只取 `today` 當天及以前；`get_history_df` 為 tz-naive US/Eastern）。"""
    if df is None or getattr(df, "empty", True) or "Close" not in df:
        return []
    closes = df["Close"]
    try:
        closes = closes[[idx.date() <= today for idx in closes.index]]
    except Exception:
        pass
    return [float(v) for v in closes.dropna().tolist()]


async def _market_readings(today: date) -> list[IndicatorReading]:
    """VIX 期限結構與科技池相對 VOO 強弱（市場即時定價，當天收盤即可用）。"""
    from services.market_data_service import get_history_df
    from services.market_data_service.fundamentals import get_vix_term_structure

    readings: list[IndicatorReading] = []
    try:
        vts = await get_vix_term_structure()
        if vts.get("is_valid"):
            readings.append(
                vix_term_inversion(vts.get("vix_front"), vts.get("vix_back"), today)
            )
        else:
            readings.append(vix_term_inversion(None, None, today))
    except Exception as e:
        logger.warning(f"[MacroSignal] VIX 期限結構取得失敗: {e}")
        readings.append(vix_term_inversion(None, None, today))

    sem = asyncio.Semaphore(_HISTORY_CONCURRENCY)

    async def _load(symbol: str) -> tuple[str, list[float]]:
        async with sem:
            try:
                df = await get_history_df(symbol, period=TECH_HISTORY_PERIOD)
                return symbol, _closes(df, today)
            except Exception as e:
                logger.warning(f"[MacroSignal] {symbol} 日線取得失敗: {e}")
                return symbol, []

    results = await asyncio.gather(
        *(_load(s) for s in (*config.MACRO_TECH_POOL, "VOO"))
    )
    closes = dict(results)
    voo = closes.pop("VOO", [])
    tech = {s: c for s, c in closes.items() if c}
    readings.append(tech_relative_weak(tech, voo, today))
    return readings


def fred_readings(
    observations: dict[str, list[Observation]], today: date
) -> list[IndicatorReading]:
    """以 `today` 當天已公布的觀測計算全部 FRED 指標（純計算，無 I/O）。"""

    def u(series_id: str) -> list[Observation]:
        return usable(observations.get(series_id, []), today)

    return [
        change_over(
            Indicator.REAL_YIELD_JUMP,
            u("DFII10"),
            RATE_LOOKBACK_OBS,
            REAL_YIELD_JUMP_PP,
        ),
        change_over(
            Indicator.TWO_YEAR_JUMP, u("DGS2"), RATE_LOOKBACK_OBS, TWO_YEAR_JUMP_PP
        ),
        level_at_least(Indicator.FIN_STRESS, u("STLFSI4"), FIN_STRESS_THRESHOLD),
        claims_surge(u("ICSA")),
        credit_spread_widen(u("BAA10Y")),
        spread_widen(Indicator.HY_OAS_WIDEN, u("BAMLH0A0HYM2")),
        spread_widen(Indicator.IG_OAS_WIDEN, u("BAMLC0A0CM")),
        level_at_least(Indicator.SAHM_RULE, u("SAHMREALTIME"), SAHM_THRESHOLD),
        change_over(
            Indicator.FED_HIKE_CYCLE, u("DFF"), RATE_LOOKBACK_OBS, FED_HIKE_JUMP_PP
        ),
    ]


def resolve_states(
    readings: list[IndicatorReading],
    today: date,
) -> tuple[MacroState, Optional[MacroState]]:
    """原始三態 + 以最近 CONFIRM_DAYS 個交易日確認後的狀態。"""
    raw = classify_raw(readings)
    history = load_recent_regimes(today, CONFIRM_DAYS - 1)
    recent_raw: list[MacroState] = [h[1] for h in history] + [raw]
    previous_confirmed = history[-1][2] if history else None
    return raw, confirm_state(recent_raw, previous_confirmed)


def _job_allowed(bot: Any) -> bool:
    if not config.ENABLE_MACRO_SIGNAL_LOG:
        return False
    if getattr(bot, "_is_leader_instance", True) is not True:
        return False
    from services.llm_service import is_memory_safe

    if not is_memory_safe():
        logger.warning("[MacroSignal] 記憶體水位過高，略過本日總經訊號記錄")
        return False
    return True


async def _sync_hy_oas_eod(
    observations: dict[str, list[Observation]],
    readings: list[IndicatorReading],
    trading_date: date,
) -> None:
    """於 16:15 ET 收盤排程同步更新 HY OAS 節流閥狀態（失敗不影響總經乾跑）。"""
    try:
        # 延遲匯入避免與 credit_spread_service 頂層匯入產生循環依賴
        from services.credit_spread_service import summarize_oas
        from services.hy_oas_service import refresh_and_evaluate_hy_oas

        hy_obs = [
            o
            for o in observations.get("BAMLH0A0HYM2", [])
            if o.available_date <= trading_date
        ]
        ig_obs = [
            o
            for o in observations.get("BAMLC0A0CM", [])
            if o.available_date <= trading_date
        ]
        credit_spreads: dict[str, Optional[dict[str, Any]]] = {
            "hy": summarize_oas(hy_obs),
            "ig": summarize_oas(ig_obs),
        }
        vts_ratio = next(
            (r.value for r in readings if r.indicator == Indicator.VIX_TERM_INVERSION),
            None,
        )
        await refresh_and_evaluate_hy_oas(
            credit_spreads=credit_spreads, vts_ratio=vts_ratio
        )
    except Exception as e:
        logger.warning(f"[MacroSignal] HY OAS 節流閥 EOD 同步失敗: {e}")


async def run_macro_signal_job(bot: Any, trading_date: date) -> Optional[MacroState]:
    """16:15 ET 每日任務：抓取、計算並寫入。回傳確認後狀態（供 log）；失敗回 None。"""
    if not _job_allowed(bot):
        return None
    try:
        await refresh_fred_observations(trading_date)
        observations = {
            sid: await asyncio.to_thread(load_observations, sid) for sid in FRED_SERIES
        }
        readings = fred_readings(observations, trading_date)
        readings.extend(await _market_readings(trading_date))
        raw, confirmed = await asyncio.to_thread(resolve_states, readings, trading_date)
        await write_daily_log(trading_date, readings, raw, confirmed)
        await _sync_hy_oas_eod(observations, readings, trading_date)
        lit = sorted(r.indicator.value for r in readings if r.flag)
        logger.info(
            f"[MacroSignal] {trading_date} raw={raw} confirmed={confirmed} "
            f"lit={lit or '無'}（乾跑：只記錄、不推播）"
        )
        return confirmed
    except Exception as e:
        logger.error(f"[MacroSignal] 總經訊號記錄失敗: {e}", exc_info=True)
        return None
