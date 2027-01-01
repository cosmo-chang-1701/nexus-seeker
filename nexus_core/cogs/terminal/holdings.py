"""HOLDING（現貨持倉）資產的新增、編輯、列表與刪除指令邏輯。"""

from typing import Any, Dict, Optional
import asyncio
import logging
from datetime import datetime

import discord
from discord import app_commands

from services import market_data_service
from cogs.embed_builder import create_error_embed, create_info_embed
from database.holdings import (
    HoldingSlotRow,
    get_holding_slot_rows_strict,
    set_buy_and_hold_flags,
)
from database.user_settings import get_full_user_context
from market_analysis.push_engine.position_tiers import (
    PositionTier,
    StockHolding,
    count_stock_slots,
)
from market_time import ny_tz
from services.stop_reconciliation_service import (
    format_stop_reconciliation,
    load_stop_reconciliation,
)

logger = logging.getLogger(__name__)


def _slot_count(rows: list[HoldingSlotRow], *, ignore_marker: bool = False) -> int:
    counts = count_stock_slots(
        [
            StockHolding(
                symbol=row.symbol,
                tier=PositionTier.TIER1_ATTACK,
                quantity=row.quantity,
                market_value=None,
                buy_and_hold=row.buy_and_hold and not ignore_marker,
            )
            for row in rows
        ]
    )
    return counts.total if counts is not None else 0


async def load_stock_slot_count(user_id: int) -> Optional[int]:
    """目前占用的個股槽位數；持倉讀取失敗回傳 None（視為未知）。"""
    try:
        rows = await asyncio.to_thread(get_holding_slot_rows_strict, user_id)
    except Exception:
        logger.exception("讀取個股槽位持倉失敗")
        return None
    return _slot_count(rows)


async def load_buy_and_hold_candidates(user_id: int) -> list[tuple[str, bool]]:
    """未標記時會占個股槽位的持倉 (代號, 是否已標記)；DB 例外直接拋出。"""
    rows = await asyncio.to_thread(get_holding_slot_rows_strict, user_id)
    marked: dict[str, bool] = {}
    for row in rows:
        if _slot_count([row], ignore_marker=True):
            marked[row.symbol] = marked.get(row.symbol, False) or row.buy_and_hold
    return sorted(marked.items())


async def attach_stop_reconciliation(embed: discord.Embed, user_id: int) -> None:
    """停損單股數異常（或核對失敗）置於清單第一欄；無異常不加欄位。"""
    text = format_stop_reconciliation(await load_stop_reconciliation(user_id))
    if text:
        embed.insert_field_at(0, name="🚨 停損單核對", value=text, inline=False)


async def _write_marker(user_id: int, symbol: str, value: bool) -> bool:
    try:
        return await set_buy_and_hold_flags(user_id, {symbol: value}) > 0
    except Exception:
        logger.exception("寫入長期持有標記失敗: %s", symbol)
        return False


async def _apply_marker(
    user_id: int,
    symbol: str,
    requested: Optional[bool],
    *,
    closed: bool,
    was_marked: bool,
    reset: bool = False,
) -> tuple[bool, str]:
    """依標記規則寫入長期持有欄位。

    回傳 (是否成功, 附加於回覆的說明)。closed：新數量為 0；reset：覆蓋已出清的舊列。
    """
    value = requested
    if closed or (reset and requested is None):
        value = False
    if value is None:
        return True, ""
    if not await _write_marker(user_id, symbol, value):
        return False, (
            "\n⚠️ **長期持有標記寫入失敗**，請稍後以 `/edit_holding` 重新設定。"
        )
    if closed and (requested or was_marked):
        return True, "\n🏷️ 長期持有標記已清除（持股數量為 0）"
    if requested is None:
        return True, "\n🏷️ 長期持有標記已清除（重新建倉）" if was_marked else ""
    return True, f"\n🏷️ 長期持有標記: {'已標記' if value else '已取消'}"


