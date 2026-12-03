# 雙自選標的心跳管線架構與排程隔離規格書

> **現況（v1.14.0 之後）**：原「15 分鐘雷達批次心跳」的**推播已移除**——`cogs/trading/heartbeat.py`（`heartbeat_watchlist` 雷達 DM）與它衍生的市場情境事件（`market_analysis/scenario_classifier.py`，`intel_market_scenario`）皆已下線，兩個通知頻道由 migration `v087` 清除。15 分鐘盤中巡邏本身仍在，但只負責總經快取、VIX 黑天鵝警報、edge 自選同步與 NRO／DDP／IV 期權掃描（見 [`../platform/08_scheduled_jobs_and_background_pipelines.md`](../platform/08_scheduled_jobs_and_background_pipelines.md)）。自選標的的主動推播只剩本文件的 **30 分鐘深度心跳管線**；雷達面板改為只在 `/x` 手動查詢時產生。檔名沿用舊稱以維持連結穩定。

---

## 1. 核心哲學與適用市場環境

### 1.1 核心哲學
在多租戶的即時金融量化監控系統中，交易員對自選標的的資訊需求可分為兩大維度：
1. **高頻率的廣度快照（Breadth Snapshot）**：全體自選股之 Greeks 牆體、最大痛點、Skew 偏斜與主力 UOA 的批次面板。**現已改為按需查詢**：由 `/x` 經 `RadarDataMixin._fetch_sym_radar_data_slow()` 抓取、`build_radar_scan_embed()` 分頁渲染，不再每 15 分鐘主動推播。
2. **低頻率、高深度的戰術操盤藍圖（In-Depth Tactical Plan）**：15 分鐘微觀結構、動態買賣點、1.5 倍 ATR 防洗盤緩衝、選擇權具體到期日履約價組合（Gamma Squeeze SPEAR 攻擊訊號已於 2026-10-17 退役）。由 30 分鐘深度心跳管線主動推播；同一管線亦對自選標的執行 GEX 牆突破／跌破偵測，以獨立頻道 `alpha_wall_break` 推播（見 [`../microstructure/07_wall_break_verification.md`](../microstructure/07_wall_break_verification.md)）；牆突破另有對齊 15m K 收盤的 :03/:18/:33/:48 快速偵測路徑，沿用深度心跳快取的評估。

重度量化計算與定時迴圈必須物理隔離，否則會阻塞其他盤中任務並因 API 併發過載觸發外部數據源（Finnhub, yfinance）之限流封鎖。因此 30 分鐘管線是獨立的 `asyncio.Task`，不掛在 15 分鐘 `tasks.loop` 之下，並受 `is_memory_safe()`（85% RAM+Swap）閘門約束。

### 1.2 15 分鐘盤中巡邏與 30 分鐘深度心跳對比

| 特性維度 | 15 分鐘盤中巡邏（不再推播自選雷達） | 30 分鐘標的分析中心 2.0 深度心跳 |
| :--- | :--- | :--- |
| **進入點** | `SchedulerCog.dynamic_market_scanner()`（`cogs/trading/scheduler.py`） | `IntradayScanPipeline._run_loop()`<br/>$\to$ `market_analysis/intraday_pipeline/` |
| **排程調度機制** | 盤中時鐘嚴格對齊（`:00`, `:15`, `:30`, `:45`）<br/>透過 `discord.ext.tasks.loop` | 獨立 `asyncio.Task` 背景常駐迴圈，<br/>每輪結束後睡至下一個 `:10`／`:40` ET 時槽（`_seconds_until_next_slot`，最少 60 秒，且相鄰兩輪開始間隔至少 20 分鐘）；另有 `:03`／`:18`／`:33`／`:48` 的牆突破快速偵測路徑 |
| **記憶體閘門** | `is_memory_safe()`，超過 85% 整輪略過 | `is_memory_safe()`，超過 85% 整輪略過，並睡至下一個 `:10`／`:40` 時槽再試 |
| **自選標的相關工作** | edge 自選同步 `_sync_edge_watchlist()`（未設 `TUNNEL_URL` 不做任何事）；NRO／DDP／IV 期權掃描（`MarketScanCog`） | `evaluate_watchlist_symbol()` $\to$ `create_watchlist_signal_embed()` |
| **主動推送過濾門檻** | 自選雷達面板不推播 | **僅當 `tactical.alert_level != "green"` 時發送**<br/>（非綠色警報才推送，杜絕無效打擾） |
| **通知控制頻道** | （`heartbeat_watchlist`、`intel_market_scenario` 已移除） | `/notif_settings` $\to$ `heartbeat_symbol_deep`<br/>（migration `v070` 獨立分離） |
| **進階進攻模組** | 無 | 無（Gamma Squeeze 進階進攻引擎已於 2026-10-17 退役） |
| **進場顧問獨立推播** | 無 | `_dispatch_entry_advisor_alert()`：**僅在心跳為 green 時**評估，依進場路由判定通過才推播：右側與 DYNAMIC Regime II／III／III-B／IV 走多時間框架擠壓規則（推播進場價／停損／檔位與部位比例，無目標價與盈虧比）；LEFT_SIDE 與 DYNAMIC Regime I 走左側鐵律（含目標與盈虧比）；SHORT_SIDE 與 DYNAMIC Regime V 走做空鐵律。獨立通知頻道 `advisory_entry_signal`、**不受 `enable_analyst_agent` 約束**，不新增 `scenario`、不覆寫 `tactical`。預設乾跑（`WATCHLIST_ADVISOR_DRY_RUN`） |

