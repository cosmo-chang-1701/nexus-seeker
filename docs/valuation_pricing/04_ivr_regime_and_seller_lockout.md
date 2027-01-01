# IVR 波動率位階、做市商負 Gamma 賣方禁售與期權策略匹配閘門 (IVR Regimes, Dealer Seller Circuit Breakers & Strategy Gates)

## 1. 核心哲學與適用市場環境

### 1.1 隱含波動率位階 (IV Rank & IV Percentile) 的定價哲學
在期權交易中，隱含波動率（Implied Volatility, IV）是唯一由市場交易價格倒推而得的供需參數。然而，絕對 IV 數值在不同標的之間無法橫向比較——例如公用事業股的 25% IV 可能已是十年歷史極值（極度昂貴），而高成長科技股或生技股的 40% IV 可能處於歷史谷底（極度廉價）。

因此，量化系統必須將絕對 IV 標準化為 **IV Rank (IVR)** 與 **IV Percentile (IVP)**。這兩個指標定義了當前權利金相對於過去一整年歷史軌跡的相對溢價水準，是決定**「站在買方（買入低估波動率）」**還是**「站在賣方（收割高估波動率）」**的最核心決策基準。

### 1.2 做市商負 Gamma 泥淖與賣方一票否決制 (Short Gamma Seller Lockout)
選擇權賣方（如現金擔保賣權 CSP、無掩護賣權 Naked Put 或賣出 Put 的信用價差 Bull Put Spread）的勝率優勢，建立在做市商處於正 Gamma（Long Gamma）的「均值回歸自穩定環境」中。在正 Gamma 環境中，做市商「逢低買入、逢高拋售」，有效壓制市場波動，為期權賣方提供穩定的時間價值衰減（Theta Decay）。

然而，一旦做市商轉入**負 Gamma（Short Gamma）泥淖**（全鏈 $\text{Net GEX} < 0$ 或現貨跌穿 $\text{Put Wall}$）：
1. 做市商轉變為「順向追殺者」——現貨下跌時做市商被迫砸盤對沖 Delta，下跌引發拋售，拋售進一步引發恐慌暴跌。
2. 在此環境下，期權賣方收取的微薄權利金根本無法彌補標的跳空穿針造成的非線性巨額損失（Gamma Risk 徹底失控）。
3. 因此，Nexus Seeker 確立**做市商負 Gamma 一票否決制**：無論當前 IVR 高達多少，只要陷入負 Gamma 泥淖，系統強制啟用 **`🔴禁賣Put`**，絕對禁止賣出 Put（CSP、裸賣 Put、Put 信用價差）。**對已持有的現股賣出 Covered Call 仍然允許**：它降低 Delta 暴露，是負 Gamma 環境下偏好的防禦動作。

### 1.3 低 IVR 賣方硬鎖與買方優勢空間
當標的處於低波動環境時（$\text{IVR} < 10\%$ 底層硬鎖 / $\text{IVR} < 15\%$ 前端警示），期權權利金極度廉價。賣方承擔著完整的尾部風險與方向性風險，但潛在收益極低，風險報酬比嚴重惡化。此時是買方的黃金窗口，系統硬鎖所有賣方策略，引導資金轉向：
- **現貨直接買入 (SPOT_BUY)**；
- **深度價內買權替代現股 (BTO ITM Call, $\Delta \ge 0.70$)**。

系統的建議僅限單腿（見 §5.5），不建議任何多腿結構。

---

## 2. 數學模型與量化推導

