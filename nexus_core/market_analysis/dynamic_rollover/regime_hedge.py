"""兩級體制避險引擎（regime-aware hedge）。

- 第一級：大盤 NORMAL 且有多頭現貨跌破 PutWall → PSQ（-1x）局部對沖計畫。
- 第二級：大盤 SHORT_GAMMA_CRITICAL／SYSTEMIC_LIQUIDITY_CRISIS → 結構無勝率者清倉，
  並以 SQQQ／SOXS 對沖或止損轉空；
  -3x 另須通過啟動紅線（VIX≥22、VTS>1、SPY 低於 Flip ≥1%，未知視為未達），否則凍結轉 BOXX。

每位使用者每輪最多產生一筆投資組合層級（symbol="PORTFOLIO"）指令。
本引擎只「算」：不寫 DB、不推播、不讀乾跑旗標（由呼叫端接線處理）。
"""

import asyncio
from dataclasses import replace
from datetime import date, datetime
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from database.notifications import is_notification_enabled
from market_analysis.hy_oas_throttle import (
    INITIAL_HY_OAS_STATE,
    TIER_NORMAL,
    HyOasState,
    format_hy_oas_action_flags,
    format_hy_oas_status_line,
    resolve_throttle_caps,
)
from services.hy_oas_service import get_hy_oas_state

from . import logger
from ._shared import format_cash_impact, sum_gtc_buy_commitment
from .constants import _FALLBACK_TARGET_PRICE_ESTIMATE, CORE_DEFENSE_ETF_SYMBOLS
from .models import RolloverInstruction, RolloverScenario
from .regime_hedge_sizing import (
    BROAD_SP500_SYMBOLS,
    CASH_EQUIVALENT_SYMBOLS,
    INVERSE_ETF_LEVERAGE,
    MINUS3X_ETF_SYMBOLS,
    HedgePlan,
    HedgePosition,
    build_shallow_negative_gamma_plan,
    build_tier1_plan,
    build_tier2_plan,
    equivalent_net_delta_pct,
    evaluate_minus3x_exit,
    is_shallow_negative_gamma,
    is_within_net_delta_guard,
    minus3x_activation_block_reason,
)
from .regime_hedge_timing import (
    is_preliminary_window,
    load_earnings_dates,
    load_macro_freeze_status,
)

_NY_TZ = ZoneInfo("America/New_York")
_HEDGE_ETFS: tuple[str, ...] = ("PSQ", "SH", "SQQQ", "SPXU", "SOXS")


def _resolve_holding_trading_days(
    asset: Dict[str, Any], today_et: date
) -> Optional[int]:
    """解析持倉已持有交易日數（優先讀 holding_trading_days，否則由 acquired_at 推算）。"""
    raw_days = asset.get("holding_trading_days")
    if raw_days is not None and not isinstance(raw_days, bool):
        try:
            return int(raw_days)
        except (TypeError, ValueError):
            pass
    acquired = asset.get("acquired_at")
    if not acquired:
        return None
    try:
        acq_date: Optional[date] = None
        if isinstance(acquired, datetime):
            acq_date = (
                acquired.astimezone(_NY_TZ).date()
                if acquired.tzinfo is not None
                else acquired.date()
            )
        elif isinstance(acquired, date):
            acq_date = acquired
        elif isinstance(acquired, str):
            s = acquired.strip()
            if len(s) >= 10:
                try:
                    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
                    acq_date = (
                        dt.astimezone(_NY_TZ).date()
                        if dt.tzinfo is not None
                        else dt.date()
                    )
                except ValueError:
                    acq_date = date.fromisoformat(s[:10])
        if acq_date is None:
            return None
        from market_time import count_nyse_sessions_after

        return count_nyse_sessions_after(acq_date, today_et)
    except Exception:
        return None


