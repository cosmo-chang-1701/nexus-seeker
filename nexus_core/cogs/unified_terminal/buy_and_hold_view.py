"""長期持有標記的多選面板（/dash 🏷️ 按鈕）。"""

import logging
from typing import Any, Optional

import discord

from cogs.embed_builder import create_error_embed, create_info_embed
from cogs.terminal.holdings import (
    load_buy_and_hold_candidates,
    load_stock_slot_count,
)
from database.holdings import set_buy_and_hold_flags
from market_analysis.push_engine.position_tiers import MAX_STOCK_SLOTS

logger = logging.getLogger(__name__)

PAGE_SIZE = 25  # Discord 單一 Select 的選項上限

_EMPTY_MESSAGE = (
    "📭 目前沒有會占用個股槽位的現貨持倉，無需標記。\n"
    "（指數／現金／槓桿與反向 ETF 本來就不計入個股上限。）"
)


class BuyAndHoldSelectView(discord.ui.View):
    """分頁多選：勾選者標記為長期持有；送出只影響當頁標的。"""

    def __init__(
        self,
        user_id: int,
        candidates: list[tuple[str, bool]],
        slot_count: Optional[int] = None,
    ) -> None:
        super().__init__(timeout=300)
        self.user_id = user_id
        self.candidates = candidates
        self.slot_count = slot_count
        self.page = 0
        self.refresh_items()

    @property
    def page_count(self) -> int:
        return max(1, (len(self.candidates) + PAGE_SIZE - 1) // PAGE_SIZE)

    def _page_items(self) -> list[tuple[str, bool]]:
        start = self.page * PAGE_SIZE
        return self.candidates[start : start + PAGE_SIZE]

    def refresh_items(self) -> None:
        self.clear_items()
        self.page = min(max(self.page, 0), self.page_count - 1)
        items = self._page_items()
        if not items:
            return

        select: discord.ui.Select[Any] = discord.ui.Select(
            placeholder="勾選長期持有的標的...",
            options=[
                discord.SelectOption(label=symbol, value=symbol, default=marked)
                for symbol, marked in items
            ],
            min_values=0,
            max_values=len(items),
            row=0,
        )
        rendered = dict(items)

        async def _on_select(interaction: discord.Interaction) -> None:
            await self._submit(interaction, rendered, set(select.values))

        select.callback = _on_select  # type: ignore[method-assign]
        self.add_item(select)

        if self.page_count > 1:
            self._add_page_button("◀️ 上一頁", -1, self.page == 0)
            self._add_page_button("下一頁 ▶️", 1, self.page >= self.page_count - 1)

    def _add_page_button(self, label: str, step: int, disabled: bool) -> None:
        button: discord.ui.Button[Any] = discord.ui.Button(
            label=label,
            style=discord.ButtonStyle.secondary,
            disabled=disabled,
            row=1,
        )

        async def _on_click(interaction: discord.Interaction) -> None:
            self.page += step
            self.refresh_items()
            await interaction.response.edit_message(embed=self.build_embed(), view=self)

        button.callback = _on_click  # type: ignore[method-assign]
        self.add_item(button)

    def build_embed(self, notice: str = "") -> discord.Embed:
        if not self.candidates:
            return create_info_embed(title="長期持有標記", message=_EMPTY_MESSAGE)
        slots = (
            "未知"
            if self.slot_count is None
            else f"{self.slot_count}/{MAX_STOCK_SLOTS}"
        )
        lines = [
            f"勾選 = 長期持有（不計入全帳戶個股 {MAX_STOCK_SLOTS} 檔上限）。",
            "變更選單後立即儲存，只影響本頁標的。",
            f"個股槽位 {slots}｜第 {self.page + 1}/{self.page_count} 頁",
        ]
        if notice:
            lines.append(notice)
        return create_info_embed(title="長期持有標記", message="\n".join(lines))

    async def _submit(
        self,
        interaction: discord.Interaction,
        rendered: dict[str, bool],
        selected: set[str],
    ) -> None:
        """只寫入使用者相對於畫面實際改動的標的，避免過期面板覆寫其他來源的變更。"""
        await interaction.response.defer()
        changed = {
            symbol: symbol in selected
            for symbol, marked in rendered.items()
            if (symbol in selected) != marked
        }

        try:
            current = await load_buy_and_hold_candidates(self.user_id)
        except Exception:
            logger.exception("寫入前讀取長期持有標記失敗")
            self.refresh_items()
            await interaction.edit_original_response(
                embed=self.build_embed(), view=self
            )
            await self._send_error(interaction, "讀取持倉失敗，本次未寫入任何標記。")
            return

        held = {symbol for symbol, _ in current}
        writable = {s: flag for s, flag in changed.items() if s in held}
        skipped = sorted(set(changed) - held)
        affected = 0
        if writable:
            try:
                affected = await set_buy_and_hold_flags(self.user_id, writable)
            except Exception:
                logger.exception("批次寫入長期持有標記失敗")
        ok = affected == len(writable)

        try:
            self.candidates = await load_buy_and_hold_candidates(self.user_id)
        except Exception:
            logger.exception("寫入後讀取長期持有標記失敗")
            # 畫面狀態已無法確認，停用面板避免以過期狀態繼續比對
            self.stop()
            await interaction.edit_original_response(view=None)
            await self._send_error(
                interaction, "讀取持倉失敗，請重新開啟面板確認標記狀態。"
            )
            return

        self.slot_count = await load_stock_slot_count(self.user_id)
        self.refresh_items()
        notice = "✅ 已儲存本頁標記。" if ok and not skipped else ""
        await interaction.edit_original_response(
            embed=self.build_embed(notice), view=self
        )
        if skipped:
            await self._send_error(
                interaction,
                f"以下標的已不在可標記持倉中，已略過: {', '.join(skipped)}",
            )
        if not ok:
            await self._send_error(
                interaction,
                "長期持有標記未完全寫入，請依面板目前勾選狀態確認後重試。",
            )

    async def _send_error(self, interaction: discord.Interaction, message: str) -> None:
        await interaction.followup.send(
            embed=create_error_embed(message), ephemeral=True
        )


async def open_buy_and_hold_panel(
    interaction: discord.Interaction, user_id: int
) -> None:
    """讀取持倉並送出 ephemeral 多選面板（呼叫端須已 defer）。"""
    try:
        candidates = await load_buy_and_hold_candidates(user_id)
    except Exception:
        logger.exception("讀取長期持有候選標的失敗")
        await interaction.followup.send(
            embed=create_error_embed("讀取現貨持倉失敗，請稍後再試。"),
            ephemeral=True,
        )
        return

    if not candidates:
        await interaction.followup.send(
            embed=create_info_embed(title="長期持有標記", message=_EMPTY_MESSAGE),
            ephemeral=True,
        )
        return

    slot_count = await load_stock_slot_count(user_id)
    view = BuyAndHoldSelectView(user_id, candidates, slot_count)
    await interaction.followup.send(embed=view.build_embed(), view=view, ephemeral=True)
