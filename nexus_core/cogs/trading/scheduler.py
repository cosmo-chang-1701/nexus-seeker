"""
cogs/trading/scheduler.py

[Controller] 主排程 Cog：盤中 15 分鐘巡邏（總經快取、VIX 黑天鵝警報、edge
自選同步）、kv_cache 清理與 Regime 結果標註，以及 30 分鐘
進場顧問管道 (IntradayScanPipeline) 的生命週期。
"""

from typing import Any
import asyncio
import logging
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from discord.ext import tasks, commands

import database
import market_time

from services.intraday_scanner_gate import (
    filter_edge_sync_users,
    filter_scanner_users,
    should_skip_scanner_cycle,
)
from services.notification_dispatcher import is_channel_enabled

ny_tz = ZoneInfo("America/New_York")
logger = logging.getLogger(__name__)

# 即時 VIX 報價異常時，回退採用 SQLite `macro_vix` 的最大年齡：15 分鐘巡邏每輪
# 「僅在取得即時報價時」才寫入，40 分鐘 = 兩個 15 分鐘週期＋餘裕（避免網路延遲
# 使邊界剛好落在 30 分鐘）；VIX 盤中波動快，更舊的值會誤導尾部風險判斷，
# 逾期則不採用、維持 is_vix_valid=False。回退值不會被存回刷新時間戳。
_VIX_FALLBACK_MAX_AGE_SECONDS = 40 * 60

scanner_times = [
    time(hour=h, minute=m, tzinfo=ny_tz) for h in range(24) for m in (0, 15, 30, 45)
]


async def _sync_edge_watchlist() -> None:
    """Best-effort 同步全體去重後的自選標的清單給 nexus_edge_scraper。

    讓 edge 的背景排程知道該輪詢哪些標的的 GEX / Option Chain。實際持倉標的
    （現貨 HOLDING + 期權 TRADE，可能包含未列在一般自選清單中的標的）額外標記為
    priority，讓 edge 每輪都優先抓取，不受批次輪替影響。

    原本掛在已移除的 15 分鐘自選雷達（cogs/trading/heartbeat.py）開頭，行為不變：
    未設定 edge URL (TUNNEL_URL) 時不做任何事；edge 部署不穩定，失敗只記錄
    warning，不影響本輪其他步驟。
    """
    import config

    if not getattr(config, "TUNNEL_URL", ""):
        return
    try:
        from services import edge_cache_client

        all_watchlists = await asyncio.to_thread(database.get_all_watchlist)
        all_portfolio_rows = await asyncio.to_thread(database.get_all_portfolio)
        candidate_uids: list[int] = [
            int(row[0]) for row in all_watchlists if row and row[0] is not None
        ] + [int(row[0]) for row in all_portfolio_rows if row and row[0] is not None]
        if not candidate_uids:
            return

        enabled_edge_uids = await filter_edge_sync_users(candidate_uids)
        if not enabled_edge_uids:
            return

        all_symbols = sorted(
            {
                row[1]
                for row in all_watchlists
                if row
                and row[0] is not None
                and int(row[0]) in enabled_edge_uids
                and row[1]
            }
        )
        priority_symbols = sorted(
            {
                row[2].upper()
                for row in all_portfolio_rows
                if row
                and row[0] is not None
                and int(row[0]) in enabled_edge_uids
                and row[2]
            }
        )
        if not all_symbols and not priority_symbols:
            return

        await edge_cache_client.sync_watchlist_symbols(all_symbols, priority_symbols)
    except Exception as sync_err:
        logger.warning(
            f"同步 watchlist 標的清單至 edge 失敗（不影響盤中巡邏繼續執行): {sync_err}"
        )


