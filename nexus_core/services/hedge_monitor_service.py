from collections.abc import Sequence
from typing import Any
import asyncio
import logging
import math

import database
import market_time
from database.cache import get_kv_cache_or_raise
from services.intraday_scanner_gate import filter_scanner_users
from services.notification_dispatcher import is_channel_enabled, notify
from cogs.embed_builder import create_hedge_alert_embed
from database.user_settings import get_full_user_context
from services import market_data_service
from config import get_vix_tier, VIX_LADDER_CONFIG
from market_analysis.risk_engine import (
    get_macro_risk_metrics,
    calculate_vega_adjusted_delta,
    calculate_hedge_instruction,
)

logger = logging.getLogger(__name__)


class HedgeMonitorService:
    """
    Automated Hedging & Alert Pipeline.
    Monitors VIX/IV spikes and pushes actionable hedge instructions.
    """

    def __init__(self, bot: Any):
        self.bot = bot
        self.running = False
        self._monitor_task = None
        self._last_vix_level = None
        self._last_vix_stage = None
        self._check_interval = 300  # 5 minutes

    def start(self) -> None:
        if self.running:
            return
        self.running = True
        self._monitor_task = asyncio.create_task(self._monitor_loop())  # type: ignore
        logger.info("🛡️ Hedge Monitor Service started.")

    def stop(self) -> None:
        self.running = False
        if self._monitor_task:
            self._monitor_task.cancel()
        logger.info("🛑 Hedge Monitor Service stopped.")

    async def _run_monitor_cycle(self) -> None:
        """執行單輪對沖監控：強制驗證 leader、記憶體水位與美股 23/5 交易時段。"""
        if not getattr(self.bot, "_is_leader_instance", True):
            return
        from services.llm_service import is_memory_safe

        if not is_memory_safe():
            logger.warning(
                "🛡️ [Hedge Monitor] 記憶體水位過高 (RAM+Swap > 85%)，跳過本輪監控。"
            )
            return
        if not market_time.is_equity_23x5_open():
            return
        await self._check_spikes_and_alerts()

    async def _monitor_loop(self) -> None:
        while self.running:
            try:
                await self._run_monitor_cycle()
            except Exception as e:
                logger.error(f"Hedge Monitor loop error: {e}", exc_info=True)
            await asyncio.sleep(self._check_interval)

    async def _check_spikes_and_alerts(self) -> None:
        # 0. 先檢查是否仍有開啟 hedge_monitor 與警報頻道的使用者，無人啟用則略過報價抓取
        user_ids = await asyncio.to_thread(database.get_all_user_ids)
        enabled_users: list[int] | None = None
        if user_ids:
            scanner_enabled = await filter_scanner_users(user_ids, "hedge_monitor")
            enabled_users = [
                uid
                for uid in scanner_enabled
                if await is_channel_enabled(uid, "defense_hedge_advice")
            ]
            if not enabled_users:
                logger.info(
                    "🛡️ [Hedge Monitor] 所有使用者皆已關閉 hedge_monitor 或對沖警報頻道，略過 VIX 抓取。"
                )
                return

        # 1. Fetch current VIX
        current_vix = await market_data_service.get_vix_spot_strict()
        if current_vix is None:
            # VIX 未知：不以 18.0 冒充，本輪不判定 Spike，也不覆寫上一輪狀態
            # (避免下一輪拿假值當基準算出假的 10% 跳升)。
            logger.warning("🛡️ Hedge Monitor：VIX 未知，略過本輪 Spike 判定。")
            return
        current_tier = get_vix_tier(current_vix)
        current_stage_idx = next(
            (
                i
                for i, t in enumerate(VIX_LADDER_CONFIG)
                if t["name"] == current_tier["name"]
            ),
            2,
        )

        # 2. Check for VIX stage moves or spikes
        is_spike = False
        stage_move = 0

        if self._last_vix_level is not None:
            vix_change_pct = (current_vix - self._last_vix_level) / self._last_vix_level
            if vix_change_pct >= 0.10:
                is_spike = True

            if self._last_vix_stage is not None:
                stage_move = current_stage_idx - self._last_vix_stage
                if stage_move >= 2:
                    is_spike = True

        # Update state
        self._last_vix_level = current_vix  # type: ignore
        self._last_vix_stage = current_stage_idx  # type: ignore

        if is_spike:
            logger.warning(
                f"🚨 VIX Spike detected! Current: {current_vix:.2f}, Move: {stage_move} stages."
            )
            if enabled_users is not None:
                await self._trigger_global_hedge_assessment(
                    current_vix, stage_move, enabled_users=enabled_users
                )
            else:
                await self._trigger_global_hedge_assessment(current_vix, stage_move)

    async def _trigger_global_hedge_assessment(
        self,
        vix_level: float,
        stage_move: int,
        enabled_users: Sequence[int] | None = None,
    ) -> Any:
        if enabled_users is None:
            raw_ids = await asyncio.to_thread(database.get_all_user_ids)
            scanner_enabled = await filter_scanner_users(raw_ids, "hedge_monitor")
            target_uids = [
                uid
                for uid in scanner_enabled
                if await is_channel_enabled(uid, "defense_hedge_advice")
            ]
        else:
            target_uids = list(enabled_users)
        for uid in target_uids:
            try:
                await self._assess_and_alert_user(uid, vix_level, stage_move)
            except Exception as e:
                logger.error(f"Failed to assess hedge for user {uid}: {e}")

    async def _assess_and_alert_user(
        self, user_id: int, vix_level: float, stage_move: int
    ) -> Any:
        # 1. Refresh Greeks to get latest Vega/Vanna
        from market_analysis.portfolio import refresh_portfolio_greeks

        await refresh_portfolio_greeks(user_id)

        # 2. Calculate Portfolio Risk from Assets table
        user_context = get_full_user_context(user_id)
        from services.asset_manager import AssetManager
        from models.asset import ContextType, TradeMetadata, HoldingMetadata
        import json

        manager = AssetManager()
        total_delta = 0.0
        total_vega = 0.0
        total_vanna = 0.0
        total_theta = 0.0
        total_gamma = 0.0

        spy_df = await market_data_service.get_history_df("SPY", "2d")
        if spy_df is None or spy_df.empty:
            # SPY 未知時不以 670 換算曝險 (fail-closed)：略過此使用者本輪評估。
            logger.warning(f"🛡️ Hedge Monitor：SPY 現價未知，略過 UID {user_id} 評估。")
            return
        spy_price = float(spy_df["Close"].iloc[-1])

        conn = manager._get_conn()
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT context_type, metadata FROM assets WHERE user_id = ? AND context_type IN ('TRADE', 'HOLDING')",
                (user_id,),
            )
            asset_rows = cursor.fetchall()
        finally:
            conn.close()

        if True:
            for row in asset_rows:
                c_type, meta_str = row
                meta = json.loads(meta_str)

                if c_type == ContextType.TRADE:
                    t_meta = TradeMetadata(**meta)
                    total_delta += t_meta.weighted_delta
                    total_vega += t_meta.vega
                    total_vanna += t_meta.vanna
                    total_theta += t_meta.theta
                    total_gamma += t_meta.gamma
                    # Margin is not in metadata yet, but we can approximate or ignore for spike alert
                elif c_type == ContextType.HOLDING:
                    h_meta = HoldingMetadata(**meta)
                    total_delta += h_meta.weighted_delta

        metrics = get_macro_risk_metrics(
            total_delta,
            total_theta,
            0.0,  # Margin used 0.0 for now
            total_gamma,
            user_context.capital,
            spy_price,
            vix_spot=vix_level,
            total_vega=total_vega,
            total_vanna=total_vanna,
        )

        # 3. Calculate Hedge Instruction
        # Account for Hidden Delta: Delta_adj = Delta + Vanna * Delta_Vol
        # Assume Delta_Vol is 10% (0.10) for the spike
        adj_delta = calculate_vega_adjusted_delta(total_delta, total_vanna, 0.10)

        # Hedge using SPY shorting (Delta -1.0)
        hedge_qty = calculate_hedge_instruction(adj_delta, -1.0)
        if abs(hedge_qty) < 5:
            return  # Ignore small hedges

        instr_text = f"建議對沖：{'賣出' if hedge_qty > 0 else '買入'} {abs(hedge_qty)} 股 SPY 以中和當前 {adj_delta:+.1f} 的調整後 Delta 曝險。"
        if abs(adj_delta) > 50:
            instr_text = "⚠️ [緊急對沖指令] " + instr_text

        # 4. LLM Narration —— 頻道關閉、或同一 23/5 交易日同一 VIX 檔位已推過時，不呼叫
        #    LLM（推播不會送出，敘述無人閱讀）。下方的 VTR 對沖紀錄與 hedge_alerts
        #    仍照常寫入：它們餵給 Brinson 歸因，不應因靜音或去重而出現缺口。
        tier_name = str(get_vix_tier(vix_level)["name"])
        session_date = market_time.get_23x5_session_date().strftime("%Y%m%d")
        # 最高檔（VIX 35–999）範圍極寬：每 10 個 VIX 點一個子桶，
        # 否則首次 Extreme 警報後同一交易日的進一步升級會全部靜默。
        if get_vix_tier(vix_level) is VIX_LADDER_CONFIG[-1]:
            # +inf 無法分桶（inf // 10 為 NaN），固定用 INF 後綴，避免整段稽核與警報被略過。
            bucket = int(vix_level // 10) if math.isfinite(vix_level) else "INF"
            tier_name = f"{tier_name}_{bucket}"
        dedup_key = f"hedge_spike_alert_{user_id}_{tier_name}_{session_date}"
        should_notify = await is_channel_enabled(user_id, "defense_hedge_advice")
        if should_notify:
            try:
                already_sent = await asyncio.to_thread(get_kv_cache_or_raise, dedup_key)
            except Exception as e:
                # 讀取失敗 ≠ 已推播。保護性警報寧可重複也不能漏發（且沒有重試機制），
                # 故視為尚未推播並照常送出。
                logger.warning(f"讀取 {dedup_key} 失敗，視為未推播並照常送出: {e}")
                already_sent = None
            if already_sent:
                should_notify = False
        if should_notify:
            narration = await self._generate_narration(
                user_id, metrics.model_dump(), adj_delta, vix_level
            )
        else:
            narration = "（通知已關閉或本交易日已提醒，未生成 AI 敘述）"

        # 5. Polymarket Snapshot mechanism
        poly_snapshot = None
        try:
            if hasattr(self.bot, "polymarket_service"):
                # [Snapshot Mechanism] 獲取目前活躍市場的即時快照
                poly_snapshot = await self.bot.polymarket_service.get_market_snapshot(
                    limit=3
                )
        except Exception as e:
            logger.debug(f"Failed to capture poly snapshot: {e}")

        # 6. VTR Logging & Real Persistence
        from market_analysis.attribution import AttributionEngine

        pre_hedge_greeks = {
            "delta": round(metrics.total_beta_delta, 2),
            "vega": round(metrics.total_vega, 2),
            "vanna": round(metrics.total_vanna, 2),
            "gamma": round(metrics.total_gamma, 4),
        }
        # 將快照序列化存入 vtr_hedge_logs
        await AttributionEngine.log_vtr_hedge(
            user_id, "VIX_SPIKE_HEDGE", pre_hedge_greeks, poly_snapshot
        )

        alert_id = await asyncio.to_thread(
            self._save_alert,
            user_id,
            vix_level,
            stage_move,
            total_delta,
            total_vega,
            hedge_qty,
            instr_text,
            narration,
        )

        # 7. Discord Alert
        if not should_notify:
            return
        await self._send_discord_alert(
            user_id,
            vix_level,
            stage_move,
            metrics,
            adj_delta,
            hedge_qty,
            instr_text,
            narration,
            alert_id,
            poly_snapshot,
            dedup_key=dedup_key,
        )

    async def _generate_narration(
        self, user_id: int, metrics: dict, adj_delta: float, vix: float
    ) -> str:
        prompt = f"""
        當前市場 VIX 急升至 {vix:.2f}。
        用戶組合數據：
        - 淨 Delta 曝險: {metrics["total_beta_delta"]:.2f}
        - 調整後 Delta (考慮 Vanna): {adj_delta:.2f}
        - Vega 曝險: {metrics["total_vega"]:.2f}
        - Vanna 曝險: {metrics["total_vanna"]:.2f}

        請以資深風險控管主管 (CRO) 的口吻，用繁體中文解釋為什麼需要對沖。
        說明 IV 上升對當前部位的具體威脅（特別是隱含 Delta 的擴張）。
        字數控制在 80 字以內，語氣冷靜專業。
        """
        # We can use a simplified call to llm_service
        try:
            from services.llm_service import llm_create, LLM_MODEL_NAME, is_memory_safe

            if not is_memory_safe():
                logger.warning(
                    "🛡️ [Hedge Monitor] 記憶體水位過高 (RAM > 85%)，跳過 LLM 敘述生成，改用預設文案。"
                )
                return "市場波動劇烈，組合 Delta 已偏離中性。建議執行對沖以鎖定風險。"

            response = await llm_create(
                model=LLM_MODEL_NAME,
                messages=[
                    {
                        "role": "system",
                        "content": "You are a Quant Risk Manager. You must answer in 100% fluent Traditional Chinese (繁體中文) using Taiwanese market terminology.",
                    },
                    {"role": "user", "content": prompt},
                ],
                max_completion_tokens=200,
            )
            content = response.choices[0].message.content
            return str(content.strip()) if content else "市場波動劇烈，建議執行對沖。"
        except Exception:
            return "市場波動劇烈，組合 Delta 已偏離中性。建議執行對沖以鎖定風險。"

    def _save_alert(  # type: ignore
        self,
        user_id: Any,
        vix: Any,
        stage_move: Any,
        delta: Any,
        vega: Any,
        hedge_qty: Any,
        instr: Any,
        narration: Any,
    ):
        from database.connection import execute_write

        return execute_write(
            """
            INSERT INTO hedge_alerts (user_id, vix_level, vix_stage_move, portfolio_delta, portfolio_vega, hedge_instrument, hedge_contracts, instruction_text, narration)
            VALUES (?, ?, ?, ?, ?, 'SPY', ?, ?, ?)
        """,
            (user_id, vix, stage_move, delta, vega, hedge_qty, instr, narration),
        )

    async def _send_discord_alert(  # type: ignore
        self,
        user_id: Any,
        vix: Any,
        stage_move: Any,
        metrics: Any,
        adj_delta: Any,
        hedge_qty: Any,
        instr: Any,
        narration: Any,
        alert_id: Any,
        poly_snapshot: Any = None,
        dedup_key: str | None = None,
    ):
        if not await is_channel_enabled(user_id, "defense_hedge_advice"):
            logger.info(
                f"使用者 {user_id} 已關閉 defense_hedge_advice，略過組合對沖警報。"
            )
            return
        tier = get_vix_tier(vix)
        embed = create_hedge_alert_embed(
            vix=vix,
            stage_move=stage_move,
            tier_name=str(tier["name"]),
            tier_emoji=str(tier["emoji"]),
            color_hex=int(tier.get("color_hex", 0xE74C3C)),
            total_beta_delta=metrics.total_beta_delta,
            adjusted_delta=adj_delta,
            total_vega=metrics.total_vega,
            hedge_quantity=hedge_qty,
            instruction_text=instr,
            narration=narration,
            alert_id=alert_id,
            poly_snapshot=poly_snapshot,
        )
        await notify(
            self.bot,
            user_id,
            "defense_hedge_advice",
            embed=embed,
            dedup_key=dedup_key,
        )
