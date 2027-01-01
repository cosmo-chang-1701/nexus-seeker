# 異常期權活動 (UOA) 權利金排序與時段進度正規化技術規格書

## 1. 核心哲學與適用市場環境

異常期權活動（Unusual Options Activity, UOA）代表機構主力、對沖基金或知情交易者（Informed Traders）利用期權市場的高槓桿非線性特性，建立大規模方向性押注或極端尾部避險的微觀訂單流痕跡。

在傳統期權掃描系統中，普遍存在兩大扭曲實質資金流向的痛點：
1. **成交量（Volume）排序陷阱**：
   若單純依成交口數排序，低價投機股（如股價 $2、權利金 $0.05）的 5,000 口成交（名目金額僅 $25,000 美元），會輕易排在權值龍頭（如 NVDA 股價 $130、權利金 $8.00）的 1,500 口成交（名目金額高達 $1,200,000 美元）之前。這會導致雷達終端充斥著無關痛癢的散戶廉價合約，而遺漏真正的機構巨鯨大單。
2. **盤中時間維度的累積失真**：
   期權未平倉量（Open Interest, OI）是前一交易日結算後的靜態固定值，而盤中成交量（Volume）則隨開盤時間持續累加。若設定固定的比值門檻（例如 $\text{Volume}/\text{OI} \ge 1.0$）：
   - 在開盤後 10 分鐘出現 $1.0\text{x}$，代表短短 10 分鐘內成交量已超過前日總未平倉，具備極端猛烈的衝擊強度；
   - 在收盤前 10 分鐘累積達到 $1.0\text{x}$，則僅是全天正常流動性換手的結果。
   兩者在量化意義上天差地別，固定比值門檻在早盤過於遲鈍、在尾盤又產生過多偽陽性。

Nexus Seeker 的 UOA 遙測模組全面推行了**名目價值權利金排序（Notional-Value Ranking）**、**時段進度正規化（`paced_ratio`）**與**三分類標籤體系（SWEEP / BLOCK / CROSS）**，重塑真實訂單流的量化標準。

---

## 2. 數學模型與量化推導

### 2.1 權利金名目價值排序 (Notional-Value Ranking)
對於期權鏈上的任一交易候選列，其實質投入的名目權利金（Notional Premium）計算如下：
$$
\text{Notional Value} = \text{Trade Price} \times \text{Volume} \times 100
$$
- `Trade Price`：期權最近成交價（或最後報價）。
- `Volume`：當日累積成交口數。
- 乘數 `100`：每口標準美股期權對應 100 股現貨。

在 `detect_uoa` 與 `detect_uoa_with_physical_caps` 中，系統在候選篩選階段計算出 `notional_value`，並將最終前 5 大主力單的排序依據從成交量降序全面升級為：
$$
\text{Rank Order} = \operatorname{sort\_descending}(\text{UOA List}, \; \text{key} = \text{notional\_value})[:5]
$$
這保證了終端呈現的「最強主力單」（Top UOA）必然是全市場實質資金下注規模最龐大的合約。

### 2.2 交易時段進度經過比例與鉗制公式
在紐約證券交易所（NYSE）常規交易時間（09:30 至 16:00 ET，總計 390 分鐘 = 23,400 秒）內，定義當前時間戳 $t$ 的交易時段經過比例 $f_{\text{elapsed}}$：
$$
f_{\text{elapsed}} = \frac{t - t_{\text{open}}}{t_{\text{close}} - t_{\text{open}}} \in (0.0, \; 1.0]
$$

為防止在開盤極早期（前 20 分鐘）分母趨近於零導致倍數失真爆炸，引入分母下限鉗制（Clamp）：
$$
\hat{f}_{\text{elapsed}} = \max\big(0.05, \; \min(1.0, \; f_{\text{elapsed}})\big)
$$
- **開盤前 20 分鐘**：$\hat{f}_{\text{elapsed}} = 0.05$，犧牲極早期靈敏度以換取數值穩定性。
- **非交易時段（盤前、盤後、週末、假日）或查詢例外**：$\hat{f}_{\text{elapsed}} = 1.0$，等同不作任何放大。

