# Polymarket VWBP 加權勝率與雙頁籤輿情共振雷達規格書

---

## 1. 核心哲學與適用市場環境

### 1.1 核心哲學
在資訊不對稱的美股金融市場中，不同群體的資金行為具有顯著的特徵差異：
1. **去中心化預測市場（Prediction Markets，如 Polymarket）**：參與者以真金白銀在智能合約上下注離散二元事件（如「聯準會 9 月降息 2 碼？」、「輝達 Q3 營收超過 350 億？」）。因資金成本真實存在，其定價往往比賣方分析師研究報告更能反映聰明錢（Smart Money）與巨鯨的真實機率分佈。
2. **做市商期權微觀結構（Option Microstructure，如 Skew 與 Volume PCR）**：反映了機構造市商對極端尾部風險的真實避險定價成本，以及期權買賣雙方成交量的多空傾斜。

Nexus Seeker 設計了**「多層別名矩陣（StockAliasMatrix）自動關聯 ＋ 成交量加權看多勝率（VWBP）數學模型 ＋ 雙頁籤互動架構 ＋ 三維共振雷達」**，將預測市場巨鯨與期權做市商（25-Delta Skew 百分位、Volume PCR）的定價信號融合為一體，揭示多空背離（Divergence）或全域共振（Resonance）的關鍵交易契機。

### 1.2 適用市場環境與制度角色
- **重大財報與產品發布會前夕**：比對預測市場對公司關鍵指標達標的機率與期權做市商對尾端風險的定價（Skew 與 Volume PCR）。
- **極端情緒背離頂底捕捉**：當預測市場巨鯨看多但機構大舉購買 Put 避險（Skew > 80%）時發出追高警戒；或預測市場偏空但機構偏斜極度低廉（Skew < 20%）時發出左側反彈觀察指引。
- **終端深度分析（Symbol Hub）**：於 `/x symbol:` 中提供秒級回應的雙頁籤切換體驗（`btn_home` 微結構主頁 vs `btn_sentiment` 輿情社群頁）。（2026-12 奧卡姆版面：`btn_home` 不再顯示 15m K 棒 OHLC 明細，也不再印 Polymarket 意圖映射與情緒「建議」行；這些內容只在 `btn_sentiment` 的「媒體情緒」分頁查看。`btn_home` 頂部以 🚦 判定作為唯一的追蹤決策出口，見 [`../valuation_pricing/03_skew_pcr_divergence_confluence.md`](../valuation_pricing/03_skew_pcr_divergence_confluence.md) §5.6。）

---

## 2. 數學模型與量化推導

### 2.1 13 組看跌問句方向性標準化（Polarity Normalization）
Polymarket 上針對個股或事件的問句存在兩種相反的語義方向。例如「Will NVDA drop below $100?」的 "Yes" 代表看空；而「Will NVDA reach $150?」的 "Yes" 代表看多。

系統建立 13 組看跌關鍵字庫：
$$\Omega_{\text{bearish}} = \{\text{"drop"}, \text{"fall"}, \text{"down"}, \text{"below"}, \text{"under"}, \text{"crash"}, \text{"miss"}, \text{"loss"}, \text{"decline"}, \text{"bear"}, \text{"recession"}, \text{"bankruptcy"}\}$$

對於第 $i$ 個匹配合約，其問句文本記為 $Q_i$。其標準化看多機率 $P_{bullish, i}$ 定義為：
$$P_{bullish, i} = \begin{cases}
1.0 - P_{yes, i} & \text{若 } \exists k \in \Omega_{\text{bearish}} : k \in \operatorname{lower}(Q_i) \\
P_{yes, i} & \text{否則}
\end{cases}$$

### 2.2 成交量加權看多勝率 (VWBP) 演算法
在預測市場中，各合約的資金流動性極不均衡。若採簡單算術平均，極低流動性合約（例如池量僅數十美元）的雜訊會扭曲整體勝率；若直接以成交量為權重，零成交量合約將完全被除名。

