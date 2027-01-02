# 雙服務架構與三階式降級代理規格書

---

## 1. 核心哲學與適用市場環境

### 1.1 核心哲學
在雲端環境（如 DigitalOcean, AWS, Linode 等資料中心 VPS）部署量化期權交易機器人時，架構設計面臨兩大天然死穴：
1. **資料中心 IP 被金融數據源高頻封鎖（IP Blockade）**：Yahoo Finance 與特定金融 API 會主動偵測主流雲端主機供應商的 ASN 網段，對其請求直接回傳 `HTTP 403 Forbidden` 或 `HTTP 429 Too Many Requests`，導致行情與期權鏈抓取全面癱瘓。
2. **重度運算與事件循環阻塞（Event Loop Starvation）**：動態網頁渲染（Playwright 瀏覽器引擎）以及 SEC EDGAR 數萬字元之 HTML/正則段落解析均屬於高 CPU / 高記憶體消耗任務。若直接與 Discord Bot 運行在同一進程中，將導致 Bot 心跳超時（Discord Gateway Heartbeat ACK Missed）而頻繁斷線重連。

Nexus Seeker 確立了**「雙服務微服務解耦（Dual-Service Microservices）＋ Cloudflare Tunnel 穿透 ＋ 三階式優雅降級代理（3-Tier Graceful Degradation Proxy）」**之核心架構，徹底解決 IP 封鎖並確保系統在任何單點失效下皆能維持穩健運行。

### 1.2 雙服務職責邊界矩陣

| 服務模組 | 運行環境與技術棧 | 核心職責與邊界約束 | 外部連線暴露方式 |
| :--- | :--- | :--- | :--- |
| **`nexus_core`** | Python 3.12, `discord.py`, SQLite | 運行主 Discord Bot、Slash 指令互動、量化風險與 Greeks 運算引擎、精簡版動態轉倉狀態機（B&H 優先，見 [`strategies/04`](../strategies/04_dynamic_rollover_state_machine.md)）、持久化私訊佇列（`queue_dm`） | 不對公網開放任何傳入端口；透過 Client 連線 Discord Gateway 與 Tunnel |
| **`nexus_edge_scraper`** | FastAPI, Playwright (Chromium) | 爬取動態渲染網頁（CME FedWatch、TradingView 總經日曆）、執行 SEC EDGAR 結構化段落擷取、作為 Yahoo Finance 代理節點 | 透過 Cloudflare Tunnel (`TUNNEL_URL`) 對外暴露；所有端點須通過 `X-Edge-Token` 與 Cloudflare Access 雙層驗證（見 §5.4），Tunnel 本身不提供驗證 |

---

## 2. 數學模型與量化推導

### 2.1 三階式降級代理管線之延遲與高可用性推導
在抓取選擇權到期日清單（`get_all_option_expiries`）與完整期權鏈（`_fetch_option_chain_raw`）時，系統實施嚴格的三階式降級代理機制：

設：
- **第 1 階（Edge Snapshot 快照）**：成功率 $P_1$，響應延遲 $T_1 \approx 2\text{ms}$（本地 SQLite 毫秒級讀取）。
- **第 2 階（Edge 即時 Scraper 代理）**：成功率 $P_2$，響應延遲 $T_2 \approx 800\text{ms}$（經由 Tunnel 呼叫邊緣 FastAPI）。
- **第 3 階（本地 `yfinance` 直連備援）**：成功率 $P_3$，響應延遲 $T_3 \approx 2500\text{ms}$（主進程直連外網並帶重試）。

全系統總體可用性（System Availability）模型為：
$$A_{\text{system}} = 1 - (1 - P_1)(1 - P_2)(1 - P_3)$$

若單一節點可用性分別為 $P_1 = 0.85, P_2 = 0.90, P_3 = 0.70$（受 IP 封鎖影響），則三階級聯後的系統可用性為：
$$A_{\text{system}} = 1 - (0.15 \times 0.10 \times 0.30) = 1 - 0.0045 = 99.55\%$$

系統平均查詢期望延遲 $E[T]$ 為：
$$E[T] = P_1 T_1 + (1 - P_1) P_2 T_2 + (1 - P_1)(1 - P_2) P_3 T_3$$
代入數值：
$$E[T] = (0.85 \times 2) + (0.15 \times 0.90 \times 800) + (0.15 \times 0.10 \times 0.70 \times 2500) = 1.7 + 108.0 + 26.25 \approx 135.95\text{ms}$$
這證明了第 1 階快照的大量命中能將平均查詢耗時拉低至遠低於 Discord 3 秒超時門檻的水準。

**「確認無期權」訊號**：到期日清單為空有兩種可能——標的本來就沒有期權，或 Yahoo 回錯誤 JSON（`yfinance` 同樣回空清單）。只有「清單為空**且** `Ticker._underlying`（僅在 Yahoo 回傳真實結果時填入）為非空 dict」才視為確認：

- edge `/api/v1/scrape/yf/options/{symbol}/expiries` 僅在確認時於回應加上 `"no_options": true`（其餘回應格式不變）。舊版 edge 沒有此欄位，core 一律視為「不明」。
- core 收到 `status=success`、空清單且 `no_options: true` 時直接採信、略過直連；直連路徑則以同一條件自行判定。限流、503／逾時、例外、`status != success`、無標記的空清單都不算確認，也不清除既有確認；抓到非空清單即清除確認；`_option_expiries_cache` 仍留有該標的（即使已過期）時不得確認。
- 確認記於 `_no_options_confirmed_cache`（僅記憶體），由 `is_confirmed_no_options()` 查詢；`get_all_option_expiries` 回傳值不變（仍為 `[]`），空清單不寫入到期日快取。雷達的使用方式見 [`../platform/01_analyst_agent_reporting.md`](../platform/01_analyst_agent_reporting.md)。