### 2.3 時段進度正規化比值 (`paced_ratio`)
將原始放量比外推至全天收盤預估比值：
$$
\text{paced\_ratio} = \frac{\text{Volume} / \text{OI}}{\hat{f}_{\text{elapsed}}}
$$
- **統計意義**：`paced_ratio` 衡量的是「若標的在全天剩餘時間維持當前流速，收盤時預計將達到的 Volume/OI 比值」。
- **顯示捨入**：UOA 表格的 `ratio_str`（`uoa_telemetry.classify_uoa_trade()`）以**四捨五入**保留兩位小數（如 $256{,}096 / 52{,}943 = 4.837 \to$ `4.84x`），與其他呈現路徑的 `:.2f` 一致；所有門檻判斷一律讀浮點 `ratio`，不讀字串。
- **架構原則**：`paced_ratio` 為純附加欄位，專供微觀結構出場（如 `SL-主力對沖`）進行橫跨全天的均勻靈敏度捕捉；既有已校準的各項常規門檻（如進場鐵律的 `ratio >= 0.8x`）維持原始 `ratio` 不變，實現零破壞性升級。

### 2.4 SWEEP / BLOCK / CROSS 三分類訂單流標籤
結合訂單形狀啟發式與執行價 Bid/Ask 位置，演算法將訂單流分類為三種微觀屬性：
$$
\text{Trade Classification} =
\begin{cases}
\text{⚖️ CROSS}, & \text{若 } |\text{Trade Price} - \frac{\text{Bid} + \text{Ask}}{2}| < 10^{-4} \quad (\text{平盤大宗對倒 Crossing，優先度最高}) \\
\text{📦 BLOCK}, & \text{若 } \text{Volume} \ge 1,500 \land (\text{Volume} \bmod 100 == 0) \quad (\text{整百手大額區塊交易}) \\
\text{🔥 SWEEP}, & \text{其他跨市場主動掃單 (Intermarket Sweep Order)}
\end{cases}
$$

### 2.5 Whale Hedge 巨鯨避險排除標籤
若偵測到大額 PUT 買單，且 Delta 呈現深價內特徵：
$$
\text{Type} == \text{"PUT"} \land \Delta < -0.65
$$
自動在意圖欄位標註 `｜Whale_Hedge (巨鯨避險)`。量化策略禁止將該單據計入看跌放空信號，認定其為機構持有龐大現貨底倉時所配置的被動對沖保險單。

---

### 2.6 意圖文案的到期日防線（0DTE 標示）

`classify_uoa_trade` 的 `intent` 只改文案，不改方向、`action` 與門檻：

- **0DTE 標示**：BTO 分支中 `dte == 0` 時，`DTE=0` 就地改寫為 `0DTE`（少 1 字）；不在 `intent` 尾端追加文字，避免拉寬 /x UOA 表整列。`dte >= 1` 維持 `DTE=N`。
- **DTE≤1 的深價內買單不視為吸籌**：`ITM_Whale_Accumulation` 且 `dte <= 1` 時，改用「深價內方向性看漲（看跌）買盤（臨近到期）」文案，不出現「吸籌」「建倉」；`dte >= 2` 維持原文案。
- **fallback 不宣稱機構**：無現價（無 moneyness）且 `dte <= 3` 的 CALL／PUT 末日文案由「機構在」改為「在」；`dte > 3` 的 fallback 不變。

## 3. 決策邏輯與狀態機 / 流程圖