def _validate_holding_config_params(
    max_allocation_pct: Optional[float],
    target_allocation_pct: Optional[float],
    acquired_at: Optional[str],
) -> Optional[discord.Embed]:
    """驗證 /add_holding 與 /edit_holding 共用的持倉配置參數，合法回傳 None，否則回傳錯誤 Embed。"""
    for label, val in (
        ("資產配置上限", max_allocation_pct),
        ("目標配置比例", target_allocation_pct),
    ):
        if val is not None and not (0.0 < val <= 100.0):
            return create_error_embed(
                f"**{label}** 必須介於 0 (不含) 到 100 之間。", title="系統錯誤"
            )
    if (
        max_allocation_pct is not None
        and target_allocation_pct is not None
        and target_allocation_pct > max_allocation_pct
    ):
        return create_error_embed(
            "**目標配置比例** 不可大於 **資產配置上限**。", title="系統錯誤"
        )

    if acquired_at is not None:
        try:
            datetime.strptime(acquired_at, "%Y-%m-%d")
        except ValueError:
            return create_error_embed(
                "**建倉日期** 格式錯誤，請使用 `YYYY-MM-DD` (例如 `2024-03-15`)。",
                title="系統錯誤",
            )

    return None


async def add_holding_impl(
    interaction: discord.Interaction,
    symbol: str,
    quantity: float,
    avg_cost: float,
    asset_class: Optional[app_commands.Choice[str]] = None,
    max_allocation_pct: Optional[float] = None,
    target_allocation_pct: Optional[float] = None,
    acquired_at: Optional[str] = None,
    dynamic_entry_regime: Optional[app_commands.Choice[str]] = None,
    buy_and_hold: Optional[bool] = None,
) -> Any:
    symbol = symbol.upper()
    user_id = interaction.user.id
    await interaction.response.defer(ephemeral=True)

    # 🚀 驗證標的合法性
    if not await market_data_service.validate_symbol(symbol):
        return await interaction.followup.send(
            embed=create_error_embed(
                f"**無效的標的代號**: `{symbol}`。請輸入正確的美股代號。",
                title="系統錯誤",
            ),
            ephemeral=True,
        )

    # 允許負股數 = 空頭現貨部位（做空系統 SHORT_SIDE / Regime V 的實際持倉）。
    # 慣例與空頭選擇權一致（見 cogs/terminal/trades.py 既有的 quantity < 0
    # 處理），全系統以「股數為負」辨識空頭，不新增方向欄位。
    # 仍禁止 0 股與負成本——前者無意義，後者是輸入錯誤。
    if quantity == 0 or avg_cost < 0:
        return await interaction.followup.send(
            embed=create_error_embed(
                "數量不得為 0，且成本不能為負數。\n"
                "（負股數代表空頭現貨部位，例如 `-100` 表示放空 100 股。）",
                title="系統錯誤",
            ),
            ephemeral=True,
        )

    config_error = _validate_holding_config_params(
        max_allocation_pct, target_allocation_pct, acquired_at
    )
    if config_error is not None:
        return await interaction.followup.send(embed=config_error, ephemeral=True)

    from services.asset_manager import AssetManager
    from models.asset import Asset, ContextType

    manager = AssetManager()

    # 🚀 檢查是否已存在，若存在則更新 (Upsert 邏輯)
    existing_asset = manager.get_asset_by_symbol(user_id, symbol, ContextType.HOLDING)

    was_marked = False
    reopened = False
    if existing_asset:
        was_marked = existing_asset.buy_and_hold is True
        reopened = existing_asset.metadata.get("quantity") == 0
        existing_asset.metadata["quantity"] = quantity
        existing_asset.metadata["avg_cost"] = avg_cost
        if asset_class is not None:
            existing_asset.metadata["asset_class"] = asset_class.value
        if max_allocation_pct is not None:
            existing_asset.metadata["max_allocation_pct"] = max_allocation_pct / 100.0
        if target_allocation_pct is not None:
            existing_asset.metadata["target_allocation_pct"] = (
                target_allocation_pct / 100.0
            )
        if acquired_at is not None:
            existing_asset.metadata["acquired_at"] = acquired_at
        if dynamic_entry_regime is not None:
            from market_analysis.dynamic_rollover.transition_engine import (
                build_dynamic_strategy_state_for_symbol,
            )

            existing_asset.metadata[
                "dynamic_strategy_state"
            ] = await build_dynamic_strategy_state_for_symbol(
                symbol, dynamic_entry_regime.value
            )
        success = await asyncio.to_thread(manager.update_asset, existing_asset)
        action_text = "更新"
    else:
        # 首次登錄時記錄建倉日期，供動態轉倉引擎粗估長/短期資本利得稅率區間；
        # 使用者可直接透過 acquired_at 參數指定實際開倉日，未提供時預設為美東今日。
        # /edit_holding 的 acquired_at 參數仍可用於事後回填校正。
        metadata: Dict[str, Any] = {
            "quantity": quantity,
            "avg_cost": avg_cost,
            "acquired_at": acquired_at or datetime.now(ny_tz).strftime("%Y-%m-%d"),
        }
        if asset_class is not None:
            metadata["asset_class"] = asset_class.value
        if max_allocation_pct is not None:
            metadata["max_allocation_pct"] = max_allocation_pct / 100.0
        if target_allocation_pct is not None:
            metadata["target_allocation_pct"] = target_allocation_pct / 100.0
        if dynamic_entry_regime is not None:
            from market_analysis.dynamic_rollover.transition_engine import (
                build_dynamic_strategy_state_for_symbol,
            )

            metadata[
                "dynamic_strategy_state"
            ] = await build_dynamic_strategy_state_for_symbol(
                symbol, dynamic_entry_regime.value
            )
        asset = Asset(
            user_id=user_id,
            symbol=symbol,
            context_type=ContextType.HOLDING,
            metadata=metadata,
        )
        success = await asyncio.to_thread(manager.add_asset, asset)
        action_text = "登錄"

    if success:
        from market_analysis.portfolio import refresh_portfolio_greeks

        marker_ok, marker_note = await _apply_marker(
            user_id,
            symbol,
            buy_and_hold,
            closed=quantity == 0,
            was_marked=was_marked,
            reset=reopened,
        )
        await refresh_portfolio_greeks(user_id)
        await interaction.followup.send(
            embed=create_info_embed(
                title="操作成功" if marker_ok else "部分成功",
                message=(
                    f"✅ **現貨持倉已{action_text}**: `{symbol}` | "
                    f"`{quantity:,.0f}` 股"
                    f"{' (🔻 空頭部位)' if quantity < 0 else ''} | "
                    f"成本 `${avg_cost:,.2f}`"
                    f"{marker_note}"
                ),
            ),
            ephemeral=True,
        )
    else:
        await interaction.followup.send(
            embed=create_error_embed(
                f"{action_text}失敗，請檢查輸入數據或稍後再試。", title="系統錯誤"
            ),
            ephemeral=True,
        )


