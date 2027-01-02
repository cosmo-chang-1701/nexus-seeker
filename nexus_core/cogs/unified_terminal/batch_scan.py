"""批次量化雷達掃描（/x scan_type: 或 Unified Radar Panel 執行按鈕）。"""

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Optional

import discord

from market_analysis.sentiment.max_pain import select_magnet_pain
from market_analysis.theme_resonance import (
    THEME_RESONANCE_MIN_STOCKS,
    ThemeResonanceRow,
    detect_theme_resonance,
    extract_radar_change_pct,
    extract_surging_symbols,
    format_theme_resonance_line,
)
from market_analysis.x_guards import UOA_MAX_AGE_SECONDS, MacroState
from market_time import ny_tz
from services import macro_state_service, market_data_service
from services.stock_classification_service import load_classifications

from cogs.embed_builder import create_error_embed, build_radar_scan_embed
from .batch_scan_view import BatchScanPaginatedView
from .symbol_deep_dive import _cancel_and_reap

logger = logging.getLogger(__name__)

# 限制 /x 批次雷達掃描的併發標的數，適度提高至 15 以加速大清單處理
_RADAR_SCAN_SEM = asyncio.Semaphore(15)


def _summarize_scan_quality(results: list[dict]) -> dict[str, int]:
    """統計掃描列的資料品質計數（純函式）；缺鍵或型別異常的欄位不計數。"""
    counts = dict.fromkeys(
        (
            "gex_stale",
            "uoa_stale",
            "iv_premarket_in_rth",
            "gex_missing",
            "uoa_failed",
        ),
        0,
    )
    for r in results:
        gex_missing = bool(r.get("gex_missing"))
        uoa_failed = bool(r.get("uoa_fetch_failed"))
        counts["gex_missing"] += gex_missing
        counts["uoa_failed"] += uoa_failed

        gex = r.get("gex_metrics")
        if not gex_missing and isinstance(gex, dict) and gex.get("_is_stale_cache"):
            counts["gex_stale"] += 1

        age = r.get("uoa_age_seconds")
        if (
            not uoa_failed
            and isinstance(age, (int, float))
            and age > UOA_MAX_AGE_SECONDS
        ):
            counts["uoa_stale"] += 1

        iv: Any = r.get("iv_metrics")
        is_premarket = (
            iv.get("is_premarket")
            if isinstance(iv, dict)
            else getattr(iv, "is_premarket", False)
        )
        if r.get("is_rth") is True and is_premarket:
            counts["iv_premarket_in_rth"] += 1
    return counts


def _log_scan_quality(scope: str, total: int, failed: int, results: list[dict]) -> None:
    """每次批次掃描記一行資料品質摘要；統計失敗不得影響掃描。"""
    try:
        counts = " ".join(
            f"{k}={v}" for k, v in _summarize_scan_quality(results).items()
        )
        logger.info(
            f"雷達掃描資料品質 scope={scope} 總數={total} 抓取失敗={failed} {counts}"
        )
    except Exception as e:
        logger.warning(f"雷達掃描資料品質統計失敗: {e}")


async def _compute_theme_resonance_line(
    filtered_results: Sequence[dict[str, Any]],
) -> Optional[str]:
    """預篩漲幅達標標的後才查詢分類，偵測細分主題共振並回傳單行警示。"""
    surging_symbols = extract_surging_symbols(filtered_results)
    if len(surging_symbols) < THEME_RESONANCE_MIN_STOCKS:
        return None

    try:
        classifications = await load_classifications(surging_symbols)
    except Exception as e:
        logger.warning("主題共振分類查詢失敗，略過共振警示: %s", type(e).__name__)
        return None

    surging_set = set(surging_symbols)
    rows: list[ThemeResonanceRow] = []
    for r in filtered_results:
        raw_sym = r.get("symbol")
        if not isinstance(raw_sym, str):
            continue
        sym = raw_sym.strip().upper()
        if sym not in surging_set:
            continue
        info = classifications.get(sym)
        rows.append(
            ThemeResonanceRow(
                symbol=sym,
                change_pct=extract_radar_change_pct(r),
                theme=info.theme if info is not None else None,
                is_etf=info.is_etf if info is not None else False,
            )
        )

    hits = detect_theme_resonance(rows)
    return format_theme_resonance_line(hits)


@dataclass
class ScanOutcome:
    """`_run_unified_scan` 的結果：篩選後標的、抓取失敗標的、分頁 Embed 與空結果訊息。"""

    results: list[dict] = field(default_factory=list)
    failed_symbols: list[str] = field(default_factory=list)
    embeds: list[discord.Embed] = field(default_factory=list)
    # 有值代表沒有可顯示的掃描結果（無標的／全數抓取失敗／無符合條件）
    error_embed: Optional[discord.Embed] = None