def _has_pending_minus3x_liquidation(user_id: int) -> bool:
    """使用者是否有未結案的 LIVE −3x 清倉排程（同步日曆與 SQLite，須在執行緒中呼叫）。

    只計入「前一交易日起」的列：更舊的殘留列（排程 Cog 會逐筆收尾）絕不可永久壓制避險建議。
    讀取失敗直接拋出，由呼叫端 fail-closed。
    """
    import market_time
    from database.push_engine_state import (
        ACTION_MINUS3X_LIQUIDATE,
        MODE_LIVE,
        has_open_action,
    )
    from market_analysis.mdd_guard import previous_trading_day

    floor_day = previous_trading_day(
        datetime.now(_NY_TZ).date(), market_time.is_nyse_trading_day
    )
    return has_open_action(
        user_id, MODE_LIVE, ACTION_MINUS3X_LIQUIDATE, floor_day.isoformat()
    )


def _pick_tier1_inverse_symbol(symbols: List[str]) -> str:
    """標普 500 寬基持倉以 SH（-1x）對沖，其餘沿用 PSQ（-1x）。"""
    if symbols and all(s.upper() in BROAD_SP500_SYMBOLS for s in symbols):
        return "SH"
    return "PSQ"


def _is_option(asset: Dict[str, Any]) -> bool:
    instrument_type = str(
        asset.get("instrument_type", asset.get("asset_type", "SPOT"))
    ).upper()
    return "OPT" in instrument_type or "CONTRACT" in instrument_type


def _is_hedgeable_long(asset: Dict[str, Any], symbol: str, flagged: set) -> bool:
    """多頭現貨且非現金等價物、非反向 ETF、未被其他情境標記。"""
    return (
        float(asset.get("quantity", 0.0) or 0.0) > 0
        and symbol not in CASH_EQUIVALENT_SYMBOLS
        and symbol not in INVERSE_ETF_LEVERAGE
        and (symbol, "SPOT") not in flagged
    )


async def _fetch_reference_prices(engine: Any) -> Dict[str, float]:
    prices: Dict[str, float] = {}
    for etf in _HEDGE_ETFS:
        try:
            price = float(await engine._resolve_target_reference_price(etf))
        except Exception as e:
            logger.warning(f"[REGIME_HEDGE] 取得 {etf} 參考價失敗: {e}")
            continue
        # 解析器取不到價時回傳備援估計值而非拋例外，視為缺失（股數待確認）
        if price > 0 and price != _FALLBACK_TARGET_PRICE_ESTIMATE:
            prices[etf] = price
    return prices


def _describe_legs(plan: HedgePlan) -> str:
    if not plan.legs:
        return "無新增反向 ETF"
    return "、".join(f"{leg.symbol} ${leg.target_value:,.0f}" for leg in plan.legs)


async def _resolve_hy_oas_state(hy_oas_state: Optional[HyOasState]) -> HyOasState:
    """解析 HY OAS 節流閥狀態；未傳入時經服務層非同步讀取並 fail-safe 退回常態。"""
    if hy_oas_state is not None:
        return hy_oas_state
    try:
        return await get_hy_oas_state()
    except Exception as exc:
        logger.warning(f"[REGIME_HEDGE] 讀取 HY OAS 狀態失敗，退回常態: {exc}")
        return INITIAL_HY_OAS_STATE


def _apply_hy_oas_overlay(
    plan: HedgePlan, reason: str, state: HyOasState
) -> tuple[HedgePlan, str]:
    """HY OAS 節流時將狀態摘要與動作旗標附加至計畫註記與指令理由。"""
    caps = resolve_throttle_caps(state)
    if caps.effective_tier == TIER_NORMAL and not caps.hysteresis_locked:
        return plan, reason

    status_line = format_hy_oas_status_line(state)
    flags = format_hy_oas_action_flags(state)
    extra_notes: list[str] = [f"HY OAS 節流閥：{status_line}"]
    extra_reason_lines: list[str] = [f"HY OAS 節流閥：{status_line}"]
    if flags:
        joined_flags = "／".join(flags)
        extra_notes.append(f"HY OAS 動作旗標：{joined_flags}")
        extra_reason_lines.append(f"HY OAS 動作旗標：{joined_flags}")

    updated_plan = replace(plan, notes=plan.notes + tuple(extra_notes))
    updated_reason = reason + "\n" + "\n".join(extra_reason_lines)
    return updated_plan, updated_reason