---

## 2. 數學模型與量化推導

### 2.1 共享雷達快取命中率與補抓成本
設註冊用戶數為 $U$，平均每位用戶自選清單包含 $K$ 檔標的，自選標的聯集為 $S$：
$$S = \bigcup_{u=1}^U \text{Watchlist}_u, \quad |S| \le U \times K$$

進場顧問與持倉監控（`portfolio_monitor.py`）都會先查 `bot._latest_radar_data_cache`（300 秒保鮮窗）。這份共享快取原本由 15 分鐘雷達的 Pass 2 寫入；雷達推播移除後**已無寫入端**，命中率 $h = 0$，每輪實際補抓次數退化為：
$$N_{\text{fetch}} = (1 - h) \times |S_{\text{candidate}}| = |S_{\text{candidate}}|$$
其中 $S_{\text{candidate}}$ 為本輪需要 radar 的去重標的集合（進場顧問只評估 green 標的，持倉監控只看持倉標的）。補抓一律經 `Semaphore(3)` 限流，並由 `SingleFlightManager` 去重同時在途的請求；讀取端保留，日後若有其他迴圈寫入快取可直接受益。

### 2.2 30 分鐘動態買賣點與 1.5x ATR 防洗盤停損模型
30 分鐘深度心跳調用 `calculate_dynamic_trading_signals`，計算絕對防守線，過濾下影線流動性獵殺（Liquidity Grab）：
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
當 $\text{Phase} = \text{Closed}$ 時，管線自動進入 600 秒休眠循環（`pipeline.py:902`）。深度心跳本身不以固定 30 分鐘間隔執行：每輪結束後睡至下一個 `:10`／`:40` ET 時槽（見 §1.2）。

---

## 3. 決策邏輯與狀態機 / 流程圖

### 3.1 15 分鐘盤中巡邏與 30 分鐘深度心跳並行運行拓撲

