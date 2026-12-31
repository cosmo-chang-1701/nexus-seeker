"""
cogs/trading/scanner_commands.py

DDP 掃描與 IV 優勢掃描的 Discord slash commands。
"""

from typing import Any, Optional
import logging

import discord
from discord.ext import commands
from discord import app_commands

import database
from cogs.embed_builder import create_info_embed
from market_analysis import ddp_rules
from services import ddp_lock_service

logger = logging.getLogger(__name__)


class ScannerCommandsCog(commands.Cog):
    """DDP / IV 掃描指令集合。"""

    def __init__(self, bot: Any) -> None:
        self.bot = bot
        from services.trading_service import TradingService

        self.trading_service = TradingService(bot)

    @app_commands.command(
        name="ddp_scan", description="立即對觀察清單執行 Davis Double Play (DDP) 掃描"
    )
    async def ddp_scan(self, interaction: discord.Interaction) -> Any:
        await interaction.response.defer(ephemeral=False)
        all_watchlists = database.get_all_watchlist()
        symbols = sorted(list(set(row[1] for row in all_watchlists)))

        if not symbols:
            await interaction.followup.send(
                embed=create_info_embed(
                    "觀察清單", "📭 觀察清單為空，無法執行 DDP 掃描。"
                )
            )
            return

        results = await self.trading_service.run_ddp_scan(symbols)
        if not results:
            await interaction.followup.send(
                embed=create_info_embed(
                    "DDP 掃描結果",
                    "🔎 掃描完成，目前沒有符合 Davis Double Play (DDP) 條件的標的。",
                )
            )
            return

        from cogs.embed_builder import create_ddp_embed

        lock: Optional[ddp_rules.DdpEntryLock] = None
        for report in results:
            # 狀態鎖以呼叫者帳戶查詢，僅啟動級需要；本指令不寫入 ddp_signals
            if lock is None and report.get("tier") == ddp_rules.ACTIONABLE:
                lock = await ddp_lock_service.get_ddp_entry_lock(interaction.user.id)
            await interaction.followup.send(embed=create_ddp_embed(report, lock))

    @app_commands.command(
        name="iv_scan",
        description="立即對自己的觀察清單執行 IV 掃描（手動檢視，不推播）",
    )
    async def iv_scan(self, interaction: discord.Interaction) -> Any:
        await interaction.response.defer(ephemeral=False)
        # 只掃描呼叫者自己的觀察清單。過去會掃描所有使用者並私訊給其他人，
        # 且無管理員檢查——任何人執行一次就會對全體使用者發送未受開關控制的 DM。
        uid = interaction.user.id
        user_watch = [row[1] for row in database.get_all_watchlist() if row[0] == uid]

        if not user_watch:
            await interaction.followup.send(
                embed=create_info_embed(
                    "觀察清單", "📭 觀察清單為空，無法執行 IV 掃描。"
                )
            )
            return

        found_any = False
        results = await self.trading_service.run_iv_opportunity_scan(user_watch, uid)
        for report in results:
            from cogs.embed_builder import create_volatility_embed

            await interaction.followup.send(embed=create_volatility_embed(report))
            found_any = True

        if not found_any:
            await interaction.followup.send(
                embed=create_info_embed(
                    "IV 掃描結果",
                    "🔎 掃描完成，目前沒有符合波動率優勢 (Cheap IV) 條件的標的。",
                )
            )


async def setup(bot: Any) -> None:
    await bot.add_cog(ScannerCommandsCog(bot))