class BatchScanMixin:
    if TYPE_CHECKING:
        bot: Any

        async def _fetch_sym_radar_data_fast(self, sym: str) -> Any: ...

    @market_data_service.interactive
    async def execute_unified_scan(
        self, interaction: discord.Interaction, state: dict, user_id: int
    ) -> Any:
        scan_value = state.get("scope", "WATCHLIST")
        try:
            outcome = await self._run_unified_scan(state, user_id)
            if outcome.error_embed is not None:
                return await interaction.followup.send(
                    embed=outcome.error_embed, ephemeral=True
                )

            # 多頁結果一律封裝進單一則訊息的換頁 View（BatchScanPaginatedView），
            # 只送出一次 interaction.followup.send()，翻頁改由使用者點擊 ◀/▶
            # 就地編輯同一則訊息。無論結果有幾頁，都不會再逐頁呼叫 followup.send()
            # 而撞上 Discord 互動的隱性 followup 訊息數量上限（錯誤碼 40094）。
            pager_view = BatchScanPaginatedView(
                outcome.embeds,
                self,
                self.bot,
                total_items=len(outcome.results),
                scan_results=outcome.results,
                state=state,
                user_id=user_id,
                failed_symbols=outcome.failed_symbols,
            )
            # 保留訊息物件，供 View 逾時時移除按鈕
            pager_view.message = await interaction.followup.send(
                embed=outcome.embeds[0], view=pager_view, ephemeral=True, wait=True
            )

        except Exception as e:
            logger.exception(f"Batch Scan Error for {scan_value}: {e}")
            try:
                await interaction.followup.send(
                    embed=create_error_embed("執行批次掃描時發生錯誤，請稍後再試。"),
                    ephemeral=True,
                )
            except Exception as follow_err:
                logger.error(f"Failed to send batch scan error followup: {follow_err}")

    async def _run_unified_scan(self, state: dict, user_id: int) -> ScanOutcome:
        """收集標的、抓取雷達資料、套用量化過濾並（於背景執行緒）建構分頁 Embed。

        首次掃描與「更新逾 30 分鐘標的」按鈕的重新掃描共用此路徑。呼叫端需自行處於
        互動請求（interactive）情境內；例外交由呼叫端處理。
        """
        scan_value = state.get("scope", "WATCHLIST")
        tag = state.get("selected_tag")

        target_symbols = set()

        if scan_value in ("HOLDINGS", "ALL"):
            from services.asset_manager import AssetManager
            from models.asset import ContextType

            manager = AssetManager()
            holding_assets = await asyncio.to_thread(
                manager.get_assets, user_id, ContextType.HOLDING
            )
            for a in holding_assets:
                target_symbols.add(a.symbol.upper())

        if scan_value in ("ORDERS", "ALL"):
            from database.orders import get_user_active_orders

            active_orders = await asyncio.to_thread(get_user_active_orders, user_id)
            for o in active_orders:
                target_symbols.add(o["symbol"].upper())

        if scan_value in ("OPTIONS", "ALL"):
            from database.portfolio import get_user_portfolio

            portfolio_rows = await asyncio.to_thread(get_user_portfolio, user_id)
            for row in portfolio_rows:
                target_symbols.add(row[1].upper())

        if scan_value == "WATCHLIST":
            import database
            from database.watchlist_tags import get_watchlist_tags

            watchlist_items = await asyncio.to_thread(
                database.get_user_watchlist, user_id
            )
            for item in watchlist_items:
                sym = item[0].upper()
                if tag:
                    tags = await asyncio.to_thread(
                        get_watchlist_tags, str(user_id), sym
                    )
                    if tag.upper() not in tags:
                        continue
                target_symbols.add(sym)

        unique_symbols = sorted(list(target_symbols))

        if not unique_symbols:
            scan_names = {
                "HOLDINGS": "現貨持倉",
                "ORDERS": "待成交掛單",
                "OPTIONS": "期權持倉",
                "WATCHLIST": "自選標的",
                "ALL": "持倉、掛單或期權",
            }
            return ScanOutcome(
                error_embed=create_error_embed(
                    f"您目前沒有任何{scan_names.get(scan_value, '相關')}標的，無法進行批次掃描。",
                    title="無標的資料",
                )
            )

        # 大盤體制與標的掃描同時起跑，冷快取運算不必排在掃描之後
        macro_task = asyncio.create_task(
            macro_state_service.get_shared_macro_state(user_id)
        )
        try:
            return await self._scan_and_build(
                state, user_id, unique_symbols, macro_task
            )
        finally:
            # 無結果提前返回、例外或取消時一併收尾
            await _cancel_and_reap([macro_task])

    async def _scan_and_build(
        self,
        state: dict,
        user_id: int,
        unique_symbols: list[str],
        macro_task: "asyncio.Task[MacroState]",
    ) -> ScanOutcome:
        """`_run_unified_scan` 的抓取、過濾與 Embed 建構階段。"""
        scan_value = state.get("scope", "WATCHLIST")
        quant_filters = set(state.get("quant_filters", []))
        params = state.get("params", {})

        # 並行獲取所有標的的雷達數據 (Cache-Aside)
        # 使用 _RADAR_SCAN_SEM 限制併發數，避免大清單 (ALL) 造成請求洪峰。
        async def _throttled_fetch(sym: str) -> Any:
            async with _RADAR_SCAN_SEM:
                return await self._fetch_sym_radar_data_fast(sym)

        scan_results = await asyncio.gather(
            *(_throttled_fetch(s) for s in unique_symbols),
            return_exceptions=True,
        )
        # 過濾 Exception 並確保是 dict 類型以滿足 mypy；抓取失敗的標的另行收集，
        # 由分頁 Footer 顯示，避免靜默消失。
        valid_results = [r for r in scan_results if isinstance(r, dict)]
        failed_symbols = [
            sym
            for sym, r in zip(unique_symbols, scan_results)
            if not isinstance(r, dict)
        ]
        _log_scan_quality(
            scan_value, len(unique_symbols), len(failed_symbols), valid_results
        )

        # 根據 Unified Radar Panel 的量化過濾條件進行篩選
        filtered_results = []
        # 與 max_pain.distance_pct（sentiment/max_pain.py、radar_data.py）保持相同的
        # 百分比單位（例如 10.0 代表 10%），避免與 dist（同樣是百分比數值）比較時
        # 單位不一致，導致幾乎任何非零偏離都被誤判為「超過門檻」。
        max_pain_threshold = params.get("max_pain_threshold", 10.0)

        from models.schemas import ScanParams
        from market_analysis.intraday_pipeline import evaluate_advanced_filters
        import types

        scan_params_kwargs: dict[str, Any] = {}
        if "tdp_mode" in quant_filters or "require_tdp_signal" in quant_filters:
            scan_params_kwargs["require_tdp_signal"] = True
        if "squeeze_mode" in quant_filters:
            scan_params_kwargs["require_squeeze_firing"] = True
        if "uoa_mode" in quant_filters:
            scan_params_kwargs["min_net_uoa_delta"] = 1.0

        # 僅在使用者實際選取進階條件時才執行 evaluate_advanced_filters
        advanced_active = bool(scan_params_kwargs)
        # 批次掃描不套用「動能衰竭剔除」：使用者並未選取該條件（明確傳 False，
        # 不依賴 ScanParams 的預設值）
        adv_params = ScanParams(**scan_params_kwargs, momentum_decay_rejection=False)

        from .silent_period import is_in_silent_period, load_silent_period_context

        silent_ctx = None
        if "avoid_silent_period" in quant_filters:
            silent_ctx = await load_silent_period_context(
                [str(r.get("symbol") or "") for r in valid_results],
                params.get("silent_period_days"),
            )

        for r in valid_results:
            passed = True

            # 1. exclude_martial_law (排除底牆破位 / 負 Gamma / 痛點極端偏離)
            if "exclude_martial_law" in quant_filters:
                gex_data = r.get("gex_profile_data", {}) or r.get("gex_metrics", {})
                pw_val = gex_data.get("put_wall") if gex_data else None
                put_wall_val = float(pw_val) if pw_val is not None else 0.0
                net_gex_val = (
                    float(gex_data.get("net_gex", 0.0) or 0.0) if gex_data else 0.0
                )

                quote = r.get("quote", {})
                c_val = quote.get("c") if quote else 0.0
                current_price = float(c_val) if c_val is not None else 0.0

                mp_data = r.get("max_pain")
                dist = (
                    mp_data.get("distance_pct", 0.0)
                    if isinstance(mp_data, dict)
                    else 0.0
                )
                # 斷路時痛點為 None、distance_pct 為 0.0，須另看旗標視為極端偏離
                mp_breaker = isinstance(mp_data, dict) and bool(
                    mp_data.get("circuit_breaker_triggered")
                )
                if (
                    (
                        put_wall_val > 0
                        and current_price > 0
                        and current_price < put_wall_val
                    )
                    or net_gex_val < 0
                    or mp_breaker
                    or abs(dist) > max_pain_threshold
                ):
                    passed = False

            # 2. avoid_silent_period (規避未來 N 天內的財報/總經事件，N = silent_period_days)
            if silent_ctx is not None and is_in_silent_period(r, silent_ctx):
                passed = False

            # 3. magnetic_filters (高階磁吸過濾)
            if "magnetic_filters" in quant_filters:
                quote = r.get("quote", {})
                c_val = quote.get("c") if quote else 0.0
                current_price = float(c_val) if c_val is not None else 0.0

                # 近到期痛點不具磁吸意義：僅採 DTE 合格的痛點
                magnet = select_magnet_pain(
                    r.get("max_pain"),
                    r.get("month_max_pains"),
                    datetime.now(ny_tz).date(),
                )
                max_pain_val = magnet["max_pain"] if magnet else 0.0

                gex_data = r.get("gex_profile_data", {})
                pw_val = gex_data.get("put_wall") if gex_data else 0.0
                putwall = float(pw_val) if pw_val is not None else 0.0

                vp_val = (
                    r.get("volume_poc")
                    if r.get("volume_poc") is not None
                    else r.get("dp_poc")
                )
                volume_poc = float(vp_val) if vp_val is not None else 0.0

                min_dev = params.get("min_max_pain_dev", 0.10)
                tolerance = params.get("abs_support_tolerance", 1.0) / 100.0

                if current_price > 0 and max_pain_val > 0:
                    if abs(current_price - max_pain_val) / max_pain_val <= min_dev:
                        passed = False
                else:
                    passed = False

                if current_price > 0 and putwall > 0 and current_price < putwall:
                    passed = False

                if volume_poc > 0 and putwall > 0:
                    if abs(volume_poc - putwall) / putwall >= tolerance:
                        passed = False
                else:
                    passed = False

            # 4. Advanced Filters (ScanParams)
            if passed and advanced_active:
                quote = r.get("quote", {})
                c_val = quote.get("c") if quote else 0.0
                current_price = float(c_val) if c_val is not None else 0.0

                psq_res = r.get("psq_result", {})
                gex_data = r.get("gex_profile_data", {})

                pw_val = gex_data.get("put_wall") if gex_data else None
                put_wall = float(pw_val) if pw_val is not None else None

                mp_data = r.get("max_pain")
                mp_val = mp_data.get("max_pain") if isinstance(mp_data, dict) else 0.0
                max_pain_val = float(mp_val) if mp_val is not None else 0.0

                pseudo_metrics = types.SimpleNamespace(
                    squeeze_status=psq_res.get("is_squeezing", False),
                    squeeze_momentum=psq_res.get(
                        "momentum_value", psq_res.get("momentum", 0.0)
                    ),
                    current_price=current_price,
                    volume_poc=float(r.get("volume_poc") or r.get("dp_poc") or 0.0)
                    or None,
                    gex_max_put_wall=put_wall,
                    ma20=r.get("ma20"),
                    # Max Pain 缺值（0.0）時傳 None，避免 current_price >= 0 讓 TDP 永遠不成立
                    max_pain=max_pain_val if max_pain_val > 0 else None,
                    dp_poc=float(r.get("volume_poc") or r.get("dp_poc") or 0.0),
                )

                is_adv_passed, adv_tags = evaluate_advanced_filters(
                    metrics=pseudo_metrics,
                    symbol_gex=gex_data,
                    # 僅在使用者選取「嚴格機構籌碼」時才比對 UOA 淨 Delta
                    uoa_data=r.get("uoa", []) if "uoa_mode" in quant_filters else None,
                    params=adv_params,
                )
                if not is_adv_passed:
                    passed = False
                else:
                    r["advanced_tags"] = adv_tags

            if passed:
                filtered_results.append(r)

        if not filtered_results:
            if not valid_results:
                return ScanOutcome(
                    failed_symbols=failed_symbols,
                    error_embed=create_error_embed(
                        "所有標的的雷達資料抓取失敗，請稍後再試。", title="抓取失敗"
                    ),
                )
            return ScanOutcome(
                failed_symbols=failed_symbols,
                error_embed=create_error_embed(
                    "掃描完成，但無符合條件的標的。", title="無結果"
                ),
            )

        macro = await macro_task
        # 起跑時的逾時早於掃描結束：非即時結果再取一次（共享運算多半已完成）
        if macro.regime == "UNKNOWN" or macro.stale_age_seconds is not None:
            macro = await macro_state_service.get_shared_macro_state(user_id)

        # 主題共振分類查詢含非同步 I/O，須在進入 to_thread 前完成
        theme_resonance_line = await _compute_theme_resonance_line(filtered_results)

        # 內含同步 SQLite 讀取（掛單、KV 快取、使用者情境），移至背景執行緒以免阻塞事件迴圈
        embeds = await asyncio.to_thread(
            build_radar_scan_embed,
            filtered_results,
            scan_value,
            user_id,
            macro_state=macro,
            theme_resonance_line=theme_resonance_line,
        )
        if not isinstance(embeds, list):
            embeds = [embeds]

        return ScanOutcome(
            results=filtered_results, failed_symbols=failed_symbols, embeds=embeds
        )