```mermaid
flowchart TD
    Start([啟動 UOA 訂單流檢測]) --> FetchChains[抓取標的近 4 個到期日完整期權鏈]
    FetchChains --> GetTime["獲取交易時段經過比例 f_elapsed<br/>NYSE 行事曆精確換算 鉗制下限 0.05"]

    GetTime --> LoopRows[遍歷期權鏈各合約履約價]
    LoopRows --> FilterCandidates{"滿足雙軌候選篩選?<br/>(1) Sweep: Vol > 3x OI 且 Vol >= 300<br/>(2) Whale: Vol >= 500 且 名目 >= $250k"}

    FilterCandidates -- 否 --> SkipRow[略過此合約]
    FilterCandidates -- 是 --> CalcMetrics[計算 BS Greeks、名目價值與 paced_ratio]

    CalcMetrics --> ClassifyTrade{訂單流三分類判定}
    ClassifyTrade -- "TradePrice == Midpoint" --> MarkCross[標記: ⚖️ CROSS 平盤大宗對倒]
    ClassifyTrade -- "Vol >= 1500 且 Vol % 100 == 0" --> MarkBlock[標記: 📦 BLOCK 區塊大單]
    ClassifyTrade -- 其他 --> MarkSweep[標記: 🔥 SWEEP 跨市場掃單]

    MarkCross --> CheckWhaleHedge
    MarkBlock --> CheckWhaleHedge
    MarkSweep --> CheckWhaleHedge

    CheckWhaleHedge{PUT 且 Delta < -0.65?}
    CheckWhaleHedge -- 是 --> AddHedgeTag[附加標籤: Whale_Hedge 巨鯨避險]
    CheckWhaleHedge -- 否 --> NormalIntent[維持常規意圖]

    AddHedgeTag --> Collect[加入合格 UOA 集合]
    NormalIntent --> Collect

    Collect --> SortDesc[按 notional_value 降序排序]
    SortDesc --> Top5[切片取前 5 大主力合約 Top UOA]
    Top5 --> End([輸出結構化 UOA 列表])
```

---

## 4. 關鍵具名常數與物理約束

| 常數名稱 | 數值 / 門檻 | 物理 / 代碼約束 | 程式碼檔案路徑 |
| :--- | :--- | :--- | :--- |
| `max_expiries` | `4` | UOA 掃描抓取的最大到期日數量 | `nexus_core/market_analysis/sentiment/uoa_detector.py` |
| `vol_oi_ratio` | `3.0` | Sweep 候選篩選最低 Volume/OI 門檻 | `nexus_core/market_analysis/sentiment/uoa_detector.py` |
| `min_volume` | `300` | 候選篩選最低合約成交口數 | `nexus_core/market_analysis/sentiment/uoa_detector.py` |
| `max_non_index_nominal` | `$500,000,000.0` | 個股單場合約名目上限（防範異常壞數據） | `nexus_core/market_analysis/sentiment/uoa_detector.py` |
| `min_fraction` | `0.05` ($5\%$) | 開盤時段進度正規化分母下限鉗制值（約開盤 20 分鐘） | `nexus_core/market_time.py` |
| `_MICROSTRUCTURE_SL_WHALE_PUT_MIN_NOTIONAL_USD` | `$500,000.0` | SL-主力對沖單筆 PUT BTO 最低名目金額 | `nexus_core/market_analysis/dynamic_rollover/constants.py` |
| `UOA_ATM_BAND_PCT` | `0.025` ($2.5\%$) | 履約價距現價不足此比例一律判為平價 (ATM) 方向性博弈 | `nexus_core/market_analysis/uoa_telemetry.py` |
| `UOA_DEEP_ITM_MIN_DELTA` | `0.80` | 「ITM 機構主力吸籌」要求的最低 $|\Delta|$；未達者為 `ITM_Directional` | `nexus_core/market_analysis/uoa_telemetry.py` |
| `SPREAD_VOLUME_RATIO_TOL` | `0.25` | BTO／STO 兩腿成交量相差在 ±25% 內才配對為價差組合 | `nexus_core/market_analysis/uoa_telemetry.py` |

> 註：原右側條件四 $200,000 名目門檻已於 2026-11 隨退役邏輯刪除。

---

## 5. 邊界條件、風控熔斷與例外處理

1. **時段進度單次快照共用設計**：
   在 `detect_uoa` 與 `detect_uoa_with_physical_caps` 入口處，`market_time.get_trading_day_elapsed_fraction()` 僅執行一次，傳入下游所有候選列。此舉避免在數百列期權數據迴圈中反覆查詢 NYSE 行事曆與時區轉換，消除不必要的 CPU 負擔。
2. **壞數據熔斷防護 (`max_non_index_nominal`)**：
   在極少數爬蟲異常情況下，若數據源提供錯誤的價格或成交量，導致名目價值被放大至荒謬的天文數字，代碼內建 5 億美元的名目價值天花板，超越此值之單據直接剔除，防止污染排名。
