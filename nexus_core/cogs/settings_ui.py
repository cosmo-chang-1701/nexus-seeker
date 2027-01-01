import math
import asyncio
from collections.abc import Callable
from typing import Any
import discord
import logging

import database
from database.intraday_scanner_registry import INTRADAY_SCANNERS
from database.user_settings import (
    get_formal_single_name_cap_strict,
    get_tactical_buffer_strict,
)
from database.notification_channels import (
    CHANNELS,
    RISK_ROLE_TAGS,
    TRADING_MODULES as TRADING_MODULES,
    channel_status_tags,
)
from cogs.embed_builder import (
    create_error_embed,
    create_info_embed,
    create_notification_settings_embed,
    create_account_settings_embed,
)
from market_analysis.regime_profile import (
    PROFILE_MODES,
    REGIME_PROFILE_CONSERVATIVE,
)
from services.intraday_scanner_gate import format_intraday_scanners_summary
from services.regime_profile_service import (
    PROFILE_MODE_DISPLAY,
    describe_for_settings,
)

logger = logging.getLogger(__name__)

# ============================================================================
# 🔔 使用者自訂通知開關 UI (依對投組下行風險的影響分為 6 個模組)
# ============================================================================
# 模組分組、標籤與預設情境由 database/notification_channels.py 的註冊表衍生
# （單一真實來源），TRADING_MODULES 由此重新匯出以相容既有呼叫者。

_DEFAULT_MODULE = "left_tail"

# 「⚙️ 進階」收合的頻道作用：情報與戰報。它們不直接改變投組的下行風險或上行參與，
# 預設收合以讓面板聚焦在左尾防護 / 上行捕捉 / 上行削減三個核心模組。
_ADVANCED_RISK_ROLES: frozenset[str] = frozenset({"INTEL", "BRIEFING"})


def _module_is_advanced(module_key: str) -> bool:
    """模組內所有頻道的 risk_role 都屬情報或戰報時，歸入「進階」。

    以註冊表的 risk_role 推導，而非寫死模組或頻道 key：註冊表新增頻道或模組時
    分組自動跟上。
    """
    roles = {c.risk_role for c in CHANNELS if c.module == module_key}
    return bool(roles) and roles <= _ADVANCED_RISK_ROLES


ADVANCED_MODULES: tuple[str, ...] = tuple(
    m for m in TRADING_MODULES if _module_is_advanced(m)
)
CORE_MODULES: tuple[str, ...] = tuple(
    m for m in TRADING_MODULES if m not in ADVANCED_MODULES
)


def build_advanced_summary(settings: dict[str, bool]) -> str:
    """收合時的一行摘要：依作用（情報 / 戰報）分別統計頻道數與開啟數。"""
    parts: list[str] = []
    for role in ("INTEL", "BRIEFING"):
        keys = [
            c.key
            for c in CHANNELS
            if c.risk_role == role and c.module in ADVANCED_MODULES
        ]
        if not keys:
            continue
        on = sum(1 for k in keys if settings.get(k, True))
        parts.append(f"{RISK_ROLE_TAGS[role]} {len(keys)} 項（{on} 開啟）")
    return "、".join(parts)


# (preset 名稱, 按鈕標籤, 樣式)。bh_defense 恆標「建議」（系統以 B&H 為主要策略）。
_PRESET_BUTTONS: tuple[tuple[str, str, discord.ButtonStyle], ...] = (
    ("bh_defense", "🧭 B&H 防守", discord.ButtonStyle.primary),
    ("focus", "🎯 精準交易", discord.ButtonStyle.secondary),
    ("mute_intraday", "🔕 盤中靜音", discord.ButtonStyle.secondary),
    ("all_on", "🛡️ 戰備全開", discord.ButtonStyle.secondary),
)


