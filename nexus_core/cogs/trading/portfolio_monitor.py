"""
cogs/trading/portfolio_monitor.py

真實持倉風險動態審計 (每 15 分鐘)：DITM、Gamma Fragility、動態轉倉，以及 VTR 監控。
"""

from typing import Any, Dict, List, Mapping, Optional, cast
import logging
from datetime import datetime, time
from zoneinfo import ZoneInfo

from discord.ext import tasks, commands

import config
import database
import market_time
from database.notification_channels import NotificationKey, resolve_rollover_channel
from database.rollover_audit import (
    DELIVERY_DRY_RUN,
    DELIVERY_NOT_QUEUED,
    DELIVERY_QUEUED,
)
from services import mdd_guard_service
from services.notification_dispatcher import is_channel_enabled, notify
from services.notification_dispatch_recorder import (
    DispatchRecord,
    flush_dispatch_records,
    rollover_dispatch_record,
)
from services.trading_service import TradingService
from market_analysis.dynamic_rollover import (
    DynamicRolloverEngine,
    CORE_DEFENSE_ETF_SYMBOLS,
    ShortCandidateInput,
)
from market_analysis.dynamic_rollover.models import (
    DynamicRegime,
    RolloverInstruction,
    RolloverScenario,
    TradingStrategyMode,
)
from market_analysis.dynamic_rollover.constants import (
    _TRANSITION_PATH1_VWAP_VOLUME_MULT,
)
from market_analysis.ghost_trader import GhostTrader
from market_analysis.mdd_lockout_policy import (
    RED_LOCKOUT_CASH_TARGET,
    extract_mdd_quotes,
    red_lockout_block_reason,
    redirect_exit_instruction,
)
from cogs.embed_builder import (
    build_vtr_stats_embed,
    create_profit_lock_alert_embed,
    create_gamma_fragility_embed,
    create_option_defense_alert_embed,
)
from cogs.embed_builders.regime_hedge_embeds import create_regime_hedge_embed
from cogs.embed_builders.rollover_embeds import (
    create_advisory_levels_embed,
    create_dynamic_rollover_embed,
    create_covered_call_overlay_embed,
    create_covered_call_profit_lock_embed,
    create_protective_put_embed,
    create_short_entry_embed,
    create_transition_pyramid_embed,
    create_transition_ratchet_embed,
)

ny_tz = ZoneInfo("America/New_York")
logger = logging.getLogger(__name__)


def regime_hedge_dedup_suffix(ins: Mapping[str, Any]) -> str:
    """REGIME_HEDGE 去重鍵後綴：納入級別／模式／預警或確定版。

    同日預警版與確定版各發一次；第二級由 HEDGE 轉 STOP_SHORT、SHALLOW_NEG_GAMMA
    或 EXIT_MINUS3X 亦各自獨立去重。其他情境回傳空字串。
    """
    if ins.get("scenario") != "REGIME_HEDGE":
        return ""
    plan = ins.get("hedge_plan")
    tier = getattr(plan, "tier", ins.get("hedge_tier"))
    mode = getattr(plan, "mode", "NA")
    phase = "PRELIM" if ins.get("is_preliminary") else "FINAL"
    # 含 −3x 腿（SQQQ／SPXU／SOXS）者另加 _X3，避免「紅線未達→BOXX」卡片吞掉同日稍後的 −3x 卡片
    legs = getattr(plan, "legs", ()) or ()
    x3 = any(
        str(getattr(leg, "symbol", "")).upper() in ("SQQQ", "SPXU", "SOXS")
        for leg in legs
    )
    return f"_T{tier}_{mode}_{phase}" + ("_X3" if x3 else "")


def is_regime_hedge_tier1_dry_run(ins: Mapping[str, Any]) -> bool:
    """第一級（NORMAL 盤 PSQ 局部對沖）在旗標開啟時只乾跑；第二級不受影響。"""
    return (
        ins.get("scenario") == "REGIME_HEDGE"
        and ins.get("hedge_tier") == 1
        and bool(config.REGIME_HEDGE_TIER1_DRY_RUN)
    )


portfolio_scanner_times = [
    time(hour=h, minute=m, tzinfo=ny_tz) for h in range(24) for m in (5, 20, 35, 50)
]


def _redirect_embed_rotation_text(embed: Any) -> None:
    """通用轉倉卡的 HOLD 版面固定寫「轉入 VOO」；紅燈期間改為現金等價物。"""
    for index, field in enumerate(list(getattr(embed, "fields", []))):
        value = str(field.value)
        if "轉入 VOO" in value:
            embed.set_field_at(
                index,
                name=field.name,
                value=value.replace("轉入 VOO", f"轉入 {RED_LOCKOUT_CASH_TARGET}"),
                inline=field.inline,
            )


def _resolve_next_negative_node(gex_profile_data: Any, spot: float) -> float:
    """現價下方第一個顯著負 GEX 節點；任何失敗回傳 0.0 (出場矩陣退回原行為)。"""
    try:
        from market_analysis.dynamic_rollover.short_side_entry import (
            _find_next_negative_gex_peak,
        )

        return float(_find_next_negative_gex_peak(gex_profile_data, spot))
    except Exception:
        return 0.0


