# TDP 估值三擊與 DDP 雙重折價定價模型 (Triple Discount Pricing & Davis Double Play)

## 1. 核心哲學與適用市場環境

### 1.1 戴維斯雙擊 (Davis Double Play) 基本面哲學
戴維斯雙擊（Davis Double Play, DDP）是由著名投資人謝爾比·戴維斯（Shelby Davis）提出的經典長線價值增長模型。其核心投資哲學在於：**企業每股盈餘（EPS）的實質增長，將驅動市場對該企業進行價值重估，進而賦予更高的本益比（P/E Multiple Expansion），最終推動股價實現幾何級數的乘數非線性暴漲**。

反之，若在市場狂熱給予極高本益比時盲目追價，即使企業未來 EPS 維持增長，一旦成長率放緩遭遇本益比壓縮（Multiple Contraction），亦將面臨慘烈的「戴維斯雙殺」。因此，DDP 檢驗引擎嚴格要求標的必須處於「成長加速但估值極度壓抑」的低位拐點。

### 1.2 TDP (Triple Discount Pricing) 籌碼與技術三重折價共振
在現代美股微觀結構中，僅憑基本面數據無法保證短期買入時機的安全邊際。做市商流動性獵殺以及期權造市商的 Gamma 泥淖，經常使具備基本面優勢的個股在發動前經歷漫長的沉澱甚至深幅洗盤。

Nexus Seeker 的 **TDP (Triple Discount Pricing) 估值三擊模型**，將基本面安全邊際延伸至做市商微觀結構與期權籌碼面。當個股現價同時折價於**技術面均線（EMA 21 / MA 20）**、**期權最大痛點（Max Pain）** 與 **公開市場成交量密集核心（Volume-POC）** 時，形成三重折價共振。此時下行空間被多重結構性籌碼底部封死，構成極高勝率的左側均值回歸與右側反轉支撐。

### 1.3 TDPQ 波動率擠壓共振升級
當標的同時通過 DDP 基本面過濾與 TDP 三重折價確認，且其微觀波動率結構正處於 PSQ (Pro Squeeze Momentum) 擠壓狀態（布林通道被完全包裹於肯特納通道內，能量極度蓄積）時，系統將其標記升級為 **`⚡ TDPQ 突破共振 (Triple Discount + Squeeze)`**。這代表「基本面爆發力 + 超跌結構支撐 + 波動率即將方向性釋放」的三位一體最強進攻型態。

### 1.4 適用市場環境與產業邊界
- **最佳適用場景**：大盤處於牛市回檔期、市場震盪整理（Low Volatility / Consolidation）、或優質成長股受短期情緒衝擊導致估值非理性挫跌之時。
- **嚴格排除產業**：強週期性產業（能源 Energy、基礎材料 Basic Materials）。週期性產業在景氣頂峰時往往呈現 EPS 虛高、歷史本益比極低的假象，若機械式套用 DDP 容易陷入毀滅性的「週期頂峰價值陷阱」。

---

## 2. 數學模型與量化推導

### 2.1 戴維斯雙擊分解定理
股票價格 $P$ 可以嚴格分解為每股盈餘 $\text{EPS}$ 與本益比倍數 $\frac{P}{E}$ 之乘積：
$$P = \text{EPS} \times \left(\frac{P}{E}\right)$$

對時間 $t$ 進行全微分與對數微分展開，可得資產回報率的非線性驅動結構：
$$\frac{dP}{P} = \frac{d\text{EPS}}{\text{EPS}} + \frac{d(P/E)}{P/E} + \left(\frac{d\text{EPS}}{\text{EPS}} \times \frac{d(P/E)}{P/E}\right)$$

其中第三項即為 **戴維斯雙擊交互乘數效應**（Cross-Product Leveraged Expansion）。當基本面與估值倍數同步擴張時，整體回報顯著超越單純利潤增長的線性幅度。

### 2.2 DDP v2.0 硬門檻、評分與分級

硬門檻在 `ddp_inspector.py`，評分、分級與技術面為 `ddp_rules.py` 的純函式。比率一律以小數運算；缺值為 `None`，不以其他值替代。

#### 1. 硬門檻（依序判定，便宜的先做）