### 2.2 快照新鮮度門檻與 `force_live` 深度旁路判定
在第 1 階讀取時，快取資料的有效性嚴格受限於新鮮度門檻：
$$\text{is\_snapshot\_valid} = (\text{edge\_age} < \text{\_EDGE\_SNAPSHOT\_MAX\_AGE\_SECONDS} = 1800\text{s})$$

然而，在單一標的深度分析指令（`/x symbol:`）中，交易員需要絕對即時的即時盤口。系統在已執行 `interaction.response.defer()` 的條件下，顯式傳入 `force_live = True`：
$$\text{Skip Tier 1} \iff force\_live = \text{True}$$
此時系統強制略過第 1 階快照，直接發起第 2 階邊緣代理即時抓取；若邊緣不可用，則降級至第 3 階直連，確保深度報告所消費的 Greeks 與報價具備最高即時性。

**例外：個股 GEX 在非常規交易時段 `force_live` 失效。** 16:00–09:30 ET（含週末與假日）`fetch_symbol_gex_metrics` 不論 `force_live` 都不即時抓取、不排背景刷新，只回最近一個交易時段的快照（`_rth_locked=True`，規則見 [`../microstructure/01_gex_topology_and_walls.md`](../microstructure/01_gex_topology_and_walls.md) §5 第 8 點）。期權鏈的 `force_live` 不受影響。

**/x 範圍內的共用（僅限同一次 /x）：** `get_option_chain` 在 `x_scope_chain_sharing()` 範圍內，對同一（標的, 到期日）的 `force_live` 結果以 `(scope_id, 標的, 到期日)` 暫存 90 秒，UOA、月內 Max Pain、IV、Max Pain 先後要求即時鏈時只實際抓取一次，避免塞滿 yahoo 互動佇列。範圍外的呼叫（雷達、推播等）不受影響，仍維持原本逐次即時抓取與 60 秒去重快取語意。

**例外：/x 遠月 Max Pain 改走快照。** 30 天內到期日中，除最近一個未結算者（到期日當天美東 16 時後視為已結算）仍以 `force_refresh=True` 即時計算外，其餘到期日以 `get_unified_max_pain(..., force_refresh=False, max_cache_age_s=_EDGE_SNAPSHOT_MAX_AGE_SECONDS)` 走 edge 快照（年齡上限 1800 秒），回傳列帶 `snapshot_age_s`（資料年齡未知為 `None`，小於 60 秒省略該鍵），以減少互動佇列壓力。

### 2.3 持倉標的 Priority 優先級同步協議
為了防止邊緣爬蟲輪詢全體標的時造成持倉標的數據陳舊，系統實施優先級同步機制與依賴使用者過濾：
在每次 15 分鐘盤中巡邏（`dynamic_market_scanner`，總經快取更新之後；即使 `market_macro_ddp` 關閉，常規盤仍會執行本同步以服務其餘依賴邊緣節點的排程）中，`nexus_core` 透過 `_sync_edge_watchlist()` 收集所有自選清單與持倉的候選使用者 ID，並以 `services/intraday_scanner_gate.py::filter_edge_sync_users()` 篩選出至少開啟任一依賴邊緣連線之排程（`EDGE_DEPENDENT_SCANNER_KEYS`：共 4 項——`market_macro_ddp`、`intraday_watchlist_pipeline`、`portfolio_risk_monitor`、`push_engine`）的使用者集合 $U_{\text{edge}}$：
$$S_{\text{watch}} = \left\{ \text{sym} \mid (u, \text{sym}) \in \text{database.get\_all\_watchlist()} \land u \in U_{\text{edge}} \land \text{sym} \neq \emptyset \right\}$$
$$S_{\text{priority}} = \left\{ \text{sym} \mid (u, \text{sym}) \in \text{database.get\_all\_portfolio()} \land u \in U_{\text{edge}} \land \text{sym} \neq \emptyset \right\}$$
若 $U_{\text{edge}} = \emptyset$ 或過濾後兩份清單皆為空（亦或未設 `TUNNEL_URL`），則直接略過 `edge_cache_client.sync_watchlist_symbols()` 請求，避免為已停用盤中邊緣排程的使用者浪費邊緣輪詢配額；否則同步過濾後的 $S_{\text{watch}}$ 與 $S_{\text{priority}}$ 給邊緣節點（此段原本掛在已移除的 15 分鐘自選雷達開頭）。
邊緣節點的排程器對 $S_{\text{priority}}$ 實施高頻循環，使其數據延遲上限從常規輪替的約 25 分鐘壓縮至單一輪詢週期（約 5 分鐘）：
$$\Delta t_{\text{delay, priority}} \le 5 \text{ 分鐘} \ll \Delta t_{\text{delay, normal}} \approx 25 \text{ 分鐘}$$
輪詢採固定 5 分鐘節奏（輪次起點對起點，睡眠 = 300 秒 − 本輪耗時，下限 30 秒，另加 1~5 秒隨機緩衝），非優先標的以 5 輪輪替（`POLL_ROTATION_CYCLES = 5`，約 25 分鐘）輪完一次，落在 nexus_core 1800 秒（30 分鐘）快照新鮮度門檻內並保留約 5 分鐘餘裕，避免快照過期而退回即時 Chromium 抓取。

