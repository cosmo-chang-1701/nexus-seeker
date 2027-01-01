# Skew 偏斜與 Volume PCR 瀑布流背離及三重結構性風險合流閘門 (Skew/PCR Divergence & Triple Structural Risk Confluence)

## 1. 核心哲學與適用市場環境

### 1.1 期權 Skew 偏斜與尾部風險定價哲學
期權偏斜度（Volatility Skew）是造市商與機構對沖基金對市場下行黑天鵝風險定價的最敏感晴雨表。在 Black-Scholes-Merton 模型的理想幾何布朗運動假設下，相同標的與到期日的不同履約價隱含波動率（IV）應當相等（水平直線）。然而在真實美股市場中，由於市場參與者對暴跌的恐慌遠高於對暴漲的渴求，虛值賣權（OTM Put）的隱含波動率長期顯著高於虛值買權（OTM Call），形成所謂的「波動率微笑」或「偏斜（Skew）」。

當市場面臨潛在的流動性危機、宏觀事件衝擊或做市商預見內部籌碼破裂時，機構投資人會不計代價搶購 25-Delta 甚至 10-Delta 的深度價外 Put 避險，導致 Skew 分位數（Skew Percentile）急劇飆升至歷史極端（例如 $\ge 98\%$）。

### 1.2 Volume PCR 破位順向殺盤 (Waterfall Divergence)
成交量買賣權比率（Volume Put-Call Ratio, Volume PCR）反映了盤中即時流動性訂單流的極性傾斜。
當標的現貨價格跌破**做市商正 Gamma 底牆（Put Wall）**，且盤中 **$\text{Volume PCR} \ge 1.2$** 時，觸發系統最高危險等級的「破位順向殺盤」。

其微觀物理傳導機制如下：
1. **底牆崩塌**：現貨跌破 Put Wall，意味著市場失去了做市商最大的多頭正 Gamma 緩衝墊，瞬間跌入負 Gamma 踩踏泥淖。
2. **對沖反噬**：大量湧入的看跌期權（$\text{PCR} \ge 1.2$）迫使做市商持有巨額做空 Delta（$-\Delta$）。為了維持 Delta 中性，做市商必須在現貨與期貨市場進行「順向砸盤對沖」（跌越深越要拋售）。
3. **流動性真空暴跌**：做市商的主動砸盤與多頭追繳保證金爆倉合流，引發垂直下墜的瀑布流。此時若盲目進行基本面「價值抄底」或左側「技術接刀」，將遭遇不可逆的毀滅性本金虧損。

### 1.3 三重結構性風險合流 (Triple Structural Risk Confluence)
單一指標往往存在噪音，例如：
- Skew 極高有時僅是特定機構的事件前短暫過度對沖；
- Max Pain 向下引力有時會被強大現貨動能暫時突破；
- 缺乏機構大單有時僅是例行交投清淡。

然而，當 **「極端避險背離（$\text{Skew} \ge 98.0\%$）」**、**「痛點向下重力引力（$\text{mp\_gravity\_strong\_down}$）」** 與 **「機構買盤徹底真空（完全無 $\text{DTE} \ge 7$ 之多頭大單）」** 同時共振合流時，代表：
1. 造市商預判極端尾部下行；
2. 結算日重力中心死死拖拽價格向下；
3. 具有一週以上持倉視野的真正機構主力完全不願在現價進場承接。

這構成了美股微觀結構中的「完美風暴」。系統在此刻啟動一票否決制，強制宣告 `🚨 三重結構性風險合流：避險背離+痛點引力+機構真空，嚴禁抄底`。

---

## 2. 數學模型與量化推導

### 2.1 Skew 偏斜度與歷史百分位推導
定義標的合約 25-Delta Put 與 25-Delta Call 的隱含波動率之差為該期限的即時偏斜值：
$$\text{Skew} = \sigma_{\text{IV}}(25\Delta \text{ Put}) - \sigma_{\text{IV}}(25\Delta \text{ Call})$$

