# 盤前 08:45 預熱與 SQLite Cache-Aside 機制規格書

---

## 1. 核心哲學與適用市場環境

### 1.1 核心哲學
美股選擇權做市商結構計算（如 Net GEX、Call/Put Wall、未平倉合約最大痛點 Max Pain 與預期波幅 Expected Move）涉及龐大的期權鏈（Option Chain）解析與 Black-Scholes 敏感度 Greeks 運算。若將所有計算推遲至盤中用戶發起指令或盤中掃描當下即時運算，將引發兩大架構性崩潰：
1. **Discord 3 秒互動逾時（Interaction Timeout）**：Discord API 要求所有 Slash 指令必須在 3000 毫秒內給予初始回應，否則回傳 `40060 Unknown interaction` 錯誤。
2. **驚群效應與資料庫寫入競爭（Thundering Herd & Lock Contention）**：當多位用戶在開盤瞬間同時查詢熱門標的時，重複的即時運算將迅速耗盡外部 API 限流，並造成 SQLite 寫入鎖死。

Nexus Seeker 確立**「盤前 08:45 ET 全域預熱 ＋ SQLite 本地持久化 ＋ 雙重偏離與時間失效判定 ＋ SingleFlight 併發去重」**之 Cache-Aside 架構，使盤中雷達終端回應時間嚴格壓制在 100ms 內。

### 1.2 適用市場環境與制度角色
- **每日盤前預熱（Pre-Market Pre-warming）**：美東時間 08:45（開盤前 45 分鐘），背景排程全自動彙整所有使用者關注資產，提前完成全鏈 Greeks 與痛點運算。
- **盤中零延遲查詢（Zero-LLM Latency）**：盤中 `/x` 指令與盤中背景排程優先讀取 SQLite 本地快照，以微秒級速度就地渲染。
- **行情劇烈突破之動態自癒刷新**：當現價相較於快取參考價偏離超過 2% 且已跨越 30 秒冷卻期時，系統自動啟動非阻塞動態重算，無縫刷新快取。

---

## 2. 數學模型與量化推導

### 2.1 盤前預熱標的聯集模型
每日 08:45 ET，排程器從資料庫三張核心業務表中提取全站唯一標的聯集：
$$S_{\text{warm}} = \left( \bigcup_{u=1}^U \text{Watchlist}_u \right) \cup \left( \bigcup_{u=1}^U \text{Holdings}_u \right) \cup \left( \bigcup_{u=1}^U \text{ActiveOrders}_u \right)$$

將去重後的標的集合 $S_{\text{warm}}$ 排序，透過 `asyncio.Semaphore(3)` 併發執行期權指標預熱。

### 2.2 SQLite `market_cache` 複合主鍵資料表結構
資料表採用 `(symbol, expiry)` 複合主鍵架構（依據 migration `v052`）：
```sql
CREATE TABLE IF NOT EXISTS market_cache (
    symbol TEXT NOT NULL,
    expiry TEXT NOT NULL,
    max_pain REAL,
    expected_move_lower REAL,
    expected_move_upper REAL,
    reference_spot_price REAL,
    is_stale INTEGER DEFAULT 0,
    calculation_mode TEXT DEFAULT 'OI',
    is_degraded INTEGER DEFAULT 0,
    circuit_breaker_triggered INTEGER DEFAULT 0,
    call_wall REAL,
    previous_call_wall REAL,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (symbol, expiry)
);
```

### 2.3 Cache-Aside 有效性檢核四重閘門
當呼叫 `get_unified_max_pain(symbol, expiry)` 時，系統自 `market_cache` 讀取快照數據，並對比即時現價 $Spot$。

設快取記錄之更新時間戳記為 $t_{\text{updated}}$，當前時間為 $t_{\text{now}}$。快取存續時間（Elapsed Seconds）為：
$$\Delta t = t_{\text{now}} - t_{\text{updated}}$$

現價相對於快取錨定參考價 $RefPrice$ 之相對偏離度為：
$$Deviation = \frac{|Spot - RefPrice|}{RefPrice}$$

快取判定為有效的四重充要條件：
$$\text{is\_cache\_valid} = \begin{cases}
\text{True} & \text{若 } \Delta t < _MARKET\_CACHE\_MAX\_AGE\_SECONDS \land \text{is\_stale} = 0 \land \\
             & [(\Delta t < 30.0\text{s}) \lor (\text{is\_mp\_valid} \land Deviation \le 0.02)] \\