class NotificationSettingsView(discord.ui.View):
    def __init__(self, user_id: int) -> None:
        super().__init__(timeout=180)
        self.user_id = user_id
        self.current_module = _DEFAULT_MODULE
        # 情報與戰報模組預設收合在「⚙️ 進階」裡
        self.show_advanced = False
        self.refresh_items()

    def visible_modules(self) -> tuple[str, ...]:
        return CORE_MODULES + ADVANCED_MODULES if self.show_advanced else CORE_MODULES

    def refresh_items(self) -> None:
        self.clear_items()
        settings = database.get_user_notification_settings(self.user_id)

        # Row 0：模組選單（收合時只列核心模組）
        category_options = [
            discord.SelectOption(
                label=TRADING_MODULES[mod_key]["title"],
                value=mod_key,
                description=TRADING_MODULES[mod_key]["description"][:100],
                default=mod_key == self.current_module,
            )
            for mod_key in self.visible_modules()
        ]
        category_select = discord.ui.Select(  # type: ignore
            placeholder="請選擇通知模組...",
            options=category_options,
            custom_id="select_category",
            row=0,
        )
        category_select.callback = self.on_category_select  # type: ignore
        self.add_item(category_select)

        # Row 1：本模組頻道多選（選取＝開啟），送出一次批次寫入
        module_items = TRADING_MODULES[self.current_module]["items"]
        toggle_options = [
            discord.SelectOption(
                label=label[:100],
                value=key,
                description=channel_status_tags(key),
                default=bool(settings.get(key, True)),
            )
            for key, label in module_items.items()
        ]
        if toggle_options:
            toggle_select = discord.ui.Select(  # type: ignore
                placeholder=f"勾選要開啟的 {TRADING_MODULES[self.current_module]['title']} 頻道",
                options=toggle_options,
                custom_id="select_toggles",
                min_values=0,
                max_values=len(toggle_options),
                row=1,
            )
            toggle_select.callback = self.on_select_callback  # type: ignore
            self.add_item(toggle_select)

        # Row 2：本區批次
        btn_enable = discord.ui.Button(  # type: ignore
            label="⚡ 開啟本區所有頻道",
            style=discord.ButtonStyle.green,
            custom_id="btn_enable_module",
            row=2,
        )
        btn_enable.callback = self.on_enable_module  # type: ignore
        self.add_item(btn_enable)

        btn_disable = discord.ui.Button(  # type: ignore
            label="💤 關閉本區所有頻道",
            style=discord.ButtonStyle.red,
            custom_id="btn_disable_module",
            row=2,
        )
        btn_disable.callback = self.on_disable_module  # type: ignore
        self.add_item(btn_disable)

        # Row 3：預設情境
        callbacks = {
            "bh_defense": self.on_preset_bh_defense,
            "focus": self.on_preset_focus,
            "mute_intraday": self.on_preset_mute_intraday,
            "all_on": self.on_preset_all_on,
        }
        for preset, label, style in _PRESET_BUTTONS:
            if preset == "bh_defense":
                label = f"{label}（建議）"
            btn = discord.ui.Button(  # type: ignore
                label=label,
                style=style,
                custom_id=f"btn_preset_{preset}",
                row=3,
            )
            btn.callback = callbacks[preset]  # type: ignore
            self.add_item(btn)

        # Row 4：投組下行風險快照（另發一則僅自己可見的訊息，不覆蓋本面板）
        btn_downside = discord.ui.Button(  # type: ignore
            label="📉 投組下行風險",
            style=discord.ButtonStyle.secondary,
            custom_id="btn_downside_snapshot",
            row=4,
        )
        btn_downside.callback = self.on_downside_snapshot  # type: ignore
        self.add_item(btn_downside)

        # Row 4：展開 / 收合進階（情報與戰報）
        if ADVANCED_MODULES:
            btn_advanced = discord.ui.Button(  # type: ignore
                label=("⬆️ 收合進階" if self.show_advanced else "⚙️ 進階：情報與戰報"),
                style=discord.ButtonStyle.secondary,
                custom_id="btn_toggle_advanced",
                row=4,
            )
            btn_advanced.callback = self.on_toggle_advanced  # type: ignore
            self.add_item(btn_advanced)

    async def _rerender(self, interaction: discord.Interaction) -> None:
        self.refresh_items()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    async def on_category_select(self, interaction: discord.Interaction) -> Any:
        if not interaction.data or not isinstance(interaction.data, dict):
            return
        select_values = interaction.data.get("values")
        if not select_values or not isinstance(select_values, list):
            return
        self.current_module = str(select_values[0])
        if self.current_module in ADVANCED_MODULES:
            self.show_advanced = True
        await self._rerender(interaction)

    async def on_toggle_advanced(self, interaction: discord.Interaction) -> Any:
        """展開時直接切到第一個進階模組；收合時若停在進階模組則回到預設模組。"""
        self.show_advanced = not self.show_advanced
        if self.show_advanced:
            self.current_module = ADVANCED_MODULES[0]
        elif self.current_module in ADVANCED_MODULES:
            self.current_module = _DEFAULT_MODULE
        await self._rerender(interaction)

    async def on_downside_snapshot(self, interaction: discord.Interaction) -> Any:
        """顯示投組下行風險快照（Sortino / MDD / VaR / CVaR）。

        快取未命中時需抓一年日線，可能超過 Discord 3 秒回應期限，因此先 defer；
        結果以 ephemeral followup 送出，設定面板本身不變。快取未命中且記憶體水位
        過高時不抓取（比照背景任務的 is_memory_safe 閘門）。
        """
        from cogs.embed_builders.alert_embeds.downside_alerts import (
            create_downside_snapshot_embed,
        )
        from services.downside_risk_service import (
            get_cached_series,
            get_downside_snapshots,
        )
        from services.llm_service import is_memory_safe

        await interaction.response.defer(ephemeral=True, thinking=True)
        if get_cached_series(self.user_id) is None and not is_memory_safe():
            embed = create_downside_snapshot_embed(
                None,
                unavailable_reason="系統記憶體水位過高，暫停抓取歷史價格，請稍後再試。",
            )
        else:
            try:
                simulated, realized = await get_downside_snapshots(self.user_id)
                embed = create_downside_snapshot_embed(simulated, realized)
            except Exception as e:
                logger.warning(f"下行風險快照計算失敗 (uid={self.user_id}): {e}")
                embed = create_downside_snapshot_embed(
                    None, unavailable_reason="計算失敗，請稍後再試。"
                )
        await interaction.followup.send(embed=embed, ephemeral=True)

    async def on_select_callback(self, interaction: discord.Interaction) -> Any:
        """多選送出：本模組內被勾選者開啟、未勾選者關閉，單一交易寫入。"""
        if interaction.data is None or not isinstance(interaction.data, dict):
            return
        raw_values = interaction.data.get("values")
        if raw_values is None or not isinstance(raw_values, list):
            return
        selected = {str(v) for v in raw_values}
        module_items = TRADING_MODULES[self.current_module]["items"]
        updates = {key: key in selected for key in module_items}
        await asyncio.to_thread(
            database.set_user_notification_settings_bulk, self.user_id, updates
        )
        await self._rerender(interaction)

    async def _set_module(self, interaction: discord.Interaction, on: bool) -> None:
        module_items = TRADING_MODULES[self.current_module]["items"]
        await asyncio.to_thread(
            database.set_user_notification_settings_bulk,
            self.user_id,
            {key: on for key in module_items},
        )
        await self._rerender(interaction)

    async def on_enable_module(self, interaction: discord.Interaction) -> Any:
        await self._set_module(interaction, True)

    async def on_disable_module(self, interaction: discord.Interaction) -> Any:
        await self._set_module(interaction, False)

    async def _apply_preset(self, interaction: discord.Interaction, name: str) -> None:
        await asyncio.to_thread(database.apply_preset_settings, self.user_id, name)
        await self._rerender(interaction)

    async def on_preset_bh_defense(self, interaction: discord.Interaction) -> Any:
        await self._apply_preset(interaction, "bh_defense")

    async def on_preset_all_on(self, interaction: discord.Interaction) -> Any:
        await self._apply_preset(interaction, "all_on")

    async def on_preset_focus(self, interaction: discord.Interaction) -> Any:
        await self._apply_preset(interaction, "focus")

    async def on_preset_mute_intraday(self, interaction: discord.Interaction) -> Any:
        await self._apply_preset(interaction, "mute_intraday")

    def build_embed(self) -> discord.Embed:
        settings = database.get_user_notification_settings(self.user_id)

        module_fields: list[tuple[str, str]] = []
        for mod_key in self.visible_modules():
            mod_data = TRADING_MODULES[mod_key]
            lines = []
            for item_key, item_label in mod_data["items"].items():
                status = "🟢" if settings.get(item_key, True) else "🔴"
                lines.append(
                    f"{status} {item_label}\n　└ `{channel_status_tags(item_key)}`"
                )
            marker = "🔹 " if mod_key == self.current_module else ""
            module_fields.append((f"{marker}{mod_data['title']}", "\n".join(lines)))

        if ADVANCED_MODULES and not self.show_advanced:
            module_fields.append(
                (
                    "⚙️ 進階（已收合）",
                    f"{build_advanced_summary(settings)}\n"
                    "點擊「⚙️ 進階：情報與戰報」展開設定。",
                )
            )

        return create_notification_settings_embed(module_fields)