3. **除零防護**：
   若標的未平倉量 $\text{OI} == 0$，在候選篩選階段 `openInterest > 0` 的遮罩直接將其過濾，根絕零除例外（ZeroDivisionError）。

---

4. **UOA 的兩種儲存：最新快照 vs 可回看歷史**：
   UOA 有兩個持久化目的地，語意刻意不同，不可互相取代。
   - `kv_cache` 的 `uoa_{SYMBOL}`（由 30 分鐘深度掃描 `IntradayScanPipeline._refresh_uoa_cache` 寫入，供 `/x` 終端複用；個股深度心跳推播已移除，這一步是資料更新、與任何通知頻道無關，每輪每個非 green 標的只刷新一次）是
     `ON CONFLICT DO UPDATE` 的 **upsert**——每輪覆蓋前一輪，整張表每個標的
     永遠只有一列。它回答「**現在**有沒有機構掃單」。
     抓取失敗（無到期日、現價無效、任一目標到期日期權鏈抓取例外或回傳空值、或偵測過程例外）時，三個寫入端——`IntradayScanPipeline._refresh_uoa_cache`、`/x` 快取未命中的 SWR 自癒、`/x` 慢路徑——皆以 `detect_uoa(..., strict=True)`／`detect_uoa_with_physical_caps(..., strict=True)` 呼叫，收到 `UoaFetchError` 即**略過寫入**（`uoa_history` 亦同），保留舊快照與其 `updated_at`，年齡照實累積，超過 `_UOA_SNAPSHOT_MAX_AGE_SECONDS` 由 `/x` 標示過期；慢路徑的 `radar_terminal_{SYM}` 快照該次不含 `uoa` 欄位，當次回傳給呼叫端的清單仍為空（不把舊資料帶進進場判斷）。只有「抓取成功但沒有異常活動」（含期權鏈修剪後為空、OI 未就緒）才以空清單覆寫。其他只讀取結果、不寫快取的呼叫端維持預設的寬鬆模式（失敗回空清單）。
   - `uoa_history`（migration `v077`）為**逐筆累積**，去重鍵為
     `(symbol, 15m bar, expiry, strike, type, action)`，回答「**最近 N 個交易日**
     有沒有出現過機構買盤」。原消費者是右側進場鐵律條件四的 Regime III-B 時間窗
     （見 [`../strategies/02_right_side_momentum_ironclad.md`](../strategies/02_right_side_momentum_ironclad.md) §2.4.1），
     該鐵律已退役；目前 `get_recent_uoa()` 沒有任何正式環境讀取端，本表是刻意保留（供日後回看），
     只寫入與清理。
   兩者共用同一份 `detect_uoa()` 結果，**不產生任何額外的期權鏈抓取成本**。
   `uoa_history` 只落地原條件四判定用得到的欄位（不含 delta/iv/bid/ask），
   保留 10 個**交易日**（以 `get_trading_days_ago_utc(10, for_purge=True)` 計算截止點，
   與回看窗用同一把尺；行事曆查詢失敗時退回較長的日曆窗，寧可少刪），由 03:00 ET 離峰排程清理。
   ⚠️ `detect_uoa()` 只回傳名目價值**前 5 大**（`uoa_detector.py`），
   因此 `uoa_history` 繼承同一個截斷——它記錄的是「最顯著的機構活動」，
   不是完整的 UOA 全集。