\text{False} & \text{否則 (超過 6 小時絕對 TTL，或冷卻期後價格偏離度 > 2%)}
\end{cases}$$

其中：
- **30 秒平滑冷卻期（`MIN_TTL = 30.0`）**：在快取寫入後的 30 秒內，無論價格如何波動，一律強制視為有效，杜絕高頻重複重算。
- **2% 價格偏離度校驗（`Deviation <= 0.02`）**：在 30 秒冷卻期後，若現價波動維持在 $\pm 2\%$ 區間內，快取持續有效。
- **6 小時絕對 TTL 後盾（`_MARKET_CACHE_MAX_AGE_SECONDS = 21600`）**：防範長期橫盤標的因偏離度未超標而導致快取無限期凍結，強制每 6 小時失效重算一次。

### 2.4 SingleFlight 併發去重演算法
當快取失效或發生 Cache Miss 時，若多個協程（例如持倉監控的雷達補抓與用戶即時點擊）同時請求同檔標的，系統利用 `SingleFlightManager` 進行並行請求摺疊：
$$\text{FlightKey} = \text{symbol} + \text{"\_"} + \text{expiry}$$

```python
# 概念實作邏輯
async def execute_single_flight(key, compute_func):
    if key in self._flying_tasks:
        return await self._flying_tasks[key]
    task = asyncio.create_task(compute_func())
    self._flying_tasks[key] = task
    try:
        res = await task
        return res
    finally:
        self._flying_tasks.pop(key, None)
```
所有併發協程共享單次期權鏈抓取與 Greeks 計算結果，並由第一個協程完成單次 SQLite 寫回，徹底杜絕資料庫寫入衝突與算力浪費。

---

## 3. 決策邏輯與狀態機 / 流程圖

### 3.1 Cache-Aside 讀取、校驗與 SingleFlight 刷新流程

```mermaid
flowchart TD
    Req([請求: get_unified_max_pain]) --> ReadQuote[取得最新現價 Spot]
    ReadQuote --> ReadDB[讀取 SQLite: market_cache 表]

    ReadDB --> CacheExist{"快取是否存在<br/>且 force_refresh=False?"}
    CacheExist -- 否 --> TriggerCompute[觸發即時計算管線]
    CacheExist -- 是 --> CheckTTL{"是否超過絕對 TTL?<br/>elapsed >= 21600s"}

    CheckTTL -- 是 --> TriggerCompute
    CheckTTL -- 否 --> CheckCooldown{"處於 30 秒平滑冷卻中?<br/>elapsed < 30.0s"}

    CheckCooldown -- 是 --> CacheHit["🟢 快取命中 (Cache Valid)"]
    CheckCooldown -- 否 --> CheckDeviation{"價格偏離度校驗<br/>|Spot - RefPrice| / RefPrice <= 0.02?"}

    CheckDeviation -- 是 且 mp_valid --> CacheHit
    CheckDeviation -- 否 (偏離 > 2%) --> TriggerCompute

    subgraph SingleFlightBlock ["SingleFlight 併發去重管理器"]
        TriggerCompute --> SF_Check{同 key 運算中?}
        SF_Check -- 是 --> SF_Wait[等待現有 Task 完成並共用結果]
        SF_Check -- 否 --> SF_Execute[啟動新 Task 計算期權鏈與 Greeks]
        SF_Execute --> WriteDB[單次寫回 SQLite market_cache]
        WriteDB --> BroadcastResult[廣播計算結果給所有等待者]
        SF_Wait --> BroadcastResult
    end

    CacheHit --> ReturnResult(["立即回傳指標封裝數據 (延遲 < 100ms)"])
    BroadcastResult --> ReturnResult
```

---

## 4. 關鍵具名常數與物理約束

| 常數名稱 | 數值 / 門檻 | 物理約束與代碼意涵 | 程式碼檔案路徑 |
| :--- | :--- | :--- | :--- |
| `_MARKET_CACHE_MAX_AGE_SECONDS` | `21600` 秒 (6 小時) | 快取絕對生命週期後盾（強制逾期重算） | `nexus_core/market_analysis/sentiment/max_pain.py:21` |
| `MIN_TTL_COOLDOWN` | `30.0` 秒 | 平滑防護最小冷卻時間（冷卻期內不重算） | `nexus_core/market_analysis/sentiment/max_pain.py:206` |
| `DEVIATION_THRESHOLD` | `0.02` (2.0%) | 價格偏離度容許上限（超過則非阻塞重算） | `nexus_core/market_analysis/sentiment/max_pain.py:216` |
| `PRE_WARM_TIME` | `08:45 ET` | 盤前全域標的預熱任務觸發時間點 | `nexus_core/cogs/trading/pre_market.py:34` |
| `PRE_WARM_CONCURRENCY` | `3` (Semaphore) | 盤前預熱併發抓取連線數上限 | `nexus_core/cogs/trading/pre_market.py:98` |
| `COMPOSITE_KEY` | `(symbol, expiry)` | 快取表唯一複合主鍵定義 | `nexus_core/database/migrations/v052_update_market_cache_composite_key.py` |