Nexus Seeker 引入**名義保底流動性權重（Nominal Floor Liquidity Weight）**機制：
$$w_i = \max(Vol_i, 1000.0)$$

其中 $Vol_i$ 為該合約之累計成交量（單位：美元）。
綜合成交量加權看多勝率（Volume-Weighted Bullish Probability, VWBP）推導公式為：
$$\text{VWBP} = \frac{\sum_{i=1}^n \left( P_{bullish, i} \times w_i \right)}{\sum_{i=1}^n w_i}$$

同時累計真實市場總池量：
$$Vol_{\text{actual}} = \sum_{i=1}^n Vol_i$$

綜合看多百分比 $\text{VWBP}\% = \text{VWBP} \times 100.0\%$，其三階分類門檻如下：
$$\text{Whale Tag} = \begin{cases}
\text{🟢 } \text{VWBP}\% \text{ 巨鯨看多} & \text{VWBP}\% \ge 55.0\% \\
\text{🔴 } \text{VWBP}\% \text{ 巨鯨偏空} & \text{VWBP}\% \le 45.0\% \\
\text{⚖️ } \text{VWBP}\% \text{ 中性分歧} & 45.0\% < \text{VWBP}\% < 55.0\%
\end{cases}$$

### 2.3 StockAliasMatrix 4 層別名解析矩陣
Polymarket 合約問句鮮少直接使用 Ticker 代號，多使用高管姓名或產品名。`StockAliasMatrix` 提供四層拓撲對齊：
1. **Level 1 (Ticker 代號)**：如 `NVDA`, `TSLA`, `AAPL`。
2. **Level 2 (公司正式與俗稱)**：如 `Nvidia`, `Tesla`, `Apple`。
3. **Level 3 (旗艦產品與關鍵技術)**：如 `Blackwell`, `H100`, `Cybertruck`, `FSD`, `Vision Pro`。
4. **Level 4 (核心靈魂人物與高管)**：如 `Jensen Huang`（黃仁勳）, `Elon Musk`（馬斯克）, `Tim Cook`（庫克）。

只要問句文本命中任一層別名，即建立該合約與標的之拓撲映射。

**別名資料的自動填充解析架構（與上述比對層級為正交概念）**：上方 4 層是「文本比對哪一種別名」，`StockAliasMatrix` 另有一套獨立的「別名資料從哪裡取得」4 層快取解析架構，兩者不可混淆：
1. **Tier 1（靜態表 `STOCK_ALIAS_MAP`）**：內建 100+ 檔美股科技/生技/能源/金融個股與大盤 ETF 的預編譯字典，0ms 查詢延遲。
2. **Tier 2（記憶體 LRU 快取 `_dynamic_alias_cache`）**：已解析過的非內建標的直接快取於記憶體，供同一進程生命週期內瞬時複用。
3. **Tier 3（SQLite 持久化快取 `kv_cache`，鍵值前綴 `stock_aliases_{symbol}`）**：跨服務重啟仍保留已動態解析過的別名，避免每次啟動都重新打 API。
4. **Tier 4（Finnhub / yfinance 公司檔案自動衍生）**：對完全陌生的標的（如 `RKLB`、`ASTS`、`SOFI`），即時抓取公司檔案，透過 `clean_company_name()` 清除法律尾綴（`Inc.`、`Corp.`、`Ltd.`、`Holdings`）並保留具辨識度的雙字品牌（如 `Super Micro`、`Taiwan Semiconductor`），寫回 Tier 2/3 供後續查詢命中。

### 2.4 三維輿情共振雷達與五大情境判定矩陣
共振雷達整合以下三維訊號：
- $Whale \in \{\text{Bullish}, \text{Bearish}, \text{Neutral}\}$（來自 VWBP 巨鯨標籤，偵測 `🟢`／`看多` 與 `🔴`／`偏空`）
- $SkewPercentile \in [0, 100]\%$（25-Delta Put/Call 波動率偏斜百分位）
- $PCR_{\text{volume}}$（期權成交量沽購比）