### 2.1 IV Rank 與 IV Percentile 數學定義
採集標的資產在最近 252 個 NYSE 交易日（1 年，排除週末與國定假日）的歷史隱含波動率觀測樣本序列，加上今日即時值（無即時值時的處理見下）：
$$\mathcal{V}_{252} = \{\sigma_1, \sigma_2, \dots, \sigma_{252}\}$$
樣本來源為 `historical_iv`，**只收盤中寫入的即時 IV**（`LIVE_IV`，期權鏈加權 IV）；盤後／週末不再以「今天」日期寫入前值搬運（`STORED_IV`）或已實現波動率代理（`HV_PROXY`）——前者製造重複樣本，後者因波動率風險溢酬恆正而使 $\sigma_{\min}$ 虛低、IVR 虛高。樣本不足 60 筆時 IVR／IVP 為未知（`None`）。即時 IV 如何由期權鏈算出、缺值如何處理，見 [§5.x 即時 IV 的缺值處理](#5x-即時-iv-的缺值處理)。

**今日值只認即時 IV**：現值來源為 `LIVE_IV` 時，今日樣本即 $\sigma_{\text{curr}}$；來源為 `STORED_IV`／`HV_PROXY`（含事件加載後的值）時，$\sigma_{\text{curr}}$ 仍用於計算 Rank／Percentile，但不進入母體，也不計入 `iv_history_count`。此時若今天是交易日且 `historical_iv` 已有今天的列（例如收盤後，該表只存 `LIVE_IV`），以該列作為今日樣本。現值可能落在母體區間之外，Rank／Percentile 一律夾在 $[0, 100]$；母體為空時兩者為未知。

**已存 IV 的年齡上限**：降級讀取已存 IV 時，資料日期早於「5 個 NYSE 交易日前」即視為無值（`STORED_IV_MAX_AGE_TRADING_DAYS = 5`，PRE_CALIBRATION），改走 `HV_PROXY`，無足夠日線則 `UNAVAILABLE`；值非有限或 $\le 0$ 同樣視為無值。來源為 `STORED_IV` 時，`IVMetrics.stored_iv_date` 記錄該值的資料日期（其他來源為 `None`，不新增畫面文字）。

$$\sigma_{\min} = \min(\mathcal{V}_{252}), \quad \sigma_{\max} = \max(\mathcal{V}_{252})$$

#### 1. IV Rank (IVR) 公式
IV Rank 衡量當前隱含波動率相對於歷史極值區間的極差相對位置：
$$\text{IV Rank} = \begin{cases} \left( \frac{\sigma_{\text{curr}} - \sigma_{\min}}{\sigma_{\max} - \sigma_{\min}} \right) \times 100\%, & \text{若 } \sigma_{\max} > \sigma_{\min} \\ \text{未知 (None)}, & \text{若 } \sigma_{\max} = \sigma_{\min} \end{cases}$$
值域嚴格約束在 $[0.0, 100.0]$。窗口內 IV 完全相同代表樣本退化（多為資料問題），IVR 與 IVP 皆無定義，標為未知而不是補 $50\%$ 冒充「中位」。

#### 2. IV Percentile (IVP) 公式
IV Percentile 衡量當前隱含波動率高於過去一年中多少比例的交易日（經驗分佈函數）：
$$\text{IV Percentile} = \left( \frac{1}{252} \sum_{t=1}^{252} \mathbf{1}_{\{\sigma_t < \sigma_{\text{curr}}\}} \right) \times 100\%$$
值域嚴格約束在 $[0.0, 100.0]$。

#### 3. 物理常識校驗約束 (Sanity Check)
若計算得出 $\text{IV Rank} > 70.0\%$，但當前絕對年化隱含波動率卻異常低於 1%（$\sigma_{\text{curr}} < 0.01$，放寬自 5% 以免誤殺 BIL、SHY 等超低波標的的正常定價），代表歷史觀測樣本存在嚴重畸形或資料源丟包，系統強制拋出異常阻斷：
$$\text{Conflict Alert} \iff (\text{IV Rank} > 70.0\%) \land (\sigma_{\text{curr}} < 0.01)$$

### 2.2 四階波動率位階劃分 (IV Tiers)
系統依據 IV Rank 將市場環境劃分為四種微觀波幅狀態：
$$\text{IV Status} = \begin{cases} \text{Low (低波動)}, & \text{若 } \text{IV Rank} < 30.0\% \\ \text{Normal (正常波動)}, & \text{若 } 30.0\% \le \text{IV Rank} \le 70.0\% \\ \text{High (高波動)}, & \text{若 } 70.0\% < \text{IV Rank} \le 90.0\% \\ \text{Extreme (極端恐慌 / 泡沫)}, & \text{若 } \text{IV Rank} > 90.0\% \end{cases}$$

### 2.3 期限結構倒掛檢驗模型 (Term Structure Backwardation)
計算近月合約與遠月合約的隱含波動率比率：
$$\text{Term Ratio} = \frac{\bar{\sigma}_{\text{Near}} (\text{DTE} \le 14)}{\bar{\sigma}_{\text{Far}} (\text{DTE} \in [15, 60])}$$

- **倒掛狀態 ($\text{Term Ratio} > 1.05$)**：
  近端波動率顯著高於遠端，表明市場在定價即將到來的重大突發事件（如財報開牌、FDA 審批、總經會議）。此時事件後將遭遇毀滅性的「隱含波動率暴跌（IV Crush）」，系統標記 **`⚠️總經事件防禦期`**，全面封鎖單腿買方與左側賣方。若財報落在 14 個日曆天內（雷達列的 `dte_er`，缺值時退回 `IVMetrics.has_earnings_event`），倒掛多半由財報驅動，雷達改標 **`⚠️財報事件期`**。
- **正價差狀態 ($\text{Term Ratio} < 0.95$)**：
  遠端波動率高於近端，為正常期權期限結構（Contango）。

### 2.4 做市商負 Gamma 泥淖量化定義
設 $\text{Net GEX}$ 為做市商在該標的上的全鏈淨 Gamma 曝險，$\text{Put Wall}$ 為最大正 Gamma 底牆。負 Gamma 泥淖判定布林值定義為：
$$\text{is\_neg\_gamma} \iff (\text{Net GEX} < 0) \lor (\text{Put Wall} > 0 \land P_{\text{spot}} < \text{Put Wall})$$

當 $\text{is\_neg\_gamma} == \text{True}$ 時，觸發風控覆寫：
$$\text{Strategy Routing} \leftarrow \text{"🔴禁賣Put"}$$

此標示僅禁止賣 Put（CSP／裸賣 Put／Put 信用價差）；對已持有現股賣出的 Covered Call 允許。

**雷達賣方標籤的完整順序（呈現層，第一個符合者勝出）**：① 倒掛（財報 $\le$ 14 天 → `⚠️財報事件期`，否則 `⚠️總經事件防禦期`）；② `is_neg_gamma` → `🔴禁賣Put`；③ IVR $< 15\%$ → `🔴CSP 禁售`；④ IVR 缺值 → `⚪IVR 資料不足`；⑤ 財報 $\le$ 14 天 → `⚠️財報事件期`；⑥ GEX 缺值（`gex_missing`、原始 `net_gex` 缺值，或無有效 PutWall）→ `⚪GEX 資料不足`；⑦ IVR $> 80\%$ → `⚠️高IV禁賣Put`（持股 Covered Call 不在禁止之列）；⑧ PutWall 淨 GEX $< 0$（助跌區）→ `⚠️牆助跌`；⑨ 其餘 → `🟢適宜賣方`。這些標籤只改呈現，不接任何閘門：賣 Put 在財報前是對跳空的押注，PutWall 在助跌區時並非承接。

**觸及 Call Wall 的雷達文句**：只有在賣 Put 禁令未成立時才寫「Sell Put 獲利落袋」；禁令成立（`is_neg_gamma`、GEX 缺值、IVR 未知或 $> 80\%$、財報 $\le$ 14 天）時只寫「獲利落袋」。

---

## 3. 決策邏輯與狀態機 / 流程圖

```mermaid
flowchart TD
    Start([啟動期權策略匹配與 IVR 審計]) --> TermCheck{"Term Ratio > 1.05?<br/>期限結構倒掛"}

    TermCheck -- 是 --> DefenseState["⚠️ 總經事件防禦期（財報 14 天內改標 ⚠️財報事件期）<br/>防 IV Crush 暴跌<br/>全面暫停常規開倉"]
    TermCheck -- 否 --> GammaCheck{"is_neg_gamma 是否成立?<br/>Net GEX < 0 或 現價 < PutWall"}

    GammaCheck -- 是 (做市商順向追殺) --> LockoutSeller["🔴 禁賣 Put<br/>做市商負 Gamma 泥淖<br/>禁止 CSP／裸賣 Put／Put 信用價差<br/>持股 Covered Call 允許"]
    GammaCheck -- 否 (做市商自穩定) --> IVRHardLock{"IV Rank < 10.0%?<br/>底層硬鎖閘門"}

    IVRHardLock -- 是 --> HardLockAllowed["🔴 絕對禁止賣方<br/>僅允許: SPOT_BUY / BTO ITM Call (Delta>=0.70)"]
    IVRHardLock -- 否 --> IVRCSPGate{"IV Rank < 15.0%?<br/>前端雷達閘門"}

    IVRCSPGate -- 是 --> LockCSP["🔴 CSP 禁售<br/>權利金價值過低，不符風險報酬比"]
    IVRCSPGate -- 否 --> EarnWallCheck{"財報 14 天內?<br/>PutWall 淨 GEX < 0?<br/>（任何 IVR >= 15% 皆適用）"}
    EarnWallCheck -- 財報 --> EarnLabel["⚠️ 財報事件期"]
    EarnWallCheck -- 牆助跌且 GEX 完整、IVR <= 80% --> WallLabel["⚠️ 牆助跌"]
    EarnWallCheck -- 皆否 --> GexKnownCheck{"GEX 資料完整?"}
    GexKnownCheck -- 否 --> GexUnknownLabel["⚪ GEX 資料不足"]
    GexKnownCheck -- 是 --> IVRRangeCheck{IV Rank 區間劃分}

    IVRRangeCheck -->|15% <= IVR <= 80%| NormalSeller["🟢 適宜賣方<br/>推薦: CSP / Covered Call"]
    IVRRangeCheck -->|80% < IVR <= 90%| BubbleDefense["⚠️ 高IV禁賣Put<br/>高 IV 泡沫防禦<br/>嚴禁單腿買方 / 持股僅限 Covered Call，未持股觀望"]
    IVRRangeCheck -->|IVR > 90%| ExtremePanic["⚠️ 高IV禁賣Put<br/>🟥 極端恐慌階梯<br/>啟動 VIX 重砲/All-in 戰情階梯審計"]
```

---

## 4. 關鍵具名常數與物理約束

| 常數名稱 / 門檻 | 數值 / 設定 | 物理意義與代碼約束 | 核心程式碼檔案路徑 |
|---|---|---|---|
| `_IVR_SELLING_LOCKOUT` | `10.0` ($10.0\%$) | 底層硬鎖門檻，低於此值絕對禁止所有賣方策略 | `nexus_core/market_analysis/ivr_strategy_gate.py` |
| `_LOW_IVR_THRESHOLD` | `15.0` ($15.0\%$) | 前端雷達標註 `🔴CSP 禁售` 的安全閾值 | `nexus_core/market_analysis/option_guidance.py` |
| `_ITM_CALL_MIN_DELTA` | `0.70` | IVR 硬鎖狀態下允許替代現貨的買方 ITM Call 最低 Delta | `nexus_core/market_analysis/ivr_strategy_gate.py` |
| `term_structure_ratio_limit` | `1.05` | 期限結構倒掛判定線，超過即觸發總經事件防禦 | `nexus_core/cogs/embed_builders/market_embeds.py` |
| `iv_rank_low_bound` | `30.0\%` | 低波動 (Low Tier) 上界 | `nexus_core/market_analysis/sentiment/iv_metrics.py` |
| `iv_rank_normal_bound` | `70.0\%` | 正常波動 (Normal Tier) 上界 | `nexus_core/market_analysis/sentiment/iv_metrics.py` |
| `iv_rank_high_bound` | `90.0\%` | 高波動 (High Tier) 上界 | `nexus_core/market_analysis/sentiment/iv_metrics.py` |
| `bubble_iv_defense_cap` | `80.0\%` | 進入波動率泡沫防禦、禁止單腿買方的上限門檻 | `nexus_core/cogs/embed_builders/market_embeds.py` |
| `STORED_IV_MAX_AGE_TRADING_DAYS` | `5`（NYSE 交易日，PRE_CALIBRATION） | 降級讀取已存 IV 的年齡上限，超過即視為無值（例外見 §5.x 已存 IV 超齡與非即時值的母體規則） | `nexus_core/market_analysis/sentiment/history_storage.py` |

---

## 5. 邊界條件、風控熔斷與例外處理

### 5.1 IVR 未知不誤殺 (Missing Data Guard)
盤前時段、歷史樣本不足 60 筆或窗口退化時，`iv_rank` 為 `None`（未知）。顯示端一律標示「--」或「IVR 資料不足」，不得當成 $0\%$ 低 IVR 顯示。`None` 一路原樣傳到 `is_selling_locked_by_ivr()`（`MarketCondition.ivr`、`_determine_strategy_signal(ivr=...)`、`anti_washout` 的 metrics 皆為 `Optional[float]`），**不得折成 `0.0`**——$\text{IVR} = 0\%$ 是真實值（現值 IV 正是窗口最低），權利金最廉價，正是最該鎖死賣方的情境：
```python
if ivr is None or ivr < 0.0:
    # 未知或異常值不由此閘門處理
    return False
return ivr < _IVR_SELLING_LOCKOUT
```
確保資料缺失時由降級系統平滑處理，不產生偽鎖死；真實的 $0\%$ 則正常鎖死。

**母體重建期**：`v088` 遷移整批清空 `historical_iv`（舊母體混入無法辨識的 `HV_PROXY` 與搬運列，逐列清理無法保證乾淨），由盤中即時 IV 從頭累積。清空後約 60 個交易日內所有標的 IVR 為未知，IVR 相關閘門（賣方鎖定、Covered Call 解鎖、`target_ivr`）期間一律走上述未知路徑。

### 5.2 負 Gamma 踩踏區優先覆寫一切 IVR (Gamma Overrides IVR)
在市場崩盤期間，隱含波動率往往暴增至 90% 以上（極高 IVR）。傳統教科書常盲目建議此時「大舉賣出 Put 收取天價權利金」。然而，如果做市商全鏈處於負 Gamma 泥淖，現貨隨時可能引發無量跌停或流動性斷裂。因此在 `market_embeds.py:1140` 中：
```python
if is_iv_backwardation:
    iv_strategy_str = "⚠️財報事件期" if earnings_soon else "⚠️總經事件防禦期"
elif is_neg_gamma:
    iv_strategy_str = "🔴禁賣Put"
elif iv_rank_val is not None and iv_rank_val < 15.0:
    iv_strategy_str = "🔴CSP 禁售"
elif iv_rank_val is None:
    iv_strategy_str = "⚪IVR 資料不足"
elif earnings_soon:
    iv_strategy_str = "⚠️財報事件期"
elif gex_unknown:
    iv_strategy_str = "⚪GEX 資料不足"
elif iv_rank_val > 80.0:
    iv_strategy_str = "⚠️高IV禁賣Put"
elif pw_class == "助跌":
    iv_strategy_str = "⚠️牆助跌"
else:
    iv_strategy_str = "🟢適宜賣方"
```
負 Gamma 狀態的排位優先於 `iv_rank`，徹底杜絕在火山口賣 Put 的毀滅性行為；標籤只點名被禁的 Put 賣方動作，持股 Covered Call 不在禁止之列。

---

### 5.x IVR 累積期揭露與 IV/HV20（2026-10-07）

migration v088（v1.14.1）清空 `historical_iv` 後，IVR 需累積 `min_history_records`（60）個交易日。`IVMetrics` 新增 `iv_history_count`／`iv_history_required`，/x 在 IVR 缺失時顯示「樣本累積中 N/60 日，10/01 母體重建」（v088 為一次性清空，並非每季重置）。`historical_iv` 只在盤中算出 LIVE_IV 時寫入，非持倉／自選標的僅在有人查詢的日子累積；若 10/01 起的交易日數減已累積筆數 ≥ 3，則補註「，非每日取樣」，提示樣本落後於日曆日數（不改 IVR 計算與閘門）。另提供 `hv_20`（20 日已實現波動率）與 IV/HV20 比值作過渡期參考，**僅供呈現，嚴禁混入 IVR 母體，也不接任何閘門**。臨近總經事件的狀態文字只有 `event_loading_applied` 為真才寫「1.4x 事件加載」，LIVE_IV 寫「即時 IV 已含事件定價」。1.4x 事件加載只套用於 `STORED_IV`／`HV_PROXY` 且非跨式反推（`iv_scale_corrected` 為假）的值；跨式反推 IV（`straddle_implied_iv`）已內含事件定價，永不加載，由 `_should_apply_event_loading` 統一判定。

**IV 標示 tenor 與代理值揭露（僅 /x，不改 `current_iv`／`historical_iv` 定義）**（本段的值行標籤與「套用事件加載時不算 IV/HV20」為 2026-12 前呈現；現行 IV 行格式見 §5.4）：`IVMetrics` 新增 `current_iv_expiry`／`current_iv_dte`（LIVE_IV 取樣的最近到期）與 `term_near_expiry`／`term_far_expiry`（期限結構比值所用到期日，皆有預設值，舊快取可還原）。LIVE_IV 標為「最近到期 MM-DD (DTE n) ±20% OI 加權」，`current_iv_dte` ≤ 2 附「近到期取樣，可能失真」（近到期 OI 加權 IV 不只可能偏高，也可能遠低於實際，例：GOOGL 8.6% vs 7 日跨式 32.4%）；`current_iv_dte` ≤ 2，或 `current_iv` 與 `straddle_implied_iv` 較大者 ≥ 較小者 2 倍（`_IV_STRADDLE_DIVERGENCE_RATIO = 2.0`，PRE_CALIBRATION／僅呈現）時，值行標「與跨式背離」（DTE > 2 的情形），IVR 累積期參考行改列「跨式 IV/HV20」（以 `straddle_implied_iv` 計算，不用 `current_iv`）。`current_iv`、IVR 與 4 倍尺度修正（`_IV_STRADDLE_SCALE_MISMATCH`）不變；期限結構標示「近 MM-DD／遠 MM-DD 比」。（2026-12 起已改，見 §5.4）HV_PROXY／STORED_IV 套用 1.4x 時舊版值行寫「原值 ×1.4 事件加載 = 結果」；**HV 代理或套用事件加載時不算 IV/HV20**（值由 HV 推得或被 ×1.4 加載，比值失去意義），改列「跨式 IV/HV20」供參考；STORED_IV 無加載時照常顯示。尺度修正（`iv_scale_corrected`）後 `current_iv_expiry`／`dte` 與跨式同源，值行標「跨式反推 MM-DD (DTE n)」。盤中 HV_PROXY 標「30D 歷史實現波動率代理」，不稱 OI 加權 IV。「極端高波」只認市場隱含 IV：DTE ≥ 5（`_EXTREME_VOL_MIN_DTE`）的跨式 IV，或 DTE ≥ 5 的 LIVE_IV；HV 代理與快取值不構成理由，IVR 未知時文末註明「IVR 累積中，無歷史分位」。

### 5.x 已存 IV 超齡與非即時值的母體規則
- **上限**：已存 IV 超過 5 個交易日即不可用（見 §2.1），雷達的降級讀取同受此限。
- **超齡後備**：依序為 `HV_PROXY`（近一月日線至少 20 筆）、`UNAVAILABLE`。
- **不限齡的兩個例外**：(1) `historical_iv` 寫入自癒，超齡若改走 HV 會把已實現波動率寫進 IV 母體；(2) Covered Call 的 Delta 估算，HV 偏低會讓 $\Delta < 0.15$ 門檻放寬。
- **母體**：非 `LIVE_IV` 的現值不計入母體與樣本數；收盤後計入 DB 今日列（僅交易日）。近 20 日均值 `iv_hist_mean_20d` 永遠不含今天。

### 5.x 即時 IV 的缺值處理

期權鏈加權 IV 取最近到期日、現價 $\pm 20\%$ 內合約，權重為 $(\text{OI} + \text{Vol} + 1) / (d\% + 1)$。OI／成交量缺值（`None`、NaN、inf）或為負時以 0 計；IV 或履約價缺值、非有限或未過門檻（IV $> 0.01$、履約價 $> 0$）的合約剔除。第一檔到期日無期權鏈或無有效合約時改試下一檔（最多兩檔）；只有算出有限正值才標記 `LIVE_IV` 與 `current_iv_expiry`／`current_iv_dte`。兩檔皆不可用時走降級來源，並記一筆含標的與原因（`無到期日`／`無期權鏈`／`無有效合約`）的 WARNING；已確認無期權標的的「無到期日」僅記 DEBUG。

### 5.3 廉價選擇權（波動率優勢）偵測器的 IV 來源與 fail-closed（2026-10-21）

`nexus_core/market_analysis/volatility_inspector.py` 的 `inspect_symbol` 一律使用正典 `SentimentEngine.fetch_and_calculate_iv_metrics()`（`IVMetrics`），不再讀 Yahoo `info["impliedVolatility"]`，也不再以最近到期 ATM 期權鏈 fallback，更不再用 HV20 區間自算「IV Rank」（IV Rank 母體嚴禁混入已實現波動率）。

**推播範圍**：手動查詢（`/iv_scan`、`/iv_rank`、`/market` 面板的「高波動掃描」按鈕）仍使用此偵測器（`VolatilityInspector.run_scan`）；15 分鐘自動巡邏（`cogs/trading/scan.py`）之自選高 IV 事件風險自動推播與低 IV 廉價期權推播均已移除（`defense_gamma_fragility` 僅保留給持倉負 Gamma 斷層與高 IV 崩跌風險通知）。

- **IVR 未知／非 LIVE_IV 即 fail-closed**：`iv_rank is None`、`current_iv` 為 `None` 或 $\le 0$、或 `iv_source != "LIVE_IV"` 時直接回傳 `None`，且在 EMA／GEX／到期日等昂貴呼叫之前返回；母體重建期（見 5.1）偵測器保持沉默而不是猜測。
- **機會定義**：$\text{IVR} < 25\%$、$\text{IV} < \text{HV}_{20}$（`hv_20`）且具備動能；`iv_rank` 與 `iv_p` 皆為正典 IV Rank，另回報 `iv_source`、`iv_history_count`。
- **IV Crush 警示**：僅在 $\text{IVR} > 80\%$ 且財報「尚未公布且 24 小時內」（`is_imminent and not is_released`）時成立；已公布（`tte_hours` 為負）不警示。策略文字順序：高風險事件（防禦）優先，其次財報 7 天內觀望，其餘為單邊 Call。
- **Theta**：以 30DTE、ATM（履約價等於現價）Call 的 Black-Scholes Theta（`calculate_greeks`，$q=0$）乘以 100 為每口每日損耗，取正值幅度；基準 $S=K=100$、$T=30/365$、$\sigma=0.30$ 約為 \$6.27。DTE 以美東日期計算。

### 5.4 /x 不再顯示 ×1.4 事件乘數，改示還原後的原始 IV（2026-12，僅呈現）

**引擎行為不變**：`iv_metrics._should_apply_event_loading()` 在 `STORED_IV`／`HV_PROXY` 且有事件、且未做尺度修正（`iv_scale_corrected`）時仍對 `current_iv` 套用 ×1.4；放大後的值照舊流入 IV Rank、IVR 閘門、推播與 telemetry。跨式反推 IV（`straddle_implied_iv`）已含事件定價，絕不再加載（不變式不動）。

**/x 呈現層**：`event_loading_applied` 為真時，「市場 IV」一律顯示 $\text{current\_iv} / 1.4$ 的還原值，括號內以「不額外加載事件乘數」說明；面板**不得出現「×1.4」字樣**。例：快照 `current_iv = 1.02738`（`event_loading_applied = true`）顯示 $73.4\%$，與市場實際報價一致。有跨式與 HV20 時括號列「跨式 IV/HV20 = r.rrx」（沒有跨式只有 HV20 則以顯示用 IV（事件加載時為 ÷1.4 還原值）列「IV/HV20」——事件加載且無跨式時照常印出；只有 `HV_PROXY` 且無跨式時不印比值）。7 日 1σ 區間在沒有跨式時 EM 與 IV 成正比，同樣 ÷1.4 還原（見 [`02_expected_move_and_max_pain.md`](02_expected_move_and_max_pain.md) §5.7）。

**Kelly 不再受 ×1.4 間接影響**：/x 的 Kelly 改為純 β 計算（`optimize_position_risk(iv_ratio_adjust=False)`），不再以放大後的 `stock_iv` 計算 IV÷VIX 比，因此 ×1.4 不會再間接壓低 /x 建議口數；terminal/analysis 仍沿用 IV 比，**逐位元不變**（見 [`../risk_portfolio/02_vix_battle_ladder_and_kelly.md`](../risk_portfolio/02_vix_battle_ladder_and_kelly.md) §5.8）。若要全域移除 ×1.4（含 IVR 與推播），屬引擎變更，需另案評估。

### 5.5 建議結構僅限單腿

使用者面向的策略建議只能是**現股、單腿期權或觀望**。原本的價差、領口（Collar）建議改為單腿替代或直接移除；替代方案的風險不得高於原結構（不建議裸賣買權），沒有安全的單腿替代時寫「觀望」。

| 路徑 | 建議內容 |
| :--- | :--- |
| `/x` 一鍵對沖（`symbol_view.py`） | 固定建議 Protective Put（買入保護性賣權）；IVR 僅呈現，不因 IVR 或 Gamma 環境改建議賣方結構；保護性對沖豁免 IV 抓取失敗停開：照常建議，另附 `⚠️ IV 資料缺失，權利金可能偏貴` |
| `derive_watchlist_option_guidance()` | IVR < 15%：單腿 Long Call；IVR／IVP > 80%：已持股 Covered Call、未持股觀望 |
| `build_watchlist_option_plan()` | 未持股且 IVR／IVP > 80%（含 IVR > 90%）：0 口 `WAIT` 計畫、無合約腿，與文字指引的「觀望」一致 |
| 雷達背離閘門（`intraday_pipeline/evaluation.py`） | 結構性情緒背離：僅限持股者小倉位 Covered Call 或保護性 Put，未持股者觀望；IV 壓抑背離：觀望、暫不收租 |
| Skew 評語（`skew_commentary.py`） | 保護性 Put 或觀望；收租僅限持股者的 Covered Call，未持股者觀望 |
| 左側鐵律條件六 | IVR ≤ 50：輕度 ITM／ATM Call；IVR > 50 或未知：期權觀望（不以賣出 Put 替代） |
| 做空鐵律條件六 | IVR ≤ 50：Long Put；IVR > 50 或未知：期權觀望（嚴禁裸賣 Call） |
| 波動率偵測（`volatility_inspector.py`） | 低 IV 但財報 7 天內：觀望 |
| 批次雷達建議（`market_embeds.py`） | 跌破 PutWall 且 IVR ≥ 80%（無護航網）：暫泊 VOO 或僅以持股 Covered Call 防禦 |
| 事件風險文案（`intraday_pipeline/events.py`、`event_monitor.py`） | 單腿保護性 Put 或觀望 |
| `WatchlistRiskController.process_metrics()`（`risk_engine/nro.py`） | 現價 ≤ Phase 1 時：$65\% < \text{IVR} \le 80\%$ 才建議 CSP；IVR > 80% 改為觀望（未持股觀望，已持股僅考慮 Covered Call），警示仍為黃燈（倒掛時照舊升為紅燈觀望） |
| 雷達賣 Put 禁令（`intraday_pipeline/evaluation.py`，位於背離閘門之前） | 已給出 CSP 但 Net GEX < 0、現價 < PutWall、GEX 缺值或評估例外、或財報 14 日內：CSP 句子換成「禁賣 Put，觀望」加原因、清除對沖指引、路由改觀望；不覆蓋護城河清算與系統性流動性危機路由，不降低紅燈。GEX 缺值看原始回應（`net_gex` 非有限數值，或 `put_wall` 缺值／不大於 0）；BOXX／BIL 不抓 GEX，一律視為缺值 |
| `compute_realtime_insights()` | 低 IVR 僅單腿 Long Call／Long Put；多頭籌碼共振僅分批逢低吸納；偏離 Max Pain 且高 Skew 時，IVR 已知且 ≤ 80%、Net GEX 已知且 ≥ 0、且非財報 14 日內才建議 CSP，否則觀望、持股者僅考慮 Covered Call |
| 批次雷達呼叫 `compute_realtime_insights()`（`market_embeds.py`） | GEX 缺值（`gex_missing`、原始 `net_gex` 缺值，或無有效 PutWall）時 `net_gex` 傳 `None`，不得傳 0.0；財報窗（`dte_er` 0–14 天，缺值退回 `has_earnings_event`）以 `earnings_lockout` 傳入 |
| `ExecutionRouter` 超買強勢路由 | 僅限已持股者考慮價外 Covered Call，未持股者觀望 |
| 輿情共振指引（`sentiment_feeds.py`） | 做多僅考慮平值單腿 Call，否則觀望；左側反彈指引只建議現貨分批，不建議賣出 Put。`/x` 判定 IV 抓取失敗時：開倉期權子句（單腿 Call）改為 `⏸ 停開新單腿期權（IV 抓取失敗）`，現貨建議保留；保護性賣權／保護性頭寸豁免，加註 `IV 資料缺失，權利金可能偏貴` |
| 分析師 LLM 報告（`llm_service.py`） | 系統提示強制單腿規則；「價差」用語僅能描述觀察到的市場流量或既有持倉 |
| `get_ivr_lockout_allowed_strategies()` | `SPOT_BUY`、`BTO_CALL_ITM` |

期權掃描通知不再附「策略升級」價差建議欄位。

### 5.6 `/scan` 與 `/x` 的賣 Put 禁令（單一純函式）

`market_analysis/sell_put_guard.py` 的 `evaluate_sell_put_block()` 回傳禁賣原因清單（空清單＝放行），任一成立即不建議賣 Put、不提供合約與口數：

| 原因 | 條件 |
| :--- | :--- |
| `負Gamma` | Net GEX < 0，或現價低於 Gamma Flip／PutWall |
| `GEX未知` | GEX 讀取失敗或略過、`net_gex` 缺值或非有限數值（布林值不算數值）、無有效正值 PutWall、現價不明，或回應帶 `_is_stale_cache`（降級舊快照）。僅帶 `_rth_locked`（最近 RTH 快照）不算。缺值不得當 0.0 |
| `IVR未知` | IVR 為 `None`、非有限值、負值或仍在累積 |
| `IVR>80` | IVR > 80（80 本身放行） |
| `財報14日內` | 財報落在 14 個日曆天內（含），沿用雷達與 `/x` 既有的財報快取與 `has_earnings_event` 語意 |

- **`/scan`**：僅作用於 `STO_PUT` 結果。以 `/x` 同一組服務即時讀取 IVR 與 GEX，任何例外視為未知；IV 來源為 `UNAVAILABLE`、`HV_PROXY` 或盤中 `STORED_IV` 時 IVR 視為未知（同 `_x_track_gate._iv_failed`；盤外 `STORED_IV` 放行）。禁賣時卡片標題改為「⛔ 禁賣 Put，觀望（原因）」，不顯示到期日／履約價、部位與凱利、財報 MMM、預期波動兩平點、掛單建議、風控降規口數與 AI「交易批准」；建議口數 0、SPY 對沖 0，只揭露「現有部位曝險」（不寫成交後預期）；SPY 現價缺值或帳戶資料讀取失敗時曝險顯示未知（不得呈現綠燈 0.0%）並保留對應警示。其他策略不變。
- **`/x`**：「賣 Put (16Δ)」列改為「⛔ 禁賣 Put（原因）」且不帶口數，優先於全局判定與 IV 抓取失敗文案；「時框建議」同時不再建議賣方策略。放行時維持原呈現。

不在此規則內：UOA 對他人成交的價差辨識（[`../microstructure/04_uoa_notional_and_paced_ratio.md`](../microstructure/04_uoa_notional_and_paced_ratio.md)）與風控引擎對既有多腿持倉的計算。

## 6. 核心程式碼檔案路徑關聯

- **IV Rank / Percentile 計算與期限結構分析**:
  - `nexus_core/market_analysis/sentiment/iv_metrics.py`: `fetch_and_calculate_iv_metrics()`, `_calculate_iv_term_structure()`
- **IVR 策略硬鎖閘門模組**:
  - `nexus_core/market_analysis/ivr_strategy_gate.py`: `is_selling_locked_by_ivr()`, `get_ivr_lockout_allowed_strategies()`
- **`/scan`、`/x` 賣 Put 禁令**:
  - `nexus_core/market_analysis/sell_put_guard.py`: `evaluate_sell_put_block()`
- **期權操作指引與策略匹配**:
  - `nexus_core/market_analysis/option_guidance.py`: `derive_watchlist_option_guidance()` (lines 33–121)
- **雷達終端視覺化與負 Gamma 賣方禁售渲染**:
  - `nexus_core/cogs/embed_builders/market_embeds.py`: lines 703–705 (is_neg_gamma 定義), lines 1140–1150 (IV 策略匹配)
- **風控優化器 NRO 整合**:
  - `nexus_core/risk_engine/nro.py`: `WatchlistRiskController.process_metrics()`（CSP 僅限 $65\% < \text{IVR} \le 80\%$；IVR > 80% 觀望；期限結構倒掛時降級為觀望）
  - `nexus_core/market_analysis/intraday_pipeline/evaluation.py`: `evaluate_watchlist_symbol()` 賣 Put 禁令（負 Gamma／跌破 PutWall／GEX 未知／財報 14 日內）