### 4.1 資料源限制與 TTL 矩陣

資料源只有 **Finnhub 免費方案**與 **Yahoo Finance（yfinance，多數經 edge 代理）**；Alpaca 串流預設關閉，不得假設存在。

| 資料源 | 限制 | 對應設計約束 |
| :--- | :--- | :--- |
| Finnhub 免費 | 60 次/分＋30 次/秒全域上限，超過回 429；`company_eps_estimates` 實測 403 | 靜態／日更資料持久化快取；403 端點負向快取；所有呼叫經 `rate_gate` 的 finnhub 閘門（50 次/分窗口、互動保留 15 次、背景最多 35 次、每秒 burst 3；見 [`07_outbound_rate_gate.md`](07_outbound_rate_gate.md)） |
| Yahoo | 無官方配額，依 IP 觸發 429／`YFRateLimitError`；1m 約 7 天、<1d 約 60 天、1h 約 730 天 | 全部 Yahoo 流量（本地 yfinance＋core→edge 即時 scrape＋`/x` 深度分析的 volume profile）共用 `yahoo_slot()`（`rate_gate` 的 yahoo 閘門）預算與全域 429 冷卻；429 時**不得**改用資料中心 IP 直連；排隊逾時／佇列滿載視為暫時性失敗（`YahooEdgeBusyError`） |
| Yahoo 資料節奏 | 盤中 K 棒在 bar 收盤後才定案；期權約延遲 15 分、OI 日更；除權息調整於開盤前生效 | TTL 對齊 K 棒邊界、edge 快照週期（30 分）與交易時段 |

歷史 K 線記憶體快取（`_history_cache`）到期時間由純函式 `history_cache_expiry(interval, period, now_ts, *, prepost=False)` 決定，不再對所有 interval 固定 6 小時：

| 時段 | interval／period | 到期時間 |
| :--- | :--- | :--- |
| 盤中（含半日市，以 NYSE 行事曆 open／close 為準） | intraday（1m–90m） | 正好在下一根 bar 收盤時刻（不超過收盤）；若抓取當下落在某根 bar 收盤後 60 秒定案寬限內，只快取到寬限結束（下游以牆鐘判斷 bar 收盤，快取不可跨過收盤邊界） |
| 盤中 | 日線以上且 period 屬 `_LIVE_DAILY_PERIODS`（`1d`／`2d`／`5d`，被當現值用的短期日線，如 VIX 期限結構、原油、跳空） | `min(現在 ＋ 15 分鐘, 收盤 ＋ 60 秒)` |
| 盤中 | 其他指標用日線（period ≥ 1mo） | `min(現在 ＋ 6 小時, 收盤 ＋ 60 秒)`（日線不跨過收盤；例：15:00 抓 1y/1d 於 16:01 到期） |
| 盤中 | 未知 interval | 現在 ＋ 15 分鐘（保守） |
| 收盤後 30 分內 | 全部 | 現在 ＋ 5 分鐘（最後一根 bar 仍可能被修正） |
| 23/5 延長／夜盤（`is_equity_extended_hours`，且過了收盤後 30 分） | `prepost=True` 的 intraday（1m–90m） | 以美東午夜為錨對齊下一根 bar 收盤時刻（含 60 秒定案寬限），並封頂於當前 23/5 子時段結束時刻（`get_equity_23x5_window_end_et`，即 `03:00` 維護窗前、`market_open` 或 `20:00`／半日市 `17:00`）；與 `prepost=False` 採獨立 4-tuple 快取鍵 `(symbol, period, interval, True)` 隔離 |
| 23/5 延長／夜盤（同上） | `_LIVE_DAILY_PERIODS`（`1d`／`2d`／`5d`）短期「現值」日線 | 上限 15 分鐘：`max(min(現在 ＋ 15 分鐘, 盤外預設刷新點), 現在 ＋ 60 秒)`（不跨過次一 `08:30 ET`／開盤刷新點） |
| 其餘盤外，交易日開盤前 60 分以前（含維護窗 `03:00–04:00 ET`、延長時段內長週期日線 `1y`/`1mo` 與 `prepost=False` 日內 K 線） | 全部 | 當日 `08:30 ET`（除權息調整於開盤前生效，08:45 預熱需拿到新資料） |
| 開盤前 60 分～開盤 | 全部 | 開盤 ＋ 60 秒 |
| 收盤 30 分後（含 `AFTER_HOURS`／晚間 `OVERNIGHT` `20:00–24:00 ET` 長週期日線與 `prepost=False` 日內 K 線）／週末／假日 | 全部 | 下一交易日 `08:30 ET`；一律不早於現在 ＋ 60 秒 |