### 2.4 GEX 快照歷史 (前向蒐集)
`gex_snapshot` 是 upsert、只保留每個標的的最新值，使 GEX 相關門檻無法回測。快照同時含 GEX `expiry`（最常見到期日），`GET /api/v1/cache/gex/{symbol}` 會一併回傳；`expiry` 為 NULL 的情況包括：遷移前寫入的舊列（直到下次輪詢才補上）、抓取或解析失敗時寫入的 fallback 結果，以及無法判定到期日的合約。`gex_snapshot_history` 沒有 `expiry` 欄位，因此歷史資料中無法辨識到期日換月（roll-over）。邊緣節點在**同一交易內**另寫入 `gex_snapshot_history`（收盤抓取窗口除外，見下），以 15 分鐘分桶、每桶只留第一筆：

$$\text{bucket\_ts} = \Big\lfloor \frac{t_{\text{UTC}}}{15\text{ 分鐘}} \Big\rfloor \times 15\text{ 分鐘}, \qquad \text{PK} = (\text{symbol}, \text{bucket\_ts}), \quad \text{INSERT OR IGNORE}$$

優先標的每 5 分鐘輪詢一次，每標的每日至多 $26$ 列。GEX Profile 只保留現價 $\pm 25\%$ 內的履約價並以 zlib 壓縮，估計約 $30 \text{ 標的} \times 26 \times 1\text{KB} \approx 0.8\text{MB/日}$、保留 180 天約 $140\text{MB}$。保留期清理每個美東日期最多執行一次。

⚠️ 邊緣服務是選用元件；離線時 core 即時計算 GEX、不會有歷史累積。因此 core 的 `regime_evaluation_log`（記錄每次評估**實際使用**的 GEX 數值）才是校準的主要資料源，本表只是補充（見 [`05_calibration_harness_and_forward_collection.md`](05_calibration_harness_and_forward_collection.md)）。

**DTE 拆分欄位（需重新部署 edge 才生效）**：edge 即時 GEX 端點與 `GET /api/v1/cache/gex/{symbol}` 的 `data` 另帶 `net_gex_dte_le2`（0 ≤ DTE ≤ 2 合約的 Net GEX）與 `net_gex_dte_gt2`（其餘合約；到期日無法解析者以 DTE 7 計），兩者相加等於 `net_gex`（容許四捨五入誤差）。`gex_snapshot` 以可為 NULL 的同名欄位保存，每次 upsert 覆寫；缺值（舊列、舊版 edge）一律為 `null`／欄位缺失，不得視為 0。`FALLBACK_GEX` 不含此二欄，歷史表結構不變。

**收盤抓取窗口**：平日 `16:00 < t <= 16:35 ET`（`_is_close_capture_window`）排程器照常執行 `poll_once`，但以 `record_history=False` 寫入，只更新 `gex_snapshot`；歷史表只收盤中資料（離線校準依賴這點）。同一窗口的 OI 探測與 EM 快照照常執行。已知限制：edge 不處理國定假日與半日市（半日市 13:00–16:00 仍視為盤中輪詢），這些日子的快照時間可能落在 core 認定的交易時段之外，core 會回 stale 降級結果。

### 2.5 OI 就緒度紀錄 (option_oi_readiness)
Yahoo 期權鏈在收盤後至開盤前會重置 `openInterest`（隔夜實測約 99% 的列為 0，盤中則 88–93% 為正），而 core 以「OI>0 列數占比 < 10%」判定 OI 未就緒。為了知道實際的重置與恢復時點，邊緣節點把每次抓到的最近到期日期權鏈統計成一筆 `option_oi_readiness`（列數、OI>0 列數、bid>0 列數、成交量總和）：

- 來源 `poll`：盤中（含收盤抓取窗口）每次輪詢 `_poll_symbol` 抓鏈後順手記錄（獨立 try/except，失敗不影響原本的快取寫入）。
- 來源 `probe`：非盤中的平日，每 15 分鐘最多一次、最多 4 檔（priority 優先），只打期權鏈 HTTP 請求、不啟動瀏覽器。
- 保留 14 天，隨每日清理一併刪除。
- 讀取：`GET /api/v1/cache/oi-readiness?days=7`（1–14），回傳 `rows`（含美東時間 `captured_at_et` 與 `oi_share`）與每個 (美東日期, 標的) 的 `summary`（`first_ready_et`、`first_unready_after_close_et`、`min_share`、`max_share`）。

本表僅供量測，不改動任何閘門。