```mermaid
flowchart TD
    subgraph Pipeline1 ["15 分鐘盤中巡邏 (不再推播自選雷達)"]
        CronTrigger(["Cron 排程: :00, :15, :30, :45"]) --> P1_Leader{是否為 Leader 實例<br/>且美股開盤中?}
        P1_Leader -- 否 --> P1_End([略過])
        P1_Leader -- 是 --> P1_Mem{"is_memory_safe()?"}
        P1_Mem -- 否 --> P1_End
        P1_Mem -- 是 --> Macro["第 1 步：總經快取 (SPX/VIX/US10Y/WTI/VTS)<br/>與 VIX 黑天鵝警報"]
        Macro --> EdgeSync["第 2 步：_sync_edge_watchlist()<br/>(未設 TUNNEL_URL 則略過)"]
        EdgeSync --> NRO["第 3 步：MarketScanCog NRO / DDP / IV 期權掃描"]
    end

    subgraph Pipeline2 ["管線二：30 分鐘深度戰術心跳 (深度決策)"]
        LoopTrigger(["獨立 Task: 對齊 :10／:40 ET 時槽循環"]) --> P2_Leader{"動態檢查 Leader 狀態<br/>getattr(bot, '_is_leader_instance')"}
        P2_Leader -- 否 --> SleepLeader["休眠 600 秒等待選舉"] --> LoopTrigger
        P2_Leader -- 是 --> CheckMarket{美股開盤中?}
        CheckMarket -- 否 --> SleepClosed["休眠 600 秒待機"] --> LoopTrigger
        CheckMarket -- 是 --> EvalPhase["計算 Phase A/B/C 時段"]
        EvalPhase --> P2_Mem{"is_memory_safe()?"}
        P2_Mem -- 否 --> LoopSleepMem["睡至下一個 :10／:40 時槽，整輪略過"] --> LoopTrigger

        P2_Mem -- 是 --> EvalSymbol["evaluate_watchlist_symbol()<br/>計算微觀結構, Greeks, ATR"]
        EvalSymbol --> CheckAlert{"tactical.alert_level != 'green'?"}
        CheckAlert -- 否 (綠色常態) --> SkipPush["靜默不推送 (杜絕打擾)"]
        CheckAlert -- 是 (非綠色警報) --> CheckDeepNotif{"用戶開啟<br/>heartbeat_symbol_deep?"}

        CheckDeepNotif -- 是 --> BuildDeepEmbed["組裝 create_watchlist_signal_embed<br/>(含 1.5x ATR 停損與資金藍圖)"]
        CheckDeepNotif -- 否 --> SkipPush
        BuildDeepEmbed --> P2_Queue["呼叫 bot.queue_dm 推送"]

        SkipPush --> AdvisorGate{"alert_level == 'green'<br/>且開啟 advisory_entry_signal?"}
        P2_Queue --> AdvisorGate
        AdvisorGate -- 否 --> LoopSleep
        AdvisorGate -- 是 --> AdvisorRadar["_resolve_candidate_radar()<br/>共享雷達快取(目前無寫入端) → Semaphore(3) 補抓"]
        AdvisorRadar --> AdvisorEval["evaluate_entry_advice()<br/>策略分派（擠壓／左側／做空三路）+ 價位<br/>(記憶化於 strategy:symbol:15m bar)"]
        AdvisorEval --> AdvisorDry{"通過且三個乾跑旗標皆已關閉<br/>且當日 Regime 去重未命中?"}
        AdvisorDry -- 是 --> AdvisorQueue["create_entry_rules_embed → queue_dm<br/>寫入 advisory_entry_ 去重旗標"]
        AdvisorDry -- 否 --> LoopSleep
        AdvisorQueue --> LoopSleep
        LoopSleep["await asyncio.sleep(_seconds_until_next_slot(...))<br/>睡至下一個 :10／:40 時槽"]
        LoopSleep --> LoopTrigger
    end
```

---

## 4. 關鍵具名常數與物理約束