| 順序 | 條件 | 不通過原因 |
|---|---|---|
| 1 | Yahoo `sector` 不屬於能源、基礎材料 | 不適用（景氣循環產業） |
| 2 | 季報至少 5 季，EPS 與營收欄位為有限值 | 資料不足（無季報／無 EPS 資料／季報未滿 5 季，新上市／季報缺值） |
| 3 | 去年同期 $\text{EPS}_{t-4} > 0$ 且 $g_{\text{EPS}} \ge 15\%$ | 不適用（去年同期 EPS ≤ 0）／未達門檻（EPS 年增） |
| 4 | 去年同期營收 > 0 且營收加速 | 不適用（去年同期營收 ≤ 0）／未達門檻（營收未加速） |
| 5 | 當前 TTM P/E 有效（$0 < \text{PE} \le 500$） | 不適用（P/E 無效） |
| 6 | TTM P/E 歷史至少 8 季 | 資料不足（歷史本益比不足 3 年） |
| 7 | $0 < \text{PE}_{\text{forward}} < \text{PE}_{\text{TTM}}$ | 資料不足（無 Forward P/E）／未達門檻（Forward P/E） |
| 8 | P/E 分位 $\le 25$ | 未達門檻（估值未壓縮） |
| 9 | 與損益表最新一季同期的營業現金流 $\text{OCF} > 0$ | 資料不足（最新一季現金流尚未公布／無現金流資料）／未達門檻（營業現金流非正） |

第 7 與第 9 條為兩條獨立的必要條件，不可互相替代。`info` 的數值一律經有限值轉換（Yahoo 可能回傳字串 `Infinity`），非有限值視為缺值。現金流量表只在前 8 條全部通過後才抓取；OCF 必須取自與損益表最新一季相同的欄位，不以較早季度代替。

EPS 與營收年增：
$$g_{\text{EPS}} = \frac{\text{EPS}_t - \text{EPS}_{t-4}}{\text{EPS}_{t-4}}, \quad g_{\text{rev}, t} = \frac{\text{Rev}_t - \text{Rev}_{t-4}}{\text{Rev}_{t-4}}, \quad g_{\text{rev}, t-1} = \frac{\text{Rev}_{t-1} - \text{Rev}_{t-5}}{\text{Rev}_{t-5}}$$
營收加速要求 $g_{\text{rev}, t} > g_{\text{rev}, t-1}$；第 6 欄營收不存在、缺值或非正時改採 5 季備案 $g_{\text{rev}, t} > 10\%$。EPS 依序取稀釋 EPS、基本 EPS、淨利，實際口徑記於 `eps_yoy_basis`。

#### 2. P/E 分位（估值口徑 TTM）
以 Finnhub 近 12 季的季度 TTM 本益比序列 $\mathcal{E}_{\text{12Q}}$（只保留有限且大於 0 的值）為基準；當前值同源取 `peTTM`，缺值才用 Yahoo `trailingPE`。分位 `pe_percentile_rank`（0–100）為 `np.percentile` 線性法的反函數，故
$$\text{rank} \le 25 \iff \text{PE}_{\text{TTM}} \le \operatorname{Percentile}_{25}(\mathcal{E}_{\text{12Q}})$$
`pe_mean_3y` 存放序列中位數（抗離群值），`pe_25th` 存放 25 分位值。沒有歷史 NTM P/E，不做 NTM 分位。

#### 3. 前瞻成長、PEG 與口徑落差
$$g_{\text{fwd}} = \frac{\text{forwardEps}}{\text{trailingEps}} - 1 \quad (\text{兩者皆} > 0), \qquad \text{PEG} = \frac{\text{PE}_{\text{forward}}}{100 \cdot g_{\text{fwd}}} \quad (g_{\text{fwd}} > 0)$$
歷史 EPS YoY 與前瞻 EPS 成長率是兩個不同欄位。$\text{PE}_{\text{TTM}} / \text{PE}_{\text{forward}} > 2.2$ 時判定口徑落差（疑似 GAAP/Non-GAAP），前瞻成長與 PEG 兩項給 0 分並加警語。
$$\text{Rule of 40} = g_{\text{rev}, t} + \frac{\sum_{4Q} \text{FCF}}{\sum_{4Q} \text{Rev}}$$

#### 4. 信心評分（0–100，四捨五入至 0.1）

