"""盤中量化掃描與對沖背景處理管道（IntradayScanPipeline）。"""

import asyncio
import logging
import math
import re
from datetime import datetime, timedelta
from typing import Any, Dict, Optional, Sequence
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
from services import mdd_guard_service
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
    每 30 分鐘執行一次，刷新 UOA 快取，並派發進場顧問與 GEX 牆突破通知。
    """

    def __init__(self, bot: Any):
        self.bot = bot
        self.is_running = False
        self._task: Optional[asyncio.Task] = None
        # 上一輪掃描開始時間，供 _seconds_until_next_slot 計算最小間隔。
        self._last_scan_started: Optional[datetime] = None
        # 進場顧問 radar 補抓的併發上限 (比照 portfolio_monitor.py 的 Semaphore(3))。
        self._radar_fetch_sem = asyncio.Semaphore(3)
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

    async def _resolve_candidate_radar(self, symbol: str) -> Optional[Dict[str, Any]]:
        """取得進場確認所需的 radar dict（quote / gex_profile_data / uoa / psq_result）。

        沿用 cogs/trading/portfolio_monitor.py 的既有取得模式：先看共享快取
        (`bot._latest_radar_data_cache`，300 秒保鮮窗)，命中就零額外網路；
        未命中才經 UnifiedTerminalCog 補抓，且必須走 `self._radar_fetch_sem`。

        ⚠️ 共享快取原本由 15 分鐘自選雷達寫入，該雷達推播已移除，
        目前沒有寫入端——fallback 補抓是常態而非例外，Semaphore 不可省。讀取端
        保留，日後若有其他迴圈寫入快取可直接受益。
        取不到 (cog 缺失／抓取失敗) 一律回 None，呼叫端視為本輪略過 (fail-safe)。
        """
        import time

        from market_analysis.intraday_pipeline.entry_advisor import (
            _RADAR_FRESH_WINDOW_SECONDS,
        )

        sym = symbol.upper()
        shared_cache = getattr(self.bot, "_latest_radar_data_cache", {}) or {}
        shared_time = float(getattr(self.bot, "_latest_radar_cache_time", 0.0) or 0.0)
        if (time.time() - shared_time) < _RADAR_FRESH_WINDOW_SECONDS:
            cached = shared_cache.get(sym)
            if isinstance(cached, dict):
                return cached

        terminal_cog = self.bot.get_cog("UnifiedTerminalCog")
        if terminal_cog is None:
            return None
        async with self._radar_fetch_sem:
            try:
                data = await terminal_cog._fetch_sym_radar_data_slow(sym)
            except Exception as e:
                logger.warning(f"[{sym}] 進場顧問 radar 補抓失敗: {e}")
                return None
        return data if isinstance(data, dict) else None

    async def _dispatch_entry_advisor_alert(
        self,
        user_id: int,
        ticker: str,
        watchlist_eval: Optional[WatchlistEvaluation],
        ctx: Any,
        now_ny: datetime,
    ) -> None:
        """自選標的進場顧問：依使用者交易策略做進場確認，成立時獨立推播一則進場
        DM（含價位建議）。`LEFT_SIDE`／`SHORT_SIDE`（含 `DYNAMIC` 分到
        Regime I／V 者）走各自的六重鐵律；其餘（`RIGHT_SIDE`、其他策略值，以及
        `DYNAMIC` 中非左側、非做空的 Regime）走多頭建倉的多時間框架擠壓。

        與 30 分鐘深度掃描的其他步驟**完全獨立**：不新增 `scenario`、不覆寫 `tactical`、
        不受其他訊號約束，只受 `/notif_settings` 的
        `advisory_entry_signal` 控制。策略分派與 `/x` 進場鐵律頁籤一致
        (見 entry_advisor.py)。

        閘門依序（便宜的先擋；**任何一道擋下都不燒去重旗標**）：
          1. 評估非 green（SHIELD／Backwardation／premium-harvest）→ 不進場。
             左側收租與右側追價矛盾，防禦訊號也不該被進場訊號蓋過。
          2. 通知頻道。
          3. radar → 進場確認（乾跑期間照常記錄前向蒐集）。
          4. 三個乾跑旗標，依序檢查：`WATCHLIST_ADVISOR_DRY_RUN`（總閘門，全部路徑）
             先擋；未擋時擠壓路徑再看 `SQUEEZE_ENTRY_DRY_RUN`、做空路徑再看
             `SHORT_ENTRY_DRY_RUN`（左側路徑只受總閘門控制）。本路徑不經
             portfolio_monitor 的派發迴圈，該處的乾跑閘門對此完全失效，必須在此
             自行檢查。乾跑**不寫**去重旗標。
          5. 每人每標的每訊號每日去重：擠壓路徑以等級入鍵（`SQZ_T{n}`，同日 T1
             升級為 T3 是新的、更強的訊號），其餘路徑以 Regime（無則策略）入鍵。

        任何一步失敗都只記錄警告，不影響同一輪其他標的的處理。
        """
        try:
            if watchlist_eval is None:
                return
            if watchlist_eval.tactical.alert_level != "green":
                sddm_route = str(
                    getattr(watchlist_eval.tactical, "sddm_route", "") or ""
                )
                is_only_skew_red = (
                    "機構避險背離" in sddm_route or "結構性情緒背離" in sddm_route
                )
                if not (
                    is_only_skew_red and _is_evaluation_skew_exempt(watchlist_eval)
                ):
                    return

            import config
            import database
            from market_analysis import evaluation_recorder
            from market_analysis.dynamic_rollover.models import TradingStrategyMode
            from market_analysis.intraday_pipeline.entry_advisor import (
                evaluate_entry_advice,
            )

            if not await asyncio.to_thread(
                database.is_notification_enabled, user_id, "advisory_entry_signal"
            ):
                return
            if await mdd_guard_service.is_red_lockout_active(user_id):
                return

            strategy = (
                str(getattr(ctx, "trading_strategy", "") or "")
                or TradingStrategyMode.RIGHT_SIDE.value
            )

            radar = await self._resolve_candidate_radar(ticker)
            if not radar:
                # 擠壓規則只需要 K 線；左側／做空鐵律才依賴雷達的 GEX 資料。
                if strategy in (
                    TradingStrategyMode.LEFT_SIDE.value,
                    TradingStrategyMode.SHORT_SIDE.value,
                ):
                    return
                radar = {}
            quote = radar.get("quote")
            spot = 0.0
            if isinstance(quote, dict):
                try:
                    spot = float(quote.get("c", 0.0) or 0.0)
                except (TypeError, ValueError):
                    spot = 0.0
            if spot <= 0:
                spot = float(watchlist_eval.metrics.current_price)

            # 前向蒐集：乾跑期間也照常記錄，那正是觀察期的資料來源。獨立的 source
            # 才不會與 PORTFOLIO_MONITOR / SYMBOL_VIEW 的同 bar 紀錄互相覆蓋。
            token = evaluation_recorder.set_evaluation_source("WATCHLIST_ADVISOR")
            try:
                advice = await evaluate_entry_advice(
                    strategy,
                    ticker,
                    radar,
                    spot,
                    phase1_price=float(watchlist_eval.metrics.buy_price_phase1),
                )
            finally:
                evaluation_recorder.reset_evaluation_source(token)

            if not advice.passed:
                return

            is_squeeze = advice.tier is not None
            dry_run_tag: Optional[str] = None
            if config.WATCHLIST_ADVISOR_DRY_RUN:
                dry_run_tag = "WatchlistAdvisor"
            elif is_squeeze and config.SQUEEZE_ENTRY_DRY_RUN:
                dry_run_tag = "SqueezeEntry"
            elif advice.direction == "SHORT" and config.SHORT_ENTRY_DRY_RUN:
                dry_run_tag = "ShortEntry"
            if dry_run_tag is not None:
                logger.info(
                    f"[{dry_run_tag}][DryRun] 略過進場顧問推播 (僅記錄前向紀錄，"
                    f"不燒去重旗標): user={user_id} symbol={ticker.upper()} "
                    f"strategy={advice.strategy} regime={advice.regime}"
                )
                return

            # 擠壓路徑以等級入鍵：同日 T1 升級為 T3 是新的、更強的訊號。
            signal_key = (
                f"SQZ_T{advice.tier}"
                if is_squeeze
                else (advice.regime or advice.strategy)
            )
            cache_key = (
                f"advisory_entry_{user_id}_{ticker.upper()}_"
                f"{signal_key}_{now_ny.strftime('%Y%m%d')}"
            )
            if await asyncio.to_thread(database.get_kv_cache, cache_key):
                return

            from cogs.embed_builders.portfolio_embeds import create_entry_rules_embed
            from cogs.embed_builders.squeeze_entry_embeds import (
                create_squeeze_entry_embed,
            )

            if advice.squeeze is not None:
                embed = create_squeeze_entry_embed(
                    ticker.upper(),
                    advice.squeeze,
                    passed=advice.passed,
                    reason=advice.reason,
                    entry_price=advice.entry_price,
                    stop_loss=advice.stop_loss,
                    trading_strategy=advice.strategy,
                    dynamic_regime=advice.regime,
                )
            else:
                embed = create_entry_rules_embed(
                    ticker.upper(),
                    advice.passed,
                    advice.reason.split(" | ") if advice.reason else [],
                    trading_strategy=advice.strategy,
                    dynamic_regime=advice.regime,
                    dynamic_regime_reason=advice.regime_reason,
                    structure_directive=advice.structure_directive,
                    entry_price=advice.entry_price,
                    stop_loss=advice.stop_loss,
                    target=advice.target,
                    rr_ratio=advice.rr_ratio,
                )
            from services.notification_dispatcher import notify
            from services.notification_dispatch_recorder import DispatchRecord

            await notify(
                self.bot,
                user_id,
                "advisory_entry_signal",
                embed=embed,
                dedup_key=cache_key,
                record=DispatchRecord(
                    symbol=ticker.upper(),
                    signal_kind="ENTRY",
                    scenario=str(advice.regime or advice.strategy or ""),
                    action="ENTRY_ADVICE",
                    direction="SHORT" if advice.direction == "SHORT" else "LONG",
                    price=advice.entry_price,
                ),
            )
        except Exception as e:
            logger.warning(f"[{ticker}] 進場顧問派發失敗 (uid={user_id}): {e}")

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
        """GEX 牆突破／跌破推播（通道 alpha_wall_break）。

        與進場顧問完全獨立。資料蒐集（錨點、事件、T+1 結算）一律執行，
        即使推播開關關閉——事件表是前向蒐集紀錄。只推真突破：盤中 CANDIDATE 與
        T+1 CONFIRMED；FAKE／UNDETERMINED 只記錄不推播。任何失敗只記錄警告。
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
            if not outcome.intraday and not outcome.t1 and not outcome.t1_upgrades:
                return

            from cogs.embed_builders.wall_break_embeds import (
                create_wall_break_embed,
                create_wall_break_t1_embed,
            )
            from services.notification_dispatch_recorder import DispatchRecord
            from services.notification_dispatcher import notify

            for result in outcome.intraday:
                if result.verdict != "CANDIDATE":
                    continue
                try:
                    trig = result.trigger
                    await notify(
                        self.bot,
                        user_id,
                        "alpha_wall_break",
                        embed=create_wall_break_embed(sym, result),
                        dedup_key=(
                            f"wall_break_{user_id}_{sym}_{trig.direction}_"
                            f"{trig.trigger}_{trig.bar_time.strftime('%Y%m%d')}"
                        ),
                        record=DispatchRecord(
                            symbol=sym,
                            signal_kind="INFO",
                            scenario=result.label,
                            action=f"WALL_BREAK_{trig.trigger}",
                            direction=(
                                "LONG" if trig.direction == "BREAKOUT" else "SHORT"
                            ),
                            price=trig.close,
                        ),
                    )
                except Exception as e:
                    logger.warning(f"[{sym}] 牆突破盤中推播失敗 (uid={user_id}): {e}")

            for row, ev, t1 in outcome.t1:
                if t1.verdict != "CONFIRMED":
                    continue
                try:
                    if ev.direction == "BREAKOUT":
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
                        continue
                    event_date = str(row["trade_date"])
                    await notify(
                        self.bot,
                        user_id,
                        "alpha_wall_break",
                        embed=create_wall_break_t1_embed(sym, event_date, ev, t1),
                        dedup_key=(
                            f"wall_break_t1_{user_id}_{sym}_{ev.direction}_"
                            f"{event_date.replace('-', '')}"
                        ),
                        record=DispatchRecord(
                            sym,
                            "INFO",
                            scenario=f"{t1.label}_T1",
                            action="WALL_BREAK_T1_CLOSE_BEYOND",
                            direction="LONG" if ev.direction == "BREAKOUT" else "SHORT",
                            price=(
                                watchlist_eval.metrics.current_price
                                if watchlist_eval is not None
                                else None
                            ),
                        ),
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
        from database.push_engine_state import MODE_LIVE, get_daily_state
        from database.wall_break import (
            claim_t1_send,
            count_t1_p1_sent,
            has_t1_sent,
            release_t1_send,
        )
        from services.notification_dispatch_recorder import DispatchRecord
        from services.notification_dispatcher import is_channel_enabled, notify
        from services.wall_break_entry_service import (
            build_t1_user_card,
            build_t1_user_card_with_account,
        )

        if not await is_channel_enabled(user_id, "alpha_wall_break"):
            return
        if await mdd_guard_service.is_red_lockout_active(user_id):
            logger.info(f"[{sym}] MDD 紅燈鎖定，T+1 卡片不推播 (uid={user_id})")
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

        has_long_stopout_today: Optional[bool]
        if stopout_check_failed:
            has_long_stopout_today = None
        else:
            try:
                daily_state = await asyncio.to_thread(
                    get_daily_state, user_id, MODE_LIVE, today
                )
                has_long_stopout_today = daily_state.has_long_stopout_today
            except Exception as e:
                logger.warning(f"[{sym}] 同日停損鎖狀態讀取失敗 (uid={user_id}): {e}")
                has_long_stopout_today = None

        card, account = await build_t1_user_card_with_account(
            self.bot,
            user_id,
            sym,
            row,
            metrics,
            decision,
            now_et,
            p1_sent_today,
            has_long_stopout_today=has_long_stopout_today,
        )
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
            card = await build_t1_user_card(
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
            )
            if card.tier == "P1":
                return
            claimed_tier = "FUND"
            claim = await claim_t1_send(
                event_id, user_id, claimed_tier, today, T1_DAILY_P1_CAP
            )
        if claim != "CLAIMED":
            return

        ymd = str(row["trade_date"]).replace("-", "")
        if card.tier == "P1":
            dedup_key = f"wall_break_t1p1_{user_id}_{sym}_{ymd}"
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
                f"wall_break_t1fund_{user_id}_{sym}_{ymd}"
                if claimed_tier == "FUND"
                else f"wall_break_t1_{user_id}_{sym}_BREAKOUT_{ymd}"
            )
            record = DispatchRecord(
                sym,
                "INFO",
                scenario="TRUE_BREAKOUT_T1_P2",
                action="WALL_BREAK_T1_P2",
                direction="LONG",
                price=decision.spot,
            )
        try:
            sent = await notify(
                self.bot,
                user_id,
                "alpha_wall_break",
                embed=create_wall_break_t1_entry_embed(card),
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
            users_by_symbol: Dict[str, list] = {}
            for uid, symbol, _meta in rows:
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

                # 2. 獲取所有使用者資訊，執行量化分析
                import database

                user_ids = await asyncio.to_thread(database.get_all_user_ids)
                # UOA 快取每輪每標的只刷新一次（跨使用者共用）。
                uoa_refreshed: set[str] = set()

                for uid in user_ids:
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
                        try:
                            watchlist_eval = await self.evaluate_watchlist_symbol(
                                ticker
                            )
                            if watchlist_eval is not None:
                                self._latest_evals[ticker.upper()] = (
                                    datetime.now(ny_tz),
                                    watchlist_eval,
                                )
                            evaluated.append((ticker, watchlist_eval))
                        except Exception as ticker_err:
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
                            # 進場顧問每檔標的每輪一律評估一次。
                            await self._dispatch_entry_advisor_alert(
                                uid, ticker, watchlist_eval, ctx, now_ny
                            )
                            await self._dispatch_wall_break_alerts(
                                uid, ticker, watchlist_eval
                            )

                        except Exception as ticker_err:
                            logger.error(
                                f"❌ IntradayScanPipeline 處理標的 {ticker} 時發生錯誤: {ticker_err}",
                                exc_info=True,
                            )

                # 進場顧問的前向蒐集紀錄於整個週期結束後一次批次寫入。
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
