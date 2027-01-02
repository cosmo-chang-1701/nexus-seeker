# 雙自選標的心跳管線架構與排程隔離規格書

> **現況（v1.14.0 → v1.21.0 演進）**：原「15 分鐘雷達批次心跳」的**推播已移除**——`cogs/trading/heartbeat.py`（`heartbeat_watchlist` 雷達 DM）與它衍生的市場情境事件（`market_analysis/scenario_classifier.py`，`intel_market_scenario`）皆已下線，兩個通知頻道由遷移 `v087` 清除。15 分鐘盤中巡邏本身仍在，但只負責總經快取、VIX 黑天鵝警報、edge 自選同步與 **DDP 掃描**（`alpha_market_signals`；自選高 IV 自動推播、NRO 期權掃描、廉價期權與 Re-hedge 推播已移除；見 [`../platform/08_scheduled_jobs_and_background_pipelines.md`](../platform/08_scheduled_jobs_and_background_pipelines.md)）。**30 分鐘盤中掃描管線（`IntradayScanPipeline`）**現僅負責刷新 UOA 快取與執行 GEX 牆突破／跌破資料攝取及 T+1 結算——個股深度心跳推播（`v104`）、進場顧問獨立推播（`advisory_entry_signal`，`v106`）與盤中／跌破牆突破 DM（`alpha_wall_break`，`v106`）均已退役；T+1 確認突破進場／觀察卡收斂派發至統一推播引擎頻道（`push_engine_p1_entry`／`push_engine_p2_watch`），而自選標的進出場主動推播統一由**推播引擎 v2.2（`push_engine_ch1.py`／`push_engine_dry_run.py`）**負責（見 [`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md)）。雷達面板與進場檢核仍可於 `/x` 按需手動查詢。近期另新增兩項能力：(a) `/x` 批次雷達第一頁標頭的**細分主題漲幅共振警示**（`nexus_core/market_analysis/theme_resonance.py`，於 `cogs/unified_terminal/batch_scan.py:487` 計算、由 `cogs/embed_builders/market_embeds.py:3045` 置入第一頁：同一細分主題至少 3 檔非 ETF 個股當日漲幅 > 3.0%，最多顯示 3 個主題／每主題 5 檔）；(b) 推播引擎 v2.2 **新股輕倉事件例外**（`IpoLightEventPhase`，`cogs/trading/push_engine_ipo_event.py`，見 [`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §2.32）。檔名沿用舊稱以維持連結穩定。
>
> **賣 Put 禁令**：`/x` 個股面板的「賣 Put (16Δ)」列與 `/scan` 的 `STO_PUT` 卡片，在負 Gamma、GEX 未知、IVR 未知或 > 80、財報 14 日內時一律禁賣且不給合約／口數（見 [`../valuation_pricing/04_ivr_regime_and_seller_lockout.md`](../valuation_pricing/04_ivr_regime_and_seller_lockout.md) §5.6）。

---

## 1. 核心哲學與適用市場環境

### 1.1 核心哲學
在多租戶的即時金融量化監控系統中，交易員對自選標的的資訊需求可分為兩大維度：
1. **高頻率的廣度快照（Breadth Snapshot）**：全體自選股之 Greeks 牆體、最大痛點、Skew 偏斜與主力 UOA 的批次面板。**現已改為按需查詢**：由 `/x` 經 `RadarDataMixin._fetch_sym_radar_data_slow()` 抓取、`build_radar_scan_embed()` 分頁渲染，不再每 15 分鐘主動推播。
2. **低頻率、高深度的結構掃描與資料管線（Intraday Structure & T+1 Pipeline）**：15 分鐘微觀結構、動態買賣點、1.5 倍 ATR 防洗盤緩衝（Gamma Squeeze SPEAR 攻擊訊號已於 2026-10-17 退役）。個股深度心跳 DM（`v104`）、進場顧問推播（`advisory_entry_signal`，`v106`）及盤中／跌破牆突破 DM（`alpha_wall_break`，`v106`）均已移除；30 分鐘管線（`IntradayScanPipeline`）改為專注於非 green 標的 UOA 快取刷新與 `wall_anchor`／`wall_break_events` 牆突破資料攝取及 T+1 結算，僅將 **T+1 確認突破進場／觀察卡**收斂派發至推播引擎頻道 `push_engine_p1_entry`／`push_engine_p2_watch`（見 [`../microstructure/07_wall_break_verification.md`](../microstructure/07_wall_break_verification.md)）；牆突破另有對齊 15m K 收盤的 :03/:18/:33/:48 快速偵測路徑（`detect_only` 寫庫不推播），沿用盤中掃描快取的評估。自選池即時進場／出場推播則由推播引擎 v2.2 Tier 1／第 0 段探針／RS 龍頭零股／通道 4 承擔（[`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md)）。

重度量化計算與定時迴圈必須物理隔離，否則會阻塞其他盤中任務並因 API 併發過載觸發外部數據源（Finnhub, yfinance）之限流封鎖。因此 30 分鐘管線是獨立的 `asyncio.Task`，不掛在 15 分鐘 `tasks.loop` 之下，並受 `is_memory_safe()`（85% RAM+Swap）閘門約束。

### 1.2 15 分鐘盤中巡邏與 30 分鐘深度掃描對比

| 特性維度 | 15 分鐘盤中巡邏（不再推播自選雷達） | 30 分鐘標的分析中心 2.0 深度掃描 |
| :--- | :--- | :--- |
| **進入點** | `SchedulerCog.dynamic_market_scanner()`（`cogs/trading/scheduler.py`） | `IntradayScanPipeline._run_loop()`<br/>$\to$ `market_analysis/intraday_pipeline/` |
| **排程調度機制** | 盤中時鐘嚴格對齊（`:00`, `:15`, `:30`, `:45`）<br/>透過 `discord.ext.tasks.loop` | 獨立 `asyncio.Task` 背景常駐迴圈，<br/>每輪結束後睡至下一個 `:10`／`:40` ET 時槽（`_seconds_until_next_slot`，最少 60 秒，且相鄰兩輪開始間隔至少 20 分鐘）；另有 `:03`／`:18`／`:33`／`:48` 的牆突破快速偵測路徑 |
| **記憶體閘門** | `is_memory_safe()`，超過 85% 整輪略過 | `is_memory_safe()`，超過 85% 整輪略過，並睡至下一個 `:10`／`:40` 時槽再試 |
| **排程開關與抓價前過濾** | `should_skip_scanner_cycle("market_macro_ddp")` 全員關閉時略過總經／DDP 掃描（RTH 仍執行 `_sync_edge_watchlist()`）；DDP 掃描前先以 `is_scanner_enabled(uid, "market_macro_ddp")` 預過濾收件人與標的，無人可收之標的直接跳過 `run_ddp_scan` | `filter_scanner_users(..., "intraday_watchlist_pipeline")` 過濾啟用使用者（主迴圈與 `:03/:18/:33/:48` 快速偵測路徑皆同，無人啟用即略過）；以每輪共用的 `cycle_evals` 對跨使用者重疊之自選標的僅呼叫一次 `evaluate_watchlist_symbol()` |
| **自選標的相關工作** | edge 自選同步 `_sync_edge_watchlist()`（以 `filter_edge_sync_users()` 過濾開啟 4 項 `EDGE_DEPENDENT_SCANNER_KEYS` 任一者之使用者；未設 `TUNNEL_URL` 或無人啟用時不做任何事）；DDP 掃描（`MarketScanCog`，每位使用者每標的每財季每等級一次；自選高 IV 自動掃描已移除） | `evaluate_watchlist_symbol()`（跨使用者去重共用） $\to$ 非 green 標的每輪刷新一次 UOA 快取（`uoa_refreshed` 跨使用者去重，寫入 `uoa_{SYM}` 與 `uoa_history`）；評估結果供牆突破資料攝取與 T+1 結算使用 |
| **主動推送過濾門檻** | 自選雷達面板與高 IV 自動掃描不推播 | 個股深度心跳、進場顧問與盤中牆突破 DM 皆已移除；非 green 只用來決定是否刷新 UOA 快取；僅 T+1 確認突破進場／觀察卡收斂送出 |
| **通知控制頻道** | `defense_macro_tail_risk`（VIX 黑天鵝警報）、`alpha_market_signals`（DDP）；雷達與情境事件頻道已移除 | T+1 確認突破卡收斂至推播引擎 `push_engine_p1_entry`／`push_engine_p2_watch`；個股深度心跳（`v104`）、`advisory_entry_signal`（`v106`）、`alpha_wall_break`（`v106`）已退役（key 清單見 [`../platform/03_notification_center.md`](../platform/03_notification_center.md)） |
| **進階進攻模組** | 無 | 無（Gamma Squeeze 進階進攻引擎已於 2026-10-17 退役） |
| **統一推播引擎接手** | 無 | 進場顧問推播（`advisory_entry_signal`）已由 `v106` 退役（`/x` 進場檢核頁籤 `symbol_view.py::btn_entry_rules` 仍保留呼叫 `entry_advisor.py::_evaluate_squeeze_long` 與左／做空／Regime 評估器，`evaluate_entry_advice` 為對應協調函式）；自選標的盤中進場／出場推播統一由 `push_engine_ch1.py`／`push_engine_dry_run.py` 執行 Tier 1／第 0 段探針／RS 龍頭零股／通道 4 掃描並經 `push_engine_p0_risk`／`push_engine_p1_entry`／`push_engine_p2_watch` 派發（卡片含多頭停損觸價 P0、CC 賣出 P1、通道 4 路徑 C 財報後 PEAD P1、STO 暫定封頂與翻多前哨 P2；每輪先做持倉同步，見 [`11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §3.8.1） |

---

## 2. 數學模型與量化推導

### 2.1 共享雷達快取命中率與補抓成本
設註冊用戶數為 $U$，平均每位用戶自選清單包含 $K$ 檔標的，自選標的聯集為 $S$：
$$S = \bigcup_{u=1}^U \text{Watchlist}_u, \quad |S| \le U \times K$$

持倉監控（`portfolio_monitor.py`）會先查 `bot._latest_radar_data_cache`（300 秒保鮮窗）。這份共享快取原本由 15 分鐘雷達的 Pass 2 寫入；雷達推播移除後**已無寫入端**，命中率 $h = 0$，每輪實際補抓次數退化為：
$$N_{\text{fetch}} = (1 - h) \times |S_{\text{candidate}}| = |S_{\text{candidate}}|$$
其中 $S_{\text{candidate}}$ 為本輪需要 radar 的去重持倉標的集合。補抓一律經 `Semaphore(3)` 限流，並由 `SingleFlightManager` 去重同時在途的請求；讀取端保留，日後若有其他迴圈寫入快取可直接受益。

### 2.2 30 分鐘動態買賣點與 1.5x ATR 防洗盤停損模型
30 分鐘深度掃描調用 `calculate_dynamic_trading_signals`，計算絕對防守線，過濾下影線流動性獵殺（Liquidity Grab）：
$$StopLoss_{\text{anti\_washout}} = PutWall - 1.5 \times ATR_{14}$$

買進與賣出參考價位：
$$Price_{\text{buy}} = \max\left(PutWall, Spot \times (1 - 0.5 \times EM_{\%})\right)$$
$$Price_{\text{sell}} = \min\left(CallWall, Spot \times (1 + 0.5 \times EM_{\%})\right)$$

### 2.3 交易時段 Phase A/B/C 三態劃分模型
30 分鐘管線依據 NYSE 行事曆即時劃分當前盤中階段：
$$\text{Phase} = \begin{cases}
\text{Phase A (開盤衝擊與價格發現)} & t_{\text{open}} \le t_{\text{now}} < t_{\text{open}} + 60 \text{ 分鐘} \\
\text{Phase B (盤中趨勢與結構均衡)} & t_{\text{open}} + 60 \text{ 分鐘} \le t_{\text{now}} < t_{\text{close}} - 60 \text{ 分鐘} \\
\text{Phase C (尾盤結算與做市商對沖)} & t_{\text{close}} - 60 \text{ 分鐘} \le t_{\text{now}} \le t_{\text{close}} \\
\text{Closed (閉市待機)} & \text{其他時段}
\end{cases}$$
當 $\text{Phase} = \text{Closed}$ 時，管線自動進入 600 秒休眠循環（`pipeline.py:834`；非 Leader 待機為 `pipeline.py:789`）。深度掃描本身不以固定 30 分鐘間隔執行：每輪結束後睡至下一個 `:10`／`:40` ET 時槽（見 §1.2）。

---

## 3. 決策邏輯與狀態機 / 流程圖

### 3.1 15 分鐘盤中巡邏與 30 分鐘深度掃描並行運行拓撲

```mermaid
flowchart TD
    subgraph Pipeline1 ["15 分鐘盤中巡邏 (不再推播自選雷達)"]
        CronTrigger(["Cron 排程: :00, :15, :30, :45"]) --> P1_Leader{是否為 Leader 實例<br/>且美股開盤中?}
        P1_Leader -- 否 --> P1_End([略過])
        P1_Leader -- 是 --> P1_Mem{"is_memory_safe()?"}
        P1_Mem -- 否 --> P1_End
        P1_Mem -- 是 --> P1_Gate{"should_skip_scanner_cycle<br/>('market_macro_ddp')?"}
        P1_Gate -- 是 --> P1_EdgeOnly["RTH 仍執行 _sync_edge_watchlist()<br/>後結束本輪"] --> P1_End
        P1_Gate -- 否 --> Macro["第 1 步：總經快取 (SPX/VIX/US10Y/WTI/VTS)<br/>與 VIX 黑天鵝警報 (filter_scanner_users)"]
        Macro --> EdgeSync["第 2 步：_sync_edge_watchlist()<br/>(依 filter_edge_sync_users 過濾；未設 TUNNEL_URL 略過)"]
        EdgeSync --> DDPScan["第 3 步：MarketScanCog DDP（每位使用者每財季每等級一次）<br/>（先依 is_scanner_enabled 預過濾；高 IV 自動掃描已移除）"]
    end

    subgraph Pipeline2 ["管線二：30 分鐘盤中結構掃描 (UOA 與牆突破)"]
        LoopTrigger(["獨立 Task: 對齊 :10／:40 ET 時槽循環"]) --> P2_Leader{"動態檢查 Leader 狀態<br/>getattr(bot, '_is_leader_instance')"}
        P2_Leader -- 否 --> SleepLeader["休眠 600 秒等待選舉"] --> LoopTrigger
        P2_Leader -- 是 --> CheckMarket{美股開盤中?}
        CheckMarket -- 否 --> SleepClosed["休眠 600 秒待機"] --> LoopTrigger
        CheckMarket -- 是 --> EvalPhase["計算 Phase A/B/C 時段"]
        EvalPhase --> P2_Mem{"is_memory_safe()?"}
        P2_Mem -- 否 --> LoopSleepMem["睡至下一個 :10／:40 時槽，整輪略過"] --> LoopTrigger

        P2_Mem -- 是 --> P2_Gate{"filter_scanner_users<br/>('intraday_watchlist_pipeline') 非空?"}
        P2_Gate -- 否 --> LoopSleepMem
        P2_Gate -- 是 --> EvalSymbol["evaluate_watchlist_symbol()<br/>以 cycle_evals 跨使用者去重計算微觀結構, Greeks, ATR"]
        EvalSymbol --> CheckAlert{"tactical.alert_level != 'green'?"}
        CheckAlert -- 是 (非綠色警報) --> UoaRefresh["刷新 UOA 快取 (每輪每標的一次)<br/>不推送任何 DM"]
        CheckAlert -- 否 (綠色常態) --> WallBreak
        UoaRefresh --> WallBreak["WallBreakMonitor<br/>牆錨點／事件寫庫與 T+1 結算"]
        WallBreak --> T1Check{"T+1 確認突破<br/>且未觸 MDD 紅燈鎖?"}
        T1Check -- 是 --> T1Push["收斂派發至推播引擎<br/>push_engine_p1_entry / push_engine_p2_watch<br/>(push_live_t1_*)"]
        T1Check -- 否 --> LoopSleep
        T1Push --> LoopSleep
        LoopSleep["await asyncio.sleep(_seconds_until_next_slot(...))<br/>睡至下一個 :10／:40 時槽"]
        LoopSleep --> LoopTrigger
    end
```

---

## 4. 關鍵具名常數與物理約束

| 常數名稱 | 數值 / 門檻 | 物理約束與代碼意涵 | 程式碼檔案路徑 |
| :--- | :--- | :--- | :--- |
| `chunk_size`（區域變數） | `10` 檔 / 頁 | `build_radar_scan_embed()` 內雷達批次掃描 Embed 每頁封裝上限（防 4096 溢位；目前僅 `/x` 使用） | `nexus_core/cogs/embed_builders/market_embeds.py:1523` |
| `_PIPELINE_SLOT_MINUTES` | `(10, 40)`（每小時 :10／:40 ET） | 深度掃描的時槽對齊點；每輪結束（或因記憶體閘門略過）後經 `_seconds_until_next_slot` 睡至下一個時槽 | `nexus_core/market_analysis/intraday_pipeline/pipeline.py:41` |
| `_WALL_BREAK_FAST_SLOT_MINUTES` | `(3, 18, 33, 48)`（每小時 :03／:18／:33／:48 ET） | GEX 牆突破快速偵測的時槽，沿用深度掃描快取的評估（`detect_only` 寫庫不推播） | `nexus_core/market_analysis/intraday_pipeline/pipeline.py:45` |
| `_MIN_SLOT_SLEEP_SECONDS` / `_MIN_SCAN_GAP_SECONDS` | `60.0` 秒 / `20 × 60` 秒 | 時槽睡眠下限（避免同一分鐘重複執行）；相鄰兩輪掃描開始時間的最小間隔（避免開盤／重啟後首輪不在時槽上而背靠背重複抓取與評估） | `nexus_core/market_analysis/intraday_pipeline/pipeline.py:51`、`:57` |
| 休市／非 Leader 待機（字面值） | `600` 秒 (10 分鐘) | 休市時於 `_run_loop` 內 `asyncio.sleep(600)`（`:834`）；非 Leader 實例同為 600 秒探測（`:789`） | `nexus_core/market_analysis/intraday_pipeline/pipeline.py:789`、`:834` |
| `THEME_RESONANCE_MIN_STOCKS` / `THEME_RESONANCE_MIN_GAIN_PCT` | `3` 檔 / `3.0` % | `/x` 批次雷達第一頁標頭主題共振警示門檻（同細分主題非 ETF 個股當日漲幅嚴格大於 3.0%，最多顯示 3 主題／每主題 5 檔） | `nexus_core/market_analysis/theme_resonance.py` |
| `MEMORY_SAFETY_THRESHOLD` | `85.0` % (RAM+Swap) | 30 分鐘深度掃描與 15 分鐘巡邏的記憶體閘門；超過即整輪略過 | `nexus_core/services/llm_service.py:27` |
| `ANTI_WASHOUT_ATR_MULT` | `1.50` (1.5x) | 自選標的深度掃描的買賣點 ATR 緩衝（**與持倉停損無關**，見下方消歧義） | `nexus_core/market_analysis/signal_calculator.py` |
| `NOTIF_CHANNEL_RADAR`（已移除） | `"heartbeat_watchlist"` / `"intel_market_scenario"` | 15 分鐘雷達與情境事件的舊通知開關；推播來源已下線，migration `v087` 刪除殘留設定列 | `nexus_core/database/migrations/v087_remove_watchlist_radar_channels.py` |
| 退役自選頻道（`v106`） | `advisory_entry_signal`、`alpha_price_volume_watch`、`alpha_wall_break` | 舊版進場顧問、價量警報與獨立牆突破頻道已由遷移 `v106` 退役，並由統一推播引擎頻道取代 | `nexus_core/database/migrations/v106_retire_legacy_watchlist_channels.py` |
| `_ADVICE_CACHE_MAX_SIZE` | `256` | `/x` 進場檢核結果記憶（鍵 `(strategy:symbol, 15 分鐘 bar)`，必含 strategy），`BoundedCache` LRU | `nexus_core/market_analysis/intraday_pipeline/entry_advisor.py` |
| `EDGE_DEPENDENT_SCANNER_KEYS` | 4 項（`market_macro_ddp`、`intraday_watchlist_pipeline`、`portfolio_risk_monitor`、`push_engine`） | 決定 `_sync_edge_watchlist()` 是否納入該使用者自選／持倉標的同步之邊緣依賴排程集合 | `nexus_core/database/intraday_scanner_registry.py` |

---

## 5. 邊界條件、風控熔斷與例外處理

### ⚠️ 三個 ATR 倍數的消歧義（刻意分歧，不得合併）

系統中有三個外觀相近、語意完全不同的 ATR 倍數，過去已有人嘗試「去重」而險些改錯：

| 常數 | 值 | 語意 | 檔案 |
| :--- | :--- | :--- | :--- |
| `ANTI_WASHOUT_ATR_MULT` | `1.5` | **自選標的深度掃描**的建議買/賣點緩衝（`suitable_buy -= 1.5 × ATR`）。這是給尚未持倉的觀察標的算進場價位用的，不是停損 | `market_analysis/signal_calculator.py` |
| `_MICROSTRUCTURE_SL_STRUCTURAL_ATR_MULT` | `0.5` | **既有持倉**雙軌停損的軌道一實際停損（`anchor ∓ 0.5 × ATR₁₅ₘ`）。`/x` 雷達灰階戰術建議的「防守位」（`PutWall − 0.5 × ATR₁₅ₘ`，缺 ATR 時即 PutWall）也直接引用此常數，顯示值與引擎實際停損一致 | `dynamic_rollover/constants.py` |
| `_ROOM_STOP_ATR_15M_MULTIPLIER` | `0.5` | **動態空間門檻**推導 `Risk_actual` 用的停損墊片 | `market_analysis/room_threshold.py` |

後兩者**必須恆等**（見 [`../strategies/06_dynamic_adaptive_room_threshold.md`](../strategies/06_dynamic_adaptive_room_threshold.md) §5.4 的同步不變式，有單元測試鎖定）；第一個與它們**無關**，改動任一個都不該連動其餘兩個。此處的處理原則比照本專案對多種 `gamma_cliff_level` 公式的既有慣例：概念不同的模型不應為了去重而強行統一。

### 5.1 動態 Leader Election 實例鎖定禁忌
- **嚴禁在 `__init__` 建構時鎖定**：Discord Bot 的 Cogs 載入於 `setup_hook` 階段，而分散式叢集的 Leader 選舉是在 `on_ready` 事件後由 `bot._leader_lock_loop` 動態確立。若在建構時進行 `if not bot._is_leader_instance: return`，將導致管線永遠無法啟動。
- **逐輪動態檢查**：必須在 `_run_loop` 每一輪迴圈開頭檢查 `getattr(self.bot, "_is_leader_instance", True)`。若非 Leader 實例，進入 600 秒休眠，若運行中 Leader 身分轉移，管線可自適應接管或讓出。

### 5.2 Analyst Agent 開關隔離原則
- 舊架構曾錯誤將整條 30 分鐘深度掃描嵌套在 `if not ctx.enable_analyst_agent: continue` 條件下，由於該欄位資料庫預設為 0 且無前端指令可配置，導致深度推播長期遭全域靜默。
- 現行架構徹底解耦：Gamma Squeeze SPEAR 已於 2026-10-17 退役（見 [`../microstructure/06_gamma_squeeze_engine_and_spear.md`](../microstructure/06_gamma_squeeze_engine_and_spear.md)），`enable_analyst_agent` 僅控制 AI 評論；30 分鐘盤中管線不受它約束，其唯一主動推播（T+1 確認突破進場／觀察卡）已收斂受 `/notif_settings` 之 `push_engine_p1_entry`／`push_engine_p2_watch` 控制（原 `advisory_entry_signal` 與 `alpha_wall_break` 已於遷移 `v106` 退役）。

### 5.3 綠色常態過濾（Alert Level Gating）
- 個股 30 分鐘深度心跳 DM（`v104`）與進場顧問背景推播（`v106`）皆已移除：`tactical.alert_level != "green"`（例如出現超跌磁吸、需防壓回、突破阻力或負 Gamma 警戒）現在只決定該標的每輪是否刷新一次 UOA 快取（跨使用者共用。注意：`detect_uoa` 會吞下抓取錯誤並回傳空清單，因此抓取失敗時 `uoa_{sym}` 會被空清單覆蓋；只有例外逸出 `detect_uoa` 時才略過寫入），供推播引擎與後續分析取用。

### 5.4 進場顧問背景推播退役與 `/x` 即時檢核共用邊界
- **背景推播已退役**：原本掛在 `IntradayScanPipeline` 使用者迴圈內的進場顧問背景獨立派發與其外層總乾跑環境旗標已隨遷移 `v106` 移除，`advisory_entry_signal` 頻道退役；自選標的盤中進出場主動推播統一由推播引擎 v2.2 Tier 1／第 0 段探針／RS 龍頭零股／通道 4（[`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md)）執行。
- **`/x` 按需進場檢核保留**：`/x` 終端「🔐 進場鐵律檢核」頁籤（`cogs/unified_terminal/symbol_view.py::btn_entry_rules`）依 `/settings` 的 `trading_strategy` 直接呼叫左側鐵律、做空鐵律或 `classify_dynamic_regime()`，多頭擠壓路徑則呼叫 `market_analysis/intraday_pipeline/entry_advisor.py::_evaluate_squeeze_long()`（同模組另保留協調函式 `evaluate_entry_advice()` 封裝完整三路分派與停損 `compute_reference_stop()`、目標 `resolve_effective_target()`、做空價位 `build_short_entry_levels()`）。此互動檢核**永不觸發任何 DM**；惟當 `ENABLE_REGIME_EVALUATION_LOG` 開啟時，仍會以 `source="SYMBOL_VIEW"` 將前向評估紀錄批次寫入 `regime_evaluation_log`（僅 `/x` 主面板概覽的擠壓顯示不呼叫 `evaluation_recorder`）。

---

## 6. 核心程式碼檔案路徑關聯

- `nexus_core/cogs/trading/scheduler.py`
  - `dynamic_market_scanner`: 15 分鐘盤中巡邏（總經快取、VIX 黑天鵝、edge 同步、DDP 掃描；受 `market_macro_ddp` 門控，高 IV 自動推播與自選雷達 DM 已移除）
  - `_sync_edge_watchlist`: 透過 `filter_edge_sync_users()` 篩選已開啟任一邊緣依賴排程（`EDGE_DEPENDENT_SCANNER_KEYS`）的使用者後，同步去重後的自選標的與持倉 priority 清單給 `nexus_edge_scraper`
- `nexus_core/services/intraday_scanner_gate.py`、`nexus_core/database/intraday_scanner_registry.py`
  - 盤中排程開關門控輔助（`should_skip_scanner_cycle`、`filter_scanner_users`、`is_scanner_enabled`、`filter_edge_sync_users`）與 10 項 `IntradayScannerKey`／`EDGE_DEPENDENT_SCANNER_KEYS` 註冊表
- `nexus_core/cogs/trading/scan.py`
  - `MarketScanCog`: 15 分鐘 DDP 掃描（自動模式前先以 `is_scanner_enabled(uid, "market_macro_ddp")` 預過濾）
- `nexus_core/cogs/trading/push_engine_ch1.py`、`nexus_core/cogs/trading/push_engine_dry_run.py`、`nexus_core/cogs/trading/push_engine_ipo_event.py`
  - 推播引擎 v2.2 統一自選掃描（Tier 1／第 0 段探針／RS 龍頭零股／通道 4／新股輕倉事件例外 `IpoLightEventPhase`）與追蹤持倉出場派發
- `nexus_core/market_analysis/intraday_pipeline/pipeline.py`
  - `IntradayScanPipeline`: 30 分鐘盤中掃描管線類別與 `_run_loop` 調度狀態機（含 `is_memory_safe()` 閘門）
  - `WallBreakMonitor`（`nexus_core/services/wall_break_service.py`）: 每輪對自選標的偵測 GEX 牆突破／跌破與 T+1 結算；確認突破經 `services/wall_break_entry_service.py` 做進場評估（結算當輪，及 11:30–15:20 ET 的升級重估；`detect_only` 快速路徑只寫庫不結算不推播），收斂派發至 `push_engine_p1_entry`／`push_engine_p2_watch`（盤中 CANDIDATE 與 T+1 跌破 DM 已退役）
  - `_refresh_uoa_cache`: 每輪每個非 green 標的刷新一次 UOA 快取（`uoa_{SYM}`）與 `uoa_history`，不推播
- `nexus_core/market_analysis/intraday_pipeline/entry_advisor.py`
  - `_evaluate_squeeze_long`（由 `cogs/unified_terminal/symbol_view.py::btn_entry_rules` 呼叫）與 `evaluate_entry_advice`（統一三路策略協調函式）：`/x`「🔐 進場鐵律檢核」頁籤專用之擠壓評估、進場確認與價位計算（背景推播路徑已退役）
- `nexus_core/cogs/embed_builders/portfolio_embeds.py`
  - `create_entry_rules_embed`: 進場鐵律 Embed（`/x` 頁籤專用；開盤後 30 分鐘前附加「⏰ 期權鏈開盤重算提醒」，純呈現不改任何判定）
  - 提醒時刻來自 `market_time.get_options_chain_recompute_ready_at`：盤前快照的 GEX／OI 為前一交易日快取（OI 盤中不更新），以 NYSE 開盤＋30 分鐘重算後的 Gamma Flip／CallWall 盈虧比為準；台灣時間由美東時刻動態換算（夏令 22:00、冬令 23:00），已過該時刻或行事曆查詢失敗時不顯示
- `nexus_core/market_analysis/signal_calculator.py`
  - `calculate_dynamic_trading_signals`: 動態買賣點與 1.5x ATR 防洗盤緩衝停損計算
- `nexus_core/cogs/embed_builders/market_embeds.py`
  - `build_radar_scan_embed`: 雷達 10 檔分頁 Embed 建構器（目前僅 `/x` 手動查詢使用；第 1 頁標頭插入主題共振警示行）
- `nexus_core/market_analysis/theme_resonance.py`、`nexus_core/cogs/unified_terminal/batch_scan.py`
  - 細分主題漲幅共振純函式偵測模組與 `/x` 批次雷達整合點（`batch_scan.py:487` 呼叫 `_compute_theme_resonance_line()`，於 `market_embeds.py:3045` 寫入第 1 頁標頭）