class PortfolioMonitorCog(commands.Cog):
    """真實持倉風險審計 + VTR 監控排程。"""

    def __init__(self, bot: Any) -> None:
        self.bot = bot
        self.trading_service = TradingService(bot)
        self.rollover_engine = DynamicRolloverEngine()
        self.monitor_real_portfolio_task.start()
        self.monitor_vtr_task.start()

    async def cog_unload(self) -> None:
        self.monitor_real_portfolio_task.cancel()
        self.monitor_vtr_task.cancel()

    async def _build_symbol_metrics(
        self, sym: str, r_data: Optional[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """彙整單一標的的量化指標快照，供現貨與期權部位共用同一份計算結果。"""
        fallback_metrics: Dict[str, Any] = {
            "spot_price": 0.0,
            "price_15m_close": 0.0,
            "price_15m_open": 0.0,
            "ivr": None,
            "ivr_drop": 0.0,
            "max_pain": 0.0,
            "put_wall": 0.0,
            "call_wall": 0.0,
            "previous_call_wall": 0.0,
            "previous_put_wall": 0.0,
            "next_negative_node": 0.0,
            "is_uoa_sweep": False,
            "gamma_flip": 0.0,
            "sqz_mom": 0.0,
            "skew": 0.0,
            "atr_14": 0.0,
            "atr_15m": 0.0,
            "hvn": 0.0,
            "lvn": 0.0,
            "dte": 99,
            "iv_term_structure_status": None,
            "uoa": [],
            "vwap_loss_with_volume": False,
            "session_vwap": 0.0,
            "vwap_reclaim_with_volume": False,
        }
        if not r_data:
            return fallback_metrics
        try:
            # 追蹤 IVR 變動量 (供期權快速通道偵測 IV 崩塌)。IVR 未知時為 None：
            # 過去 radar slow path 把未知 IVR 存成 0.0，前值 60 → 本輪「0.0」會被
            # 判成 IVR 驟降 60 點 (IV 崩塌快速出場)。未知時不計算 ivr_drop，也
            # 不覆寫前值快取。
            _ivr_raw = (r_data.get("iv_metrics") or {}).get("iv_rank")
            curr_ivr: Optional[float] = (
                float(_ivr_raw) if _ivr_raw is not None else None
            )
            ivr_drop_val = 0.0
            if curr_ivr is not None:
                try:
                    from database.cache import get_kv_cache, save_kv_cache

                    prev_ivr_val = get_kv_cache(f"prev_ivr_{sym.upper()}")
                    if prev_ivr_val is not None:
                        prev_ivr = float(prev_ivr_val)
                        if prev_ivr > curr_ivr:
                            ivr_drop_val = prev_ivr - curr_ivr
                    await save_kv_cache(f"prev_ivr_{sym.upper()}", curr_ivr)
                except Exception:
                    pass

            atr_val = float(r_data.get("atr_14", 0.0))
            atr_15m_val = float(r_data.get("atr_15m", 0.0))
            spot_val = float(
                r_data.get("quote", {}).get("c", 0.0) if r_data.get("quote") else 0.0
            )

            # TP3-終局平倉 (微觀結構出場決策矩陣)：15m VWAP 帶量失守判定。重用既有
            # vwap_utils.fetch_session_vwap 與 price_volume_alert.get_confirmed_15m_bar
            # (20 根回看均量)，不新創量能定義；「帶量」門檻沿用 opportunity_cost.py
            # 條件一/price_volume_alert.py 預設值皆為 1.5x 的既有慣例。任何抓取失敗
            # 一律 fail-safe 判定為 False，不視為觸發。
            vwap_loss_with_volume = False
            session_vwap_val = 0.0
            # 動態調整狀態切換引擎切換路徑 1 (左側部位進化為右側動能倉) 所需的
            # 15m 收盤帶量站上 VWAP 訊號，與上方 TP3 的 vwap_loss_with_volume
            # 共用同一次 fetch_session_vwap/get_confirmed_15m_bar 呼叫結果，
            # 零額外網路成本，僅方向相反 (站上而非跌破)。
            vwap_reclaim_with_volume = False
            # 微觀結構出場決策矩陣的 SPOT 軌道 (15m 實體 K 線收盤過濾) 所依據的
            # 收盤價。取自下方同一次 get_confirmed_15m_bar 呼叫的**已收盤**
            # K 棒，零額外網路成本。抓取失敗或尚無足夠已收盤 K 棒時退回現價
            # (等同此欄位過去的行為)，確保降級時不會讓判定失去輸入。
            confirmed_close_val = spot_val
            confirmed_open_val = spot_val
            confirmed_bar: Any = None
            # 已收盤 15m K 棒獨立一個 try：price_15m_close 現在是所有 SPOT 部位
            # 結構性停損的判定依據，不應因為不相干的 Session VWAP 抓取失敗而
            # 被一併降級退回現價 (兩者是彼此獨立的資料源)。
            try:
                from market_analysis.price_volume_alert import get_confirmed_15m_bar

                confirmed_bar = await get_confirmed_15m_bar(sym)
                if confirmed_bar is not None and confirmed_bar.close > 0:
                    confirmed_close_val = float(confirmed_bar.close)
                    if confirmed_bar.open is not None and confirmed_bar.open > 0:
                        confirmed_open_val = float(confirmed_bar.open)
                    else:
                        # 只拿到收盤價、拿不到開盤價時，退回**該根的收盤價**而非
                        # 現價：退回現價會讓「實體陰線」判定變成 close < 現價，
                        # 在破位後反彈的情境下把收紅的 K 棒誤判為陰線而觸發平倉。
                        # 退回收盤價則使實體為零 (非陰線)，方向上 fail-safe。
                        confirmed_open_val = confirmed_close_val
                else:
                    logger.warning(
                        f"[{sym}] 無可用的已收盤 15m K 棒，price_15m_close 降級退回現價 "
                        f"${spot_val:.2f} (SPOT 軌道本輪等同即時價判定)"
                    )
            except Exception as e:
                logger.warning(
                    f"[{sym}] 已收盤 15m K 棒抓取失敗，price_15m_close 降級退回現價: {e}"
                )

            try:
                from market_analysis.vwap_utils import fetch_session_vwap

                session_vwap = await fetch_session_vwap(sym, force_refresh=True)
                session_vwap_val = session_vwap
                if (
                    session_vwap > 0
                    and confirmed_bar is not None
                    and confirmed_bar.avg_volume > 0
                    and confirmed_bar.close < session_vwap
                    and confirmed_bar.volume >= confirmed_bar.avg_volume * 1.5
                ):
                    vwap_loss_with_volume = True
                if (
                    session_vwap > 0
                    and confirmed_bar is not None
                    and confirmed_bar.avg_volume > 0
                    and confirmed_bar.close > session_vwap
                    and confirmed_bar.volume
                    >= confirmed_bar.avg_volume * _TRANSITION_PATH1_VWAP_VOLUME_MULT
                ):
                    vwap_reclaim_with_volume = True
            except Exception as e:
                logger.warning(f"[{sym}] VWAP 帶量站上/失守判定計算失敗: {e}")

            raw_max_pain = r_data.get("max_pain")
            max_pain_val = (
                float(raw_max_pain.get("max_pain") or 0.0)
                if isinstance(raw_max_pain, dict)
                else (float(raw_max_pain) if raw_max_pain else 0.0)
            )
            # 標的層級快照不帶 DTE：雷達已移除 `nearest_dte`（它曾是該標的最近一個
            # 到期日，SPY 等每日到期標的恆為 0，不是任何一張持倉合約的到期日）。
            # 過去把它當成部位 DTE，使長天期期權落入 dte<=1 的強制結算保護、
            # 現貨部位誤觸 TP3 (dte<=5)。現貨無到期概念維持 99；期權部位的 DTE
            # 一律由 _build_option_asset_entry 依合約自身 expiry 計算。
            dte_val = 99

            prev_call_wall_val = float(
                r_data.get("previous_call_wall")
                or (
                    r_data.get("gex_profile_data", {}).get("previous_call_wall", 0.0)
                    if isinstance(r_data.get("gex_profile_data"), dict)
                    else 0.0
                )
                or 0.0
            )
            # 做空部位 TP2-空間擴展的「支撐牆向下遷移」判定所需，取數路徑完全
            # 鏡像上方的 previous_call_wall（radar payload > gex_profile_data >
            # market_cache 持久化欄位，見 v074）。
            prev_put_wall_val = float(
                r_data.get("previous_put_wall")
                or (
                    r_data.get("gex_profile_data", {}).get("previous_put_wall", 0.0)
                    if isinstance(r_data.get("gex_profile_data"), dict)
                    else 0.0
                )
                or 0.0
            )
            if prev_call_wall_val <= 0 or prev_put_wall_val <= 0:
                try:
                    from database.market_cache import (
                        WALL_TRACKING_EXPIRY,
                        get_market_cache,
                    )

                    mc = get_market_cache(sym, WALL_TRACKING_EXPIRY)
                    if mc:
                        if (
                            prev_call_wall_val <= 0
                            and mc.get("previous_call_wall") is not None
                        ):
                            prev_call_wall_val = float(mc["previous_call_wall"] or 0.0)
                        if (
                            prev_put_wall_val <= 0
                            and mc.get("previous_put_wall") is not None
                        ):
                            prev_put_wall_val = float(mc["previous_put_wall"] or 0.0)
                except Exception:
                    pass

            return {
                "spot_price": spot_val,
                # 真正的 15m 已收盤實體 K 棒收盤價 (非現價)。此欄位是微觀結構
                # 出場決策矩陣 SPOT 軌道與 Transition Engine 路徑 2/3 的判定
                # 依據；OPTIONS 快速通道另行使用 spot_price，不受影響。
                "price_15m_close": confirmed_close_val,
                # 同一根已收盤 K 棒的開盤價，供 Transition Engine 路徑 2 判定
                # 「實體陰線」(close < open) 之用。
                "price_15m_open": confirmed_open_val,
                "ivr": curr_ivr,
                "ivr_drop": ivr_drop_val,
                "max_pain": max_pain_val,
                "put_wall": float(
                    r_data.get("gex_profile_data", {}).get("put_wall", 0.0) or 0.0
                )
                if isinstance(r_data.get("gex_profile_data"), dict)
                else 0.0,
                "call_wall": float(
                    r_data.get("gex_profile_data", {}).get("call_wall", 0.0) or 0.0
                )
                if isinstance(r_data.get("gex_profile_data"), dict)
                else 0.0,
                "previous_call_wall": prev_call_wall_val,
                "previous_put_wall": prev_put_wall_val,
                # 現價下方第一個顯著負 GEX 節點。做空出場矩陣在現價已跌破 Put Wall
                # 時以它取代 Put Wall 作為 TP1/TP2 目標牆——否則破位追空部位一登錄
                # 就落在「跌破 Put Wall 1.5%」的 TP2 內。
                "next_negative_node": _resolve_next_negative_node(
                    r_data.get("gex_profile_data"), spot_val
                ),
                "is_uoa_sweep": len(r_data.get("uoa", [])) > 0
                if r_data.get("uoa")
                else False,
                "gamma_flip": float(
                    r_data.get("gex_profile_data", {}).get("gamma_flip", 0.0) or 0.0
                )
                if isinstance(r_data.get("gex_profile_data"), dict)
                else 0.0,
                "sqz_mom": float(
                    r_data.get("psq_result", {}).get("momentum_value", 0.0)
                    if r_data.get("psq_result")
                    else 0.0
                ),
                "skew": float(r_data.get("skew", 0.0) if r_data.get("skew") else 0.0),
                "atr_14": atr_val,
                "atr_15m": atr_15m_val,
                "hvn": float(
                    r_data.get("vp_data", {}).get("hvn") or 0.0
                    if isinstance(r_data.get("vp_data"), dict)
                    else 0.0
                ),
                "lvn": float(
                    r_data.get("vp_data", {}).get("lvn") or 0.0
                    if isinstance(r_data.get("vp_data"), dict)
                    else 0.0
                ),
                "dte": dte_val,
                "iv_term_structure_status": (
                    r_data.get("iv_metrics", {}).get("iv_term_structure_status")
                    if isinstance(r_data.get("iv_metrics"), dict)
                    else None
                ),
                "uoa": r_data.get("uoa", []) or [],
                "vwap_loss_with_volume": vwap_loss_with_volume,
                "session_vwap": session_vwap_val,
                "vwap_reclaim_with_volume": vwap_reclaim_with_volume,
            }
        except Exception as parse_ex:
            logger.error(f"Failed to parse radar data for {sym}: {parse_ex}")
            return fallback_metrics

    @staticmethod
    def _build_option_asset_entry(
        opt_sym: str,
        quantity: float,
        mid_price: float,
        bid: float,
        ask: float,
        metrics: Dict[str, Any],
        r_data: Optional[Dict[str, Any]],
        strike: Optional[float] = None,
        expiry: Optional[str] = None,
        opt_type: Optional[str] = None,
        iv: float = 0.0,
        asset_id: Optional[int] = None,
        dynamic_strategy_state: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """組裝單筆多頭期權持倉的 asset_entry，供動態轉倉引擎評估迴圈使用。

        選擇權合約本身恆為戰術性部位：即使標的是 CORE 防禦 ETF，也不套用
        CORE 的無上限配置假設，避免
        evaluate_covered_call_overlay 誤處理。期權部位無法從既有資料推導
        單筆成本基礎 (見 anti_washout.py 的 acquired_at 估算邏輯)，
        avg_cost/acquired_at 明確降級為 0.0/None。

        TP3-終局平倉 (微觀結構出場決策矩陣)：Delta 現算自 strike/expiry/
        opt_type/iv（皆為呼叫端既有 get_option_chain_mid_iv() 批次抓取的
        副產品，此前僅 mid/bid/ask 被保留、iv 遭丟棄），零新增網路成本。
        任一輸入缺失/計算失敗時 delta 維持 None，TP3 的 Delta 子條件優雅
        略過（不視為觸發）。
        """
        delta_val: Optional[float] = None
        spot_price = float(metrics.get("spot_price", 0.0))
        # 合約自身的 DTE（ET 日期差）。expiry 缺失/格式錯誤時退回 99
        # (NORMAL_EXECUTION)——不可沿用標的層級 metrics["dte"]。
        contract_dte = 99
        if expiry is not None:
            try:
                contract_dte = market_time.days_to_expiry_et(expiry)
            except (TypeError, ValueError) as e:
                logger.warning(f"[{opt_sym}] 合約到期日 {expiry!r} 解析失敗: {e}")
        if (
            strike is not None
            and expiry is not None
            and opt_type is not None
            and iv > 0
            and spot_price > 0
            and float(strike) > 0
        ):
            try:
                from market_analysis.greeks import calculate_greeks

                t_years = market_time.years_to_expiry(expiry)
                greeks = calculate_greeks(
                    str(opt_type).lower(), spot_price, float(strike), t_years, iv, 0.0
                )
                delta_val = float(greeks.get("delta", 0.0))
            except Exception as e:
                logger.warning(f"[{opt_sym}] TP3 Delta 計算失敗: {e}")

        return {
            "symbol": opt_sym,
            "asset_id": asset_id,
            "dynamic_strategy_state": dynamic_strategy_state,
            "asset_class": "SATELLITE",
            "instrument_type": "OPTIONS_CONTRACT",
            "quantity": quantity,
            "current_value": quantity * mid_price * 100.0,
            "max_allocation_pct": 0.3,
            "spot_price": metrics["spot_price"],
            "price_15m_close": metrics.get("price_15m_close", metrics["spot_price"]),
            "price_15m_open": metrics.get("price_15m_open", metrics["spot_price"]),
            "ivr": metrics["ivr"],
            "ivr_drop": metrics.get("ivr_drop", 0.0),
            "max_pain": metrics["max_pain"],
            "put_wall": metrics["put_wall"],
            "call_wall": metrics["call_wall"],
            "previous_call_wall": metrics.get("previous_call_wall", 0.0),
            "previous_put_wall": metrics.get("previous_put_wall", 0.0),
            "next_negative_node": metrics.get("next_negative_node", 0.0),
            "is_uoa_sweep": metrics["is_uoa_sweep"],
            "gamma_flip": metrics.get("gamma_flip", 0.0),
            "sqz_mom": metrics.get("sqz_mom", 0.0),
            "skew": metrics.get("skew", 0.0),
            "atr_14": metrics.get("atr_14", 0.0),
            "atr_15m": metrics.get("atr_15m", 0.0),
            "hvn": metrics.get("hvn", 0.0),
            "lvn": metrics.get("lvn", 0.0),
            "dte": contract_dte,
            "iv_term_structure_status": metrics.get("iv_term_structure_status"),
            "gex_profile_data": r_data.get("gex_profile_data", {}) if r_data else {},
            "avg_cost": 0.0,
            "psq_result": r_data.get("psq_result", {}) if r_data else {},
            "acquired_at": None,
            "bid": bid,
            "ask": ask,
            "uoa": metrics.get("uoa", []),
            "vwap_loss_with_volume": metrics.get("vwap_loss_with_volume", False),
            "session_vwap": metrics.get("session_vwap", 0.0),
            "vwap_reclaim_with_volume": metrics.get("vwap_reclaim_with_volume", False),
            "delta": delta_val,
        }

    # ==========================================
    # 🚀 真實持倉風險動態審計 (每 15 分鐘，於 :05、:20、:35、:50 執行，
    # 固定落後 SchedulerCog.dynamic_market_scanner 5 分鐘以消費其共用雷達快取)
    # ==========================================
    @tasks.loop(time=portfolio_scanner_times)
    async def monitor_real_portfolio_task(self) -> None:
        """每 15 分鐘審計真實持倉風險 (DITM & Gamma Fragility)"""
        if not getattr(self.bot, "_is_leader_instance", True):
            return
        is_rth = bool(market_time.is_market_open())
        is_extended_23x5 = (not is_rth) and market_time.is_equity_23x5_open()
        if not is_rth and not is_extended_23x5:
            return

        from services.llm_service import is_memory_safe

        if not is_memory_safe():
            logger.warning("🛡️ [NRO] 記憶體水位過高 (RAM+Swap > 85%)，跳過本輪審計。")
            return

        if not is_rth:
            await self._run_extended_hours_downside_monitor()
            return

        logger.info("🛡️ [NRO] 開始執行真實持倉風險審計...")
        # 前向蒐集：本週期內的 Regime 分類、進場判定與出場分層訊號紀錄都標記為此
        # 來源，週期結束時一次批次寫入 (market_analysis/evaluation_recorder.py)。
        from market_analysis import evaluation_recorder

        eval_source_token = evaluation_recorder.set_evaluation_source(
            "PORTFOLIO_MONITOR"
        )
        try:
            risk_events = await self.trading_service.audit_real_portfolio_risk()

            # 三類事件在條件成立期間每 15 分鐘都會重新產生，過去沒有任何去重，
            # 同一則警報一天可重發數十次。改為每日一次（PROFIT_LOCK 以標的 + DTE
            # 區分不同到期日的合約）。
            risk_today_str = datetime.now(market_time.ny_tz).strftime("%Y%m%d")
            for event in risk_events:
                uid = event["uid"]
                if event["type"] == "PROFIT_LOCK":
                    await notify(
                        self.bot,
                        uid,
                        "trim_profit_lock",
                        embed=create_profit_lock_alert_embed(event),
                        dedup_key=(
                            f"profit_lock_alert_{uid}_{event.get('symbol')}_"
                            f"{event.get('dte')}_{risk_today_str}"
                        ),
                        # DITM（Delta ≥ 0.85）期權約等於 1 單位標的曝險；
                        # 鎖定獲利以「該曝險出場」近似
                        record=DispatchRecord(
                            symbol=str(event.get("symbol") or ""),
                            signal_kind="EXIT",
                            scenario="PROFIT_LOCK",
                            action="PROFIT_LOCK",
                        ),
                    )

                elif event["type"] == "GAMMA_FRAGILITY":
                    await notify(
                        self.bot,
                        uid,
                        "defense_gamma_fragility",
                        embed=create_gamma_fragility_embed(event),
                        dedup_key=f"gamma_fragility_alert_{uid}_{risk_today_str}",
                    )

                elif event["type"] == "MARGIN_API":
                    from cogs.embed_builders.alert_embeds import (
                        create_margin_api_alert_embed,
                    )

                    await notify(
                        self.bot,
                        uid,
                        "defense_margin_call",
                        embed=create_margin_api_alert_embed(event["ratio"]),
                        dedup_key=f"margin_api_alert_{uid}_{risk_today_str}",
                    )

            import asyncio
            from database.holdings import get_all_holdings

            all_holdings = await asyncio.to_thread(get_all_holdings)

            # 🚀 動態轉倉引擎：真實期權持倉併入評估迴圈 (Feature Flag，預設關閉)。
            # 僅納入多頭買方部位 (quantity > 0) 至 Scenario 3/4 的 SATELLITE
            # 評估迴圈；空頭 (STO) 部位風險輪廓相反 (時間價值衰減對我方有利)，
            # 依賴權利金即時報價，故直接在下方與 long_option_trades 共用同一批
            # quote_sem (Semaphore(3)) 抓取 mid 報價後，送入獨立的
            # evaluate_short_option_profit_lock 處理 (見 short_option_trades)。
            long_option_trades: List[Dict[str, Any]] = []
            short_option_trades: List[Dict[str, Any]] = []
            if config.ENABLE_OPTIONS_ROLLOVER_INGESTION:
                from database.portfolio import get_all_trade_positions

                all_trades_raw = await asyncio.to_thread(get_all_trade_positions)
                long_option_trades = [
                    t for t in all_trades_raw if float(t.get("quantity") or 0) > 0
                ]
                short_option_trades = [
                    t
                    for t in all_trades_raw
                    if float(t.get("quantity") or 0) < 0
                    and str(t.get("opt_type", "")).lower() in ("call", "put")
                ]
                skipped_short_count = (
                    len(all_trades_raw)
                    - len(long_option_trades)
                    - len(short_option_trades)
                )
                if skipped_short_count:
                    logger.debug(
                        f"[OptionsRollover] 略過 {skipped_short_count} 筆非多頭/"
                        "非空頭期權部位 (不在動態轉倉引擎評估範圍內)"
                    )

            # --- 提前抓取雷達數據，供後續模組共用 ---
            terminal_cog = getattr(self, "bot", None) and self.bot.get_cog(
                "UnifiedTerminalCog"
            )
            radar_cache_map: Dict[str, Any] = {}
            import time

            # 共享雷達快取原本由已移除的 15 分鐘自選雷達寫入，目前沒有寫入端；
            # 屬性不存在時 getattr 回傳預設值，下方一律退回自行抓取。
            shared_cache = getattr(self.bot, "_latest_radar_data_cache", {}) or {}
            shared_time = float(
                getattr(self.bot, "_latest_radar_cache_time", 0.0) or 0.0
            )
            is_shared_fresh = (time.time() - shared_time) < 300.0

            all_symbols_needed = {h["symbol"].upper() for h in all_holdings} | {
                str(t["symbol"]).upper() for t in long_option_trades
            }
            symbols_to_query: set[str] = set()
            for sym in all_symbols_needed:
                if (
                    is_shared_fresh
                    and sym in shared_cache
                    and isinstance(shared_cache[sym], dict)
                ):
                    radar_cache_map[sym] = shared_cache[sym]
                elif sym not in radar_cache_map:
                    symbols_to_query.add(sym)

            if symbols_to_query and terminal_cog:
                sem = asyncio.Semaphore(3)

                async def _fetch_one_holding_radar(s: str) -> tuple[str, Any]:
                    async with sem:
                        try:
                            data = await terminal_cog._fetch_sym_radar_data_slow(s)
                            return s, data
                        except Exception as ex:
                            logger.error(f"Failed to fetch radar data for {s}: {ex}")
                            return s, None

                fetch_res = await asyncio.gather(
                    *[_fetch_one_holding_radar(s) for s in sorted(symbols_to_query)]
                )
                for s, data in fetch_res:
                    radar_cache_map[s] = data
            elif symbols_to_query:
                for s in symbols_to_query:
                    radar_cache_map[s] = None

            # 🚀 微觀結構出場決策矩陣：SATELLITE 持倉標的的 GEX 錨點 (call_wall/
            # put_wall/net_gex) 強制即時刷新 (force_live=True)，縮短「矩陣評估
            # 新鮮度」與「GEX edge 快照新鮮度上限 30 分鐘 (_EDGE_SNAPSHOT_MAX_
            # AGE_SECONDS)」之間的落差。刻意只對「已持倉」的衛星標的做，範圍
            # 遠小於整份 watchlist；不改動共用的 _EDGE_SNAPSHOT_MAX_AGE_SECONDS
            # 常數本身，watchlist 心跳與大盤 GEX Regime 判定頻率完全不受影響。
            # fetch_symbol_gex_metrics(force_live=True) 內部已有優雅降級（即時
            # 抓取失敗時退回舊快取，而非直接失敗），此處的 try/except 僅防範
            # 呼叫本身拋出未預期例外。
            satellite_gex_symbols: set[str] = set()
            for h in all_holdings:
                sym_h = h["symbol"].upper()
                is_core_h = sym_h in CORE_DEFENSE_ETF_SYMBOLS
                final_class_h = h.get("asset_class") or (
                    "CORE" if is_core_h else "SATELLITE"
                )
                if final_class_h == "SATELLITE":
                    satellite_gex_symbols.add(sym_h)
            satellite_gex_symbols |= {
                str(t["symbol"]).upper() for t in long_option_trades
            }

            if satellite_gex_symbols:
                from market_analysis.index_microstructure import (
                    fetch_symbol_gex_metrics,
                )

                gex_refresh_sem = asyncio.Semaphore(3)

                async def _fetch_fresh_satellite_gex(
                    s: str,
                ) -> tuple[str, Optional[Dict[str, Any]]]:
                    async with gex_refresh_sem:
                        try:
                            data = await fetch_symbol_gex_metrics(s, force_live=True)
                            return s, data
                        except Exception as ex:
                            logger.warning(
                                f"[MicrostructureMatrix] {s} 即時 GEX 刷新失敗，"
                                f"沿用既有雷達快取資料: {ex}"
                            )
                            return s, None

                fresh_gex_results = await asyncio.gather(
                    *[
                        _fetch_fresh_satellite_gex(s)
                        for s in sorted(satellite_gex_symbols)
                    ]
                )
                for s, fresh_data in fresh_gex_results:
                    if not fresh_data:
                        continue
                    existing = radar_cache_map.get(s)
                    # 淺拷貝後覆寫 gex_profile_data，避免直接原地修改可能與
                    # bot._latest_radar_data_cache 共用參照的既有 dict 物件，
                    # 污染下一輪 15 分鐘心跳週期的共用雷達快取。
                    radar_cache_map[s] = {
                        **(existing if isinstance(existing, dict) else {}),
                        "gex_profile_data": fresh_data,
                    }

            # 🛑 MDD 守門盤中判定：必須早於本輪所有開倉類推播（觸發紅燈的同一輪
            # 即攔下），且不受轉倉引擎成敗影響
            try:
                await mdd_guard_service.run_mdd_intraday_checks(
                    self.bot, extract_mdd_quotes(radar_cache_map)
                )
            except Exception as e:
                logger.error(f"MDD 守門盤中檢查錯誤: {e}")

            # 🚀 物理死鎖解除與備兌建單指引主動推播
            try:
                from market_analysis.trading_orchestration import (
                    recommend_covered_calls,
                )
                from cogs.embed_builder import create_covered_call_unlock_embed

                user_symbols: dict[int, list[str]] = {}
                for h in all_holdings:
                    u_id = h["user_id"]
                    sym = h["symbol"].upper()
                    user_symbols.setdefault(u_id, []).append(sym)

                cc_unlock_today_str = datetime.now(market_time.ny_tz).strftime("%Y%m%d")

                for u_id, syms in user_symbols.items():
                    for sym in set(syms):
                        cc_unlock_cache_key = (
                            f"cc_unlock_{u_id}_{sym}_{cc_unlock_today_str}"
                        )
                        if await asyncio.to_thread(
                            database.get_kv_cache, cc_unlock_cache_key
                        ):
                            continue
                        # 檢查雷達數據，若符合強勢多頭+低IV+強支撐條件則阻斷
                        r_data = radar_cache_map.get(sym)
                        if r_data:
                            # IVR 未知 (None) 時不可當成 0 而觸發「零溢價」阻斷。
                            _cc_ivr_raw = (r_data.get("iv_metrics") or {}).get(
                                "iv_rank"
                            )
                            ivr: Optional[float] = (
                                float(_cc_ivr_raw) if _cc_ivr_raw is not None else None
                            )
                            spot = float(
                                r_data.get("quote", {}).get("c", 0.0)
                                if r_data.get("quote")
                                else 0.0
                            )
                            put_wall = float(
                                r_data.get("gex_profile_data", {}).get("put_wall", 0.0)
                                if isinstance(r_data.get("gex_profile_data"), dict)
                                else 0.0
                            )
                            sqz_mom = float(
                                r_data.get("psq_result", {}).get("momentum_value", 0.0)
                                if r_data.get("psq_result")
                                else 0.0
                            )

                            if (
                                ivr is not None
                                and ivr <= 5.0
                                and sqz_mom > 10.0
                                and spot > put_wall
                            ):
                                logger.info(
                                    f"[{sym}] 處於零溢價與多頭強勢巡航形態 (IVR: {ivr}%, SQZ: {sqz_mom}, Spot: {spot} > PutWall: {put_wall})，拒絕物理死鎖解除與備兌建單。"
                                )
                                continue

                        # 先查開關再抓期權鏈：關閉的使用者不必付推薦計算的成本
                        if not await is_channel_enabled(u_id, "trim_covered_call"):
                            continue
                        if await mdd_guard_service.is_red_lockout_active(u_id):
                            continue
                        res = await recommend_covered_calls(u_id, sym)
                        if res and res.get("recommendations"):
                            await notify(
                                self.bot,
                                u_id,
                                "trim_covered_call",
                                embed=create_covered_call_unlock_embed(res),
                                dedup_key=cc_unlock_cache_key,
                                # 賣出價外 Covered Call 以「上行曝險減少約 30%」近似
                                # （典型價外 call 的 Delta），用來衡量封頂上行的代價
                                record=DispatchRecord(
                                    symbol=sym,
                                    signal_kind="REDUCE",
                                    scenario="COVERED_CALL_UNLOCK",
                                    action="SELL_COVERED_CALL",
                                    exposure_ratio=0.3,
                                ),
                            )
            except Exception as e:
                logger.error(f"物理死鎖解除審計錯誤: {e}")

            # 🚀 動態轉倉 (輕量級邏輯: 諮詢式風控、備兌買權、防禦)
            try:
                user_assets: Dict[int, List[Dict[str, Any]]] = {}

                # 現貨與期權部位共用同一份標的層級量化指標快照 (避免重複計算，
                # 也讓 prev_ivr_{symbol} kv_cache 每個標的每輪只讀寫一次，而非
                # 每筆持倉都重複讀寫)。
                symbol_metrics_map: Dict[str, Dict[str, Any]] = {}
                for sym in all_symbols_needed:
                    symbol_metrics_map[sym] = await self._build_symbol_metrics(
                        sym, radar_cache_map.get(sym)
                    )

                for h in all_holdings:
                    u_id = h["user_id"]
                    sym = h["symbol"].upper()
                    metrics = symbol_metrics_map[sym]

                    is_core = sym in CORE_DEFENSE_ETF_SYMBOLS
                    default_class = "CORE" if is_core else "SATELLITE"

                    # asset_class/max_allocation_pct/target_allocation_pct 現由
                    # /edit_holding 持久化於 assets.metadata（database/holdings.py
                    # 的 get_user_holdings() 已展平為頂層欄位），僅在使用者未曾
                    # 手動設定時才退回此處的預設值。target_allocation_pct 僅在
                    # 使用者真的設定過時才寫入該 key，讓 check_satellite_rebalancing
                    # 既有的 asset.get(..., max_alloc) fallback 生效（退回「修剪至
                    # 上限」而非誤判為「目標配置 0%」導致近乎全清倉）。
                    final_asset_class = h.get("asset_class") or default_class
                    default_max_alloc = 1.0 if final_asset_class == "CORE" else 0.3

                    asset_entry: Dict[str, Any] = {
                        "symbol": sym,
                        "asset_id": h.get("id"),
                        "dynamic_strategy_state": h.get("dynamic_strategy_state"),
                        "asset_class": final_asset_class,
                        "quantity": h.get("quantity", 0),
                        "current_value": h.get("quantity", 0) * metrics["spot_price"],
                        "max_allocation_pct": h.get("max_allocation_pct")
                        if h.get("max_allocation_pct") is not None
                        else default_max_alloc,
                        "spot_price": metrics["spot_price"],
                        "price_15m_close": metrics.get(
                            "price_15m_close", metrics["spot_price"]
                        ),
                        "price_15m_open": metrics.get(
                            "price_15m_open", metrics["spot_price"]
                        ),
                        "ivr": metrics["ivr"],
                        "ivr_drop": metrics.get("ivr_drop", 0.0),
                        "max_pain": metrics["max_pain"],
                        "put_wall": metrics["put_wall"],
                        "call_wall": metrics["call_wall"],
                        "previous_call_wall": metrics.get("previous_call_wall", 0.0),
                        "previous_put_wall": metrics.get("previous_put_wall", 0.0),
                        "next_negative_node": metrics.get("next_negative_node", 0.0),
                        "is_uoa_sweep": metrics["is_uoa_sweep"],
                        "gamma_flip": metrics.get("gamma_flip", 0.0),
                        "sqz_mom": metrics.get("sqz_mom", 0.0),
                        "skew": metrics.get("skew", 0.0),
                        "atr_14": metrics.get("atr_14", 0.0),
                        "atr_15m": metrics.get("atr_15m", 0.0),
                        "hvn": metrics.get("hvn", 0.0),
                        "lvn": metrics.get("lvn", 0.0),
                        "dte": metrics.get("dte", 99),
                        "iv_term_structure_status": metrics.get(
                            "iv_term_structure_status"
                        ),
                        "gex_profile_data": radar_cache_map[sym].get(
                            "gex_profile_data", {}
                        )
                        if radar_cache_map.get(sym)
                        else {},
                        "avg_cost": h.get("avg_cost", 0.0),
                        "psq_result": radar_cache_map[sym].get("psq_result", {})
                        if radar_cache_map.get(sym)
                        else {},
                        "acquired_at": h.get("acquired_at"),
                        # 微觀結構出場決策矩陣 (SL-主力對沖/TP3-終局平倉) 所需的
                        # 原始 UOA 清單與 VWAP 帶量失守訊號，皆由 _build_symbol_metrics
                        # 標的層級計算一次，現貨與期權部位共用同一份結果。
                        "uoa": metrics.get("uoa", []),
                        "vwap_loss_with_volume": metrics.get(
                            "vwap_loss_with_volume", False
                        ),
                        "session_vwap": metrics.get("session_vwap", 0.0),
                        "vwap_reclaim_with_volume": metrics.get(
                            "vwap_reclaim_with_volume", False
                        ),
                        # 現貨部位無 Delta 概念 (僅期權合約適用 TP3 Delta 子條件)。
                        "delta": None,
                    }
                    if h.get("target_allocation_pct") is not None:
                        asset_entry["target_allocation_pct"] = h.get(
                            "target_allocation_pct"
                        )
                    # 系統以買入並持有 (B&H) 為主要策略：多頭現貨一律走顧問路徑
                    # (只告知位階，不輸出減碼/換股指令)；空頭現貨 (quantity < 0)
                    # 由 is_advisory_asset 排除，維持指令路徑。
                    asset_entry["advisory_only"] = True
                    user_assets.setdefault(u_id, []).append(asset_entry)

                # 🚀 期權部位併入動態轉倉評估迴圈 (Feature Flag)。此機制與
                # audit_real_portfolio_risk() 的 PROFIT_LOCK/GAMMA_FRAGILITY
                # 判斷完全獨立 (一個判斷「該獲利了結」，一個判斷「該轉倉/清倉
                # 防禦」)，兩者刻意保持獨立，未來重構不應合併耦合。
                # Covered Call 權利金衰減停利 (evaluate_covered_call_profit_lock)
                # 所需的即時報價，併入下方同一批 Semaphore(3) 併發抓取，避免對
                # 同一批合約 (若剛好與 long_option_trades 重疊) 重複發送請求。
                user_short_calls: Dict[int, List[Dict[str, Any]]] = {}
                if long_option_trades or short_option_trades:
                    quote_sem = asyncio.Semaphore(3)
                    unique_contracts: Dict[
                        tuple[str, Any, Any, Any], Dict[str, Any]
                    ] = {}
                    for t in long_option_trades:
                        contract_key = (
                            str(t["symbol"]).upper(),
                            t.get("expiry"),
                            t.get("strike"),
                            t.get("opt_type"),
                        )
                        unique_contracts.setdefault(contract_key, t)
                    for t in short_option_trades:
                        contract_key = (
                            str(t["symbol"]).upper(),
                            t.get("expiry"),
                            t.get("strike"),
                            t.get("opt_type"),
                        )
                        unique_contracts.setdefault(contract_key, t)

                    from market_analysis.portfolio import get_option_chain_mid_iv

                    async def _fetch_one_contract_quote(
                        key: tuple[str, Any, Any, Any],
                    ) -> tuple[tuple[str, Any, Any, Any], float, float, float, float]:
                        sym_k, expiry_k, strike_k, opt_type_k = key
                        async with quote_sem:
                            try:
                                mid, iv, bid, ask = await get_option_chain_mid_iv(
                                    sym_k, expiry_k, strike_k, opt_type_k
                                )
                                return key, mid, bid, ask, iv
                            except Exception as ex:
                                logger.warning(
                                    f"[OptionsRollover] 抓取 {sym_k} {expiry_k} "
                                    f"{strike_k}{opt_type_k} 報價失敗: {ex}"
                                )
                                return key, 0.0, 0.0, 0.0, 0.0

                    quote_results = await asyncio.gather(
                        *[_fetch_one_contract_quote(key) for key in unique_contracts]
                    )
                    quote_map = {
                        key: (mid, bid, ask, iv)
                        for key, mid, bid, ask, iv in quote_results
                    }

                    for t in long_option_trades:
                        opt_u_id = t["user_id"]
                        opt_sym = str(t["symbol"]).upper()
                        contract_key = (
                            opt_sym,
                            t.get("expiry"),
                            t.get("strike"),
                            t.get("opt_type"),
                        )
                        mid_price, bid, ask, contract_iv = quote_map.get(
                            contract_key, (0.0, 0.0, 0.0, 0.0)
                        )
                        if mid_price <= 0:
                            logger.warning(
                                f"[OptionsRollover] {opt_sym} {t.get('expiry')} "
                                f"{t.get('strike')}{t.get('opt_type')} 無有效報價 "
                                "(合約可能已下市/到期)，跳過本輪評估。"
                            )
                            continue

                        opt_metrics = symbol_metrics_map.get(opt_sym)
                        if opt_metrics is None:
                            continue
                        opt_quantity = float(t.get("quantity") or 0.0)
                        opt_r_data = radar_cache_map.get(opt_sym)

                        option_asset_entry = self._build_option_asset_entry(
                            opt_sym,
                            opt_quantity,
                            mid_price,
                            bid,
                            ask,
                            opt_metrics,
                            opt_r_data,
                            strike=t.get("strike"),
                            expiry=t.get("expiry"),
                            opt_type=t.get("opt_type"),
                            iv=contract_iv,
                            asset_id=t.get("id"),
                            dynamic_strategy_state=t.get("dynamic_strategy_state"),
                        )
                        user_assets.setdefault(opt_u_id, []).append(option_asset_entry)

                    for t in short_option_trades:
                        sc_u_id = t["user_id"]
                        sc_sym = str(t["symbol"]).upper()
                        contract_key = (
                            sc_sym,
                            t.get("expiry"),
                            t.get("strike"),
                            t.get("opt_type"),
                        )
                        mid_price, _bid, _ask, _iv = quote_map.get(
                            contract_key, (0.0, 0.0, 0.0, 0.0)
                        )
                        # 報價缺失 (mid_price<=0) 時仍併入清單——
                        # evaluate_short_option_profit_lock 對 DTE<=1 的
                        # 結算保護分支不需要報價，只有一般衰減判定分支才會
                        # fail-safe 跳過缺報價的部位。
                        user_short_calls.setdefault(sc_u_id, []).append(
                            {
                                "symbol": sc_sym,
                                "expiry": t.get("expiry"),
                                "strike": t.get("strike"),
                                "quantity": t.get("quantity"),
                                "opt_type": t.get("opt_type"),
                                "entry_price": t.get("entry_price"),
                                "current_premium": mid_price,
                            }
                        )

                # 聯集 user_assets 與 user_short_calls 的使用者集合：Covered
                # Call 賣方通常會同時持有對應現貨 (已在 user_assets 中)，但為
                # 避免僅持有空頭 CALL、無對應現貨紀錄的邊界情況被靜默忽略，
                # 仍以聯集為準，portfolio_assets 缺席時安全退回空列表。
                all_user_ids = set(user_assets.keys()) | set(user_short_calls.keys())

                # 🚀 SHORT_ENTRY 做空進場訊號的前置資料：做空／動態使用者集合
                # (含沒有任何持倉的純現金使用者——上方集合只涵蓋有持倉者，他們
                # 原本永遠不會被評估) 與 VIX 即時值。VIX 刻意走嚴格抓取：
                # get_macro_environment() 失敗時回傳的 18.0 與真實值無從區分，
                # 做空倉位需要知道「VIX 未知」才能退回保守乘數。
                short_strategy_user_ids: set[int] = set(
                    await asyncio.to_thread(
                        database.get_user_ids_by_trading_strategy,
                        (
                            TradingStrategyMode.SHORT_SIDE.value,
                            TradingStrategyMode.DYNAMIC.value,
                        ),
                    )
                )
                # 現在一律抓取（不再限定 short_strategy_user_ids）：PYRAMID_ADD
                # 的倉位計算 (pyramid_add.py) 同樣需要 VIX 即時值，且適用對象是
                # 全體持有 SATELLITE 部位的使用者，不限於 SHORT_SIDE/DYNAMIC。
                # get_history_df 內建快取，同一輪次重複呼叫不構成額外網路成本。
                from services import market_data_service as _mds

                vix_spot_for_short = await _mds.get_vix_spot_strict()
                evaluation_recorder.set_cycle_context(vix_spot=vix_spot_for_short)
                all_user_ids |= short_strategy_user_ids
                for u_id in all_user_ids:
                    portfolio_assets = user_assets.get(u_id, [])
                    # 取絕對值：帳戶規模是資本佔用的量值。帶號加總會讓多空
                    # 部位互相抵銷，使帳戶看起來變小，連帶高估其餘每一個部位
                    # 的配置比例。
                    total_val = sum(abs(a["current_value"]) for a in portfolio_assets)

                    rebalance_instructions = (
                        await self.rollover_engine.check_satellite_rebalancing(
                            u_id, portfolio_assets, total_val, vix_spot_for_short
                        )
                    )

                    already_flagged = {
                        (ins["symbol"], ins.get("instrument_type", "SPOT"))
                        for ins in rebalance_instructions
                        if ins.get("action") != "HOLD"
                    }

                    # 🚀 邏輯 (1): Covered Call Overlay — 不要求
                    # target_allocation_pct opt-in，只要求 CORE 持倉股數達 1 口
                    # 門檻。輸出恆為 action="HOLD"（不賣出任何標的持股），故不需要、也不應該把它的輸出併入
                    # already_flagged_symbols 用於排除後續分支 —— 沿用當前的
                    # already_flagged 集合即可（其僅用於避免重複評估已被標記
                    # 賣出/減碼的標的）。
                    rebalance_instructions += (
                        await self.rollover_engine.evaluate_covered_call_overlay(
                            u_id,
                            portfolio_assets,
                            already_flagged,
                        )
                    )

                    # 🚀 邏輯 (4): 槓桿與保證金防禦 — 排除已被 Scenario 3 標記過的
                    # 標的，避免同一標的同一輪次收到互相矛盾的清倉指令。
                    # 僅排除有實際賣出/減碼動作者：Scenario 3 的 HOLD 安心防守卡
                    # 與 ADVISORY 位階告知卡都只是告知，不應在大盤觸發系統性
                    # 保證金風控紅線時，silently 蓋掉更高等級的強制平倉防禦警報。
                    already_flagged = {
                        (ins["symbol"], ins.get("instrument_type", "SPOT"))
                        for ins in rebalance_instructions
                        if ins.get("action") not in ("HOLD", "ADVISORY")
                    }
                    rebalance_instructions += (
                        await self.rollover_engine.evaluate_margin_defense(
                            u_id,
                            portfolio_assets,
                            already_flagged_symbols=already_flagged,
                        )
                    )

                    # 🚀 兩級體制避險 (REGIME_HEDGE) — 排在保證金防禦之後。
                    # 本輪有真實現金赤字（MARGIN_DEFENSE 非 HOLD）時不評估，
                    # 以免同時建議買入反向 ETF。
                    margin_defense_active = any(
                        i.get("scenario") == "MARGIN_DEFENSE"
                        and i.get("action") != "HOLD"
                        for i in rebalance_instructions
                    )
                    regime_hedge_liquidate: set[tuple[str, str]] = set()
                    if not margin_defense_active:
                        regime_hedge_ins: List[Any] = []
                        try:
                            regime_hedge_ins = (
                                await self.rollover_engine.evaluate_regime_hedge(
                                    u_id,
                                    portfolio_assets,
                                    already_flagged_symbols=already_flagged,
                                )
                            )
                        except Exception as rh_ex:
                            # 避險評估失敗視為本輪無建議，不影響其餘情境。
                            logger.error(
                                f"[REGIME_HEDGE] 使用者 {u_id} 體制避險評估失敗，"
                                f"本輪略過: {rh_ex}"
                            )
                            regime_hedge_ins = []
                        rebalance_instructions += regime_hedge_ins
                        for rh in regime_hedge_ins:
                            rh_plan = rh.get("hedge_plan")
                            if rh_plan is not None:
                                regime_hedge_liquidate.update(
                                    (sym, "SPOT") for sym in rh_plan.liquidate_symbols
                                )

                    # 🚀 邏輯 (6): 宏觀逃頂前瞻防禦 — 排在各情境的最後一位
                    # (3→1→4→6)。本情境是信心度最低、最具推測性的觸發
                    # (機率性組合評分 vs. 其餘情境已確認的價格/保證金破位)，
                    # 必須確保不會搶在更確定的訊號之前對同一標的下指令；沿用
                    # 累積的 already_flagged 集合，保證 Scenario 3-4 對任一
                    # 標的永遠享有優先權。嚴格 opt-in
                    # (user_settings.enable_macro_top_escape_defense)，未開啟
                    # 的使用者這裡恆為 no-op。
                    already_flagged = {
                        (ins["symbol"], ins.get("instrument_type", "SPOT"))
                        for ins in rebalance_instructions
                        if ins.get("action") != "HOLD"
                    } | regime_hedge_liquidate
                    rebalance_instructions += (
                        await self.rollover_engine.evaluate_macro_top_escape_defense(
                            u_id,
                            portfolio_assets,
                            already_flagged_symbols=already_flagged,
                        )
                    )

                    # 🚀 賣方期權時間價值衰減停利 — 與其他情境完全
                    # 獨立，只處理既有空頭 CALL/PUT (CSP) 部位是否該提前 BTC 回補了結，
                    # 不涉及任何轉倉/開倉決策，因此不參與 already_flagged_symbols
                    # 排除邏輯，也不影響/受影響於上述任一情境。
                    profit_lock_method = (
                        self.rollover_engine.evaluate_covered_call_profit_lock
                        if "evaluate_covered_call_profit_lock"
                        in self.rollover_engine.__dict__
                        and "evaluate_short_option_profit_lock"
                        not in self.rollover_engine.__dict__
                        else self.rollover_engine.evaluate_short_option_profit_lock
                    )
                    rebalance_instructions += await profit_lock_method(
                        u_id,
                        user_short_calls.get(u_id, []),
                    )

                    # 🚀 SHORT_ENTRY：獨立的做空進場訊號，候選依下行空間 × 空頭動能挑出
                    # (PSQ 由日線即時計算)。
                    # 本週期若已有保證金防禦指令，引擎內部抑制新開空單。
                    if u_id in short_strategy_user_ids:
                        short_candidates: List[ShortCandidateInput] = []
                        short_symbol = (
                            await self.rollover_engine._find_best_short_target(
                                u_id,
                                {a["symbol"] for a in portfolio_assets},
                            )
                        )
                        if short_symbol:
                            short_radar = radar_cache_map.get(short_symbol)
                            if short_radar is None and is_shared_fresh:
                                short_radar = shared_cache.get(short_symbol)
                            if short_radar is None and terminal_cog:
                                try:
                                    if radar_cache_map:
                                        await asyncio.sleep(1.5)  # 沿用既有節流保護
                                    short_radar = (
                                        await terminal_cog._fetch_sym_radar_data_slow(
                                            short_symbol
                                        )
                                    )
                                    radar_cache_map[short_symbol] = short_radar
                                except Exception as ex:
                                    logger.error(
                                        f"Failed to fetch short candidate radar for {short_symbol}: {ex}"
                                    )
                            if short_radar:
                                short_candidates.append(
                                    ShortCandidateInput(
                                        symbol=short_symbol, radar=short_radar
                                    )
                                )
                        if short_candidates:
                            # 第二級體制避險（清倉／止損轉空）進行中，不再新開個股空單。
                            regime_hedge_tier2_active = any(
                                i.get("scenario") == "REGIME_HEDGE"
                                and i.get("hedge_tier") == 2
                                for i in rebalance_instructions
                            )
                            short_suppress_reason: Optional[str] = (
                                "MARGIN_DEFENSE"
                                if margin_defense_active
                                else "REGIME_HEDGE"
                                if regime_hedge_tier2_active
                                else None
                            )
                            rebalance_instructions += await self.rollover_engine.evaluate_short_entry_opportunity(
                                u_id,
                                short_candidates,
                                vix_spot_for_short,
                                suppress_reason=short_suppress_reason,
                            )

                    # 情境識別碼 → 人類可讀標籤，僅供標題補充說明；顏色/危險等級判斷
                    # 由 create_dynamic_rollover_embed 依 scenario 明確對照表決定，
                    # 不再依賴此處字串是否包含特定關鍵字。
                    _SCENARIO_LABELS = {
                        "SATELLITE_REBALANCE": "核心衛星再平衡",
                        "MARGIN_DEFENSE": "槓桿與保證金防禦",
                        "CORE_DEPLOYMENT": "核心資金部署",
                        "MACRO_TOP_ESCAPE_DEFENSE": "宏觀逃頂前瞻防禦",
                        "COVERED_CALL_PROFIT_LOCK": "賣方期權時間價值停利 (Covered Call / CSP)",
                        "TRANSITION_ENGINE": "動態調整狀態切換引擎",
                        "SHORT_ENTRY": "做空進場訊號",
                        "PYRAMID_ADD": "順勢加碼 (Pyramiding)",
                        "REGIME_HEDGE": "兩級體制避險",
                    }

                    today_str = datetime.now(ny_tz).strftime("%Y%m%d")
                    red_lockout = bool(
                        rebalance_instructions
                    ) and await mdd_guard_service.is_red_lockout_active(u_id)
                    for ins in rebalance_instructions:
                        if red_lockout:
                            if block := red_lockout_block_reason(ins):
                                logger.info(
                                    f"[MDD] uid={u_id} {ins.get('symbol')} {block}，略過推播"
                                )
                                continue
                            ins = cast(
                                RolloverInstruction, redirect_exit_instruction(ins)
                            )
                        scenario = ins.get("scenario", "UNKNOWN")
                        # 頻道對照集中於 database/notification_channels.py 的
                        # resolve_rollover_channel()：保證金防禦 → defense_margin_call；
                        # 結構失效類 exit tier 與逃頂 → defense_structure_break（左尾防護）；
                        # 顧問模式目標區 → advisory_core_levels；Covered Call → trim_covered_call；
                        # 順勢加碼 / 核心部署 → entry_pyramid_add；做空 → alpha_short_entry；
                        # 其餘停利 / 再平衡 / 換股 → defense_option_rollover（上行削減）。
                        is_advisory_ins = ins.get("action") == "ADVISORY"
                        notif_key: NotificationKey = resolve_rollover_channel(ins)
                        if not await is_channel_enabled(u_id, notif_key):
                            continue

                        action = ins.get("action", "UNKNOWN")
                        # 冷卻去重：每位使用者、每個標的、每個情境、每種動作，
                        # 每日最多發送一則警報，避免同一觸發條件在盤中每 30 分鐘
                        # 反覆重推導致警報疲勞（比照 WTI / 價量突破警報既有模式）。
                        # 動作 (action) 亦納入 key：若條件當日從 HOLD 升級為
                        # LIQUIDATE 等實際動作，仍視為新警報正常發送。
                        instrument_type = ins.get("instrument_type", "SPOT")
                        dedup_key = (
                            f"rollover_alert_{u_id}_{ins['symbol']}_"
                            f"{instrument_type}_{scenario}_{action}_{today_str}"
                        )
                        if is_advisory_ins:
                            # 以 exit_tier 為鍵：同日從 TP1 升級為 TP2、或由目標區
                            # 轉為結構失效，都是新的位階事件，應再發一次。
                            dedup_key = (
                                f"advisory_exit_{u_id}_{ins['symbol']}_"
                                f"{ins.get('exit_tier') or 'NA'}_{today_str}"
                            )
                        if ins.get("macro_tier"):
                            # 逃頂防禦三級動作相同，納入分級才能讓同日由 WATCH
                            # 升級至 ELEVATED／CRITICAL 時再推播一次。
                            dedup_key += f"_{ins['macro_tier']}"
                        if scenario == "COVERED_CALL_PROFIT_LOCK":
                            # 同一標的可能同時存在多筆不同履約價/到期日/類型的賣方
                            # 期權，通用 dedup_key 僅以 (symbol, action) 區分會讓
                            # 其中一筆的警報意外壓制另一筆；額外納入 opt_type/strike/expiry
                            # 與衰減門檻分級 (action 已隱含 LIQUIDATE=全額/
                            # REDUCE=局部)，允許當日從局部門檻推進至全額門檻時
                            # 仍能重新提醒一次。
                            opt_t = str(ins.get("opt_type", "CALL")).upper()
                            dedup_key += (
                                f"_{opt_t}_{ins.get('strike')}_{ins.get('expiry')}"
                            )
                        # 兩級體制避險：預警版／確定版、第一／二級、HEDGE／STOP_SHORT
                        # 各自獨立去重。
                        dedup_key += regime_hedge_dedup_suffix(ins)
                        if await asyncio.to_thread(database.get_kv_cache, dedup_key):
                            continue

                        scenario_label = _SCENARIO_LABELS.get(scenario, "動態轉倉")
                        # 若為 HOLD 狀態且無減倉動作，通常不主動洗版，但若有指示則發送安心防守卡
                        rollover_type = (
                            f"持倉防守 ({scenario_label})"
                            if ins["action"] == "HOLD"
                            else scenario_label
                        )
                        # 優先採用各情境引擎實際計算出的目標資產參考限價
                        # (取代過去恆為 "Market" 的佔位字串)；僅在引擎未提供
                        # 有效數值時（例如 Scenario 4 尚未接上定價邏輯）才
                        # 退回 "Market" 泛用字串。
                        limit_price_val = ins.get("limit_price")
                        if ins["action"] in ("HOLD", "ADVISORY"):
                            suggested_price = "N/A (維持現狀)"
                        elif scenario == "SHORT_ENTRY" and limit_price_val:
                            suggested_price = (
                                f"${float(limit_price_val):.2f} (限價放空)"
                            )
                        elif limit_price_val:
                            suggested_price = f"${float(limit_price_val):.2f} (限價)"
                        else:
                            suggested_price = "Market"

                        short_plan = ins.get("short_entry_plan")
                        if is_advisory_ins:
                            # 顧問模式位階告知：sell_ratio 恆 0.0，通用轉倉 embed 會
                            # 渲染成「安全續抱」並附一鍵執行 View，語意矛盾，故獨立
                            # 渲染且**不**設 _view。
                            embed = create_advisory_levels_embed(
                                symbol=ins["symbol"],
                                reason=ins["reason"],
                                advisory_plan=ins.get("advisory_plan"),
                                exit_tier=ins.get("exit_tier"),
                            )
                        elif (
                            scenario == "REGIME_HEDGE"
                            and ins.get("hedge_plan") is not None
                        ):
                            # 兩級體制避險：組合層級指令（symbol=PORTFOLIO），沒有單一
                            # 標的可一鍵執行，故不設 _view。
                            embed = create_regime_hedge_embed(
                                ins["hedge_plan"],
                                market_regime=str(ins.get("market_regime", "")),
                                is_preliminary=bool(ins.get("is_preliminary")),
                                reason=ins["reason"],
                            )
                        elif scenario == "SHORT_ENTRY" and short_plan is not None:
                            # 做空進場訊號：沒有「賣出來源 → 買進目標」的轉倉框架，
                            # 通用 embed 會以 BTO/Buy Shares 渲染，方向完全相反；
                            # RolloverActionView 試算的是 BUY 股數，同樣不適用，
                            # 故不附加互動按鈕。
                            embed = create_short_entry_embed(
                                symbol=ins["symbol"],
                                reason=ins["reason"],
                                plan=short_plan,
                                structure_directive=ins.get("structure_directive"),
                                entry_regime=ins.get("entry_regime"),
                            )
                        elif ins.get("is_covered_call_overlay"):
                            # Covered Call Overlay：不賣出任何標的持股、沒有第二個
                            # 轉倉標的，套用 create_dynamic_rollover_embed 的
                            # sell/buy 轉倉框架會產生誤導文案 (該函式的 is_hold
                            # 判斷只要 sell_ratio==0 就恆為真，會顯示「安全續抱、
                            # 無需任何手動操作」——但這裡恰恰需要使用者主動掛單
                            # 賣出買權)，改用專屬 embed。既有兩個互動 View
                            # (RolloverActionView 試算買入股數、ManualOverrideView)
                            # 語意皆不適用於「賣出備兌買權」，故不附加互動按鈕。
                            embed = create_covered_call_overlay_embed(
                                symbol=ins["symbol"],
                                reason=ins["reason"],
                                strike=ins.get("strike") or "N/A",
                                expiry=ins.get("expiry") or "N/A",
                                cash_impact=ins.get("cash_impact"),
                                trigger_condition_text=ins.get(
                                    "trigger_condition_text"
                                ),
                                is_manual_override_required=bool(
                                    ins.get("is_manual_override_required")
                                ),
                            )
                        elif ins.get("exit_tier") == "TRANSITION_RATCHET":
                            # 動態調整狀態切換引擎路徑1：停損上移至保本。雖然
                            # sell_ratio=0.0，但通用 embed 的 is_hold 判定會把它
                            # 渲染成「安全續抱、無需任何手動操作」，與內文要求
                            # 使用者上移停損的指示直接矛盾，故獨立渲染。
                            embed = create_transition_ratchet_embed(
                                symbol=ins["symbol"],
                                reason=ins["reason"],
                                suggested_strategy=ins.get(
                                    "suggested_strategy", "移動止盈 (保本)"
                                ),
                            )
                        elif ins.get("action") == "OPEN_PYRAMID":
                            # OPEN_PYRAMID 僅由 PYRAMID_ADD (擠壓規則順勢加碼，
                            # 可重複觸發) 發出。為加碼建議，非賣出導向框架，沒有
                            # 第二個轉倉標的，理由同上不套用通用轉倉框架，並附加
                            # 倉位計算欄位。
                            embed = create_transition_pyramid_embed(
                                symbol=ins["symbol"],
                                reason=ins["reason"],
                                suggested_strategy=ins.get(
                                    "suggested_strategy", "順勢加碼"
                                ),
                                pyramid_add_plan=ins.get("pyramid_add_plan"),
                            )
                        elif ins.get("action") == "BUY_PROTECTIVE_PUT":
                            # 宏觀逃頂前瞻防禦：買保護性 Put，不賣出
                            # 任何既有部位，沒有第二個轉倉標的，理由同上不套用
                            # 通用轉倉框架，也不附加互動按鈕（買方合約需自行
                            # 於券商終端下單，無法透過 RolloverActionView 試算）。
                            embed = create_protective_put_embed(
                                symbol=ins["symbol"],
                                reason=ins["reason"],
                                suggested_strategy=ins.get("suggested_strategy", ""),
                            )
                        elif ins.get("is_covered_call_profit_lock") or ins.get(
                            "is_short_option_profit_lock"
                        ):
                            # 賣方期權權利金衰減停利：純 BTC 平倉了結，沒有
                            # 第二個轉倉標的，理由同上不套用通用轉倉框架。
                            embed_kwargs: Dict[str, Any] = {
                                "symbol": ins["symbol"],
                                "reason": ins["reason"],
                                "entry_premium": float(ins.get("entry_premium") or 0.0),
                                "current_premium": float(
                                    ins.get("current_premium") or 0.0
                                ),
                                "decay_pct": float(ins.get("decay_pct") or 0.0),
                                "btc_ratio": ins["sell_ratio"],
                                "dte": int(ins.get("dte") or 0),
                                "strike": ins.get("strike") or "N/A",
                                "expiry": ins.get("expiry") or "N/A",
                                "cash_impact": ins.get("cash_impact"),
                            }
                            if ins.get("opt_type"):
                                embed_kwargs["opt_type"] = ins.get("opt_type")
                            margin_rel = ins.get("margin_released")
                            if margin_rel is not None and float(margin_rel) > 0:
                                embed_kwargs["margin_released"] = float(margin_rel)
                            embed = create_covered_call_profit_lock_embed(
                                **embed_kwargs
                            )
                        else:
                            embed = create_dynamic_rollover_embed(
                                rollover_type=rollover_type,
                                sell_symbol=ins["symbol"],
                                sell_ratio=ins["sell_ratio"],
                                buy_symbol=ins["target_core"],
                                reason=ins["reason"],
                                suggested_strategy=ins.get(
                                    "suggested_strategy", "Buy Shares"
                                ),
                                suggested_price=suggested_price,
                                strike=ins.get("strike") or "N/A",
                                expiry=ins.get("expiry") or "N/A",
                                direction=ins.get("direction")
                                or ("BTO" if ins["action"] != "HOLD" else "HOLD"),
                                sell_action=ins.get("sell_action", "STC"),
                                buy_action_label=ins.get("buy_action_label"),
                                scenario=scenario,
                                cash_impact=ins.get("cash_impact"),
                                trigger_condition_text=ins.get(
                                    "trigger_condition_text"
                                ),
                                extreme_stop_loss=ins.get("extreme_stop_loss"),
                                is_extreme_tick_breach=bool(
                                    ins.get("is_extreme_tick_breach")
                                ),
                                extreme_breach_detail_block=ins.get(
                                    "extreme_breach_detail_block"
                                ),
                                structure_directive=ins.get("structure_directive"),
                            )
                            if ins.get("is_manual_override_required"):
                                setattr(
                                    embed,
                                    "_view",
                                    f"ManualOverrideView:{ins['symbol']}",
                                )
                            else:
                                setattr(
                                    embed,
                                    "_view",
                                    f"RolloverActionView:{ins['symbol']}",
                                )
                        if red_lockout:
                            _redirect_embed_rotation_text(embed)
                        # 期權相關轉倉指令是「首次真正被生產環境觸發」的分支，
                        # 行為分佈尚未經過實際流量驗證；dry-run 期間僅記錄
                        # log 與審計軌跡，不實際推播 DM，待觀察 1-2 週分佈合理
                        # 後再關閉 OPTIONS_ROLLOVER_DRY_RUN。
                        is_short_entry_dry_run = (
                            scenario == "SHORT_ENTRY" and config.SHORT_ENTRY_DRY_RUN
                        )
                        is_pyramid_add_dry_run = (
                            scenario == "PYRAMID_ADD" and config.PYRAMID_ADD_DRY_RUN
                        )
                        is_regime_hedge_tier1_dry = is_regime_hedge_tier1_dry_run(ins)
                        # Regime III-B 是**跨情境**的乾跑閘門：它放寬的是進場
                        # 判定，因此以 entry_regime 為鍵，不能比照上面兩道用 scenario。
                        is_regime_iii_b_dry_run = (
                            ins.get("entry_regime")
                            == DynamicRegime.REGIME_III_B_TREND_CONTINUATION.value
                            and config.REGIME_III_B_DRY_RUN
                        )
                        # 逃頂保護性 Put 是使用者 opt-in 的純告知 (無執行按鈕、
                        # 需自行下單)，不屬於上述「尚未驗證的期權轉倉指令」，
                        # 不受 OPTIONS_ROLLOVER_DRY_RUN 攔截。
                        if (
                            (
                                instrument_type == "OPTIONS"
                                and config.OPTIONS_ROLLOVER_DRY_RUN
                                and scenario
                                != RolloverScenario.MACRO_TOP_ESCAPE_DEFENSE.value
                            )
                            or is_short_entry_dry_run
                            or is_pyramid_add_dry_run
                            or is_regime_iii_b_dry_run
                            or is_regime_hedge_tier1_dry
                        ):
                            dry_run_tag = (
                                "ShortEntry"
                                if is_short_entry_dry_run
                                else "PyramidAdd"
                                if is_pyramid_add_dry_run
                                else "RegimeIIIB"
                                if is_regime_iii_b_dry_run
                                else "RegimeHedgeTier1"
                                if is_regime_hedge_tier1_dry
                                else "OptionsRollover"
                            )
                            logger.info(
                                f"[{dry_run_tag}][DryRun] 略過推播 (僅記錄審計軌跡): "
                                f"user={u_id} symbol={ins['symbol']} scenario={scenario} "
                                f"action={action}"
                            )
                            _delivered = False
                            delivery_status = DELIVERY_DRY_RUN
                        else:
                            _delivered = await notify(
                                self.bot,
                                u_id,
                                notif_key,
                                embed=embed,
                                record=rollover_dispatch_record(dict(ins)),
                            )
                            delivery_status = (
                                DELIVERY_QUEUED if _delivered else DELIVERY_NOT_QUEUED
                            )
                        await database.save_kv_cache(dedup_key, 1)

                        # 動態調整狀態切換引擎的一次性狀態 (pyramided / lockout)
                        # 只在建議「確實送到使用者手上」之後才提交。若在引擎內
                        # 提前寫入，一旦推播被通知開關或 dry-run 抑制，該切換就
                        # 永久燒掉、對應建議再也不會發出。
                        _state_patch = ins.get("dynamic_state_patch")
                        _patch_asset_id = ins.get("asset_id")
                        if _delivered and _state_patch and _patch_asset_id is not None:
                            from market_analysis.dynamic_rollover.transition_engine import (
                                set_asset_dynamic_state,
                            )

                            await asyncio.to_thread(
                                set_asset_dynamic_state,
                                u_id,
                                int(_patch_asset_id),
                                **_state_patch,
                            )
                        # 審計軌跡：記錄本次通知頻道開啟且通過去重的轉倉建議本身
                        # （含乾跑攔下者，以 delivery_status 區分；系統僅提供建議、
                        # 不代為執行券商下單，故記錄的是「給了什麼建議」而非「後續
                        # 執行結果」），供事後回顧與問責。
                        await database.log_rollover_instruction(
                            user_id=u_id,
                            symbol=ins["symbol"],
                            scenario=scenario,
                            action=ins["action"],
                            sell_ratio=ins["sell_ratio"],
                            target_core=ins.get("target_core"),
                            suggested_price=suggested_price,
                            cash_impact=ins.get("cash_impact"),
                            delivery_status=delivery_status,
                        )
            except Exception as e:
                logger.error(f"動態轉倉盤中審計錯誤: {e}")

            # 📉 投組下行風險盤中回撤檢查：沿用本輪雷達快取的即時價，搭配盤前 / 收盤
            # 建好的報酬序列，不額外抓取任何歷史資料
            try:
                from services.downside_risk_service import (
                    extract_live_prices,
                    run_intraday_downside_checks,
                )

                await run_intraday_downside_checks(
                    self.bot, extract_live_prices(radar_cache_map)
                )
            except Exception as e:
                logger.error(f"投組下行風險盤中檢查錯誤: {e}")

        except Exception as e:
            logger.error(f"真實持倉風險審計錯誤: {e}")
        finally:
            evaluation_recorder.reset_evaluation_source(eval_source_token)
            await evaluation_recorder.flush_evaluations()
            await flush_dispatch_records()

    async def _run_extended_hours_downside_monitor(self) -> None:
        """延長時段 (23/5) 輕量現貨下行監控：僅以快取報酬序列與延長時段報價計算回撤，不觸及期權／GEX／轉倉引擎。"""
        import asyncio

        from services import market_data_service
        from services.downside_risk_service import (
            get_cached_series_symbols,
            run_intraday_downside_checks,
        )

        symbols = get_cached_series_symbols()
        if not symbols:
            return

        sem = asyncio.Semaphore(3)

        async def _fetch_price(sym: str) -> tuple[str, float]:
            async with sem:
                try:
                    quote = await market_data_service.get_quote(
                        sym, include_extended=True
                    )
                    price = float((quote or {}).get("c") or 0.0)
                    return sym, price
                except Exception as e:
                    logger.warning(f"[NRO][23/5] {sym} 延長時段報價抓取失敗: {e}")
                    return sym, 0.0

        try:
            results = await asyncio.gather(*(_fetch_price(sym) for sym in symbols))
            live_prices: dict[str, float] = {
                sym: price for sym, price in results if price > 0.0
            }
            await run_intraday_downside_checks(self.bot, live_prices)
        except Exception as e:
            logger.error(f"[NRO][23/5] 延長時段下行風險監控錯誤: {e}")
        finally:
            await flush_dispatch_records()

    @monitor_real_portfolio_task.before_loop
    async def before_monitor_real_portfolio_task(self) -> None:
        await self.bot.wait_until_ready()

    # ==========================================
    # 🚀 VTR 監控與風險即時預警 (每 30 分鐘)
    # ==========================================
    @tasks.loop(minutes=30)
    async def monitor_vtr_task(self) -> None:
        """每 30 分鐘檢查 VTR，並在轉倉/平倉時即時通知"""
        if not getattr(self.bot, "_is_leader_instance", True):
            return
        if not market_time.is_market_open():
            return

        logger.info("👻 [GhostTrader] 開始掃描 VTR 持倉與風險檢查...")
        try:
            results = await self.trading_service.monitor_vtr_and_calculate_hedging()

            for res in results:
                trade_info = res.get("trade_info", {})
                if not trade_info:
                    continue

                hedge = res.get("hedge")
                uid = res.get("uid")
                if uid is None:
                    continue

                tags = trade_info.get("tags", [])
                is_ditm = any("DITM" in str(tag) for tag in tags)

                user_capital = res.get("user_capital")
                if not user_capital or user_capital <= 0:
                    user_capital = 1.0

                exposure_pct = (
                    res.get("current_total_delta", 0.0)
                    * res.get("spy_price", 0.0)
                    / user_capital
                ) * 100

                if is_ditm:
                    exit_reason = next(
                        (
                            tag.split(":", 1)[1]
                            for tag in tags
                            if tag.startswith("exit_reason:")
                        ),
                        "N/A",
                    )
                    action_taken = (
                        "已平倉 (Closed)"
                        if trade_info.get("status") == "CLOSED"
                        else "已自動轉倉 (向上/向後轉倉)"
                    )

                    if await is_channel_enabled(uid, "vtr_virtual_trades"):
                        embed = create_option_defense_alert_embed(
                            is_live=False,
                            symbol=trade_info.get("symbol", "N/A"),
                            status_icon="🛡️"
                            if trade_info.get("status") == "ROLLED"
                            else "🔴",
                            action_taken=action_taken,
                            pnl=float(trade_info.get("pnl", 0.0)),
                            exposure_pct=exposure_pct,
                            exit_reason=exit_reason,
                            hedge=hedge,
                        )
                        await notify(self.bot, uid, "vtr_virtual_trades", embed=embed)
                else:
                    if await is_channel_enabled(uid, "vtr_virtual_trades"):
                        status_icon = (
                            "🔄" if trade_info.get("status") == "ROLLED" else "🔴"
                        )
                        action_taken_str = (
                            "已自動轉倉 (Rolled)"
                            if trade_info.get("status") == "ROLLED"
                            else "已自動平倉 (Closed)"
                        )
                        await notify(
                            self.bot,
                            uid,
                            "vtr_virtual_trades",
                            embed=create_option_defense_alert_embed(
                                is_live=False,
                                symbol=trade_info.get("symbol", "N/A"),
                                status_icon=status_icon,
                                action_taken=action_taken_str,
                                pnl=float(trade_info.get("pnl", 0.0)),
                                exposure_pct=exposure_pct,
                                regime=res.get("regime"),
                                target_delta=res.get("target_delta"),
                                hedge=hedge,
                            ),
                        )

        except Exception as e:
            logger.error(f"VTR 對沖連動任務錯誤: {e}")

    @monitor_vtr_task.before_loop
    async def before_monitor_vtr_task(self) -> None:
        await self.bot.wait_until_ready()

    # ==========================================
    # 🚀 每週 VTR 績效週報 (美東週五 17:05)
    # ==========================================
    @tasks.loop(time=time(hour=17, minute=5, tzinfo=ny_tz))
    async def weekly_vtr_report_task(self) -> None:
        """每週五收盤後：自動推送 VTR 績效週報"""
        if not getattr(self.bot, "_is_leader_instance", True):
            return
        import asyncio
        from datetime import datetime as _dt

        now = _dt.now(ny_tz)
        if now.weekday() != 4:
            return

        logger.info("📅 [Weekly Report] 偵測到週五收盤，開始產生績效週報...")

        all_watchlists = await asyncio.to_thread(database.get_all_watchlist)
        unique_users = set(row[0] for row in all_watchlists)

        for uid in unique_users:
            try:
                if not await is_channel_enabled(uid, "briefing_weekly_vtr"):
                    continue
                stats = await GhostTrader.get_vtr_performance_stats(uid)
                if stats["total_trades"] > 0:
                    user = await self.bot.fetch_user(uid)
                    downside_fields = None
                    try:
                        from cogs.embed_builders.alert_embeds.downside_alerts import (
                            create_downside_snapshot_fields,
                        )
                        from services.downside_risk_service import (
                            get_downside_snapshots,
                        )

                        simulated, realized = await get_downside_snapshots(uid)
                        downside_fields = create_downside_snapshot_fields(
                            simulated, realized
                        )
                    except Exception as e:
                        logger.warning(f"週報下行風險快照失敗 (uid={uid}): {e}")
                    embed = build_vtr_stats_embed(
                        user.display_name, stats, downside_fields=downside_fields
                    )
                    await notify(self.bot, uid, "briefing_weekly_vtr", embed=embed)
                    logger.info(f"✅ 週報已發送給用戶 {uid}")
            except Exception as e:
                logger.error(f"發送週報給 {uid} 失敗: {e}")

    @weekly_vtr_report_task.before_loop
    async def before_weekly_vtr_report_task(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: Any) -> None:
    await bot.add_cog(PortfolioMonitorCog(bot))