五大共振情境判定準則（依序匹配 `if / elif / else`）：
1. **情境 1：預測市場看多 vs 機構買 Put 避險 (Skew > 80%)**
   - 條件：$Whale = \text{Bullish} \land SkewPercentile > 80.0\%$
   - 評級：`⚠️ 預測市場看多但機構買 Put 避險 (Skew > 80%)`
   - 指引：短線嚴禁追高買權；常態下現貨建議逢高落袋或建立保護性賣權。**強結構豁免**：若標的同時處於 `LONG_GAMMA`（$\text{NetGEX} > 0$）、日線 `SQZ` 動能擴張（expanding daily `SQZ`）且出現動態 `CallWall` 向上重錨定，則**豁免**於本情境之減碼建議——不得僅因 High Skew（$\text{Skew} > 80\%$）恐慌拋售持倉，且於大盤轉正時應提升為**第一順位**追蹤標的（見 [`../valuation_pricing/03_skew_pcr_divergence_confluence.md`](../valuation_pricing/03_skew_pcr_divergence_confluence.md) §2.4）。
2. **情境 2：預測市場偏空 vs 機構偏斜低廉 (Skew < 20%)**
   - 條件：$Whale = \text{Bearish} \land SkewPercentile < 20.0\%$
   - 評級：`💡 預測市場偏空但機構偏斜低廉 (Skew < 20%)`
   - 指引：勿盲目殺跌；具左側反彈潛力，可評估逢低分批接刀（不建議賣出 Put）。
3. **情境 3：巨鯨看多且期權微結構健康**
   - 條件：$Whale = \text{Bullish} \land \neg(SkewPercentile > 80.0\%)$（含 $SkewPercentile \le 80.0\%$ 或 Skew 缺值）
   - 評級：`💎 巨鯨看多且期權微結構健康`
   - 指引：現貨續抱；做多期權僅考慮平值單腿 Call，否則觀望。
4. **情境 4：多重共振偏空，期權沽購比升溫**
   - 條件：$Whale = \text{Bearish} \land (SkewPercentile > 80.0\% \lor PCR_{\text{volume}} > 1.2)$
   - 評級：`💀 多重共振偏空，期權沽購比升溫`
   - 指引：防守為上；降低多頭曝險，嚴守支撐位並配置保護性頭寸。
5. **情境 5：輿情多空分歧**
   - 條件：其他無明確共振之平衡狀態（包含 $Whale = \text{Neutral}$ 或相關指標缺值）。
   - 評級：`⚖️ 輿情多空分歧，期權籌碼處於平衡區間`
   - 指引：保持觀察；等待催化事件或方向性共振突破。

---

## 3. 決策邏輯與狀態機 / 流程圖

### 3.1 雙頁籤終端切換與輿情共振雷達生成流程

```mermaid
flowchart TD
    UserCmd(["指令: /x symbol: 標的"]) --> RenderHub["渲染 SymbolHubView (預設 Tab 1: btn_home)"]

    subgraph TabSwitch ["雙頁籤狀態機 (In-Place Edit)"]
        TabHome["🌌 標的分析中心 (btn_home)<br/>🚦 全局判定, 報價與波動, GEX 結構, 多時間框架動能, 執行與風控"]
        TabSentiment["🎭 輿情社群 (btn_sentiment)<br/>Polymarket, 期權微結構, 即時新聞"]
    end

    RenderHub --> TabHome
    TabHome -- 點擊 btn_sentiment --> FetchSentimentData[獲取預測市場與新聞數據]
    TabSentiment -- 點擊 btn_home --> RenderHub

    FetchSentimentData --> AliasLookup[透過 StockAliasMatrix 4 層解析別名]
    AliasLookup --> MatchPoly[比對候選合約與在線 Fallback 搜尋]

    MatchPoly --> CheckBearish{"問句是否包含<br/>13 組看跌關鍵字?"}
    CheckBearish -- 是 --> InvertProb["P_bullish = 1.0 - P_yes (看跌反轉)"]
    CheckBearish -- 否 --> KeepProb["P_bullish = P_yes"]

    InvertProb --> ApplyWeight["計算保底流動性加權 w = max(Vol, 1000.0)"]
    KeepProb --> ApplyWeight

    ApplyWeight --> ComputeVWBP["計算 VWBP 加權看多勝率與三階標籤"]
    ComputeVWBP --> FetchGreeks["讀取 Skew 百分位與 Volume PCR"]

    FetchGreeks --> ResonanceEngine{五大共振判定邏輯}
    ResonanceEngine --> BuildANSI["組裝 ANSI 共振雷達面板與預測事件清單"]
    BuildANSI --> EditMsg["interaction.response.edit_message() 就地渲染 Tab 2"]
    EditMsg --> TabSentiment
```