5. **意圖語義的四道防線**（`uoa_telemetry.py` / `uoa_detector.py`）：
   - **價內外分級**：`check_uoa_moneyness()` 先以 `UOA_ATM_BAND_PCT` 劃出平價帶，再以 Delta 區分深價內吸籌與淺價內方向性押注。距現價 < 2.5% 的末日合約 Delta 約 0.4~0.65，是高槓桿方向性博弈，不是鎖定高 Delta 的吸籌。
   - **STO 只有價外才是牆**：「物理封頂天花板／支撐地板」只適用於賣出**價外**合約；價內 STO CALL 是備兌鎖利或多方平倉，價內 STO PUT 是空方平倉，文案據實改寫。進場閘門 `detect_uoa_sto_call_physical_cap()` 原本就以 `strike > ref` 約束，行為不變。
   - **價差配對**：`annotate_spread_structures()` 在截斷前 5 大**之前**，把同到期日、同類型、成交量 1:1（容差 `SPREAD_VOLUME_RATIO_TOL`，可由近而遠累加多腿）的 BTO／STO 腿標記為垂直價差或多腿組合。賣出腿標 `spread_role="SHORT_LEG"`，CALL 腿代表價差獲利上限、PUT 腿屬價差結構邊界（非機構獨立承接地板），`detect_uoa_sto_call_physical_cap()` 不再把它計為物理封頂。標籤逐檔列出履約價（`$1070+$1075`，不用區間寫法，避免把中間的賣出腿讀成買入）；兩側皆配對的多腿組合附註買賣量比（約 2:1 即實為淨買入）。改寫賣出腿意圖時保留句尾的價內外判定基準註記（`moneyness_basis_note`）。
   - **首次偵測現價錨點**：期權鏈的 volume 是全日累積量，同一筆大單會被反覆重新分類。`_uoa_spot_anchor`（`BoundedCache`，鍵含美東日期）記錄合約首次成為 UOA 時的現價，價內外一律以該錨點判定，避免股價大漲後把原本的價外投機「事後改寫」為價內吸籌；錨點與現價不同時意圖文案會註明判定基準。**只在正規交易時段（`market_time.is_market_open()`）寫入錨點**：盤前現價是前收、期權鏈 volume 仍是前一交易日的量，若此時建錨，當日盤中所有成交都會被以前收判定價內外；非交易時段沿用當日既有錨點、但不新建，行事曆查詢失敗時視為非交易時段。程序重啟即重置，屬可接受的降級。**地板／天花板失效改寫（2026-10-17）**：錨點分類不變，但 STO PUT 標為「強力構築下行支撐地板」而現價已跌破履約價、或 STO CALL 標為「鎖死上方天花板」而現價已突破履約價時，`apply_breached_level()` 以當下現價將該子句改寫為「現價已跌破、地板失效」／「現價已破、封頂失效」（長度不超過原子句），並在結果帶 `level_breached=True`；貸方價差賣出腿的角色註記隨之改為「賣方地板已破／賣方上限已破」。**渲染期再核對**：`/x` 在輸出 UOA 欄位前以 `reconcile_breached_levels()` 用與「跌破」警示相同的現價（`c_val`，缺失時退回 GEX `spot`）重新核對（淺拷貝，不改共享快取），故錨點時為平價、未被標成地板的 STO（`level_breached` 從未設定），以及偵測器現價與面板現價不一致的情況，也會把貸方價差角色註記改為「賣方地板已破／賣方上限已破」；角色註記字串與 `annotate_spread_structures()` 共用常數。（PLTR $190 STO PUT 於 196 偵測、跌至 188.32 後仍寫地板的案例。）
6. **無套利下界**：`sanitize_option_trade_price()` 剔除低於內含價值（容差 $\max(0.05, 0.5\%\times\text{內含})$）的 `lastPrice`——那是現價大幅移動之前的舊成交。先退回當下 bid/ask 中價（方向分類隨之歸為 MIDPOINT），中價也不合理則剔除該合約。