**延長時段報價隔離快取（`get_quote(..., include_extended=True)`）**：處於盤外 23/5 活躍延長時段（`OVERNIGHT`／`PRE_MARKET`／`AFTER_HOURS`）且傳入 `include_extended=True` 的個股／ETF，會跳過僅涵蓋 RTH 的 Alpaca 串流並改用隔離快取鍵 `{symbol}__ext`（TTL 仍為 `_QUOTE_CACHE_TTL = 15` 秒），同時要求 Finnhub 時間戳年齡不超過 `_FINNHUB_QUOTE_STALE_THRESHOLD_SECONDS = 300` 秒，逾時即轉向 yfinance `period="2d", interval="5m", prepost=True` 取得最新延長／夜盤成交價與官方前收盤 `pc`。

背景路徑的 intraday（< 1d）`force_refresh=True` 在 `get_history_df` 開頭被忽略，改由上述 bar 對齊快取承接（同一輪多個模組共用同一份）；互動路徑（`/x`，已標記 interactive）與日線 `force_refresh` 行為不變。

**stale-on-error**：抓取失敗（回空）時，僅日線以上（`1d`／`5d`／`1wk`／`1mo`／`3mo`）、period **不屬於** `1d`／`2d`／`5d`（短期現值日線失敗回空 DataFrame）且快取逾期 ≤ 24 小時才回傳過期快取並記 warning；intraday 一律不使用**已過期**的快取（跨 bar 的舊 K 棒比沒有資料更危險）；但抓取失敗（實務上是互動路徑的 `force_refresh`）而 bar 對齊快取**尚未到期**時（尚無新 bar 收盤），回傳該快取並記 warning，其餘維持回空由呼叫端 fail-safe。

**IV 快取**：記憶體 `_IV_CACHE_TTL` 由 900 秒改 1800 秒（edge 期權快照約 30 分鐘才換一次）；盤中 SQLite kv `iv_metrics_*` 年齡超過 `_EDGE_SNAPSHOT_MAX_AGE_SECONDS`（1800 秒）視為 miss 並重算，盤外日鍵整日有效。kv 讀取經 `asyncio.to_thread`，不在 event loop 同步讀 SQLite。

**IV 降級與寫入規則（2026-12）**：盤中從 kv 讀回的 IV 若為盤前資料或非 `LIVE_IV` 來源（`STORED_IV`／`HV_PROXY`），一律略過並重抓。盤中產生的降級 IV（`STORED_IV`／`HV_PROXY`）**不寫入 `kv_cache`**，只以 `_IV_DEGRADED_CACHE_TTL`（60 秒）作記憶體退避，避免降級值被固定 30 分鐘；盤外降級值仍依一般路徑寫入當日 kv 鍵。只有 `LIVE_IV` 寫入 `historical_iv`。kv 日鍵 `iv_metrics_{symbol}_{日期}` 的日期一律取美東日期（`ny_tz`）。`LIVE_IV` 向期權鏈取 `prune_pct=0.20`（現價 ±20% 內合約），候選到期日先剔除已到期者（與美東今日比較，清單中完全無有效日期時才沿用原清單），最多試前兩檔。

> **已知限制（IV 重算）**：重算時未扣除 edge 快照年齡，盤中 IV 最舊約 60 分鐘（期權報價本身亦延遲約 15 分）。

