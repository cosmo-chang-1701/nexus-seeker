"""盤中量化掃描與對沖背景處理管道（IntradayScanPipeline）。"""

import asyncio
import logging
import math
import re
from datetime import datetime, timedelta
from typing import Any, Dict, Literal, Optional, Sequence
from zoneinfo import ZoneInfo

from market_time import ny_tz, is_market_open, is_within_post_close_window
from models.schemas import WatchlistEvaluation

from market_analysis.push_engine.clock import CONFIRMATION_WINDOW_ET, is_within
from market_analysis.push_engine.exits_positions import (
    StopOrderView,
    detect_long_stop_touches,
)
from market_analysis.wall_break import T1StructureMetrics
from market_analysis.wall_break_entry import (
    T1_DAILY_P1_CAP,
    T1_STAGE1_SHARES,
    T1EntryDecision,
)
from market_analysis.intraday_pipeline.evaluation import evaluate_watchlist_symbol
from market_analysis.dynamic_rollover.regime_hedge_sizing import MINUS3X_ETF_SYMBOLS
from services import escape_valve_service, mdd_guard_service
from services.intraday_scanner_gate import filter_scanner_users
from market_analysis.sentiment.skew_taxonomy import (
    is_broad_market_positive,
    is_long_gamma_sqz_callwall_exempt,
    priority_tracking_rank,
)


logger = logging.getLogger(__name__)

# 深度掃描對齊時間點 (每小時 :10/:40 ET)。
# 為什麼：避開 :00/:15/:30/:45 巡邏與 :02/:17/:32/:47 價量監測的尖峰，
# 且 :10/:40 時 edge 期權快照（約 30 分鐘一換）與 15m/30m K 棒皆已定案。
_PIPELINE_SLOT_MINUTES: tuple[int, ...] = (10, 40)
# GEX 牆突破快速偵測時槽 (每小時 :03/:18/:33/:48 ET)。
# 為什麼：15m K 棒收盤後約 1–2 分鐘 Yahoo 才定案；:02 為價量監測、:05 為持倉監控、
# :10/:40 為深度掃描，故選 :03 錯開尖峰，把偵測延遲壓到約 3 分鐘。
_WALL_BREAK_FAST_SLOT_MINUTES: tuple[int, ...] = (3, 18, 33, 48)
# 快速路徑可用的深度評估最大年齡：深度掃描週期 30 分鐘＋餘裕。更舊代表深度掃描
# 被跳過，GEX 快照不可信，交給下一次深度掃描的最近 2 根 K 棒補偵測。
_FAST_EVAL_MAX_AGE_SECONDS = 40 * 60

# 最短睡眠秒數：避免剛跑完仍落在同一個時間點分鐘內而重複執行。
_MIN_SLOT_SLEEP_SECONDS = 60.0


# 相鄰兩輪掃描開始時間的最小間隔（20 分鐘，即 30 分鐘週期的 2/3）。
# 為什麼：開盤後或重啟後第一輪不在 :10/:40 時槽上，若結束後直接取「下一個時槽」，
# 可能 1 分鐘內又跑一輪，造成重複抓取期權鏈與重複評估。
_MIN_SCAN_GAP_SECONDS = 20 * 60.0


def _t1_p1_exposure_ratio(title: str) -> float:
    """P1 卡標題的「右側第一段 N%」即資金試算股數佔百股的比例（隨 MDD 等級變動）。"""
    match = re.search(r"右側第一段 (\d+)%", title)
    return int(match.group(1)) / 100 if match else T1_STAGE1_SHARES / 100


def _is_evaluation_skew_exempt(
    watchlist_eval: Optional[WatchlistEvaluation],
) -> bool:
    """檢查單筆評估是否符合 LONG_GAMMA + 日線 SQZ 擴張 + CallWall 上移豁免。"""
    if watchlist_eval is None:
        return False
    raw_gex = getattr(watchlist_eval, "symbol_gex", None)
    gex = raw_gex if isinstance(raw_gex, dict) else {}
    metrics = getattr(watchlist_eval, "metrics", None)
    if metrics is None:
        return False
    return is_long_gamma_sqz_callwall_exempt(
        gex.get("net_gex"),
        getattr(metrics, "squeeze_momentum", None),
        call_wall=gex.get("call_wall") or getattr(metrics, "gex_max_call_wall", None),
        previous_call_wall=(
            gex.get("previous_call_wall")
            or getattr(metrics, "previous_call_wall", None)
        ),
        call_wall_reanchored_up=bool(gex.get("call_wall_reanchored_up", False)),
        is_sqz_expanding=getattr(metrics, "is_sqz_expanding", None),
    )