# ============================================================================
# ⚙️ 使用者全域參數設定 UI (Interactive Account Settings UI)
# ============================================================================

SETTINGS_LABELS = {
    "risk_limit": (
        "🛡️ 基準風險上限 %",
        "更新基準風險上限 % (1.0 - 50.0)",
        "輸入 1.0 - 50.0 之間的數值",
    ),
    "enable_vtr": (
        "👻 虛擬交易室 (VTR)",
        "是否啟用虛擬交易室 GhostTrader 自動建倉",
        None,
    ),
    "intraday_scanners": (
        "🛰️ 盤中背景掃描排程",
        "個別開關各盤中背景掃描與監控排程（預設全開）",
        None,
    ),
    "monthly_expense": (
        "💸 每月支出預算",
        "每月支出預算 (USD, 僅供期權 Theta 存活熔斷，不影響提領跑道)",
        "輸入大於等於 0 的預算",
    ),
    "withdrawal_amount": (
        "🏧 每次提領額",
        "每次提領額 (USD, 基準月購買力；0 = 不啟用提領跑道)",
        "輸入大於等於 0 的金額，例如 10000",
    ),
    "withdrawal_anchor_month": (
        "📆 提領基準月",
        "提領額的通膨調整基準月 (YYYY-MM)",
        "例如 2026-09",
    ),
    "withdrawal_months": (
        "🗓️ 每年提領月份",
        "每年提領的月份 (逗號分隔)",
        "例如 1,7",
    ),
    "tax_reserve_rate": (
        "🏦 稅務預留比例",
        "稅務預留比例 (0.0 - 1.0)",
        "輸入 0.0 - 1.0 之間的數值",
    ),
    "cash_reserve": (
        "💰 現金儲備金額",
        "現金儲備金額 (USD, 用於生存天數計算)",
        "輸入大於等於 0 的現金儲備",
    ),
    "can_trade_spreads": (
        "📈 期權 Spread 權限",
        "是否具備複式選擇權 (Spread) 交易權限",
        None,
    ),
    "cash_reserve_protection": (
        "🛡️ 備用金防護",
        "是否啟動備用金與新資金動用率風控防禦",
        None,
    ),
    "enable_macro_top_escape_defense": (
        "🧭 宏觀逃頂前瞻防禦",
        "逃頂評分達 WATCH 以上時推播 SPY 保護性 Put 建議（情境 6，不調整持倉）",
        None,
    ),
    "polymarket_threshold": (
        "🐋 Polymarket 巨鯨門檻",
        "Polymarket 巨鯨監控門檻 (USD, 0=關閉)",
        "輸入大於等於 0 的金額",
    ),
    "polymarket_use_llm": (
        "🧠 Polymarket AI 分析",
        "是否啟用 Polymarket 巨鯨 AI 解讀分析",
        None,
    ),
    "polymarket_slippage": (
        "🌊 Polymarket 滑價門檻",
        "Polymarket 巨鯨判定目標滑價百分比 (0.1% - 10.0%)",
        "輸入 0.1 - 10.0 之間的百分比",
    ),
    "trading_strategy": (
        "📐 交易策略",
        "選擇進場邏輯模式 (動態調整/左側交易/右側擠壓/做空交易)",
        None,
    ),
    "risk_appetite": (
        "⚖️ 風險偏好",
        "選擇 TP1 減碼比例與衛星預算上限 (防禦/進攻；現貨多頭為顧問告知)；與體制風控模式無關",
        None,
    ),
    "regime_profile_mode": (
        "🧭 體制風控模式",
        "依大盤體制自動切換 MDD 守門與倉位上限；與『風險偏好』（TP1 減碼／衛星預算）無關",
        None,
    ),
    "target_equity_pct": (
        "⚖️ 目標股票比例",
        "宣告的股票占比 % (其餘為 BOXX＋現金；用於配置偏離提醒)",
        "輸入 0-100，-1 = 關閉",
    ),
    "tactical_buffer": (
        "🛟 戰術緩衝",
        "戰術緩衝 15%–25%（需宏觀條件成立；僅體制 A 保守與體制 B）",
        None,
    ),
    "formal_single_name_cap": (
        "🔓 正式期單檔上限 33%",
        "僅積極模式且 HY OAS 綠燈時適用；開啟前請先確認回撤在 16% 以內",
        None,
    ),
}

# 交易策略模式 (trading_strategy) 中文顯示對照與說明 —— DB 內部一律儲存英文
# enum code (比照 market_analysis/dynamic_rollover/models.py::RolloverScenario 的
# 既有慣例)，這裡是純呈現層 mapping，不落地到 DB。
TRADING_STRATEGY_DISPLAY = {
    "DYNAMIC": "動態調整",
    "LEFT_SIDE": "左側交易",
    "RIGHT_SIDE": "右側交易 (擠壓建倉)",
    "SHORT_SIDE": "做空交易",
}

# 風險偏好 (risk_appetite) 中文顯示對照與說明 —— 同上，DB 內部一律儲存英文
# enum code，此處為純呈現層 mapping。
RISK_APPETITE_DISPLAY = {
    "DEFENSIVE": "穩健防禦",
    "AGGRESSIVE": "動能進攻",
}

# ⚠️ 左側交易**仍是做多**（逆勢均值回歸、Put Wall 底牆接刀，算的是向上回歸
# 空間）。做空交易 (SHORT_SIDE) 才是本系統唯一的空頭方向進場路徑，描述文字
# 刻意寫明方向，避免使用者把「左側」誤讀為「做空」。
TRADING_STRATEGY_DESCRIPTIONS = {
    "DYNAMIC": "Regime 路由：I 左側接刀、V 做空六重鐵律，其餘多頭交給擠壓規則",
    "LEFT_SIDE": "做多・逆勢均值回歸：Put Wall 底牆接刀六重鐵律",
    "RIGHT_SIDE": "做多・多時間框架擠壓建倉／加碼 (strategies/10，預設)",
    "SHORT_SIDE": "做空・結構破位追空：負 Gamma 順勢助跌六重鐵律",
}

RISK_APPETITE_DESCRIPTIONS = {
    "DEFENSIVE": "TP1 減碼 50%、衛星預算上限較低 (預設；現貨多頭為顧問告知，不賣出)",
    "AGGRESSIVE": "TP1 減碼 30%、衛星預算上限較高 (現貨多頭為顧問告知，不賣出)",
}