| 常數名稱 | 數值 / 門檻 | 物理約束與代碼意涵 | 程式碼檔案路徑 |
| :--- | :--- | :--- | :--- |
| `RADAR_FETCH_CONCURRENCY` | `3` (Semaphore) | 進場顧問 radar 補抓的併發上限（比照持倉監控的 `Semaphore(3)`） | `nexus_core/market_analysis/intraday_pipeline/pipeline.py:86` |
| `RADAR_CHUNK_SIZE` | `10` 檔 / 頁 | 雷達批次掃描 Embed 每頁封裝上限（防 4096 溢位；目前僅 `/x` 使用） | `nexus_core/cogs/embed_builders/market_embeds.py:401` |
| `_PIPELINE_SLOT_MINUTES` | `(10, 40)`（每小時 :10／:40 ET） | 深度心跳的時槽對齊點；每輪結束（或因記憶體閘門略過）後經 `_seconds_until_next_slot` 睡至下一個時槽 | `nexus_core/market_analysis/intraday_pipeline/pipeline.py:29` |
| `_WALL_BREAK_FAST_SLOT_MINUTES` | `(3, 18, 33, 48)`（每小時 :03／:18／:33／:48 ET） | GEX 牆突破快速偵測的時槽，沿用深度心跳快取的評估（`detect_only`） | `nexus_core/market_analysis/intraday_pipeline/pipeline.py:33` |
| `_MIN_SLOT_SLEEP_SECONDS` / `_MIN_SCAN_GAP_SECONDS` | `60.0` 秒 / `20 × 60` 秒 | 時槽睡眠下限（避免同一分鐘重複執行）；相鄰兩輪掃描開始時間的最小間隔（避免非綠標的收到重複 DM） | `nexus_core/market_analysis/intraday_pipeline/pipeline.py:39`、`:45` |
| 休市／非 Leader 待機（字面值） | `600` 秒 (10 分鐘) | 休市時於 `_run_loop` 內 `asyncio.sleep(600)`；非 Leader 實例同為 600 秒探測 | `nexus_core/market_analysis/intraday_pipeline/pipeline.py`：休市 `:902`；非 Leader `:857` |
| `MEMORY_SAFETY_THRESHOLD` | `85.0` % (RAM+Swap) | 30 分鐘深度心跳與 15 分鐘巡邏的記憶體閘門；超過即整輪略過 | `nexus_core/services/llm_service.py:13` |
| `ANTI_WASHOUT_ATR_MULT` | `1.50` (1.5x) | 自選標的心跳的買賣點 ATR 緩衝（**與持倉停損無關**，見下方消歧義） | `nexus_core/market_analysis/signal_calculator.py` |
| `NOTIF_CHANNEL_RADAR`（已移除） | `"heartbeat_watchlist"` / `"intel_market_scenario"` | 15 分鐘雷達與情境事件的舊通知開關；推播來源已下線，migration `v087` 刪除殘留設定列 | `nexus_core/database/migrations/v087_remove_watchlist_radar_channels.py` |
| `NOTIF_CHANNEL_DEEP` | `"heartbeat_symbol_deep"` | 30 分鐘深度心跳通知開關名稱（migration v070） | `nexus_core/database/notifications.py` |
| `NOTIF_CHANNEL_ADVISORY_ENTRY` | `"advisory_entry_signal"` | 進場顧問通知開關名稱（migration `v078` 以 `heartbeat_symbol_deep` 回填，避免已靜音者被自動訂閱） | `nexus_core/database/notifications.py` |
| `WATCHLIST_ADVISOR_DRY_RUN` | `true`（預設） | 進場顧問乾跑：只寫 log 與前向紀錄、不推播、**不寫去重旗標**。本旗標是所有進場顧問路徑的總閘門；擠壓路徑另須 `SQUEEZE_ENTRY_DRY_RUN`、做空方向另須 `SHORT_ENTRY_DRY_RUN` 已關閉才會推播——本路徑不經持倉監控的派發迴圈，三道閘門由派發函式自行檢查 | `nexus_core/config.py` |
| `_RADAR_FRESH_WINDOW_SECONDS` | `300.0` 秒 | 進場顧問取用 `bot._latest_radar_data_cache` 的保鮮窗；超過即經 `_fetch_sym_radar_data_slow` 補抓（Semaphore(3)）。原寫入端（15 分鐘雷達）已移除，快取目前恆為空，補抓是常態 | `nexus_core/market_analysis/intraday_pipeline/entry_advisor.py` |
| `_ADVICE_CACHE_MAX_SIZE` | `256` | 進場顧問結果記憶（鍵 `(strategy:symbol, 15 分鐘 bar)`，必含 strategy），`BoundedCache` LRU | `nexus_core/market_analysis/intraday_pipeline/entry_advisor.py` |

---

## 5. 邊界條件、風控熔斷與例外處理

### ⚠️ 三個 ATR 倍數的消歧義（刻意分歧，不得合併）

系統中有三個外觀相近、語意完全不同的 ATR 倍數，過去已有人嘗試「去重」而險些改錯：

| 常數 | 值 | 語意 | 檔案 |
| :--- | :--- | :--- | :--- |
| `ANTI_WASHOUT_ATR_MULT` | `1.5` | **自選標的心跳**的建議買/賣點緩衝（`suitable_buy -= 1.5 × ATR`）。這是給尚未持倉的觀察標的算進場價位用的，不是停損 | `market_analysis/signal_calculator.py` |
| `_MICROSTRUCTURE_SL_STRUCTURAL_ATR_MULT` | `0.5` | **既有持倉**雙軌停損的軌道一實際停損（`anchor ∓ 0.5 × ATR₁₅ₘ`）。`/x` 雷達灰階戰術建議的「防守位」（`PutWall − 0.5 × ATR₁₅ₘ`，缺 ATR 時即 PutWall）也直接引用此常數，顯示值與引擎實際停損一致 | `dynamic_rollover/constants.py` |
| `_ROOM_STOP_ATR_15M_MULTIPLIER` | `0.5` | **動態空間門檻**推導 `Risk_actual` 用的停損墊片 | `market_analysis/room_threshold.py` |