| 常數名稱 | 數值 | 意涵 | 程式碼檔案路徑 |
| :--- | :--- | :--- | :--- |
| `_LIVE_DAILY_PERIODS` | `{"1d", "2d", "5d"}` | 盤中與 23/5 延長時段套用 15 分鐘 TTL 上限且不做 stale 回退之短期「現值」日線集合 | `nexus_core/services/market_data_service/caches.py` |
| `_LIVE_DAILY_TTL_SECONDS` | `900` 秒 | 盤中與 23/5 延長時段短期日線到期上限 | `nexus_core/services/market_data_service/caches.py` |
| `_HISTORY_CACHE_TTL` | `21600` 秒 (6 小時) | 盤中長週期指標日線（`1y`/`1mo` 等）之 TTL 上限（封頂於收盤＋寬限；盤外凍結至 `08:30 ET`） | `nexus_core/services/market_data_service/caches.py` |
| `_BAR_SETTLE_GRACE_SECONDS` | `60` 秒 | bar 收盤後等 Yahoo 定案（寬限內抓取的資料只快取到寬限結束） | `nexus_core/services/market_data_service/caches.py` |
| `_POST_CLOSE_SETTLE_SECONDS`／`_POST_CLOSE_SHORT_TTL_SECONDS` | `1800`／`300` 秒 | 收盤後 30 分內短 TTL | `nexus_core/services/market_data_service/caches.py` |
| `_PRE_OPEN_REFRESH_OFFSET_MINUTES` | `60` 分 | 次交易日開盤前 60 分（08:30 ET）刷新 | `nexus_core/services/market_data_service/caches.py` |
| `_QUOTE_CACHE_TTL`／`_FINNHUB_QUOTE_STALE_THRESHOLD_SECONDS` | `15`／`300` 秒 | 即時報價快取 TTL 與 Finnhub 陳舊時間戳判定門檻（`include_extended=True` 時於 23/5 延長時段同樣生效） | `nexus_core/services/market_data_service/caches.py` |
| `_IV_CACHE_TTL` | `1800` 秒 | IV 記憶體快取，對齊 edge 快照週期 | `nexus_core/market_analysis/sentiment/cache.py` |
| `_IV_DEGRADED_CACHE_TTL` | `60` 秒 | 盤中降級 IV（`STORED_IV`／`HV_PROXY`）之記憶體退避，不寫入 `kv_cache` | `nexus_core/market_analysis/sentiment/iv_metrics.py` |

---

## 5. 邊界條件、風控熔斷與例外處理

### 5.1 熔斷保護標記（Circuit Breaker Triggered）
- 若某標的的期權鏈數據嚴重異常（例如深度價外未平倉量失真導致痛點計算發散），底層算法會標記 `circuit_breaker_triggered = 1`。
- 當 Cache-Aside 讀取到熔斷旗標時，系統安全將 `max_pain` 設為 `None`，並在前端雷達顯示 `--`，嚴禁向交易員輸出未經校準的失真痛點價位。

### 5.2 降級模式（Degraded Calculation Mode）
- 當即時成交量（Volume）不足或缺失時，算法自動切換至純未平倉量模式（`calculation_mode = 'OI'`），並在快取中標註 `is_degraded = 1`。
- 前端 Embed 依此標籤呈現降級狀態，提示交易員該指標主要依賴昨日收盤籌碼分佈。

### 5.3 歷史 Call Wall 位移追蹤（Wall Shift Tracking）
- 每次寫入新快取時，系統保留前次阻力牆價位至 `previous_call_wall` 欄位。
- 透過 $\Delta CallWall = CallWall_{new} - CallWall_{previous}$，系統可直接辨識做市商阻力牆是否發生上移（Call Wall Migration），提供主力資金向上突破或壓制撤除的前瞻信號。

---

## 6. 核心程式碼檔案路徑關聯

- `nexus_core/cogs/trading/pre_market.py`
  - `pre_market_risk_monitor`: 08:45 ET 盤前全域標的預熱排程器
  - `_pre_warm_all_targets`: 提取 Watchlist, Holdings, Orders 並以 `Semaphore(3)` 預熱
- `nexus_core/market_analysis/sentiment/max_pain.py`
  - `get_unified_max_pain`: Cache-Aside 檢核、偏離校驗與調度核心
  - `_MARKET_CACHE_MAX_AGE_SECONDS`: 6 小時絕對過期常數
- `nexus_core/services/market_data_service/caches.py`
  - `history_cache_expiry`: 歷史 K 線依 interval × 交易時段 × `prepost` 決定到期時間（純函式）