| 維度 | 滿分 | 計分 |
|---|---|---|
| 估值 | 25 | 分位 0→25 線性給 15→10；PEG ≤ 1.0 給 10，1.0→1.8 線性遞減至 0。$\text{PE}_{\text{forward}} > 45$ 時整項 0 |
| 前瞻 | 25 | $g_{\text{fwd}}$ 15%→50% 線性給 0→15（超過封頂）；30 日 EPS 上修分數 $\max(0, \text{score})/10$，最多 10。無上修資料時成長滿分改為 25 |
| 品質 | 15 | 營收加速 5；毛利率或營業利益率 YoY 擴張（第 0 季對第 4 季）5；近四季 $\text{FCF} > 0$ 且 $\text{OCF}/\text{淨利} \ge 0.8$（淨利須 > 0）5 |
| 趨勢 | 20 | 收盤 > 20MA 5；收盤 > 50MA 5；RVOL ≥ 1.2 5；20 日報酬 > SPY 5 |
| 結構 | 15 | 最近兩個連續財季 EPS 與營收皆 Beat 給 15、否則 0；資料不齊時前四項 ×100/85 |

懲罰在正規化之後扣除，最後限制在 0–100：

| 懲罰 | 分數 | 條件 |
|---|---|---|
| 高絕對估值 | −20 | $\text{PE}_{\text{forward}} > 45$；軟體業且 Rule of 40 ≥ 40% 用軟體股警語，其餘用高估值警語 |
| 週期見頂 | −25 | 強週期標的且 $\text{PE}_{\text{forward}} < 10$ 且 EPS YoY > 150% |
| 量能萎縮 | −10 | RVOL < 0.70 |
| 跌破均線 | −15 | 收盤 < 50MA 或 200MA（只扣一次） |

強週期清單（Yahoo 分類，非 GICS）：能源、基礎材料、半導體設備、電腦硬體、航運，加 ticker 備援表（MU、WDC、STX、SNDK、DELL 等）；不含整個 `Semiconductors` 產業。

#### 5. 日線技術面與分級
只使用日期不晚於最近完成交易日（`get_last_completed_trading_date()`）的日 K，盤中未完成 K 一律排除。
$$\text{RVOL} = \frac{\text{Volume}_{t}}{\frac{1}{20}\sum_{k=1}^{20} \text{Volume}_{t-k}}$$
RVOL 標籤：< 0.70 量縮觀望、< 1.20 量能平穩、< 2.00 溫和放量、其餘資金異常湧入。

**週期見頂一律觀察**：強週期標的且 $\text{PE}_{\text{forward}} < 10$ 且 EPS YoY > 150%（`is_cycle_peak()`，與 −25 懲罰同一條件）時，無論評分多少都是 `WATCHLIST`，不會升為 `ACTIONABLE`。

其餘標的的 `ACTIONABLE` 須全部成立，否則為 `WATCHLIST`：
- （收盤 > 20MA 且 20MA 高於 5 個交易日前）或 收盤 > 50MA。
- RVOL ≥ 1.2，或 5 日量價齊揚（5 日報酬 > 0 且 5 日均量 > 20 日均量）。
- 20 日報酬 > SPY 20 日報酬（無 SPY 資料時略過並註記）。
- 信心評分 ≥ 75。

日線缺失或過期時仍回傳報表，`technicals_ok = False`、等級 `WATCHLIST`。

#### 6. 欄位來源與降級

| 欄位 | 來源 | 缺值或限制時的降級 |
|---|---|---|
| 季 EPS、營收、毛利、營益、淨利 | Yahoo `quarterly_income_stmt` | 利潤率缺值該項不給分 |
| OCF、FCF | Yahoo `quarterly_cashflow`（硬門檻用與損益表同期的最新一季；品質與 Rule of 40 用損益表最近四季的同一組合計） | 近四季任一缺值，現金流品質與 Rule of 40 為缺值 |
| Forward P/E、forwardEps、trailingEps、產業 | Yahoo `info` | 無 Forward P/E 不通過；無 EPS 預估則無前瞻成長與 PEG |
| TTM P/E 歷史 | Finnhub `get_pe_ttm_profile` | 不足 8 季不通過 |
| 歷史 NTM P/E | 無 | 一律用 TTM 分位（`pe_basis = "TTM"`） |
| 30 日 EPS 上修 | `revision_score_log.score_30d` | 缺值、逾 7 個日曆日或讀取失敗時，前瞻成長滿分改 25 |
| 90 日 EPS 上修、上調財測 | 無 | 不計分 |
| 連續兩季雙 Beat | `earnings_surprise`（`PROCESSED`） | 最新一季（任何狀態）尚未 `PROCESSED`、非連續兩季或四個 surprise 值不齊時，前四項 ×100/85 |
| P/B | 現值 `info.priceToBook`；歷史為 Finnhub `series.quarterly.pb`（與 P/E 同一次回應的快取，不另打 API） | 歷史不足 8 季不顯示位階；僅供顯示、不計分 |
| EV/Sales | `info.enterpriseToRevenue` 現值 | 無歷史位階；僅供顯示 |
| 20/50/200MA、RVOL、SPY 相對強弱 | `get_history_df(period="1y")` | 根數不足的均線為缺值，相關加分與扣分略過 |