後兩者**必須恆等**（見 [`../strategies/06_dynamic_adaptive_room_threshold.md`](../strategies/06_dynamic_adaptive_room_threshold.md) §5.4 的同步不變式，有單元測試鎖定）；第一個與它們**無關**，改動任一個都不該連動其餘兩個。此處的處理原則比照本專案對多種 `gamma_cliff_level` 公式的既有慣例：概念不同的模型不應為了去重而強行統一。

### 5.1 動態 Leader Election 實例鎖定禁忌
- **嚴禁在 `__init__` 建構時鎖定**：Discord Bot 的 Cogs 載入於 `setup_hook` 階段，而分散式叢集的 Leader 選舉是在 `on_ready` 事件後由 `bot._leader_lock_loop` 動態確立。若在建構時進行 `if not bot._is_leader_instance: return`，將導致管線永遠無法啟動。
- **逐輪動態檢查**：必須在 `_run_loop` 每一輪迴圈開頭檢查 `getattr(self.bot, "_is_leader_instance", True)`。若非 Leader 實例，進入 600 秒休眠，若運行中 Leader 身分轉移，管線可自適應接管或讓出。

### 5.2 Analyst Agent 開關隔離原則
- 舊架構曾錯誤將整條 30 分鐘心跳嵌套在 `if not ctx.enable_analyst_agent: continue` 條件下，由於該欄位資料庫預設為 0 且無前端指令可配置，導致深度心跳長期遭全域靜默。
- 現行架構徹底解耦：Gamma Squeeze SPEAR 已於 2026-10-17 退役（見 [`../microstructure/06_gamma_squeeze_engine_and_spear.md`](../microstructure/06_gamma_squeeze_engine_and_spear.md)），`enable_analyst_agent` 僅控制 AI 評論；深度戰術心跳本體一律只受 `/notif_settings` 中的 `heartbeat_symbol_deep` 通道控制。

### 5.3 綠色常態過濾（Alert Level Gating）
- 為防止交易員在行情平淡時遭受資訊疲勞，30 分鐘深度心跳設有嚴格過濾：當且僅當 `tactical.alert_level != "green"`（例如出現超跌磁吸、需防壓回、突破阻力或負 Gamma 警戒）時，才啟動 Embed 建構與 DM 發送。
- 心跳本體的三個出口（SHIELD／premium-harvest／WAIT）**沒有「進場」路由**，標的正常上漲時一律是 green、永不推播。進場買點改由**獨立的進場顧問派發**送達（見下 §5.4），兩者互斥：心跳非 green 時（防禦或收租訊號）進場顧問**不評估**，避免進場訊號蓋過防禦訊號。

### 5.4 進場顧問（`_dispatch_entry_advisor_alert`）的邊界條件
- **不動心跳契約**：`WatchlistTacticalPlan.scenario` Literal（`premium-harvest` / `hard-hedge` / `wait`）與 `nro.py` 零改動；進場顧問原與已退役（2026-10-17）的 SPEAR 並列，現為迴圈內唯一的獨立派發。
- **位置**：呼叫點在使用者／標的迴圈內、心跳推播之後；SPEAR 已於 2026-10-17 退役，前方不再有 `enable_analyst_agent` 閘門。
- **策略分派與 `/x` 一致**：沿用 `/settings` 的 `trading_strategy`（`RIGHT_SIDE`／`LEFT_SIDE`／`SHORT_SIDE`／`DYNAMIC`；未設定時視為 `RIGHT_SIDE`）。`RIGHT_SIDE` 走多時間框架擠壓規則、`LEFT_SIDE` 走左側鐵律、`SHORT_SIDE` 走做空鐵律；`DYNAMIC` 依 Regime 路由（I → 左側、V → 做空、II／III／III-B／IV → 多時間框架擠壓規則）。要收到左側接刀買點須把 `/settings` 切成 `LEFT_SIDE` 或 `DYNAMIC`（後者僅 Regime I 時）。
- **價位沿用單一定義**：停損 `compute_reference_stop()`（牆 ∓ 0.5×ATR₁₅ₘ，**不是**心跳的 `ANTI_WASHOUT_ATR_MULT=1.5`，見 §5 ATR 消歧義）、目標 `resolve_effective_target()`（公式 D）、做空價位 `build_short_entry_levels()`；缺資料時該欄位顯示 N/A，做空價位不合法則 fail-closed 不推播。
- **去重與乾跑**：去重鍵 `advisory_entry_{uid}_{SYMBOL}_{Regime 或策略}_{YYYYMMDD}`（擠壓路徑以等級入鍵：`advisory_entry_{uid}_{SYMBOL}_SQZ_T{n}_{YYYYMMDD}`，同日 T1 升級為 T3 是新訊號、會再發一次）；任何擋下（非 green、頻道關閉、鐵律未過、乾跑）**都不寫旗標**，否則正式開啟當天所有標的都被當日旗標鎖住。
- **前向蒐集**：評估包在 `evaluation_source("WATCHLIST_ADVISOR")`，乾跑期間照常記錄，作為觀察期的資料來源。
- **觀察指標與放行判讀**：主判準是**去重後的實際 DM 總量**而非進場判定通過次數（含擠壓路徑 `ENTRY_SQUEEZE`，計全部路徑開啟時的總量；2026-11-26 使用者決定）（乾跑期間去重結構性失效，直接計數會高估 4～13 倍）；單檔每週 0–2 次僅為次要的異常偵測指標。完整的 SQL 查詢、判定門檻（$\le 5$ 放行／$5\sim15$ 收緊／$>15$ 不放行）與部署前檢查清單見 [`05_calibration_harness_and_forward_collection.md`](05_calibration_harness_and_forward_collection.md) §5.11。