REGIME_PROFILE_MODE_DESCRIPTIONS = {
    "LOCKED_CONSERVATIVE": (
        "新進場立即改用保守參數"
        f"（MDD ≤ {abs(REGIME_PROFILE_CONSERVATIVE.mdd_design_target_dd) * 100:.1f}%）；"
        "已放寬的 MDD 紅線須待回撤回到 "
        f"-{abs(REGIME_PROFILE_CONSERVATIVE.mdd_yellow_dd) * 100:.1f}% 以上才收回"
    ),
    "AUTO_SWITCH": (
        "市況連續確認後會自動改用積極紅線（MDD ≤ 16.0%），"
        "SPX>+1.0% 且 VTS≤1.00，與 CC 開倉開關獨立"
    ),
}


class AccountSettingsModal(discord.ui.Modal):
    def __init__(
        self,
        user_id: int,
        key: str,
        label: str,
        current_value: Any,
        placeholder: str,
        view: discord.ui.View,
    ):
        super().__init__(title=f"設定 - {label}")
        self.user_id = user_id
        self.key = key
        self.label = label
        self.view = view

        self.input_field: discord.ui.TextInput = discord.ui.TextInput(
            label=f"請輸入新的數值 (目前: {current_value})",
            placeholder=placeholder,
            default=str(current_value),
            required=True,
            max_length=50,
        )
        self.add_item(self.input_field)

    async def on_submit(self, interaction: discord.Interaction) -> Any:
        value_str = self.input_field.value.strip()

        if self.key in ("withdrawal_anchor_month", "withdrawal_months"):
            from database.user_settings import (
                _normalize_anchor_month,
                _normalize_withdrawal_months,
            )

            normalized = (
                _normalize_anchor_month(value_str)
                if self.key == "withdrawal_anchor_month"
                else _normalize_withdrawal_months(value_str)
            )
            if normalized is None:
                hint = (
                    "基準月須為 YYYY-MM，介於 1947-01 與本月之間 (例如 2026-09)"
                    if self.key == "withdrawal_anchor_month"
                    else "提領月份須為 1-12 的整數並以逗號分隔 (例如 1,7)"
                )
                await interaction.response.send_message(
                    embed=create_error_embed(hint, title="輸入錯誤"),
                    ephemeral=True,
                )
                return
            await asyncio.to_thread(
                database.upsert_user_config, self.user_id, **{self.key: normalized}
            )
            if (
                self.view is not None
                and hasattr(self.view, "refresh_items")
                and hasattr(self.view, "build_embed")
            ):
                getattr(self.view, "refresh_items")()
                embed = getattr(self.view, "build_embed")()
                await interaction.response.edit_message(embed=embed, view=self.view)
            else:
                await interaction.response.send_message(
                    embed=create_info_embed(
                        title="系統資訊", message="✅ 設定已成功更新！"
                    ),
                    ephemeral=True,
                )
            return

        try:
            val = float(value_str)
        except ValueError:
            await interaction.response.send_message(
                embed=create_error_embed(
                    "輸入無效，必須是有效的數字或小數。", title="輸入錯誤"
                ),
                ephemeral=True,
            )
            return

        # 數值邊界驗證與防錯
        if self.key == "risk_limit":
            if not (1.0 <= val <= 50.0):
                await interaction.response.send_message(
                    embed=create_error_embed(
                        "風險限制需介於 1.0% 至 50.0% 之間", title="驗證失敗"
                    ),
                    ephemeral=True,
                )
                return
        elif self.key in [
            "polymarket_threshold",
            "monthly_expense",
            "cash_reserve",
            "withdrawal_amount",
        ]:
            if val < 0:
                await interaction.response.send_message(
                    embed=create_error_embed("金額不能為負數", title="驗證失敗"),
                    ephemeral=True,
                )
                return
        elif self.key == "target_equity_pct":
            if math.isnan(val) or val > 100:
                await interaction.response.send_message(
                    embed=create_error_embed(
                        "目標股票比例需介於 0 至 100 之間（輸入 -1 關閉）",
                        title="驗證失敗",
                    ),
                    ephemeral=True,
                )
                return
            if val < 0:
                val = -1.0
        elif self.key == "polymarket_slippage":
            if not (0.1 <= val <= 10.0):
                await interaction.response.send_message(
                    embed=create_error_embed(
                        "滑價門檻需介於 0.1% 至 10.0% 之間", title="驗證失敗"
                    ),
                    ephemeral=True,
                )
                return
        elif self.key == "tax_reserve_rate":
            # 支援百分比輸入 (例如輸入 20 轉換成 0.20)
            if val > 1.0:
                val = val / 100.0
            if not (0.0 <= val <= 1.0):
                await interaction.response.send_message(
                    embed=create_error_embed(
                        "稅務比例需介於 0.0 與 1.0 之間", title="驗證失敗"
                    ),
                    ephemeral=True,
                )
                return

        # 更新資料庫
        success = await asyncio.to_thread(
            database.upsert_user_config, self.user_id, **{self.key: val}
        )
        if not success:
            await interaction.response.send_message(
                embed=create_error_embed(
                    "設定更新失敗，請稍後再試。", title="系統錯誤"
                ),
                ephemeral=True,
            )
            return

        # 刷新檢視
        if (
            self.view is not None
            and hasattr(self.view, "refresh_items")
            and hasattr(self.view, "build_embed")
        ):
            getattr(self.view, "refresh_items")()
            embed = getattr(self.view, "build_embed")()
            await interaction.response.edit_message(embed=embed, view=self.view)
        else:
            await interaction.response.send_message(
                embed=create_info_embed(
                    title="系統資訊", message="✅ 設定已成功更新！"
                ),
                ephemeral=True,
            )


_SETTINGS_LOAD_FAILED_MESSAGE = "⚠️ 帳戶設定讀取失敗，請稍後再試"
# 不在 UserContext 上的開關：key -> (名稱, 嚴格讀取函式)
_STRICT_SWITCHES: dict[str, tuple[str, Callable[[int], bool]]] = {
    "tactical_buffer": ("戰術緩衝", get_tactical_buffer_strict),
    "formal_single_name_cap": ("正式期單檔上限", get_formal_single_name_cap_strict),
}