缺值欄位以中文列於 `degraded_fields`。

#### 7. 進場狀態鎖與推播卡片

**狀態鎖**（`services/ddp_lock_service.py`，唯讀、永不拋例外）只讀風控狀態，不以持倉 BOXX 比例推論：

| 來源 | 鎖定欄位 | 讀取失敗 |
|---|---|---|
| `mdd_guard_service.is_red_lockout_active`（MDD 紅燈清倉靜默期） | `account_blocked` | 視為封鎖並標 `unknown` |
| `escape_valve_service.get_escape_valve_entry_block`（極端防禦逃生閥） | `account_blocked` | 視為封鎖並標 `unknown` |
| `macro_state_service.get_shared_macro_state().regime`（每輪掃描只查一次） | 體制 C 為 `regime_c` | 體制 `UNKNOWN` 或例外標 `unknown` |

任一欄位成立即為鎖定。

**卡片標題**（分級只讀 `report["tier"]`，缺值視為 `WATCHLIST`）：

| 條件 | 標題 |
|---|---|
| `ACTIONABLE` 且狀態鎖未鎖定 | `🚀 警報：Nexus 戴維斯雙擊啟動 (DDP) \| {SYMBOL}` |
| `ACTIONABLE` 且鎖定，或未傳入狀態鎖 | `🔒 [系統封鎖中・僅供紀錄] 戴維斯雙擊啟動 (DDP) \| {SYMBOL}` |
| `WATCHLIST` | `👀 觀察：Nexus 戴維斯雙擊觀察池 (DDP) \| {SYMBOL}` |

🔒 卡列出封鎖原因（讀取失敗或體制未知另註「風控狀態未知」）。指標表分列估值口徑、當前 P/E、3 年中位數、分位 `P{rank}`、P/E Bar（`pe_bar_position`，與分位門檻同源）、PEG、歷史 EPS YoY、前瞻 EPS 成長率與信心評分（保留一位小數）；週期股另列 P/B 與 EV/Sales；缺值顯示「資料不足」。有警語、扣分或降級欄位時附「⚠️ 風險提示」。下游指引：

- 觀察級：`後續路由：交估值框架做 Reverse DCF 錯殺檢驗（對應第 0 段 A），禁直接追價。`
- 啟動級：`後續路由：下單前須通過微觀硬鎖（DTE >= 5 牆體／遠期 Max Pain／財報鎖）。`；🔒 卡先寫「封鎖期間不得進場」。

**自動掃描分流**（`cogs/trading/scan.py`）：`technicals_ok = False` 的報表不記錄、不推播。觀察級只送帳戶未封鎖（`account_blocked = False`）者，無人可收時不消耗名額。啟動級先處理鎖定者（占 `ACTIONABLE_LOCKED` 名額、送 🔒 卡），再處理未鎖定者（占 `ACTIONABLE` 名額、送 🚀 卡），因此解除封鎖後訊號仍成立時可補送啟動卡。若同一財季已有其他使用者收到啟動卡，當時被鎖定者解除後不會再補送。名額以標的計、不分使用者：同一財季啟動卡已送出後，不再送封鎖卡。

### 2.3 TDP 三重折價共振量化定義
設 $P_{\text{spot}}$ 為標的最新市場成交價。TDP 折價體系評估三大核心籌碼水位：
1. **技術均線支撐**：$P_{\text{spot}} < \text{EMA}_{21}$（或日線 $\text{MA}_{20}$）
2. **期權做市商痛點**：$P_{\text{spot}} < \text{Max Pain}$
3. **公開訂單簿成交量密集核心**：$P_{\text{spot}} < \text{Volume-POC}$

