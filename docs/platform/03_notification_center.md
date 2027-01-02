# 互動設定與通知偏好中心

## 1. 功能總覽

為了提供無痛設定體驗、避免參數過多的 slash command 介面，平台採用完全互動式的設定架構：將核心帳戶指標與警示設定分離，使用 Discord View／Modal 進行動態輸入，並對自動化測試保持向後相容。

## 2. 參數分離與資料庫結構

設定被嚴格劃分為兩個功能區域，最大化關注點分離：

### 2.1 核心帳戶設定（`/settings`）
追蹤高階財務參數，存於 `user_settings` 表：

- `capital`（總資金）：**已改為自動計算**，無法透過 `/settings` 手動配置（不在 `SETTINGS_LABELS` 中；於面板顯示為「自動計算」，參數化呼叫帶入 `capital` 時 `cogs/terminal/settings.py` 會回傳錯誤「總資金已改為自動計算，無法手動配置。」）
- `risk_limit`（基礎風險百分比限制，範圍 `1.0` 至 `50.0`）
- `enable_vtr`、`monthly_expense`、`tax_reserve_rate`（`0.0` 至 `1.0`）、`cash_reserve`（`>= 0`）（`enable_psq_watchlist` 已自 `/settings` 互動面板標籤清單與 `/settings` 指令參數中移除，PSQ 戰情推播早已退役並改由擠壓進場顧問接手，僅保留 `user_settings` 資料表欄位維持 schema 向後相容）
- 提領跑道與帳戶權限／風控開關（皆登錄於 `SETTINGS_LABELS`）：
  - `withdrawal_amount`（每次提領額，USD、基準月購買力；`>= 0`，`0` 表示不啟用提領跑道）
  - `withdrawal_anchor_month`（提領基準月，格式 `YYYY-MM`，作為通膨調整基準）
  - `withdrawal_months`（每年提領月份，以逗號分隔，例如 `1,7`）
  - `can_trade_spreads`（期權 Spread 權限，布林開關）
  - `cash_reserve_protection`（備用金防護，布林開關，控制備用金與新資金動用率風控防禦）
  - `enable_macro_top_escape_defense`（宏觀逃頂前瞻防禦，布林開關；逃頂評分達 WATCH 以上時推播 SPY 保護性 Put 建議，不調整持倉）
  - `risk_appetite`（風險偏好，透過 `RiskAppetiteSelectView` 選擇防禦／進攻，控制 TP1 減碼比例與衛星預算上限；現貨多頭為顧問告知；與 `regime_profile_mode` 無關）
  - `target_equity_pct`（目標股票比例 %，輸入 `0`–`100`，`-1` 表示關閉；用於配置偏離提醒）
  - `formal_single_name_cap`（正式期單檔上限 33%，布林開關；僅積極模式且 HY OAS 綠燈時適用，開啟前須先確認回撤在 16% 以內）
- **盤中背景掃描排程子面板（`🛰️ 盤中背景掃描排程`）**：在 `/settings` 主選單選擇「盤中背景掃描排程」（`intraday_scanners`）開啟互動子面板 `IntradayScannersSelectView`（`cogs/settings_ui.py`），可多選開啟／關閉或一鍵「🟢 全部開啟」／「🔴 全部關閉」10 項盤中背景掃描排程（`IntradayScannerKey`，預設皆為開啟 `True`；摘要透過 `format_intraday_scanners_summary()` 顯示於 `/settings` 主面板）。設定持久化於獨立的 key-value 資料表 `user_intraday_scanner_settings`（複合主鍵 `(user_id, scanner_key)`，遷移 `v109`），註冊表為 `database/intraday_scanner_registry.py`（10 項：`market_macro_ddp`、`intraday_watchlist_pipeline`、`portfolio_risk_monitor`、`push_engine`、`cc_close_scheduler`、`minus3x_live_scheduler`、`order_telemetry`、`vtr_monitor`、`hedge_monitor`、`wti_oil_monitor`），並由 `database/intraday_scanners.py` 提供 60 秒 TTL 快取 CRUD（寫入後立即失效）與 `services/intraday_scanner_gate.py` 統一執行排程門控。
  - **與 `/notif_settings` 之關注點區隔**：`/settings` 的盤中背景掃描開關直接控制**是否為該使用者執行背景掃描、風險運算與外部 API／Edge 抓取**（當所有註冊使用者皆關閉某排程時，排程直接早停跳過整輪，零網路請求）；而 `/notif_settings` 的通知頻道開關僅控制**是否向該使用者派發 Discord DM**（背景監控、持倉／VTR 狀態或策略計算仍照常執行，除非對應的盤中掃描開關亦已關閉）。此外，`vtr_monitor` 排程對個別使用者的虛擬持倉管理亦同時受 `enable_vtr` 與 `vtr_monitor` 雙重把關（`GhostTrader._is_trade_user_enabled`）。
- `trading_strategy`（`RIGHT_SIDE` / `LEFT_SIDE` / `SHORT_SIDE` / `DYNAMIC`，遷移 `v068`，預設 `RIGHT_SIDE`）——詳見 [`../strategies/01_regime_routing_matrix.md`](../strategies/01_regime_routing_matrix.md)。這是第一個既非布林開關、也非自由文字數值欄位的設定，因此 `AccountSettingsView.on_select_callback()` 新增了**第三分支**：一個固定 4 選項的 `TradingStrategySelectView`，直接寫入資料庫並導回父視圖，不經過 Modal（仿照 `ui/watchlist_tags.py` 的 Select 子類作法）。
  - `SHORT_SIDE`（做空交易）是後續新增的第四個值。因該欄位是 `TEXT DEFAULT 'RIGHT_SIDE'` 且無 `CHECK` 約束，新增 enum 值**不需要**新的 migration。選單描述文字刻意標明方向（「做多・逆勢均值回歸」／「做空・結構破位追空」），避免使用者把「左側」誤讀為「做空」——左側本質仍是做多。