---

## 4. 關鍵具名常數與物理約束

| 常數名稱 | 數值 / 門檻 | 物理約束與代碼意涵 | 程式碼檔案路徑 |
| :--- | :--- | :--- | :--- |
| `MIN_NOMINAL_WEIGHT` | `1000.0` (美元) | 預測市場保底名義流動性權重（防止零量合約被抹除或除零） | `nexus_core/cogs/unified_terminal/utils.py:386` |
| `BULLISH_THRESHOLD_PCT` | `55.0%` | 巨鯨看多判定門檻 | `nexus_core/cogs/unified_terminal/utils.py:400` |
| `BEARISH_THRESHOLD_PCT` | `45.0%` | 巨鯨偏空判定門檻 | `nexus_core/cogs/unified_terminal/utils.py:402` |
| `BEARISH_KEYWORDS_COUNT`| `13` 組關鍵字 | 語義看跌反轉判定關鍵字庫總數 | `nexus_core/cogs/unified_terminal/utils.py:274` |
| `SKEW_DEFENSIVE_PERCENTILE` | `80.0%` | 機構極度買 Put 避險警戒線 | `nexus_core/market_analysis/sentiment/skew_taxonomy.py:28`（於 `sentiment_feeds.py:58,74` 引用） |
| `SKEW_BULLISH_PERCENTILE`  | `20.0%` | 機構偏斜極度低廉/無看空踩踏線 | `nexus_core/market_analysis/sentiment/skew_taxonomy.py:29`（於 `sentiment_feeds.py:77` 引用） |
| `PCR_BEARISH_THRESHOLD` | `1.20` | Volume PCR 沽購比高於此值視為空頭顯著升溫（`pcr_val > 1.2`） | `nexus_core/cogs/embed_builders/alert_embeds/sentiment_feeds.py:63,95` |
| `PCR_BULLISH_THRESHOLD` | `0.70` | Volume PCR 沽購比低於此值於面板標為多頭買氣偏強（`pcr_val < 0.7`） | `nexus_core/cogs/embed_builders/alert_embeds/sentiment_feeds.py:65` |

---

## 5. 邊界條件、風控熔斷與例外處理

### 5.1 Polymarket API 延遲與在線搜尋回退（Online Fallback）
- **快照優先**：系統優先在背景排程抓取的快照候選合約（`candidate_markets`）中進行別名過濾，達成 0 延遲渲染。
- **在線回退搜尋**：若快照中未命中任何合約，自動透過 `bot.polymarket_service.get_symbol_markets(symbol, limit=5, active_only=True)` 發起在線搜尋；若依然無合約，雷達面板中顯示 ` └─ 狀態: 暫無預測市場數據`，共振引擎安全將巨鯨信號標記為中性，不阻斷其他模組。

### 5.2 零成交量與極端小資金合約防護
- 當預測合約無人下注（$Vol_i = 0$）時，保底權重 $w_i = 1000.0$ 保證其機率仍以微弱名義比重參與平均，且分母絕對大於 0（$\sum w_i \ge 1000 > 0$），徹底杜絕 ZeroDivisionError。
- 在呈現層，若 $Vol_{\text{actual}} = 0$，格式化標籤會自動省略池量顯示，僅標記 `(N檔加權)`，向交易員誠實揭露流動性真實性。