async def edit_holding_impl(
    interaction: discord.Interaction,
    symbol: str,
    quantity: Optional[float] = None,
    avg_cost: Optional[float] = None,
    asset_class: Optional[app_commands.Choice[str]] = None,
    max_allocation_pct: Optional[float] = None,
    target_allocation_pct: Optional[float] = None,
    acquired_at: Optional[str] = None,
    dynamic_entry_regime: Optional[app_commands.Choice[str]] = None,
    buy_and_hold: Optional[bool] = None,
) -> Any:
    symbol = symbol.upper()
    if (
        quantity is None
        and avg_cost is None
        and asset_class is None
        and max_allocation_pct is None
        and target_allocation_pct is None
        and acquired_at is None
        and dynamic_entry_regime is None
        and buy_and_hold is None
    ):
        return await interaction.response.send_message(
            embed=create_info_embed(title="系統資訊", message=" 請提供要修改的參數。"),
            ephemeral=True,
        )

    config_error = _validate_holding_config_params(
        max_allocation_pct, target_allocation_pct, acquired_at
    )
    if config_error is not None:
        return await interaction.response.send_message(
            embed=config_error, ephemeral=True
        )

    await interaction.response.defer(ephemeral=True)
    from services.asset_manager import AssetManager
    from models.asset import ContextType

    manager = AssetManager()

    updates: Dict[str, Any] = {}
    if quantity is not None:
        updates["quantity"] = quantity
    if avg_cost is not None:
        updates["avg_cost"] = avg_cost
    if asset_class is not None:
        updates["asset_class"] = asset_class.value
    if max_allocation_pct is not None:
        updates["max_allocation_pct"] = max_allocation_pct / 100.0
    if target_allocation_pct is not None:
        updates["target_allocation_pct"] = target_allocation_pct / 100.0
    if acquired_at is not None:
        updates["acquired_at"] = acquired_at
    if dynamic_entry_regime is not None:
        from market_analysis.dynamic_rollover.transition_engine import (
            build_dynamic_strategy_state_for_symbol,
        )

        updates[
            "dynamic_strategy_state"
        ] = await build_dynamic_strategy_state_for_symbol(
            symbol, dynamic_entry_regime.value
        )

    # 標記規則需要更新前的持倉列：數量歸零或重新建倉要清除、僅改標記時看現有數量
    existing_asset = None
    if quantity is not None or buy_and_hold is not None:
        existing_asset = await asyncio.to_thread(
            manager.get_asset_by_symbol,
            interaction.user.id,
            symbol,
            ContextType.HOLDING,
        )

    success = await asyncio.to_thread(
        manager.update_asset_metadata_by_symbol,
        interaction.user.id,
        symbol,
        ContextType.HOLDING,
        updates,
    )

    if success:
        from market_analysis.portfolio import refresh_portfolio_greeks

        old_quantity: Any = None
        if existing_asset is not None:
            old_quantity = existing_asset.metadata.get("quantity")
        new_quantity: Any = old_quantity if quantity is None else quantity
        marker_ok, marker_note = await _apply_marker(
            interaction.user.id,
            symbol,
            buy_and_hold,
            closed=new_quantity == 0,
            was_marked=existing_asset is not None
            and existing_asset.buy_and_hold is True,
            reset=old_quantity == 0 and new_quantity != 0,
        )
        await refresh_portfolio_greeks(interaction.user.id)
        await interaction.followup.send(
            embed=create_info_embed(
                title="操作成功" if marker_ok else "部分成功",
                message=f"✅ **現貨持倉已更新**: `{symbol}`{marker_note}",
            ),
            ephemeral=True,
        )
    else:
        await interaction.followup.send(
            embed=create_error_embed(
                f"找不到標的 `{symbol}` 的現貨紀錄或發生錯誤。", title="系統錯誤"
            ),
            ephemeral=True,
        )