---

## 6. 核心程式碼檔案路徑關聯

- `nexus_core/cogs/trading/scheduler.py`
  - `dynamic_market_scanner`: 15 分鐘盤中巡邏（總經快取、VIX 黑天鵝、edge 同步、NRO 掃描；不再推播自選雷達）
  - `_sync_edge_watchlist`: 同步去重後的自選標的與持倉 priority 清單給 `nexus_edge_scraper`（自已移除的 `heartbeat.py` 搬來）
- `nexus_core/market_analysis/intraday_pipeline/pipeline.py`
  - `IntradayScanPipeline`: 30 分鐘深度監控管道類別與 `_run_loop` 調度狀態機（含 `is_memory_safe()` 閘門）
  - `WallBreakMonitor`（`nexus_core/services/wall_break_service.py`）: 每輪對自選標的偵測 GEX 牆突破／跌破與 T+1 結算；確認突破經 `services/wall_break_entry_service.py` 做進場評估（結算當輪，及 11:30–15:20 ET 的升級重估；`detect_only` 快速路徑兩者皆不做），獨立於心跳警報等級與進場顧問，推播至 `alpha_wall_break`
  - `_dispatch_entry_advisor_alert` / `_resolve_candidate_radar`: 進場顧問獨立派發與 radar 取得（共享快取優先、Semaphore(3) 補抓）
- `nexus_core/market_analysis/intraday_pipeline/entry_advisor.py`
  - `evaluate_entry_advice`: 策略分派（擠壓規則、左側鐵律、做空鐵律三路）、進場確認、價位計算與跨使用者記憶化
- `nexus_core/cogs/embed_builders/portfolio_embeds.py`
  - `create_entry_rules_embed`: 進場鐵律 Embed（進場顧問追加「價位建議」欄位；`/x` 頁籤共用；開盤後 30 分鐘前附加「⏰ 期權鏈開盤重算提醒」，純呈現不改任何判定）
  - 提醒時刻來自 `market_time.get_options_chain_recompute_ready_at`：盤前快照的 GEX／OI 為前一交易日快取（OI 盤中不更新），以 NYSE 開盤＋30 分鐘重算後的 Gamma Flip／CallWall 盈虧比為準；台灣時間由美東時刻動態換算（夏令 22:00、冬令 23:00），已過該時刻或行事曆查詢失敗時不顯示
- `nexus_core/market_analysis/signal_calculator.py`
  - `calculate_dynamic_trading_signals`: 動態買賣點與 1.5x ATR 防洗盤緩衝停損計算
- `nexus_core/market_analysis/option_guidance.py`
  - `derive_watchlist_option_guidance`, `build_watchlist_option_plan`: 選擇權推薦合約規劃
- `nexus_core/cogs/embed_builders/watchlist_embeds.py`
  - `create_watchlist_signal_embed`: 30 分鐘標的分析中心 2.0 專屬 Embed 建構器
- `nexus_core/cogs/embed_builders/market_embeds.py`
  - `build_radar_scan_embed`: 雷達 10 檔分頁 Embed 建構器（目前僅 `/x` 手動查詢使用）