### 5.3 雙頁籤就地切換與 Discord Token 逾時防禦
- `SymbolHubView` 內建 300 秒超時機制。所有的按鈕切換均採用 `interaction.response.edit_message()` 就地更新單一訊息，完全不建立新的 Followup 訊息，杜絕 Discord API 40094 限制，並維持界面潔淨。

---

### 5.4 主動推播已全數移除（WebSocket 只負責訂單簿保鮮）
`services/polymarket_service.py` 不再有任何 Discord 推播：Polymarket 巨鯨與機率突變推播、其推播冷卻與去重鍵，以及管理員測試指令都已移除，對應的通知頻道由遷移 `v104` 退役（key 清單見 [`../platform/03_notification_center.md`](../platform/03_notification_center.md)）。WebSocket 串流保留，只負責讓本地訂單簿保持新鮮，供 `/poly_list`、`/x` 輿情頁與對沖警報的市場快照（`get_market_snapshot`）讀取。本篇的 VWBP 判讀因此只出現在手動查詢的面板，不會主動打擾使用者。

WebSocket market channel 只處理下列事件（單一物件或陣列），其餘忽略：

- `book`：完整快照，取代該資產的本地訂單簿（缺 `bids`／`asks` 陣列時保留原狀）。
- `price_change`：增量更新，**只套用到已有快照的資產**；沒有快照的資產不以增量建簿，改排程補抓。
- `last_trade_price`：不推播，只在該資產尚無本地訂單簿時於背景以 REST 補抓。

背景補抓同時最多 `BOOK_FETCH_MAX_INFLIGHT = 4` 筆，`is_memory_safe()` 不通過時略過，之後的事件再重試；抓取失敗（非 200 或例外）的資產進入 `BOOK_FETCH_NEGATIVE_TTL_SECONDS = 300` 秒（5 分鐘）負快取，期間 WebSocket 路徑不再排程。REST 請求期間若 `book` 事件已寫入較新的快照，遲到的 REST 結果不覆蓋它。

市場快照只在本地訂單簿**買賣兩邊都有掛單**時以買一／賣一中間價顯示賠率；單邊或空簿一律沿用 Gamma 價格。快照會略過價格無效（缺值、無法解析、非有限值或不在 0 到 1 之間）的 token；所有 token 都無效的市場不列入。

**訂閱範圍與上限（2026-12）**：每次（重新）連線前以 Gamma `/markets?active=true&closed=false&order=volume24hr&ascending=false` 分頁（每頁 100 筆、最多 10 頁）取得活躍市場，依 24 小時成交量由高到低逐一檢查；只保留有 `clobTokenIds` 且通過 `_is_relevant_market` 類別閘門的市場，以**整個市場**為單位（不拆開同一市場的 token）加入訂閱，直到 `POLY_WS_MAX_SUBSCRIBED_TOKENS = 500` 個 token（約 250 個二元市場）為止，達上限即停止翻頁。順序固定（依成交量），去重不打亂順序，預熱 `/book` 的前 50 個 token 因此屬於成交量最高的市場。某一頁回非 200 時記警告並停止翻頁、保留已取得的頁面；一個市場都沒有取得時回傳空清單、沿用上一輪的市場資料並稍後重試。`_active_markets`（`/poly_list`、`/x` 與對沖快照的資料來源）只含實際訂閱的市場，每一筆賠率都有即時訂單簿可用。連線時明確設定 `max_size = POLY_WS_MAX_MESSAGE_BYTES`（8 MiB）：伺服器把訂閱後的初始 `book` 快照合併成單一訊息，2026-12-10 實測 100／200／300／500／600 個 token 分別約 0.53／1.01／1.37／2.01／2.29 MB，websockets 預設上限 1 MiB 在約 200 個 token 時就會以 1009 斷線並無限重連；訂閱 1000 個以上 token 時伺服器則不送初始快照。記憶體估算：每個訂單簿約 6 KB 的 Python 物件，500 個約 3 MB，解析初始快照的暫時峰值約 20–30 MB，`_market_cache` 最多約 750 筆、不會觸發淘汰。市場快照（`get_market_snapshot`）每筆另帶 `volumeNum`、`slug`、`event_slug`，`/x` 的 VWBP 加權與合約連結因此可直接沿用快照。已知限制：市場清單只在（重新）連線時更新。