def _sort_watchlist_by_priority(
    items: list[tuple[str, Optional[WatchlistEvaluation]]],
    market_regime: Optional[str],
) -> list[tuple[str, Optional[WatchlistEvaluation]]]:
    """大盤轉正時將 #1 優先追蹤候選穩定排至最前；非正向體制維持原順序。"""
    if not is_broad_market_positive(market_regime):
        return list(items)
    return sorted(
        items,
        key=lambda pair: (
            0
            if priority_tracking_rank(
                _is_evaluation_skew_exempt(pair[1]), market_regime
            )
            == 1
            else 1
        ),
    )


def _seconds_until_next_slot(
    now_et: datetime,
    slot_minutes: tuple[int, ...] = _PIPELINE_SLOT_MINUTES,
    last_scan_start: Optional[datetime] = None,
    min_gap_seconds: float = _MIN_SCAN_GAP_SECONDS,
) -> float:
    """回傳距離下一個 :10/:40 時間點的秒數（最少 60 秒）。

    now_et 必須為 ET 時間。恰在時間點上時視為已過，取下一個時間點。
    若提供 last_scan_start（上一輪掃描開始時間，須為 aware datetime），
    則時槽另須不早於 last_scan_start + min_gap_seconds，避免背靠背掃描。
    """
    earliest = now_et
    if last_scan_start is not None:
        earliest = max(now_et, last_scan_start + timedelta(seconds=min_gap_seconds))
    base = earliest.replace(minute=0, second=0, microsecond=0)
    candidates = [base + timedelta(minutes=m) for m in slot_minutes]
    candidates.append(base + timedelta(hours=1, minutes=min(slot_minutes)))
    for slot in candidates:
        # 對 now_et 嚴格大於（恰在時槽上視為已過）；對間隔下限則允許等於。
        if slot > now_et and slot >= earliest:
            return max((slot - now_et).total_seconds(), _MIN_SLOT_SLEEP_SECONDS)
    return _MIN_SLOT_SLEEP_SECONDS  # pragma: no cover