7. **方向信心與日累積標示（2026-10-07 起）**：資料源只有「末筆成交價＋當下 Bid/Ask 快照」，且把全日累積量歸給末筆一筆的方向。實測相隔 8 分鐘重跑，同一合約會在 STO 與 BTO 間整列互換。`assess_direction_confidence()` 因此在規則 A/B 之前攔截：
   - **末筆偏離報價**：末筆超出 NBBO 多於 $\max(\text{UOA\_MIN\_TICK},\ \text{UOA\_STALE\_PRINT\_SPREAD\_FRAC}\times\text{價差})$。
   - **價差過窄**：價差 ≤ `UOA_UNINFORMATIVE_SPREAD_TICKS` × `UOA_MIN_TICK`，末筆落在 Bid 或 Ask 只是擲硬幣。
   - 兩者一律歸為既有的 `⚖️ MIDPOINT (Cross)` 字串（下游以 `"STO"`/`"BTO"` 字串判斷的價差配對、物理封頂、`uoa_history` 因此自動排除），另以 `direction_note` 帶出原因，呈現為「❔ 未定」。
   - 量 < OI 時 intent 附註「量<OI，開／平倉未定」；`action` 字串不變。
   - `trade_type` 缺值時由量體形狀推斷 SWEEP／BLOCK，`trade_type_inferred=True` 時呈現層改標「📊 日累積」；`oi_change_net` 缺值以 `vol−oi` 代理時 `oi_change_is_proxy=True`，顯示「(—)」。**`trade_type` 與 `oi_change_net` 的值不變**（`skew_commentary` 以 `trade_type == "SWEEP"` 計算淨 UOA Delta，改值會動到閘門）。
   - **跨式**：`annotate_straddle_structures()` 把同到期日、同履約價、CALL 與 PUT 同為 STO（或同為 BTO）且量比 ≤ `STRADDLE_VOLUME_RATIO_MAX`（2.0）的兩腿標 `structure="STRADDLE"`；STO 跨式兩腿同時標 `spread_role="SHORT_LEG"`，物理封頂清單對應項加 `structure_leg=True`，GEX 的「機構大單 vs PutWall 分歧」警示排除這些腿與價內 STO PUT。
   - **生效日 2026-10-07**：此日起 30 分鐘管線的物理封頂 STO 清單會比先前少（末筆偏離報價與窄價差不再算 STO）。這是資料清洗，不是閘門門檻變更；calibration 比較前後樣本時須以此日分段。

8. **推測語氣與交叉引用對齊（2026-10-08 起）**：價差配對只依「同到期日、同類型、成交量 1:1」的日累積量推測，未必是同一筆下單，因此 intent 一律寫「疑似{標籤}賣出腿／買入腿（日累積配對）」；`spread_label`、`spread_role` 的**值不變**。`/x` 的「大單 ↔ PutWall 分歧」取自全鏈封頂掃描，與前 5 大 UOA 表母體不同：該筆 (到期日, 履約價, PUT) 不在表內時標〔全鏈掃描，表外〕，到期日與 GEX 涵蓋的到期日不同時標〔跨到期〕（見 [`01_gex_topology_and_walls.md`](01_gex_topology_and_walls.md) §2.1）。
9. **價差四分類與貸方賣出腿（PR fix/x-panel-wall-integrity）**：`annotate_spread_structures()` 依買入腿相對賣出腿的位置分類——Bull Call（借方）、Bear Call（**貸方**，賣低買高 Call）、Bull Put（**貸方**，賣高買低 Put）、Bear Put（借方）；多腿組合（兩側皆有買入腿）維持舊文案。賣出腿新增欄位 `spread_credit`（貸方為 True），貸方 `role_note` 改為「賣方看跌上限（貸方價差，定義風險封頂）」／「賣方看守地板（貸方價差，定義風險承接）」；`spread_role`、`spread_label` 的值不變，`detect_uoa_sto_call_physical_cap` 照樣跳過 SHORT_LEG（閘門不動）。全鏈封頂清單對應項同步標 `spread_credit`，`/x` 以「非價差腿，或貸方價差賣出腿」為呈現條件：PutWall 分歧加〔貸方價差〕、上檔新增 STO CALL「封頂」行（距 CallWall 不超過 `_GEX_STO_DIVERGENCE_THRESHOLD_PCT` 或在其下方）。
10. **被跌破的 STO Put（呈現層；2026-12 起 `/x` 已不再輸出此獨立行；STO 大單分歧／封頂／跌破行與 `⚠買` BTO 標記一併移除，穿越狀態只在第 12 點的 UOA 展開表內呈現）**：STO PUT 履約價 $>$ 現價且 $\le$ 現價 $\times (1+5\%)$（`_STO_PUT_BREACH_MAX_PCT = 5.0`，PRE_CALIBRATION）時，`/x` 下檔輸出「已跌破(價內)：賣方轉虧，承接失效，續跌恐回補/指派拋壓（啟發式）」，避免護盤型 STO Put 被跌破後訊號消失。
11. **期權鏈 OI 未就緒（夜間／盤前，呈現層）**：夜間與盤前的 Yahoo 期權鏈 OI 與 bid/ask 常為 0，候選篩選的 `openInterest > 0` 遮罩會得到空清單，與「真的沒有異常活動」無法區分。`uoa_detector.py` 以**列占比**判定：所有已抓取期權鏈中 `openInterest > 0` 的列數占比低於 `_UOA_OI_READY_MIN_ROW_SHARE`（0.10）即視為未就緒（不用 ΣOI：夜間 NVDA 仍有 ΣOI = 32）。2026-11-11 實測：夜間 NVDA 2/165 列（1.2%）、TSLA 0/256、MRVL 0/206；前一日日間 90/97（93%）、158/179（88%）。結果以 `BoundedCache` 逐標的存放，由 `last_chain_oi_missing(symbol)` 讀取（`True`／`False`／`None`）；**只有實際抓到期權鏈（非空且現價 $>0$）才寫 True／False**，無到期日、現價無效與例外路徑一律覆寫為 `None`，避免沿用前一位呼叫端的舊值。`detect_uoa` 與 `detect_uoa_with_physical_caps` 皆記錄，函式簽名與回傳形狀不變。`/x` 深度分析把旗標放進 `uoa_oi_missing`；UOA 清單為空且旗標為 `True` 時，欄位顯示「期權鏈未平倉量尚未就緒（夜間／盤前），無法判定異常活動」，否則維持「目前無顯著異常活動」。UOA 表格渲染例外時記 `WARNING` 並顯示「UOA 表格渲染失敗」，不再靜默丟欄。偵測門檻與候選篩選不變。

