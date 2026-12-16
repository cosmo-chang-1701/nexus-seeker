"""自選標的進場顧問 — 進場確認核心。

將 `/x` 終端的「🔐 進場鐵律檢核」頁籤
(`cogs/unified_terminal/symbol_view.py::btn_entry_rules`) 的判定邏輯抽成
共用協調函式 `evaluate_entry_advice`，供 `/x` 即時檢視使用。

設計要點：

* 策略分派與 `symbol_view.py` **逐位元一致**（同一個問題不該有兩套答案）：
  `RIGHT_SIDE`／`LEFT_SIDE`／`SHORT_SIDE`／`DYNAMIC`(依 Regime 路由)。
  多頭建倉（`RIGHT_SIDE`，以及 `DYNAMIC` 中非左側、非做空的 Regime）一律走
  多時間框架擠壓規則（`market_analysis/squeeze_entry/`），已取代右側六重鐵律。
* 結果與使用者無關（只取決於標的、策略與當下市況），以
  `(strategy:symbol, 15 分鐘 bar)` 記憶，同一輪多位使用者自選同一標的時不重複
  發動網路 I/O。快取鍵**必含 strategy**：同一檔標的在不同策略下走不同鐵律。
* 價位沿用全庫既有的單一定義：停損 `room_threshold.compute_reference_stop`、
  目標 `room_threshold.resolve_effective_target`（公式 D）、做空價位
  `short_entry_sizing.build_short_entry_levels`，不另寫第二套。
* 任何例外一律 fail-safe 回傳 `passed=False`（不進場），且失敗結果不進快取。
"""

import asyncio
import logging
import math
from typing import Any, Dict, Literal, Mapping, NamedTuple, Optional

from market_analysis.evaluation_recorder import current_bar_ts
from services.bounded_cache import BoundedCache

logger = logging.getLogger(__name__)

# 信用利差背景任務的強參考：shield 內層 task 事件迴圈只持弱參考，逾時後無人持有會被 GC
_BACKGROUND_CREDIT_TASKS: set[asyncio.Task[Any]] = set()

# 15 分鐘雷達共享快取 (bot._latest_radar_data_cache) 的保鮮窗。與
# cogs/trading/portfolio_monitor.py 的 300 秒判定同值：超過即視為過期、改走
# `_fetch_sym_radar_data_slow` 補抓。
_RADAR_FRESH_WINDOW_SECONDS = 300.0

# 每個 (strategy:symbol, bar) 一筆；15 分鐘換 bar 後舊鍵自然被 LRU 擠出。
_ADVICE_CACHE_MAX_SIZE = 256

AdviceDirection = Literal["LONG", "SHORT"]


class EntryAdvice(NamedTuple):
    """進場顧問的判定結果；與使用者無關，可跨使用者共用。"""

    passed: bool
    reason: str
    structure_directive: Optional[str]
    strategy: str
    regime: Optional[str] = None
    regime_reason: Optional[str] = None
    direction: AdviceDirection = "LONG"
    entry_price: Optional[float] = None
    stop_loss: Optional[float] = None
    target: Optional[float] = None
    rr_ratio: Optional[float] = None
    # 多時間框架擠壓進場（多頭建倉）專屬欄位；其餘路徑皆為 None。
    tier: Optional[int] = None
    size_pct: Optional[float] = None
    squeeze_status: Optional[str] = None
    squeeze: Optional[Any] = None  # squeeze_entry.SqueezeEvaluation（面板顯示用）


_ADVICE_CACHE: BoundedCache = BoundedCache(max_size=_ADVICE_CACHE_MAX_SIZE)


def clear_advice_cache() -> None:
    """清空記憶（單元測試用）。"""
    _ADVICE_CACHE.clear()


def _fail_safe(strategy: str, why: str) -> EntryAdvice:
    return EntryAdvice(
        passed=False, reason=why, structure_directive=None, strategy=strategy
    )