class IntradayScanPipeline:
    """
    盤中量化掃描與對沖背景處理管道。
    每 30 分鐘執行一次，刷新 UOA 快取，並執行 GEX 牆突破偵測與 T+1 突破推播。
    """

    def __init__(self, bot: Any):
        self.bot = bot
        self.is_running = False
        self._task: Optional[asyncio.Task] = None
        # 上一輪掃描開始時間，供 _seconds_until_next_slot 計算最小間隔。
        self._last_scan_started: Optional[datetime] = None
        # GEX 牆突破／跌破：同一輪內同一標的只計算一次，多位使用者共用結果。
        from services.wall_break_service import WallBreakMonitor

        self._wall_break_monitor = WallBreakMonitor()
        # 快速偵測路徑：detect_only 監控器不寫錨點、不做 T+1；評估快取取自深度掃描。
        self._wall_break_fast_monitor = WallBreakMonitor(detect_only=True)
        self._latest_evals: dict[str, tuple[datetime, WatchlistEvaluation]] = {}
        self._deep_cycle_running = False
        self._fast_task: Optional[asyncio.Task] = None

    def start(self) -> None:
        """啟動異步監控管道"""
        if not self.is_running:
            self.is_running = True
            self._task = asyncio.create_task(self._run_loop())
            self._fast_task = asyncio.create_task(self._run_wall_break_fast_loop())
            logger.info("✅ IntradayScanPipeline 異步掃描管道啟動。")

    def stop(self) -> None:
        """停止異步監控管道"""
        self.is_running = False
        if self._task:
            self._task.cancel()
            logger.info("🛑 IntradayScanPipeline 異步掃描管道停止。")
        if self._fast_task:
            self._fast_task.cancel()

    async def evaluate_watchlist_symbol(
        self, symbol: str
    ) -> Optional[WatchlistEvaluation]:
        return await evaluate_watchlist_symbol(symbol)

    async def _refresh_uoa_cache(self, symbol: str) -> None:
        """刷新單一標的的 UOA 快取與歷史（資料步驟，與任何通知頻道設定無關）。

        讀取端：推播引擎 CH1 的重倉 PUT BTO 否決與 STO 上限、`/x` 終端。
        抓取失敗（無到期日、現價無效、任一目標到期日期權鏈抓取失敗或偵測例外）時
        `detect_uoa(strict=True)` 會拋出 `UoaFetchError`，此處記警告並略過 kv 與歷史寫入，
        保留舊快照；抓取成功但沒有異常活動時照常以空清單覆寫。
        避險標的 (BOXX／BIL) 不抓取、不寫入。
        """
        sym = symbol.upper()
        if sym in ("BOXX", "BIL"):
            return

        from market_analysis.sentiment_engine import SentimentEngine

        try:
            result = await SentimentEngine.detect_uoa(sym, strict=True)
        except Exception as fetch_err:
            logger.warning(f"[{sym}] UOA 數據取得失敗，保留舊快取: {fetch_err}")
            return
        uoa_list: list[dict[str, Any]] = result if isinstance(result, list) else []

        # 寫回 /x 終端共用的 kv_cache，避免 /x 對同一標的重複觸發昂貴的自癒偵測。
        try:
            from database.cache import save_kv_cache

            await save_kv_cache(f"uoa_{sym}", uoa_list)
        except Exception as cache_err:
            logger.warning(f"[{sym}] UOA 快取寫回失敗: {cache_err}")

        # 同一份資料另存一份可回看的歷史：上面的 kv_cache 是 upsert，每輪覆蓋前一輪。
        # database/uoa_history.py::get_recent_uoa 沒有 production 讀取者；此表是刻意
        # 保留的，只做寫入與保留期清理，不產生額外的期權鏈抓取成本。
        try:
            from database.uoa_history import save_uoa_observations
            from market_analysis.evaluation_recorder import current_bar_ts

            await save_uoa_observations(sym, current_bar_ts(), uoa_list)
        except Exception as hist_err:
            logger.warning(f"[{sym}] UOA 歷史寫入失敗: {hist_err}")

    async def _check_live_stop_touches(
        self,
        user_id: int,
        sym: str,
        watchlist_eval: Optional[WatchlistEvaluation],
        today: str,
    ) -> bool:
        """偵測指定標的是否觸及賣方 STOP/STOP_LIMIT 委託並寫入 LIVE 同日停損鎖。"""
        metrics = getattr(watchlist_eval, "metrics", None)
        raw_spot = getattr(metrics, "current_price", None)
        if raw_spot is None or isinstance(raw_spot, bool):
            return False
        try:
            spot = float(raw_spot)
        except (TypeError, ValueError, OverflowError):
            return False
        if not math.isfinite(spot) or spot <= 0:
            return False

        import database.orders
        from database import push_engine_state

        try:
            orders = await asyncio.to_thread(database.orders.get_all_active_orders)
        except Exception as e:
            logger.warning(f"[{sym}] 讀取待成交停損單失敗 (uid={user_id}): {e}")
            return True

        views: list[StopOrderView] = []
        for order in orders:
            order_type = str(order.get("order_type") or "").upper()
            side = str(order.get("side") or "").upper()
            if order_type not in ("STOP", "STOP_LIMIT") or side == "BUY":
                continue
            order_sym = str(order.get("symbol") or "").upper()
            if order_sym != sym:
                continue
            raw_stop = order.get("stop_price")
            if raw_stop is None or isinstance(raw_stop, bool):
                continue
            try:
                stop_price = float(raw_stop)
                order_uid = int(order["user_id"])
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            if not math.isfinite(stop_price) or stop_price <= 0:
                continue
            views.append(StopOrderView(order_uid, order_sym, stop_price))

        if not views:
            return False

        failed_for_user = False
        for touched_uid, _touched_sym in detect_long_stop_touches(views, {sym: spot}):
            try:
                await push_engine_state.mark_long_stopout(
                    touched_uid, push_engine_state.MODE_LIVE, today
                )
            except Exception as e:
                logger.warning(
                    f"[{sym}] 寫入 LIVE 同日停損鎖失敗 (uid={touched_uid}): {e}"
                )
                if touched_uid == user_id:
                    failed_for_user = True
        return failed_for_user

    async def _dispatch_wall_break_alerts(
        self,
        user_id: int,
        ticker: str,
        watchlist_eval: Optional[WatchlistEvaluation],
        monitor: Optional[Any] = None,
        watcher_user_ids: Optional[Sequence[int]] = None,
    ) -> None:
        """GEX 牆突破／跌破偵測與 T+1 突破推播（通道 push_engine_p1_entry／push_engine_p2_watch）。

        資料蒐集（錨點、事件、T+1 結算）一律執行，即使推播開關關閉——事件表是
        前向蒐集紀錄。盤中 CANDIDATE 與 T+1 跌破／FAKE／UNDETERMINED 僅記錄不推播，
        僅 T+1 CONFIRMED 突破依閘門結果推播 P1／P2。任何失敗只記錄警告。
        """
        try:
            import config

            active_monitor = monitor or self._wall_break_monitor
            watchers = (
                list(watcher_user_ids) if watcher_user_ids is not None else [user_id]
            )
            outcome = await active_monitor.process_symbol(
                ticker, watchlist_eval, watcher_user_ids=watchers
            )
            if not config.WALL_BREAK_ALERT_ENABLED:
                return
            sym = ticker.upper()
            now_et = datetime.now(ny_tz)
            stopout_check_failed = await self._check_live_stop_touches(
                user_id, sym, watchlist_eval, now_et.strftime("%Y-%m-%d")
            )
            # 不建議開立或加碼 −3x：只略過進場卡；上面的停損觸價檢查照常執行
            if sym in MINUS3X_ETF_SYMBOLS:
                return
            if not outcome.t1 and not outcome.t1_upgrades:
                return

            for row, ev, t1 in outcome.t1:
                if t1.verdict != "CONFIRMED" or ev.direction != "BREAKOUT":
                    continue
                try:
                    event_id = int(row["id"])
                    await self._push_wall_break_t1_entry(
                        user_id,
                        sym,
                        row,
                        outcome.t1_metrics.get(event_id),
                        outcome.t1_entry_decisions.get(event_id),
                        upgrade=False,
                        stopout_check_failed=stopout_check_failed,
                    )
                except Exception as e:
                    logger.warning(f"[{sym}] 牆突破 T+1 推播失敗 (uid={user_id}): {e}")

            for row in outcome.t1_upgrades:
                try:
                    event_id = int(row["id"])
                    await self._push_wall_break_t1_entry(
                        user_id,
                        sym,
                        row,
                        T1StructureMetrics.from_json(row.get("t1_metrics_json")),
                        outcome.t1_entry_decisions.get(event_id),
                        upgrade=True,
                        stopout_check_failed=stopout_check_failed,
                    )
                except Exception as e:
                    logger.warning(
                        f"[{sym}] 牆突破 T+1 升級推播失敗 (uid={user_id}): {e}"
                    )
        except Exception as e:
            logger.warning(f"[{ticker}] 牆突破派發失敗 (uid={user_id}): {e}")

    async def _push_wall_break_t1_entry(
        self,
        user_id: int,
        sym: str,
        row: Dict[str, Any],
        metrics: Optional[T1StructureMetrics],
        decision: Optional[T1EntryDecision],
        *,
        upgrade: bool,
        stopout_check_failed: bool = False,
    ) -> None:
        """T+1 確認突破卡（結算卡或確認期升級卡）。

        任何讀取／認領失敗一律拋出由呼叫端記警告、不推播。去重以
        `wall_break_t1_sent` 的認領為準（寧可漏推，不重複下單指令）。
        """
        if decision is None:
            logger.warning(f"[{sym}] 牆突破 T+1 無進場評估結果，略過 (uid={user_id})")
            return
        now_et = datetime.now(ny_tz)
        if upgrade:
            if not decision.structure_ok:
                logger.info(f"[{sym}] 牆突破 T+1 結構已失效，不升級 (uid={user_id})")
                return
            if not decision.all_passed or not is_within(now_et, CONFIRMATION_WINDOW_ET):
                return
            if metrics is None:
                logger.warning(
                    f"[{sym}] 牆突破 T+1 結構數值缺失，不升級 (uid={user_id})"
                )
                return

        from cogs.embed_builders.wall_break_embeds import (
            create_wall_break_t1_entry_embed,
        )
        from database.push_engine_state import (
            CHANNEL_CH1,
            MODE_DRY_RUN,
            SOURCE_T1_P1,
            EntryCard,
            claim_active_trade,
            default_position_tier,
            get_daily_state,
            has_long_stopout_any_mode,
            record_entry_card,
            release_active_trade,
        )
        from market_analysis.push_engine.silence_gate import (
            classify_cash_scenario,
            non_ch4_cap,
        )
        from database.wall_break import (
            claim_t1_send,
            count_t1_p1_sent,
            has_t1_sent,
            release_t1_send,
        )
        from services.notification_dispatch_recorder import DispatchRecord
        from services.notification_dispatcher import is_channel_enabled, notify
        from cogs.embed_builders.push_engine_embeds import apply_mode_label
        from market_analysis.regime_profile import profile_mode_label
        from services.core_rotation_target_tracker import (
            record_funding_instruction,
            release_funding_instruction,
        )
        from services.wall_break_entry_service import (
            build_t1_user_card_with_account,
            funding_orders,
            ledger_quantities,
        )

        p1_enabled = await is_channel_enabled(user_id, "push_engine_p1_entry")
        p2_enabled = await is_channel_enabled(user_id, "push_engine_p2_watch")
        if not p1_enabled and not p2_enabled:
            return
        if await mdd_guard_service.is_red_lockout_active(user_id):
            logger.info(f"[{sym}] MDD 紅燈鎖定，T+1 卡片不推播 (uid={user_id})")
            return
        valve = await escape_valve_service.get_escape_valve_entry_block(user_id)
        if valve is not None:
            logger.info(f"[{sym}] {valve.reason}，T+1 卡片不推播 (uid={user_id})")
            return
        event_id = int(row["id"])
        today = now_et.strftime("%Y-%m-%d")
        if upgrade:
            # 唯讀檢查本事件是否已發過 P1（已發過者不得再補一張「今日零下單」的觀察卡）
            if await asyncio.to_thread(has_t1_sent, event_id, user_id, "P1"):
                return
        try:
            p1_sent_today: Optional[int] = await asyncio.to_thread(
                count_t1_p1_sent, user_id, today
            )
        except Exception as e:
            logger.warning(f"[{sym}] 當日准入推送計數讀取失敗 (uid={user_id}): {e}")
            p1_sent_today = None

        # 與推播引擎共用的當日換倉計數；讀取失敗不發 P1
        try:
            shared_trades_today: Optional[int] = (
                await asyncio.to_thread(get_daily_state, user_id, MODE_DRY_RUN, today)
            ).active_trades_today
        except Exception as e:
            logger.warning(f"[{sym}] 當日換倉計數讀取失敗 (uid={user_id}): {e}")
            shared_trades_today = None

        has_long_stopout_today: Optional[bool]
        if stopout_check_failed:
            has_long_stopout_today = None
        else:
            try:
                # 任一命名空間（推播引擎 DRY_RUN／本管線 LIVE）記錄的停損皆鎖定
                has_long_stopout_today = await asyncio.to_thread(
                    has_long_stopout_any_mode, user_id, today
                )
            except Exception as e:
                logger.warning(f"[{sym}] 同日停損鎖狀態讀取失敗 (uid={user_id}): {e}")
                has_long_stopout_today = None

        card, account, card_profile = await build_t1_user_card_with_account(
            self.bot,
            user_id,
            sym,
            row,
            metrics,
            decision,
            now_et,
            p1_sent_today,
            has_long_stopout_today=has_long_stopout_today,
            shared_trades_today=shared_trades_today,
        )
        target_channel: Literal["push_engine_p1_entry", "push_engine_p2_watch"]
        if card.tier == "P1":
            if not p1_enabled:
                return
            target_channel = "push_engine_p1_entry"
        else:
            if not p2_enabled:
                return
            target_channel = "push_engine_p2_watch"

        in_confirm_window = is_within(now_et, CONFIRMATION_WINDOW_ET)
        p2_tier = (
            "FUND" if (upgrade or (decision.all_passed and in_confirm_window)) else "P2"
        )
        claimed_tier = "P1" if card.tier == "P1" else p2_tier
        claim = await claim_t1_send(
            event_id,
            user_id,
            claimed_tier,
            today,
            T1_DAILY_P1_CAP,
        )
        if claim == "CAP":
            card, _, card_profile = await build_t1_user_card_with_account(
                self.bot,
                user_id,
                sym,
                row,
                metrics,
                decision,
                now_et,
                T1_DAILY_P1_CAP,
                has_long_stopout_today=has_long_stopout_today,
                account=account,
                shared_trades_today=shared_trades_today,
            )
            if card.tier == "P1":
                return
            if not p2_enabled:
                return
            target_channel = "push_engine_p2_watch"
            claimed_tier = "FUND"
            claim = await claim_t1_send(
                event_id, user_id, claimed_tier, today, T1_DAILY_P1_CAP
            )
        if claim != "CLAIMED":
            return

        ymd = str(row["trade_date"]).replace("-", "")
        if card.tier == "P1":
            dedup_key = f"push_live_t1_p1_{user_id}_{sym}_{ymd}"
            record = DispatchRecord(
                sym,
                "ENTRY",
                scenario="TRUE_BREAKOUT_T1_P1",
                action="WALL_BREAK_T1_P1",
                direction="LONG",
                exposure_ratio=_t1_p1_exposure_ratio(card.title),
                price=decision.spot,
            )
        else:
            dedup_key = (
                f"push_live_t1_fund_{user_id}_{sym}_{ymd}"
                if claimed_tier == "FUND"
                else f"push_live_t1_p2_{user_id}_{sym}_{ymd}"
            )
            record = DispatchRecord(
                sym,
                "INFO",
                scenario="TRUE_BREAKOUT_T1_P2",
                action="WALL_BREAK_T1_P2",
                direction="LONG",
                price=decision.spot,
            )
        embed = create_wall_break_t1_entry_embed(card)
        # 模式標籤：直接取該卡試算所用的進場參數組，不再二次讀取
        apply_mode_label(embed, profile_mode_label(card_profile))

        quota_claimed = False
        if card.tier == "P1":
            # T+1 屬非通道 4：上限依現金情境（缺值按 A）
            cap = non_ch4_cap(
                None
                if account is None
                else classify_cash_scenario(
                    account.cash, account.short_put_collateral, account.nav
                )
            )
            try:
                quota_claimed = await claim_active_trade(
                    user_id, MODE_DRY_RUN, today, cap
                )
            except Exception as e:
                logger.warning(f"[{sym}] 換倉額度認領失敗 (uid={user_id}): {e}")
            if not quota_claimed:
                logger.warning(
                    f"[{sym}] 換倉額度未認領到，T+1 准入卡不推播 (uid={user_id})"
                )
                await release_t1_send(event_id, user_id, claimed_tier)
                return

        # 送卡前記資金帳本；記錄失敗即不送並退回認領
        fund_day = now_et.date()
        if card.tier == "P1":
            recorded = False
            funding = card.funding
            if funding is not None and account is not None:
                try:
                    recorded = await record_funding_instruction(
                        user_id,
                        fund_day,
                        dedup_key,
                        funding_orders(sym, funding.plan, funding.target_shares),
                        ledger_quantities(account),
                    )
                except Exception as e:
                    logger.warning(
                        f"[{sym}] 資金指令紀錄失敗 (uid={user_id}): {type(e).__name__}"
                    )
            if not recorded:
                logger.warning(
                    f"[{sym}] 資金指令未記錄，T+1 准入卡不推播 (uid={user_id})"
                )
                await release_t1_send(event_id, user_id, claimed_tier)
                if quota_claimed:
                    await release_active_trade(user_id, MODE_DRY_RUN, today)
                return

        async def _record_p1_ledger() -> None:
            """把 T+1 P1 卡的停損、股數與牆寫入帳本；失敗只記警告。"""
            funding = card.funding
            if card.tier != "P1" or funding is None:
                return
            try:
                await record_entry_card(
                    user_id,
                    MODE_DRY_RUN,
                    EntryCard(
                        symbol=sym,
                        channel=CHANNEL_CH1,
                        stage=1,
                        sent_trade_date=today,
                        source=SOURCE_T1_P1,
                        entry_price=funding.limit_price,
                        stop_price=funding.stop_price,
                        target_shares=funding.target_shares,
                        call_wall_at_entry=decision.new_call_wall,
                        breakout_wall=row["old_wall"],
                        position_tier=default_position_tier(CHANNEL_CH1),
                    ),
                )
            except Exception as e:
                logger.warning(
                    f"[{sym}] T+1 進場卡帳本寫入失敗 (uid={user_id}): {type(e).__name__}"
                )

        try:
            sent = await notify(
                self.bot,
                user_id,
                target_channel,
                embed=embed,
                dedup_key=dedup_key,
                record=record,
            )
        except Exception as e:
            logger.error(
                f"[{sym}] 牆突破 T+1 推播失敗 "
                f"(event_id={event_id}, user_id={user_id}, tier={claimed_tier}, error={e})",
                extra={
                    "event_id": event_id,
                    "user_id": user_id,
                    "symbol": sym,
                    "claimed_tier": claimed_tier,
                    "error": str(e),
                },
                exc_info=True,
            )
            # DM 可能已入列：兩種認領都保留（換倉計數寧可多算），帳本照記
            await _record_p1_ledger()
            raise
        if not sent:
            logger.warning(
                f"[{sym}] 牆突破 T+1 推播未入列，釋放認領配額 "
                f"(event_id={event_id}, user_id={user_id}, tier={claimed_tier}, dedup_key={dedup_key})",
                extra={
                    "event_id": event_id,
                    "user_id": user_id,
                    "symbol": sym,
                    "claimed_tier": claimed_tier,
                    "dedup_key": dedup_key,
                },
            )
            await release_t1_send(event_id, user_id, claimed_tier)
            if quota_claimed:
                await release_active_trade(user_id, MODE_DRY_RUN, today)
            if card.tier == "P1":
                await release_funding_instruction(user_id, fund_day, dedup_key)
            return
        await _record_p1_ledger()

    async def _run_wall_break_fast_pass(self) -> None:
        """單輪快速偵測：用深度掃描快取的評估，僅重跑牆突破偵測（不新增期權鏈抓取）。

        兩路徑可能偵測同一事件，但 wall_break_events 的 UNIQUE 鍵＋INSERT OR IGNORE
        保證只有新增者進入 outcome.intraday，因此不會重複推播。
        """
        import config

        if not config.WALL_BREAK_FAST_PASS_ENABLED:
            return
        if not getattr(self.bot, "_is_leader_instance", True):
            return
        # 收盤後 15 分鐘內的 :03 時槽（16:03，半日市 13:03）仍放行一輪，讓最後一根
        # 常規盤 15m K 棒（15:45–16:00）被評估；深度掃描 (_run_loop) 不受影響。
        if not is_market_open() and not is_within_post_close_window():
            return
        from services.llm_service import is_memory_safe

        if not is_memory_safe():
            logger.warning("[WallBreak FastPass] 記憶體水位過高，跳過本輪快速偵測。")
            return
        if self._deep_cycle_running:
            logger.info("[WallBreak FastPass] 深度掃描進行中，跳過本輪快速偵測。")
            return

        import database

        monitor = self._wall_break_fast_monitor
        monitor.begin_cycle()
        try:
            rows = await asyncio.to_thread(database.get_all_watchlist)
            all_uids = [uid for uid, _symbol, _meta in rows]
            enabled_uids = set(
                await filter_scanner_users(all_uids, "intraday_watchlist_pipeline")
            )
            users_by_symbol: Dict[str, list] = {}
            for uid, symbol, _meta in rows:
                if uid in enabled_uids:
                    users_by_symbol.setdefault(str(symbol).upper(), []).append(uid)

            now = datetime.now(ny_tz)
            # 清理評估快取：已不在任何自選清單、或已逾期的項目（本來就會被跳過）。
            for stale_sym in [
                s
                for s, (ts, _ev) in self._latest_evals.items()
                if s not in users_by_symbol
                or (now - ts).total_seconds() > _FAST_EVAL_MAX_AGE_SECONDS
            ]:
                self._latest_evals.pop(stale_sym, None)

            if not users_by_symbol:
                return

            for sym, uids in users_by_symbol.items():
                try:
                    cached = self._latest_evals.get(sym)
                    if cached is None:
                        continue
                    ts, ev = cached
                    if (now - ts).total_seconds() > _FAST_EVAL_MAX_AGE_SECONDS:
                        continue
                    for uid in uids:
                        await self._dispatch_wall_break_alerts(
                            uid, sym, ev, monitor=monitor
                        )
                except Exception as e:
                    logger.warning(f"[{sym}] 牆突破快速偵測失敗: {e}")
        except Exception as e:
            logger.warning(f"[WallBreak FastPass] 本輪失敗: {e}")
        finally:
            try:
                from services.notification_dispatch_recorder import (
                    flush_dispatch_records,
                )

                await flush_dispatch_records()
            except Exception as e:
                logger.warning(f"[WallBreak FastPass] flush 失敗: {e}")

    async def _run_wall_break_fast_loop(self) -> None:
        while self.is_running:
            try:
                await asyncio.sleep(
                    _seconds_until_next_slot(
                        datetime.now(ny_tz),
                        slot_minutes=_WALL_BREAK_FAST_SLOT_MINUTES,
                    )
                )
                await self._run_wall_break_fast_pass()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"❌ WallBreak 快速偵測迴圈錯誤: {e}", exc_info=True)
                await asyncio.sleep(60)

    async def _run_loop(self) -> None:
        while self.is_running:
            try:
                # 只有 leader 實例才推播，避免多實例部署重複發送 DM。
                # 這裡逐輪檢查而非在建構時檢查：cog 於 setup_hook 載入時
                # leader 尚未選舉（bot.py 於 on_ready 才決定），且 leader 身分
                # 會隨 _leader_lock_loop 在執行期間變動。
                if not getattr(self.bot, "_is_leader_instance", True):
                    await asyncio.sleep(600)
                    continue

                # 1. 取得當下美東時間與交易時段 phase
                now_ny = datetime.now(ZoneInfo("America/New_York"))

                # 檢查美股是否開盤
                market_active = is_market_open()

                # 計算當前 Phase
                phase = "Closed"
                if market_active:
                    # 獲取今日開收盤時間
                    import pandas_market_calendars as mcal
                    from datetime import timedelta

                    nyse_calendar = mcal.get_calendar("NYSE")
                    schedule = nyse_calendar.schedule(
                        start_date=now_ny.date(), end_date=now_ny.date()
                    )

                    if not schedule.empty:
                        row = schedule.iloc[0]
                        market_open = (
                            row["market_open"].tz_convert(ny_tz).to_pydatetime()
                        )
                        market_close = (
                            row["market_close"].tz_convert(ny_tz).to_pydatetime()
                        )

                        phase_a_end = market_open + timedelta(hours=1)
                        phase_c_start = market_close - timedelta(hours=1)

                        if market_open <= now_ny < phase_a_end:
                            phase = "Phase A"
                        elif phase_a_end <= now_ny < phase_c_start:
                            phase = "Phase B"
                        elif phase_c_start <= now_ny <= market_close:
                            phase = "Phase C"

                if phase == "Closed":
                    # 休市時，每 10 分鐘檢查一次
                    logger.info(
                        "市場已休市或尚未開盤。IntradayScanPipeline 進入待機..."
                    )
                    await asyncio.sleep(600)
                    continue

                # AGENTS.md §4：盤中背景迴圈一律受 85% RAM 閘門約束。本管線每輪
                # 對每位使用者的每檔自選標的抓報價、期權鏈與 GEX，
                # 記憶體吃緊時整輪略過，下一輪 (下一個 :10/:40) 再試。
                from services.llm_service import is_memory_safe

                if not is_memory_safe():
                    logger.warning(
                        "🤖 [Intraday Pipeline] 記憶體水位過高 (RAM+Swap > 85%)，"
                        "跳過本輪掃描。"
                    )
                    await asyncio.sleep(
                        _seconds_until_next_slot(
                            datetime.now(ny_tz), last_scan_start=self._last_scan_started
                        )
                    )
                    continue

                self._last_scan_started = datetime.now(ny_tz)
                self._wall_break_monitor.begin_cycle()
                self._deep_cycle_running = True
                logger.info(
                    f"🤖 [Intraday Pipeline] 盤中深度掃描觸發。當前時段: {phase}"
                )

                # 2. 獲取所有使用者資訊，過濾已開啟盤中深度掃描的使用者
                import database

                user_ids = await asyncio.to_thread(database.get_all_user_ids)
                enabled_user_ids = await filter_scanner_users(
                    user_ids, "intraday_watchlist_pipeline"
                )
                if not enabled_user_ids:
                    logger.info(
                        "🤖 [Intraday Pipeline] 無已開啟 intraday_watchlist_pipeline 之使用者，跳過本輪掃描。"
                    )
                    self._deep_cycle_running = False
                    await asyncio.sleep(
                        _seconds_until_next_slot(
                            datetime.now(ny_tz), last_scan_start=self._last_scan_started
                        )
                    )
                    continue

                # 跨使用者共用：每輪每標的只執行一次深度評估與一次 UOA 快取刷新
                cycle_evals: dict[str, Optional[WatchlistEvaluation]] = {}
                uoa_refreshed: set[str] = set()

                for uid in enabled_user_ids:
                    ctx = await asyncio.to_thread(database.get_full_user_context, uid)
                    if getattr(ctx, "load_failed", False) is True:
                        logger.error(
                            f"[Intraday Pipeline] 使用者 {uid} 帳戶資料讀取失敗，本輪略過掃描"
                        )
                        continue
                    # 掃描 watchlist 中的標的
                    watchlist = await asyncio.to_thread(
                        database.get_user_watchlist, uid
                    )
                    from market_analysis import index_microstructure

                    cached_regime: Optional[str] = getattr(
                        index_microstructure, "_market_regime_cache_value", None
                    )
                    if is_broad_market_positive(cached_regime) and self._latest_evals:
                        prioritized_pairs = _sort_watchlist_by_priority(
                            [
                                (
                                    ticker,
                                    self._latest_evals[ticker.upper()][1]
                                    if ticker.upper() in self._latest_evals
                                    else None,
                                )
                                for ticker, _ in watchlist
                            ],
                            cached_regime,
                        )
                        ordered_tickers = [t for t, _ in prioritized_pairs]
                    else:
                        ordered_tickers = [t for t, _ in watchlist]

                    evaluated: list[tuple[str, Optional[WatchlistEvaluation]]] = []
                    for ticker in ordered_tickers:
                        sym_key = ticker.upper()
                        if sym_key in cycle_evals:
                            evaluated.append((ticker, cycle_evals[sym_key]))
                            continue
                        try:
                            watchlist_eval = await self.evaluate_watchlist_symbol(
                                ticker
                            )
                            cycle_evals[sym_key] = watchlist_eval
                            if watchlist_eval is not None:
                                self._latest_evals[sym_key] = (
                                    datetime.now(ny_tz),
                                    watchlist_eval,
                                )
                            evaluated.append((ticker, watchlist_eval))
                        except Exception as ticker_err:
                            cycle_evals[sym_key] = None
                            evaluated.append((ticker, None))
                            logger.error(
                                f"❌ IntradayScanPipeline 處理標的 {ticker} 時發生錯誤: {ticker_err}",
                                exc_info=True,
                            )

                    if any(_is_evaluation_skew_exempt(ev) for _, ev in evaluated):
                        cycle_regime: Optional[str] = cached_regime
                        try:
                            cycle_regime = (
                                await index_microstructure.get_market_regime()
                            )
                        except Exception:
                            pass
                        evaluated = _sort_watchlist_by_priority(evaluated, cycle_regime)

                    for ticker, watchlist_eval in evaluated:
                        try:
                            if (
                                watchlist_eval is not None
                                and watchlist_eval.tactical.alert_level != "green"
                                and ticker.upper() not in uoa_refreshed
                            ):
                                uoa_refreshed.add(ticker.upper())
                                await self._refresh_uoa_cache(ticker)
                            await self._dispatch_wall_break_alerts(
                                uid, ticker, watchlist_eval
                            )

                        except Exception as ticker_err:
                            logger.error(
                                f"❌ IntradayScanPipeline 處理標的 {ticker} 時發生錯誤: {ticker_err}",
                                exc_info=True,
                            )

                # 前向蒐集紀錄於整個週期結束後一次批次寫入。
                from market_analysis import evaluation_recorder

                await evaluation_recorder.flush_evaluations()
                from services.notification_dispatch_recorder import (
                    flush_dispatch_records,
                )

                await flush_dispatch_records()

                # 4. 睡眠至下一個 :10/:40 時間點（睡眠期間快速偵測可用快取）
                self._deep_cycle_running = False
                await asyncio.sleep(
                    _seconds_until_next_slot(
                        datetime.now(ny_tz), last_scan_start=self._last_scan_started
                    )
                )

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"❌ IntradayScanPipeline 發生錯誤: {e}", exc_info=True)
                await asyncio.sleep(60)
            finally:
                self._deep_cycle_running = False