async def build_holdings_display_rows(assets: list[Any]) -> list[dict[str, Any]]:
    """建構現貨持倉清單顯示列（/list_holdings 與 /dash 📦 共用）。

    併發取報價、套用 CORE/SATELLITE 預設與配置上限，並附 CORE 總經目標配置建議（總目標由未設定持倉平分）。
    """
    from market_analysis.dynamic_rollover import CORE_DEFENSE_ETF_SYMBOLS

    # 併發批次拉取各標的即時報價 (Semaphore(3) 上限，避免逐筆序列 await 拖慢回應)
    quote_sem = asyncio.Semaphore(3)

    async def _fetch_quote(sym: str) -> tuple[str, Dict[str, Any]]:
        async with quote_sem:
            quote = await market_data_service.get_quote(sym)
            return sym, (quote or {})

    unique_symbols = {a.symbol for a in assets}
    quotes_by_symbol = dict(
        await asyncio.gather(*[_fetch_quote(sym) for sym in unique_symbols])
    )

    holdings: list[dict[str, Any]] = []
    # CORE 目標配置總經建議值（0-100，為整個 CORE 桶的總目標）：僅供顯示參考，
    # 不會自動套用生效；target_allocation_pct 是嚴格 opt-in，須使用者自行透過
    # /edit_holding 設定，實際影響超限再平衡賣回目標與提領權重（非核心部署）。
    # 同一次呼叫內，跨多個未設定的 CORE 持倉只需評估一次。
    suggested_target_alloc: Optional[float] = None
    unset_core: list[dict[str, Any]] = []
    set_sum_pct = 0.0
    for a in assets:
        sym = a.symbol
        quote = quotes_by_symbol.get(sym, {})
        current_price = quote.get("c", 0.0)

        default_class = "CORE" if sym in CORE_DEFENSE_ETF_SYMBOLS else "SATELLITE"
        asset_class = a.metadata.get("asset_class") or default_class
        default_max_alloc = 1.0 if asset_class == "CORE" else 0.3
        max_alloc = a.metadata.get("max_allocation_pct")
        max_alloc = max_alloc if max_alloc is not None else default_max_alloc
        target_alloc = a.metadata.get("target_allocation_pct")

        h_data = {
            "id": a.id,
            "symbol": a.symbol,
            "quantity": a.metadata.get("quantity", 0.0),
            "avg_cost": a.metadata.get("avg_cost", 0.0),
            "weighted_delta": a.metadata.get("weighted_delta", 0.0),
            "current_price": current_price,
            "asset_class": asset_class,
            "max_allocation_pct": max_alloc,
            "target_allocation_pct": target_alloc,
            "acquired_at": a.metadata.get("acquired_at"),
            "buy_and_hold": getattr(a, "buy_and_hold", False) is True,
        }
        if asset_class == "CORE" and target_alloc is None:
            if suggested_target_alloc is None:
                from market_analysis.index_microstructure import (
                    suggest_target_allocation_pct,
                )

                suggested_target_alloc = await suggest_target_allocation_pct()
            unset_core.append(h_data)
        elif asset_class == "CORE" and target_alloc is not None:
            set_sum_pct += float(target_alloc) * 100
        holdings.append(h_data)

    if unset_core and suggested_target_alloc is not None:
        # 規則同 resolve_target_weights：未設定持倉平分 (桶總目標 - 已設定合計) 的剩餘
        bucket = float(suggested_target_alloc)
        per = max(bucket - set_sum_pct, 0.0) / len(unset_core)
        for h_data in unset_core:
            cap_pct = float(h_data["max_allocation_pct"]) * 100
            h_data["suggested_target_allocation_pct"] = min(per, cap_pct)
            h_data["suggested_core_bucket_pct"] = bucket
            h_data["suggested_core_set_pct"] = set_sum_pct

    return holdings