母體為日級規範樣本集 $\mathcal{S}_{N} = \{\text{Skew}_{d_1}, \dots, \text{Skew}_{d_N}\}$，$N \le 252$：每個 NYSE 交易日 $d$ 恰好一筆，取值為當日盤中 $[\text{open}_d, \text{close}_d]$ 的**最後一筆**觀測（半日市以 13:00 ET 為界），只收評估日之前的交易日（無前視偏差）。當前偏斜度的百分位採 midrank：
$$\text{Skew Percentile} = \frac{\#\{\text{Skew}_d < x\} + 0.5 \cdot \#\{\text{Skew}_d = x\}}{N} \times 100\%, \quad x = \text{Skew}_{\text{curr}}$$

另計算 robust Z 作為參考值（目前不作為閘門條件）：
$$Z_{\text{robust}} = \frac{x - \operatorname{median}(\mathcal{S}_N)}{\operatorname{IQR}(\mathcal{S}_N) / 1.349}, \quad \text{若 } \operatorname{IQR} < \text{ROBUST\_Z\_MIN\_IQR} \text{ 則 } Z_{\text{robust}} = \text{None}$$

- $\text{Skew Percentile} > 85.0\%$：市場進入高戒備避險區間；
- $\text{Skew Percentile} \ge 98.0\%$：市場進入全域極端尾部對沖狀態。

> **/x 顯示慣例**：標籤為「Skew (P−C)」，即上式 $\sigma_{\text{IV}}(25\Delta\text{ Put}) - \sigma_{\text{IV}}(25\Delta\text{ Call})$；值為負代表 Call 較貴，尾端加註「Call溢價」，不代表避險需求高。百分位判讀仍以 midrank 為準。

### 2.2 Volume PCR 與破位順向殺盤定理
設 $V_{\text{Put}}(K_i)$ 與 $V_{\text{Call}}(K_j)$ 分別為全鏈所有賣權與買權的盤中即時累積成交量：
$$\text{Volume PCR} = \frac{\sum_{i} V_{\text{Put}}(K_i)}{\sum_{j} V_{\text{Call}}(K_j)}$$

設 $\text{Put Wall}$ 為做市商累積最大正 GEX 之底牆履約價。當滿足以下聯立物理條件時，宣告觸發破位順向殺盤：
$$\text{Waterfall Condition} \iff \begin{cases} \text{Put Wall} > 0 \\ P_{\text{spot}} < \text{Put Wall} \\ \text{Volume PCR} \ge 1.20 \end{cases}$$

**處置邏輯**：
$$\text{Action Override} = \text{STOP\_ALL\_BUY}$$
全面凍結系統內所有多頭進場建議（包含現貨買入 SPOT_BUY、價內看漲買權 BTO_CALL 以及賣出賣權 CSP），直到價格有效重返 Put Wall 之上。

### 2.3 結構性情緒背離判定 (Structural Sentiment Divergence)
當做市商的尾部定價與散戶的即時成交量極性出現劇烈衝突時，代表市場內部籌碼發生嚴重撕裂：
$$\text{Structural Divergence} \iff \begin{cases} (\text{Skew Percentile} > 85.0 \land 0.0 < \text{Volume PCR} < 0.40) & \text{[散戶盲目追多，機構瘋狂買 Put 避險]} \\ \lor \\ (\text{Skew Percentile} < 15.0 \land \text{Volume PCR} > 1.50) & \text{[散戶恐慌踩踏，做市商 Put 溢價極低]} \end{cases}$$

輸出風控警告：
`[⚠️ 警告：結構性情緒背離] Skew 分位極端且 PCR 指向相反極端，市場內部籌碼嚴重分歧，指標失真度極高；建議暫停單方向開倉。`

**`/x` 呈現層（僅文案，觸發條件不動）**：
- **（2026-12 版面修訂）** `/x` 的情緒子模組已收斂為「🛡️ 執行與風控」欄位的單行 `情緒結構: Skew x.xx% (分位%)｜OI PCR x.xx (偏多／防禦／中性)[｜Vol PCR x.xx]｜事件警示: …`：OI PCR $< 0.90$（`OI_PCR_BULL_MAX`）為偏多、$> 1.20$（`OI_PCR_DEFENSE_MIN`）為防禦、其餘中性（皆 PRE_CALIBRATION／僅呈現）；`Vol PCR` 段只在盤中且 Volume PCR $> 0$ 時出現；事件警示為 3 天內關鍵事件，沒有時印「無」；`is_structural_divergence` 為真時行尾加 `｜⚠️ 結構背離`，未觸發但 Skew 分位缺失、或 Volume PCR 缺失／$\le 0$ 時改加 `｜背離未判定（缺 Skew 分位）`／`（缺 Vol PCR）`／`（缺 Skew 分位、Vol PCR）`；Skew 值缺失印 `Skew --%`，OI PCR 缺失印 `OI PCR --`，Skew 分位缺失且 Skew 值存在時，樣本數 1–19 印 `(樣本 n/20)`（`_MIN_PERCENTILE_SAMPLES`）、$\ge 20$ 仍無分位（跨日樣本不足）印 `(樣本累積中)`，樣本數缺失或為 0（含 Skew 值缺失）印 `(--%)`；OI PCR 只有快取時印 `0.82 (偏多，快取 2h)`，小時數 $=\max(1, \text{round}(\text{age}/3600))$，年齡缺失、非有限或為負時只印「快取」。**不再輸出情緒「建議」行、推薦評級、Polymarket 意圖映射與「🥇 #1 優先追蹤候選」標章**（Polymarket 仍可在「媒體情緒」分頁查看）。下列各項 overlay 的判定條件不動，僅文案落點隨版面收斂；優先追蹤標章改由 §5.6 的全局閘門輸出。
- **下列分支文案、財報鎖定建議覆寫、「資料不足」、「量價／預測市場背離」與「未達背離門檻」等「情緒背離偵測」文字，2026-12 起 `/x` 皆已不再輸出**（`/x` 只剩上一點的 `⚠️ 結構背離`／`背離未判定`）。以下保留作為 2026-12 前的呈現紀錄；判定條件與門檻若有其他呼叫端使用（如雷達／SDDM 的財報鎖定），仍照舊適用。
- （2026-12 前的 `/x`）結構性背離 overlay 依實際命中的分支描述：(a) Skew 避險分位極端（Put 貴）而 Volume PCR 極低（Call 量主導）；(b) Skew Call 溢價分位極端而 Volume PCR 極高（Put 量主導）；(c) 現價上漲但 Skew 避險分位 $>90$；(d) 現價大跌但 IV Rank 極低（留意快取異常）。(c)(d) 不檢查 PCR，文案亦不提 PCR；所用 PCR 一律為 Volume PCR。
- （2026-12 前的 `/x`）財報鎖定窗口（IV 事件旗標、日曆快取 14 日內，或事件日曆有 $0 \le$ 距財報 $\le 14$ 日的財報）內，「情緒背離偵測」建議覆寫：High Divergence 改為「嚴禁追價買權與賣方收租，僅限現貨防守減碼」（**強結構高 Skew 豁免**：若標的同時處於 `LONG_GAMMA`（$\text{NetGEX} > 0$）、日線 `SQZ` 動能擴張且出現動態 `CallWall` 向上重錨定，現貨不因單純 High Skew 恐慌減碼，改依技術結構續抱或搭配保護性對沖，並於大盤轉正時晉升為**第一順位**追蹤標的（`/x` 自 2026-12 起不再輸出「#1」固定名次，改由 §5.6 閘門全過時顯示 `🥇 優先追蹤（{依據}）`；/market 與推播維持原標章）；惟仍嚴禁追價買權與財報前賣方收租），散戶恐慌＋權利金便宜的 CSP 建議改為「財報鎖定窗口：勿賣出賣權，待財報後再評估 CSP」。窗口外文案不變。
- 雷達／SDDM 路徑同樣接財報鎖定（`events.is_earnings_lockout()`：`0 < earnings_tte_hours ≤ 336`，即 14 日，已公布者 tte ≤ 0 自然排除）：`evaluation.py` 的結構背離與 IV 壓抑背離閘門在窗口內不再寫「僅允許小倉位收租」，改為嚴禁賣方收租；`skew_commentary.py` 的「IV 火山爆發 ── 收租主動路由」改為「財報鎖定／禁收租」，「偏多／賣方收租」徽章改為「偏多（財報前禁收租）」。僅文案，分支條件與 `risk_mode`（event-lock 72h／earnings-guard 168h）不變。

**缺值不得呈現為「同步」**（下述灰色字串為 2026-12 前文案，現為 `背離未判定（缺 …）`）：Skew 分位或 Volume PCR 任一缺失時上式無從判定，`/x` 的「情緒背離偵測」改印灰色「資料不足（Skew 分位／PCR 缺失）」。舊版預設字串為「同步」，等於把「沒資料」說成「沒背離」。

**參考級：量價／預測市場背離**（2026-12 起 `/x` 不再輸出；僅 `/x` 呈現，不設 `is_structural_divergence`、不觸發結構背離 overlay）：在上述判定皆未命中時，若最近一根已收盤 15m 為實體陽線、有效量比 $\ge 1.5$（優先採同時段量比，見 [`../platform/06_price_volume_alert_system.md`](../platform/06_price_volume_alert_system.md)），且 Polymarket 加權看多機率 $\le$ `POLYMARKET_BEARISH_PCT`（$45\%$），輸出「量價／預測市場背離（參考）：量價偏多 vs Polymarket 偏空」；實體陰線且 $\ge$ `POLYMARKET_BULLISH_PCT`（$55\%$）為鏡像。文案必附「Polymarket 多為目標價合約，機率≠方向偏好」——目標價型問句的 Yes 機率低只代表目標難達成，不等於巨鯨看空，因此只作參考。$45/55$ 與 `calculate_polymarket_weighted_odds()` 的分級共用 `skew_taxonomy.py` 常數。

**高分位而未達背離門檻的呈現規則**（2026-12 起 `/x` 不再輸出；僅 `/x`，不設 `is_structural_divergence`）：判定皆未命中、Skew 分位 $>$ `SKEW_HIGH_DEFENSE_PERCENTILE`（$90$）且 Volume PCR $\ge$ `_PCR_DIVERGENCE_LOW`（$0.40$；$< 0.40$ 已由 High Divergence 命中，此條件同時排除盤前 PCR $0.0$），且 IV 非盤前狀態（與 Target Lock 的盤前 PCR 顯示「--」一致）時，「情緒背離偵測」改印黃色「未達背離門檻（Skew x% 高避險／PCR y）」，不再印「同步」；PCR $<$ `_PCR_BULLISH_NEUTRAL`（$0.90$，與 DDP 區塊「中性偏多」共用）時另附「Call 量能偏多但下檔避險升溫，勿以 PCR 單獨判多」。此規則只補 $\Delta P \le 0$ 的盲區（$\Delta P > 0$ 已由 Warning 命中）。**門檻不動**：§5.5 的校準證據不支持調降。

### 2.4 微觀結構背離閘道 (Micro-Divergence Gate)
在動能交易體系中，PSQ (Pro Squeeze) 動能柱向上翻綠（$\text{SQZ Momentum} > 0$）通常被視為多頭突破信號。但若此時做市商避險情緒高漲（$\text{Skew Percentile} > 85.0\%$），該突破往往是做市商掩護出貨或假突破流動性獵殺：
$$\text{Micro Divergence} \iff (\text{SQZ Momentum} > 0) \land (\text{Skew Percentile} > 85.0) \land \neg \text{StrongStructureExempt}$$
其中 $\text{StrongStructureExempt} \iff (\text{LONG\_GAMMA} \land \text{ExpandingDailySQZ} \land \text{DynamicCallWallUpwardReanchoring})$。
常態輸出結果：
$$\text{Status Label} = \text{🚫 偽突破 (嚴禁單腿看多)}$$
- **強結構高 Skew 豁免與第一順位追蹤**：當標的同時處於 **`LONG_GAMMA`**（個股 $\text{NetGEX} > 0$）、**日線 `SQZ` 動能擴張**（expanding daily `SQZ`）與**動態 `CallWall` 向上重錨定**（Upward Re-anchoring）時，High Skew 屬於機構對多頭漲勢的保護性對沖而非單純出貨，**不得**僅因高 Skew 恐慌賣出或一概標記為偽突破；且一旦**大盤轉正**，該標的立即晉升為**第一順位**追蹤標的。上述結構／動能否決條件（任一成立即取消豁免並回傳 `False`）包含：
  - 現價低於 Gamma Flip（$\text{Spot} > 0$、$\text{GammaFlip} > 0$ 且 $\text{Spot} < \text{GammaFlip}$）；
  - 週線或 3 日線動能轉負（`w_momentum < 0` 或 `d3_momentum < 0`）；
  - 15 分線動能轉負或減速（`m15_momentum < 0` 或 `m15_color == "DarkBlue"`）；
  - 上方存在負 Gamma 泥淖（`has_overhead_neg_swamp=True`）或逼近負 Gamma 助跌 PutWall（`near_neg_put_wall=True`）。

### 2.5 三重結構性風險合流複合邏輯 (Triple Structural Risk Confluence)
定義三個正交的布林微觀結構命題：
1. **命題一：極端避險背離 ($C_{\text{skew}}$)**
   $$C_{\text{skew}} \iff \text{Skew Percentile} \ge 98.0$$
2. **命題二：多 DTE 痛點強下行引力 ($C_{\text{gravity}}$)**
   $$C_{\text{gravity}} \iff \text{mp\_gravity\_strong\_down} == \text{True}$$
   即存在 $5 \le \text{DTE} \le 14$（下限 `MAGNET_MIN_DTE`）且 $\text{dev} > +10.0\%$ 的痛點；$\text{DTE} < 5$ 不列入。
3. **命題三：主力買盤真空 ($C_{\text{vacuum}}$)**
   在過去一個交易日內檢測到的所有 UOA 異常訂單集合 $\mathcal{U}$ 中，不存在任何期限大於等於一週的實質多頭主力建倉單：
   $$C_{\text{vacuum}} \iff \neg \exists u \in \mathcal{U} \;\text{s.t.}\; \left( \text{DTE}(u) \ge 7 \;\land\; \big((\text{Action} = \text{BTO} \land \text{Type} = \text{CALL}) \lor (\text{Action} = \text{STO} \land \text{Type} = \text{PUT})\big) \right)$$

**合流判定公式**：
$$\text{Triple Confluence} = C_{\text{skew}} \land C_{\text{gravity}} \land C_{\text{vacuum}}$$

當 $\text{Triple Confluence} == \text{True}$ 時，觸發最高優先級覆寫：
$$\text{Status Label} \leftarrow \text{"三重結構性風險合流 🚨"}$$
$$\text{Tactical Advice} \leftarrow \text{"🚨 三重結構性風險合流：避險背離+痛點引力+機構真空，嚴禁抄底"}$$

---

## 3. 決策邏輯與狀態機 / 流程圖

```mermaid
flowchart TD
    Start([盤中即時掃描標的期權結構]) --> PutWallCheck{現價 < PutWall 做市商底牆?}

    PutWallCheck -- 是 --> PCRCheck{Volume PCR >= 1.20?}
    PCRCheck -- 是 --> TriggerWaterfall["🚨 破位順向殺盤<br/>做市商負 Gamma 追殺<br/>指令: STOP_ALL_BUY"]
    PCRCheck -- 否 --> CheckConfluence

    PutWallCheck -- 否 --> CheckConfluence

    subgraph 三重結構性風險合流評估
        CheckConfluence --> Gate1{條件 1: Skew Percentile >= 98.0%?}
        Gate1 -- 否 --> NormalSkewCheck
        Gate1 -- 是 --> Gate2{"條件 2: mp_gravity_strong_down 是否成立?<br/>DTE 5–14 正偏離 > 10%"}
        Gate2 -- 否 --> NormalSkewCheck
        Gate2 -- 是 --> Gate3{"條件 3: 是否完全不存在<br/>DTE >= 7 的 BTO Call 或 STO Put?"}
        Gate3 -- 是 (機構真空) --> TriggerTriple["🚨 三重結構性風險合流<br/>避險背離+痛點引力+機構真空<br/>輸出: 嚴禁抄底"]
        Gate3 -- 否 (有主力買盤) --> NormalSkewCheck
    end

    NormalSkewCheck --> HighSkewCheck{Skew Percentile > 90.0%?}
    HighSkewCheck -- 是 --> HighSkewExempt{"LONG_GAMMA + 日線 SQZ 擴張<br/>+ 動態 CallWall 向上重錨定?"}
    HighSkewExempt -- 是 --> ExemptTrack["🛡️ 高 Skew 豁免：不因高 Skew 恐慌賣出<br/>大盤轉正即晉升第一順位追蹤"]
    HighSkewExempt -- 否 --> SkewStop["🛑 防洗盤處置<br/>嚴守 15分鐘實體K線撤退線"]
    HighSkewCheck -- 否 --> DivergenceCheck{"Skew > 85% 且 PCR < 0.40?<br/>或 Skew < 15% 且 PCR > 1.50?"}

    DivergenceCheck -- 是 --> StructDiv["⚠️ 警告：結構性情緒背離<br/>市場籌碼嚴重撕裂，暫停開倉"]
    DivergenceCheck -- 否 --> FakeoutCheck{"SQZ Momentum > 0<br/>且 Skew Percentile > 85%?"}

    FakeoutCheck -- 是 --> FakeoutExempt{"LONG_GAMMA + 日線 SQZ 擴張<br/>+ 動態 CallWall 向上重錨定?"}
    FakeoutExempt -- 是 --> ExemptTrack
    FakeoutExempt -- 否 --> FakeoutAlert["🚫 偽突破 嚴禁單腿看多<br/>散戶追高但做市商買 Put 避險"]
    FakeoutCheck -- 否 --> NormalTrade[進入一般期權策略匹配流程]
```

---

## 4. 關鍵具名常數與物理約束

| 常數名稱 / 門檻 | 數值 / 設定 | 物理意義與代碼約束 | 核心程式碼檔案路徑 |
|---|---|---|---|
| `vol_pcr_waterfall_threshold` | $\ge 1.20$ | 觸發破位順向殺盤的買賣權成交量比率門檻 | `nexus_core/market_analysis/insights_engine.py` |
| `SKEW_TRIPLE_CONFLUENCE_PERCENTILE` | $\ge 98.0\%$ | 三重合流極端避險背離判定基準分位數 | `nexus_core/market_analysis/sentiment/skew_taxonomy.py` |
| `SKEW_HIGH_DEFENSE_PERCENTILE` | $> 90.0\%$ | 一般防洗盤處置、Skew Divergence Gate、左尾避險警示 | `nexus_core/market_analysis/sentiment/skew_taxonomy.py` |
| `SKEW_DIVERGENCE_HIGH_PERCENTILE` / `SKEW_DIVERGENCE_LOW_PERCENTILE` | $> 85.0\%$ / $< 15.0\%$ | 偽突破微觀結構背離閘道（ExecutionRouter 為 $\ge$）與 §2.3 結構性情緒背離 | `nexus_core/market_analysis/sentiment/skew_taxonomy.py` |
| `SKEW_NEUTRAL_PERCENTILE` | `50.0` | 百分位缺失或越界（非 0~100）時的中性值，不觸發任何尾端防禦 | `nexus_core/market_analysis/sentiment/skew_taxonomy.py` |
| `CANONICAL_WINDOW_DAYS` | `252` 交易日 | 日級規範母體的百分位視窗 | `nexus_core/market_analysis/sentiment/canonical_history.py` |
| `CANONICAL_MIN_SAMPLES` / `CANONICAL_MATURE_SAMPLES` | `20` / `60` 交易日 | 未滿 20 退回高頻池；滿 60 標記 `is_canonical=True` | `nexus_core/market_analysis/sentiment/canonical_history.py` |
| `ROBUST_Z_MIN_IQR` | Skew `0.25` 百分點 / PCR `0.05` | IQR 低於此值時 robust Z 回傳 `None`，避免資料源卡住時分母趨近 0 | `nexus_core/market_analysis/sentiment/canonical_history.py` |
| `_PCR_DIVERGENCE_LOW` | $0.40$（PRE_CALIBRATION／僅呈現） | `/x` 結構背離下緣（High Divergence 與「未達背離門檻」呈現共用，自我保護 PCR $\ge$ 此值） | `nexus_core/cogs/embed_builders/portfolio_embeds.py` |
| `_PCR_BULLISH_NEUTRAL` | $0.90$（PRE_CALIBRATION／僅呈現） | `/x` PCR「中性偏多」上緣（DDP 區塊與 Skew 高避險提示共用） | `nexus_core/cogs/embed_builders/portfolio_embeds.py` |
| `pcr_fomo_lower_threshold` | $< 0.40$ | 散戶極度瘋狂追多門檻（結構背離比對用） | `nexus_core/market_analysis/intraday_pipeline/skew_commentary.py` |
| `pcr_panic_upper_threshold` | $> 1.50$ | 散戶非理性恐慌殺跌門檻（結構背離比對用） | `nexus_core/market_analysis/intraday_pipeline/skew_commentary.py` |
| `uoa_institutional_min_dte` | $\ge 7$ 天 | 判定實質機構買盤護航的最小到期日要求 | `nexus_core/cogs/embed_builders/market_embeds.py` |
| `uoa_aligned_actions` | `["BTO CALL", "STO PUT"]` | 視為實質看多/托底的異常期權交易動作定義 | `nexus_core/cogs/embed_builders/market_embeds.py` |
| `_MIN_PERCENTILE_SAMPLES` | `20` 筆 | 高頻回退池樣本數低於此值時百分位直接回傳 `None`，而非用不足樣本假造極端值 | `nexus_core/market_analysis/sentiment/history_storage.py` |
| `SKEW_D25` | 歷史指標命名空間 | 真 25-Delta Skew 的專屬 history key，與改版前的 `SKEW`（±5% 價平代理）樣本互不混用 | `nexus_core/market_analysis/sentiment/skew_taxonomy.py` |
| `STOP_WIDTH_MAX_PCT` | `8.0`（%） | `/x` 全局追蹤閘門之擠壓停損寬度上限，與 `MAX_STOP_WIDTH_PCT` 對齊 | `nexus_core/cogs/embed_builders/_x_track_gate.py` |
| `HEAVY_PUT_BTO_MIN_VOLUME` | `5000`（口） | `/x` 全局追蹤閘門之非 `Whale_Hedge` 且未跌破履約價 PUT BTO 賣壓阻擋門檻 | `nexus_core/cogs/embed_builders/_x_track_gate.py` |

---

## 5. 邊界條件、風控熔斷與例外處理

### 5.1 判定層級優先序約束 (Evaluation Precedence)
在代碼實作中，`Triple Structural Risk Confluence` 的條件集合在邏輯上是 `skew_percentile > 90.0` 的嚴例子集。若代碼先執行：
```python
elif skew_percentile_val > 90.0:
    if is_strong_structure_exempt:  # LONG_GAMMA + expanding daily SQZ + dynamic CallWall upward re-anchoring
        tactical_adv = "🛡️ 高 Skew 豁免：強結構續抱，大盤轉正晉升第一順位追蹤"
    else:
        tactical_adv = "🛑 防洗盤處置，嚴守 15 分鐘實體 K 線撤退線"
```
則所有大於 98% 的三重合流情況將被該分支攔截，造成致命的**分流死碼（Dead Branch）**。因此在 `market_embeds.py:1263` 中，必須嚴格將三重合流判定置於 `> 90.0` 之前；且於 `> 90.0` 分支內部，亦須優先檢查 `LONG_GAMMA` ＋ 日線 `SQZ` 擴張 ＋ 動態 `CallWall` 向上重錨定之強結構豁免條件，命中豁免時不觸發恐慌防洗盤撤退指令，並於大盤轉正時列為**第一順位**追蹤：
```python
elif (
    skew_percentile_val >= 98.0
    and mp_gravity_strong_down
    and not has_dte7_institutional_buy_support
):
    status_label = "三重結構性風險合流 🚨"
    tactical_adv = "🚨 三重結構性風險合流：避險背離+痛點引力+機構真空，嚴禁抄底"
```

### 5.2 UOA 機構買盤真空判定之邊界防護 (UOA Vacuum Guard)
若標的在全市場期權鏈中本日完全無任何 UOA 異動（`uoa_list` 為空列表），則遍歷迴圈將正常結束，`has_dte7_institutional_buy_support` 自然保持預設的 `False`。這符合量化物理直覺：完全沒有主力大單介入，就是最徹底的機構真空狀態。

### 5.3 單邊流動性與零成交量防護 (Zero Division in PCR)
若當日買權成交量為零（$\sum V_{\text{Call}} = 0$），比率無定義。`calculate_pcr()`（`options_flow.py`）依分子分母分三種情況，**一律不以哨兵值冒充比率、也不寫入 `sentiment_history`**（過去寫入 $99.9$ 或 $1.0$，會污染 PCR 歷史序列與降級快取）：
- **Put 有量、Call 為 0**：`volume_pcr = None`，狀態仍判為「偏向空頭／看空主導（Call 成交量為 0）」，保留極端賣壓不被反轉為多頭的語意。
- **兩邊成交量皆為 0**（例如盤前）：成交量部分走降級路徑，沿用最近一筆已存 PCR 並標示「[歷史快取]」，無快取則為 `None`；未平倉量比率（`oi_pcr`）照常回報。
- **成交量與未平倉量皆無定義**：整體走降級路徑。

`oi_pcr` 比照辦理（Put OI 有值、Call OI 為 0 時判為結構防禦）。下游在 `insights_engine.py` 與 `market_embeds.py` 以 `_safe_float` 處理 `None`，不觸發破位順向殺盤。

#### 5.3.1 OI PCR 快取降級（僅供呈現）
即時 OI 不可得（盤前／夜間 OI 未就緒、抓取失敗、無到期日、全零、比率無定義、例外）時，`calculate_pcr()` 會附上最近一筆已存的 OI PCR，避免 /x 面板只顯示「N/A (結構缺失)」：
- **落盤**：即時 `oi_pcr` 為真實比值（Put、Call OI 皆 > 0）時，寫入 `sentiment_history`，指標名 `OI_PCR`；單邊或 `None` 不寫。
- **上限**：僅採用 96 小時內的紀錄（`_OI_PCR_CACHE_MAX_AGE_SECONDS`，對齊 GEX kv 快照的 96h 上限）。
- **鍵**：僅新增 `oi_pcr_cached`（2 位小數）、`oi_pcr_cached_state`（與即時相同的分類，含指數 ETF 門檻）、`oi_pcr_cached_age_seconds`。
- **不動閘門**：`oi_pcr` 與 `oi_pcr_state` 維持原狀（仍為 `None`／N/A），盤中擠壓警報閘門不變；Kelly 降級仍成立（×0.5 不變），但呈現快取時理由文字改為「OI PCR 僅快取」（無有效快取仍為「OI PCR 缺失」，2026-11-13 #225）；即時 OI 單邊時也不附快取。
- **非標準母體**：`OI_PCR` 不在 `CANONICAL_INDICATORS`，不進入任何百分位母體。

### 5.4 Skew 百分位的統計母體與樣本邊界防護 (Canonical Daily Population & Edge Guards)
`calculate_skew()` 的呼叫點遍布深度掃描、終端指令、Analyst runner 與委託單遙測，每次呼叫都寫入一筆 `sentiment_history`，取樣頻率不固定。舊實作以「最近 500 列」為母體，實際只涵蓋兩三週且相鄰樣本高度自相關：安靜期的微小跳動即可衝上高分位，連續數週的恐慌反而被當成常態。現行實作改為**雙軌**：

- **高頻日誌** `sentiment_history`：照常逐次寫入，保留 60 個交易日，只作為盤中觀測來源與冷啟動回退池。
- **日級規範母體** `sentiment_daily_canonical`（v080）：每標的 × 交易日 × 指標（`SKEW_D25`、`PCR`）恰好一筆，保留約 260 個交易日。寫入點有三個，共用同一個重採樣定義 `resample_daily_close()`：v080 migration 回填、16:15 ET `dynamic_after_market_report` 收盤快照、08:45 ET `pre_market_risk_monitor` 補寫前一交易日。三者皆為純 DB 重採樣、不抓網路（收盤後期權鏈 bid/ask 常歸零、IV 失真，盤後重抓的「收盤值」不可靠），寫入為 `INSERT OR IGNORE`，已寫入的交易日不會被覆寫。

邊界防護：
- **冷啟動回退**：規範母體未滿 `CANONICAL_MIN_SAMPLES = 20` 個交易日時，退回高頻池（最近 500 列），判定規則與改版前完全相同，閘門不會因母體切換而靜默失效；回傳的 `skew_percentile_source` 會標示 `CANONICAL` 或 `INTRADAY_FALLBACK`。
- **門檻數值不變**：母體切換只改變百分位的來源，§4 的門檻維持改版前的值。日級母體的尾端頻率與舊的高頻池不同，新門檻須以 `calibration/` 前向蒐集資料審核後再調整，不得憑推論修改。
- **最小樣本數防呆**：高頻池樣本數低於 `_MIN_PERCENTILE_SAMPLES = 20` 時回傳 `None`，而非讓單一筆歷史紀錄假造出 `0.0%` 或 `100.0%` 的極端偽訊號。
- **中位排序處理平局 (Midrank for Ties)**：兩個母體都採 $(count_{<} + 0.5 \times count_{=}) / n$，避免資料源卡死、樣本全相同時被誤判為 `0.0%`。
- **`None` 而非虛假中性值**：歷史紀錄為空或查詢異常時回傳 `None`（呼叫端各自 fail-safe 為中性 `50.0` 或跳過極端分支）。
- **`SKEW_D25` 命名空間隔離**：舊 `SKEW` 樣本（±5% 價平代理）永不混入，v080 回填也不做映射。
- **0~100 單一量綱**：全系統的 Skew 百分位一律是 0~100。遙測定價引擎的參數明確命名為 `skew_percentile_pct`，入口以 `ensure_percentile_pct()` 攔截越界值並 fail-open 為 `50.0`。**刻意不做**「$0 < x \le 1 \Rightarrow x \times 100$」的自動正規化：0~1% 正是合法的最低分位（看漲極端），自動放大會把它翻轉成看跌極端。

### 5.5 門檻重校準的否決紀錄與後續觀察 (Recalibration Record & Watch List)
日級規範母體上線時曾有提案把門檻調為「成熟期 $\ge 97.5\%$ **或** $Z_{\text{robust}} \ge 2.50$、過渡期兩者皆須成立」、防洗盤 $\ge 88\%$、偽突破 $\ge 82\%$，並以「$0 < x \le 1$ 時自動乘 100」修正量綱。這兩項都**未採用**：

- **調降門檻缺乏預測力依據**：以 CBOE ^SKEW × SPY（2000-01 ~ 2026-09，6,586 個交易日，只用過去 252 日的 midrank）代理研究，分位 $\ge 98$ 日之後 SPY 5 日內跌幅 $> 3\%$ 的機率為 10.3%、$\ge 90$ 為 9.9%、$\ge 85$ 為 9.4%，**都不高於**基準的 11.6%，5 日報酬的 bootstrap CI 也與基準重疊；反而 $\le 5$ 的低分位日為 18.4%（低 SKEW 常與高 VIX 的恐慌期重疊）。調降只會增加觸發次數。完整結果見 `calibration skew-proxy` 報告與 [`../architecture/05_calibration_harness_and_forward_collection.md`](../architecture/05_calibration_harness_and_forward_collection.md) §5.13。
- **成熟期 `OR` 比現行 $\ge 98$ 更寬鬆**，在沒有資料支持時等於放寬最高級防禦的觸發條件。
- **自動乘 100 會翻轉訊號**：0~1% 是合法的最低分位，放大後會變成看跌極端（見 §5.4 的 0~100 單一量綱）。

**後續觀察事項**（調整門檻前必須完成，依序）：

| # | 觀察項目 | 資料來源 | 判讀準則 |
|---|---|---|---|
| 1 | 日級母體的實際覆蓋 | `sentiment_daily_canonical`（每個 `symbol` 的 `SKEW_D25` 筆數）、`calculate_skew()` 回傳的 `skew_percentile_source` | 上線後 v080 回填讓多少標的直接進入 `CANONICAL`；其餘標的約 20 個交易日後才離開 `INTRADAY_FALLBACK`。全部標的長期停在回退池代表 16:15 快照或 08:45 補寫沒有執行（檢查 `📸 [Canonical 日級快照]` 日誌） |
| 2 | 分位來源切換後的觸發頻率 | 三重合流、防洗盤、偽突破訊息的每日則數 | 切換到日級母體後觸發頻率會改變（日級母體的尾端頻率與舊的 500 列池不同），這是預期中的；若單一標的連續多日每輪都觸發，檢查該標的母體是否被單一行情段支配 |
| 3 | robust Z 的可用率 | `skew_robust_z` 為 `None` 的比例 | `ROBUST_Z_MIN_IQR`（0.25 百分點）若使大部分標的 Z 為 `None`，代表下限過高；Z 目前只作參考，不影響閘門 |
| 4 | 門檻前向驗證 | `calibration forward-report` 的「門檻前向驗證 → Skew 分位區間」表（依 `CANONICAL`／`INTRADAY_FALLBACK` 分開） | `CANONICAL` 紀錄交易日數 $\ge 60$（以實際紀錄日計，2026-11-26 使用者決定；口徑見 [`../architecture/05_calibration_harness_and_forward_collection.md`](../architecture/05_calibration_harness_and_forward_collection.md) §5.13，報表 `skew_canonical_dates`）、每個分位區間 $n \ge 100$ 後才可判讀。高分位組（85–90、90–98、$\ge 98$）的逆向先觸及率須**顯著高於** 15–85 組（bootstrap CI 不重疊），才有依據調整 `SKEW_*_PERCENTILE`；否則維持現值 |

調整時只改 `skew_taxonomy.py` 的具名常數（全部閘門共用），並同步更新 §4 常數表與 `test_canonical_resampling.py::test_skew_gate_thresholds_unchanged`。

### 5.6 /x 全局追蹤閘門（🚦 判定，2026-12，僅呈現）

`/x` 面板頂部（embed description）以單一「🚦 判定」作為唯一的追蹤決策出口，實作為 `cogs/embed_builders/_x_track_gate.py` 的純函式 `evaluate_track_gate(TrackGateInput) -> TrackGateVerdict`（不做 I/O、不讀時鐘，事件剩餘時間 `tte_hours` 由呼叫端傳入）。輸出：`🚦 判定: ✅ 追蹤名單`、`🚦 判定: 🥇 優先追蹤（{依據}）` 或 `🚦 判定: {觀察名單標籤}（阻擋：{原因1}｜{原因2}…）`（標籤見下方「標籤優先序」）。

**阻擋條件**（任一成立即 ⏸ 觀察名單，原因以「｜」並列；下列 1–8 當僅命中動能／事件／資料條件時，順序維持動能、事件、資料。9–11 為與雷達共用的防護規則，實作於 `market_analysis/x_guards.py`，原因順序為數據降級、宏觀排在最前，STO 排在 VWAP 之後）：
1. **W／3D 動能轉弱**：在週線（W）與 3 日線（3D）上，`momentum_value < 0` 才算轉弱（正值但遞減〔DarkBlue〕只顯示在動能欄，**不阻擋**）。兩者皆負 → `W/3D 動能轉弱`，只有一個 → `W 動能轉弱` 或 `3D 動能轉弱`；矩陣沒有負值但現貨擠壓判定的 `reason` 以「⏸️ 多頭前提不成立」開頭 → `現貨多頭前提不成立`。
   - **通道 4 路由豁免**（第 12 點）：路由到通道 4 時，本項改由通道 4 動能路徑判定。路徑 A 或 B 任一通過 → W／3D 與多頭前提皆不阻擋；兩者皆未過 → 改列 `通道 4 路徑 A／B 未過（{未滿足條件}）`。
2. **個股負 Gamma 降級（`SHORT_GAMMA`）**：當個股 `net_gex < 0`，或 `spot > 0`、`gamma_flip > 0` 且 `spot < gamma_flip` 時觸發 → `負 Gamma（嚴禁右側追多，僅限第 0 段探針左側試單）`（降級為僅限第 0 段探針左側試單，禁止輸出 `✅ 追蹤名單`／`🥇 優先追蹤`／`🟢 可進場`）。同步地，`watchlist_embeds.py` 之 Gamma 體制標籤亦優先檢查 `effective_c_val < gamma_flip_val`（兩者皆 $> 0$）：只要現價低於 Gamma Flip，即使全鏈 `net_gex > 50,000` 亦分類為 `🔴 SHORT_GAMMA (低於 Gamma Flip，助漲助跌)`，不得顯示 `🟢 LONG_GAMMA`。
3. **盤中 15m 動能轉負**：盤中（`intraday=True`）且 `matrix["15m"].momentum_value < 0` → `15m 動能轉負`。
4. **盤中現價低於當日 Session VWAP**：盤中（`intraday=True`）、`spot > 0`、當日 `session_vwap > 0`（僅採 `session_vwap_date is None` 或等於紐約當日 `today_ny` 者，排除前日 VWAP）且 `spot < session_vwap` → `現價低於 VWAP（待尾盤站回 VWAP 評估）`。
5. **大額非避險 Put BTO 賣壓**：UOA 清單存在 `type == "PUT"`、`"BTO"` in `action`、`not level_breached`、`"Whale_Hedge"` not in `intent` 且 `volume >= HEAVY_PUT_BTO_MIN_VOLUME`（`5000`）之合約 → `大額 Put BTO 賣壓`。
6. **擠壓停損過寬**：擠壓判定為 `ENTRY` 或 `VETOED`、$0 < \text{stop} < \text{spot}$ 且停損寬度 $> \text{STOP\_WIDTH\_MAX\_PCT}$（`8.0%`）→ `停損過寬 {pct:.1f}% > 8.0%`。此為**沒有通道路由**時的行為；有路由時改用通道停損與通道上限（Tier 1 `8.0%`／通道 4 `8.5%`），日線結構停損不再參與本項（第 12 點）。
7. **高衝擊事件臨近**：非財報事件的窗口 `GATE_EVENT_WINDOW_HOURS = 60.0`（PRE_CALIBRATION，2.5 天；取 60h 而非 48h，使非農 2.2 天前也阻擋）。關鍵事件集合：非農、CPI、FOMC（利率決議；會議紀要與記者會不計）、ISM、PCE、財報（尚未公布者；財報改走下方分級，不用 60h 窗）；小非農（ADP）、JOLTs、失業率、密大**不阻擋**。同一事件名稱只取最近一筆，依剩餘時間升冪輸出，例 `ISM 1.2d／非農 2.2d`；窗口外（如非農 80 小時）不阻擋。
8. **期權資料降級或關鍵欄位缺失**：**IV 抓取失敗只停開新單腿期權、不阻擋現貨判定**：IV 來源為 `UNAVAILABLE` 或未知、`HV_PROXY`、盤中 `STORED_IV`（實際抓取失敗），或累積期以外的 IVR 缺失，一律**不列入阻擋原因**、不影響 `blocked` 與標籤，只在判定行尾附 `｜ℹ️ IV 抓取失敗：僅停開新單腿期權，現貨不受影響`（多項同時成立只印一次）。其餘阻擋項依序判定，命中即回傳單一原因：非盤中 `STORED_IV` 且未忽略快取 → `期權快取（上次盤中 IV）`；`GEX 沿用舊快照`；Vol PCR 缺失 → `關鍵欄位缺失（Vol PCR）`。`config.X_IGNORE_OPTION_CACHE`（環境變數 `X_IGNORE_OPTION_CACHE`，預設 `true`；純函式 `TrackGateInput.ignore_option_cache` 預設 `False`，由 /x 呼叫端帶入）開啟時，非盤中的 STORED_IV **不列入阻擋原因**、不影響標籤，改在判定行尾附 `｜ℹ️ 期權快取`，並**續查**下述 GEX 沿用舊快照與 Vol PCR 缺失（盤外 Vol PCR 封盤，仍列 `關鍵欄位缺失（Vol PCR）`）。盤中 STORED_IV（實際抓取失敗）不受旗標影響，一律附 IV 抓取失敗徽章；推播引擎閘門完全不讀此旗標。兩個徽章可同時出現（IV 抓取失敗在前）。GEX 沿用舊快照僅在第 9 點未列出任何 GEX 原因時列出。盤前 Volume PCR 視為封盤（呼叫端非盤中一律傳 `volume_pcr=None`），因此盤前 IV 為 STORED_IV 的標的仍維持 ⏸（旗標關閉時原因為「期權快取（上次盤中 IV）」，開啟時為「關鍵欄位缺失（Vol PCR）」加徽章）。**保護性對沖豁免**：停開僅限新的方向性／收租單腿期權；`/x` 一鍵對沖仍建議 Protective Put、「🎭 輿情社群」仍保留保護性賣權／保護性頭寸指引，IV 抓取失敗時只加註 `IV 資料缺失，權利金可能偏貴`（輿情指引中的單腿 Call 子句改為停開，見 [`04_ivr_regime_and_seller_lockout.md`](04_ivr_regime_and_seller_lockout.md) §5.5）。
   - **IVR 累積期不阻擋**：`iv_rank is None` 且 `0 < iv_history_count < iv_history_required` 時視為樣本累積中，只在 ℹ️ 折疊列顯示 `IVR (38/60)`，**不**列為阻擋、也不附 IV 抓取失敗徽章（常數 `IVR_ACCUMULATION_BLOCKS = False`，PRE_CALIBRATION）。10/01 母體重建後每檔僅 37–43／60 筆，若照字面把「IVR 缺失」當阻擋，所有標的會一律 ⏸；只有累積期以外的缺失（抓取失敗）才視為 IV 抓取失敗（附第 8 點徽章，不阻擋）。

9. **數據降級 fail-closed**（`data_fail_closed_reasons()` → 原因依性質顯示為 `數據降級（…／…）`、`快取逾時（…／…）` 或 `等待補抓（…／…）`，分類見下方「標籤優先序」）：
   - 一律檢查：Max Pain 降級（`is_stale`／`is_degraded`／`calculation_mode == "Volume"`／抓取回 `error`／回傳非 dict）→ `MP 降級`；擠壓矩陣缺漏或 D／15m 列缺值 → `MTF D 缺失`／`MTF 15m 缺失`。
   - 盤中（同一來源依序判定，只取一個原因）：GEX 整包缺失 → `GEX 資料缺失`；資料年齡（`_data_ts` 存在時）為非有限值或 $> 1800$ 秒 → `GEX 快取逾時`；其餘 `_is_stale_cache` → `GEX 沿用舊快照`。UOA 抓取失敗 → `UOA 抓取失敗`；`uoa_unpolled`（尚無快取）→ `UOA 尚無快取`；`uoa_age_seconds` 為非有限值或 $> 1800$ 秒 → `UOA 快取逾時`。UOA 以 `strict=True` 抓取，失敗不得當成「沒有異常活動」；`/x` 即時抓取不設 `uoa_age_seconds`，因此年齡規則僅在呼叫端有提供時生效。`uoa_unpolled` 只由雷達快速路徑傳入（見 [`../platform/01_analyst_agent_reporting.md`](../platform/01_analyst_agent_reporting.md)），`/x` 的 fail-closed 呼叫不傳此參數，因此 `/x` 不會產生 `UOA 尚無快取`。
   - 非盤中：只在 `_is_stale_cache` 時列 `GEX 非最近 RTH 快照`，不看年齡與 UOA。
   - 面板既有的破位／停損警示列不移除、不改寫。
10. **宏觀負 Gamma 覆寫**：`services/macro_state_service.get_shared_macro_state()` 以大盤體制輸入快照走推播引擎的 `route_regime()`（A／B 淺負／B 深負／C／未知）。僅體制 C 或 B 深負（緩衝 $< -1.0\%$）阻擋 → `宏觀負 Gamma（B 深負（緩衝 −1.32%））`。快照缺失、逾時（8 秒）或例外時先沿用最近一次可路由出體制的快照（年齡 $\le 600$ 秒，`MACRO_STATE_LAST_GOOD_MAX_AGE_SECONDS`，PRE_CALIBRATION）；沒有或已超齡才為「未知」：不覆寫，但也不給 🥇。沿用舊快照時覆寫規則照常、但不給 🥇（`macro_allows_priority()` 要求即時的體制 A）。
    - **`MacroState` 附帶欄位**：`vix`、`vts_ratio`、`allow_channel1`、`allow_channel4`、`ch4_reduced_sizing`、`risk_mode`（`CONSERVATIVE`／`AGGRESSIVE`）、`mdd_design_target_pct`（7.5／12.0）、`stale_age_seconds`。
    - **MDD／參數組路由**：帶 `user_id` 時以 `mdd_guard_service.get_effective_mdd_view()`（燈號、30 日滾動回撤）與 `regime_profile_service.get_guard_profile()` 路由，輸入與實盤通道 4 相同。fail-closed：未帶 `user_id`、MDD 讀取失敗或回撤缺值時 Tier 1／通道 4 一律不放行；VTS 未知時通道 4 不放行；參數組讀取失敗時以基準版路由、不顯示風險模式。
    - **顯示**：`label` 只含體制與緩衝（/x 閘門原因使用，字數預算緊）；`detail_label` 另加 VTS、風險模式與快照年齡，例 `B 淺負（緩衝 −0.61%｜VTS 0.94）｜保守 MDD ≤ 10.0%`，VTS 缺值顯示 `VTS 未知`，沿用舊快照時附 `（{n} 分鐘前快照）`。
    - 批次雷達在掃描起跑時即抓取體制；掃描結束時若結果為未知或沿用舊快照，再取一次。
11. **STO 物理封頂**：只有 `CONFIRMED_HARD_CAP`（兩階段驗證通過）且履約價高於現價才阻擋 → `⛔ STO 物理封頂 $X`；`confirmed_cap_strike(..., as_of=紐約當日)` 忽略到期日早於當日的紀錄（到期當日仍計入）；`WEEKLY_PIN_NOISE`、`INTRAWEEK_PRESSURE`、`PROVISIONAL_CAP_WARNING`、`PENDING_NEXT_DAY_OI` 不阻擋。紀錄由推播引擎的 STO 驗證寫入，從不受任何日誌開關控制；讀表失敗時 ℹ️ 折疊列註記 `STO 狀態未知`（不阻擋；沒有紀錄不代表沒有封頂）。
12. **通道路由（與推播引擎同一公式）**：`cogs/embed_builders/_x_channel_route.py::build_channel_route()`（純函式）呼叫 `market_analysis/push_engine/entry_geometry.py`。條件：現價高於個股 Gamma Flip、Net GEX 非負，且體制放行。體制 A 且 Tier 1 第一段動能（W／3D／D／65m 皆 $>0$）與幾何全過 → Tier 1；否則 `allow_channel4` 為真 → 通道 4；其餘不路由（第 1、6 項維持原行為）。
    - **停損**：Tier 1 為 $\max(2.5\times ATR_{15m},\ 2.0\%\times S,\ S-L)$、上限 8.0%，結構失效線 $L$ 取現價下方 2.0% 內正 GEX 支撐 $K-0.5\times ATR_{15m}$，否則遠端負 GEX PutWall $-0.25\times ATR_{1D}$；通道 4 為 $\max(1.5\times ATR_{15m},\ 2.5\%\times S,\ S-L)$、上限 8.5%。`ATR15m` 只用真實值，不以日線折算備援。
    - **通道 4 動能路徑**：路徑 A（D $>0$、15m $>0$、現價 $\ge$ 當日 VWAP，/x 不要求催化劑）或路徑 B（65m $>0$、15m $>0$、現價 $\ge$ VWAP）。盤外沿用最近常規時段 VWAP，且須知道其日期，否則路徑未過。
    - **新增阻擋原因**：首牆 R/R 低於通道下限（CH1 1.50x／CH4 1.00x）或空間不足（CH1 1.5%／CH4 2.0%）→ `通道 4 首牆 R/R 0.26x < 1.00x／空間 0.66% < 2.0%`。首牆為 $\min(\text{CallWall},\ \text{CONFIRMED\_HARD\_CAP})$；R/R 無法計算、或 STO 封頂紀錄讀取失敗一律阻擋。
    - **通道 4 Max Pain 否決**（與實盤共同否決同一函式與常數）：痛點取進場到期日（`select_dte5_expiries` 第一個，DTE ≥ 5）的月內痛點列，不是面板頭條 Max Pain；沒有該到期日的值即視為缺失。以現價為分母的正偏離 $(S-MP)/S$ 超過 $18\%$（現價 $\le$ 20 日低點 $\times 1.12$ 時為 $22\%$；低點缺值用 $18\%$，見 [`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §2.9）→ `Max Pain 正乖離 …`；資料降級 → `資料否決：Max Pain 資料降級`；缺值、非有限值或 $\le 0$ → `資料否決：Max Pain 缺失`。結果同列於頁籤路由明細；Tier 1 不在此檢查。停損寬度以量化前原始距離判定（與實盤一致）。
    - **呈現**：主面板風控欄多一行 `通道 N 停損: $x (−y%)｜首牆 R/R z`；「現貨擠壓」欄與「🔐 進場檢核」頁籤改用通道停損與上限重算（[`../strategies/10_multi_timeframe_squeeze_entry.md`](../strategies/10_multi_timeframe_squeeze_entry.md) §2.5）。頁籤另有「🧭 通道路由檢核」欄：體制（沿用舊快照時附分鐘數）、Tier 1 結果、動能路徑、停損公式各項、首牆與剔週選 R/R。體制 A／B 但 MDD 未知時顯示 `通道路由未啟用：MDD 資料不足`。
    - **剔週選 CallWall**：直接讀 edge `pin_noise`（`ex_weekly_ready` 為真且該牆高於現價才顯示；GEX 來源無此鍵時讀 edge 背景快取、不觸發爬蟲），R/R 同樣受已確認硬封頂限制。CallWall 的 DTE≤2 佔比 $\ge 50\%$ 時併入主面板行；資料日期非今日會註記；無資料顯示 `剔週選 CallWall：無資料`。只供顯示，不改實盤閘門。

**財報分級**（`earnings_tier()`）：$0 \le h \le 72$ → 阻擋原因 `🚨 財報地雷鎖 (E:{h}h)`；$72 < h \le 240$ → 不阻擋，僅在情緒行「事件警示」附 `⚠️ 財報前夕避險期 (E:{d}d｜防範機構 Put 壓盤)`；其他不顯示分級。

**標籤優先序**：有第 9 點的原因（`data_fail_closed_reasons()` 回傳非空）時，依原因性質分三類取標籤（同一組原因只取一個）：(i) 至少一項快取時效類（`GEX 快取逾時`、`GEX 沿用舊快照`、`UOA 快取逾時`、`GEX 非最近 RTH 快照`），其餘僅可能為 `UOA 尚無快取` → `⏸ 觀察名單（快取逾時）`，原因顯示 `快取逾時（…）`；(ii) 全部為 `UOA 尚無快取` → `⏸ 觀察名單（等待補抓）`，原因顯示 `等待補抓（…）`，此為尚未輪詢、背景補抓中，**不屬於**快取逾時；(iii) 其他（含 `GEX 資料缺失`、`UOA 抓取失敗`、`MP 降級`、`MTF D 缺失`）→ `⏸ 觀察名單（數據降級/缺失）`，原因顯示 `數據降級（…）`。沒有第 9 點原因時（含僅命中第 8 點的期權資料原因），依序為宏觀覆寫 `⏸ 觀察名單（宏觀負 Gamma 降級覆寫）` → 現價低於 VWAP `⏸ 觀察名單（現價低於 VWAP）` → 其他阻擋 `⏸ 觀察名單`。

**週選主導降權**：僅盤中，且 GEX 資料帶 `net_gex_dte_le2`／`net_gex_dte_gt2` 時判定；$|{\rm le2}| / (|{\rm le2}| + |{\rm gt2}|) \ge 0.50$ → 取消高 Skew 豁免與 🥇，GEX 欄附 `⚠️ 週選主導 (DTE≤2) 佔比 N%`。缺欄位視為沒有資料。

**RTH 快照標示**：GEX 帶 `_rth_locked`、`_data_ts` 且非快取降級時，標題顯示 `RTH 快照 HH:MM`（美東）。

**共用常數**（`x_guards.py`，全部 PRE_CALIBRATION）：`WEEKLY_DOMINANCE_MIN_SHARE = 0.50`、`KEY_DATA_MAX_AGE_SECONDS = 1800`、`EARNINGS_LOCK_HOURS = 72`、`EARNINGS_LOCK_HOURS_REGULAR = 48`、`EARNINGS_WARN_MAX_HOURS = 240`、`STOP_ATR15_MULT = 1.5`、`STOP_MIN_PCT = 0.025`、`SUPPORT_ATR15_MULT = 0.5`、`STOP_MAX_WIDTH_PCT = 0.085`、`RR_MIN = 2.20`（停損計畫與 `RR_MIN` 供批次雷達使用，/x 閘門的停損過寬仍為上方第 6 項）。

**對賣 Put 行的影響**：閘門阻擋（`verdict.blocked`）且賣 Put 為展開狀態時，主行由 `✅ {n} 口（…）` 改為 `⏸ 上限 {n} 口（全局判定：觀察名單｜…）`，口數與子行不變；收合（⛔）行不受影響（格式見 [`../risk_portfolio/02_vix_battle_ladder_and_kelly.md`](../risk_portfolio/02_vix_battle_ladder_and_kelly.md) §5.8）。現貨擠壓判定為 `ENTRY` 時，主行同樣由 `🟢 可進場 …` 改為 `⏸ 進場訊號 T{n} → 部位上限 x%（全局判定：觀察名單）`（見 [`../strategies/10_multi_timeframe_squeeze_entry.md`](../strategies/10_multi_timeframe_squeeze_entry.md) §5.x）；僅改呈現，引擎判定與推播不變。**IV 抓取失敗（`verdict.iv_failed`）**：不影響 `blocked`、標籤與現貨擠壓判定，只停開新單腿期權：展開狀態的賣 Put 主行改為 `⏸ 停開新單腿期權（IV 抓取失敗）`（不給口數；賣方前提等子行照常顯示）；收合（⛔）行不變；極端高波的時框建議由「使用期權賣方策略保護」改為「停開新單腿期權」。「🔐 進場檢核」頁籤在未阻擋時於卡片描述附 `ℹ️ IV 抓取失敗：僅停開新單腿期權，現貨不受影響`（阻擋時判定行已含徽章）；左側／做空鐵律的建議進場結構（含條件六文字中的同一字串）改為 `⏸ 停開新單腿期權（IV 抓取失敗）`，綜合判定不變。推播不傳此旗標。

**標章歸屬**：所有阻擋條件皆不成立時才可能出現標章。呼叫端依當下數據組出「符合優先追蹤」的依據文字（`priority_basis`，例 `Skew 豁免＋大盤體制 A＋正 Gamma`；條件為高 Skew 豁免成立且 `macro_allows_priority()`，即僅體制 A）傳入閘門：有依據 → `🥇 優先追蹤（{依據}）`，無 → `✅ 追蹤名單`。**/x 不再使用固定字串 `PRIORITY_TRACKING_BADGE`、也不輸出「#1」固定名次**——該名次原本只要 Skew 豁免＋大盤 NORMAL 就回常數 1，從不與其他標的比較；標章也只能從閘門出現，情緒行或其他欄位不得再印。

**範圍與不變項**：此閘門是 /x 的**呈現層**判定（「🔐 進場檢核」頁籤沿用同一份判定）。`/market`（`market_embeds.py`）、推播（`intraday_pipeline/*`）、`insight_generator` 與 Kelly 的優先追蹤標章與判定**維持原樣**；`evaluate_squeeze_entry()`、IVR 賣方鎖定與所有進場閘門不動。閘門內的主版面事件過濾（`main_layout_events()`，≤ `MAIN_EVENT_MAX_DAYS = 3.0` 天）只影響「事件警示」顯示，不影響 Kelly 的 Vanna 折價（見 [`../risk_portfolio/02_vix_battle_ladder_and_kelly.md`](../risk_portfolio/02_vix_battle_ladder_and_kelly.md) §5.8）。所有門檻皆為具名常數，模組內不寫死標的、履約價或名次。

---

## 6. 核心程式碼檔案路徑關聯

- **Volume PCR 破位順向殺盤引擎**:
  - `nexus_core/market_analysis/insights_engine.py`: `generate_terminal_insights()` (lines 58–70)
- **Skew 偏斜與結構性情緒背離規則**:
  - `nexus_core/market_analysis/intraday_pipeline/skew_commentary.py`: `build_watchlist_skew_rule_commentary()` (lines 14–182)
- **三重結構性風險合流與微觀背離閘道**:
  - `nexus_core/cogs/embed_builders/market_embeds.py`: lines 930–940 (微觀背離), lines 1100–1122 (DTE$\ge$7 機構買盤審計), lines 1263–1274 (三重合流處置)
- **/x 全局追蹤閘門（🚦）**:
  - `nexus_core/cogs/embed_builders/_x_track_gate.py`: `evaluate_track_gate()`、`TrackGateInput`、`TrackGateVerdict`、`key_events()`、`events_within()`、`main_layout_events()`、`GATE_EVENT_WINDOW_HOURS`、`IVR_ACCUMULATION_BLOCKS`、`STOP_WIDTH_MAX_PCT`、`HEAVY_PUT_BTO_MIN_VOLUME`
  - `nexus_core/market_analysis/x_guards.py`: 與雷達共用的防護規則與常數
  - `nexus_core/services/macro_state_service.py`: `get_shared_macro_state()`、`MACRO_STATE_LAST_GOOD_MAX_AGE_SECONDS`
- **Skew 百分位母體與門檻常數**:
  - `nexus_core/market_analysis/sentiment/canonical_history.py`: `resample_daily_close()`、`compute_canonical_stats()`、`snapshot_trading_day()`、`purge_stale_canonical_history()`
  - `nexus_core/market_analysis/sentiment/history_storage.py`: `get_indicator_percentile_detail()`（規範母體優先、高頻池回退）、`purge_stale_sentiment_history()`
  - `nexus_core/market_analysis/sentiment/skew_taxonomy.py`: 門檻具名常數與 `ensure_percentile_pct()`
  - `nexus_core/database/migrations/v080_add_sentiment_daily_canonical.py`: 資料表與回填
- **機構多頭對齊定義**:
  - `nexus_core/cogs/embed_builders/market_embeds.py`: `is_uoa_aligned` 判定邏輯（雷達面板；原 15 分鐘雷達的情境事件分類已移除）