async def evaluate_regime_hedge_impl(
    engine: Any,
    get_full_user_context: Any,
    user_id: int,
    portfolio_assets: List[Dict[str, Any]],
    already_flagged_symbols: Optional[set] = None,
    hy_oas_state: Optional[HyOasState] = None,
) -> List[RolloverInstruction]:
    """兩級體制避險：依大盤 regime 產生至多一筆投資組合層級指令。"""
    from market_analysis.index_microstructure import (
        get_market_regime,
        get_market_regime_inputs,
    )

    resolved_hy_oas = await _resolve_hy_oas_state(hy_oas_state)

    try:
        regime = await get_market_regime()
    except Exception as e:
        logger.error(f"取得市場 Regime 失敗: {e}")
        return []

    spot_assets: List[Dict[str, Any]] = [
        a for a in portfolio_assets if not _is_option(a)
    ]
    held_minus3x = [
        a
        for a in spot_assets
        if str(a.get("symbol", "")).upper() in MINUS3X_ETF_SYMBOLS
        and float(a.get("quantity", 0.0) or 0.0) > 0.0
    ]

    # 使用者開啟推播引擎 P0 頻道（/notif_settings: push_engine_p0_risk）時，由
    # Minus3xLiveSchedulerCog 接管 −3x 清倉：若已有未結案的 LIVE 清倉排程就不再產生
    # 任何避險建議（避免在出場日建議加碼 −3x）；排程讀取失敗 fail-closed。
    live_minus3x = is_notification_enabled(user_id, "push_engine_p0_risk")
    if live_minus3x:
        try:
            pending_liquidation = await asyncio.to_thread(
                _has_pending_minus3x_liquidation, user_id
            )
        except Exception as e:
            logger.error(
                f"[REGIME_HEDGE] 讀取 −3x 清倉排程失敗，fail-closed 略過體制避險: {e}"
            )
            return []
        if pending_liquidation:
            logger.info(
                f"[REGIME_HEDGE] 使用者 {user_id} 有未結案的 −3x 清倉排程，略過體制避險"
            )
            return []

    if (
        regime
        not in (
            "NORMAL",
            "SHORT_GAMMA_CRITICAL",
            "SYSTEMIC_LIQUIDITY_CRISIS",
        )
        and not held_minus3x
    ):
        return []

    user_ctx = get_full_user_context(user_id)
    if getattr(user_ctx, "load_failed", False) is True:
        logger.warning(
            f"[REGIME_HEDGE] 使用者 {user_id} 帳戶資料讀取失敗，略過體制避險"
        )
        return []
    cash_reserve = float(user_ctx.cash_reserve) if user_ctx else 0.0

    flagged = already_flagged_symbols or set()
    positions: List[HedgePosition] = []
    for a in spot_assets:
        sym = str(a.get("symbol", "")).upper()
        if not sym:
            continue
        raw_qty = a.get("quantity")
        shares_val: Optional[float] = None
        if raw_qty is not None:
            try:
                shares_val = float(raw_qty)
            except (TypeError, ValueError):
                shares_val = None
        positions.append(
            HedgePosition(
                sym,
                float(a.get("current_value", 0.0) or 0.0),
                shares=shares_val,
                channel=a.get("channel"),
                allow_inverse_3x=a.get("allow_inverse_3x"),
            )
        )

    nav = sum(abs(p.market_value) for p in positions) + cash_reserve
    if nav <= 0:
        return []
    cash_equivalent_value = cash_reserve + sum(
        p.market_value for p in positions if p.symbol in CASH_EQUIVALENT_SYMBOLS
    )

    # 已被 GTC 買單承諾的現金不得再拿去買反向 ETF（現金帳戶無保證金）。
    from database.orders import get_user_active_orders

    try:
        orders = get_user_active_orders(user_id)
    except Exception as e:
        logger.warning(f"[REGIME_HEDGE] 讀取 GTC 委託失敗，視為無承諾: {e}")
        orders = []
    committed = sum_gtc_buy_commitment(orders)
    available = max(0.0, cash_equivalent_value - committed)

    today_et = datetime.now(_NY_TZ).date()
    inputs: Any = None
    inputs_loaded = False

    async def _load_inputs() -> Any:
        nonlocal inputs, inputs_loaded
        if inputs_loaded:
            return inputs
        inputs_loaded = True
        try:
            inputs = await get_market_regime_inputs()
        except Exception as e:
            logger.warning(f"[REGIME_HEDGE] 載入 −3x 啟動紅線輸入失敗: {e}")
            inputs = None
        return inputs

    # 1. 新開對沖前優先檢查既有 −3x（SQQQ／SPXU／SOXS）波段出場紀律
    if held_minus3x:
        regime_inputs = await _load_inputs()
        vts_val = getattr(regime_inputs, "vts_ratio", None) if regime_inputs else None
        spot_val = getattr(regime_inputs, "spy_spot", None) if regime_inputs else None
        flip_val = getattr(regime_inputs, "gamma_flip", None) if regime_inputs else None
        exit_decisions = []
        for a in held_minus3x:
            sym = str(a.get("symbol", "")).upper()
            days = _resolve_holding_trading_days(a, today_et)
            dec = evaluate_minus3x_exit(sym, days, vts_val, spot_val, flip_val)
            if dec.should_exit:
                exit_decisions.append(dec)
        if exit_decisions and live_minus3x:
            # 推播引擎接管 −3x 出場（D11）：不推送舊版 EXIT_MINUS3X 卡，也不落入避險試算
            # （出場日不得建議新增 −3x）；出場提醒由 minus3x_live_scheduler 負責。
            logger.info(
                f"[REGIME_HEDGE] 使用者 {user_id} −3x 出場訊號由推播引擎接管，"
                "略過舊版 EXIT_MINUS3X"
            )
            return []
        if exit_decisions:
            exit_syms_set = {d.symbol for d in exit_decisions}
            exit_syms = tuple(sorted(exit_syms_set))
            exit_value = sum(
                float(a.get("current_value", 0.0) or 0.0)
                for a in held_minus3x
                if str(a.get("symbol", "")).upper() in exit_syms_set
            )
            before = equivalent_net_delta_pct(positions, nav)
            after_positions = [
                p for p in positions if p.symbol.upper() not in exit_syms_set
            ] + [HedgePosition("BOXX", exit_value)]
            after = equivalent_net_delta_pct(after_positions, nav)
            exit_notes: List[str] = [
                f"{d.symbol}：{'；'.join(d.reasons)}" for d in exit_decisions
            ]
            exit_notes.append(
                "−3x 僅限 1–10 個交易日波段；觸發 VTS < 1.00、收復 Gamma Flip 或時間上限時須次日無條件平倉"
            )
            if committed > 0:
                exit_notes.append(
                    f"已預留 GTC 買單承諾 ${committed:,.0f}（BOXX 目標已含此保留額），"
                    f"可動用現金等價物 ${available:,.0f}"
                )
            exit_plan = HedgePlan(
                tier=2,
                mode="EXIT_MINUS3X",
                nav=nav,
                net_delta_before_pct=before,
                net_delta_after_pct=after,
                legs=(),
                liquidate_symbols=exit_syms,
                liquidate_value=exit_value,
                sell_for_funding_value=0.0,
                boxx_target_value=cash_equivalent_value + exit_value,
                within_guard=is_within_net_delta_guard(after),
                minus3x_frozen_reason=None,
                notes=tuple(exit_notes),
            )
            exit_reason = (
                f"🛑 **−3x 波段出場紀律（次日無條件平倉）**\n"
                f"大盤 Regime: `{regime}`；平倉標的：{'、'.join(exit_syms)}。"
            )
            exit_plan, exit_reason = _apply_hy_oas_overlay(
                exit_plan, exit_reason, resolved_hy_oas
            )
            exit_instruction: RolloverInstruction = {
                "symbol": "PORTFOLIO",
                "action": "EXIT_MINUS3X",
                "sell_ratio": 0.0,
                "target_core": "BOXX",
                "reason": exit_reason,
                "scenario": RolloverScenario.REGIME_HEDGE.value,
                "instrument_type": "SPOT",
                "is_manual_override_required": True,
                "limit_price": None,
                "hedge_plan": exit_plan,
                "hedge_tier": 2,
                "is_preliminary": is_preliminary_window(),
                "market_regime": regime,
                "suggested_strategy": (
                    f"無條件次日平倉 −3x（{'、'.join(exit_syms)}）→ 轉入 BOXX"
                ),
                "sell_action": "STC",
                "buy_action_label": "轉入 BOXX",
                "cash_impact": format_cash_impact(exit_value),
            }
            return [exit_instruction]

    if regime not in (
        "NORMAL",
        "SHORT_GAMMA_CRITICAL",
        "SYSTEMIC_LIQUIDITY_CRISIS",
    ):
        return []

    longs = [
        a
        for a in spot_assets
        if _is_hedgeable_long(a, str(a.get("symbol", "")).upper(), flagged)
    ]

    if regime == "NORMAL":
        broken = [
            str(a.get("symbol", "")).upper()
            for a in longs
            if float(a.get("put_wall", 0.0) or 0.0) > 0
            and float(a.get("spot_price", 0.0) or 0.0) > 0
            and float(a.get("spot_price", 0.0)) < float(a.get("put_wall", 0.0))
        ]
        if not broken:
            return []
        inv_sym = _pick_tier1_inverse_symbol(broken)
        prices = await _fetch_reference_prices(engine)
        plan = build_tier1_plan(
            positions, nav, broken, available, prices, inverse_symbol=inv_sym
        )
        if not plan.legs:
            return []
        tier = 1
        trigger_text = f"持股跌破 PutWall：{'、'.join(broken)}"
        strategy = (
            f"第一級：{plan.legs[0].symbol} 局部對沖 "
            f"{plan.legs[0].target_value / nav:.0%} NAV"
        )
    else:
        liquidate: List[str] = []
        for a in longs:
            symbol = str(a.get("symbol", "")).upper()
            if (
                a.get("asset_class") != "SATELLITE"
                or symbol in CORE_DEFENSE_ETF_SYMBOLS
            ):
                continue
            try:
                is_no_edge, _, _ = await engine._evaluate_structural_no_edge(
                    symbol=symbol,
                    spot=float(a.get("spot_price", 0.0) or 0.0),
                    put_wall=float(a.get("put_wall", 0.0) or 0.0),
                    gamma_flip=float(a.get("gamma_flip", 0.0) or 0.0),
                    atr_14=float(a.get("atr_14", 0.0) or 0.0),
                    sqz_mom=float(a.get("sqz_mom", 0.0) or 0.0),
                    skew=float(a.get("skew", 0.0) or 0.0),
                    price_15m_close=float(
                        a.get("price_15m_close", a.get("spot_price", 0.0)) or 0.0
                    ),
                    gex_profile_data=a.get("gex_profile_data"),
                    asset_class="SPOT",
                    call_wall=float(a.get("call_wall", 0.0) or 0.0),
                    hvn=float(a.get("hvn", 0.0) or 0.0),
                    uoa_list=a.get("uoa", []),
                )
            except Exception as e:
                logger.warning(f"[REGIME_HEDGE] {symbol} 結構無勝率判定失敗，略過: {e}")
                continue
            if is_no_edge:
                liquidate.append(symbol)

        regime_inputs = await _load_inputs()
        prices = await _fetch_reference_prices(engine)

        if regime_inputs is not None and is_shallow_negative_gamma(
            regime_inputs.spy_spot, regime_inputs.gamma_flip
        ):
            kept_broken = [
                str(a.get("symbol", "")).upper()
                for a in longs
                if str(a.get("symbol", "")).upper() not in set(liquidate)
                and float(a.get("put_wall", 0.0) or 0.0) > 0
                and float(a.get("spot_price", 0.0) or 0.0) > 0
                and float(a.get("spot_price", 0.0)) < float(a.get("put_wall", 0.0))
            ]
            inv_sym = _pick_tier1_inverse_symbol(kept_broken)
            plan = build_shallow_negative_gamma_plan(
                positions,
                nav,
                liquidate,
                kept_broken,
                available,
                prices,
                tier=2,
                inverse_symbol=inv_sym,
            )
            if not plan.legs and not plan.liquidate_symbols:
                return []
            tier = 2
            trigger_text = (
                f"淺負 Gamma 區減碼清倉：{'、'.join(plan.liquidate_symbols)}"
                if plan.liquidate_symbols
                else f"淺負 Gamma 區局部 −1x 對沖：{'、'.join(kept_broken)}"
            )
            strategy = f"淺負 Gamma 區：優先直接減碼轉 BOXX（{_describe_legs(plan)}）"
        else:
            long_symbols = sorted(
                {
                    str(a.get("symbol", "")).upper()
                    for a in spot_assets
                    if _is_hedgeable_long(a, str(a.get("symbol", "")).upper(), set())
                }
            )
            earnings_dates: Dict[str, Optional[date]] = {}
            try:
                earnings_dates = await load_earnings_dates(long_symbols)
            except Exception as e:
                logger.warning(f"[REGIME_HEDGE] 載入財報日失敗: {e}")
            frozen_reason: Optional[str] = None
            try:
                status = await load_macro_freeze_status()
                if status.frozen:
                    frozen_reason = status.reason_text()
            except Exception as e:
                logger.warning(f"[REGIME_HEDGE] 載入總經凍結狀態失敗: {e}")
                # fail-closed：讀取失敗時保守凍結新建 -3x
                frozen_reason = "總經凍結狀態讀取失敗，保守凍結新建 −3x 反向 ETF"

            # −3x 啟動紅線（fail-closed：資料不足視為未達）
            redline_reason: Optional[str]
            if regime_inputs is None:
                redline_reason = (
                    "−3x 啟動紅線資料不足（VIX／VTS／Gamma Flip 無法取得），"
                    "保守凍結新建 −3x 反向 ETF"
                )
            else:
                redline_reason = minus3x_activation_block_reason(
                    regime_inputs.vix,
                    regime_inputs.vts_ratio,
                    regime_inputs.spy_spot,
                    regime_inputs.gamma_flip,
                )
            frozen_reason = (
                "；".join(r for r in (frozen_reason, redline_reason) if r) or None
            )

            plan = build_tier2_plan(
                positions,
                nav,
                liquidate,
                available,
                prices,
                earnings_dates,
                today_et,
                frozen_reason,
            )
            if not plan.legs and not plan.liquidate_symbols:
                return []
            tier = 2
            trigger_text = (
                f"結構無勝率清倉：{'、'.join(plan.liquidate_symbols)}"
                if plan.liquidate_symbols
                else "無清倉標的"
            )
            mode_label = "止損轉空" if plan.mode == "STOP_SHORT" else "對沖"
            strategy = f"第二級：{mode_label}（{_describe_legs(plan)}）"

    if committed > 0:
        # 被 GTC 買單承諾的現金等價物必須留在 BOXX 目標內，避免使用者誤賣。
        reserved = cash_equivalent_value - available
        note = (
            f"已預留 GTC 買單承諾 ${committed:,.0f}（BOXX 目標已含此保留額），"
            f"可動用現金等價物 ${available:,.0f}"
        )
        plan = replace(
            plan,
            boxx_target_value=plan.boxx_target_value + reserved,
            notes=plan.notes + (note,),
        )

    target_core = "/".join(leg.symbol for leg in plan.legs) or "BOXX"
    recovered = plan.liquidate_value + plan.sell_for_funding_value
    reason = (
        f"🛡️ **兩級體制避險（第{tier}級）**\n"
        f"大盤 Regime: `{regime}`；{trigger_text}；模式: {plan.mode}。"
    )
    plan, reason = _apply_hy_oas_overlay(plan, reason, resolved_hy_oas)
    instruction: RolloverInstruction = {
        "symbol": "PORTFOLIO",
        "action": "HEDGE_TIER1" if tier == 1 else "HEDGE_TIER2",
        "sell_ratio": 0.0,
        "target_core": target_core,
        "reason": reason,
        "scenario": RolloverScenario.REGIME_HEDGE.value,
        "instrument_type": "SPOT",
        "is_manual_override_required": True,
        "limit_price": None,
        "hedge_plan": plan,
        "hedge_tier": tier,
        "is_preliminary": is_preliminary_window(),
        "market_regime": regime,
        "suggested_strategy": strategy,
        "sell_action": "STC",
        "buy_action_label": f"買入 {target_core}" if plan.legs else "轉入 BOXX",
        "cash_impact": format_cash_impact(recovered),
    }
    return [instruction]