def _optional_float(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _positive(value: Any) -> Optional[float]:
    f = _optional_float(value)
    return f if f is not None and f > 0 else None


def _is_short_gamma_from_radar(radar: Optional[Mapping[str, Any]], spot: float) -> bool:
    """依個股 GEX 拓撲判斷是否處於負 Gamma（net_gex < 0、現價低於 Flip 或 PutWall）。"""
    if not isinstance(radar, Mapping):
        return False
    sources: list[Mapping[str, Any]] = []
    for key in ("gex_profile_data", "gex_metrics", "radar_cache"):
        sub = radar.get(key)
        if isinstance(sub, Mapping):
            sources.append(sub)
    sources.append(radar)

    net_gex: Optional[float] = None
    gamma_flip: Optional[float] = None
    put_wall: Optional[float] = None
    for src in sources:
        if net_gex is None:
            net_gex = _optional_float(src.get("net_gex"))
        if gamma_flip is None:
            gamma_flip = _positive(src.get("gamma_flip"))
        if put_wall is None:
            put_wall = _positive(src.get("put_wall"))

    return (
        (net_gex is not None and net_gex < 0.0)
        or (gamma_flip is not None and spot > 0 and spot < gamma_flip)
        or (put_wall is not None and spot > 0 and spot < put_wall)
    )


async def _compute_long_levels(
    symbol: str,
    radar: Dict[str, Any],
    spot: float,
    df_15m: Optional[Any],
    phase1_price: Optional[float],
    is_left_catch: bool,
) -> tuple[Optional[float], Optional[float], Optional[float], Optional[float]]:
    """多頭（現行僅左側路徑使用；擠壓多頭路徑不回傳目標與盈虧比）的 (進場, 停損, 目標, 盈虧比)。任何一項算不出來回 None。

    價位純屬顯示資訊，不影響 `passed`；缺資料時該欄位留空而非自行編造 fallback
    ——`resolve_effective_target` 對 60 日高點／ATR 缺失自有降級階梯。
    """
    from market_analysis.atr_utils import fetch_high_60d
    from market_analysis.dynamic_rollover._shared import resolve_room_threshold_inputs
    from market_analysis.dynamic_rollover.structural_signals import (
        _resolve_canonical_anchor_base,
        _scan_gex_walls,
        _scan_resistance_wall_above_spot,
    )
    from market_analysis.gex_wall_depth import callwall_depth_ok
    from market_analysis.room_threshold import (
        compute_reference_stop,
        resolve_effective_target,
    )

    gex_profile_data = radar.get("gex_profile_data")
    gex = gex_profile_data if isinstance(gex_profile_data, dict) else {}

    put_wall, atr_15m, atr_1d = await resolve_room_threshold_inputs(
        symbol, radar, gex, df_15m, target_spot=spot
    )
    call_wall = _positive(gex.get("call_wall")) or 0.0
    gamma_flip = _positive(radar.get("gamma_flip")) or 0.0
    support_wall, _res, _sg, _rg = _scan_gex_walls(symbol, gex or None, spot=spot)

    entry = spot
    if is_left_catch and phase1_price is not None and 0 < phase1_price < spot:
        # 左側是掛在接刀位等成交，不是追現價。
        entry = phase1_price

    stop: Optional[float] = None
    if atr_15m > 0:
        anchor = _resolve_canonical_anchor_base(
            support_wall, put_wall, call_wall, gamma_flip, 0.0, spot
        )
        stop = compute_reference_stop(spot, anchor, atr_15m, "LONG")

    high_60d = await fetch_high_60d(symbol)
    # 目標只採用通過深度驗證的 CallWall（比照 /x）：edge 牆缺失、不在現價之上或為
    # 遠端薄牆時，重錨到現價上方最大正 GEX 牆；仍無有效牆則傳 0.0（不編造目標）。
    # 僅顯示用；停損錨點仍用 edge 原值。
    gex_prof = gex.get("gex_profile")
    adv = gex.get("adv_dollar_20d")
    target_wall = call_wall
    if target_wall <= spot or not callwall_depth_ok(target_wall, gex_prof, adv):
        target_wall = 0.0
        dyn_res, _ = _scan_resistance_wall_above_spot(symbol, gex, spot)
        if dyn_res > 0 and callwall_depth_ok(dyn_res, gex_prof, adv):
            target_wall = dyn_res
    eff = resolve_effective_target(spot, target_wall, high_60d, atr_1d)
    target = eff.target if eff.target > 0 else None

    rr: Optional[float] = None
    if stop is not None and target is not None and entry - stop > 0 and target > entry:
        rr = (target - entry) / (entry - stop)

    def _r(v: Optional[float]) -> Optional[float]:
        return round(v, 2) if v is not None else None

    return _r(entry), _r(stop), _r(target), _r(rr)


async def _compute_shadow(
    spot: float, radar: Optional[Mapping[str, Any]], ev: Any, r: Any
) -> Optional[dict[str, Any]]:
    """影子否決（僅供前向紀錄）：紀錄器未啟用時不抓日曆；任何例外一律回傳 None。"""
    try:
        from market_analysis import evaluation_recorder

        if not evaluation_recorder.recording_active():
            return None
        from datetime import datetime

        from market_analysis.squeeze_entry import shadow_vetoes
        from market_time import ny_tz

        cal_ok, mev_h = await shadow_vetoes.nearest_macro_event_tte_hours()
        # 信用利差僅供紀錄：逾時／失敗只讓信用欄位為 None；shield 讓背景刷新繼續寫入快取，
        # 並以模組層集合持有 task 強參考（done 後自動移除），避免逾時後被 GC 中斷
        credit: Optional[Mapping[str, Any]] = None
        try:
            from services.credit_spread_service import get_credit_spreads

            credit_task = asyncio.create_task(get_credit_spreads())
            _BACKGROUND_CREDIT_TASKS.add(credit_task)
            credit_task.add_done_callback(_BACKGROUND_CREDIT_TASKS.discard)
            credit = await asyncio.wait_for(
                asyncio.shield(credit_task),
                timeout=shadow_vetoes.SHADOW_CREDIT_TIMEOUT_SECONDS,
            )
        except Exception as ce:
            logger.debug(f"[EntryAdvisor] 信用利差讀取失敗／逾時（略過）: {ce}")
            credit = None
        rd: Mapping[str, Any] = radar or {}
        return shadow_vetoes.compute_shadow_vetoes(
            spot,
            rd,
            getattr(ev.resistance, "atr_1d", None),
            getattr(r, "stop", None),
            rd.get("skew_percentile"),
            mev_h,
            cal_ok,
            datetime.now(ny_tz).date(),
            credit_spreads=credit,
        )
    except Exception as e:
        logger.debug(f"[EntryAdvisor] 影子否決計算失敗（略過）: {e}")
        return None


async def _evaluate_squeeze_long(
    strategy: str,
    symbol: str,
    spot: float,
    regime_value: Optional[str] = None,
    regime_reason: Optional[str] = None,
    *,
    radar: Optional[Mapping[str, Any]] = None,
    session_vwap: Optional[float] = None,
    stop_override: Optional[float] = None,
    max_stop_width_pct: Optional[float] = None,
) -> EntryAdvice:
    """多頭建倉：多時間框架擠壓規則（取代右側六重鐵律，見 docs/strategies/10）。

    只需要 K 線，不依賴期權鏈；否決／降級沿用 `squeeze_entry.vetoes`。價位只給
    進場（現價）與參考停損——B&H 建倉不設目標價，盈虧比因此留空。

    `max_stop_width_pct` 非 None（`/x` 已路由到通道）時，停損與寬度否決改用通道的
    `stop_override`；前向紀錄與影子否決仍記錄原始擠壓策略結果。
    """
    from market_analysis import evaluation_recorder
    from market_analysis.squeeze_entry import evaluate_symbol
    from market_analysis.squeeze_entry.evaluator import apply_channel_stop
    from market_analysis.squeeze_entry.vetoes import resolve_long_entry_vetoes

    eff_vwap = _positive(session_vwap)
    if eff_vwap is None and isinstance(radar, Mapping):
        eff_vwap = _positive(radar.get("session_vwap"))
        if eff_vwap is None:
            rc = radar.get("radar_cache")
            if isinstance(rc, Mapping):
                eff_vwap = _positive(rc.get("session_vwap"))
    is_short_gamma = _is_short_gamma_from_radar(radar, spot)

    vetoes, downgrade = await resolve_long_entry_vetoes(symbol)
    ev = await evaluate_symbol(
        symbol,
        spot,
        vetoes,
        downgrade,
        session_vwap=eff_vwap,
        is_short_gamma=is_short_gamma,
    )
    r = ev.result
    shadow = await _compute_shadow(spot, radar, ev, r)
    evaluation_recorder.record_squeeze_entry(
        symbol,
        spot,
        r,
        ev.matrix,
        ev.resistance,
        regime=regime_value,
        candidate_radar=radar,
        shadow_vetoes=shadow,
        rsi_reentry=ev.rsi_reentry,
    )
    if max_stop_width_pct is not None:
        ev = apply_channel_stop(
            ev,
            stop=stop_override,
            max_stop_width_pct=max_stop_width_pct,
            spot=spot,
        )
        r = ev.result
    reason = r.reason
    if r.resistance_note:
        reason = f"{reason} | {r.resistance_note}"
    return EntryAdvice(
        passed=r.passed,
        reason=reason,
        structure_directive=None,
        strategy=strategy,
        regime=regime_value,
        regime_reason=regime_reason,
        direction="LONG",
        entry_price=round(spot, 2) if r.passed else None,
        stop_loss=r.stop,
        target=None,
        rr_ratio=None,
        tier=r.tier,
        size_pct=r.size_pct,
        squeeze_status=r.status,
        squeeze=ev,
    )


async def _evaluate_uncached(
    strategy: str,
    symbol: str,
    radar: Dict[str, Any],
    spot: float,
    phase1_price: Optional[float],
) -> EntryAdvice:
    from market_analysis.dynamic_rollover.left_side_entry import (
        _confirm_left_entry_signal,
    )
    from market_analysis.dynamic_rollover.models import (
        DynamicRegime,
        ShortEntryEvaluation,
        TradingStrategyMode,
    )
    from market_analysis.dynamic_rollover.short_entry_sizing import (
        build_short_entry_levels,
    )
    from market_analysis.dynamic_rollover.short_side_entry import evaluate_short_entry

    regime_value: Optional[str] = None
    regime_reason: Optional[str] = None
    direction: AdviceDirection = "LONG"
    is_left_catch = False
    short_ev: Optional[ShortEntryEvaluation] = None
    passed: bool
    reason: str
    directive: Optional[str] = None
    df_15m: Optional[Any] = None

    if strategy == TradingStrategyMode.LEFT_SIDE.value:
        is_left_catch = True
        passed, reason, directive = await _confirm_left_entry_signal(
            symbol, radar, spot
        )
    elif strategy == TradingStrategyMode.SHORT_SIDE.value:
        direction = "SHORT"
        short_ev = await evaluate_short_entry(symbol, radar, spot)
    elif strategy == TradingStrategyMode.DYNAMIC.value:
        from market_analysis.dynamic_rollover.regime_classifier import (
            classify_dynamic_regime,
        )

        regime, regime_reason, market_data = await classify_dynamic_regime(
            symbol,
            spot,
            radar.get("gex_profile_data") or {},
            radar.get("uoa") or [],
            candidate_radar=radar,
        )
        regime_value = regime.value
        df_15m = market_data.df_15m
        if regime == DynamicRegime.REGIME_I_LEFT_CATCH:
            is_left_catch = True
            passed, reason, directive = await _confirm_left_entry_signal(
                symbol,
                radar,
                spot,
                df_15m=market_data.df_15m,
                session_vwap=market_data.session_vwap,
                atr_15m=market_data.atr_15m,
            )
        elif regime == DynamicRegime.REGIME_V_BREAKDOWN_CHASE:
            direction = "SHORT"
            short_ev = await evaluate_short_entry(
                symbol,
                radar,
                spot,
                df_15m=market_data.df_15m,
                session_vwap=market_data.session_vwap,
                atr_15m=market_data.atr_15m,
            )
        else:
            # Regime III／III-B／II／IV：多頭建倉一律交給擠壓規則。宏觀鎖定
            # （Regime IV 宏觀分支）由擠壓路徑的否決條件獨立判定；個股 Call Wall
            # 封頂改由擠壓路徑的壓力區閘門處理（見 docs/strategies/10 §1）。
            return await _evaluate_squeeze_long(
                strategy,
                symbol,
                spot,
                regime_value,
                regime_reason,
                radar=radar,
                session_vwap=getattr(market_data, "session_vwap", None),
            )
    else:
        return await _evaluate_squeeze_long(strategy, symbol, spot, radar=radar)

    if direction == "SHORT":
        assert short_ev is not None
        passed = short_ev.all_passed
        reason = short_ev.reason
        directive = short_ev.structure_directive
        entry: Optional[float] = None
        stop: Optional[float] = None
        target: Optional[float] = None
        rr: Optional[float] = None
        if passed:
            levels = build_short_entry_levels(short_ev)
            if levels is None:
                # fail-closed：價位不合法就不推播，與 SHORT_ENTRY 情境同一原則。
                passed = False
                reason = f"{reason} | ⛔ 無法推導合法的做空價位，不推播"
            else:
                entry = levels.entry_price
                stop = levels.stop_price
                target = levels.target_price
                rr = levels.reward_risk_ratio
        return EntryAdvice(
            passed=passed,
            reason=reason,
            structure_directive=directive,
            strategy=strategy,
            regime=regime_value,
            regime_reason=regime_reason,
            direction="SHORT",
            entry_price=entry,
            stop_loss=stop,
            target=target,
            rr_ratio=rr,
        )

    entry_l: Optional[float] = None
    stop_l: Optional[float] = None
    target_l: Optional[float] = None
    rr_l: Optional[float] = None
    if passed:
        try:
            entry_l, stop_l, target_l, rr_l = await _compute_long_levels(
                symbol, radar, spot, df_15m, phase1_price, is_left_catch
            )
        except Exception as e:
            logger.warning(f"[{symbol}] 進場顧問價位計算失敗（僅缺價位欄位）: {e}")
    return EntryAdvice(
        passed=passed,
        reason=reason,
        structure_directive=directive,
        strategy=strategy,
        regime=regime_value,
        regime_reason=regime_reason,
        direction="LONG",
        entry_price=entry_l,
        stop_loss=stop_l,
        target=target_l,
        rr_ratio=rr_l,
    )


async def evaluate_entry_advice(
    strategy: str,
    symbol: str,
    radar: Dict[str, Any],
    spot: float,
    phase1_price: Optional[float] = None,
) -> EntryAdvice:
    """依使用者交易策略對單一標的做進場確認，並在通過時附上價位。

    以 `(strategy:symbol, 15 分鐘 bar)` 記憶；例外一律 fail-safe 回傳未通過，
    且失敗結果不入快取（下一輪仍可重試）。
    """
    from market_analysis.dynamic_rollover.models import TradingStrategyMode

    sym = symbol.upper()
    # 擠壓規則只需要 K 線：RIGHT_SIDE／DYNAMIC 沒有雷達（期權資料）也照常評估，
    # 否則期權流動性差的小型股永遠收不到建議。左側與做空鐵律仍依賴 GEX。
    needs_radar = strategy in (
        TradingStrategyMode.LEFT_SIDE.value,
        TradingStrategyMode.SHORT_SIDE.value,
    )
    if spot <= 0 or (needs_radar and not radar):
        return _fail_safe(strategy, "⛔ 缺少有效現價或雷達資料，本輪略過")

    cache_key = (f"{strategy}:{sym}", current_bar_ts())
    if cache_key in _ADVICE_CACHE:
        cached: EntryAdvice = _ADVICE_CACHE[cache_key]
        return cached

    try:
        advice = await _evaluate_uncached(strategy, sym, radar, spot, phase1_price)
    except Exception as e:
        logger.warning(f"[{sym}] 進場顧問評估失敗 (strategy={strategy}): {e}")
        return _fail_safe(strategy, f"⛔ 進場確認發生例外，本輪略過: {e}")

    _ADVICE_CACHE[cache_key] = advice
    return advice