TDP 啟用布林值判定如下：
$$\text{is\_tdp} = (P_{\text{spot}} < \text{EMA}_{21}) \land (P_{\text{spot}} < \text{Max Pain}) \land (P_{\text{spot}} < \text{Volume-POC})$$

當關鍵指標全數缺失時，系統啟用防護阻斷，強制 `is_tdp = False`。

---

## 3. 決策邏輯與狀態機 / 流程圖

```mermaid
flowchart TD
    Start([啟動 DDP/TDP 估值審計]) --> SectorCheck{產業是否為能源或基礎材料?}
    SectorCheck -- 是 --> RejectSector[拒絕: 週期性產業排除]
    SectorCheck -- 否 --> FetchData[抓取 info 與季度損益表]

    FetchData --> EPSCheck{"季報完整且<br/>EPS YoY >= 15% 且基期 > 0?"}
    EPSCheck -- 否 --> FailDDP[不通過: 記錄原因]
    EPSCheck -- 是 --> RevCheck{營收成長是否加速?}

    RevCheck -- 否 --> FailDDP
    RevCheck -- 是 --> HistCheck{"TTM P/E 有效且<br/>歷史 >= 8 季?"}

    HistCheck -- 否 --> FailDDP
    HistCheck -- 是 --> FwdCheck{"0 < Forward P/E < TTM P/E?"}

    FwdCheck -- 否或缺值 --> FailDDP
    FwdCheck -- 是 --> PECheck{"P/E 分位 <= 25?"}

    PECheck -- 否 --> FailDDP
    PECheck -- 是 --> OCFCheck{"最新一季 OCF > 0?"}

    OCFCheck -- 否或缺值 --> FailDDP
    OCFCheck -- 抓取失敗 --> Transient[資料暫不可用: 不寫入記憶]
    OCFCheck -- 是 --> CalcScore["抓日線與 SPY，計算評分 0-100"]
    CalcScore --> PeakCheck{是否週期見頂?}
    PeakCheck -- 是 --> Watchlist
    PeakCheck -- 否 --> TierCheck{"趨勢、量能、相對強弱成立<br/>且評分 >= 75?"}
    TierCheck -- 是 --> Actionable[is_ddp = True，ACTIONABLE]
    TierCheck -- 否或日線缺失 --> Watchlist[is_ddp = True，WATCHLIST]

    Actionable --> TDPCheck{"現價 < EMA21 且<br/>現價 < MaxPain 且<br/>現價 < VPOC?"}
    Watchlist --> TDPCheck
    TDPCheck -- 否 --> NormalDDP[輸出: DDP 基本面低估標的]
    TDPCheck -- 是 --> MarkTDP[標記 [🔵 TDP 三擊] 籌碼三重折價]

    MarkTDP --> SQZCheck{PSQ is_squeezing 是否為 True?}
    SQZCheck -- 否 --> OutputTDP[輸出: TDP 估值三擊共振信號]
    SQZCheck -- 是 --> OutputTDPQ["升級: ⚡ TDPQ 突破共振<br/>基本面+籌碼折價+波動率壓縮"]
```

---

## 4. 關鍵具名常數與物理約束