def _strict_switch_display(user_id: int, key: str) -> str:
    """嚴格開關的顯示文字；讀取失敗或值異常時不可誤顯示為「關閉」。"""
    name, read = _STRICT_SWITCHES[key]
    try:
        enabled = read(user_id)
    except Exception as e:
        logger.warning("%s設定讀取失敗: %s", name, type(e).__name__)
        return "讀取失敗"
    return "開啟" if enabled else "關閉"


class AccountSettingsView(discord.ui.View):
    def __init__(self, user_id: int) -> None:
        super().__init__(timeout=180)
        self.user_id = user_id
        self.refresh_items()

    def refresh_items(self) -> None:
        self.clear_items()
        ctx = database.get_full_user_context(self.user_id)

        # 動態生成下拉選單選項
        options = []
        for key, (label, desc, placeholder) in SETTINGS_LABELS.items():
            # 獲取當前設定值
            raw_val = getattr(ctx, key, None)

            # 美化展示格式
            if key in _STRICT_SWITCHES:
                # UserContext 無此欄位，一律走嚴格讀取
                val_display = _strict_switch_display(self.user_id, key)
            elif isinstance(raw_val, bool):
                val_display = "開啟" if raw_val else "關閉"
            elif key == "capital":
                val_display = f"${raw_val:,.2f}"
            elif key == "risk_limit":
                val_display = f"{raw_val}%"
            elif key == "cash_reserve":
                val_display = (
                    f"${raw_val:,.0f}"
                    if getattr(ctx, "cash_reserve_is_set", False)
                    and raw_val is not None
                    else "未設定"
                )
            elif key in [
                "polymarket_threshold",
                "monthly_expense",
                "withdrawal_amount",
            ]:
                val_display = f"${raw_val:,.0f}" if raw_val > 0 else "關閉/未設定"  # type: ignore
            elif key in ["withdrawal_anchor_month", "withdrawal_months"]:
                val_display = str(raw_val) if raw_val else "未設定"
            elif key == "target_equity_pct":
                val_display = f"{raw_val:.0f}%" if raw_val >= 0 else "未啟用"  # type: ignore
            elif key == "polymarket_slippage":
                val_display = f"{raw_val}%"
            elif key == "tax_reserve_rate":
                val_display = f"{raw_val:.1%}"
            elif key == "trading_strategy":
                val_display = TRADING_STRATEGY_DISPLAY.get(str(raw_val), str(raw_val))
            elif key == "risk_appetite":
                val_display = RISK_APPETITE_DISPLAY.get(str(raw_val), str(raw_val))
            elif key == "regime_profile_mode":
                val_display = PROFILE_MODE_DISPLAY.get(str(raw_val), str(raw_val))
            elif key == "intraday_scanners":
                scanner_settings = database.get_user_intraday_scanner_settings(
                    self.user_id
                )
                val_display = format_intraday_scanners_summary(scanner_settings)
            else:
                val_display = str(raw_val)

            options.append(
                discord.SelectOption(
                    label=label,
                    value=key,
                    description=f"目前: {val_display} | {desc}"[:100],
                )
            )

        select = discord.ui.Select(  # type: ignore
            placeholder="⚙️ 請選擇要配置的帳戶全域參數...",
            options=options,
            custom_id="select_account_settings",
            row=0,
        )
        select.callback = self.on_select_callback  # type: ignore
        self.add_item(select)

    async def on_select_callback(self, interaction: discord.Interaction) -> Any:
        if interaction.data is None or not isinstance(interaction.data, dict):
            return
        select_values = interaction.data.get("values")
        if not select_values or not isinstance(select_values, list):
            return

        key = str(select_values[0])
        ctx = database.get_full_user_context(self.user_id)
        if getattr(ctx, "load_failed", False) is True:
            # 讀取失敗時 ctx 只是佔位值：切換布林或預填 Modal 都會寫回假資料，一律拒絕。
            await interaction.response.send_message(
                _SETTINGS_LOAD_FAILED_MESSAGE, ephemeral=True
            )
            return

        # 嚴格開關不在 UserContext 上，不可走下方通用布林切換（會永遠寫入 True）
        if key in _STRICT_SWITCHES:
            await self._toggle_strict_switch(interaction, key)
        # 針對布林值，直接切換狀態
        elif key in [
            "enable_vtr",
            "polymarket_use_llm",
            "can_trade_spreads",
            "cash_reserve_protection",
            "enable_macro_top_escape_defense",
        ]:
            current_bool = getattr(ctx, key, False)
            new_val = not current_bool
            await asyncio.to_thread(
                database.upsert_user_config, self.user_id, **{key: new_val}
            )

            self.refresh_items()
            embed = self.build_embed()
            await interaction.response.edit_message(embed=embed, view=self)
        elif key == "trading_strategy":
            # 固定 3 選項的策略模式選單，直接寫入 DB，不需 Modal
            view: discord.ui.View = TradingStrategySelectView(
                self.user_id, parent_view=self
            )
            embed = create_info_embed(
                title="📐 選擇交易策略",
                message="請選擇進場邏輯模式：",
            )
            await interaction.response.edit_message(embed=embed, view=view)
        elif key == "risk_appetite":
            # 固定 2 選項的風險偏好選單，直接寫入 DB，不需 Modal
            view = RiskAppetiteSelectView(self.user_id, parent_view=self)
            embed = create_info_embed(
                title="⚖️ 選擇風險偏好",
                message="請選擇風險偏好參數組：",
            )
            await interaction.response.edit_message(embed=embed, view=view)
        elif key == "regime_profile_mode":
            # 固定 2 選項的體制風控模式選單，直接寫入 DB，不需 Modal
            view = RegimeProfileModeSelectView(self.user_id, parent_view=self)
            embed = create_info_embed(
                title="🧭 選擇體制風控模式",
                message=(
                    "依大盤體制自動切換 MDD 守門與倉位上限；"
                    "與「風險偏好」（TP1 減碼／衛星預算）無關。"
                ),
            )
            await interaction.response.edit_message(embed=embed, view=view)
        elif key == "intraday_scanners":
            scanner_view = IntradayScannersSelectView(self.user_id, parent_view=self)
            await interaction.response.edit_message(
                embed=scanner_view.build_embed(), view=scanner_view
            )
        else:
            # 針對數值/字串類型，彈出 Modal 視窗
            modal_val: Any
            if key in ("withdrawal_anchor_month", "withdrawal_months"):
                modal_val = getattr(ctx, key, None) or ""
            else:
                modal_val = getattr(ctx, key, 0.0)
            label, desc, placeholder = SETTINGS_LABELS[key]
            modal = AccountSettingsModal(
                user_id=self.user_id,
                key=key,
                label=label,
                current_value=modal_val,
                placeholder=placeholder or "",
                view=self,
            )
            await interaction.response.send_modal(modal)

    async def _toggle_strict_switch(
        self, interaction: discord.Interaction, key: str
    ) -> None:
        """嚴格讀取 -> 寫入 -> 重讀核對；任一步失敗即告知使用者。"""
        name, read = _STRICT_SWITCHES[key]
        try:
            current = await asyncio.to_thread(read, self.user_id)
        except Exception as e:
            logger.warning("%s設定讀取失敗: %s", name, type(e).__name__)
            await interaction.response.send_message(
                _SETTINGS_LOAD_FAILED_MESSAGE, ephemeral=True
            )
            return

        new_val = not current
        try:
            success = await asyncio.to_thread(
                database.upsert_user_config,
                self.user_id,
                **{key: int(new_val)},
            )
            saved = bool(success) and (
                await asyncio.to_thread(read, self.user_id) is new_val
            )
        except Exception as e:
            logger.warning("%s設定寫入失敗: %s", name, type(e).__name__)
            saved = False
        if not saved:
            await interaction.response.send_message(
                f"⚠️ {name}設定未儲存，請稍後再試", ephemeral=True
            )
            return

        self.refresh_items()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    def build_embed(self) -> discord.Embed:
        ctx = database.get_full_user_context(self.user_id)
        scanner_settings = database.get_user_intraday_scanner_settings(self.user_id)

        # 分類展示當前設定
        basic_settings = [
            f"💰 **總資金**: `${ctx.capital:,.2f}` *(自動計算)*",
            f"🛡️ **基準風險上限**: `{ctx.risk_limit}%`",
            f"👻 **虛擬交易室 (VTR) 跟單**: `{'🟢 開啟' if ctx.enable_vtr else '🔴 關閉'}`",
            f"🛰️ **盤中背景掃描排程**: `{format_intraday_scanners_summary(scanner_settings)}`",
            f"📈 **期權 Spread 權限**: `{'🟢 開啟' if ctx.can_trade_spreads else '🔴 關閉'}`",
            f"🛡️ **備用金防護**: `{'🟢 開啟' if ctx.cash_reserve_protection else '🔴 關閉'}`",
            f"🧭 **宏觀逃頂前瞻防禦**: `{'🟢 開啟' if ctx.enable_macro_top_escape_defense else '🔴 關閉'}`",
            f"📐 **交易策略**: `{TRADING_STRATEGY_DISPLAY.get(ctx.trading_strategy, ctx.trading_strategy)}`",
            f"⚖️ **風險偏好**: `{RISK_APPETITE_DISPLAY.get(ctx.risk_appetite, ctx.risk_appetite)}`",
            f"🧭 **體制風控模式**: {describe_for_settings(self.user_id)}",
            f"🛟 **戰術緩衝**: `{_strict_switch_display(self.user_id, 'tactical_buffer')}`"
            " *(戰術緩衝 15%–25%，需宏觀條件成立；僅體制 A 保守與體制 B)*",
            "🔓 **正式期單檔上限 33%**: "
            f"`{_strict_switch_display(self.user_id, 'formal_single_name_cap')}`"
            " *(僅積極模式＋HY OAS 綠燈；先確認回撤 ≤16%)*",
        ]

        runway_settings = [
            f"🏧 **每次提領額**: `${ctx.withdrawal_amount:,.0f}`"
            + ("" if ctx.withdrawal_amount > 0 else " *(未啟用提領跑道)*"),
            f"📆 **提領基準月**: `{ctx.withdrawal_anchor_month or '未設定'}`",
            f"🗓️ **每年提領月份**: `{ctx.withdrawal_months}`",
            f"💸 **每月支出預算 (期權熔斷用)**: `${ctx.monthly_expense:,.0f}`",
            f"🏦 **稅務預留比例**: `{ctx.tax_reserve_rate:.1%}`",
            "💰 **現金儲備金額**: "
            + (
                f"`${ctx.cash_reserve:,.0f}`"
                if getattr(ctx, "cash_reserve_is_set", False)
                else "`未設定`"
            ),
            "⚖️ **目標股票比例**: "
            + (
                f"`{ctx.target_equity_pct:.0f}%`"
                if ctx.target_equity_pct >= 0
                else "`未啟用`"
            ),
        ]

        return create_account_settings_embed(
            basic_settings=basic_settings, runway_settings=runway_settings
        )

    @discord.ui.button(
        label="🏷️ 編輯自選標籤",
        style=discord.ButtonStyle.secondary,
        custom_id="btn_edit_watchlist_tags",
        row=1,
    )
    async def edit_watchlist_tags_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> Any:
        from ui.watchlist_tags import WatchlistTagSelectView
        from cogs.embed_builders.settings_embeds import create_info_embed

        view = WatchlistTagSelectView(self.user_id)
        embed = create_info_embed(
            title="編輯自選標籤", message="請從下方選單選擇一個自選標的來編輯它的標籤。"
        )
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)