class SchedulerCog(commands.Cog):
    """
    [Controller] 主排程任務調度器。
    負責「何時執行」，將實際業務邏輯委派給各子 Cog。
    """

    def __init__(self, bot: Any) -> None:
        self.bot = bot

        # 盤中 30 分鐘深度掃描管線（自選標的心跳、進場顧問）
        from market_analysis.intraday_pipeline import IntradayScanPipeline

        self.intraday_pipeline = IntradayScanPipeline(bot)
        # leader 判定**不能**放在這裡：cog 是在 setup_hook 載入的，而
        # `_is_leader_instance` 要到 on_ready 才選舉出來（bot.py 建構時固定為
        # False），在此檢查等於永遠不啟動。改為與本 Cog 其餘 tasks.loop 相同，
        # 在 _run_loop 的每一輪迴圈內檢查。
        self.intraday_pipeline.start()

        self.dynamic_market_scanner.start()
        self.kv_cache_dedup_purge.start()
        self.regime_outcome_labeler.start()

        logger.info("SchedulerCog loaded. Background tasks started.")

    async def cog_unload(self) -> None:
        self.dynamic_market_scanner.cancel()
        self.kv_cache_dedup_purge.cancel()
        self.regime_outcome_labeler.cancel()
        self.intraday_pipeline.stop()
        logger.info("SchedulerCog unloaded. Background tasks cancelled.")

    # ==========================================
    # 🧹 kv_cache 每日去重旗標清理 (03:00 ET，離峰時段)
    # ==========================================
    @tasks.loop(time=time(hour=3, minute=0, tzinfo=ny_tz))
    async def kv_cache_dedup_purge(self) -> None:
        """清除 kv_cache 中已用完即棄的一次性每日去重旗標（如告警防重複發送
        標記），避免此表隨時間無界成長。僅限白名單前綴，不影響其他任何具持久
        意義的快取（詳見 database/cache.py 的 _KV_CACHE_DEDUP_KEY_PREFIXES）。
        """
        if not getattr(self.bot, "_is_leader_instance", True):
            return

        from database.cache import purge_stale_kv_cache_dedup_keys

        try:
            purged_rows = await purge_stale_kv_cache_dedup_keys()
            logger.info(f"🧹 [kv_cache 清理] 已清除 {purged_rows} 筆過期去重旗標。")
        except Exception as e:
            logger.error(f"kv_cache 每日去重旗標清理失敗: {e}")

        # Finnhub 公司 Profile／ETF 旗標的持久化列：標的移出清單後不再被讀寫，
        # 但 updated_at 只在寫入時更新，故以 30 天未更新視為殘留並清除。
        try:
            from database.cache import purge_stale_kv_cache_by_prefix

            stale_rows = await purge_stale_kv_cache_by_prefix(
                ("company_profile_", "etf_flag_"), older_than_days=30
            )
            logger.info(
                f"🧹 [kv_cache 清理] 已清除 {stale_rows} 筆逾 30 天的 Profile／ETF 旗標。"
            )
        except Exception as e:
            logger.error(f"kv_cache Profile／ETF 旗標清理失敗: {e}")

        # 過期合約歸檔：這是一個全表掃描的寫入交易，原本掛在
        # database.portfolio.get_user_portfolio() / get_all_portfolio() 的開頭，
        # 等於每次讀取持倉都取得一次寫入鎖（15 分鐘心跳每輪都會踩到）。
        # 一天跑一次已綽綽有餘，故併入這個離峰任務。
        try:
            from database.portfolio import archive_expired_portfolio_records

            await asyncio.to_thread(archive_expired_portfolio_records)
        except Exception as e:
            logger.error(f"過期合約歸檔失敗: {e}")

        # UOA 歷史保留期清理：本表目前沒有正式環境的讀取端，保留供日後回看；
        # 保留 10 個交易日，再久對 1GB VPS 只有成本沒有價值。
        try:
            from database.uoa_history import purge_stale_uoa_history

            purged_uoa = await purge_stale_uoa_history()
            logger.info(f"🧹 [UOA 歷史清理] 已清除 {purged_uoa} 筆過期紀錄。")
        except Exception as e:
            logger.error(f"uoa_history 保留期清理失敗: {e}")

        # GEX 牆突破紀錄保留期清理：錨點保留 14 天、事件（前向校準樣本）保留 180 天。
        try:
            from database.wall_break import purge_stale_wall_break

            purged_wb = await purge_stale_wall_break()
            logger.info(f"🧹 [GEX 牆突破紀錄清理] 已清除 {purged_wb} 筆過期紀錄。")
        except Exception as e:
            logger.error(f"wall_break 保留期清理失敗: {e}")

        # T+1 結算只在標的被深掃時執行；已離開自選或 GEX 長期過期的事件在此標為 EXPIRED。
        try:
            from database.wall_break import expire_stale_pending_t1_events

            cutoff = (datetime.now(ny_tz).date() - timedelta(days=7)).isoformat()
            expired_wb = await expire_stale_pending_t1_events(cutoff)
            logger.info(f"🧹 [GEX 牆突破逾期結算] 已標記 {expired_wb} 筆為 EXPIRED。")
        except Exception as e:
            logger.error(f"wall_break 逾期未結算標記失敗: {e}")

        # 推播引擎決策日誌一律寫入，保留 90 天。
        try:
            from database.push_engine_state import purge_stale_dry_run_log

            purged_log = await purge_stale_dry_run_log()
            logger.info(f"🧹 [推播引擎日誌清理] 已清除 {purged_log} 筆過期紀錄。")
        except Exception as e:
            logger.error(f"push_engine_dry_run_log 保留期清理失敗: {type(e).__name__}")

        # 情緒指標保留期清理：高頻日誌保留 60 個交易日，日級規範母體保留約一年
        # (見 market_analysis/sentiment/canonical_history.py)。
        try:
            from market_analysis.sentiment.canonical_history import (
                purge_stale_canonical_history,
            )
            from market_analysis.sentiment.history_storage import (
                purge_stale_sentiment_history,
            )

            purged_hf = await purge_stale_sentiment_history()
            purged_daily = await purge_stale_canonical_history()
            logger.info(
                f"🧹 [情緒歷史清理] sentiment_history 清除 {purged_hf} 筆、"
                f"sentiment_daily_canonical 清除 {purged_daily} 筆。"
            )
        except Exception as e:
            logger.error(f"情緒歷史保留期清理失敗: {e}")

        # WAL checkpoint + 查詢計畫統計更新：WAL 檔會因長時間重疊的讀取連線而
        # 無法自動回收，kv_cache 又每 15 分鐘大量改寫，統計資訊需定期更新。
        try:
            from database.connection import run_maintenance

            notes = await asyncio.to_thread(run_maintenance)
            logger.info(f"🧹 [資料庫維護] {notes}")
        except Exception as e:
            logger.error(f"資料庫維護作業失敗: {e}")

    @kv_cache_dedup_purge.before_loop
    async def before_kv_cache_dedup_purge(self) -> None:
        await self.bot.wait_until_ready()

    # ==========================================
    # 🏷️ Regime 評估紀錄事後走勢標註 (03:30 ET，離峰時段)
    # ==========================================
    @tasks.loop(time=time(hour=3, minute=30, tzinfo=ny_tz))
    async def regime_outcome_labeler(self) -> None:
        """為前向蒐集的 Regime 分類、進場判定與出場分層訊號紀錄回填事後走勢，作為
        GEX 相關門檻的校準資料 (services/regime_outcome_labeler.py)。與 03:00 維護
        任務分開：本任務含逐標的網路抓取，不應拖延 WAL checkpoint。"""
        if not getattr(self.bot, "_is_leader_instance", True):
            return

        import config
        from services.llm_service import is_memory_safe

        if not is_memory_safe():
            logger.warning("🏷️ [評估結果標註] 記憶體水位過高，跳過本輪。")
            return

        if getattr(config, "ENABLE_REGIME_EVALUATION_LOG", True):
            try:
                from services.regime_outcome_labeler import run_outcome_labeling

                summary = await run_outcome_labeling()
                logger.info(f"🏷️ [評估結果標註] {summary}")
            except Exception as e:
                logger.error(f"Regime 評估紀錄結果標註失敗: {e}")

        # 通知送達紀錄的「照做 vs 持有」反事實標註（與上方獨立：任一失敗不影響另一個）
        if not getattr(config, "ENABLE_NOTIFICATION_DISPATCH_LOG", True):
            return
        try:
            from services.regime_outcome_labeler import run_dispatch_outcome_labeling

            dispatch_summary = await run_dispatch_outcome_labeling()
            logger.info(f"🏷️ [通知成效標註] {dispatch_summary}")
        except Exception as e:
            logger.error(f"通知送達紀錄結果標註失敗: {e}")

    @regime_outcome_labeler.before_loop
    async def before_regime_outcome_labeler(self) -> None:
        await self.bot.wait_until_ready()

    # ==========================================
    # 🕒 盤中動態巡邏 (每 15 分鐘心跳)
    # ==========================================
    @tasks.loop(time=scanner_times)
    async def dynamic_market_scanner(self) -> None:
        """美股 23/5 動態巡邏：每 15 分鐘心跳更新大盤總經快取與 VIX 尾部風險預警；
        僅於常規交易時段 (RTH) 執行 SPY GEX、edge 自選同步，以及 DDP 與高 IV 事件風險警告掃描。"""
        if not getattr(self.bot, "_is_leader_instance", True):
            return
        is_rth = bool(market_time.is_market_open())
        is_extended_23x5 = (not is_rth) and market_time.is_equity_23x5_open()
        if not is_rth and not is_extended_23x5:
            return

        session_label = "盤中" if is_rth else "23/5 延長時段"

        from services.llm_service import is_memory_safe

        if not is_memory_safe():
            logger.warning(
                f"🕒 [{session_label}掃描] 記憶體水位過高 (RAM+Swap > 85%)，跳過本輪掃描。"
            )
            return

        skip_macro_ddp = await should_skip_scanner_cycle("market_macro_ddp")
        if skip_macro_ddp:
            logger.info(
                f"🕒 [{session_label}掃描] 所有使用者皆已關閉 market_macro_ddp，略過大盤總經與 DDP 掃描。"
            )
            # 常規盤仍執行 Edge 自選同步，避免依賴 Edge 的其餘 3 個盤中掃描器斷訊
            if is_rth:
                await _sync_edge_watchlist()
            return

        logger.info(
            f"🕒 [{session_label}掃描] 美股{session_label}內，更新大盤總經快取..."
        )

        # 1. 抓取 SPX, VIX, US10Y, WTI 數據並存入 SQLite（RTH 才額外抓取 SPY GEX）
        try:
            from services.market_data_service import get_vix_term_structure, get_quote

            macro_tasks: list[Any] = [
                get_quote("^SPX"),
                get_quote("^VIX"),
                get_quote("^TNX"),
                get_quote("CL=F"),
                get_vix_term_structure(),
            ]
            if is_rth:
                from market_analysis.index_microstructure import (
                    fetch_core_macro_metrics,
                )

                macro_tasks.append(fetch_core_macro_metrics())

            macro_results = await asyncio.gather(*macro_tasks, return_exceptions=True)
            spx_q, vix_q, tnx_q, wti_q, vts_q = macro_results[:5]

            spx_val = spx_q.get("c", 0.0) if isinstance(spx_q, dict) else 0.0
            vix_val = vix_q.get("c", 0.0) if isinstance(vix_q, dict) else 0.0
            tnx_val = tnx_q.get("c", 0.0) if isinstance(tnx_q, dict) else 0.0
            wti_val = wti_q.get("c", 0.0) if isinstance(wti_q, dict) else 0.0
            vts_val = vts_q.get("vts_ratio", 0.0) if isinstance(vts_q, dict) else 0.0

            # 🛡️ 數據合理性檢驗 (Sanity Check) 與快取回退
            is_vix_valid = 5.0 <= vix_val <= 150.0
            # 只有即時報價才會寫回 macro_vix；回退值若被存回會刷新自己的 updated_at，
            # 使年齡上限永遠不會到期。
            vix_is_live = is_vix_valid
            if not is_vix_valid:
                cached_vix = await asyncio.to_thread(
                    database.get_kv_cache_fresh,
                    "macro_vix",
                    _VIX_FALLBACK_MAX_AGE_SECONDS,
                )
                if cached_vix:
                    try:
                        cached_vix_val = float(cached_vix)
                        if 5.0 <= cached_vix_val <= 150.0:
                            vix_val = cached_vix_val
                            is_vix_valid = True
                            logger.info(
                                f"🕒 [VIX 快取回退] 即時報價異常，使用 SQLite 歷史快取 VIX: {vix_val}"
                            )
                    except (ValueError, TypeError):
                        pass

            is_vts_valid = (
                isinstance(vts_q, dict)
                and vts_q.get("is_valid", False)
                and (0.5 <= vts_val <= 3.0)
                and (vts_q.get("vts_state") != "UNKNOWN")
            )

            is_spx_valid = 3000.0 <= spx_val <= 15000.0
            if is_spx_valid:
                await database.save_kv_cache("macro_spx", spx_val)
            else:
                cached_spx = await asyncio.to_thread(database.get_kv_cache, "macro_spx")
                if cached_spx:
                    try:
                        cached_spx_val = float(cached_spx)
                        if (
                            3000.0 <= cached_spx_val <= 15000.0
                            and cached_spx_val != 5150.0
                        ):
                            spx_val = cached_spx_val
                            is_spx_valid = True
                            logger.info(
                                f"🕒 [SPX 快取回退] 即時報價異常，使用 SQLite 歷史快取 SPX: {spx_val}"
                            )
                    except (ValueError, TypeError):
                        pass
                if not is_spx_valid:
                    logger.warning(
                        f"🕒 [SPX 數據異常] 報價 {spx_val} 超出合理範圍 [3000.0, 15000.0]，跳過更新 macro_spx 快取"
                    )
            if vix_is_live:
                await database.save_kv_cache("macro_vix", vix_val)
            if tnx_val > 0.0:
                await database.save_kv_cache("macro_us10y", tnx_val)
            if wti_val > 0.0:
                await database.save_kv_cache("macro_wti", wti_val)
            if is_vts_valid:
                await database.save_kv_cache("macro_vts_ratio", vts_val)

            logger.info(
                f"🕒 [{session_label}總經快取更新完成] SPX: {spx_val} (Valid: {is_spx_valid}), VIX: {vix_val} (Valid: {is_vix_valid}), "
                f"US10Y: {tnx_val}, WTI: {wti_val}, VTS: {vts_val} (Valid: {is_vts_valid})"
            )

            # 🚨 偵測 VIX 期限結構倒掛與黑天鵝預警 (嚴格數據把關 + 雙重條件門檻)
            # 條件 A: VIX 實質飆升 >= 30.0 (且 VIX 數據有效)
            # 條件 B: VTS 有效且嚴重倒掛 (VTS >= 1.10) 且短期恐慌已顯著升溫 (VIX >= 20.0)
            is_vix_panic = is_vix_valid and vix_val >= 30.0
            is_vts_inversion_panic = (
                is_vix_valid and is_vts_valid and vts_val >= 1.10 and vix_val >= 20.0
            )

            if is_vix_panic or is_vts_inversion_panic:
                from cogs.embed_builders.alert_embeds import create_vix_tail_risk_embed

                trigger_reason = (
                    f"VIX 飆升至 {vix_val:.1f} (突破 30.0 極端恐慌線)"
                    if is_vix_panic
                    else f"VIX 期限結構嚴重倒掛 (VTS: {vts_val:.2f} >= 1.10) 且 VIX: {vix_val:.1f}"
                )

                today_str = market_time.get_23x5_session_date().strftime("%Y%m%d")
                uids = await asyncio.to_thread(database.get_all_user_ids)
                enabled_uids = await filter_scanner_users(uids, "market_macro_ddp")
                for uid in enabled_uids:
                    if not await is_channel_enabled(uid, "defense_macro_tail_risk"):
                        continue

                    ctx = await asyncio.to_thread(database.get_full_user_context, uid)
                    if getattr(ctx, "load_failed", False) is True:
                        logger.error(
                            f"[Scheduler] 使用者 {uid} 帳戶資料讀取失敗，略過 VIX 黑天鵝預警"
                        )
                        continue

                    cooldown_key = f"macro_tail_risk_alert_{uid}_{today_str}"
                    if database.get_kv_cache(cooldown_key):
                        continue

                    embed = create_vix_tail_risk_embed(
                        vts_ratio=vts_val if is_vts_valid else 0.0,
                        vix=vix_val,
                        trigger_reason=trigger_reason,
                    )
                    from services.notification_dispatcher import notify

                    queued = await notify(
                        self.bot,
                        uid,
                        "defense_macro_tail_risk",
                        embed=embed,
                        dedup_key=cooldown_key,
                    )
                    status = (
                        "已排入 DM 佇列"
                        if queued
                        else "未入列（非 leader、頻道關閉或今日已送）"
                    )
                    logger.warning(
                        f"🦇 [黑天鵝/尾部風險警報{status}] 使用者: {uid}, 原因: {trigger_reason}"
                    )
            elif not is_vix_valid and (
                not isinstance(vix_q, dict) or vix_q.get("c", 0.0) <= 0.0
            ):
                logger.warning(
                    f"⚠️ [VIX Tail Risk] VIX 即時報價異常或抓取失敗 (VIX: {vix_val})，安全阻斷黑天鵝預警觸發。"
                )

        except Exception as e:
            logger.error(f"🕒 [{session_label}總經快取更新失敗]: {e}")

        if not is_rth:
            return

        # 2. 同步自選與持倉標的清單給 nexus_edge_scraper（僅常規盤）
        await _sync_edge_watchlist()

        # 3. DDP 掃描（僅常規盤）
        scan_cog = self.bot.get_cog("MarketScanCog")
        if scan_cog:
            await scan_cog._run_market_scan_logic(is_auto=True)
        else:
            logger.error("MarketScanCog not found, skipping market scan.")

    @dynamic_market_scanner.before_loop
    async def before_dynamic_market_scanner(self) -> None:
        await self.bot.wait_until_ready()
        logger.info("盤中動態巡邏機已掛載，將每 15 分鐘偵測一次開盤狀態。")


async def setup(bot: Any) -> None:
    await bot.add_cog(SchedulerCog(bot))
