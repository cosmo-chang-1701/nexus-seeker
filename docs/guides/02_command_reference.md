# 指令參考手冊（Discord 指令與主機端 CLI）

本文件彙整 Nexus Seeker 目前於程式碼中註冊的全部 **53 個 Discord Slash 指令**、**1 個前綴指令（`!sync`）**，以及主機端開發者 CLI 工具 `nexus_core/cli.py` 之完整指令清單與權限說明。

> [!NOTE]
> 所有 Discord 指令定義位於 `nexus_core/cogs/` 目錄下；本頁所列之檔案路徑與行號皆對應當前儲存庫實作。

---

## 目錄

- [1. Discord Slash 指令總覽（共 53 個）](#1-discord-slash-指令總覽共-53-個)
  - [1.1 設定（3）](#11-設定3)
  - [1.2 現貨持倉（4）](#12-現貨持倉4)
  - [1.3 期權部位（5）](#13-期權部位5)
  - [1.4 自選標的（5）](#14-自選標的5)
  - [1.5 分析與量化掃描（8）](#15-分析與量化掃描8)
  - [1.6 期權工具（7）](#16-期權工具7)
  - [1.7 看板與掛單（8）](#17-看板與掛單8)
  - [1.8 對沖與轉倉紀錄（3）](#18-對沖與轉倉紀錄3)
  - [1.9 輿情與預測市場（2）](#19-輿情與預測市場2)
  - [1.10 虛擬交易室 VTR（2）](#110-虛擬交易室-vtr2)
  - [1.11 系統診斷與開發者工具（3）](#111-系統診斷與開發者工具3)
  - [1.12 管理員指令（3）](#112-管理員指令3)
- [2. Discord 前綴指令（共 1 個）](#2-discord-前綴指令共-1-個)
- [3. 主機端開發者 CLI 工具](#3-主機端開發者-cli-工具)
- [4. 相關文件](#4-相關文件)

---

## 1. Discord Slash 指令總覽（共 53 個）

### 1.1 設定（3）

| 指令 | 說明 | 定義位置 |
| :--- | :--- | :--- |
| `/settings` | 開啟帳戶全域參數互動設定面板（風險上限、提領跑道、交易策略、體制風控模式、盤中背景掃描排程等）。**註**：`capital`（總資金）已改為自動計算，無法手動配置，詳見 [`../platform/03_notification_center.md`](../platform/03_notification_center.md)。 | `cogs/terminal/cog.py:67` |
| `/notif_settings` | 開啟通知偏好設定中心（依核心／進階模組與預設情境控管背景定時報告與即時風控警報）。 | `cogs/terminal/cog.py:110` |
| `/wti_config` | 設定 WTI 原油價格警報閾值（上限、下限與 30 分鐘波動百分比）。 | `cogs/terminal/cog.py:118` |

### 1.2 現貨持倉（4）

| 指令 | 主要參數 | 說明 | 定義位置 |
| :--- | :--- | :--- | :--- |
| `/add_holding` | `symbol`、`quantity`、`avg_cost`、`asset_class`、`max_allocation_pct`、`target_allocation_pct`、`acquired_at`、`dynamic_entry_regime`、`buy_and_hold` | 登錄實際現貨持倉（HOLDING）。 | `cogs/terminal/cog.py:333` |
| `/edit_holding` | `symbol`、`quantity`、`avg_cost`、`asset_class`、`max_allocation_pct`、`target_allocation_pct`、`acquired_at`、`dynamic_entry_regime`、`buy_and_hold` | 修改既有現貨持倉參數（數量、成本、核心／衛星分類或配置上限）。 | `cogs/terminal/cog.py:381` |
| `/list_holdings` | — | 列出目前所有現貨持倉、分配比例與即時損益估計。 | `cogs/terminal/cog.py:411` |
| `/remove_holding` | `symbol` | 從資產清單中移除指定的現貨持倉紀錄。 | `cogs/terminal/cog.py:418` |

### 1.3 期權部位（5）

| 指令 | 主要參數 | 說明 | 定義位置 |
| :--- | :--- | :--- | :--- |
| `/add_trade` | `symbol`、`opt_type`、`strike`、`expiry`、`entry_price`、`quantity`、`dynamic_entry_regime` | 將新的選擇權部位加入監控管線。 | `cogs/terminal/cog.py:143` |
| `/edit_trade` | `trade_id`、`strike`、`expiry`、`price`、`quantity`、`category`、`dynamic_entry_regime` | 修改實單交易參數（履約價、到期日、價格、口數或分類）。 | `cogs/terminal/cog.py:184` |
| `/list_trades` | — | 列出目前資料庫中的所有實單期權持倉與未實現損益。 | `cogs/terminal/cog.py:210` |
| `/remove_trade` | `trade_id` | 將指定期權部位從監控管線中移除。 | `cogs/terminal/cog.py:214` |
| `/settle_trade` | `asset_id`、`execution_price` | 將實單期權交易結算轉為現貨持倉（`TRADE -> HOLDING`）。 | `cogs/terminal/cog.py:226` |

### 1.4 自選標的（5）

| 指令 | 主要參數 | 說明 | 定義位置 |
| :--- | :--- | :--- | :--- |
| `/add_watch` | `symbol` | 將標的加入自動化量化監控清單（WATCH），可用逗號或空白分隔一次加入多檔。 | `cogs/terminal/cog.py:242` |
| `/remove_watch` | `symbol` | 將標的從觀察清單中移除，可用逗號或空白分隔一次移除多檔。 | `cogs/terminal/cog.py:252` |
| `/set_watch` | `symbol` | 批次設定觀察清單（WATCH），將現有清單替換為指定標的。 | `cogs/terminal/cog.py:262` |
| `/list_watch` | `sort`、`query` | 列出雷達觀察清單，支援排序、篩選與原地編輯標籤。 | `cogs/terminal/cog.py:277` |
| `/promote_watch` | `symbol`、`opt_type`、`strike`、`expiry`、`price`、`qty` | 將觀察標的提升為實單交易（`WATCH -> TRADE`）。 | `cogs/terminal/cog.py:296` |

### 1.5 分析與量化掃描（8）

| 指令 | 主要參數 | 說明 | 定義位置 |
| :--- | :--- | :--- | :--- |
| `/x` | `symbol`、`scan_type`、`tag`、`squeeze` | 標的分析中心：一站式獲取報價、量化掃描、結構指標與情緒分析；支援多標的逗號查詢與分頁檢視。 | `cogs/unified_terminal/cog.py:66` |
| `/market` | — | 市場情報中心：檢視總經日曆、預測市場與高波動標的。 | `cogs/unified_terminal/cog.py:262` |
| `/calendar` | — | 顯示當月份重要總經事件與觀察清單之個股財報排程。 | `cogs/calendar.py:100` |
| `/fa` | `symbol` | 查詢標的資產之基本面事件、治理閘門與全景估值雷達。 | `cogs/fundamental_terminal.py:782` |
| `/quote` | `symbol` | 獲取標的即時報價（Finnhub）。 | `cogs/intelligence.py:193` |
| `/verify_thesis` | `symbol`、`news_context` | 動態轉倉引擎：透過 LLM 手動驗證基本面假設是否破滅。 | `cogs/terminal/cog.py:513` |
| `/scan` | `symbol` | 手動執行量化掃描與 What-if 曝險模擬。 | `cogs/terminal/cog.py:430` |
| `/transition_sim` | `symbol`、`current_option_pnl`、`target_cc_strike`、`target_cc_premium` | 模擬投機部位向 Core Equity／Covered Call 演進之路徑與收益。 | `cogs/terminal/cog.py:443` |

### 1.6 期權工具（7）

| 指令 | 主要參數 | 說明 | 定義位置 |
| :--- | :--- | :--- | :--- |
| `/event_impact` | `symbol`、`vol_move` | 針對特定即時事件進行 Greeks（Delta、Vega）的 What-if 模擬。 | `cogs/calendar.py:187` |
| `/cc_recovery` | `symbol` | 篩選並顯示最適價外 Covered Call 合約（DTE 30–50、Delta < 0.15、Yield >= 10%）。 | `cogs/cc_recovery.py:27` |
| `/iv_rank` | — | 掃描觀察清單中具備高 IV Rank 或接近財報之標的。 | `cogs/calendar.py:148` |
| `/iv_scan` | — | 立即對呼叫者自己的觀察清單執行 IV 掃描（手動檢視，不推播）。 | `cogs/trading/scanner_commands.py:70` |
| `/skew_scan` | `symbol` | 執行期權偏斜（Skew）與市場情緒掃描。 | `cogs/sentiment.py:33` |
| `/max_pain` | `symbol`、`expiry` | 計算特定標的與到期日之最大痛點（Max Pain）。 | `cogs/sentiment.py:80` |
| `/ddp_scan` | — | 立即對觀察清單執行 Davis Double Play（DDP）估值掃描。 | `cogs/trading/scanner_commands.py:34` |

### 1.7 看板與掛單（8）

| 指令 | 主要參數 | 說明 | 定義位置 |
| :--- | :--- | :--- | :--- |
| `/dash` | — | 交易員看板：一站式監控持倉、提領跑道與 VTR 績效。 | `cogs/unified_terminal/cog.py:209` |
| `/stress_test` | — | 執行 GTC 掛單現金赤字壓力測試（Worst-Case Stress Test）。 | `cogs/unified_terminal/cog.py:298` |
| `/order_panel` | — | 喚起交易委託單互動設定面板。 | `cogs/order_ui.py:39` |
| `/add_order` | `symbol`、`quantity`、`order_type`、`side`、`validity`、`price`、`stop_price` | 直接新增待成交交易委託單（未填價格時自動套用遙測定價）。 | `cogs/order_ui.py:302` |
| `/edit_order` | `order_id`、`symbol`、`quantity`、`order_type`、`validity`、`side`、`price`、`stop_price` | 編輯指定的待成交委託單。 | `cogs/order_ui.py:517` |
| `/remove_order` | `order_id` | 取消指定的待成交委託單。 | `cogs/order_ui.py:450` |
| `/list_orders` | `symbol`、`order_type`、`side`、`validity`、`condition` | 列出目前所有活躍的待成交委託單（支援條件篩選）。 | `cogs/order_ui.py:93` |
| `/telemetry_alert` | — | 喚起半小時心跳遙測價格偏離警報（含即時對齊防線）。 | `cogs/order_ui.py:195` |

### 1.8 對沖與轉倉紀錄（3）

| 指令 | 主要參數 | 說明 | 定義位置 |
| :--- | :--- | :--- | :--- |
| `/hedge_list` | — | 查看最近的對沖警報與執行狀態。 | `cogs/hedging.py:100` |
| `/settle_hedge` | `alert_id`、`actual_qty` | 確認並記錄已執行的對沖操作。 | `cogs/hedging.py:31` |
| `/rollover_history` | — | 查看動態轉倉引擎近期產生的建議紀錄與推播狀態。 | `cogs/terminal/cog.py:528` |

### 1.9 輿情與預測市場（2）

| 指令 | 主要參數 | 說明 | 定義位置 |
| :--- | :--- | :--- | :--- |
| `/scan_news` | `symbol`、`limit` | 掃描特定標的之最新官方新聞。 | `cogs/intelligence.py:173` |
| `/poly_list` | `query` | 顯示或搜尋 Polymarket 預測市場活躍清單。 | `cogs/intelligence.py:36` |

### 1.10 虛擬交易室 VTR（2）

| 指令 | 說明 | 定義位置 |
| :--- | :--- | :--- |
| `/vtr_stats` | 檢視虛擬交易室（Virtual Trading Room）的績效統計與對沖歸因。 | `cogs/terminal/cog.py:462` |
| `/vtr_list` | 列出虛擬交易室中的所有持倉與歷史紀錄。 | `cogs/terminal/cog.py:468` |

### 1.11 系統診斷與開發者工具（3）

| 指令 | 權限狀態 | 說明 | 定義位置 |
| :--- | :--- | :--- | :--- |
| `/sys_health` | **已強制檢查 `DISCORD_ADMIN_USER_ID`（未設定／`0` 時 fail-closed）** | 描述標示為 `[Hidden]`，用於檢查主節點與邊緣節點之系統資源、記憶體健康度與快取狀態（輸出為 `ephemeral=True`）。實作 `sys_health_impl`（`cogs/terminal/system.py:14`）於執行 `defer` 前驗證 `DISCORD_ADMIN_USER_ID`（未設定或為 `0` 時預設拒絕），非管理員將直接回傳 `ephemeral=True` 權限錯誤。 | `cogs/terminal/cog.py:478` |
| `/poly_status` | 未檢查 `DISCORD_ADMIN_USER_ID` | `[開發者]` 查看 Polymarket WebSocket 連線狀態。 | `cogs/intelligence.py:84` |
| `/test_risk_ui` | 未檢查 `DISCORD_ADMIN_USER_ID` | `[開發者]` 以模擬資料（LMND）渲染高風險掃描視覺成果。 | `cogs/intelligence.py:99` |

### 1.12 管理員指令（3）

下列指令均檢查 `interaction.user.id == DISCORD_ADMIN_USER_ID`：

| 指令 | 主要參數 | 說明 | 定義位置 |
| :--- | :--- | :--- | :--- |
| `/force_macro_update` | — | `[Admin]` 立即手動更新大盤總經數據（GEX、日曆、FedWatch、CPI 等）。 | `cogs/trading/admin_commands.py:204` |
| `/force_scan` | — | `[Admin]` 立即手動執行全站掃描（不論開盤時間；follower 實例將略過執行）。 | `cogs/trading/admin_commands.py:109` |
| `/force_after_report` | `dry_run`（預設 `True`） | `[Admin]` 立即手動執行盤後結算報告；`dry_run=True` 時僅計算與建構，不發送 DM。 | `cogs/trading/admin_commands.py:153` |

---

## 2. Discord 前綴指令（共 1 個）

受 `DISCORD_ADMIN_USER_ID` 權限控管：

| 指令 | 用法 | 說明 | 定義位置 |
| :--- | :--- | :--- | :--- |
| `!sync` | `!sync` | 全局同步 Slash 指令至 Discord。 | `cogs/trading/admin_commands.py:34` |
| `!sync` | `!sync guild` 或 `!sync ~` | 複製全局指令並同步至當前伺服器（Guild）。 | `cogs/trading/admin_commands.py:34` |
| `!sync` | `!sync clear` | 清除當前伺服器專屬指令並同步。 | `cogs/trading/admin_commands.py:34` |

---

## 3. 主機端開發者 CLI 工具

`nexus_core/cli.py` 提供基於 Click 與 Rich 的終端管理工具，供管理員與開發者在主機端直接查詢資料或觸發掃描。

**全域選項**：
- `--user-id <ID>`：指定操作目標使用者 ID（預設為 `config.DISCORD_ADMIN_USER_ID`）。
- `--db <PATH>`：指定 SQLite 資料庫檔案路徑（覆寫 `NEXUS_DB_NAME`）。

| 指令群組 | 子指令 | 參數／選項 | 說明 |
| :--- | :--- | :--- | :--- |
| `sys` | `health` | — | 檢查系統健康度與當前市場狀態（VIX、SPY 報價）。 |
| `sys` | `settings` | `--capital`、`--risk-limit`、`--alert-mode` | 查看或更新帳戶設定（註：CLI 保留 `--capital` 選項，Discord `/settings` 面板之 `capital` 已改為自動計算）。 |
| `watch` | `add` | `<SYMBOL>` | 將標的加入觀察清單。 |
| `watch` | `list` | — | 列出指定使用者的觀察清單與 AI 分析開關。 |
| `watch` | `remove` | `<SYMBOL>` | 從觀察清單移除標的。 |
| `pf` | `pnl` | — | 計算並顯示持倉未實現損益表。 |
| `pf` | `runway` | — | 顯示提領跑道（壓力重演摘要）。 |
| `mkt` | `quote` | `<SYMBOL>` | 查詢標的即時報價。 |
| `mkt` | `ddp` | — | 對全站觀察清單執行 DDP 掃描。 |
| `mkt` | `skew` | `<SYMBOL>` | 執行指定標的之期權偏斜（Skew）掃描。 |
| `mkt` | `watchlist_check` | — | 輸出觀察清單監控與 SDDM 風控報告（ANSI 終端格式）。 |
| `admin` | `force-scan` | — | 立即執行全站觀察清單 DDP 強制掃描。 |
| `admin` | `force-macro-update` | — | 立即強制刷新大盤與總經數據（含 VTS 與核心指標）。 |

執行範例（於 `nexus_core/` 目錄下）：

```bash
python cli.py sys health
python cli.py pf pnl
python cli.py mkt quote SPY
python cli.py admin force-macro-update
```

---

## 4. 相關文件

- [`../platform/03_notification_center.md`](../platform/03_notification_center.md)：`/settings` 與 `/notif_settings` 參數分離、通知頻道與預設情境規格。
- [`03_development_and_worktree.md`](03_development_and_worktree.md)：Docker 測試、型別檢查、文件驗證與 Git Worktree 工作流指南。