- `nexus_core/services/market_data_service/history.py`
  - `get_history_df`: bar 對齊快取（`prepost=True` 採 4-tuple 隔離鍵）、背景 intraday `force_refresh` 忽略、日線 stale-on-error、日內抓取失敗沿用未到期快取
- `nexus_core/services/market_data_service/quote.py`
  - `get_quote`: 支援 `include_extended=True` 延長時段隔離快取（`{symbol}__ext`）與 `2d`/`5m` `prepost=True` 回退
- `nexus_core/market_time.py`
  - `is_equity_extended_hours`、`get_equity_23x5_window_end_et`: 23/5 延長時段判定與子時段結束時刻計算
- `nexus_core/services/single_flight.py`
  - `SingleFlightManager`: 併發去重與防範驚群效應管理器
- `nexus_core/database/market_cache.py`
  - `get_market_cache`, `save_market_cache`: SQLite 快取讀寫持久化介面
- `nexus_core/database/migrations/v052_update_market_cache_composite_key.py`
  - 遷移腳本：建立 `(symbol, expiry)` 複合主鍵結構

---

## 7. 資料源限制與 TTL 矩陣

本節彙整各資料源（Finnhub 免費方案、Yahoo Finance）的限制與對應的快取／讀取年齡約束。矩陣依各 PR 逐步補齊；目前僅記錄 SQLite `kv_cache` 的 fallback 讀取年齡上限。

### 7.1 kv_cache fallback 讀取年齡上限

fallback 路徑（即時資料缺失時回頭讀 SQLite 舊值）一律套用年齡約束，**查無資料、逾期、年齡未知（`updated_at` 解析失敗）一律視為缺值**，由呼叫端走既有的缺值路徑，不改任何策略閘門門檻。讀取函式皆位於 `database/cache.py`：

- `get_kv_cache_fresh(key, max_age_seconds)`：固定秒數上限（`get_kv_cache_with_age` 的薄封裝）。
- `get_kv_cache_session_fresh(key, as_of=None)`：以**交易日**為準的有效性（價位型資料用）。寫入日期直接取 kv 的 `updated_at`（UTC）轉 ET 日期（`get_kv_cache_with_updated_at`），`as_of` 只決定「上一個已收盤交易日」，不再用 now − age 反推（避免 DST 切換日差一小時）。判斷邏輯收斂於 `session_fresh_value(value, updated_at, as_of)`，雷達批次快照（`get_kv_cache_many_with_updated_at`）共用。`market_time.get_last_completed_trading_date` 以 ET 日期為 key 快取當日 NYSE schedule（lru_cache），雷達整輪只建一次。
- `get_fedwatch_probability_fresh()`：回傳 `(prob, is_stale)`（進場閘門／簡報，逾期 `(None, True)`）；`get_fedwatch_probability_last_known()`：回傳最後已知值與 `is_stale`（避險端）。常數 `FEDWATCH_PROB_MAX_AGE_SECONDS`（12 小時）與推導的 `FEDWATCH_PROB_MAX_AGE_HOURS` 定義於 `database/cache.py`，避免 `market_analysis` 反向 import `services`；顯示字串與 log 的「逾 N 小時」皆由此推導。過期警告以 `should_warn_fedwatch_stale(scope, is_stale)` 節流，每段過期期間只記一次，恢復新鮮後重置。

所有 async 呼叫端（`vetoes.py`、`macro_top_escape_defense.py`、`strategy_runner.run_fomc_escape_window_analysis`、`unified_terminal/utils.get_macro_overview_data`）皆以 `await asyncio.to_thread(...)` 讀取，不在 event loop 內同步操作 SQLite。