### 2.6 週選即期釘住量測 (`pin_noise`)
`nexus_edge_scraper/pin_noise.py` 量測即期合約（DTE ≤ 2）在現行 CallWall 上的集中度。edge 只做量測，分類門檻在 core（[`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §2.20）。

**觸發與節流**：背景輪詢 `_poll_symbol` 寫入有效 GEX 快照後呼叫 `maybe_refresh_pin_noise`。
- 美東週一至週五（每個交易日），且 `_is_us_market_hours()` 成立（週一至週五 9:30–16:00 ET，不處理國定假日）。原本僅週四／週五，額外抓取日由每週 2 天增為 5 天；節流常數不變。
- 同一標的至少間隔 1200 秒（20 分鐘，成敗都計一次嘗試）；若現行 `call_wall` 相較上次嘗試出現異動（`abs(call_wall - prev_wall) > 1e-6`），則繞過間隔節流立即重抓。
- 每輪最多 4 檔；若超過 6 個到期日，或沒有即期合約且找不到月線，而未抓多到期日期權鏈，會安全退還本輪額度（下限為 0）；只要抓了期權鏈（含沒有即期合約的情形）就計入額度，不退還。`poll_once` 排程將非優先批次置於前面，並依「已使用＋待處理」非優先標的數動態保留 `pin_noise` 名額（保留總上限為每輪上限減 1，即最多 3 檔，確保雙方各至少保留 1 個名額；未用到或失敗時即時釋放），避免任一方因數量或併發搶先而餓死。
- 依最近到期日分兩種情形：
  - 有即期合約（DTE ≤ 2）：量測占比與剔除週選後的 CallWall；範圍內全部解析成功時 `complete` 與 `ex_weekly_ready` 皆為 `true`。
  - 沒有即期合約（最近到期日 DTE > 2）：仍抓範圍內期權鏈並寫入，`weekly_expiries` 為空、占比與合計為 `null`、`complete = false`；全部解析成功時 `ex_weekly_ready = true`，`ex_weekly_call_wall` 以範圍內所有到期日計算。
- 到期日範圍為「今日起至下一個月線 OpEx」（月線指第三個週五，該週五未掛牌時為前一天；且 DTE > 2）。超過 6 個到期日時不抓期權鏈，直接標記不完整。
- 每次 refresh 只建一個 `yf.Ticker`：先以不帶到期日的 `ticker.option_chain()` 單一 HTTP 請求同時取得到期日清單與最近到期日完整期權鏈（含 calls／puts，`lastTradeDate` 轉為字串），若 `expiries[0]` 落在目標範圍內即直接複用，其餘 N − 1 個到期日才各自打一次請求（總計 N 次請求，N ≤ 6），期權鏈之間隨機延遲 0.5–1.5 秒；某一到期日抓取回傳空值即停止後續請求。捕獲的最近到期日期權鏈亦會透過 `out_nearest_chain` 交還 `_poll_symbol` 直接寫入快取與 OI 就緒度紀錄，省去同一輪重複呼叫 `fetch_nearest_option_chain`。
- 非優先標的約 25 分鐘輪到一次；20 分鐘間隔門檻嚴格小於 25 分鐘輪轉週期，因此非優先標的每次輪到即可更新（實際約 25 分鐘一次），相較 core 端 60 分鐘過期門檻留有 35 分鐘以上餘裕。

**欄位契約**：`GET /api/v1/cache/gex/{symbol}` 的 `data.pin_noise`（物件或 `null`），存於 `gex_snapshot.pin_noise_json`。它由獨立的 `UPDATE` 寫入，`save_gex_snapshot` 的 upsert 不覆寫，因此欄位可能比同列的牆位舊。

| 欄位 | 意義 |
| :--- | :--- |
| `schema` | 固定 `1` |
| `as_of_utc`／`as_of_et_date` | 抓取時間（UTC）與美東日期 |
| `spot`／`call_wall` | 量測時使用的 GEX 快照現價與 CallWall |
| `weekly_expiries`／`weekly_dte` | DTE 0–2 的到期日與其 DTE |
| `monthly_expiry` | 範圍終點的月線到期日（找不到為 `null`） |
| `expiries_used` | 成功解析的到期日 |
| `complete` | 存在即期合約且範圍內每個到期日都解析成功才為 `true`（占比可用） |
| `weekly_call_oi`／`total_call_oi` | CallWall 履約價上的 Call OI（即期合約／範圍合計） |
| `weekly_call_gex`／`total_call_gex` | 同上，Call GEX |
| `weekly_oi_share`／`weekly_gex_share` | 上兩組的即期占比（0–1；分母為 0 時 `null`） |
| `ex_weekly_call_wall` | 剔除即期合約後，現價上方正 Call GEX 最大的履約價（沒有符合者為 `null`） |
| `ex_weekly_ready` | 範圍內每個到期日都抓取並解析成功才為 `true`，此時 `ex_weekly_call_wall` 可信；與是否有即期合約無關 |

缺值一律為 `null`，不以 0 代替。任一到期日的鏈抓取或解析失敗，或沒有任何正 OI 的 call，即 `complete = false` 且 `ex_weekly_ready = false`。寫入端以 `allow_nan=False` 序列化，讀取端遇非有限值或非物件回 `null`。

**ET 日期**：GEX 抓取的「今日」改用 `today_et()`（America/New_York），不再用主機本地日期。

**相容性與已知限制**：
- 舊版 edge 的回應沒有 `pin_noise` 鍵；core 視為未提供，週四／週五判 `UNKNOWN`（fail-closed）。edge 須重建映像並重新部署後才會產生資料。
- 只有快取端點帶 `pin_noise`；core 的即時抓取（`/api/v1/scrape/options/{symbol}/gex`）回應沒有此欄位，採用即時抓取結果時同樣視為未提供。
- 沒有即期合約時 payload 的 `complete = false`。因此只有月選的標的在非月選到期週的週四／週五，真實資料下 core 判 `UNKNOWN`（fail-closed；分到期資料不完整），而不是 `NOT_APPLICABLE`。週一至週三 core 一律判 `NOT_APPLICABLE`，不受每日產出影響。

---

## 3. 決策邏輯與狀態機 / 流程圖

### 3.1 三階式降級代理期權鏈抓取流程

```mermaid
flowchart TD
    Req(["期權鏈請求: _fetch_option_chain_raw"]) --> CheckForce{force_live == True?}

    CheckForce -- 否 (常規/批次掃描) --> Tier1["第 1 階: 讀取 Edge SQLite 快照<br/>get_cached_option_chain"]
    CheckForce -- 是 (深度分析 defer 路徑) --> CheckTunnel

    Tier1 --> SnapshotHit{"快照存在且<br/>age < 1800 秒?"}
    SnapshotHit -- 是 --> ParseDF[解析 Calls / Puts 為 DataFrame]
    ParseDF --> ReturnChain(["返回期權鏈 (延遲 ~2ms)"])

    SnapshotHit -- 否 --> CheckTunnel{TUNNEL_URL 是否已配置?}

    subgraph Tier2_Block ["第 2 階: Edge 即時 Scraper 代理"]
        CheckTunnel -- 是 --> EdgeRequest["發起 HTTP GET 請求至<br/>TUNNEL_URL/api/v1/scrape/yf/options/chain"]
        EdgeRequest --> RetryEdge["_retry_once 執行重試"]
        RetryEdge --> EdgeResp{"狀態碼 200 且<br/>status == success?"}
        EdgeResp -- 是 --> ReturnChain
        EdgeResp -- 否 / 拋出例外 --> LogEdgeFail[記錄警告: 邊緣節點抓取失敗]
    end

    CheckTunnel -- 否 --> LogEdgeFail

    subgraph Tier3_Block ["第 3 階: 本地 yfinance 直連備援"]
        LogEdgeFail --> LocalFallback[降級改用本地 yfinance 直連]
        LocalFallback --> YFCall["yf.Ticker(symbol).option_chain(expiry)"]
        YFCall --> RetryYF["_retry_once 搭配指數退避"]
        RetryYF --> YFSuccess{成功抓取?}
        YFSuccess -- 是 --> ReturnChain
        YFSuccess -- 否 --> ReturnNone(["返回 None / 觸發熔斷"])
    end
```

---

## 4. 關鍵具名常數與物理約束

| 常數名稱 | 數值 / 門檻 | 物理約束與代碼意涵 | 程式碼檔案路徑 |
| :--- | :--- | :--- | :--- |
| `_EDGE_SNAPSHOT_MAX_AGE_SECONDS` | `1800` 秒 (30 分鐘) | Edge SQLite 快照新鮮度門檻（超過則視為失效，退回即時抓取） | `nexus_core/services/market_data_service/caches.py` |
| `_OPTION_EXPIRIES_CACHE_TTL` | `43200` 秒 (12 小時) | 期權到期日清單之記憶體快取存活時間 | `nexus_core/services/market_data_service/caches.py` |
| `_no_options_confirmed_cache` | 上限 `_SCALAR_CACHE_SIZE` = 500；存活 `_OPTION_EXPIRIES_CACHE_TTL` | Yahoo 確認無期權的標的（symbol → 失效時間），僅記憶體 | `nexus_core/services/market_data_service/caches.py` |
| `POLL_ROTATION_CYCLES` | `5` | 非優先標的輪替輪數（約 25 分鐘輪完，須小於快照新鮮度門檻） | `nexus_edge_scraper/scheduler.py` |
| `POLL_MIN_SLEEP_SECONDS` | `30` 秒 | 固定節奏輪詢的睡眠下限（單輪逾時也不會連續無間隔輪詢） | `nexus_edge_scraper/scheduler.py` |
| `yahoo_slot()`／`get_gate("yahoo")` | 窗口 60/60s（互動保留 30，背景 ≤ 30/分）、併發 7（背景 2）；冷卻 60→900 秒 | Yahoo 統一預算與全域 429 冷卻（閘門規格見 [`07_outbound_rate_gate.md`](07_outbound_rate_gate.md)） | `nexus_core/services/rate_gate.py`、`nexus_core/services/market_data_service/_core.py` |
| `_HISTORY_SEMAPHORE` | `BoundedSemaphore(2)` | edge `/history` 同時 `ticker.history` 上限 | `nexus_edge_scraper/yf_api.py` |
| `TUNNEL_URL` | 組態參數 (Config / Tunnel Endpoint) | Cloudflare Tunnel 對外端點網址（Tunnel 本身不驗證身分，存取控制見 §5.4） | `nexus_core/config.py` |
| `EDGE_API_TOKEN`（edge 端） | 環境變數；未設定或空白即 fail-open | edge 比對請求標頭 `X-Edge-Token`（`secrets.compare_digest`），不符回 HTTP 401；啟動時 WARNING | `nexus_edge_scraper/local_api/auth.py` |
| `EDGE_API_TOKEN`（core 端） | 環境變數；未設定則不送 `X-Edge-Token` | `edge_auth_headers()` 將其注入每個 edge 請求；core 與 edge 須為同一值 | `nexus_core/services/edge_auth.py`、`nexus_core/config.py` |
| `X-Edge-Token` | HTTP 請求標頭 | edge 每個路由的 `require_edge_token` 依賴所驗證的應用層權杖 | `nexus_edge_scraper/local_api/auth.py` |
| `CF_ACCESS_CLIENT_ID` ／ `CF_ACCESS_CLIENT_SECRET` | 環境變數；必須兩者同時設定 | core 以 `CF-Access-Client-Id`／`CF-Access-Client-Secret` 標頭通過 Cloudflare Access service token；缺一則不送 | `nexus_core/services/edge_auth.py`、`nexus_core/config.py` |
| `_retry_once` | `delay = 0.75s`（重試 1 次） | 單層暫時性故障重試 1 次（對限流／忙碌不重試，避免加重 429 或阻塞過久） | `nexus_core/services/market_data_service/options.py:86` |
| `PRIORITY_SYNC_INTERVAL` | 15 分鐘（隨盤中巡邏同步） | 持倉標的 Priority 清單同步頻率（`_sync_edge_watchlist`，依 `filter_edge_sync_users` 過濾；未設 `TUNNEL_URL` 或無人啟用不同步） | `nexus_core/cogs/trading/scheduler.py` |
| `EDGE_DEPENDENT_SCANNER_KEYS` | `frozenset`（4 項） | 依賴 edge 快取／代理的盤中掃描器集合：`market_macro_ddp`、`intraday_watchlist_pipeline`、`portfolio_risk_monitor`、`push_engine` | `nexus_core/database/intraday_scanner_registry.py` |
| `GEX_HISTORY_ENABLED` | `true`（環境變數） | 是否寫入 GEX 快照歷史 | `nexus_edge_scraper/database.py` |
| `GEX_HISTORY_RETENTION_DAYS` | `180`（環境變數） | GEX 快照歷史保留天數 | `nexus_edge_scraper/database.py` |
| `_GEX_HISTORY_BUCKET_MINUTES` | `15` | 歷史分桶粒度 | `nexus_edge_scraper/database.py` |
| `_GEX_HISTORY_STRIKE_BAND` | `0.25` ($\pm 25\%$) | 歷史保留的履約價範圍 | `nexus_edge_scraper/database.py` |
| `_GEX_HISTORY_MAX_LIMIT` | `500` | `GET /api/v1/cache/gex/history/{symbol}` 單頁上限 | `nexus_edge_scraper/database.py` |
| `PIN_NOISE_MIN_INTERVAL_SECONDS` | `1200` 秒 (20 分鐘) | 同一標的 `pin_noise` 抓取最短間隔（CallWall 異動時繞過；嚴格小於 25 分鐘輪轉週期） | `nexus_edge_scraper/pin_noise.py` |
| `PIN_NOISE_MAX_SYMBOLS_PER_ROUND` | `4` | 每輪最多抓取檔數 | `nexus_edge_scraper/pin_noise.py` |
| `PIN_NOISE_MAX_EXPIRIES` | `6` | 範圍到期日上限（超過即不完整） | `nexus_edge_scraper/pin_noise.py` |
| `WEEKLY_MAX_DTE` | `2` | 即期合約的 DTE 上限 | `nexus_edge_scraper/pin_noise.py` |

---

## 5. 邊界條件、風控熔斷與例外處理

### 5.1 Cloudflare Tunnel 斷線容錯
- 若 `TUNNEL_URL` 未配置，或 Cloudflare Tunnel 發生網路中斷（HTTP 502/504 Bad Gateway），`nexus_core` 內部以 `try...except` 捕捉異常並記錄 `logger.warning`，隨即毫秒級切換至第 3 階本地 `yfinance` 直連，保證主機器人服務永不因微服務通訊異常而崩潰。

### 5.2 403 / 429 封鎖狀態碼自適應識別
- 當本地 `yfinance` 直連遭遇 Yahoo Finance 403 Forbidden 封鎖時，`_retry_once` 會在重試失敗後精確記錄異常類型。
- 下一輪請求將自動提高對第 1 階與第 2 階邊緣節點的依賴，防止盲目重複發送無效請求導致 IP 封鎖期被延長。

### 5.2.1 Yahoo 統一預算、全域 429 冷卻與「429 不走直連」
- **統一預算**：所有 Yahoo 流量——本地 `yfinance`（`call_yf`）與 core→edge 即時 scrape（`/api/v1/scrape/yf/history`、`/options/*`；**不含** `/api/v1/cache/*` 本地快照讀取）——一律包在 `yahoo_slot()` 內，共用 `rate_gate` 的 yahoo 閘門（60/60s 滑動窗口，互動保留 30 次使背景仍 ≤ 30/分；總併發 7、背景併發 2；互動排隊上限 20 秒、背景 180 秒，佇列深度 50／200）。`/x` 深度分析的 volume profile（同步 yfinance 直連）亦由 `symbol_deep_dive` 以 `yahoo_slot()` 包住。
- **全域冷卻**：edge 回 HTTP 429 或 JSON `status == "rate_limited"`、或本地直連（`call_yf`，含期權）拋 `YFRateLimitError`／訊息含 `Too Many Requests`（不分大小寫）／獨立的 `429` token（regex `(?<!\d)429(?!\d)`，避免誤判 epoch 時間戳），即呼叫 `note_yahoo_rate_limited()`（計入配額摘要的 429 欄並 `mark_yahoo_rate_limited()`；期權重試 `_retry_once` 不對限流重試）：有 `Retry-After` 以其為準，否則 60→120→240→…上限 900 秒指數退避；已在冷卻中時不再升級退避倍數（僅 `Retry-After` 更晚才延長）；成功一次（直連 `call_yf`、edge K 線與期權成功，皆經共用 `edge_get_yahoo()`／`call_yf`）呼叫 `mark_yahoo_ok(request_started_at)` 重置退避——僅在請求「送出時間晚於最近一次 429 記錄時間」且目前不在冷卻中才重置（429 之前送出、較晚回來的成功不重置）。edge 請求只有拿到 HTTP 回應才計入 Yahoo 呼叫數，連線錯誤／逾時不計。冷卻檢查集中在閘門：入列前冷卻中即拋 `RateGateCooldownError`（不消耗配額），排隊途中才開始的冷卻由 `trip()` 通知 pump，讓佇列中的 waiter 同樣以該例外失敗；`yahoo_slot()` 將其轉為 `YahooRateLimitedError`，故 `call_yf` 所有呼叫點冷卻期間都不會打 Yahoo；排隊逾時或佇列滿載（`RateGateTimeoutError`／`RateGateQueueFullError`）轉為 `YahooEdgeBusyError`——暫時性失敗，不啟動冷卻、**不**走直連，`call_yf` 呼叫端（`_direct_yf_history`、DDP／波動率檢查等）與 edge 路徑相同處理。`edge_get_yahoo` 進場前的檢查僅為快速路徑。`call_yf` 呼叫端（DDP／波動率檢查等）捕捉該例外回 fail-safe 值。`edge_get_yahoo()` 回傳已解析 JSON 的 `EdgeYahooResponse`（呼叫端不重複 `.json()`）。
- **429 不走直連**：edge 回報限流時，`_safe_yf_history` 回傳 `None`（記 warning），**不**降級到 nexus_core 資料中心 IP 直連（更容易被封）；只有 edge「連線失敗／非 429 錯誤」才維持第 3 階直連降級。呼叫端依既有 fail-safe 處理空資料，日線另有 stale-on-error（見 `02` §4.1）。
- **期貨短 range（`quote.py::_safe_yf_history`）**：Yahoo 對期貨（`=F`）的 `range=1d／2d／5d` 回傳 0 根 K 棒（2026-12-30 實測 `CL=F`／`ES=F`／`ZQ=F`），core 對這類請求改抓 `1mo`，再裁回最後 1／2／5 個日曆日期的 K 棒（日線即最後 N 根；日內 K 棒的週日晚間時段自成一個日期，跨週末時涵蓋的完整交易日較少）；呼叫端的 `period` 不變，快取鍵與到期規則（短期現值日線 15 分鐘、不沿用過期快取）照舊。非期貨標的與長 `period` 不受影響。
- **edge `/history`**：路由改同步 `def`（FastAPI 丟 threadpool，不再卡住 edge event loop 與背景期權輪詢），以 `threading.BoundedSemaphore(2)` 限制同時 `ticker.history` 數；支援查詢參數 `prepost: bool = False`（core 延長／夜盤 K 線請求附帶 `?prepost=true`，轉傳至 `ticker.history(..., prepost=prepost)` 主路徑與 `repair=False` 降級路徑；未傳時預設 `False` 維持僅抓常規盤相容性）。捕捉 `YFRateLimitError` 回 HTTP 429，排隊超過 8 秒（`acquire(timeout=8)`，8 秒排隊＋抓取須落在 core 20 秒 httpx 逾時內）回 HTTP 503 `{"status":"busy"}`，core 視為暫時失敗（回 `None`、不設冷卻、**不**走直連；K 線與期權路徑皆然，期權 `_retry_once` 對其不重試）；edge 已設定但請求逾時（`httpx.TimeoutException`）同樣視為 `YahooEdgeBusyError`，只有連線失敗（如 `ConnectError`，edge 不可達）才降級直連；其餘錯誤維持 `{"status": "error"}` 200 回應。edge `/options/*/expiries` 與 `/chain` 限流時同樣回 HTTP 429。
- **ET 日期一致性（`local_api/macro.py`）**：FRED 回看起始日與 FedWatch「下一次 FOMC 會議」判定統一透過 `_today_et()`／`_fedwatch_today()` 取用 `America/New_York` 美東日期，避免主機位於 UTC 或 UTC+8 跨日後日期超前美股一天。
- **edge 背景輪詢邊界**：`nexus_edge_scraper/scheduler.py` 之 GEX／期權鏈輪詢僅在美東週一至週五 `09:30–16:00 ET` 與收盤抓取窗口 `16:00–16:35 ET`（不寫 GEX 歷史，見 §2.4）執行；其餘非盤中時段的平日僅進行輕量 OI 就緒度探測，EM 快照限定美東平日 `16:20–20:00`。

### 5.3 異步連線池洩漏防護
- 呼叫邊緣服務時，一律透過 `async with get_edge_client() as client:` 語法管理 `httpx.AsyncClient` 實例，確保在請求逾時或拋出例外時，底層 TCP Socket 連線能被及時釋放，防止 VPS 出現連線洩漏（Socket Leak）。

### 5.4 邊緣存取控制（雙層驗證）
邊緣服務以兩層機制擋下未授權請求，兩層皆通過才會進入業務路由：
1. **應用層 `X-Edge-Token`**：edge 每個路由都掛載 `require_edge_token` 依賴（`nexus_edge_scraper/local_api/auth.py`）。請求標頭 `X-Edge-Token` 必須等於環境變數 `EDGE_API_TOKEN`，比對採 `secrets.compare_digest`；缺漏或不符回 HTTP 401，回應形狀為 `{"status": "unauthorized", ...}`。
2. **Cloudflare Access service token**：請求在 Cloudflare 邊緣即被攔截，core 以 `CF-Access-Client-Id`／`CF-Access-Client-Secret` 標頭通過；未通過時由 Cloudflare 回 401／403，請求不會抵達 edge。

**Fail-open 規則**：`EDGE_API_TOKEN` 未設定或為空白時，edge 不做驗證，僅於啟動時記錄 WARNING，行為與導入前相同。這是滾動部署的過渡狀態，不代表服務已受保護。

**邊緣 API 文件關閉**：`/docs`、`/redoc`、`/openapi.json` 已停用，外部無法由此取得路由結構。compose 中 edge 的主機埠僅綁定 `127.0.0.1:8000`，對外入口只剩 Tunnel。

**core 端集中注入**（`nexus_core/services/edge_auth.py`）：
- `edge_auth_headers()` 加入 `X-Edge-Token`（取自 `EDGE_API_TOKEN`）；當 `CF_ACCESS_CLIENT_ID` 與 `CF_ACCESS_CLIENT_SECRET` 皆設定時，再加入兩個 Cloudflare Access 標頭。
- `edge_client_kwargs()` 套用於每一個 edge `httpx.AsyncClient`。
- edge 回 401／403 時，core 記為 ERROR（同類訊息節流 600 秒），且與既有行為相同降級。由於降級目標是資料中心 IP 直連（常被封鎖），此 ERROR 紀錄是判斷「token 不一致」的主要線索。
- AST 不變式測試 `nexus_core/tests/unit/test_edge_auth_centralization.py` 強制每個 edge 呼叫點都經由上述 helper，新增呼叫點若漏掉標頭會使測試失敗。

**部署順序**：必須先設定 core、再設定 edge，最後才啟用 Cloudflare Access；反向會使 core 收到 401／403 而退回直連。詳細步驟、驗證方法與回滾順序見 [部署與維運指南 — 邊緣存取控制與 Cloudflare Access](../guides/01_deployment_and_operations.md#4-邊緣存取控制與-cloudflare-access-維運手冊)。

---

## 6. 核心程式碼檔案路徑關聯

- `nexus_core/services/market_data_service/options.py`
  - `get_all_option_expiries`: 支援三階降級代理之期權到期日獲取
  - `_fetch_option_chain_raw`: 三階式期權鏈抓取核心邏輯與 `force_live` 旁路實作
- `nexus_core/services/edge_cache_client.py`
  - `get_cached_option_chain`: 讀取 Edge 背景寫入之 SQLite 期權鏈快照
  - `sync_watchlist_symbols`: 同步經 `filter_edge_sync_users()` 過濾後的自選與 Priority 持倉清單至邊緣節點
  - `get_gex_history`: 分頁讀取 GEX 快照歷史（僅供離線校準工具，bot 執行期不呼叫）
- `nexus_core/services/intraday_scanner_gate.py`、`nexus_core/database/intraday_scanner_registry.py`
  - `filter_edge_sync_users`／`EDGE_DEPENDENT_SCANNER_KEYS`: 篩選至少開啟任一依賴 Edge 之盤中掃描器（4 項）的使用者，無人啟用時略過 Edge 同步
- `nexus_edge_scraper/database.py`
  - `save_gex_snapshot`（同交易寫入歷史；快照含 `expiry` 欄位；為 NULL 的情況包括舊列（下次輪詢前）、抓取或解析失敗的 fallback 結果，以及無法判定到期日；歷史表無 `expiry`）、`get_gex_history`、`prune_gex_history`
- `nexus_edge_scraper/scheduler.py`
  - `_maybe_prune_gex_history`: 每個美東日期最多一次的保留期清理
  - `_poll_symbol`: 寫入有效 GEX 快照後觸發 `maybe_refresh_pin_noise`
- `nexus_edge_scraper/pin_noise.py`
  - `maybe_refresh_pin_noise`／`compute_pin_noise`: 週選釘住量測與剔除週選後的 CallWall（節流與 payload 契約見 §2.6）
- `nexus_edge_scraper/local_api/cache_and_sync.py`
  - `GET /api/v1/cache/gex/{symbol}`（回傳 spot／net_gex／net_gex_dte_le2／net_gex_dte_gt2／牆位／gex_profile／expiry／pin_noise）
  - `GET /api/v1/cache/gex/history/{symbol}`（`since`／`until`／`limit`，以 `next_since` 分頁）
- `nexus_edge_scraper/yf_api.py`
  - `scrape_yf_history`: `/api/v1/scrape/yf/history/{symbol}` 代理端點（支援 `prepost` 查詢參數轉傳至 `Ticker.history`）
- `nexus_edge_scraper/local_api/macro.py`
  - `_today_et`／`_fedwatch_today`: 以 `America/New_York` 美東日期統一計算 FRED 回看窗與 FedWatch 基準日
- `nexus_edge_scraper/local_api/`
  - 邊緣 FastAPI 微服務實作端點（Yahoo Finance 代理與數據快照維護）
- `nexus_core/config.py`
  - `TUNNEL_URL`、`EDGE_API_TOKEN`、`CF_ACCESS_CLIENT_ID`／`CF_ACCESS_CLIENT_SECRET` 配置管理
- `nexus_core/services/edge_auth.py`
  - `edge_auth_headers`／`edge_client_kwargs`: 集中注入 edge 認證標頭，401／403 ERROR 紀錄與節流
- `nexus_edge_scraper/local_api/auth.py`
  - `require_edge_token`: edge 全路由共用的 `X-Edge-Token` 依賴（fail-open 與 401 形狀）