**類別閘門（`_is_relevant_market`）**：優先看 Gamma 的分類欄位——`sportsMarketType` 有值，或 `feeType` 以 `sports_fees`／`weather_fees` 開頭者一律排除；`culture_fees` 開頭者也排除，但題目含 `units sold`／`sales`／`revenue`（公司營運數字，例如遊戲銷量）者例外，仍照一般規則判斷。分類欄位缺漏時（線上搜尋結果常見）由關鍵字黑名單兜底，黑名單含體育、娛樂、天氣與電競（`Counter-Strike`、`Dota`、`Valorant`、`League of Legends`、`Esports`）及「Person of the Year」。總經、政治、加密貨幣、科技與財經類不受分類規則影響。

### 5.x 最低池量門檻（2026-10-07）

總池量低於 `POLYMARKET_MIN_POOL_USD`（$100,000）時不判讀，回傳「⚪ 池量不足（$X，N檔），不判讀」，此字串不含「N% 巨鯨…」標籤，背離檢查視為缺值。0 成交量合約不納入加權（移除舊的 `max(vol, 1000)` 基底權重）。

合約機率取 token 的 `price`，缺值或無效時改用 `odds`（兩者皆接受數字字串，僅限 0–1 的有限數值，bool 不算）。兩者皆無效的合約視為無報價：加權時整筆略過（不計權重、檔數與池量，全部無報價即回傳 `N/A`），合約清單顯示 `<outcome>: 暫無報價`；真正的 0 仍照 0% 計算。

## 6. 核心程式碼檔案路徑關聯

- `nexus_core/cogs/unified_terminal/utils.py`
  - `calculate_polymarket_weighted_odds`: VWBP 加權看多勝率計算演算法
  - `_is_bearish_market_question`: 13 組看跌關鍵字反轉判定函式
  - `_get_matched_poly_markets`: Polymarket 合約別名過濾與線上回退
- `nexus_core/services/polymarket_service.py`
  - `PolymarketService`: 市場快照、搜尋與 WebSocket 訂單簿保鮮（`_handle_ws_payload`、`_schedule_book_fetch`，`BOOK_FETCH_MAX_INFLIGHT = 4`、`BOOK_FETCH_NEGATIVE_TTL_SECONDS = 300`）；無任何推播；訂閱上限 `POLY_WS_MAX_SUBSCRIBED_TOKENS = 500`、`POLY_WS_MAX_MESSAGE_BYTES = 8 MiB`（`_fetch_all_active_asset_ids`、`_monitor_loop`）
- `nexus_core/market_analysis/stock_alias_matrix.py`
  - `StockAliasMatrix`: 4 層拓撲別名對齊庫
  - `_dynamic_alias_cache` / `clean_company_name`: 別名自動填充解析架構之 Tier 2 記憶體快取與公司名稱清理函式
- `nexus_core/cogs/unified_terminal/symbol_view.py`
  - `SymbolHubView`: 雙頁籤互動視圖控制器（`btn_home` 與 `btn_sentiment`）
- `nexus_core/cogs/embed_builders/alert_embeds/sentiment_feeds.py`
  - `create_media_sentiment_embed`: 三維輿情與期權共振雷達 ANSI 面板建構器
- `nexus_core/market_analysis/sentiment/skew_taxonomy.py`
  - `SKEW_DEFENSIVE_PERCENTILE` / `SKEW_BULLISH_PERCENTILE`: 25-Delta Skew 防禦／看多百分位門檻常數（單一來源）