| 位置 | 約束 | 逾期行為（既有缺值路徑） |
| :--- | :--- | :--- |
| `get_cached_volume_poc` / `get_cached_gex_putwall`（`market_analysis/intraday_pipeline/metrics.py`）與 `/x` 雷達（`cogs/unified_terminal/radar_data.py` 的 `volume_poc_*` 讀取） | 寫入時間（ET 日期）須在 `market_time.get_last_completed_trading_date()` 當天或之後（`market_time.is_cache_age_within_last_session`）：週一可用週五寫入的價位，週五不可用週三的。寫入者僅有盤中 30 分鐘 `IntradayScanPipeline` 與 `/x` 雷達（無盤前預熱寫入） | POC 回退為現價、PutWall 視為 `None`；雷達 POC 視為 0。雷達只在 POC 為本次新計算（`vp_data.hvn`）時寫入，**不存回備援值**，避免刷新自己的年齡 |
| `macro_vix` 回退（`cogs/trading/scheduler.py` 15 分鐘巡邏） | `_VIX_FALLBACK_MAX_AGE_SECONDS` = 40 分鐘（兩個 15 分鐘週期＋餘裕）。僅即時報價才寫入 `macro_vix`，回退值不存回 | 不採用，維持 `is_vix_valid=False` |
| `macro_fedwatch_probability`（`vetoes.py`、`macro_top_escape_defense.py`、`services/calendar_service.py` 的 `get_latest_fedwatch_probability` / `get_latest_fedwatch_info`、`strategy_runner.py`） | `FEDWATCH_PROB_MAX_AGE_SECONDS` = 12 小時（寫入端 4 小時週期 × 3），各處共用同一上限 | **進場閘門**（`vetoes.py`、PYRAMID_ADD）與**簡報**：`prob=None, prob_stale=True`，因子顯示「FedWatch 資料過期（逾 12 小時），不計分」，已知分數為 NORMAL 時 `UNKNOWN`（fail-closed），門檻不變；簡報端 `get_latest_fedwatch_probability` 回傳 `(None, is_fallback, True)`（`get_latest_fedwatch_info` 回傳 4 元組，末項 `is_stale`），**不得**改用 `economic_calendar_events` 備援（同一次寫入的同一個值）或寫死 0.50，過期不顯示舊數字。**無資料（冷啟動，kv 完全無值）**：`get_latest_fedwatch_probability` 回傳 `(None, True, False)`，不查 `economic_calendar_events` 備援、不捏造 0.50；簡報顯示「暫無數據」（不附 FedWatch 資料源說明），逃頂分級與進場閘門一致（其餘因子常態時為 `UNKNOWN`）。kv 值無法轉成 float 時，簡報與閘門（`evaluate_macro_top_escape_score` 的 `safe_prob`）皆視為未知、該因子不計分；僅數值超出 (0.01, 0.99) 時簡報視為未知，閘門仍以原始值計分，故簡報／閘門一致性於無資料、過期與非 float 三種情境成立，僅超出範圍的數值不一致。**避險端**（保護性 Put 逃頂防禦）：沿用最後一筆已知值計分（fail-safe for hedging），因子文字附註「FedWatch 資料過期（逾 12 小時），沿用最後值」；查無任何資料才是 None |

**`macro_spx_spy_ratio`（SPX/SPY 換算比值，`get_macro_overview_data`）**：SPX 與 SPY 其中一方即時報價缺失時，以另一方換算補上；比值不再固定 10.0，因實際約 10.03，固定值會讓 /market 的 SPY 緩衝偏差約 0.3%（臨界帶僅 0.5%）。
- 寫入條件：僅當本次 `^SPX` 與 `SPY` **兩個即時報價皆有效**（非 KV 回退）且比值落在 [9.8, 10.3] 時，才以 `save_kv_cache` 寫入；沒有其他寫入路徑。
- 讀取：衍生時取 `get_kv_cache("macro_spx_spy_ratio")`（須有限且落在 [9.8, 10.3]），否則退回 10.0；主路徑與例外路徑皆適用。
- 衍生值**只在記憶體使用，不寫回** `macro_spx`／`macro_spy_spot`，避免汙染離群閘門與下一次回退讀取。
- 回傳資料旗標：`spx_is_derived`／`spy_spot_is_derived` 表示該現價是否由另一方換算而來；自癒路徑（edge 實算 SPY 現價）不算衍生，旗標為 False。

### 7.2 Finnhub 免費方案：呼叫效率

Finnhub 免費方案有 60 次/分的全域上限，且部分端點為付費（`etfs_profile`、`company_eps_estimates` 實測 403）。下列資料皆為靜態或日更，採「記憶體 → SQLite kv → API」分層，避免重啟／藍綠部署與同日重複查詢白燒配額。實測：`symbol_lookup('SPY')` 的 `type` 為 `"ETP"`，`AAPL` 為 `"Common Stock"`。