class TradingStrategySelect(discord.ui.Select):
    """交易策略模式 (動態調整/左側/右側/做空) 固定 4 選項選單，選中即直接寫入
    DB 並導回父層 AccountSettingsView，不需要 Modal（比照
    ui/watchlist_tags.py::WatchlistTagSelect 的 Select 子類別模式）。"""

    def __init__(self, user_id: int, parent_view: "AccountSettingsView") -> None:
        _ctx = database.get_full_user_context(user_id)
        current = _ctx.trading_strategy
        self._load_failed = getattr(_ctx, "load_failed", False) is True
        options = [
            discord.SelectOption(
                label=TRADING_STRATEGY_DISPLAY[code],
                value=code,
                description=TRADING_STRATEGY_DESCRIPTIONS[code],
                default=(code == current),
            )
            for code in ("DYNAMIC", "LEFT_SIDE", "RIGHT_SIDE", "SHORT_SIDE")
        ]
        super().__init__(
            placeholder="請選擇交易策略模式...",
            options=options,
            custom_id="select_trading_strategy",
        )
        self.user_id = user_id
        self.parent_view = parent_view

    async def callback(self, interaction: discord.Interaction) -> Any:
        if interaction.data is None or not isinstance(interaction.data, dict):
            return
        select_values = interaction.data.get("values")
        if not select_values or not isinstance(select_values, list):
            return

        if self._load_failed:
            await interaction.response.send_message(
                _SETTINGS_LOAD_FAILED_MESSAGE, ephemeral=True
            )
            return

        selected = str(select_values[0])
        await asyncio.to_thread(
            database.upsert_user_config, self.user_id, trading_strategy=selected
        )

        self.parent_view.refresh_items()
        embed = self.parent_view.build_embed()
        await interaction.response.edit_message(embed=embed, view=self.parent_view)


