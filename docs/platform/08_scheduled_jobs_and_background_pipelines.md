# 背景排程與系統自動化管線規格書

## 1. 系統架構與設計哲學

Nexus Seeker 作為 24/7 全年無休運行的 Discord 美股期權量化風控系統，核心依賴精確協同的背景自動化管線。在極度受限的雲端 VPS（1GB–2GB RAM）環境下，為確保系統穩定性並徹底杜絕外部 API 限速與資料庫爭用，背景任務遵循以下核心設計原則：

1. **Leader 實例隔離（Leader-Only Execution）**：
   在藍綠部署（Blue-Green Deployment）或多容器環境中，同一份 SQLite 資料庫可能會被新舊兩個容器同時掛載。所有涉及定時推播、外部市場資料抓取與歷史資料回填的排程任務，均嚴格透過 `bot._is_leader_instance is True` 守衛保護。非 Leader 實例僅維持唯讀閘道與互動監聽，絕不觸發背景任務，杜絕重複推播與網路資源浪費。
2. **低記憶體 VPS 熔斷守衛（`is_memory_safe()` 85% RAM Gate）**：
   重型計算排程（如 `regime_outcome_labeler`、`pre_market_risk_monitor`、LLM 分析師報告）在執行任何高負載邏輯前，必須先呼叫 `is_memory_safe()` 判定當前主機實體記憶體水位。若記憶體佔用率超過 85%，任務立即記錄警告並主動跳過或執行降級回退，防止引發 Linux OOM Killer 導致 Bot 程序終止。
3. **統一美東時區與美股 23/5 交易時段模型（`US/Eastern` & `market_time.py`）**：
   美股市場運作嚴格依循美東時區（`America/New_York`），全系統定時任務自動處理夏令時間（EDT, UTC-4）與冬令時間（EST, UTC-5）切換，並依 `market_time.get_equity_session()` 劃分為六大 23/5 狀態：
   - `OVERNIGHT`（夜盤）：交易日 `00:00–03:00 ET`，以及前一日 `20:00–24:00 ET` 且隔日為 NYSE 交易日（含週日 `20:00 ET` 開盤）。跨午夜夜盤透過 `get_23x5_session_date()` 將 `>= 20:00 ET` 且隔日開市之時間戳歸屬至隔日交易日，避免去重鍵與 K 棒被拆為兩日。
   - `MAINTENANCE`（每日結算維護空窗）：交易日 `03:00–04:00 ET`。所有 23/5 市場輪詢暫停，供資料庫離峰清理、WAL Checkpoint 與標註作業運行。
   - `PRE_MARKET`（盤前）：交易日 `04:00 ET` 至 `market_open`（不含）。
   - `REGULAR`（常規盤，RTH）：交易日 `market_open` 至 `market_close`（`09:30–16:00 ET`，半日市至 `13:00 ET`）。所有期權鏈、GEX、轉倉狀態機與串流服務僅在此時段運行。
   - `AFTER_HOURS`（盤後延長）：交易日收盤後至 `min(market_close + 4h, 20:00 ET)`（一般日 `16:00–20:00 ET`，半日市 `13:00–17:00 ET`）。
   - `CLOSED`（休市）：週五 `20:00 ET` 至週日 `20:00 ET`、國定休市日及半日市 `17:00–20:00 ET`。
   `is_equity_23x5_open()` 在上述四個活躍時段（`OVERNIGHT`、`PRE_MARKET`、`REGULAR`、`AFTER_HOURS`）為真；期貨（如 WTI `CL=F`）依各自交易所時鐘運作並對齊 `03:00–04:00 ET` 靜默維護空窗；固定時刻任務依各自定義之平日或 NYSE 交易日行事曆執行。
4. **共享記憶體錯開調度（Staggered Cache-Aside Pattern）**：
   盤中監控任務透過時間交錯（Staggering）避免併發高峰。例如投組風控排程精確落後於大盤掃描排程 5 分鐘，直接消費後者產出之記憶體快取，實現「零額外 API 請求」的即時投組風控。
5. **盤中背景掃描排程開關與早停門控（Per-User Intraday Scanner Toggles & Early-Skip Gate）**：
   使用者可於 `/settings` 的 `🛰️ 盤中背景掃描排程` 子面板（`IntradayScannersSelectView`）獨立啟閉 10 項盤中背景掃描排程（定義於 `database/intraday_scanner_registry.py` 之 `IntradayScannerKey`，預設全開 `True`；儲存於 `user_intraday_scanner_settings` 資料表，遷移 `v109`，具備 60 秒 TTL 快取 CRUD `database/intraday_scanners.py`）。所有盤中排程統一透過 `services/intraday_scanner_gate.py`（`should_skip_scanner_cycle`、`filter_scanner_users`、`is_scanner_enabled`、`filter_edge_sync_users`）於抓取外部報價、期權鏈或 GEX 之前先過濾啟用使用者；若全體註冊使用者皆已關閉對應排程，任務直接早停跳過（Early-Skip），維持零外部 API 呼叫與零無謂計算（與 `/notif_settings` 僅關閉私訊送達不同）。

---

## 2. 24 小時全景排程時間軸矩陣

系統每日排程依照 `US/Eastern` 市場時鐘嚴格編排，區分為 **23/5 連續監控（含 RTH／延長時段分流）**、**期貨 23/5 監控**、**RTH 專屬期權／GEX 管線** 與 **固定時刻離峰／盤前／盤後結算任務**：

### 2.1 23/5 與 RTH 執行邊界總覽

| 執行分類 | 時段門控與涵蓋範圍 | 涵蓋任務／元件 | 設計約束 |
| :--- | :--- | :--- | :--- |
| **美股 23/5（RTH 與延長分流）** | `is_market_open()`（RTH）或 `is_equity_23x5_open()`（`OVERNIGHT` 20:00–03:00 含週日 20:00、`PRE_MARKET` 04:00–09:30、`AFTER_HOURS` 16:00–20:00／半日市 13:00–17:00；排除 `MAINTENANCE` 03:00–04:00 與 `CLOSED`） | `dynamic_market_scanner`、`monitor_real_portfolio_task`、`monitor_order_telemetry_alignment_task` | RTH 執行完整期權／GEX／串流與全部委託；延長／夜盤僅執行總經快取與尾部預警、現貨下行回撤監控及效期相符委託遙測，不觸及期權鏈或 GEX 計算；跨午夜夜盤一律以 `get_23x5_session_date()` 錨定交易日去重。 |
| **期貨 23/5（含維護靜默）** | CME 交易時段（週五 17:00–週日 18:00 及週一至週四 17:00–18:00 休市）；`03:00–04:00 ET` 靜默僅刷新快取 | `wti_oil_monitor` | 獨立於美股行事曆；靜默窗對齊 `MAINTENANCE`（03:00–04:00 ET），以 `get_23x5_session_date()` 去重。 |
| **RTH 專屬（限常規盤）** | `is_market_open()`（或收盤後 15 分鐘定案窗） | `IntradayScanPipeline`（含 `_run_wall_break_fast_loop`）、`monitor_vtr_task`、`push_engine_dry_run`（含 Tier 1／第 0 段探針／RS 龍頭零股／通道 4、追蹤持倉出場與 OpEx 視窗）、`AlpacaStreamService`、edge GEX／期權輪詢 | 美股期權無夜盤報價且 OCC 每日重置 OI，嚴禁於延長／夜盤執行期權與 GEX 掃描或串流聚合。 |
| **固定時刻與事件時鐘** | 指定美東時刻／視窗（`03:00`、`03:30`、`08:00`、`08:45`、`09:00`、`16:15`、收盤後、週五 `17:05`、`fundamental_pipeline_clock`） | 離峰清理維護、前向標註、SEC 掃描與同步、盤前預熱與分析師簡報、盤後結算與估值管線 | 各自依每日／平日／NYSE 交易日觸發；`03:00` 與 `03:30` 固定落於 `MAINTENANCE` 維護空窗內。 |
| **分鐘 tick 排程引擎（LIVE，只建議不下單）** | `tasks.loop(minutes=1)`；僅 Leader、僅 NYSE 交易日，依美東時刻分階段 | `CcCloseSchedulerCog`、`Minus3xLiveSchedulerCog` | 兩者皆無環境變數功能旗標；分別受 `/settings` 之 `cc_close_scheduler`／`minus3x_live_scheduler` 盤中掃描開關門控，且 `Minus3xLiveSchedulerCog` 僅於 Leader、通過 `is_memory_safe()` 且為 NYSE 交易日時動作，推播受 `/notif_settings` 之 `push_engine_p0_risk` 控制。節點與行為見 §2.2 對應列。 |

### 2.2 24 小時全景排程時間軸矩陣