| 資料 | 位置 | 快取策略 | 備註 |
| :--- | :--- | :--- | :--- |
| ETF 判斷 `is_etf` | `services/market_data_service/fundamentals.py` | 記憶體 24 小時 → kv `etf_flag_{SYM}`（30 天，僅持久化 True，避免新上市 ETF 誤判被鎖）→ `symbol_lookup`（`type == "ETP"`，經 `SingleFlightManager`） | 改用免費端點，移除 403 的 `etfs_profile`；查詢例外時記憶體負向快取 1 小時並記 warning；限流類例外（429／冷卻中熔斷，以 `_core.is_finnhub_rate_limit_error` 判斷）不寫負向快取 |
| 財報日曆 `get_earnings_calendar` | 同上 | `(SYMBOL, from, to)` 同日記憶化（`BoundedCache` 600 筆，每檔至少 3 種窗口），非空結果到期為當日 23:59:59 ET | 只快取未拋例外的結果；空 list 最多 1 小時；含「上一個已完成交易日～今天」條目（以 `market_time.get_last_completed_trading_date` 判斷，週一讀到週五盤後條目亦算）且 `epsActual` 尚未公布時僅 10 分鐘（避免 17:30 retry 命中無實際值的舊資料）；API 抓取經 `SingleFlightManager`（key 尾綴區分互動 `_i`／背景 `_b`，不共乘，避免背景繼承互動的 429 快速熔斷）、回傳逐筆複製；合併 17:30／19:00／20:00 ClockJob 與日曆服務的同日重複查詢 |
| 公司 Profile `get_company_profile` | 同上 | 記憶體 24 小時 → kv `company_profile_{SYM}`（24 小時；kv 命中時記憶體到期 = now + (24h − kv 年齡)，總資料年齡不超過 24 小時，Gate 1 市值不會過舊）→ `company_profile2`（kv 讀取與 API 皆在 `SingleFlightManager` 共享函式內，同 key 併發只讀一次 SQLite；互動／背景不共乘） | 重啟後第一輪 Intraday Pipeline 不再對整份 watchlist 重打；回 `{}` 時僅記憶體負向快取（不寫 kv）：同 symbol 已知為 ETF（記憶體或 kv `etf_flag_`，不額外打 API）24 小時，否則 1 小時；kv 殘留列由 03:00 維護清除 30 天未更新的 `company_profile_`／`etf_flag_` |

### 7.3 雷達掃描的背景重抓、退避與資料品質摘要

批次雷達快速路徑（`cogs/unified_terminal/radar_data.py`）先回快取值，過期資料以下列方式補新：

| 常數名稱 | 數值 | 意涵 |
| :--- | :--- | :--- |
| `_GEX_EDGE_PEEK_MIN_KV_AGE_SECONDS` | `600` 秒 | kv GEX 超過此年齡即探看 edge 快照（[`../microstructure/01_gex_topology_and_walls.md`](../microstructure/01_gex_topology_and_walls.md) §5 第 7 點） |
| `_GEX_EDGE_PEEK_TIMEOUT_SECONDS`／`_GEX_EDGE_PEEK_SLOW_SECONDS` | `2`／`1` 秒 | 探看逾時上限與偏慢判定（兩者皆觸發全域暫停） |
| `_GEX_EDGE_PEEK_COOLDOWN_SECONDS`／`_GEX_EDGE_PEEK_PAUSE_SECONDS` | `120`／`60` 秒 | 單一標的探看冷卻與全域暫停 |
| `_UOA_OVERDUE_COOLDOWN_SECONDS`／`_UOA_OVERDUE_MAX_IN_FLIGHT` | `300` 秒／`6` 檔 | 逾期 UOA 重抓的冷卻與在途上限（[`../microstructure/04_uoa_notional_and_paced_ratio.md`](../microstructure/04_uoa_notional_and_paced_ratio.md) §5 第 13 點） |
| `_MP_REVALIDATE_BACKOFF_SECONDS` | `1200` 秒 | Max Pain 背景重算失敗後的退避 |

- **Max Pain 重算退避**：背景重算拋例外，或回傳結果為舊值（`is_stale`）、沒有可用痛點且未觸發斷路器時視為失敗，該標的 20 分鐘內快速與慢速路徑都不再排程；成功即清除紀錄。快取列已超過 6 小時 TTL 且標的處於退避中時，快速路徑回傳的 `max_pain.is_stale` 為 True（只改回傳值，不寫資料庫）。
- **掃描資料品質摘要**：每次批次掃描在過濾前記一行 INFO：scope、總數、抓取失敗數、`gex_stale`（GEX 過期且非缺值）、`uoa_stale`（年齡超過 1800 秒且非抓取失敗）、`iv_premarket_in_rth`（盤中列仍帶盤前 IV 旗標）、`gex_missing`、`uoa_failed`。