12. **/x UOA 欄位的折疊／展開規則與穿越重核對（2026-12 起，呈現層）**：`/x` 的「🐋 異常活動 (UOA)」欄位**預設折疊**，只有下列條件**全部成立**才展開：
    - 時段為**盤中或盤後**（盤後是當日已完成的流量；盤前與休市折疊）；
    - `uoa` 非空；
    - `uoa_oi_missing` 不為 True（OI 已就緒，見第 11 點）；
    - 盤中時 `uoa_age_seconds` 為 `None` 或 $\le$ `UOA_MAX_AGE_SECONDS`（$1800$ 秒＝30 分鐘，PRE_CALIBRATION／僅呈現，沿用原 30 分鐘門檻）。
    不展開時整個欄位不印，改在最後一欄 `ℹ️ 盤前／無效欄位已折疊` 標示：盤中、`uoa` 非空且資料年齡 $> 1800$ 秒標 `UOA (快取 {N}h)`，$N = \max(1, \text{round}(\text{age}/3600))$（即使同時 OI 未就緒也用此標籤）；其餘折疊情形標 `UOA`。年齡恰為 $1800$ 秒仍展開；展開時若有資料年齡，欄名由 `format_cache_age_suffix(uoa_age, stale_threshold_seconds=UOA_MAX_AGE_SECONDS)` 加時間後綴：年齡 $> 1800$ 秒附 ` [快取逾時，更新於…]`（「…」為「N分鐘前／N小時前／N天前」，不足 1 分鐘為「剛剛」），否則附 ` (更新於…)`；年齡恰為 $1800$ 秒屬未逾時。逾時的年齡一律**無條件進位**到整分鐘（$1800.1$ 秒印「31分鐘前」，避免印成門檻值本身；雷達 🕓 註記同此規則），未逾時仍無條件捨去。UOA 年齡是結果**寫入快取（重抓）的時間**，不是成交時間；底層期權鏈可能是最多 30 分鐘前的 edge 快照，因此實際資料可能再舊 30 分鐘。`level_breached` 與 GEX 的 `_is_stale_cache` **都不影響**折疊判定。注意：`/x` 目前即時抓取 UOA、資料流不帶 `uoa_age_seconds`（只有雷達路徑會設），因此 `UOA (快取 Nh)` 分支在 `/x` 實務上僅於上游提供該欄位時才會出現。雷達慢速路徑抓取失敗時不寫入任何快取：$1800$ 秒內的 `uoa_{SYM}` 快照沿用並帶真實年齡；超過 $1800$ 秒時清單為空、仍帶真實年齡；沒有快照（或年齡不明）時清單為空、年齡未知。雷達 RTH 快速路徑（`radar_data.py`）不在當次掃描內等待抓取（背景重抓見第 13 點）：`uoa_{SYM}` 快取未命中、且雷達快照中也沒有 `uoa` 清單時標 `uoa_unpolled=True`、`uoa_fetch_failed=False`，意為尚未輪詢、背景 SWR 補抓中，**不是**抓取失敗；慢速路徑抓取失敗才標 `uoa_fetch_failed=True`。兩者在雷達降級判定中分列：`uoa_fetch_failed` 對應數據降級（`UOA 抓取失敗`），`uoa_unpolled` 對應等待補抓（`UOA 尚無快取`），皆不屬快取逾時。
    展開時沿用原本的表格與註腳，並**先以面板統一現價重新核對穿越**：呼叫 `uoa_telemetry.reconcile_breached_levels(uoa, spot)`，使 `level_breached` 反映當下 spot 而非首次偵測時的 `classified_spot`（兩者可能相差約 1%，例：分類現價 333.4、面板現價 332.5，PUT 330 仍未穿越）。分類階段的首次偵測現價錨點（第 5 點）不變，只有「是否已穿越」以面板 spot 重判。
    `⚖️ MIDPOINT` 類 UOA 的方向標籤沿用原邏輯：帶 `direction_note` 時顯示 `❔ 未定`，否則顯示 `⚖️ CROSS`。