class TradingStrategySelectView(discord.ui.View):
    def __init__(self, user_id: int, parent_view: "AccountSettingsView") -> None:
        super().__init__(timeout=180)
        self.user_id = user_id
        self.parent_view = parent_view
        self.add_item(TradingStrategySelect(user_id, parent_view))


class RiskAppetiteSelect(discord.ui.Select):
    """風險偏好 (穩健防禦/動能進攻) 固定 2 選項選單，選中即直接寫入 DB 並導回
    父層 AccountSettingsView，不需要 Modal（比照 TradingStrategySelect 的
    既有 Select 子類別模式）。"""

    def __init__(self, user_id: int, parent_view: "AccountSettingsView") -> None:
        _ctx = database.get_full_user_context(user_id)
        current = _ctx.risk_appetite
        self._load_failed = getattr(_ctx, "load_failed", False) is True
        options = [
            discord.SelectOption(
                label=RISK_APPETITE_DISPLAY[code],
                value=code,
                description=RISK_APPETITE_DESCRIPTIONS[code],
                default=(code == current),
            )
            for code in ("DEFENSIVE", "AGGRESSIVE")
        ]
        super().__init__(
            placeholder="請選擇風險偏好...",
            options=options,
            custom_id="select_risk_appetite",
        )
        self.user_id = user_id
        self.parent_view = parent_view

    async def callback(self, interaction: discord.Interaction) -> Any:
        if interaction.data is None or not isinstance(interaction.data, dict):
            return
        select_values = interaction.data.get("values")
        if not select_values or not isinstance(select_values, list):
            return

        if self._load_failed:
            await interaction.response.send_message(
                _SETTINGS_LOAD_FAILED_MESSAGE, ephemeral=True
            )
            return

        selected = str(select_values[0])
        await asyncio.to_thread(
            database.upsert_user_config, self.user_id, risk_appetite=selected
        )

        self.parent_view.refresh_items()
        embed = self.parent_view.build_embed()
        await interaction.response.edit_message(embed=embed, view=self.parent_view)


class RiskAppetiteSelectView(discord.ui.View):
    def __init__(self, user_id: int, parent_view: "AccountSettingsView") -> None:
        super().__init__(timeout=180)
        self.user_id = user_id
        self.parent_view = parent_view
        self.add_item(RiskAppetiteSelect(user_id, parent_view))


class RegimeProfileModeSelect(discord.ui.Select):
    """體制風控模式 (自動切換/固定保守) 固定 2 選項選單，選中即直接寫入 DB 並
    導回父層 AccountSettingsView（比照 RiskAppetiteSelect）。"""

    def __init__(self, user_id: int, parent_view: "AccountSettingsView") -> None:
        _ctx = database.get_full_user_context(user_id)
        current = _ctx.regime_profile_mode
        self._load_failed = getattr(_ctx, "load_failed", False) is True
        options = [
            discord.SelectOption(
                label=PROFILE_MODE_DISPLAY[code],
                value=code,
                description=REGIME_PROFILE_MODE_DESCRIPTIONS[code],
                default=(code == current),
            )
            for code in PROFILE_MODES
        ]
        super().__init__(
            placeholder="請選擇體制風控模式...",
            options=options,
            custom_id="select_regime_profile_mode",
        )
        self.user_id = user_id
        self.parent_view = parent_view

    async def callback(self, interaction: discord.Interaction) -> Any:
        if interaction.data is None or not isinstance(interaction.data, dict):
            return
        select_values = interaction.data.get("values")
        if not select_values or not isinstance(select_values, list):
            return

        if self._load_failed:
            await interaction.response.send_message(
                _SETTINGS_LOAD_FAILED_MESSAGE, ephemeral=True
            )
            return

        selected = str(select_values[0])
        success = await asyncio.to_thread(
            database.upsert_user_config, self.user_id, regime_profile_mode=selected
        )
        if not success:
            await interaction.response.send_message(
                embed=create_error_embed(
                    "設定更新失敗，請稍後再試。", title="系統錯誤"
                ),
                ephemeral=True,
            )
            return

        self.parent_view.refresh_items()
        embed = self.parent_view.build_embed()
        await interaction.response.edit_message(embed=embed, view=self.parent_view)


class RegimeProfileModeSelectView(discord.ui.View):
    def __init__(self, user_id: int, parent_view: "AccountSettingsView") -> None:
        super().__init__(timeout=180)
        self.user_id = user_id
        self.parent_view = parent_view
        self.add_item(RegimeProfileModeSelect(user_id, parent_view))