| 常數名稱 / 變數 | 數值 / 門檻 | 物理意義與代碼約束 | 核心程式碼檔案路徑 |
|---|---|---|---|
| `_EPS_GROWTH_MIN` | $\ge 15.0\%$ | 季度 EPS 年增硬門檻，基期 $\le 0$ 時拒絕 | `nexus_core/market_analysis/ddp_inspector.py` |
| `_REV_GROWTH_FALLBACK_MIN` | $> 10.0\%$ | 第 6 欄營收不可用時的營收年增備用底線 | `nexus_core/market_analysis/ddp_inspector.py` |
| `_PE_UPPER_CAP` | $500.0$ | TTM P/E 超過 500 倍視為無效 | `nexus_core/market_analysis/ddp_inspector.py` |
| `_PE_HISTORY_QUARTERS` / `_PE_HISTORY_MIN_QUARTERS` | $12$ / $8$ | P/E（與 P/B）歷史取樣季數與下限 | `nexus_core/market_analysis/ddp_inspector.py` |
| `_REVISION_MAX_AGE_DAYS` | $7$ | EPS 上修紀錄的有效日曆日數 | `nexus_core/market_analysis/ddp_inspector.py` |
| `PE_RANK_GATE` | $\le 25$ | P/E 分位硬門檻 | `nexus_core/market_analysis/ddp_rules.py` |
| `BASIS_MISMATCH_RATIO` | $2.2$ | TTM／Forward P/E 口徑落差倍數 | `nexus_core/market_analysis/ddp_rules.py` |
| `HIGH_FWD_PE` / `PENALTY_HIGH_FWD_PE` | $45$ / $20$ | 高絕對估值門檻與扣分 | `nexus_core/market_analysis/ddp_rules.py` |
| `CYCLE_PEAK_FWD_PE` / `CYCLE_PEAK_EPS_YOY` / `PENALTY_CYCLE_PEAK` | $10$ / $150\%$ / $25$ | 週期見頂條件與扣分 | `nexus_core/market_analysis/ddp_rules.py` |
| `RVOL_QUIET` / `RVOL_STABLE` / `RVOL_SURGE` | $0.70$ / $1.20$ / $2.00$ | RVOL 標籤邊界；低於 0.70 扣 10，1.20 以上加分 | `nexus_core/market_analysis/ddp_rules.py` |
| `PENALTY_BELOW_MA` | $15$ | 跌破 50MA 或 200MA 扣分 | `nexus_core/market_analysis/ddp_rules.py` |
| `RULE_OF_40_MIN` | $40\%$ | 軟體股警語分流門檻 | `nexus_core/market_analysis/ddp_rules.py` |
| `OCF_TO_NET_INCOME_MIN` | $0.8$ | 現金流品質比值下限 | `nexus_core/market_analysis/ddp_rules.py` |
| `ACTIONABLE_MIN_SCORE` | $75$ | ACTIONABLE 評分下限 | `nexus_core/market_analysis/ddp_rules.py` |
| `require_tdp_signal` | `True` / `False` | 終端雷達掃描時是否強制要求三重折價同時成立 | `nexus_core/market_analysis/intraday_pipeline/skew_commentary.py` |
| `_EXCLUDED_SECTORS` | `["Energy", "Basic Materials"]` | 嚴格排除之強週期性產業分類 | `nexus_core/market_analysis/ddp_inspector.py` |

---

## 5. 邊界條件、風控熔斷與例外處理

### 5.1 除以零與負基期防護 (Zero Division Protection)
在計算 EPS 同比增長率時，若去年同期盈餘 $\text{EPS}_{t-4} \le 0$，傳統除法會產生扭曲的超大值或錯誤的正負號。`DDPInspector.inspect_symbol()` 在除法前直接阻斷：
```python
if prev_y_eps_val <= 0:
    self._fail(symbol, "不適用（去年同期 EPS ≤ 0）")
    return None
```
此舉阻斷由虧轉盈但盈利基底尚不穩固的高投機標的。去年同期營收 $\le 0$ 同樣阻斷。

### 5.2 缺值、暫時性失敗與推播去重
Finnhub 季度 TTM P/E 有效季數不足 8 季（約不足 3 年）時判「資料不足（歷史本益比不足 3 年）」，不以股價分位數推算或捏造 P/E。EPS（當季、去年同期）與營收（當季、前一季、去年同期）任一欄位為 NaN 或非有限值，判「資料不足（季報缺值）」。

**暫時性失敗**：Finnhub 本益比歷史失敗、Yahoo 限流或排隊逾時、現金流量表抓取的任何例外或回傳空表（yfinance 會吞掉錯誤），原因一律以「資料暫不可用」開頭，不寫入當日記憶，下一輪重試。

**掃描記憶**：排程路徑的記憶鍵為「美東日期＋最近完成交易日」，收盤後技術面換日即重新評估。日線缺失或過期、或缺 SPY 資料的降級結果不寫入記憶。

**推播去重**：DDP 以使用者為單位去重，`ddp_sent(user_id, symbol, fiscal_period, tier)`（v124）保證每位使用者每標的每財季每等級最多收到一次，`fiscal_period` 為最新已公布季報日期。等級高低為 `WATCHLIST < ACTIONABLE_LOCKED < ACTIONABLE`；使用者在同一財季已收到同級或更高級時不再發送，因此收過觀察卡的使用者仍會收到可行動卡，反向則不送。**卡片實際入列才記為已送**（頻道關閉、非 leader 或入列失敗不消耗；入列逾時結果不明，視為已送）；送達紀錄讀取失敗時不發送。較晚加入自選或先前被帳戶鎖擋下的使用者，訊號仍成立時照常收到。v124 部署時，既有 `ddp_signals` 紀錄視為已送給當時自選含該標的的使用者，避免重送舊訊號。`ddp_signals(symbol, fiscal_period, tier)`（v121 唯一索引）僅保存訊號歷史，不作為推播閘門。`/ddp_scan` 與管理員強制掃描只回覆呼叫者，依呼叫者帳戶的狀態鎖降標（§2.2 第 7 節），不寫入 `ddp_signals` 與 `ddp_sent`、不消耗任何人的推播名額。