| 時間 (美東 ET) | 任務識別名稱 | 核心模組與入口 | 執行頻率與條件 | 核心職責與下游影響 |
| :--- | :--- | :--- | :--- | :--- |
| **03:00–04:00** *(每日 `MAINTENANCE` 空窗)* | `kv_cache_dedup_purge`（`03:00`）與 `regime_outcome_labeler`（`03:30`） | `cogs/trading/scheduler.py`、`services/regime_outcome_labeler.py` | 每日離峰維護空窗（非交易日亦執行；皆具 Leader-Only；`03:30` 另具 85% RAM 守衛） | **03:00 離峰維護**：<br/>1. 刪除 `kv_cache` 逾 3 日單日去重標記，並清除逾 30 日未更新的 `company_profile_`／`etf_flag_` 持久化列；<br/>2. 清理 `uoa_history` 逾 10 交易日異常大單；<br/>3. 歸檔過期持倉與委託；<br/>4. 清理 `sentiment_history`（60 日）與 `sentiment_daily_canonical`（260 日）；<br/>5. 執行 SQLite WAL Checkpoint 與 `PRAGMA optimize`；<br/>6. `purge_stale_wall_break()` 清理 `wall_anchor`（14 日）與 `wall_break_events`（180 日）；<br/>7. `expire_stale_pending_t1_events()` 把事件日早於 7 個日曆日、仍未結算的 `CLOSE_BEYOND` 牆突破事件標為 `EXPIRED`（見 [`07_wall_break_verification.md`](../microstructure/07_wall_break_verification.md) §2.6）；<br/>8. `purge_stale_dry_run_log()` 刪除 `push_engine_dry_run_log` 交易日早於 90 天前的列。<br/>**03:30 前向標註**：<br/>1. 為 `regime_evaluation_log` 滿 5 交易日紀錄回填前向報酬標籤；<br/>2. 執行 `run_dispatch_outcome_labeling` 計算 20/60 交易日反事實報酬。 |
| **08:00** | `fundamental_filing_scan` | `cogs/trading/fundamental_filing_monitor.py` | 僅美股交易日 | 針對持倉標的掃描最新 SEC 10-K / 10-Q / 8-K 申報，以 `fundamental_scan_state` 游標去重，驅動動態轉倉情境 7（僅通知，無平倉指令）。 |
| **08:45** | `pre_market_risk_monitor` | `cogs/trading/pre_market.py` | 僅美股交易日（開盤前 45 分） | 1. 錯開預熱：量化指標、IV 位階、最大痛點、Gamma 擠壓指標；<br/>2. 補償前一日若遺漏之情緒歷史快照；<br/>3. 預熱每位使用者的投組模擬年化日報酬率序列；<br/>4. 於 NYSE 交易日且 `is_memory_safe()` 通過（避開 `03:00–04:00 ET` 維護窗）時無條件呼叫 `run_preopen_sto_oi_verification`（`cogs/trading/push_engine_dry_run.py`）執行 STO 階段 2b 盤前 OI 增量驗證，更新 `push_engine_sto_caps` 中 `PENDING_NEXT_DAY_OI` 為 `CONFIRMED_HARD_CAP` 或 `CLEARED`。 |
| **09:00** | `pre_market_loop` | `cogs/analyst_agent.py` | 僅美股交易日（開盤前 30 分） | Analyst Agent 盤前速報：整合前日盤後與當晨最新宏觀數據、財報評估與盤前波動預期。 |
| **23/5 每 15 分鐘**<br/>*(:00, :15, :30, :45；`REGULAR` 含期權／edge 同步)* | `dynamic_market_scanner` | `cogs/trading/scheduler.py` | 美股 23/5 活躍時段（`OVERNIGHT`、`PRE_MARKET`、`REGULAR`、`AFTER_HOURS`；`MAINTENANCE` 03:00–04:00 與 `CLOSED` 跳過；Leader-Only，85% RAM 守衛；先以 `should_skip_scanner_cycle("market_macro_ddp")` 門控） | 1. **開關早停與 Edge 同步獨立放行**：若全體使用者皆關閉 `market_macro_ddp`，本輪略過總經抓價、VIX 黑天鵝與 DDP 掃描，惟常規盤（RTH）仍會呼叫 `_sync_edge_watchlist()`，確保其餘依賴邊緣節點的掃描器（`EDGE_DEPENDENT_SCANNER_KEYS`）不致斷訊；<br/>2. **全 23/5 活躍時段**：更新總經快取（SPX／VIX／US10Y／WTI／VTS）與 VIX 黑天鵝警報（`defense_macro_tail_risk`，以 `filter_scanner_users(..., "market_macro_ddp")` 過濾並以 `get_23x5_session_date()` 去重，旗標 `macro_tail_risk_alert_{uid}_{日期}` 由 `notify(dedup_key=...)` 於實際入列後才寫入）；<br/>3. **僅 `REGULAR` 常規盤（RTH）**：抓取 SPY GEX（`fetch_core_macro_metrics`）、執行 `_sync_edge_watchlist()` 同步已開啟邊緣依賴排程使用者之自選與持倉清單給 edge，以及 `MarketScanCog` 的 **DDP 掃描**（先於 `run_ddp_scan` 前以 `is_scanner_enabled(uid, "market_macro_ddp")` 與 `alpha_market_signals` 預過濾收件人與標的，無人可收的標的直接略過；`alpha_market_signals` 每位使用者每標的每財季每等級一次，紅燈鎖定與逃生閥封鎖改在推播分流時套用（啟動級降標為 🔒 卡）；自選高 IV 自動推播、NRO 期權掃描、廉價期權、執行決策與 Re-hedge 推播已移除；PSQ 戰情分支已退役）。自選雷達推播（`heartbeat_watchlist`）與市場情境事件（`intel_market_scenario`）已移除，本任務**不再**寫入 `bot._latest_radar_data_cache`。 |
| **23/5 每 30 分鐘**<br/>*(未對齊整點)* | `monitor_order_telemetry_alignment_task` | `cogs/trading/telemetry.py` | 美股 23/5 活躍時段每 30 分鐘（`tasks.loop(minutes=30)`，Leader-Only，85% RAM 守衛；`MAINTENANCE` 與 `CLOSED` 跳過；受 `order_telemetry` 開關控制） | 在呼叫 `collect_macro_event_dates()` 與組裝遙測前，先以 `filter_scanner_users(..., "order_telemetry")` 及 `telemetry_orders` 頻道開關過濾有效使用者，無人符合即直接早停。依 23/5 時段與委託效期過濾並推播至 `telemetry_orders`（排除賣單，簽章去重採 `get_23x5_session_date()`）：`REGULAR` 評估全部買單；`PRE_MARKET`／`AFTER_HOURS` 僅評估 `EXT_DAY`／`GTC_90`；`OVERNIGHT` 僅評估 `NIGHT`／`GTC_90`。非 `REGULAR` 時段以 `include_extended=True` 取得延長報價與 `prepost=True` 歷史後備。 |
| **23/5 每 15 分鐘**<br/>*(:05, :20, :35, :50；RTH 完整審計／延長現貨回撤)* | `monitor_real_portfolio_task` | `cogs/trading/portfolio_monitor.py` | 美股 23/5 活躍時段每 15 分鐘（精確錯開 5 分；`MAINTENANCE` 與 `CLOSED` 跳過；Leader-Only，85% RAM 守衛；先以 `should_skip_scanner_cycle("portfolio_risk_monitor")` 門控） | 1. **開關早停與抓取前過濾**：全體使用者關閉 `portfolio_risk_monitor` 時整輪跳過；RTH 內之 `audit_real_portfolio_risk`、轉倉候選持股／期權收集、`SHORT_ENTRY` 策略清單、`mdd_guard_service.run_mdd_intraday_checks`，以及延長時段 `_run_extended_hours_downside_monitor`／`run_intraday_downside_checks` 均於抓取報價／GEX／期權前先以 `filter_scanner_users(..., "portfolio_risk_monitor")` 過濾使用者；<br/>2. **僅 `REGULAR` 常規盤（RTH）**：執行完整真實投組風險審計——**先於本輪所有開倉類推播（CC 解套與動態轉倉迴圈）之前呼叫 `mdd_guard_service.run_mdd_intraday_checks(bot, extract_mdd_quotes(radar_cache_map))`**，確保盤中觸發紅燈的同一輪即攔下開倉推播（僅進入黃／紅燈，不在盤中解除或再武裝）；接著評估投組 Greeks、DITM 鎖利、Gamma Fragility、下行回撤階梯（10%/15%/20%）與重新武裝狀態，以及動態轉倉（紅燈期間攔截開倉／加碼／反向 ETF 買入，放行出場資金一律轉 `BOXX`；持倉 radar 因共享快取無寫入端而走 `_fetch_sym_radar_data_slow`）；<br/>3. **23/5 延長／夜盤（`PRE_MARKET`、`AFTER_HOURS`、`OVERNIGHT`）**：僅執行輕量現貨下行監控（`_run_extended_hours_downside_monitor`），以已過濾使用者之盤前快取報酬序列與 `get_quote(..., include_extended=True)` 評估回撤，不觸及期權／GEX／轉倉引擎。 |
| **僅 RTH 每 30 分鐘**<br/>*(RTH-Only)* | `monitor_vtr_task` | `cogs/trading/portfolio_monitor.py` | 僅美股常規盤（`is_market_open()`，Leader-Only；先以 `should_skip_scanner_cycle("vtr_monitor")` 門控） | 虛擬交易室（VTR）盤中 30 分鐘靜默持倉管理（`TradingService.manage_vtr_positions()` → `GhostTrader.manage_virtual_positions()`：管理虛擬持倉並執行虛擬轉倉）；`GhostTrader._is_trade_user_enabled()` 逐筆嚴格檢驗使用者必須同時開啟 `vtr_monitor` 盤中開關與帳戶設定 `enable_vtr`（且 `load_failed` 為否）才執行評估；不推播任何 DM，績效由終端介面（`/vtr_stats`、`/vtr_list`）按需查詢。NRO 掃描已移除，因此不再有新的 VTR 進場。 |
| **交易日每分鐘**<br/>*(預掃 15:50／掃描 16:15–20:00／次日提醒 09:55–10:00／執行 10:00–10:15／逾期 10:15)* | `CcCloseSchedulerCog` | `cogs/trading/cc_close_scheduler.py` | 每分鐘 `tasks.loop(minutes=1)`（Leader-Only；僅 NYSE 交易日執行；時間判斷一律美東 ET，依實際收盤時間推算半日市；受 `cc_close_scheduler` 開關控制） | **Covered Call 次交易日硬性全額平倉排程（LIVE，只建議不下單）**：1. 收盤前 10 分（常規 15:50 ET）預掃一次、收盤後 15 分（常規 16:15 ET）起於抓價前先以 `filter_scanner_users(..., "cc_close_scheduler")` 過濾持倉使用者，再掃描 `get_trade_positions_strict()` 中所有短 Call，凡符合「獲利 ≥ 50%、DTE ≤ 14、距財報 ≤ 48 小時」任一條件即寫入 `push_engine_scheduled_actions`（`MODE_LIVE`、`ACTION_CC_CLOSE`），排入次一交易日；盤後若部位讀取失敗或任一短 Call 缺 `MID` 報價，不算完成並每分鐘重試至 20:00 ET；同日後續掃描出現新觸發種類時併入當日已排的 `PENDING` 列（每類條件只留一行、取最新數字；本次沒有獲利行時沿用既有獲利行與價格），併入時讀取失敗則下一分鐘重試；2. 次交易日 **09:55–10:00 ET**（`REMINDER` 視窗）與 **10:00–10:15 ET**（`EXECUTION` 視窗）派發前先以 `is_scanner_enabled(action.user_id, "cc_close_scheduler")` 檢查，關閉則該輪略過不推播（不誤標取消）；重核仍為短部位後分別經 `trim_covered_call` 推播 `⏰ [P0 預告]`（`cc_close_remind_`，`REMINDED`）與 `🔴 [P0 執行]`（`cc_close_exec_`，附重掛 `STOP MARKET` 紅字，`EXECUTED`）；已不在持倉者改 `CANCELLED`；3. **10:15 ET 起**（`EXPIRED` 視窗）仍為 `PENDING`/`REMINDED` 者標記 `CANCELLED`；執行日早於今日仍未結案的殘留列（臨時休市、整日停機）也在下一個交易日的此階段標記 `CANCELLED`、不推播。 |
| **交易日每分鐘**<br/>*(尾盤核心 15:30–15:45／收盤後驗證 16:15–16:30（半日市 12:30–12:45／13:15–13:30）；次日提醒 09:55–10:00／執行 10:00–10:20 ET；寬限後逾期（09:55 ET 之後才推）；每個交易日 09:55 ET 之後檢查前一交易日)* | `Minus3xLiveSchedulerCog` | `cogs/trading/minus3x_live_scheduler.py` | 每分鐘 `tasks.loop(minutes=1)`（Leader-Only、`is_memory_safe()` 守衛、僅 NYSE 交易日；**無環境變數功能旗標**，掃描受 `/settings` 之 `minus3x_live_scheduler` 門控，推播受 `/notif_settings` 之 `push_engine_p0_risk` 控制；時間判斷一律美東 ET） | **推播引擎 −3x 無條件清倉實推（LIVE，只建議不下單）**：`_all_user_ids()` 以 `filter_scanner_users(ids, "minus3x_live_scheduler")` 過濾啟用使用者（全體關閉時回傳空清單 `[]` 早停，資料庫讀取失敗或清單為空仍回傳 `None` 維持 fail-closed 重試），且 `_handle_one()` 派發前再以 `is_scanner_enabled(action.user_id, "minus3x_live_scheduler")` 檢查。1. 尾盤核心與收盤後 15 分兩個評估視窗（各 15 分鐘，半日市 12:30／13:15 起），對每位使用者「股數嚴格讀取為已知正值」的 SQQQ／SPXU／SOXS 呼叫 `evaluate_minus3x_liquidation`；股數為負（空頭部位）視為未持有多頭、靜默略過；觸發者寫入 `push_engine_scheduled_actions`（`MODE_LIVE`、`ACTION_MINUS3X_LIQUIDATE`，次一交易日）並經 `push_engine_p0_risk` 推一張 P0 卡（`push_live_minus3x_p0_`，`dedup_key` 冪等）；排程已寫入但推播失敗時，同日仍 `PENDING` 的列於視窗內下一輪補推；盤後視窗因股數未知、評估輸入缺失或卡片被拒而改走缺失卡路徑，或當日漏跑補送遇到尚無明確結果的標的時，若當日已有清倉排程且該列仍 `PENDING`、執行日未到，則不送缺失卡，改以原去重鍵補推 P0 卡；評估視窗內永久狀態讀取失敗時照常評估但不記完成、下一分鐘重試；2. 股數未知（缺值、NaN、非數值）或評估輸入（VTS、SPY、Gamma Flip、日線動能、持有日數）缺失／NaN 時**不排程**，改於盤後視窗（尾盤只靜默重試）經 `push_engine_p0_risk` 推一張「資料缺失，無法判定 −3x 出場」說明卡（`push_live_minus3x_gap_`，每使用者／標的／日一張）；3. 漏跑補送：完成旗標與逐「使用者／標的」結果存於永久 kv 鍵 `minus3x_live_state`（非 `push_live_` 前綴，不受 3 日去重清理影響，跨週末與連假仍在）。當日收盤後 30 分仍未完成者，下一個合格 tick 補送；另於每個交易日 09:55 ET 之後的第一個合格 tick 檢查**前一個 NYSE 交易日**（涵蓋跨午夜停機、週末、連假），只回看到「首次啟用日」（首個合格 tick 記錄；啟用前不算漏跑）；歷史相容欄位 `disabled` 於首個合格 tick 重置為當日並清除（沒有此標記的真實停機仍補送缺失卡）；永久狀態結構損毀時重建（保留可解析的首次啟用日、`disabled` 與可解析的逐日完成紀錄）；已知限制：尾盤評估完成即視為整日完成，漏掉盤後視窗時尾盤後才出現的觸發要到次日尾盤才看到；補送卡只送給當日沒有明確結果（未評估、未排程清倉、未收缺失卡）的持有 −3x 使用者／標的，單一使用者持續失敗不連累其他人；狀態或持倉讀取失敗則不送、下一分鐘重試；4. 次交易日 **09:55 ET** 推預執行提醒（`push_live_minus3x_remind_`，`PENDING→REMINDED`）；5. **10:00 ET** 起重新嚴格確認仍持有後推執行卡（`push_live_minus3x_exec_`，改 `EXECUTED`；清倉屬出場，不占每日熔斷額度）；持倉讀取失敗或股數未知不動狀態、寬限（至 10:20 ET）內每分鐘重試；確定已不持有改 `CANCELLED`（只記 log、不推播）；6. 10:20 ET 後仍為 `PENDING`／`REMINDED`、且執行日在回看窗（7 個日曆日）內者，於 **09:55 ET 之後**推一張逾期 P0 卡（`push_live_minus3x_overdue_`）後改 `EXECUTED`（不計入熔斷），確定已不持有者改 `CANCELLED`，持倉未知不當成未持有；執行日早於回看窗的殘留列（不分年齡、全部掃描）不推播，逐筆標 `CANCELLED` 並記 log，確保每筆未結案列都走到終態；7. `push_engine_p0_risk` 頻道關閉改 `CANCELLED`、不推播；`notify()` 回 False（已送過）狀態仍前進；送出前與更新狀態前皆重新確認 leader；使用者清單、持倉、排程讀取失敗整輪略過重試。開啟 `push_engine_p0_risk` 且存在未結案 LIVE 清倉排程時，舊版 `REGIME_HEDGE` 略過體制避險；只有執行日在前一交易日起的未結案列才會使體制避險回傳空。 |
| **僅 RTH 09:30–16:03**<br/>*(:03, :18, :33, :48；含收盤後 16:03／半日市 13:03)* | `IntradayScanPipeline._run_wall_break_fast_loop` | `market_analysis/intraday_pipeline/pipeline.py` | **僅 RTH 與收盤後 15 分鐘窗**（對齊 15m K 收盤，與 :05 持倉監控、:10/:40 深度掃描錯開；以 `filter_scanner_users(..., "intraday_watchlist_pipeline")` 門控） | GEX 牆突破／跌破快速偵測（僅寫庫不推播）：先過濾開啟 `intraday_watchlist_pipeline` 之使用者（無人啟用即略過）；收盤後 16:03 補跑一輪以涵蓋 15:45 收盤棒（`is_within_post_close_window()`，16:18 起不跑；深度掃描不補跑）；用深度掃描快取的評估重跑偵測（`detect_only`，不寫錨點、不做 T+1、不新增期權鏈抓取）；leader 限定、`is_memory_safe()` 閘門、深度掃描進行中略過；開關 `WALL_BREAK_FAST_PASS_ENABLED`。 |
| **僅 RTH 09:30–16:00**<br/>*(:10, :40)* | `IntradayScanPipeline` | `market_analysis/intraday_pipeline/pipeline.py` | **僅 RTH** 每 30 分鐘，對齊 :10／:40（`_seconds_until_next_slot`，正常週期與記憶體閘門失敗分支皆對齊，且下一輪須距上一輪**開始**至少 `_MIN_SCAN_GAP_SECONDS`（20 分鐘），避免開盤／重啟後首輪不在時槽上而背靠背重複抓取與評估；休市 `sleep(600)` 不變；Leader-Only，85% RAM 守衛；以 `filter_scanner_users(..., "intraday_watchlist_pipeline")` 門控） | 「標的分析中心 2.0」盤中掃描管線：先過濾開啟 `intraday_watchlist_pipeline` 之使用者（無人開啟直接睡至下一時槽），並以本輪共用的 `cycle_evals` 對跨使用者重複出現的自選標的僅執行一次 `evaluate_watchlist_symbol()`；每輪每個非 green 標的刷新一次 UOA 快取（跨使用者共用，寫入 `uoa_{SYM}` kv 快取與 `uoa_history`，為 `uoa_history` 唯一寫入端）；同輪另對每個自選標的執行 GEX 牆突破／跌破資料攝取（`WallBreakMonitor`：upsert 今日牆錨點、偵測前一交易日收盤牆的突破／跌破事件寫入 `wall_break_events`，並於 10:00 ET 後執行 T+1 結算與 11:30–15:20 ET 升級評估）。個股深度心跳 DM、獨立進場顧問推播（`advisory_entry_signal`）、盤中 CANDIDATE 與 T+1 跌破 DM（`alpha_wall_break`）均已退役（`v104`／`v106`）；僅 T+1 確認突破進場／觀察卡收斂派發至推播引擎頻道 `push_engine_p1_entry`／`push_engine_p2_watch`（去重鍵 `push_live_t1_*`，見 [`../microstructure/07_wall_break_verification.md`](../microstructure/07_wall_break_verification.md)）。獨立 `asyncio.Task`，與 15 分鐘巡邏完全隔離。 |
| **全天候每 5 分鐘**<br/>*(核心發布窗口)* | `fundamental_pipeline_clock` | `cogs/trading/fundamental_pipeline_monitor.py` | 每 5 分鐘輪詢（Leader-Only，85% RAM 守衛） | 基本面事件時鐘：巡邏 `ClockJobRegistry`，觸發平日 08:30 / 10:00 宏觀預期差標準化計算（執行前強制重抓當月總經日曆）與 NYSE 交易日 16:15 央行淨流動性體制精算，寫入 `liquidity_regime_log` 與 `macro_release_surprise`（乾跑無推播）；另觸發下列 SEC 申報同步、17:30 財報預期差 PENDING 重試、18:00 實體產業鏈交叉驗證、19:00 分析師 EPS 共識快照與 20:00 估值次日候選名單。 |
| **平日 09:30–16:30**<br/>*(每 5 分鐘輪詢；節點為 09:55／10:00／尾盤確認 15:20–15:40（半日市 12:20–12:40）／尾盤核心 15:30–15:45（半日市 12:30–12:45）／收盤後驗證 16:15–16:30（半日市 13:15–13:30）)* | `push_engine_dry_run` | `cogs/trading/push_engine_dry_run.py` | 每 5 分鐘 `tasks.loop(time=PUSH_ENGINE_TICK_TIMES)`，對齊每 5 分鐘邊界後 150 秒（:02:30、:07:30…）；啟動時先補跑一輪（啟動時尚非 leader 者於晉升後補跑，若排程 tick 已先跑則略過）（Leader-Only、85% RAM 守衛；非 NYSE 交易日不做事；受 `/settings` 之 `push_engine` 開關門控；時間判斷一律美東 ET，顯示才轉 UTC+8；決策一律寫入 `push_engine_dry_run_log`（保留 90 天），寫入失敗不阻擋即時私訊派發） | **LIVE 即時私訊派發（經 `services/notification_dispatcher.notify()`，受 `/notif_settings` 之 `push_engine_p0_risk`／`push_engine_p1_entry`／`push_engine_p2_watch` 控制，採送達後寫入冷卻與 `push_live_*` 去重鍵防重複；只建議不下單）**：`_all_user_ids()` 與各階段（`_phase_stop_touches`、`_phase_reminder`、`_phase_execution`、`_phase_overdue`、`CcSellPhase`）皆以 `filter_scanner_users(..., "push_engine")` 過濾使用者（全體關閉回傳空清單 `[]` 略過，資料庫讀取失敗維持 `None` 重試）。1. 輪詢大盤體制路由（A／B 淺負全額／B 深負 `VTS <= 1.00` 減半零股 `4.0% / 0.20% NAV` 與 `VTS > 1.00` 封鎖新倉／C）並在 (體制, 是否解鎖完整 CC) 變動時記一筆 `REGIME`，轉入 C 時對每位使用者以 `dispatch_regime_c` 產生 P0 卡並經 `push_engine_p0_risk` 派發（`push_live_regime_c_`；對 `CH4` 持倉固定標註 `allow_covered_call=False`、`allow_inverse_3x=False`，嚴禁 −3x 對沖），並於體制 C 評估 RS 龍頭零股 `RS_LEADER` 持倉強制清倉（`_evaluate_rs_leader_regime_c_positions`，`push_live_pos_exit_`）。體制 UNKNOWN（輸入缺失或過期）視為「沒有觀測」，不覆蓋上一個已知體制，C → UNKNOWN → C 不重複分派；每個交易日第一個 tick 視為新觀測，連續 C 日每日分派一次；2. 掃描多單 STOP 委託觸價，寫入當日 −3x 停損鎖並記 `STATE`（每使用者每標的每日一次）；3. 盤中（`_phase_ch4`）守護通道 4 持倉：檢查體制 C 或 30 日 MDD ≤ −6.5%／黃紅燈觸發立即 P0 清倉（`LIQUIDATE_CH4`），並檢查帳面浮盈達路徑門檻（基準組路徑 A +3.0%，其餘 +2.5%）或觸及首道 CallWall 時推保本卡（`CH4_ACTION_BREAKEVEN_LOCK`；每持倉只送一次、不鎖定，`breakeven_locked` 僅由持倉同步依已登記 GTC_90 STOP 寫入 `push_engine_ch4_meta`）並經 `push_engine_p0_risk` 派發（`push_live_ch4_p0_`）；4. 09:55 起 15 分鐘內對當日到期的排程動作做預執行提醒、10:00 起 20 分鐘內執行（含 `MINUS3X_LIQUIDATE`、`CH4_TIME_STOP` 與 `ACTION_BREAKDOWN_EXECUTE`）（非 −3x 排程提醒／執行經 `push_engine_p0_risk` 派發 `push_live_action_reminder_`／`push_live_action_execution_`；−3x 由 `Minus3xLiveSchedulerCog` 專責不重複推播；漏 tick 以節點後第一個 tick 補跑，同一 (節點, 交易日) 只處理一次）；5. 尾盤期 15:20–15:40 ET（半日市 12:20–12:40 ET）觸發 `NODE_CH4_TAIL_MACRO`，對通道 4 持倉執行總經 Tier-1 前夕未保本平倉檢查（`evaluate_ch4_macro_overnight_flatten`，`push_live_ch4_p0_`；低風險保留例外記 `CH4_MACRO_KEEP`）；尾盤核心與收盤後驗證各 15 分鐘視窗內（冪等），評估 −3x 無條件清倉，並以 `NODE_POS_TAIL`（`_pos_tail_node`，`evaluate_tail_confirmation`）對追蹤持倉（`CH1`／`STAGE0`／`RS_LEADER`）執行尾盤確認出場檢核（`push_live_pos_exit_`）；6. 收盤後驗證（`NODE_POS_VERIFY`、`NODE_CH4_VERIFY`、`NODE_STO_VERIFY`）：執行第 0 段時間停損（`evaluate_stage0_time_stop`）與開倉 $\le 5$ 交易日盤後破底（`evaluate_post_close_breakdown`，排程次日 `ACTION_BREAKDOWN_EXECUTE`）、檢查通道 4 T+3 時間停損並排入次日 `ACTION_CH4_TIME_STOP`（`push_live_ch4_timestop_`），以及 STO 階段 2a 盤後方向複核與週五短週期解鎖。同一 `NODE_POS_VERIFY` 節點另對 Tier 2 持倉（`CH1`／`TIER2_HTF_PROBE`）評估日線 8／21 EMA 出場（`evaluate_tier2_ema_exit`：跌破 21 EMA 推 P0 並排定次一交易日全數出清，8 EMA 觀察／處置卡走 `push_engine_p2_watch`；資料缺漏時節點不標記完成、視窗內重試），並對 Tier 1 持倉（`CH1`／`RS_LEADER`／`CH4`、`TIER1_ATTACK`）評估同一組 EMA 規則：節點開始即記錄並讀回啟用日（`push_engine_rule_activation`，失敗則本輪不評估 Tier 1、重試），只有跌破段起始日不早於啟用日與開倉日且非長期持有的部位推 `TIER1_EMA21_EXIT` P0，其餘每個跌破段推一次 P2 提醒；視窗最後一輪仍缺資料時（兩個層級）推一次「今日無法評估 8/21 EMA」P2，見 [`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §2.14。每個決策先過靜默防火牆（含 60 分鐘冷卻與 `mdd_guard_service.is_red_lockout_active` 紅燈鎖定），放行且附帶私訊者於 `notify()` 送達後才寫入冷卻；每個決策另寫入 `push_engine_dry_run_log`；出場類卡片須日誌列與 `push_live_*` 去重鍵同時存在才視為已送出。Tier 1／第 0 段探針／RS 龍頭零股／通道 4 自選評估及 OpEx 歸檔／重估見下列三列。<br/>**每輪階段順序（時間窗與輪詢週期均未更動）**：**持倉同步（`_phase_position_sync`，第一階段；對齊登記持股與 `push_engine_positions`、鏡像 T+1 P1 進場卡與 CC 旗標、不發任何通知，任一讀取失敗即略過該使用者，見 [`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §3.8.1）** → 逾期排程 → 停損觸價（多頭停損觸價改推 P0 卡 `push_live_stopout_`／`push_live_stopout_any_`，同日鎖於次一交易日 09:30 ET 重置、不在 21:00 ET 換日） → 體制輪詢 → 通道 4 持倉守護 → 預執行提醒 → 排程執行 → 尾盤 → 盤後驗證 → **核心輪動（`_phase_core_rotation`：僅正規時段；先在盤中體制 C 時寫入 `regime_intraday_c`，再派發當日唯一的輪動卡或 BOXX 歸集卡，體制 A／B 限 10:00–10:20 ET、體制 C 全正規時段；是否推播只由 `/notif_settings` 控制；輪動卡走 `push_engine_p2_watch`（體制 C 防守走 `push_engine_p0_risk`，`push_live_core_rotation_`），歸集卡走 `push_engine_p2_watch`（`push_live_boxx_`），見 [`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §2.26、§2.16）** → Tier 1／第 0 段探針／RS 龍頭零股／通道 4 自選掃描 → **CC 賣出卡（`_phase_cc_sell`，接在 Tier 1 階段之後，僅限確認期 11:30–15:20 ET）** → OpEx 歸檔 → OpEx 重估。通道 4 保本鎖的浮盈門檻依進場路徑而定（基準組路徑 A 為 +3.0%，其餘 +2.5%）。 |
| **平日 11:30–15:40**<br/>*(隨 5 分鐘輪詢：確認期 11:30–15:20／尾盤期 15:20–15:40)* | `push_engine_dry_run`：Tier 1／第 0 段探針／RS 龍頭零股／通道 4 自選掃描 | `cogs/trading/push_engine_ch1.py`、`cogs/trading/push_engine_ipo_event.py`、`services/push_engine_ch1_inputs.py` | 同上列守門；另須在正規交易時段內，並於抓取快照與期權流動性前以 `filter_scanner_users(..., "push_engine")` 過濾自選使用者。確認期每檔間隔 ≥ 15 分鐘（容差 60 秒）、每輪最多 12 檔；尾盤期每檔間隔 ≥ 10 分鐘（同樣容差 60 秒）、每輪最多 12 檔（節流狀態僅存記憶體）；啟動補跑以實際時間判斷時段（例外：09:30:00–09:32:29 沿用格點時間），僅節流時戳對齊 5 分鐘格點；啟動時尚非 leader 者於晉升後補跑一輪（每個程序生命週期一次，之後由下一個排程 tick 接手）。評估頻率提高後，盤中瞬間成立的訊號更容易被抓到，P1／P2 推播可能增加、每日 3 筆額度可能更早用完（額度、去重鍵、閘門不變） | **LIVE 即時私訊派發（經 `notify()` 受 `/notif_settings` 控制）**：評估自選池（排除 −1x／−3x ETF、BOXX、BIL），載入快照（含 `session_vwap` 與 `sto_cap_records` 快照接線；`_persist_intraday_sto_caps` 並自 `uoa_{SYM}`（僅採用 1800 秒內的快取）將單腳 Call STO 初檢寫入 `push_engine_sto_caps`）：<br/>1. **尾盤期 `15:20–15:40 ET`（第 0 段探針 `STAGE0`，體制 B）**：載入含日線 `atr_1d`／`weekly_rsi`／`lvn_lower_edge`／`sma_60`／支撐觸及／15m 尾盤反轉 K／治理旗標之擴充快照並評估 `evaluate_channel2()`，計入同輪體制 B 雙軌預約額度，通過則經 `push_engine_p1_entry` 派發 P1 第 0 段試單（`push_live_ch2_p1_`）；<br/>2. **確認期 `11:30–15:20 ET`（Tier 1／RS 龍頭零股／通道 4）**：對中價位標的（$150–$265）查詢期權流動性後依動態評分由高到低評估（評分寫入 `diagnostics.ch1_score`）：體制 A 評估**Tier 1**（`push_engine_p1_entry` 之 `push_live_ch1_p1_` 或 `push_engine_p2_watch` 之 `push_live_ch1_p2_`；UOA 未接線前另對 `VETOED` 做影子評估並將釘住 `WATCH` 寫入 OpEx 重估清單）；體制 B 評估**RS 龍頭零股（`RS_LEADER`）**（`push_engine_p1_entry` 之 `push_live_ch3_p1_` 或 `push_engine_p2_watch` 之 `push_live_ch3_p2_`；RS 龍頭零股的 P1／P2 目前停用、只寫 `INFO`，見 [`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §2.12）；凡 `regime.allow_channel4` 為真（體制 A、淺負 B、或深負 B 且 `VTS <= 1.00`）且該標的本輪既未觸發 Tier 1 `ENTRY` 亦未觸發 RS 龍頭零股 `ENTRY` 時（RS 龍頭零股評估為 `ENTRY` 後即直接返回，不進入通道 4，停用時亦同），回退檢查 `spot > stock_gamma_flip`、路徑 A／B 動能成立、`15m > 0`、`spot >= session_vwap` 且未持有通道 4 部位，呼叫 `evaluate_channel4()` 評估**通道 4 路徑 B（短線雙週期反轉共振）／路徑 A（日線動能，含 $D < 0$ 的 Golden 色）**（`CH4_DUAL_RESONANCE`），現價高於 \$450 時先評估**路徑 C（財報後 PEAD 零股，`evaluate_channel4_path_c`；10:45 ET 為由開盤後 75 分鐘推得的門檻，在確認期內恆成立，實際最早評估時刻為 11:30 ET，不新增時間窗）**，通過則經 `push_engine_p1_entry` 派發（`push_live_ch4_p1_`）；每張實際送出的 P1 卡於送達後寫入進場卡帳本；同一確認期另有 STO 盤中暫定封頂 P2 警示（`push_live_sto_p2_`）與翻多前哨 P2 觀察卡（`push_live_preflip_p2_`，僅在即時體制允許通道 4 時）。Tier 1／RS 龍頭零股／通道 4 評估完後，同一確認期另以第二個迴圈評估 Tier 2 進場卡（體制 A／B，`push_live_tier2_p1_`；排程與時間窗不變，§2.25），並於第三個迴圈由 `IpoLightEventPhase`（`cogs/trading/push_engine_ipo_event.py`）評估新股輕倉事件例外（體制 A、去重鍵 `push_live_ipo_event_p1_`，排在 Tier 2 之後，見 [`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §2.32）。見 [`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §3.9。 |
| **當週最後交易日 16:15–16:30**<br/>*(UTC+8 冬令 05:15／夏令 04:15 起；半日市 13:15 起)* | `push_engine_dry_run`：OpEx 週末歸檔 | `cogs/trading/push_engine_ch1.py` | 每日一次節點；失敗不標記完成，視窗內下一個 tick 重試 | 將本週 `push_engine_opex_reeval` 的 `PENDING` 列改為 `ARCHIVED`，記一筆 `OPEX_REEVAL_ARCHIVE`。清單目前只有影子樣本（假設 UOA 通過），payload 帶 `shadow_assumption`、label 附「（影子樣本：假設 UOA 通過）」。 |
| **當週第一個交易日 10:00–15:20**<br/>*(UTC+8 冬令 23:00／夏令 22:00 起)* | `push_engine_dry_run`：OpEx 後重估 | `cogs/trading/push_engine_ch1.py` | 正規交易時段內，每 tick 最多 6 項、輪轉 | 先補歸檔之前週次漏掉的 `PENDING`，再重估 `ARCHIVED` 項目（需現價、CallWall、非過期且年齡 ≤ 30 分鐘的 GEX，否則維持 `ARCHIVED`），寫 `OPEX_REEVAL` 列後改 `DONE`；14 天前所屬週以前仍未完成者改 `EXPIRED`。清單目前只有影子樣本（假設 UOA 通過），重估 payload 帶 `shadow_assumption`、label 附「（影子樣本：假設 UOA 通過）」。 |
| **平日 07:00–20:00**<br/>*(每整點)* | `sec_filing_sync_hourly`（`ClockJob`） | `cogs/trading/fundamental_pipeline_monitor.py` → `services/filing_event_service.py` | 平日每整點、視窗 10 分鐘（Leader-Only，85% RAM 守衛；背景 `asyncio.Task`，上一輪未完成則略過；缺 `SEC_USER_AGENT` 只記一次 error 後略過） | SEC 申報直連同步 `FilingEventService.sync_universe_filings`：持倉＋自選標的池（≤ 80 檔）增量拉取申報，寫入 `sec_filing_cursor` / `sec_filing_event` / `insider_transaction` / `governance_flag`；結構化 13D 交由 `activist_gate` 評估（只記日誌）；新的 8-K Item 2.02（含首次回填）於游標推進後觸發 `EarningsSurpriseService.process_filing_event`（財報預期差、EX-99.1 指引 LLM 擷取、共識快照；只入庫不推播）。治理旗標推播受 `FUNDAMENTAL_PIPELINE_DRY_RUN` 控制（預設乾跑不推播）。 |
| **17:30**<br/>*(NYSE 交易日)* | `earnings_pending_retry_1730`（`ClockJob`） | `cogs/trading/fundamental_pipeline_monitor.py` → `services/earnings_surprise_service.py` | NYSE 交易日 17:30 ET、視窗 15 分鐘（Leader-Only，85% RAM 守衛；執行器本身再複檢） | 財報預期差 PENDING 重試 `EarningsPendingRetryRunner`：對近 14 個日曆日（約 10 個交易日）內首次寫入、仍為 `PENDING` 的財季呼叫 `evaluate_symbol_surprise` 重查 Finnhub 實際值（不呼叫 LLM），單一標的例外隔離；只入庫不推播。 |
| **18:00**<br/>*(NYSE 交易日)* | `channel_check_1800`（`ClockJob`） | `cogs/trading/fundamental_pipeline_monitor.py` → `services/alt_data_service.py` | NYSE 交易日 18:00 ET、視窗 15 分鐘，每日一次（Leader-Only，85% RAM 守衛；每個期別前再檢查 `is_memory_safe()`，經 SingleFlight 合併） | 實體產業鏈交叉驗證 `AltDataService.run_all_channel_checks(persist=True)`：對最近兩個已結束曆季執行 17 條鏈檢驗，資料源為 SEC XBRL companyconcept／TSA／FRED／TWSE·TPEx，寫入 `channel_check_log`（乾跑無推播）。SEC XBRL 端與 SEC 申報同步同樣依賴 `SEC_USER_AGENT`，未設定時 SEC 端指標判為資料不足。 |
| **19:00**<br/>*(NYSE 交易日)* | `eps_estimate_snapshot_1900`（`ClockJob`） | `cogs/trading/fundamental_pipeline_monitor.py` → `services/fundamental_clock_service.py` | NYSE 交易日 19:00 ET、視窗 30 分鐘、冷卻 3600 秒（Leader-Only，85% RAM 守衛；背景 `asyncio.Task`，上一輪未完成則略過；每檔前複檢 leader 與 `is_memory_safe()`） | 每日分析師 EPS 共識快照 `EstimateSnapshotRunner`：持倉＋自選標的池（≤ 80 檔）逐檔呼叫 `ValuationService.refresh_estimate_snapshots`，寫入當日 `eps_estimate_snapshot`（含財期 `fiscal_period`）；Finnhub 免費方案 eps-estimate 回 403，改走財報日曆備援，只有本季／下季（0q／+1q）。單一標的例外隔離；只入庫不推播。 |
| **20:00**<br/>*(NYSE 交易日)* | `fundamental_watch_candidate_2000`（`ClockJob`） | `cogs/trading/fundamental_pipeline_monitor.py` → `services/fundamental_clock_service.py` → `services/valuation_service.py` | NYSE 交易日 20:00 ET、視窗 30 分鐘、冷卻 3600 秒（Leader-Only，85% RAM 守衛；背景 `asyncio.Task`，上一輪未完成則略過；19:00 快照刷新仍在執行時先等待，上限 3600 秒；每檔前複檢 leader 與記憶體，超標即中止且不寫候選名單） | 估值與次日候選名單 `ValuationJobRunner`：逐檔治理閘門（CRITICAL 排除）→ 兩段式 DCF／流動性折讓同業倍數 → 以財期配對的修正動能與 PEAD → 綜合評估分排名，寫入 `fair_value_log`／`revision_score_log`／`fundamental_watch_candidate`；只入庫不推播，供 `/fa` 與次日 09:00 盤前簡報讀取。 |
| **期貨 23/5 每 30 分鐘**<br/>*(:00, :30；`03:00–04:00` 靜默)* | `wti_oil_monitor` | `cogs/trading/wti_monitor.py` | 期貨 23/5（`03:00–04:00 ET` 對齊每日維護窗靜默；週末與平日維護休市跳過；先以 `should_skip_scanner_cycle("wti_oil_monitor")` 門控） | CL=F 休市（週五 ≥17:00、週六全天、週日 <18:00 ET，另含週一至週四 17:00–18:00 ET 維護休市，`_is_cl_weekend_closed`）與全體使用者關閉 `wti_oil_monitor` 時皆不抓取；`03:00–04:00 ET` 僅更新報價與基準、不推播。`macro_wti_prev_30m` 基準年齡超過 45 分鐘（`_PREV_PRICE_MAX_AGE_SECONDS`）視為無基準，本輪只更新基準、不評估 30 分鐘波動警報；去重採 `get_23x5_session_date()`。評估時僅針對已開啟 `wti_oil_monitor`（`filter_scanner_users`）與 `alpha_wti_oil` 頻道之使用者監控 WTI 原油期貨異動與板塊衝擊矩陣，於異動超過門檻時發送即時推播。 |
| **每 4 小時** | `event_checker` | `cogs/calendar.py` | 全天候 | 檢查即將發布之宏觀經濟指標（CPI/PPI/FOMC）與財報日曆並推播 48 小時內事件預警（`EventMonitor.check_upcoming_events()`，僅 leader 實例執行；非 leader 回傳 `False`，`CalendarCog` 每 3 分鐘重試、最多約 3.75 小時，避免部署後第一輪預警遺失；已提醒事件以持久化鍵 `event_cal_alert_{uid}_{類型}_{事件}_{日期}` 去重，重啟與藍綠部署後仍有效，去重旗標讀取失敗則略過該事件、下一輪重試；`DispatchRecord` 之外的頻道開關與去重順序見 [`03_notification_center.md`](03_notification_center.md)），並定期更新 CME FedWatch 利率決策機率與 CPI YoY 偏差值（`update_cpi_deviation` 內部會 prefetch 月度日曆；日曆重寫保留既有 FedWatch 欄位，見 §5.4）。預警檢查拋例外時只記 log、迴圈不停止，下一週期再試；非 leader 的短間隔重試遇單次例外也不中止。 |
| **16:15** | `dynamic_after_market_report` | `cogs/trading/after_market.py` | 僅美股交易日（收盤後 15 分） | 1. 收盤日常維護；<br/>2. 寫入當日 `sentiment_daily_canonical` 快照；<br/>3. 重建日報酬序列並寫入 `portfolio_nav_daily`（含 `positions_json["mdd"]` 鍵與全數出清當日之 `_liquidated_row`）；<br/>4. 精算 VaR/CVaR 預算消耗與尾部體制轉換判定；<br/>5. **30D 滾動回撤守門收盤判定（`services/mdd_guard_service.py::run_mdd_eod_job`）**：緊接在 NAV 快照寫入後執行，計算收盤回撤讀值、轉換燈號狀態、解除期滿（T+4）紅燈或於 `dd > -9.0%` 重新武裝／`dd >= 0` 解除黃燈，並補送未送達之 `pending_push`（`risk_portfolio_downside`）。門檻依上一次持久化的守門參數組（此處 −9.0% 為基準組，擴張組 −14.0%）；判定並存檔後，僅 NYSE 交易日再做**體制參數組選擇器的收盤觀測**（選擇器僅在有使用者為「自動切換」（預設，未曾選擇者皆是）時使用體制與 CC 解鎖狀態；個人模式讀取失敗時不推進該使用者的選擇器；收盤體制紀錄與逃生閥每個交易日都需要體制，沿用同一次結果、否則於使用者迴圈之後抓一次，因此每輪至多抓一次，逾時 60 秒視為未知），並寫入 `regime_profile_state`（固定保守使用者也寫，供降檔遲滯）；寫入失敗只記 log；參數組狀態列毀損（`ValueError`，或 UTF-8 解碼造成的 `sqlite3.OperationalError`）時以基準門檻判定，僅交易日由本收盤作業將該列重置為保守初始狀態（基準組），當日不以它推進選擇器；暫時性讀取錯誤則略過該使用者本輪（`strategies/11` §2.24）；僅 NYSE 交易日於守門判定之後寫入當日**收盤體制紀錄**（`regime_close_daily`，每個交易日一列：A／B／C／UNKNOWN 與 SPX 緩衝、VIX、VTS、HY OAS 生效層級；觀測失敗或逾時記 UNKNOWN，不以 B 代替；同日重跑只允許 UNKNOWN 被已知體制覆寫；使用者清單讀取失敗當日仍寫入；寫入失敗只記 log；不推播、不回填，`strategies/11` §2.26）；接著僅 NYSE 交易日評估**極端防禦逃生閥**（`services/escape_valve_service.py::run_escape_valve_eod`，全體使用者，每輪至多一次體制觀測；狀態變化經 `risk_portfolio_downside` 推播且不補送，失敗不影響守門，見 `risk_portfolio/07` §3）；<br/>6. 總經訊號乾跑記錄：抓取 FRED 與市場資料、計算 11 個候選指標與三態判定，寫入 `macro_signal_log`／`macro_regime_log`（**只記錄、不推播**，`ENABLE_MACRO_SIGNAL_LOG`）；<br/>7. 提領跑道快照：讀取 `portfolio_nav_daily` 與 CPI，計算壓力跑道並寫入 `withdrawal_runway_snapshot`（僅已設定提領者；須排在 NAV 與 FRED 觀測之後），寫入成功後經 `risk_withdrawal_runway` 推播壓力跑道警示（跌破 3／2／1 年）與提領提醒（前一個月 15 日起的前置提醒、提領月份首個交易日當日提醒，附賣出清單）；<br/>8. 配置偏離提醒（排在提領跑道之後，讀當日跑道快照扣除提領預留）：`target_equity_pct ≥ 0` 的使用者股票占比偏離目標 ≥ 5 pp 時，首次超標當天與每月第一次經 `risk_allocation_drift` 推播（固定比例、不擇時；紅燈鎖定期間抑制「移入股票」提醒且狀態不推進；`services/allocation_drift_service.py`）。 |
| **收盤後** | `post_market_loop` | `cogs/analyst_agent.py` | 僅美股交易日 | Analyst Agent 盤後報告：產出全日市場總結、板塊強弱、異常期權金流匯總與隔夜策略展望。 |

> **推播引擎的跳空洗盤與隔夜停損稽核**（`_phase_gap_stop`／`GapStopPhase`）：只掛在上表 `push_engine_dry_run` 的既有 tick 與時間窗上，沒有新增排程。開盤前 10 分鐘內（09:22:30、09:27:30 ET）判定是否可暫撤停損、09:55 提醒視窗確認首根 15 分 K、10:00 執行視窗合併稽核隔夜停損單、盤後驗證節點複查未結案者；每輪階段順序中位於「逾期排程」之後、「停損觸價」之前。追蹤狀態存於 `push_engine_gap_washout`，見 [`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §2.30。
>
> **推播引擎的 Long Call 進出場**（`LongCallPhase`）：只掛在上表 `push_engine_dry_run` 的既有 tick 與時間窗上，沒有新增排程。出場階段（`_phase_long_call_exits`，僅正規時段，每合約約 30 分鐘評估一次）接在排程執行之後、尾盤之前；收盤後檢核併入盤後驗證節點；第 1 批進場階段（`_phase_long_call_entry`，僅 `[10:45, 11:15)` ET）接在 CC 賣出卡之後、OpEx 歸檔之前。受 `push_engine` 盤中掃描開關控制（關閉時沒有出場卡），見 [`../strategies/12_long_call_satellite.md`](../strategies/12_long_call_satellite.md)。
>
> **兩條 SEC 管線的分工**：上表 08:00 的 `fundamental_filing_scan` 只掃持倉、每日一次、經 edge 取最新一份 10-K / 10-Q / 8-K 內文送 LLM 護城河判讀（`fundamental_scan_state` 游標）；`sec_filing_sync_hourly` 直連 SEC、涵蓋持倉＋自選、處理所有新申報的結構化欄位（Form 4、8-K item code、13D 封面），只有 8-K Item 2.02 觸發的財報指引擷取會呼叫 LLM（`sec_filing_cursor` 游標）。兩者各自維護游標、互不讀寫。`/fa` 對尚無游標的標的顯示「⚪ 尚無申報同步資料（待排程首次同步；僅涵蓋持倉與自選標的）」。頻率選擇與請求量估算見 [`06_sec_event_stream_and_governance_gate.md`](../macro_sentiment/06_sec_event_stream_and_governance_gate.md) §3.1。
>
> **財報預期差的觸發方式**：`services/earnings_surprise_service.py`（`EarningsSurpriseService`）沒有獨立的定時掃描，由 `sec_filing_sync_hourly` 發現新的 8-K Item 2.02 時事件觸發，`earnings_pending_retry_1730` 補算 BMO 財報當下 Finnhub 尚無實際值的 `PENDING` 財季。結果寫入 `earnings_surprise`（含財報發布日 `announced_on`，供 PEAD 以 NYSE 交易日計算）/ `guidance_extraction` / `eps_estimate_snapshot`，只供 `/fa` 與估值模組讀取，不推播。`/fa` 對沒有資料的標的顯示「⚪ 尚無財報預期差資料（待下一份財報 8-K 觸發；僅涵蓋持倉與自選標的）」。規格見 [`05_earnings_surprise_and_guidance_delta.md`](../valuation_pricing/05_earnings_surprise_and_guidance_delta.md) §2.9。
>
> **估值管線的兩段排程**：事件觸發只在財報日寫入共識快照，修正動能需要每日快照才能取到 t-30 日（[t-35, t-28] 窗口）的同財期基準，因此由 19:00 `eps_estimate_snapshot_1900` 每個交易日寫入當日快照，20:00 `fundamental_watch_candidate_2000` 再估值。兩者皆為背景任務，Finnhub 背景限流等待不阻塞 5 分鐘時鐘輪詢。規格見 [`06_revision_momentum_and_fair_value.md`](../valuation_pricing/06_revision_momentum_and_fair_value.md) §5.5。

### 2.3 盤中背景掃描排程開關對照表（`IntradayScannerKey`，預設全開 `True`）

`database/intraday_scanner_registry.py` 為所有盤中背景掃描排程開關的單一真實來源（10 項 `IntradayScannerKey`），持久化於 `user_intraday_scanner_settings`（遷移 `v109`）並透過 `services/intraday_scanner_gate.py` 統一執行早停與抓取前過濾：

| `IntradayScannerKey` | 週期 | 依賴 Edge (`uses_edge`) | 對應排程與核心模組 |
| :--- | :--- | :---: | :--- |
| `market_macro_ddp` | 每 15 分鐘 | ✅ | `SchedulerCog.dynamic_market_scanner`（`cogs/trading/scheduler.py`）與 `MarketScanCog`（`cogs/trading/scan.py`） |
| `intraday_watchlist_pipeline` | 每 30 分鐘（含 :03/:18/:33/:48 快速偵測） | ✅ | `IntradayScanPipeline`（`market_analysis/intraday_pipeline/pipeline.py`） |
| `portfolio_risk_monitor` | 每 15 分鐘 | ✅ | `PortfolioMonitorCog.monitor_real_portfolio_task`（`cogs/trading/portfolio_monitor.py`）、`services/mdd_guard_service.py`、`services/downside_risk_service.py`、`services/trading_service/reports.py` |
| `push_engine` | 每 5 分鐘 | ✅ | `PushEngineDryRunCog`（`cogs/trading/push_engine_dry_run.py`）、`CcSellPhase`（`cogs/trading/push_engine_cc_sell.py`）、`Ch1DryRunPhases`（`cogs/trading/push_engine_ch1.py`）、`IpoLightEventPhase`（`cogs/trading/push_engine_ipo_event.py`） |
| `cc_close_scheduler` | 每 1 分鐘 | — | `CcCloseSchedulerCog`（`cogs/trading/cc_close_scheduler.py`） |
| `minus3x_live_scheduler` | 每 1 分鐘 | — | `Minus3xLiveSchedulerCog`（`cogs/trading/minus3x_live_scheduler.py`） |
| `order_telemetry` | 每 30 分鐘 | — | `monitor_order_telemetry_alignment_task`（`cogs/trading/telemetry.py`） |
| `vtr_monitor` | 每 30 分鐘 | — | `PortfolioMonitorCog.monitor_vtr_task`（`cogs/trading/portfolio_monitor.py`）與 `GhostTrader`（`market_analysis/ghost_trader.py`） |
| `hedge_monitor` | 每 5 分鐘 | — | `HedgeMonitorService`（`services/hedge_monitor_service.py`） |
| `wti_oil_monitor` | 每 30 分鐘 | — | `WtiMonitorCog.wti_oil_monitor`（`cogs/trading/wti_monitor.py`） |

---

## 3. 交易時段併發控制與錯開快取架構

在美股 09:30 至 16:00 的常規交易時段中，每 15 分鐘與每 30 分鐘的密集排程如果同時向市場發動請求，將引發 API 頻寬暴增與 VPS CPU 峰值。系統透過以下兩大架構化解爭用：

### 3.1 錯開 5 分鐘排程（Staggered 5-Minute Offset）

```mermaid
sequenceDiagram
    autonumber
    participant Sched as 動態排程器
    participant Scanner as dynamic_market_scanner (:00, :15, :30, :45)
    participant Cache as 共享雷達快取 (bot._latest_radar_data_cache，已無寫入端)
    participant PortRisk as monitor_real_portfolio_task (:05, :20, :35, :50)
    participant ExtAPI as yfinance / Finnhub

    Note over Sched,ExtAPI: 每 15 分鐘週期起始 (T + 0 分鐘)
    Sched->>Scanner: 觸發總經快取、edge 同步與 DDP 掃描
    Scanner->>ExtAPI: 抓取指數報價、VIX 期限結構與 DDP 財報／估值數據
    Scanner-->>Sched: 完成巡邏（不再推播自選雷達／高 IV 警告、不寫共享快取）

    Note over Sched,ExtAPI: 錯開 5 分鐘 (T + 5 分鐘)
    Sched->>PortRisk: 觸發真實投資組合即時風控
    PortRisk->>Cache: 查詢共享快取（恆未命中）
    PortRisk->>ExtAPI: Semaphore(3) 自行抓取持倉標的 radar
    PortRisk->>PortRisk: 計算投組 Beta 加權 Delta、下行回撤與階梯判定
    PortRisk-->>Sched: 若觸發回撤階梯則發送緊急風控警報
```

1. **平滑 CPU 負載**：將密集計算時間點由單一峰值分散為兩段相隔 5 分鐘的小峰值，防止 VPS 負載超過 1.0 觸發 Discord 閘道心跳逾時。
2. **共享快取已失去寫入端**：`bot._latest_radar_data_cache` 原本由 15 分鐘自選雷達寫入，讓投組風控在 T + 5 分鐘直接記憶體命中。雷達推播移除後，持倉監控會退回 `_fetch_sym_radar_data_slow` 自行抓取（`Semaphore(3)` 限流、`SingleFlightManager` 去重在途請求）。每輪額外抓取量約為去重後的持倉標的數 $N_{\text{fetch}} = |S_{\text{holdings}}|$。讀取端保留，日後若有其他迴圈寫入快取可直接受益。

### 3.2 自選標的管線隔離

自選標的掃描與推播管線分工如下，詳見 [`01_dual_watchlist_pipelines.md`](../architecture/01_dual_watchlist_pipelines.md)：

- **15 分鐘盤中巡邏**（`dynamic_market_scanner`）：原本的自選雷達推播（`heartbeat_watchlist`）與市場情境事件（`intel_market_scenario`）已移除；現在只做總經快取、VIX 黑天鵝警報、edge 自選同步與 **DDP 掃描**（`alpha_market_signals` 每位使用者每標的每財季每等級一次，以 `ddp_sent` 記錄實際入列者；`ddp_signals` 僅保存訊號歷史）。自選高 IV 自動推播、NRO 期權掃描、廉價期權、期權掃描執行決策與 Re-hedge 推播均已移除。雷達面板改為 `/x` 手動查詢。
- **PSQ 戰情分支退役**：原本 15 分鐘掃描中平行於擠壓進場規則（[`../strategies/10_multi_timeframe_squeeze_entry.md`](../strategies/10_multi_timeframe_squeeze_entry.md)）的日線 PowerSqueeze 推播（`alert_type == "PSQ"`）已移除。
- **30 分鐘盤中掃描管線**（`IntradayScanPipeline`）：專注於 Gamma 擠壓、量價分佈（Volume Profile / DP-POC）與做市商拓撲，每輪對非 green 標的刷新 UOA 快取（寫入 `uoa_{SYM}` 與 `uoa_history`），並執行 GEX 牆突破／跌破資料攝取與 T+1 結算；個股深度心跳 DM（`v104`）、進場顧問獨立推播（`advisory_entry_signal`，`v106`）與盤中／跌破牆突破 DM（`alpha_wall_break`，`v106`）已退役，僅 T+1 確認突破進場／觀察卡收斂至推播引擎頻道（`push_engine_p1_entry`／`push_engine_p2_watch`）。獨立 `asyncio.Task`，每輪開頭檢查 Leader 身分與 `is_memory_safe()`。
- **統一推播引擎自選掃描**（`PushEngineDryRunCog`／`Ch1DryRunPhases`）：於常規盤執行 Tier 1／第 0 段探針／RS 龍頭零股／通道 4 自選進場評估及追蹤持倉出場規則（詳見 [`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §3.8–§3.9）。

---

## 4. 常駐背景守護行程（Persistent Daemon Workers）

除了定時 Cron 排程外，`bot.py` 的生命週期中管理著 6 大常駐背景守護 Worker，隨 Bot 啟動建立並於關機時優雅關閉（Graceful Shutdown）：

```mermaid
flowchart LR
    subgraph BotLifecycle["NexusBot 生命週期管理器"]
        Worker1["持久化私訊隊列<br/>(Persistent DM Queue)"]
        Worker2["系統健康檢查心跳<br/>(Health Monitor Worker)"]
        Worker3["記憶體生命週期管理員<br/>(Memory Manager)"]
        Worker4["自動對沖監控工作器<br/>(Hedge Monitor)"]
        Worker5["預測市場串流<br/>(Polymarket Service)"]
        Worker6["Alpaca 即時 1 分 K 串流<br/>(Alpaca Realtime Stream)"]
    end

    Worker1 -->|"非同步批次發送 / 退避重試"| DiscordDM["Discord DM 終端"]
    Worker2 -->|"連線與資源監控"| SystemAlert["系統警報日誌"]
    Worker3 -->|"BoundedCache 淘汰 / 主動 GC"| RAMGuard["RAM 85% 防線"]
    Worker4 -->|"Beta 加權曝險連鎖"| HedgeState["對沖部位管理"]
    Worker5 -->|"VWBP 勝率加權"| SentimentRadar["雙頁籤輿情雷達"]
    Worker6 -->|"Tier 0 現價與 15m 聚合"| QuoteCache["即時報價快取"]
```

1. **持久化私訊隊列工作器（Persistent DM Queue Worker）**：
   - 負責全系統向用戶派送 Discord DM 的單一窗口。支援程式碼區塊友善的 2000 字元自動分段、Discord API 429 速率限制指數退避與訊息持久化重試，詳見 [`05_embed_architecture_and_dm_queue.md`](05_embed_architecture_and_dm_queue.md)。
2. **系統健康檢查心跳工作器（Health Worker）**：
   - 每 60 秒檢查一次系統健康狀態，監控 WebSocket 連線延遲、資料庫連線池健康度與背景 Task 存活狀況。
3. **記憶體生命週期管理員（Memory Manager）**：
   - 監控全域記憶體消耗，定期觸發 Python 記憶體垃圾回收（`gc.collect()`），管理 `BoundedCache` 的 LRU 淘汰清理，確保長期運行無記憶體洩漏。
4. **自動對沖監控工作器（Hedge Monitor）**：
   - `_run_monitor_cycle()`（每 5 分鐘）依序驗證 **Leader 身分（`bot._is_leader_instance`）**、**低記憶體安全水位（`is_memory_safe()` ≤ 85% RAM+Swap）**與 **美股 23/5 交易時段（`market_time.is_equity_23x5_open()`）**，通過後於抓取 VIX 報價前先以 `filter_scanner_users(..., "hedge_monitor")` 與 `is_channel_enabled(..., "defense_hedge_advice")` 檢查啟用使用者——若每位使用者都至少關閉 `hedge_monitor` 或 `defense_hedge_advice`（對沖警報頻道）其中之一，直接早停並略過 `get_vix_spot_strict()` 抓取。
   - 偵測 VIX 急升（單輪上漲 ≥ 10% 或檔位上移 ≥ 2 階）並評估各啟用使用者的 SPY 對沖股數，推播 `defense_hedge_advice`；每位使用者每個 VIX 檔位每個 23/5 交易日只提醒一次（去重鍵前綴 `hedge_spike_alert_`；最高檔 VIX ≥ 35 另按每 10 個 VIX 點分桶；去重讀取失敗時視為未推播並照常送出保護性警報），且先於 LLM 敘述判斷，頻道關閉或已提醒時不呼叫 LLM。當每位使用者都至少關閉 `hedge_monitor` 或 `defense_hedge_advice` 其中之一時，本輪於抓取 VIX 前即早退，不寫入任何紀錄；只有兩者皆開啟的使用者會被評估，並寫入 VTR 對沖紀錄與 `hedge_alerts`（警報被去重時仍寫入），供 Brinson 歸因。
5. **Polymarket 預測市場服務（Polymarket Service）**：
   - 追蹤宏觀與地緣政治重大預測合約之成交量加權勝率（VWBP），向市場情報雷達提供情緒共振數據；已無任何主動推播（巨鯨與機率突變推播已移除），WebSocket 串流只負責保持訂單簿新鮮（`book` 快照、`price_change` 增量；`last_trade_price` 僅在該資產尚無訂單簿時觸發背景補抓，同時最多 4 筆並行，記憶體不安全時略過），詳見 [`04_polymarket_vwbp_sentiment_radar.md`](../macro_sentiment/04_polymarket_vwbp_sentiment_radar.md)。
6. **Alpaca 即時 1 分 K 串流工作器（Alpaca Realtime Stream Worker）**：
   - 僅在 Leader 實例且處於常規盤（RTH）時提供即時資料（23/5 延長／夜盤時段由上游以 `include_extended=True` 跳過 IEX 串流）。提供 Tier 0 秒級報價以取代部分盤中 REST 輪詢，並聚合 15 分 K 提供 `price_volume_alert.py` 影子比對，詳見 [`07_alpaca_realtime_stream.md`](07_alpaca_realtime_stream.md)。

---

## 5. 邊界防衛、資源控管與自癒修復規範

### 5.1 資料庫單一寫入者與離峰 Checkpoint
全系統所有背景排程產生的寫入操作，必須一律排入 `nexus-db-writer` 佇列進行序列化寫入（詳見 [`04_engineering_standards.md`](../architecture/04_engineering_standards.md)）。每日 03:00 ET 離峰維護排程呼叫 `run_maintenance()` 執行 WAL Checkpoint 與 `PRAGMA optimize`，主動壓縮資料庫實體體積並重建查詢最佳化統計資料。

### 5.2 資料保留期策略（Retention Policy）
為維持 SQLite 資料庫在輕量 VPS 上的極致查詢速度，離峰清理排程落實嚴格的生命週期管理：
- **`kv_cache` 防重複鍵**：白名單前綴（如 `alert_daily_dedup_`；事件預警 `event_cal_alert_` 與避險急升 `hedge_spike_alert_` 亦在白名單內）保留 3 個交易日後自動清除，永久設定快取絕不觸碰。
- **`uoa_history` 異常金流**：唯一寫入端是 30 分鐘深度掃描（`IntradayScanPipeline._refresh_uoa_cache`，與 `uoa_{SYM}` kv 快取共用同一份 UOA 資料），15 分鐘巡邏不寫入。保留 10 個交易日，過期紀錄自動清空以防全表掃描效能劣化。
- **`sentiment_history` / `canonical`**：原始情緒歷史保留 60 交易日；每日正規快照 `sentiment_daily_canonical` 保留 260 交易日（約 1 個完整交易年）。
- **`regime_evaluation_log`**：前向標註完成後，依保留期設定自動歸檔修剪。

### 5.3 跨程序藍綠部署防死鎖協同
藍綠部署過程中，新舊兩個容器會同時存在 1–3 分鐘：
- 寫入端以 `database/connection.py` 內建的指數退避重試（Jittered Backoff）解決跨程序 WAL 寫入鎖爭用。
- 排程端依靠 Leader 判定，確保背景任務由舊容器安全交接至新容器，不產生雙重執行。

### 5.4 總經日曆重寫與 FedWatch 欄位保留
月度總經日曆（`economic_calendar_events`）可能由多條路徑觸發重抓：4 小時 `event_checker`（`update_cpi_deviation` 內部的 prefetch）、`/market`、Analyst Agent 與手動 `/force_macro_update`。日曆來源不提供 `fedwatch_probability`，該欄位由 `update_fedwatch_probability()` 事後以 UPDATE 寫入。為避免任一路徑的重抓洗掉 FedWatch 定價，`replace_macro_month_events()` 在同一交易內：
1. 刪除本次抓取結果中已不存在的事件（主鍵 `(month_key, event, event_time, country)` 不在新結果中，例如取消或改期）。
2. 其餘事件以 UPSERT 寫入：日曆欄位（impact / consensus / actual）以新值覆寫；`fedwatch_probability` 僅在新資料有值時覆寫，否則保留原值：
$$p_{\text{fedwatch}}' = \text{COALESCE}(p_{\text{new}},\ p_{\text{old}})$$

事件改期（`event_time` 變動）視為新事件，FedWatch 欄位留空，由下一輪 FedWatch 更新補上，不會把舊時點的定價錯接到新事件。

`update_fedwatch_probability()` 的寫入範圍只限**下一次利率決議**事件本身（事件名含「利率決策」／`Fed Interest Rate`／`Federal Funds Rate`／`Rate Decision`，且排除記者會、`Press`、`Minutes`、會議紀要），其餘未來事件的 `fedwatch_probability` 同時清為 NULL。FedWatch 定價只對應下一次會議；過去以 `LIKE '%FOMC%'` 比對，會把同一個機率寫進 FOMC 會議紀要與之後所有會議，`/calendar` 便會讀到會議紀要列上的過期定價。

FedWatch 資料源說明依明細的 `source` 欄位產生（`cogs/embed_builders/_embed_helpers.py::fedwatch_source_note`）：CBOT ZQ 期貨反推、備援估算各有對應文字（edge 回傳的靜態備援 `source="fallback"` 視為更新失敗、不寫入，「備援估算」僅在明細不可用時出現，指由上次成功分數反推的明細；更新失敗但 12 小時內的真實明細仍與該分數一致時，沿用原明細（來源說明照舊）並標示「沿用」）；無 FedWatch 資料（冷啟動或資料過期、無 `source`）時不附此說明。備援明細以 edge 端壓縮公式反推單邊機率，三桶加總為 100%，且決策方向與數字一致。

### 5.5 手動強制刷新（`/force_macro_update` 與 CLI `admin force-macro-update`）
兩個入口共用 `services/macro_refresh_service.py::refresh_macro_data()`，只負責呈現其回傳的逐項結果（`MacroRefreshResult`）。刷新順序與成敗判定：

| 步驟 | 成功判定 | Discord | CLI |
| :--- | :--- | :---: | :---: |
| 大盤 GEX | 大盤端點或 SPY 個股期權鏈即時估算取得有效 `spy_spot`（過期快取加註標記） | ✅ | ✅ |
| 流動性指標 | 取得非備援常數的 TED Spread | ✅ | ✅ |
| VIX 期限結構 | `is_valid`、比值落在 $[0.5, 3.0]$ 且狀態非 `UNKNOWN` 才寫入 `macro_vts_ratio` | — | ✅ |
| 核心總經指標 | 回傳值不帶 `_is_fallback` | — | ✅ |
| 總經日曆 | 當月與下月皆成功重抓 | ✅ | ✅ |
| FedWatch | `update_fedwatch_probability()` 回傳 `True` | ✅ | ✅ |
| CPI 偏差值 | `update_cpi_deviation()` 回傳 `True`（讀取剛刷新的日曆快取，排在日曆之後） | ✅ | ✅ |

任一步驟失敗不中斷後續步驟；失敗原因如實列出，不以備援值冒充即時數據。

---

## 6. 核心程式碼檔案路徑關聯

| 排程名稱 / 功能模組 | 原始程式碼檔案路徑 | 關聯技術規格書 |
| :--- | :--- | :--- |
| 交易排程器（15 分鐘巡邏） | `nexus_core/cogs/trading/scheduler.py` | [`01_dual_watchlist_pipelines.md`](../architecture/01_dual_watchlist_pipelines.md) |
| 美股 23/5 時段分類與交易日錨定 | `nexus_core/market_time.py` | [`06_price_volume_alert_system.md`](06_price_volume_alert_system.md) |
| 23/5 動態巡邏與 RTH edge 自選同步 | `nexus_core/cogs/trading/scheduler.py` | [`01_dual_watchlist_pipelines.md`](../architecture/01_dual_watchlist_pipelines.md) |
| 23/5 掛單遙測對齊循環 | `nexus_core/cogs/trading/telemetry.py` | [`02_order_management_and_telemetry.md`](02_order_management_and_telemetry.md) |
| WTI 原油期貨 23/5 監控循環 | `nexus_core/cogs/trading/wti_monitor.py` | [`03_wti_crude_oil_monitor.md`](../macro_sentiment/03_wti_crude_oil_monitor.md) |
| 每日自動 SEC 財報掃描排程 | `nexus_core/cogs/trading/fundamental_filing_monitor.py` | [`02_sec_filing_moat_scanner.md`](../macro_sentiment/02_sec_filing_moat_scanner.md) |
| SEC 申報直連同步與治理旗標（平日 07:00–20:00 ET 每整點，`sec_filing_sync_hourly`） | `nexus_core/services/filing_event_service.py` | [`06_sec_event_stream_and_governance_gate.md`](../macro_sentiment/06_sec_event_stream_and_governance_gate.md) |
| 財報預期差與管理層指引擷取（8-K Item 2.02 事件觸發；NYSE 交易日 17:30 ET PENDING 重試，`earnings_pending_retry_1730`） | `nexus_core/services/earnings_surprise_service.py` | [`05_earnings_surprise_and_guidance_delta.md`](../valuation_pricing/05_earnings_surprise_and_guidance_delta.md) |
| 實體產業鏈交叉驗證（NYSE 交易日 18:00 ET，`channel_check_1800`） | `nexus_core/services/alt_data_service.py` | [`07_alt_data_and_channel_checks.md`](../macro_sentiment/07_alt_data_and_channel_checks.md) |
| 分析師 EPS 共識快照與估值次日候選名單（NYSE 交易日 19:00／20:00 ET，`eps_estimate_snapshot_1900`／`fundamental_watch_candidate_2000`） | `nexus_core/services/fundamental_clock_service.py` | [`06_revision_momentum_and_fair_value.md`](../valuation_pricing/06_revision_momentum_and_fair_value.md) |
| 前向報酬標註與反事實標註 | `nexus_core/services/regime_outcome_labeler.py` | [`05_calibration_harness_and_forward_collection.md`](../architecture/05_calibration_harness_and_forward_collection.md) |
| 盤前盤後分析師代理人循環 | `nexus_core/cogs/analyst_agent.py` | [`01_analyst_agent_reporting.md`](01_analyst_agent_reporting.md) |
| 財經事件日曆與 FedWatch 循環 | `nexus_core/cogs/calendar.py` | [`04_calendar_translation_engine.md`](04_calendar_translation_engine.md) |
| 總經日曆月度重寫（保留 FedWatch 欄位） | `nexus_core/database/calendar_cache.py` | [`04_calendar_translation_engine.md`](04_calendar_translation_engine.md) |
| 手動強制刷新大盤總經數據（共用流程） | `nexus_core/services/macro_refresh_service.py` | [`04_calendar_translation_engine.md`](04_calendar_translation_engine.md) |
| 投組下行風險評估與收盤結算 | `nexus_core/services/downside_risk_service.py` | [`07_downside_risk_sortino_var_cvar.md`](../risk_portfolio/07_downside_risk_sortino_var_cvar.md) |
| 30D 滾動回撤守門服務（收盤／盤中／紅燈查詢） | `nexus_core/services/mdd_guard_service.py` | [`07_downside_risk_sortino_var_cvar.md`](../risk_portfolio/07_downside_risk_sortino_var_cvar.md) |
| Covered Call 次交易日平倉排程 Cog | `nexus_core/cogs/trading/cc_close_scheduler.py` | [`11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) |
| 推播引擎 −3x 清倉實推 Cog（由 `/notif_settings` `push_engine_p0_risk` 控制） | `nexus_core/cogs/trading/minus3x_live_scheduler.py` | [`11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §5.5 |
| 推播引擎即時派發與 Tier 1／第 0 段探針／RS 龍頭零股／通道 4 自選掃描 Cog | `nexus_core/cogs/trading/push_engine_dry_run.py`、`nexus_core/cogs/trading/push_engine_ch1.py` | [`11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §3.8–§3.9 |
| 總經訊號乾跑記錄（只記錄、不推播） | `nexus_core/services/macro_signal_service.py` | [`05_calibration_harness_and_forward_collection.md`](../architecture/05_calibration_harness_and_forward_collection.md) |
| 盤中 30 分鐘深度掃描管線 | `nexus_core/market_analysis/intraday_pipeline/pipeline.py` | [`01_dual_watchlist_pipelines.md`](../architecture/01_dual_watchlist_pipelines.md) |
| 盤中背景掃描排程註冊表、TTL 快取與門控服務 | `nexus_core/database/intraday_scanner_registry.py`、`nexus_core/database/intraday_scanners.py`、`nexus_core/services/intraday_scanner_gate.py` | [`03_notification_center.md`](03_notification_center.md) |
| 自動對沖監控工作器（VIX 急升對沖） | `nexus_core/services/hedge_monitor_service.py` | [`02_vix_battle_ladder_and_kelly.md`](../risk_portfolio/02_vix_battle_ladder_and_kelly.md) |
| 虛擬交易室（VTR）盤中持倉管理核心 | `nexus_core/market_analysis/ghost_trader.py` | [`03_notification_center.md`](03_notification_center.md) |
| Alpaca 即時 1 分 K 串流服務 | `nexus_core/services/alpaca_stream_service.py` | [`07_alpaca_realtime_stream.md`](07_alpaca_realtime_stream.md) |
| Bot 生命週期與常駐 Worker 管理 | `nexus_core/bot.py` | [`05_embed_architecture_and_dm_queue.md`](05_embed_architecture_and_dm_queue.md) |
| 資料庫單一寫入者與維護入口 | `nexus_core/database/connection.py` | [`04_engineering_standards.md`](../architecture/04_engineering_standards.md) |