async def list_holdings_impl(interaction: discord.Interaction) -> Any:
    await interaction.response.defer(ephemeral=True)
    user_id = interaction.user.id

    from services.asset_manager import AssetManager
    from models.asset import ContextType

    manager = AssetManager()
    assets = manager.get_assets(user_id, ContextType.HOLDING)

    if not assets:
        empty = create_info_embed(
            title="查無資料",
            message="📭 您目前無現貨持倉紀錄。請使用 `/add_holding` 進行登錄。",
        )
        # 無持倉仍可能有殘留停損單
        await attach_stop_reconciliation(empty, user_id)
        return await interaction.followup.send(embed=empty, ephemeral=True)

    holdings = await build_holdings_display_rows(assets)

    ctx = get_full_user_context(user_id)
    from cogs.embed_builder import create_holdings_embed

    slot_count = await load_stock_slot_count(user_id)
    embed = create_holdings_embed(holdings, ctx.capital, slot_count)
    await attach_stop_reconciliation(embed, user_id)
    await interaction.followup.send(embed=embed, ephemeral=True)


async def remove_holding_impl(interaction: discord.Interaction, symbol: str) -> Any:
    await interaction.response.defer(ephemeral=True)
    symbol = symbol.upper()
    from services.asset_manager import AssetManager
    from models.asset import ContextType

    manager = AssetManager()
    success = await asyncio.to_thread(
        manager.delete_asset_by_symbol, interaction.user.id, symbol, ContextType.HOLDING
    )

    if success:
        # 🚀 刷新 Greeks
        from market_analysis.portfolio import refresh_portfolio_greeks

        await refresh_portfolio_greeks(interaction.user.id)
        await interaction.followup.send(
            embed=create_info_embed(
                title="移除成功", message=f"✅ **已移除現貨紀錄**: `{symbol}`"
            ),
            ephemeral=True,
        )
    else:
        await interaction.followup.send(
            embed=create_error_embed(
                f"找不到標的 `{symbol}` 的現貨紀錄。", title="系統錯誤"
            ),
            ephemeral=True,
        )