**DDP 是 15 分鐘巡邏（`MarketScanCog`）唯一仍會推播的基本面訊號**（另一類是高 IV 事件風險警告）：廉價期權、NRO 期權掃描執行決策與 Re-hedge 推播已移除。自動掃描先篩出實際可接收者——開啟 `alpha_market_signals`、帳戶資料讀取成功、且符合個人警報模式（`option_alert_mode`：關閉／全部／僅持倉）——再依等級與狀態鎖分流（§2.2 第 7 節）。某等級有可接收者時以 `record_signal()` 寫入訊號歷史，再逐一查 `ddp_sent`，只送給尚未收到同級或更高級者，並依 `ddp_alert_{uid}_{SYMBOL}_{level}_{YYYYMMDD}_{fiscal_period}` 每日去重推送。

---

### 5.3 TDP 缺失指標防誤判 (Incomplete Metrics Guard)
在盤中即時雷達掃描中，若因期權鏈流動性不足或行情源中斷導致 `ma20`、`max_pain` 與 `volume_poc` 均為 `None`，若機械式比對 `current_price < metric` 會導致條件被繞過而誤判為折價成立。`skew_commentary.py:336` 設立安全閥：
```python
if ma20 is None and max_pain is None and volume_poc is None:
    is_tdp = False
```
強制確保在關鍵微觀籌碼指標缺失時，不輸出虛假進場信號。

---

### 5.x DDP 未通過原因碼（2026-10-07）

`DDPInspector.inspect_symbol()` 回傳型別不變；未通過時原因記入 `last_fail_reason[symbol]`：不適用（景氣循環產業、去年同期 EPS 或營收 ≤ 0、P/E 無效）、資料不足（無季報、季報未滿 5 季之新上市、季報缺值、歷史本益比不足、無 Forward P/E、最新一季現金流尚未公布、無現金流資料、計算失敗）、未達門檻（EPS 年增、營收未加速、Forward P/E、估值未壓縮、營業現金流非正）、資料暫不可用（見 §5.2）。/x 顯示「不符合（原因）」。

## 6. 核心程式碼檔案路徑關聯

- **DDP 基本面檢驗引擎**:
  - `nexus_core/market_analysis/ddp_inspector.py`: `DDPInspector.inspect_symbol()`, `DDPInspector.run_scan()`, `DDPInspector.record_signal()`
  - `nexus_core/market_analysis/ddp_rules.py`: `score_ddp()`, `classify_tier()`, `evaluate_technicals()`, `pe_percentile_rank()`
  - `nexus_core/database/migrations/v121_ddp_signal_tier.py`: `ddp_signals.tier` 與唯一索引
  - `nexus_core/database/migrations/v124_add_ddp_sent.py`、`nexus_core/database/ddp_sent.py`: 逐使用者送達紀錄
- **DDP 狀態鎖、卡片與分級推播**:
  - `nexus_core/services/ddp_lock_service.py`: `get_ddp_entry_lock()`, `get_account_entry_lock()`
  - `nexus_core/cogs/embed_builders/report_embeds.py`: `create_ddp_embed()`
  - `nexus_core/cogs/trading/scan.py`: `MarketScanCog._push_auto_ddp()`
- **TDP 籌碼折價與雷達過濾器**:
  - `nexus_core/market_analysis/intraday_pipeline/skew_commentary.py`: `build_watchlist_skew_rule_commentary()` (lines 319–344)
- **個股深度分析面板整合與 TDPQ 狀態機**:
  - `nexus_core/cogs/unified_terminal/symbol_deep_dive.py`: lines 423–447
- **終端 Embed 渲染與標籤展現**:
  - `nexus_core/cogs/embed_builders/portfolio_embeds.py`: lines 1479–1483
  - `nexus_core/cogs/embed_builders/market_embeds.py`: lines 1280–1310
- **數據傳輸綱要**:
  - `nexus_core/models/schemas.py`: lines 231–232