class IntradayScannersSelectView(discord.ui.View):
    """盤中背景掃描排程多選與一鍵全開／全關子面板。"""

    def __init__(self, user_id: int, parent_view: "AccountSettingsView") -> None:
        super().__init__(timeout=180)
        self.user_id = user_id
        self.parent_view = parent_view
        _ctx = database.get_full_user_context(user_id)
        self._load_failed: bool = getattr(_ctx, "load_failed", False) is True
        self.refresh_items()

    def refresh_items(self) -> None:
        self.clear_items()
        settings = database.get_user_intraday_scanner_settings(self.user_id)

        options = [
            discord.SelectOption(
                label=meta.label[:100],
                value=meta.key,
                description=f"{meta.schedule} | {meta.description}"[:100],
                default=bool(settings.get(meta.key, meta.default)),
            )
            for meta in INTRADAY_SCANNERS
        ]
        select = discord.ui.Select(  # type: ignore
            placeholder="勾選要開啟的盤中背景掃描排程...",
            options=options,
            custom_id="select_intraday_scanners",
            min_values=0,
            max_values=len(INTRADAY_SCANNERS),
            row=0,
        )
        select.callback = self.on_select_callback  # type: ignore
        self.add_item(select)

        btn_enable_all = discord.ui.Button(  # type: ignore
            label="🟢 全部開啟",
            style=discord.ButtonStyle.green,
            custom_id="btn_intraday_enable_all",
            row=1,
        )
        btn_enable_all.callback = self.on_enable_all  # type: ignore
        self.add_item(btn_enable_all)

        btn_disable_all = discord.ui.Button(  # type: ignore
            label="🔴 全部關閉",
            style=discord.ButtonStyle.red,
            custom_id="btn_intraday_disable_all",
            row=1,
        )
        btn_disable_all.callback = self.on_disable_all  # type: ignore
        self.add_item(btn_disable_all)

        btn_back = discord.ui.Button(  # type: ignore
            label="⬅️ 返回帳戶設定",
            style=discord.ButtonStyle.secondary,
            custom_id="btn_intraday_back",
            row=1,
        )
        btn_back.callback = self.on_back  # type: ignore
        self.add_item(btn_back)

    async def _rerender(self, interaction: discord.Interaction) -> None:
        self.refresh_items()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    async def on_select_callback(self, interaction: discord.Interaction) -> Any:
        if self._load_failed:
            await interaction.response.send_message(
                _SETTINGS_LOAD_FAILED_MESSAGE, ephemeral=True
            )
            return
        if interaction.data is None or not isinstance(interaction.data, dict):
            return
        raw_values = interaction.data.get("values")
        if raw_values is None or not isinstance(raw_values, list):
            return
        selected = {str(v) for v in raw_values}
        updates: dict[str, bool] = {
            meta.key: meta.key in selected for meta in INTRADAY_SCANNERS
        }
        await asyncio.to_thread(
            database.set_user_intraday_scanner_settings_bulk, self.user_id, updates
        )
        await self._rerender(interaction)

    async def _set_all(self, interaction: discord.Interaction, enabled: bool) -> None:
        if self._load_failed:
            await interaction.response.send_message(
                _SETTINGS_LOAD_FAILED_MESSAGE, ephemeral=True
            )
            return
        await asyncio.to_thread(
            database.set_all_user_intraday_scanner_settings, self.user_id, enabled
        )
        await self._rerender(interaction)

    async def on_enable_all(self, interaction: discord.Interaction) -> Any:
        await self._set_all(interaction, True)

    async def on_disable_all(self, interaction: discord.Interaction) -> Any:
        await self._set_all(interaction, False)

    async def on_back(self, interaction: discord.Interaction) -> Any:
        self.parent_view.refresh_items()
        await interaction.response.edit_message(
            embed=self.parent_view.build_embed(), view=self.parent_view
        )

    def build_embed(self) -> discord.Embed:
        settings = database.get_user_intraday_scanner_settings(self.user_id)
        summary = format_intraday_scanners_summary(settings)
        embed = create_info_embed(
            title="🛰️ 盤中背景掃描排程設定",
            message=(
                f"目前狀態：{summary}\n"
                "請於下方選單勾選要開啟的排程（未勾選者關閉），或點擊一鍵全開／全關。"
            ),
        )
        chunks: list[list[str]] = []
        current_chunk: list[str] = []
        current_len = 0
        for meta in INTRADAY_SCANNERS:
            is_on = bool(settings.get(meta.key, meta.default))
            status = "🟢" if is_on else "🔴"
            entry = (
                f"{status} **{meta.label}** (`{meta.schedule}`)\n　└ {meta.description}"
            )
            added_len = len(entry) + (1 if current_chunk else 0)
            if current_chunk and current_len + added_len > 1024:
                chunks.append(current_chunk)
                current_chunk = [entry]
                current_len = len(entry)
            else:
                current_chunk.append(entry)
                current_len += added_len
        if current_chunk:
            chunks.append(current_chunk)

        for idx, chunk in enumerate(chunks, start=1):
            field_name = (
                "📡 盤中背景掃描與監控清單"
                if len(chunks) == 1
                else f"📡 盤中背景掃描與監控清單 ({idx}/{len(chunks)})"
            )
            embed.add_field(
                name=field_name,
                value="\n".join(chunk)[:1024],
                inline=False,
            )
        return embed


class WtiConfigModal(discord.ui.Modal, title="🛢️ WTI 原油價格警報閾值設定"):
    """WTI 油價警報用戶閾值設定 Modal。"""

    upper: discord.ui.TextInput = discord.ui.TextInput(
        label="價格上限 (美元，留空表示不限制)",
        placeholder="例如: 95.00",
        required=False,
        max_length=10,
    )
    lower: discord.ui.TextInput = discord.ui.TextInput(
        label="價格下限 (美元，留空表示不限制)",
        placeholder="例如: 65.00",
        required=False,
        max_length=10,
    )
    pct: discord.ui.TextInput = discord.ui.TextInput(
        label="30 分鐘波動閾值 (%)",
        placeholder="例如: 3.0",
        required=False,
        max_length=10,
    )

    def __init__(self, current: Any) -> None:
        super().__init__()
        if current.upper_price is not None:
            self.upper.default = str(current.upper_price)
        if current.lower_price is not None:
            self.lower.default = str(current.lower_price)
        self.pct.default = str(current.pct_change_threshold)

    async def on_submit(self, interaction: discord.Interaction) -> Any:
        from database.wti_config import WtiAlertConfig, save_wti_config
        from cogs.embed_builders.settings_embeds import (
            create_info_embed,
            create_error_embed,
        )
        from pydantic import ValidationError

        try:
            upper_val = (
                float(self.upper.value.strip()) if self.upper.value.strip() else None
            )
            lower_val = (
                float(self.lower.value.strip()) if self.lower.value.strip() else None
            )
            pct_val = float(self.pct.value.strip()) if self.pct.value.strip() else 3.0

            config = WtiAlertConfig(
                upper_price=upper_val,
                lower_price=lower_val,
                pct_change_threshold=pct_val,
            )
            await save_wti_config(interaction.user.id, config)

            desc_parts: list[str] = [
                f"• 上限價格: `{f'${config.upper_price:.2f}' if config.upper_price is not None else '未設定'}`",
                f"• 下限價格: `{f'${config.lower_price:.2f}' if config.lower_price is not None else '未設定'}`",
                f"• 30分波動: `±{config.pct_change_threshold:.1f}%`",
                "\n💡 當 WTI 期貨 (`CL=F`) 觸發以上條件時，系統將主動發送富含技術指標與關聯股分析的戰術情報卡片。",
            ]

            embed = create_info_embed(
                "WTI 原油價格警報閾值已更新", "\n".join(desc_parts)
            )
            await interaction.response.send_message(embed=embed, ephemeral=True)
        except (ValueError, ValidationError) as e:
            embed = create_error_embed(
                f"請輸入有效的數值格式 (例如 95.00 或 3.0)。\n詳細錯誤: `{e}`",
                title="輸入格式錯誤",
            )
            await interaction.response.send_message(embed=embed, ephemeral=True)