13. **雷達逾期 UOA 背景自癒**：快速路徑當次一律回傳舊資料與其真實年齡，僅在背景重抓、寫回 `uoa_{SYM}` 供下次掃描使用。觸發條件：盤中，且 UOA 年齡 $>$ `UOA_MAX_AGE_SECONDS`（$1800$ 秒），或資料取自雷達快照而年齡不明。`is_confirmed_no_options()` 為 True 的標的與固定收益標的（BOXX／BIL／SHV）不重抓。限流約束：同一標的 `_UOA_OVERDUE_COOLDOWN_SECONDS`（300 秒，以嘗試時間起算、失敗也算）；獨立的 `Semaphore(1)`；在途（含排隊）最多 `_UOA_OVERDUE_MAX_IN_FLIGHT`（6 檔），超過者本次略過且不記冷卻；整段以 `mark_background_request()` 走限流閘門的背景通道，即使由互動指令觸發也不占互動額度。抓取失敗不寫入，保留舊快照。冷快取（kv 與快照皆無）的自癒不受上述冷卻與上限約束。

## 6. 核心程式碼檔案路徑關聯

- `nexus_core/database/uoa_history.py`：可回看的 UOA 歷史存取層（`save_uoa_observations()` 由 30 分鐘深度掃描 `IntradayScanPipeline._refresh_uoa_cache` 寫入／`get_recent_uoa()` 讀取函式目前沒有正式環境讀取端，表刻意保留／`purge_stale_uoa_history()` 由 03:00 ET 排程清理）
- `nexus_core/database/migrations/v077_add_uoa_history.py`：`uoa_history` 資料表與去重索引定義
- `nexus_core/market_time.py`：回看窗基準點 `get_trading_days_ago_utc()`（NYSE 行事曆，只計入已開盤的交易日）

- `nexus_core/market_analysis/uoa_telemetry.py`：`check_uoa_moneyness()`、`assess_direction_confidence()`、`classify_uoa_trade()`、`annotate_spread_structures()`、`annotate_straddle_structures()`
- `nexus_core/market_analysis/intraday_consistency.py`：`sanitize_option_trade_price()`
- `nexus_core/market_analysis/sentiment/uoa_detector.py`：
  - 候選列向量篩選：`_select_uoa_candidate_rows()`（第 85–107 行）
  - 核心處理與時段正規化：`_process_uoa_candidate_rows()`（第 109–282 行）
  - 權利金排序與對外入口：`detect_uoa()`（第 285–337 行）
  - 全鏈物理封頂版入口：`detect_uoa_with_physical_caps()`（第 339–458 行）
- `nexus_core/market_time.py`：`get_trading_day_elapsed_fraction()`（第 81–121 行）
- `nexus_core/market_analysis/uoa_telemetry.py`：`generate_uoa_ascii_table()`
- `nexus_core/cogs/embed_builders/portfolio_embeds.py`：Symbol Hub UOA 欄位呈現與三分類標籤