- `tactical_buffer`（遷移 `v114`）——「🛟 戰術緩衝」開關，開啟後僅在宏觀條件成立、HY OAS 🟢 且配置區間為體制 A 保守或體制 B 時，將 BOXX 目標設為 15%–25%（[`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §2.26），預設關閉；讀取失敗時面板顯示「讀取失敗」、核心輪動與進場籌資視為未知而不給指令。
- `regime_profile_mode`（持久化欄位 `regime_profile_mode_choice`，遷移 `v112`，可為 `NULL`）——「🧭 體制風控模式」，選項「自動切換（預設）」（`AUTO_SWITCH`）與「固定保守」（`LOCKED_CONSERVATIVE`），以固定 2 選項的 `RegimeProfileModeSelectView` 直接寫入。`NULL`、未知值與查無設定列皆視為自動切換（可能改用積極紅線）；`v105` 的舊欄位保留但不再讀寫。沒有全域旗標，此設定即唯一開關；與 `risk_appetite` 無關。規則見 [`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §2.24。
- `portfolio_mode`（遷移 `v079`）——**已停用**：欄位保留但不再讀寫；多頭現貨的停利停損一律顧問化（見 [`../strategies/05_dual_track_anti_washout_stop_loss.md`](../strategies/05_dual_track_anti_washout_stop_loss.md) §3.1）。
- 也整合了**自選股標籤系統**：允許使用者透過互動下拉選單與 Modal，為自選股資產附加自訂分類標籤（如 `TECH`、`CORE`，`ui/watchlist_tags.py`）。此標籤引擎也完整暴露於 `/list_watch` 指令輸出中，透過在地化的「🏷️ 原地編輯標籤」捷徑按鈕，實現自動重建並替換原始 Discord 視圖的無縫、類 SPA 編輯體驗。

### 2.2 通知偏好（`/notif_settings`）
以 key-value 風格的 `user_notification_settings` 表管理個別開關（複合主鍵 `(user_id, notification_key)`，支援無限 schema-less 擴充）。頻道的 key、模組、標籤與屬性只在 `database/notification_channels.py` 的 `CHANNELS` 註冊表定義，`ALL_NOTIFICATION_KEYS`／`DEFAULT_NOTIFICATION_SETTINGS`／`PRESET_PROFILES`／`TRADING_MODULES` 皆由此衍生。

#### 2.2.1 分類準則：依對 B&H 投組報酬分佈的影響分組
使用者主策略為 Buy & Hold，評估以**索提諾比率為主**、MDD 與 VaR／CVaR 為輔（見 [`../risk_portfolio/07_downside_risk_sortino_var_cvar.md`](../risk_portfolio/07_downside_risk_sortino_var_cvar.md)）。Sortino 只懲罰低於 MAR 的報酬、不懲罰上行波動，因此頻道依其 `risk_role` 分為 5 種作用、6 個模組（共 25 個頻道）：

| 模組 | `risk_role` | 頻道 | 內容 |
|---|---|---|---|
| 🛡️ 左尾防護 | `LEFT_TAIL`（`preset_immune`） | `defense_margin_call` | 保證金防禦（`MARGIN_DEFENSE`）＋兩級體制避險（`REGIME_HEDGE`） |
| | | `defense_fundamental_thesis` | SEC 財報護城河破滅 |
| | | `defense_macro_tail_risk` | VIX ≥ 30／期限結構倒掛黑天鵝 |
| | | `defense_event_calendar` | 48 小時內財報／經濟數據事件預警（`services/event_monitor.py`） |
| | | `defense_hedge_advice` | VIX 急升 SPY 對沖股數（`hedge_monitor_service.py`） |
| | | `defense_structure_break` | 結構失效類出場分層、逃頂保護性 Put（`MACRO_TOP_ESCAPE_DEFENSE`）、顧問模式的結構失效告知 |
| | | `defense_gamma_fragility` | 持倉負 Gamma 斷層與高 IV 崩跌風險（僅持倉 `portfolio_monitor.py`；15 分鐘自選高 IV 自動掃描已移除） |
| | | `risk_portfolio_downside` | 投組下行風險與 30D 滾動回撤守門：（1）距一年高點回撤跨越 −10%／−15%／−20% 階梯（盤中與收盤檢查），或 1 日 CVaR95 超出 `risk_limit` 推導的預算／尾部體制轉換（收盤檢查），去重前綴 `downside_dd_`／`downside_cvar_`（`services/downside_risk_service.py`）；（2）**30D 滾動回撤守門**：觸及 −6.5% 黃燈 `[P2]` 降檔冷卻或 −9.0% 紅燈 `[P0]` 清倉並將資金轉回 `BOXX`（`BIL`／`SHV`／`SGOV` 等現金等價物保留）（附期權／現股清倉清單，盤中與收盤檢查），去重前綴 `mdd_guard_`（`mdd_guard_yellow_`／`mdd_guard_red_`），未送達狀態保留於 `mdd_guard_state.pending_push` 直到 `notify()` 回傳 `True`（`services/mdd_guard_service.py`、[`../risk_portfolio/07_downside_risk_sortino_var_cvar.md`](../risk_portfolio/07_downside_risk_sortino_var_cvar.md) §2.9）；（3）**極端防禦逃生閥**狀態變化通知（收盤評估；僅限制新倉，不含出場指示），去重前綴 `escape_valve_`（`services/escape_valve_service.py`，同上文件） |
| | | `risk_withdrawal_runway` | 提領跑道（收盤檢查）：壓力跑道跌破 3／2／1 年門檻（回升至門檻 + 0.5 年才重新武裝；NAV 快照過期時不推播），以及提領前置提醒（前一個月 15 日起）與提領月份首個交易日的提領額與賣出清單。去重前綴 `runway_warn_`／`runway_remind_`；狀態鍵 `runway_state_` 不列入去重清理，推播未送達時狀態不前進（`services/withdrawal_runway_service.py`，見 [`../risk_portfolio/05_financial_runway_and_liquidity.md`](../risk_portfolio/05_financial_runway_and_liquidity.md)） |
| | | `risk_allocation_drift` | 配置偏離提醒（收盤檢查；固定目標與體制配置衝突或配置未知時靜音，見策略文件 09 §7）：股票占比偏離宣告目標 `target_equity_pct` ≥ 5 pp 時，於首次超標當天與仍超標時每月第一次執行推播（固定比例、不擇時，總經狀態僅作註記；有提領設定時扣除下次提領預留，缺當日跑道快照則略過）。**MDD 紅燈鎖定（含讀取失敗）期間抑制「移入股票（`move_amount > 0`）」提醒，且狀態不推進（解除後補送）**；「移出股票」照常推播。去重前綴 `alloc_drift_remind_`；狀態鍵 `alloc_drift_state_` 不列入去重清理，推播未送達時狀態不前進（`services/allocation_drift_service.py`，見 [`../strategies/09_static_allocation_rebalance.md`](../strategies/09_static_allocation_rebalance.md) §7） |
| | | `push_engine_p0_risk` | 🚨 推播引擎 P0 風控出場（`INTRADAY`、`preset_immune`）：承載體制 C 分派（`push_live_regime_c_`）、盤前跳空洗盤暫撤指引與首根 15 分 K 手動出場／缺資料警示（`push_live_gap_washout_`、`push_live_gap_confirm_`）、合併隔夜停損單稽核與收盤後複查（`push_live_overnight_stop_`、`push_live_overnight_stop_verify_`；見 [`11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §2.30）、追蹤持倉（`CH1`／`STAGE0`／`RS_LEADER`）尾盤確認與體制 C／第 0 段時間停損／破底出場及 Tier 1（`CH1`／`RS_LEADER`／`CH4`）／Tier 2 日線 21 EMA 全數出清（`push_live_pos_exit_`）、通道 4 強制清倉／保本卡（依進場路徑 +2.5%／+3.0%，每個持倉只送一張）／總經前夕尾盤平倉（`push_live_ch4_p0_`）與 T+3 時間停損（`push_live_ch4_timestop_`）、**多頭停損觸價卡「多頭停損觸價（防雙巴鎖）」（`push_live_stopout_`）與停損鎖由其他路徑寫入時的通用鎖卡（`push_live_stopout_any_`）**、排程預執行提醒／執行卡（`push_live_action_reminder_`、`push_live_action_execution_`；追蹤持倉、通道 4、排程提醒／執行卡、體制 C 分派卡與 +2x ETF（QLD／SSO）退出卡確認交付後才結案、未交付於節點視窗內或下一個盤中 tick 重試、頻道關閉即結案（Tier 1／Tier 2 21 EMA 出場除外），見 [`11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §2.14）、+2x ETF 出場寬限提醒卡（`push_live_plus2x_grace_`，不含賣出指示、未交付於下一個盤中 tick 重試，見 [`04_dynamic_rollover_state_machine.md`](../strategies/04_dynamic_rollover_state_machine.md) §2.13），以及 `Minus3xLiveSchedulerCog` −3x 無條件清倉 P0／提醒／執行／逾期／資料缺失說明卡（`push_live_minus3x_*`）；無環境變數開關，由 `/notif_settings` 單一控制（開啟時舊版 `REGIME_HEDGE` 於存在未結案 LIVE 清倉排程時略過體制避險；見 [`11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §5.5）。另承載 Long Call 本模組部位的出場卡（`push_live_long_call_exit_`）、排程提醒／執行卡（`push_live_long_call_reminder_`／`push_live_long_call_execution_`）與逾期補發（`push_live_long_call_overdue_`），見 [`../strategies/12_long_call_satellite.md`](../strategies/12_long_call_satellite.md) |
| 🚀 上行捕捉 | `UPSIDE_CAPTURE` | `entry_pyramid_add` | `PYRAMID_ADD`、`TRANSITION_ENGINE`（停損上推）、`CORE_DEPLOYMENT` |
| | | `alpha_short_entry` | `SHORT_ENTRY` 做空進場（校準中，歸雜訊；另受 `SHORT_ENTRY_DRY_RUN` 控制） |
| | | `push_engine_p1_entry` | 🎯 推播引擎 P1 准入買點（`INTRADAY`、預設開啟）：承載 Tier 1 右側建倉（`push_live_ch1_p1_`，含引擎部位的第 2／3 段浮盈加碼卡，放行條件見 [`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §2.27）、新股輕倉事件例外 P1 進場卡（`push_live_ipo_event_p1_`，見 [`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §2.32）、Tier 2 高時間框架探針進場卡（`push_live_tier2_p1_`，見 [`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §2.25）、第 0 段探針第 0 段尾盤試單（`push_live_ch2_p1_`）、RS 龍頭零股 RS Leader（`push_live_ch3_p1_`；RS 龍頭零股新倉停用中、不發送，見 [`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §2.12）、通道 4 戰術零股（路徑 A／B `CH4_DUAL_RESONANCE` 與財報後 PEAD 路徑 C `CH4_PEAD`，`push_live_ch4_p1_`）、**Covered Call 賣出卡（`[P1 CC 賣出]`，`push_live_cc_sell_`，僅確認期 11:30–15:20 ET）**及收斂後之 T+1 確認突破進場卡（`push_live_t1_p1_`）。每張實際送出的 P1 進場卡於送達後記入進場卡帳本，供持倉同步歸因。另承載 Long Call 第 1 批進場卡（`push_live_long_call_entry_`；沒有獨立開關，關閉本頻道會一併關掉，且該標的當日定案，見 [`../strategies/12_long_call_satellite.md`](../strategies/12_long_call_satellite.md)） |
| ✂️ 上行削減 | `UPSIDE_TRIM` | `defense_option_rollover` | TP1–TP3 分批、衛星再平衡、動態保本（`SL_TRAILING_BREAKEVEN`） |
| | | `trim_covered_call` | Covered Call 解套、CC Overlay、`COVERED_CALL_PROFIT_LOCK`（現僅管理 CSP：權利金衰減 ≥ 50% 局部 BTC、≥ 80% 全額 BTC；短 CALL 的 50% 全額平倉分支已退役，由下列排程單一訊號涵蓋，見 [`../strategies/04_dynamic_rollover_state_machine.md`](../strategies/04_dynamic_rollover_state_machine.md)）、以及 **Covered Call 次交易日平倉排程**（`CcCloseSchedulerCog`：獲利 ≥ 50%／DTE ≤ 14／距財報 ≤ 48 小時任一成立時，推播次交易日 09:55 ET 預告與 10:00–10:15 ET 執行卡，去重前綴 `cc_close_`：`cc_close_remind_`／`cc_close_exec_`） |
| | | `trim_profit_lock` | DITM 深價內期權獲利鎖定 |
| | | `advisory_core_levels` | 顧問模式目標區位階告知（去重鍵 `advisory_exit_{uid}_{SYMBOL}_{EXIT_TIER}_{YYYYMMDD}`） |
| 📡 盤中情報 | `INTEL` | `telemetry_orders` | 待成交掛單遙測對齊 |
| | | `alpha_market_signals` | 僅 DDP（戴維斯雙擊；廉價期權推播與 Gamma Squeeze SPEAR 已退役） |
| | | `push_engine_p2_watch` | 🔭 推播引擎 P2 觀察與排程（`INTRADAY`、預設開啟）：承載 Tier 1 回踩埋伏／即期週選釘住觀察（`push_live_ch1_p2_`）、跳空洗盤「待重掛」停損提醒與盤前資料缺失提醒（`push_live_gap_confirm_`、`push_live_gap_data_`）、長期持有部位停損稽核清單（`push_live_overnight_stop_hold_`；同上文件 §2.30）、Tier 1 引擎部位的保本停損上移提醒（`push_live_ch1_be_`，每段一張、不佔交易額度，見 [`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §2.27）、Tier 2 日線 8 EMA 觀察／處置卡（`push_live_tier2_ema8_`，同上文件 §2.14）、Tier 1 日線 8 EMA 觀察／處置卡（`push_live_tier1_ema8_`；長期持有部位只提醒、不建議減量）與 21 EMA 提醒卡（`push_live_ema21_reminder_`，每個跌破段一次、非賣出指示）、8/21 EMA 資料缺漏提醒「今日無法評估」（`push_live_ema_data_gap_`，盤後視窗最後一輪、每標的每日一次）、Tier 1 盤後部分停利建議卡（`push_live_partial_profit_`；停損已保護本金的部位出現上方壓力時建議賣出 1/3，每段部位一張，見同上文件 §2.28）、Tier 1 盤後「優先輪動候選」通知（`push_live_space_exhausted_`；首道壓力 R/R < 0.5x 且日線動能轉弱連續 2 日時發一次、僅供排序參考、非賣出指示，見同上文件 §2.29）、RS 龍頭零股逼近觀察（`push_live_ch3_p2_`；RS 龍頭零股新倉停用中、不發送）、T+1 確認突破觀察／升級觀察卡（`push_live_t1_p2_`／`push_live_t1_fund_`）、**STO 盤中暫定封頂警示卡（`push_live_sto_p2_`）、翻多前哨「蓄力強勢股觀察」卡（`push_live_preflip_p2_`，僅在即時體制允許通道 4 時）**與 BOXX 歸集卡（`push_live_boxx_`）；另承載核心輪動卡（`push_live_core_rotation_`，體制 A／B／C 配置調整；體制 C 含核心賣單或 CC 受阻者改走 `push_engine_p0_risk`），無環境變數開關，由 `/notif_settings` 單一控制；規則見 [`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §2.26。另承載 Long Call 無卡部位每日提醒（`push_live_long_call_remind_`）與出場無法判定彙整（`push_live_long_call_notice_`），見 [`../strategies/12_long_call_satellite.md`](../strategies/12_long_call_satellite.md)。 |
| | | **卡片標題模式標籤** | 推播引擎各卡標題以 `[保守模式 10.0%]`／`[積極模式 16.0%]` 為前綴（`apply_mode_label`）：P0 卡（含停損觸價卡、−3x 與 CC 平倉排程卡）取守門參數組、P1／P2 卡與 T+1 准入卡取進場參數組；標籤讀取失敗退回保守標籤、不阻擋送出；僅標示，不改變任何切換機制。卡文中僅有 ET 的時間另加註 UTC+8 換算，所有時間窗未更動 |
| 🌐 全天候情報 | `INTEL` | `alpha_wti_oil` | WTI 原油（自訂門檻） |
| 📋 定時戰報與系統 | `BRIEFING` | `briefing_pre_market`、`briefing_post_market` | 盤前／盤後戰報 |
| | | `system_lifecycle` | 機器人啟動／關閉廣播（**預設關閉**） |

`📡 盤中情報` 模組說明文字現為「掛單遙測、DDP（戴維斯雙擊）與推播引擎 P2 觀察／排程通知」，`🌐 全天候情報` 現為「WTI 原油價格警報，不受盤中時段影響」，`📋 定時戰報與系統` 現為「盤前盤後戰報與機器人啟停通知」。原本同屬此模組的 `heartbeat_watchlist`（15 分鐘批次量化雷達）與 `intel_market_scenario`（自選股市場情境事件）已於遷移 `v087` 移除；五個舊版推播頻道已於遷移 `v104` 退役；而 `advisory_entry_signal`（進場顧問推播）、`alpha_price_volume_watch`（個股 15 分鐘價量突破警報）與 `alpha_wall_break`（獨立 GEX 牆突破／跌破推播，T+1 突破確認卡已收斂至 `push_engine_p1_entry`／`push_engine_p2_watch`）已於遷移 `v106` 退役，見 §2.2.4。雷達面板仍可由 `/x` 手動查詢（詳見 [`../architecture/01_dual_watchlist_pipelines.md`](../architecture/01_dual_watchlist_pipelines.md)）。

#### 2.2.2 動態轉倉指令的頻道對照
`database/notification_channels.py::resolve_rollover_channel()` 取代 `portfolio_monitor.py` 過去的 if/elif 鏈，優先序：

1. `MARGIN_DEFENSE`／`REGIME_HEDGE` → `defense_margin_call`（帳戶生存等級，任何分層都不改道）；推播引擎 −3x 清倉實推（`Minus3xLiveSchedulerCog`，無環境變數開關，由 `/notif_settings` 控制）與體制 C／通道 4 P0 風控卡統一走 `push_engine_p0_risk`，並以 `notify()` 的 `dedup_key`（`push_live_minus3x_{p0|gap|remind|exec|overdue}_…`、`push_live_regime_c_…`、`push_live_ch4_p0_…`、`push_live_ch4_timestop_…`）去重
2. 結構失效類 exit tier（`STRUCTURE_BREAK_EXIT_TIERS`：`SL_STRUCTURAL`、`SL_REGIME_FLIP`、`SL_WHALE_PUT`、`SL_WHALE_CALL`、`EXTREME_TICK_BREACH`、`IVR_FAST_EXIT`）→ `defense_structure_break`（含顧問模式的結構失效告知）
3. 顧問模式其餘告知（目標區）→ `advisory_core_levels`
4. Covered Call Overlay → `trim_covered_call`
5. `ROLLOVER_SCENARIO_CHANNEL` 情境對照表；未知情境 → `defense_option_rollover`

`SL_TRAILING_BREAKEVEN`（動態保本）刻意**不**列為結構失效：它是獲利部位回吐到成本價時的出場，性質是獲利部位管理，歸上行削減。`tests/unit/test_rollover_channel_routing.py` 窮舉保證每個 `RolloverScenario` 都有頻道。

#### 2.2.3 預設情境（由頻道屬性衍生）
每個頻道帶 `risk_role`、`cadence`（盤中／每日／每週／全天候／事件）、`noise`（高頻或尚未校準）、`user_configured`（使用者自訂門檻）與 `preset_immune` 屬性，預設情境由規則衍生，新增頻道時不可能漏填：

- `🧭 B&H 防守`（`bh_defense`）：上行捕捉開（不含做空）、上行削減全關、情報只留自訂門檻型（`alpha_wti_oil`）、戰報開（不含雜訊）。按鈕恆標「建議」（系統以 B&H 為主要策略）。
- `🎯 精準交易`（`focus`）：只關閉 `noise` 頻道。
- `🔕 盤中靜音`（`mute_intraday`）：關閉 `noise` 與 `cadence == INTRADAY` 的頻道。
- `🛡️ 戰備全開`（`all_on`）；`all_off` 僅供程式呼叫。
- **左尾防護 11 個頻道皆 `preset_immune`**：任何預設情境（含 `all_off`）都不會關閉，只能逐項手動關。
- `focus`／`mute_intraday` 對既有頻道的結果與重整前逐 key 相同，唯一差異是 `system_lifecycle`（重整後歸雜訊）；`test_notification_toggles.py::test_presets_preserve_legacy_behaviour` 逐一列明。

#### 2.2.4 遷移 `v081_split_notification_channels`
新增的 10 個子頻道以母頻道（`parent_key`）的**明確設定**回填（`INSERT OR IGNORE`，冪等、不覆寫事後調整）：已靜音母頻道者子頻道維持靜音，從未設定者沿用預設值（比照 `v070`／`v078`）。`defense_portfolio_risk` 拆完後刪除其資料列，並列入 `LEGACY_KEY_ALIASES` 指向 `defense_gamma_fragility`（`profit_lock_alert` → `trim_profit_lock`、`margin_and_api_alert` → `defense_margin_call`）。`MARGIN_API` 併入 `defense_margin_call` 時刻意不回填，避免過去關閉混裝頻道的使用者連帶靜音保證金警戒。遷移內的對照表是凍結快照，`test_v081_parent_map_matches_registry` 只比對仍在註冊表內的子頻道（`intel_market_scenario` 已於 `v087` 下線，但 `v081` 不得改動）。

遷移 `v087_remove_watchlist_radar_channels` 只刪除 `heartbeat_watchlist` 與 `intel_market_scenario` 兩個 key 的 `user_notification_settings` 列；指向 `heartbeat_watchlist` 的舊別名 `hb_options_structure`／`hb_execution_risk` 同步自 `LEGACY_KEY_ALIASES` 移除。`is_notification_enabled()` 對未知 key 回傳 `True`，因此下線頻道不得留下任何別名或呼叫點。

遷移 `v104_remove_retired_push_channels` 退役五個推播已移除的頻道：`heartbeat_symbol_deep`（個股深度心跳）、`alpha_option_scan`（NRO 期權掃描）、`alpha_polymarket`（Polymarket 巨鯨）、`briefing_weekly_vtr`（VTR 週報）、`vtr_virtual_trades`（虛擬交易通知）。註冊表（`NotificationKey`、`CHANNELS`）、預設情境與 `/notif_settings` 不再列出這五個開關；`LEGACY_KEY_ALIASES` 同步移除指向它們的 `weekly_vtr_report`、`polymarket_whale_alert`、`polymarket_prob_shift_alert`，`v104` 以凍結的字面值刪除這五個 key 與三個舊別名鍵在 `user_notification_settings` 的列。`alpha_market_signals` 保留，現僅負責 DDP 推播（標籤已去掉廉價期權）；`ddp_alert`、`volatility_alert`、`radar_alpha_signals` 別名仍指向它。`tests/unit/test_retired_push_channels.py` 鎖定上述各處皆無殘留，並驗證 `v104`／`v106` 只刪退役列。歷史遷移（`v061`／`v070`／`v078`／`v081`／`v097`）是凍結快照，仍含這些字面值，不得改動。

遷移 `v106_retire_legacy_watchlist_channels` 退役三個舊版自選推播頻道：`advisory_entry_signal`（進場顧問獨立推播）、`alpha_price_volume_watch`（個股 15 分鐘價量突破警報）與 `alpha_wall_break`（獨立 GEX 牆突破／跌破推播）。三者已由統一推播引擎（Tier 1／第 0 段探針／RS 龍頭零股／通道 4 自選掃描與 T+1 突破進場／觀察卡收斂至 `push_engine_p1_entry`／`push_engine_p2_watch`）取代或移除，註冊表與 `/notif_settings` 不再列出這三個 key，並以凍結字面值自 `user_notification_settings` 刪除殘留列。`defense_gamma_fragility`（持倉負 Gamma 斷層與高 IV 崩跌風險）與 `alpha_market_signals`（DDP）仍保留，不在刪除之列。

#### 2.2.5 UI（`NotificationSettingsView`，5 row 以內）
  - **核心 vs 進階**：面板預設只呈現三個會改變投組報酬分佈的**核心模組**（🛡️ 左尾防護、🚀 上行捕捉、✂️ 上行削減）；情報與戰報類模組收在「⚙️ 進階」裡。分組以註冊表的 `risk_role` 推導（模組內所有頻道皆為 `INTEL`／`BRIEFING` 即歸進階，`cogs/settings_ui.py::ADVANCED_MODULES`／`CORE_MODULES`），不寫死模組或頻道 key，註冊表新增頻道時自動跟上。收合只影響畫面呈現，**預設情境仍會一併套用到進階頻道**。
  - Row 0：模組選單（收合時只列核心模組；展開後列出全部模組；描述寫出該模組對 Sortino／回撤的作用）
  - Row 1：本模組頻道**多選** Select（`min_values=0`、預設選取＝目前開啟；送出後勾選者開啟、未勾選者關閉，以 `set_user_notification_settings_bulk()` 單一交易寫入並清快取）
  - Row 2：本區全開／全關（同一批次寫入）
  - Row 3：預設情境（🧭 B&H 防守、🎯 精準交易、🔕 盤中靜音、🛡️ 戰備全開）
  - Row 4：
    - `📉 投組下行風險`：另發一則僅自己可見（ephemeral）的快照，列出 Sortino（一季／一年，主指標）、最大回撤與距高點回撤、1 日 VaR95／CVaR95；已實現淨值滿 60 個交易日後並列顯示（資料來源與 `risk_portfolio_downside` 推播、盤後戰報相同：`services/downside_risk_service.get_downside_snapshots()`）。快取未命中時需抓一年日線，因此先 `defer`；快取未命中且 `is_memory_safe()` 為否時不抓取，只回報原因。設定面板本身不變。
    - `⚙️ 進階：情報與戰報`／`⬆️ 收合進階` 切換按鈕。展開時直接切到第一個進階模組；收合時若正停在進階模組則回到左尾防護，停在核心模組則保持不變。
  - embed：核心模組每個頻道顯示 `🟢/🔴 標籤` 與「頻率 · 作用」標籤（`channel_status_tags()`）；進階收合時只顯示一行摘要（例如「情報 N 項（M 開啟）、戰報 N 項（M 開啟）」，`build_advanced_summary()`），展開後才逐項列出。
- **集中式推播入口（`services/notification_dispatcher.py`）**：所有主動推播一律經 `notify()`／`notify_many()`，順序固定為「頻道開關 → 去重讀取 → 入列持久化 DM 佇列 → 寫入去重旗標」：
  - 關閉的頻道不做任何 I/O、**不寫去重旗標**，使用者重新開啟後當日尚未送達的事件仍能送出；入列失敗不會燒掉旗標。待發送通知寫入資料庫失敗時 `queue_dm` 最多重試 2 次（0.5 秒、2 秒），仍失敗則暫存於記憶體並回傳 `True`，背景每 30 秒補寫一次（附「延遲補送」註記；跨美東日放棄；上限 200 則，滿了才回傳 `False`；重啟前最後補寫一次，仍寫不進去即遺失）；寫入逾時結果不明，不重試、直接拋例外（呼叫端視為可能已入列）。
  - 昂貴工作之前先以 `is_channel_enabled()` 判斷：對沖警報的 LLM 敘述、Covered Call 解套推薦。對沖警報的 VTR 紀錄與 `hedge_alerts` 只為 `hedge_monitor` 與 `defense_hedge_advice` 兩項皆開啟的使用者寫入（警報被去重時仍寫入），供 Brinson 歸因。
  - 事件預警（`services/event_monitor.py`）改為先查開關、實際入列後才標記已提醒；過去先標記後查開關，靜音期間的事件永久遺失。
  - 補上每日去重：DDP（`ddp_alert_`）、DITM 獲利鎖定（`profit_lock_alert_`）、負 Gamma 斷層（`gamma_fragility_alert_`）、掛單遙測（`telemetry_align_`，以建議價／量簽章區分，建議變動即視為新事件）。自動掃描才去重；DDP 另以使用者、財季與等級去重（`ddp_sent`，每位使用者每標的每財季每等級一次，卡片實際入列才記錄；推播去重鍵 `ddp_alert_{uid}_{SYMBOL}_{level}_{YYYYMMDD}_{fiscal_period}`，`level` 為 `WATCHLIST`／`ACTIONABLE_LOCKED`／`ACTIONABLE`）。管理員強制掃描的 DDP 只回覆管理員本人，不私訊其他使用者、不寫入 `ddp_signals` 與 `ddp_sent`（15 分鐘自選高 IV 自動推播已移除）。
  - `/iv_scan` 只掃描、只回覆呼叫者自己的觀察清單（過去會私訊所有其他使用者）。
  - 頻道開關只決定「推不推」，不再決定雷達 embed「顯示什麼」：`build_radar_scan_embed` 過去依三個頻道開關以 emoji 子字串刪減洞察行，已移除。
  - `tests/unit/test_notification_dispatch_centralization.py` 以 AST 強制：`queue_dm(` 只能出現在 `bot.py`、dispatcher 與管理員專用的 `services/memory_manager.py`；傳入頻道參數的字串字面值必須是註冊表 key（拼錯的 key 會被 `is_notification_enabled` 當成未知 key 回傳 True，等於無聲繞過開關）。`test_kv_cache_dedup_whitelist.py` 亦掃描 `dedup_key=` 引數。
- **每使用者設定快取**：`get_user_notification_settings()`／`is_notification_enabled()` 讀取每使用者的整份設定快取（寫入完成後立即失效，TTL 60 秒涵蓋藍綠部署期間其他程序的寫入）。熱路徑以「使用者 × 標的」為單位查詢開關時不再每次開 SQLite 連線；`get_notification_settings_many()` 以單一 `IN (...)` 查詢預熱多位使用者。
- **Polymarket 參數分離**：非布林帳戶設定（`polymarket_threshold`、`polymarket_use_llm`、`polymarket_slippage`）乾淨地放在 `/settings`（`AccountSettingsView`），讓 `/notif_settings` 保持純粹、專注於通知頻道。
- **100% 向後相容別名引擎**：使用舊版鍵值（如 `ddp_alert`、`profit_lock_alert`、`wti_oil_alert`、`oil_alert`、`defense_portfolio_risk`）查詢或更新時，會透過 `LEGACY_KEY_ALIASES` 透明解析至新的鍵值。

#### 2.2.6 30D MDD 紅燈鎖定期間的推播攔截／放行矩陣

當 `services/mdd_guard_service.is_red_lockout_active(user_id)` 為 `True`（含狀態表讀取失敗或資料毀損時的 **fail-closed 視為鎖定**），系統於以下路徑執行統一的「封鎖新倉、放行出場且資金一律轉入 `BOXX`」政策（規則核心在 `market_analysis/mdd_lockout_policy.py` 與 `market_analysis/push_engine/silence_gate.py`）：

| 類別／路徑 | 紅燈期間處置 | 具體規則與備註 |
| :--- | :---: | :--- |
| 動態轉倉：開倉／加碼／買 Put／反向 ETF 買入 | **攔截** | `red_lockout_block_reason()` 攔截 `action` ∈ `{OPEN_PYRAMID, OPEN_SHORT, BUY_PROTECTIVE_PUT}`、`scenario` ∈ `{CORE_DEPLOYMENT, PYRAMID_ADD, SHORT_ENTRY}`、非純現金等價物出場之 `HEDGE_TIER1`/`HEDGE_TIER2`（即含買入 `-1x`/`-3x` 腿者），以及 `target_core` 為反向 ETF 之指令（`portfolio_monitor.py`） |
| Covered Call 備兌解鎖推薦（`trim_covered_call`） | **攔截** | `portfolio_monitor.py` 呼叫 `is_red_lockout_active` 為真時略過，不觸發 `recommend_covered_calls` 推播 |
| T+1 確認突破進場卡（`push_engine_p1_entry`／`push_engine_p2_watch`） | **攔截** | `intraday_pipeline/pipeline.py` 檢查 `is_red_lockout_active` 後略過，P1 與 P2 皆不推播且不認領 `wall_break_t1_sent`（原 `advisory_entry_signal` 進場顧問推播與 `alpha_wall_break` 盤中／跌破推播已由 `v106` 退役） |
| 自動掃描開倉情報（`scan.py`） | **攔截（啟動級降標）** | DDP（`alpha_market_signals`）：觀察級（`WATCHLIST`）不送紅燈使用者，也不消耗其名額；啟動級（`ACTIONABLE`）改送 `🔒 [系統封鎖中・僅供紀錄]` 卡並列出封鎖原因，記為該使用者的 `ACTIONABLE_LOCKED`，解除後訊號仍成立時可再送啟動卡（不受其他使用者是否已收到影響）；手動強制掃描僅回覆管理員（啟動級依管理員帳戶狀態降標） |
| 配置偏離「移入股票」提醒（`risk_allocation_drift`） | **攔截** | `allocation_drift_service.py` 於 `move_amount > 0`（建議由現金／BOXX 移入股票）且紅燈鎖定時抑制推播、不推進狀態，解除後補送 |
| 推播引擎 v2.2 靜默防火牆（`silence_gate.py`） | **攔截（含 P0）** | `MDD_RED_LOCKOUT_BLOCKED_KINDS` 封鎖 `NEW_POSITION`、`ADD_POSITION`、`MINUS3X_BUY`、`CC_SELL`、`HEDGE_SWITCH`（連 P0 與白名單亦無法豁免；不派發並於稽核日誌記為 `SILENCED`） |
| 動態轉倉：出場／減碼／停利／賣方平倉／純減碼避險 | **放行（轉 BOXX）** | 照常推播，但經 `anti_washout.py` 與 `redirect_exit_instruction()`／`_redirect_embed_rotation_text()` **將賣出後目標一律改寫為 `BOXX`**（附「紅燈鎖定：賣出後資金一律轉入 BOXX」警語，清除原目標的 `trigger_condition_text`／`limit_price`）；`CcCloseSchedulerCog`（`trim_covered_call`）與 `MARGIN_DEFENSE` 照常放行 |
| 推播引擎 −3x 清倉實推（`Minus3xLiveSchedulerCog`） | **放行** | 清倉屬出場、不經靜默防火牆與紅燈封鎖清單（`MINUS3X_BUY` 才是被封鎖的買進動作）；頻道為 `push_engine_p0_risk`（無環境變數開關，由 `/notif_settings` 控制） |
| 配置偏離「移出股票」提醒（`risk_allocation_drift`） | **放行** | `move_amount < 0`（減碼回現金）不受紅燈抑制 |
| 左尾風險警示、情報追蹤與定時戰報 | **放行** | `risk_portfolio_downside`（含 MDD 黃／紅燈推播）、`risk_withdrawal_runway`、`defense_margin_call`（純減碼轉現金等價物）、`defense_structure_break`（目標轉 `BOXX`）、`defense_gamma_fragility`（持倉負 Gamma 斷層與高 IV 崩跌風險）、`defense_hedge_advice`（僅 VIX 急升的 SPY 對沖建議；NRO 期權掃描的 Re-hedge 卡已隨該推播移除）、`defense_macro_tail_risk`、`defense_event_calendar`、`defense_fundamental_thesis`、`telemetry_orders`、`briefing_*`；靜默白名單之 `EXIT`、`CC_CLOSE`、`PRE_EXECUTION_REMINDER`、`SCHEDULED_EXECUTION`、`BOXX_SWEEP` 亦照常放行 |

**極端防禦逃生閥（`get_escape_valve_entry_block`）**：回傳非 `None`（含讀取失敗的 fail-closed）時，於下列路徑暫停新倉、加碼與 BOXX 轉股票的建議；出場、`-1x` 避險、保護性 Put 與 CC 賣出不受影響；核心輪動的限制見下表。兩者同時生效時以紅燈規則為準。

| 類別／路徑 | 逃生閥期間處置 | 具體規則與備註 |
| :--- | :---: | :--- |
| 動態轉倉：開倉／加碼／核心部署 | **攔截** | `escape_valve_block_reason()` 攔截 `action` ∈ `{OPEN_PYRAMID, OPEN_SHORT}` 與 `scenario` ∈ `{CORE_DEPLOYMENT, PYRAMID_ADD, SHORT_ENTRY}`；帶 `is_covered_call_overlay` 的 Covered Call 賣出卡（掛在 `CORE_DEPLOYMENT` 下）除外，卡片與未啟動時相同 |
| 動態轉倉：`BUY_PROTECTIVE_PUT`、`HEDGE_TIER1`／`HEDGE_TIER2`（含避險腿） | **放行（不改寫）** | 指令與未啟動時完全相同 |
| 動態轉倉：`LIQUIDATE`／`REDUCE`／`HOLD` 輪動卡 | **放行（轉 BOXX）** | `redirect_exit_instruction()` 附「逃生閥啟動：賣出後資金一律轉入 BOXX」；警語只加在實際賣出（`LIQUIDATE`／`REDUCE`）的卡片，原本就轉入現金等價物的 HOLD 卡不附（監控層需改寫非現金轉入目標時仍附）；HOLD 版面顯示「轉入 BOXX（逃生閥）」；`anti_washout.py` 同樣不輪動，DTE ≤ 1 末日結算只平倉、不建議展期同標的新合約 |
| Covered Call 備兌解鎖推薦、`CC_SELL`、`CC_CLOSE` | **放行** | 不受逃生閥限制 |
| T+1 確認突破進場卡 | **攔截** | P1 與 P2 皆不推播、不認領 `wall_break_t1_sent` |
| 自動掃描 DDP | **攔截（啟動級降標）** | 比照紅燈使用者：觀察級不送，啟動級改送 🔒 卡；手動強制掃描與 `/ddp_scan` 依呼叫者帳戶狀態降標。大盤體制 C 或體制未知時，啟動級同樣只送 🔒 卡（觀察級不受體制影響） |
| 配置偏離「移入股票」提醒 | **攔截** | 狀態不推進，解除後補送；「移出股票」照常 |
| 推播引擎靜默防火牆 | **攔截（含 P0）** | `ESCAPE_VALVE_BLOCKED_KINDS`：`NEW_POSITION`、`ADD_POSITION`、`MINUS3X_BUY` |
| 核心輪動卡（`push_live_core_rotation_`） | **限制買進核心** | 由輪動決策服務處理：僅逃生閥政策允許且在首輪限價窗時可回補 SPY／QQQ；狀態讀取失敗為資料不足、不出卡；資料故障時核心不買不賣；BOXX 下限取逃生閥指定值（策略文件 11 §2.26） |
| BOXX 歸集卡 | **照常** | 只把 BOXX 補到配置下限（含逃生閥指定下限） |
| 盤前／盤後簡報體制欄位（`briefing_*`） | **照常呈現配置目標** | 顯示收盤確認體制、共用配置目標（已含逃生閥下限）與輪動卡狀態，不含股數；讀不到時顯示「配置目標：資料不足」 |
| 掛單遙測上調價格（`telemetry_orders`） | **放行** | 僅調整既有委託價格、不增加數量，與紅燈鎖定期間相同 |
| 出場警示、停損、排程提醒／執行、戰報 | **放行** | 不受逃生閥限制 |

## 3. UI 元件管線（`cogs/settings_ui.py` & `cogs/terminal/cog.py`）

`/settings` 與 `/notif_settings`（定義於 `cogs/terminal/cog.py`）皆使用 `cogs/settings_ui.py` 中定義的 ephemeral Discord Views：

- **布林開關與切換**：選擇布林設定（如 `enable_vtr` 或通知開關）會立即在 SQLite 中翻轉狀態，觸發 `.refresh_items()` 重新生成選項（含狀態表情符號：`🟢` 為開、`🔴` 為關），並編輯目前訊息以更新 embed；選擇 `intraday_scanners` 則進入 `IntradayScannersSelectView` 子面板（Row 0 為 10 選 `min_values=0` 多選 Select，Row 1 為「🟢 全部開啟」、「🔴 全部關閉」與「⬅️ 返回帳戶設定」按鈕，以 `set_user_intraday_scanner_settings_bulk()`／`set_all_user_intraday_scanner_settings()` 單一原子交易寫入並更新面板）。
- **動態文字輸入 Modal**：選擇數值欄位會觸發 Discord Modal 彈窗（`AccountSettingsModal`）。
  - **前端驗證與清理**：Modal 的 `on_submit()` 執行嚴格驗證，例如數值邊界檢查（`risk_limit` `1.0–50.0`、`tax_reserve_rate` `0.0–1.0`、`withdrawal_amount >= 0` 等）與使用者輸入清理。
  - **視圖刷新**：驗證與持久化成功後，Modal 動態觸發父視圖重繪，即時刷新儀表板，不額外發送訊息區塊。

## 4. 整合測試相容性設計

`discord.app_commands.Command` 的 slash command callback 是唯讀的。為了讓 slash command 對 Discord UI 使用者呈現無參數介面，同時保留完整參數化的程式化呼叫供整合測試使用，`TerminalCog` 初始化時動態包裝指令的私有 `_callback` 參照：

```python
async def compat_callback(cog, interaction, **kwargs):
    return await cog._update_settings_impl(interaction, **kwargs)
self.update_settings._callback = compat_callback
```

此手法優雅地讓帶關鍵字參數呼叫的測試驅動流程，直接路由至資料庫寫入函式，而標準使用者呼叫則乾淨地觸發互動式的 `AccountSettingsView`。

## 5. 輸出集中化

為遵守輸出集中化規則、避免 `test_output_centralization.py` 失敗：

- cogs、views、modals 皆不直接建構 `discord.Embed` 物件。
- 展示層完全集中於 `cogs/embed_builders/`（`embed_builder.py` 僅作為向後相容 shim）：
  - `create_account_settings_embed(basic_settings: list, runway_settings: list) -> discord.Embed`
  - `create_notification_settings_embed(module_fields: list[tuple[str, str]]) -> discord.Embed`

## 6. 核心程式碼檔案路徑關聯

- `nexus_core/database/notification_channels.py`：通知頻道註冊表（`CHANNELS`、`NotificationKey` Literal、衍生的 key 清單／預設值／預設情境／UI 分組）
- `nexus_core/database/intraday_scanner_registry.py`、`nexus_core/database/intraday_scanners.py`、`nexus_core/services/intraday_scanner_gate.py`：10 項盤中背景掃描排程註冊表（`IntradayScannerKey`、`EDGE_DEPENDENT_SCANNER_KEYS`）、60 秒 TTL 快取 CRUD 與非同步門控／早停輔助函式
- `nexus_core/database/migrations/v109_add_intraday_scanner_settings.py`：遷移 `v109`，建立 `user_intraday_scanner_settings` 資料表
- `nexus_core/services/notification_dispatcher.py`：`notify()`／`notify_many()`／`is_channel_enabled()` 集中推播入口
- `nexus_core/cogs/settings_ui.py`：`AccountSettingsView`、`AccountSettingsModal`、`TradingStrategySelectView`、`RiskAppetiteSelectView`、`RegimeProfileModeSelectView`、`IntradayScannersSelectView`、`NotificationSettingsView`
- `nexus_core/cogs/terminal/cog.py`：`/settings`、`/notif_settings` 指令入口（`_update_settings_impl` 已移除 `enable_psq_watchlist` 參數）
- `nexus_core/ui/watchlist_tags.py`：自選股標籤系統
- `nexus_core/database/migrations/v068_add_trading_strategy.py`：`trading_strategy` 欄位遷移
- `nexus_core/database/migrations/v061_consolidate_notification_settings.py`：通知偏好 4 模組頻道整併遷移（當時為 13 頻道）
- `nexus_core/database/migrations/v078_backfill_advisory_entry_signal.py`：歷史遷移快照，當時以 `heartbeat_symbol_deep` 回填 `advisory_entry_signal`（該頻道已於 `v106` 退役，歷史遷移不改動）
- `nexus_core/database/migrations/v097_add_wall_break_tables.py`：建立牆錨點與事件表，並依當時的 `alpha_price_volume_watch` 設定回填 `alpha_wall_break`（該兩頻道已於 `v106` 退役，歷史遷移不改動）
- `nexus_core/database/migrations/v081_split_notification_channels.py`：依下行風險影響拆分頻道並以母頻道回填
- `nexus_core/database/migrations/v104_remove_retired_push_channels.py`：刪除五個退役推播頻道與三個舊別名鍵的使用者設定列
- `nexus_core/database/migrations/v106_retire_legacy_watchlist_channels.py`：退役 `advisory_entry_signal`、`alpha_price_volume_watch`、`alpha_wall_break` 並刪除殘留使用者設定列
- `nexus_core/tests/unit/test_retired_push_channels.py`：退役頻道不得殘留於註冊表、別名、預設情境的測試
- `nexus_core/tests/unit/test_rollover_channel_routing.py`：轉倉情境／出場分層 → 頻道對照的窮舉測試
- `nexus_core/database/migrations/v079_add_portfolio_mode.py`：`portfolio_mode` 欄位遷移
- `nexus_core/database/cache.py`：`_KV_CACHE_DEDUP_KEY_PREFIXES` 每日去重旗標清理白名單（含 `mdd_guard_`、`cc_close_`、`push_live_`）
- `nexus_core/services/mdd_guard_service.py`、`nexus_core/market_analysis/mdd_lockout_policy.py`：30D MDD 守門推播（`risk_portfolio_downside`）與紅燈鎖定攔截／出場轉 `BOXX` 原則
- `nexus_core/cogs/trading/cc_close_scheduler.py`、`nexus_core/cogs/embed_builders/alert_embeds/cc_close_alerts.py`：Covered Call 次日平倉提醒與執行推播（`trim_covered_call`）
- `nexus_core/cogs/trading/minus3x_live_scheduler.py`：推播引擎 −3x 清倉實推（`push_engine_p0_risk`；由 `/notif_settings` 控制，無環境變數旗標）
- `nexus_core/cogs/trading/push_engine_dry_run.py`、`nexus_core/cogs/trading/push_engine_ch1.py`：推播引擎即時派發（`push_engine_p0_risk`、`push_engine_p1_entry`、`push_engine_p2_watch`，去重前綴 `push_live_`）
- `nexus_core/tests/unit/test_kv_cache_dedup_whitelist.py`：AST 掃描強制新增去重旗標必須登記白名單
- `nexus_core/tests/unit/test_settings_interactive.py`：互動設定視圖與 Modal 單元測試
- `nexus_core/tests/unit/test_notification_toggles.py`：通知偏好資料庫開關與視圖單元測試
- `nexus_core/tests/unit/test_notification_dispatcher.py`：推播順序（開關 → 去重 → 入列 → 旗標）、設定快取與註冊表衍生值
- `nexus_core/tests/unit/test_notification_dispatch_centralization.py`：AST 強制推播集中化與頻道 key 合法性
