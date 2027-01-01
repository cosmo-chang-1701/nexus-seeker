# Long Call 衛星模組技術規格書

> 狀態：**已接線、即時推播**。第 1 批進場卡與持倉出場卡掛在推播引擎 v2.2 的既有 tick 上（`cogs/trading/push_engine_long_call.py`），沒有新增排程、沒有環境變數開關；要收到卡片，對應的推播引擎頻道（通知設定）與推播引擎盤中掃描開關兩者都必須開啟。只建議、永不下單。
>
> 本規格收錄的數值常數仍標示 `PRE_CALIBRATION`（決策代號 `D-S6-x`）；判定規則以三個純函式 leaf（`long_call_gate.py`、`long_call_contract_screen.py`、`long_call_exits.py`）為準，接線與限制見 §3.3、§3.4 與 §5.4。

---

## 1. 核心哲學與適用市場環境

### 1.1 核心定位與設計邊界

Long Call 衛星模組是建立於 [推播引擎 v2.2](11_push_engine_v22.md) 體制框架之上的**純買方單腿選擇權衛星策略**。與推播引擎既有現股通道（Tier 1／第 0 段探針／RS 龍頭零股／通道 4）相比，本模組定位如下：

1. **僅限單腿買進買權（Long Call）**：只做單腿 `CALL`（`opt_type` 僅接受 `"CALL"` 或 `"C"`），嚴禁買權／賣權多腿價差、嚴禁 Put，亦不得作為現股零股替代方案而繞過體制或現金限制。
2. **純帳上現金支應、禁止融資與假設變現**：買進權利金嚴格受可用帳上現金（接線時為現金 `cash` 減賣出 Put 擔保金）上限約束，不假設可賣出 `BOXX` 換現，亦不動用保證金或槓桿。
3. **純函式、嚴格 Fail-Closed 架構**：三個判定 leaf 模組均不做 I/O、不讀寫資料庫、不連網、不呼叫 `now()` 或 `today()`（時間與狀態一律由呼叫端顯式注入）。所有輸入遇 `None`、`NaN`、`±inf` 或 `bool` 一律視為無效——缺值永遠不當 `0`、未知永遠不放行；帶時區時間若為 naive `datetime` 一律拋出 `ValueError`。

### 1.2 適用市場環境與雙軌額度分級

本模組複用推播引擎第二層體制路由器（`router.py`）的體制定義（`A`／`B`／`C`／`UNKNOWN`），但加上信用利差（HY OAS）節流閥層級、極端防禦逃生閥與日內額度防火牆，並依 `guard_profile`（`regime_profile.py`）連動額度檔位與 MDD 黃燈門檻：

| 體制狀態 | `guard_profile` 模式 | 閘門檔位（`Tier`） | 單筆上限（% NAV） | 總槽位上限（% NAV） | 最多同時持有檔數 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Regime A**（收盤遲滯狀態套用後的生效體制） | 擴張版（跑贏大盤積極模式，`AGGRESSIVE`） | `FULL` | `2.0%` | `3.0%` | `2` 檔 |
| **Regime A**（收盤遲滯狀態套用後的生效體制） | 基準版（保守模式，`CONSERVATIVE` 或未知） | `FULL` | `1.0%` | `1.5%` | `1` 檔 |
| **Regime B**（生效體制 B，未達體制 C） | 基準版或擴張版 | `HALF` | `1.0%` | `1.5%` | `1` 檔 |
| **Regime A** 遲滯警戒態（收盤 A→B 單日微破，[`11_push_engine_v22.md`](11_push_engine_v22.md) §2.4.1） | 基準版或擴張版 | `HALF` | `1.0%` | `1.5%` | `1` 檔 |
| **Regime A／B** 且 HY OAS 🟡 `CAUTION` | 任意 | `HALF` | `1.0%` | `1.5%` | `1` 檔 |
| HY OAS 🟠 `REDUCE`／🔴 `SYSTEMIC`／不可用，或逃生閥啟動／未知 | 任意 | `CLOSED` | `0%`（無額度） | `0%`（無額度） | `0` 檔 |
| **Regime C**（深層破位三重硬鎖）或 **UNKNOWN** | 任意 | `CLOSED` | `0%`（無額度） | `0%`（無額度） | `0` 檔 |

---

## 2. 數學模型與量化推導

### 2.1 市況閘門、HY OAS 層級與逃生閥

HY OAS 不另設 bps 級距，一律沿用 [節流閥狀態機](../macro_sentiment/01_macro_escape_top_matrix.md) 的生效層級 `effective_throttle_tier(effective_tier, hysteresis_locked)`（`hy_oas_throttle.py`；🟢 卻遲滯鎖定視為 `REDUCE`）。`resolve_long_call_hy_tier` 在下列情形回傳不可用（`None`）：狀態缺值、`data_available = False`、層級或鎖定旗標非法、從未觀測，或觀測日 $d_{\text{obs}}$（`last_fred_date`）相對當日美東日期的年齡 $\Delta d < 0 \;\lor\; \Delta d > 5$。

| 生效層級 | 閘門結果 |
| :--- | :--- |
| 🟢 `NORMAL` | 依體制：A → `FULL`（遲滯警戒態 → `HALF`）、B → `HALF` |
| 🟡 `CAUTION` | 一律 `HALF`（單筆 1.0%／總 1.5%／1 檔） |
| 🟠 `REDUCE`、🔴 `SYSTEMIC`、不可用 | `CLOSED` |

逃生閥輸入 `escape_valve_active` 僅在為 `False` 時放行；`True` 或未知一律 `CLOSED`。呼叫端由 `get_escape_valve_entry_block` 換算（`None` → `False`，其餘含讀取失敗 → `True`）。

MDD 紅線判定（`_mdd_blocks`）以容差 $\varepsilon = 10^{-9}$ 檢核：

$$
\text{MDDBlocks} \iff \big(\text{mdd\_level} \neq \text{NORMAL}\big) \;\lor\; \big(\text{rolling\_30d\_mdd} \text{ 無效}\big) \;\lor\; \big(\text{rolling\_30d\_mdd} \le \theta_{\text{yellow}} + \varepsilon\big)
$$

其中 $\theta_{\text{yellow}}$ 取自 `guard_profile.mdd_yellow_dd`：基準版（保守模式）為 $-0.065$（$-6.5\%$），擴張版（跑贏大盤積極模式）為 $-0.100$（$-10.0\%$）；非 `AGGRESSIVE` 之任何輸入一律退回基準版線。

單日主動換倉額度（`_daily_quota_blocks`）與 `silence_gate.py` 對齊，設當日已認領主動換倉總筆數（含通道 4）為 $N_{\text{today}}$，現金情境 $s \in \{\text{A}, \text{B}\}$ 的非通道 4 上限為 $C_{\text{non-CH4}}(\text{A}) = 1$、$C_{\text{non-CH4}}(\text{B}) = 2$：

$$
\text{QuotaBlocks} \iff \big(N_{\text{today}} \text{ 無效}\big) \;\lor\; \big(s \notin \{\text{A}, \text{B}\}\big) \;\lor\; \big(N_{\text{today}} \ge 3\big) \;\lor\; \big(N_{\text{today}} \ge C_{\text{non-CH4}}(s)\big)
$$

> **注意**：`silence_gate.py` 將 `cash_scenario = None` 預設視為情境 A，但 `long_call_gate.py` 對 `cash_scenario` 缺值採更嚴格的 fail-closed（直接封鎖）。單日額度檢查已在 `long_call_gate.py` 實作完成。

### 2.2 標的微觀結構、貼牆偏離與防攤平判定

標的濾網 `evaluate_long_call_symbol_filters` 要求以下六道條件全部成立（收集所有不符理由、不短路）：

1. **IVR 上限**：$\text{IVR} < 60.0$（$\text{IVR} \ge 60.0$ 或缺值封鎖）。
2. **Skew 百分位**：$\text{Skew}_{\text{pctl}} \le 85.0$（$> 85.0$ 封鎖；$> 90.0$ 額外標註「結構背離」）。
3. **財報靜默窗**：距財報日曆天數 $d_{\text{earn}} > 14$（$0 \le d_{\text{earn}} \le 14$、$< 0$ 或非整數一律封鎖）。
4. **微結構濾網（二擇一）**：
   - `LONG_GAMMA`：$\text{Net GEX} > 0$；或
   - `REVERSAL`（跌深反轉）：$\text{momentum}_{65m} > 0 \;\wedge\; \text{momentum}_D > \text{momentum}_{D,\text{prev}} \;\wedge\; \text{momentum}_D \le 0$。
5. **跳空貼牆／週選釘住排除**：當日漲幅（相對前收）$\Delta_{\text{day}}\%$ 缺失直接封鎖；若 $\Delta_{\text{day}}\% > +8.0\%$，計算現價 $S$ 相對 CallWall $W_{\text{call}}$ 之距離：
   $$\text{near\_wall} \iff \big(S \le W_{\text{call}}\big) \;\wedge\; \left(\frac{W_{\text{call}} - S}{S} \times 100\% \le 1.5\% + \varepsilon\right)$$
   若 $\text{near\_wall} = \text{True}$ 或週選釘住雜訊 $\text{weekly\_pin\_noise} = \text{True}$ 則封鎖；若計算所需之現價、CallWall 或釘住旗標缺值亦 fail-closed 封鎖。
6. **禁止攤平（開倉過濾）**：若同標的已持有 Long Call（`has_open_long_call = True`），必須已知既有部位權利金損益且 $\text{PnL}_{\text{open}} \ge 0$；虧損中（$< 0$）或損益未知禁止加碼／攤平。

### 2.3 權利金額度與選約口數計算

**到期日硬下限**：$\text{DTE} < 45$ 一律淘汰並回報代碼 `BLOCKED_DTE_UNDER_45`（`LongCallScreenResult.blocked_codes`），不得降級為破例；不影響 CC（`25–35 DTE`）與既有 Long Call 舊倉的出場規則。

**履約價上限**：令 $W_5$ 為 DTE $\ge 5$ CallWall（`dte5_wall.py`），$M_{\text{neg}}$ 為現價上方負 Gamma 泥淖價位（存在時）。合約須滿足

$$
K \le \begin{cases} \min(W_5,\; M_{\text{neg}}) + \varepsilon, & \text{現價上方有泥淖} \\ W_5 + \varepsilon, & \text{無泥淖} \end{cases}
$$

$W_5$ 缺值或 $\le 0$、泥淖有無未知、有泥淖但價位無效、或標示無泥淖卻帶有價位，一律淘汰。三者由呼叫端傳入（`dte5_call_wall`、`has_overhead_neg_gamma_swamp`、`neg_gamma_swamp_strike`），未傳入即視為未知。

> **使用者定案**：原文規格寫「履約價 `<=` 負 Gamma 泥淖 / `DTE >= 5 CallWall`」，履約價上限取兩者較低者 $\min(W_5,\; M_{\text{neg}})$。
>
> **接線**：`index_microstructure.find_overhead_negative_gex_swamp` 對「沒有泥淖」與「缺資料」都回傳 `(0.0, 0.0)`，故接線端改用 `long_call_inputs_service.classify_overhead_swamp` 區分：未知（含剖面沒有任何現價上方履約價）不出卡，確定沒有泥淖傳 `False`。該函式回傳的是現價上方負 GEX **最深**（絕對值最大）的履約價，不是距現價最近的一個。

給定閘門回傳的 `caps`（單筆上限百分比 $p_{\text{trade}}$、總槽位上限百分比 $p_{\text{total}}$、最大檔數 $M$）、帳戶淨值 $\text{NAV}$、帳上純現金 $C_{\text{cash}}$、已持有 Long Call 權利金總額 $P_{\text{used}}$、已持有檔數 $K_{\text{open}}$ 與候選權利金 $P_{\text{cand}}$：

$$
B_{\text{trade}} = \text{NAV} \times \frac{p_{\text{trade}}}{100}, \qquad B_{\text{left}} = \text{NAV} \times \frac{p_{\text{total}}}{100} - P_{\text{used}}
$$

$$
P_{\max} = \max\Big(\min\big(B_{\text{trade}},\; B_{\text{left}},\; C_{\text{cash}}\big),\; 0\Big)
$$

額度檢核 `evaluate_long_call_budget` 放行條件（須同時成立）：$K_{\text{open}} < M$、$B_{\text{left}} > 0$、$P_{\text{cand}} \le C_{\text{cash}}$、$P_{\text{cand}} \le B_{\text{trade}} + \varepsilon$、$P_{\text{cand}} \le B_{\text{left}} + \varepsilon$。

在合約篩選層 `screen_long_call_candidates`，每口權利金為 $P_{\text{1c}} = \text{ask} \times 100$（須滿足 $\text{bid} > 0$、$\text{ask} \ge \text{bid}$）。給定單筆上限 $B_{\text{cap}}$：

$$
N_{\text{contracts}} = \left\lfloor \frac{B_{\text{cap}} + \varepsilon}{P_{\text{1c}}} \right\rfloor
$$

若候選合約為深價外（$\Delta < 0.30 - \varepsilon$），預設淘汰；僅當 `allow_deep_otm_exception = True`、$\text{NAV} > 0$ 且單口權利金不超過 $\text{NAV} \times 0.25\%$ 時破例入選，並額外受 $0.25\% \times \text{NAV}$ 限制：

$$
B_{\text{deep}} = \text{NAV} \times \frac{0.25}{100}, \qquad P_{\text{1c}} \le B_{\text{deep}} + \varepsilon, \qquad N_{\text{contracts}}^{\text{deep}} = \min\!\left(N_{\text{contracts}},\; \left\lfloor \frac{B_{\text{deep}} + \varepsilon}{P_{\text{1c}}} \right\rfloor\right)
$$

入選合約依四元排序鍵由小到大排列（一般合約永遠優先於深價外破例）：

$$
\text{SortKey}(p) = \Big(\mathbb{I}(\text{deep\_otm\_exception}),\;\; |\Delta - 0.55|,\;\; |\text{DTE} - 90|,\;\; \text{ask}\Big)
$$

### 2.4 持倉損益、Max Pain 過熱溢價與禁止攤平

令進場權利金單價為 $P_{\text{entry}} > 0$、當前標記權利金單價為 $P_{\text{mark}} > 0$，權利金損益百分比 `premium_pnl_pct` 與禁止攤平檢查 `is_add_or_roll_down_allowed` 定義為：

$$
\text{PnL}\% = \frac{P_{\text{mark}} - P_{\text{entry}}}{P_{\text{entry}}} \times 100\%, \qquad \text{AllowAddOrRollDown} \iff \big(\text{PnL}\% \text{ 有限且 } \ge 0\big)
$$

全數止盈的 Max Pain 過熱溢價（`_full_tp`）採 Max Pain（$\text{MP} > 0$）為分母計算：

$$
\text{MaxPainPremium}\% = \frac{S - \text{MP}}{\text{MP}} \times 100\% \ge 15.0\% \implies \text{CLOSE\_ALL}
$$

> **偏離定義對照**：`long_call_exits.py` 採用與 `common.MAX_PAIN_MAX_PREMIUM_PCT["CH1"]` 一致的分母 $\text{MP}$ 溢價門檻（`15.0%`）；而 [預期波幅與最大痛點規格](../valuation_pricing/02_expected_move_and_max_pain.md) §5.1.1 的 30% 斷路器 `breaker_deviation_pct`（以及通道 4 的 `CH4_MAX_PAIN_MAX_DEVIATION_PCT`）係以現價 $S$ 為分母計算 $(S - \text{MP}) / S \times 100\%$。

---

## 3. 決策邏輯與狀態機 / 流程圖

### 3.1 進場篩選與建議流程（已接線）

```mermaid
flowchart TD
    Start(["推播引擎 tick：_phase_long_call_entry"]) --> EntryWin{"正規時段且<br/>is_within_long_call_entry_window<br/>[10:45, 11:15) ET？"}
    EntryWin -- 否 --> EndSkip(["直接返回，不做 I/O"])
    EntryWin -- 是 --> Day{"半日市或總經黑窗？"}
    Day -- 是 --> EndDay(["不出卡，記錄原因"])
    Day -- 否 --> MktGate["使用者層：資金帳本、帳戶快照、<br/>evaluate_long_call_market_gate、<br/>現金情境須為 B、evaluate_long_call_budget 試算"]

    MktGate -- "任一紅線、缺值或情境非 B" --> EndClosed(["該使用者本輪不出卡"])
    MktGate -- "放行" --> SymFilter

    SymFilter["標的層：快照／現價／GEX 新鮮度／Skew／財報／失效線／<br/>CallWall／IVR／DTE≥5 牆／泥淖，<br/>evaluate_long_call_symbol_filters"]
    SymFilter -- "任一不符或缺值" --> EndVeto(["不出卡"])
    SymFilter -- "通過" --> Screen

    Screen["screen_long_call_candidates<br/>（深價外破例關閉）"]
    Screen -- "無合格合約" --> EndNoOpt(["不出卡"])
    Screen -- "取 best" --> Budget

    Budget["evaluate_long_call_budget 再核一次"]
    Budget -- "allowed=False" --> EndNoCap(["不出卡"])
    Budget -- "allowed=True" --> Sim{"以候選合約模擬持倉跑<br/>evaluate_long_call_exit<br/>結果為 HOLD？"}
    Sim -- 否 --> EndSim(["不出卡"])
    Sim -- 是 --> Live{"即時報價重查入選合約（不讀快照）<br/>重跑篩選、口數、額度與模擬出場"}
    Live -- "缺失、單邊或不符" --> EndLive(["不出卡，進場窗內可重試"])
    Live -- "通過" --> Pending["寫入 PENDING 列（凍結失效線）"]
    Pending --> Send["靜默防火牆＋認領額度＋notify<br/>push_engine_p1_entry"]
    Send -- "確定未送出" --> Del(["刪除本次 PENDING 列"])
    Send -- "已送出或不確定" --> Keep(["保留 PENDING 列"])
```

### 3.2 持倉出場與次日首輪窗排程流程（已接線）

```mermaid
flowchart TD
    Pos(["登記中的 Long Call 部位<br/>（assets 表 TRADE，排除避險類別）"]) --> Sync["與 push_engine_long_call_state 同步"]
    Sync --> EvalExit["evaluate_long_call_exit<br/>盤中：約每 30 分鐘（run_exits）<br/>盤後驗證視窗：以收盤價（run_verify）"]

    EvalExit --> R1["1. 硬停損：PnL ≤ −40%（≤ −50% 註記不得延後）<br/>→ CLOSE_ALL + schedule_next_first_round=True"]
    EvalExit --> R2["2. 結構失效：RTH 收盤 < 失效線（僅盤後驗證）<br/>→ CLOSE_ALL + schedule_next_first_round=True"]
    EvalExit --> R3["3. 時間停損：DTE ≤ 21 無條件 CLOSE_ALL；<br/>21 < DTE ≤ 30 且 (D動能 ≤ 0 或 PnL < +50%) → CLOSE_ALL"]
    EvalExit --> R4["4. 分批止盈：PnL ≥ +50%（+80% 註記上端）<br/>且未分批且 ≥ 2 口 → CLOSE_HALF (平 contracts//2)"]
    EvalExit --> R5["5. 全數止盈：PnL ≥ +100%、或現價 ≥ CallWall、<br/>或 Max Pain 溢價 ≥ +15% → CLOSE_ALL"]

    R1 & R2 & R3 & R4 & R5 --> Aggregate{"聚合最高嚴重度動作<br/>CLOSE_ALL > CLOSE_HALF"}
    Aggregate -- "CLOSE_* " --> Source{"本模組出卡的部位<br/>（source=CARD）？"}
    Aggregate -- "無觸發但有規則缺值" --> UnknownAct(["UNKNOWN：盤中不推播；<br/>盤後缺關鍵資料彙整 P2"])
    Aggregate -- "全數正常" --> HoldAct(["HOLD（續抱）"])
    Source -- 否 --> P2(["每日一張 P2 提醒，不排程"])
    Source -- 是 --> NextWin{"schedule_next_first_round？"}
    FirstRound -- "執行卡確認送達" --> Daily
    Immediate -- "CLOSE_ALL 確認送達" --> Daily(["部位仍登記：次一交易日起<br/>每日一張 P0，直到移除登記"])
    NextWin -- True --> FirstRound["當日 P0，並排入次一交易日<br/>LONG_CALL_CLOSE（10:00–10:15 ET）"]
    NextWin -- False --> Immediate["即時 P0"]
```

### 3.3 進場接線規則

**使用者定案**：

- **靜默防火牆例外**：只有 `LONG_CALL` 通道的 P1 新倉可在進場窗內通過動能斷層期（見 [推播引擎](11_push_engine_v22.md) §2.31），其他閘門照常。
- **只做第 1 批**：不做第 2 批加碼。同標的已有 Long Call、待登記卡、未結案狀態列或賣出 Call 時不出卡，不論盈虧。
- **履約價上限**取 DTE ≥ 5 CallWall 與負 Gamma 泥淖的較低者。
- **情境 A 不出卡**：現金情境為 A 或未知（NAV、現金、擔保任一未知）即不出卡；只有情境 B 出卡。
- **失效線來源與凍結**：`resolve_invalidation` 優先採低於現價的個股 Gamma Flip，否則採低於現價的 `structure_invalidation`（遠端 PutWall 備援線不沿用）；兩者皆無不出卡。出卡時寫入狀態表，之後不再更新。

**評估與額度**：

- 標的為自選清單（排除 −1x／−3x ETF、`BOXX`、`BIL`），且使用者未關閉推播引擎盤中掃描。每輪最多 `ENTRY_MAX_SYMBOLS_PER_TICK` = 8 檔、整階段 `ENTRY_PHASE_BUDGET_SECONDS` = 90 秒（快照時限 `ENTRY_SNAPSHOT_TIMEOUT_SECONDS` = 35 秒）；讀取失敗與多數缺值本日可重試，不符條件者（含財報日未知）當日定案（定案僅存記憶體）。每位使用者每輪最多一張。
- 總權利金與檔數含已登記部位與待登記卡（到送出日的次一交易日為止）。資金帳本讀取失敗、當日有未反映的資金指令、部位或狀態表讀取失敗、有無法解析的部位列時不出卡。
- 模擬持倉以 ask 為進場權利金、mid 為標記價，結果不是 `HOLD`（含 `UNKNOWN`）即不出卡（以即時報價模擬，本日進場窗內可重試）；Max Pain 缺值、降級、過期或斷路器觸發同樣不出卡。
- **出卡前即時報價**：快照期權鏈只用於選約。送卡前以 `force_live=True`（不讀 edge 快照與 60 秒快取）重查入選合約，並以即時報價重跑 bid／ask 有效性、Delta、口數、單筆上限、額度與模擬出場；卡上的限價、權利金與 `PENDING` 列皆用即時值，並標示「即時報價時間」。即時報價缺失、單邊、交叉或不符任一檢查即不出卡，本日進場窗內下一輪重試（不改挑次佳合約）。抓取受單一項目時限與整階段時限約束，且不寫 Tier 1 的 Skew 快取。
- 先寫 `PENDING` 列再送卡。靜默防火牆擋下（含額度認領失敗）、頻道關閉或確認未送出時刪除該列；是否送出未知時保留。送達與否依去重鍵 `push_live_long_call_entry_{user_id}_{symbol}_{日期}`。

### 3.4 出場接線規則

- **出場範圍（使用者定案）**：本模組出卡的部位（`source = CARD`）發 P0，硬停損與結構失效另排次一交易日首輪窗；其他已登記的非避險 Long Call（`source = OBSERVED`）只發每日 P2 提醒，不排程、不記分批。狀態表讀取失敗時一律走 P2 提醒。
- **部位歸屬**：待登記期內登記同標的 Long Call（即使到期日或履約價不同）歸屬該卡並沿用失效線；超過待登記期才登記者視為無卡部位。連續 `ABSENT_SYNCS_TO_CLOSE` = 2 次成功同步確認不存在才結案。
- **出場報價**：持倉合約標記價先以 `force_live=True` 抓即時期權鏈；僅在例外、逾時或報價缺失（`MISSING`）時回退原路徑（`force_live=False`，可讀上限 30 分鐘的 edge 快照）。兩次合計受單一項目時限與整階段時限約束，即時嘗試最多用掉 60%；即時報價有回應但單邊（未達硬停損線）或買賣價交叉時視為缺值，不以舊快照覆蓋。進場選約仍走一般期權鏈路徑，只有入選合約在出卡前即時重查（§3.3）。
- **評估節奏**：盤中每合約約 `EVAL_INTERVAL` = 30 分鐘一次，整階段 `TICK_LOAD_BUDGET_SECONDS` = 90 秒、單一項目 `LOAD_TIMEOUT_SECONDS` = 20 秒；Max Pain 快取上限 `MAX_PAIN_MAX_AGE_SECONDS` = 4 小時。
- **重送與補發**：未確認送達的平倉決策當日內逐輪重送；盤後仍送不出的即時 `CLOSE_ALL` 改排次一交易日。排程平倉（`LONG_CALL_CLOSE`）只有確認送達才改狀態：`push_engine_p0_risk` 頻道關閉時不送卡、排程列維持 `PENDING`／`REMINDED`，重開後補發。逾期（執行日早於今日、部位仍在登記中）者每日嘗試補發 P0，**不設回看天數上限**；排定的執行卡送出前查無部位時不立即取消：須在不同輪次連續 `ABSENT_SYNCS_TO_CLOSE` = 2 次確認不存在（同一輪內重試不重複計數、讀取失敗或無法確認不算），期間排程保持未結案並重試；合約重新出現即送卡，過了執行窗仍未結案者走逾期補發。未確認送達的分批止盈決策同樣須連續 2 次讀到口數減少才放棄重送，首次讀到時該輪不送。狀態列因連續確認不存在而結案時（盤中同步與盤後驗證皆然），先取消該合約所有未結案排程（含今日與未來），取消失敗則不結案、下一輪重試，避免舊指示套到重新登記的部位。
- **頻道關閉時的全數平倉出場卡（使用者定案：重開後補發）**：本模組部位的 `CLOSE_ALL` 出場卡（盤中或盤後驗證觸發）因 `push_engine_p0_risk` 關閉而未送出時，把原觸發時間、原因與是否排次日記於狀態列（`close_all_pending_at`／`close_all_pending_reason`／`close_all_pending_next_round`，保留首次；跨重啟）。重開後由正規時段的出場階段補發（去重鍵 `push_live_long_call_deferred_{user_id}_{contract}_{日期}`），卡上標示原觸發時間與原因；只有觸發當日補發時保留「次一交易日首輪窗執行」，之後一律為即時全數平倉，原排程型另註明「原排程已逾期，請立即全數平倉，不會再發排程執行卡」、理由中的排程用語改為「立即」，該合約所有未結案排程一併記為 `EXECUTED`。同一 `CARD` 部位仍登記才送；今日首輪窗內仍有排程、或今日已送出其他全數平倉卡時不另發；補發卡涵蓋同日新觸發的任何出場卡（含分批止盈，且不再排程）與已到期的排程（記為 `EXECUTED`）。任何全數平倉指示送達即清除待補發紀錄並起算每日提醒；部位確認移除（結案）即取消。開關、去重鍵、部位或狀態表讀取失敗時不送、不改紀錄。分批止盈不補發。
- **平倉指示後的每日提醒（使用者定案）**：只有本模組部位（`source = CARD`）的全數平倉指示（即時出場卡、排程執行卡、逾期補發卡、頻道重開補發卡）確認送達後，記於狀態列（`close_all_sent_date`／`close_all_reason`，保留首次）。同一合約仍在登記中時，自次一交易日起每個交易日於正規時段發一張 P0「部位仍在登記中」（附送出日與原因），直到以 `/remove_trade` 移除登記（連續 2 次成功同步確認不存在即結案；單次讀不到只略過、不清除）。重新登記建立新狀態列，提醒歸零。排程版出場卡（「請於次一交易日執行」）與分批止盈不起算；對應到 `OBSERVED` 列的排程送達後直接記為 `EXECUTED`，不起算。同一合約同日已送出其他全數平倉卡、或首輪窗內仍有今日排程時不另發。本日出場評估尚未輪到該合約時先等下一輪。
- **無法判定**：盤中 `UNKNOWN` 不推播。盤後驗證最後一輪仍缺權利金報價、收盤價、失效線或 DTE 的合約，彙整成每人每日一張 P2；部位讀取失敗時同樣通知已知有部位的使用者。只缺 CallWall 或 Max Pain 不列入。
- **賣出 Call 警示**：同標的登記有賣出 Call 時，出場卡提示先平賣出 Call。

---

## 4. 關鍵具名常數與物理約束

### 4.1 Long Call 衛星模組專屬常數（均為 `PRE_CALIBRATION`）

| 常數名稱 | 數值 / 門檻 | 單位 / 型別 | 決策代號與物理意涵 | 程式碼檔案路徑 |
| :--- | :--- | :--- | :--- | :--- |
| `LONG_CALL_VTS_MAX` | `1.0`（引用 `REGIME_C_MIN_VTS_EXCLUSIVE`） | `float`（比率） | `D-S6-2`：VTS $\le 1.00$ 才可開倉（$> 1.00$ 期限倒掛封鎖） | `nexus_core/market_analysis/push_engine/long_call_gate.py` |
| `LONG_CALL_HY_STALE_DAYS` | `5` | `int`（日曆天） | `D-S6-1`：HY OAS 節流閥 `last_fred_date` 逾 5 天視為不可用 | `nexus_core/market_analysis/push_engine/long_call_gate.py` |
| `LONG_CALL_MDD_YELLOW_STATES` | `{"YELLOW_COOLDOWN", "RED_LOCKOUT"}` | `frozenset[str]` | `D-S6-12`：MDD 黃／紅燈封鎖狀態集（僅 `NORMAL` 放行） | `nexus_core/market_analysis/push_engine/long_call_gate.py` |
| `LONG_CALL_FULL_PER_TRADE_PCT_NAV` | `2.0` | `float`（% NAV） | `D-S6-2`：FULL＋擴張版（積極模式）單筆權利金上限 | `nexus_core/market_analysis/push_engine/long_call_gate.py` |
| `LONG_CALL_FULL_TOTAL_PCT_NAV` | `3.0` | `float`（% NAV） | `D-S6-2`：FULL＋擴張版（積極模式）總槽位上限 | `nexus_core/market_analysis/push_engine/long_call_gate.py` |
| `LONG_CALL_FULL_MAX_POSITIONS` | `2` | `int`（檔數） | `D-S6-2`：FULL＋擴張版（積極模式）最多同時持有檔數 | `nexus_core/market_analysis/push_engine/long_call_gate.py` |
| `LONG_CALL_HALF_PER_TRADE_PCT_NAV` | `1.0` | `float`（% NAV） | `D-S6-2`：HALF 或 FULL＋基準版（保守模式）單筆上限 | `nexus_core/market_analysis/push_engine/long_call_gate.py` |
| `LONG_CALL_HALF_TOTAL_PCT_NAV` | `1.5` | `float`（% NAV） | `D-S6-2`：HALF 或 FULL＋基準版（保守模式）總槽位上限 | `nexus_core/market_analysis/push_engine/long_call_gate.py` |
| `LONG_CALL_HALF_MAX_POSITIONS` | `1` | `int`（檔數） | `D-S6-2`：HALF 或 FULL＋基準版（保守模式）最多檔數 | `nexus_core/market_analysis/push_engine/long_call_gate.py` |
| `LONG_CALL_IVR_MAX_EXCLUSIVE` | `60.0` | `float`（IVR） | `D-S6-6/7/8`：IVR 嚴格小於 60 才放行（$\ge 60$ 權利金過貴） | `nexus_core/market_analysis/push_engine/long_call_gate.py` |
| `LONG_CALL_SKEW_MAX_PERCENTILE` | `85.0`（引用 `SKEW_DIVERGENCE_HIGH_PERCENTILE`） | `float`（百分位） | `D-S6-6/7/8`：Skew 百分位 $\le 85$ 才放行 | `nexus_core/market_analysis/push_engine/long_call_gate.py` |
| `LONG_CALL_SKEW_DIVERGENCE_PERCENTILE` | `90.0`（引用 `SKEW_HIGH_DEFENSE_PERCENTILE`） | `float`（百分位） | `D-S6-6/7/8`：Skew $> 90$ 標註「結構背離」並封鎖 | `nexus_core/market_analysis/push_engine/long_call_gate.py` |
| `LONG_CALL_EARNINGS_BLOCK_DAYS` | `14` | `int`（日曆天） | `D-S6-6/7`：距財報 0–14 日曆天封鎖 | `nexus_core/market_analysis/push_engine/long_call_gate.py` |
| `LONG_CALL_GAP_UP_PCT` | `8.0` | `float`（%） | `D-S6-6/7/8`：當日漲幅 $> +8.0\%$ 啟動貼牆／釘住檢查 | `nexus_core/market_analysis/push_engine/long_call_gate.py` |
| `LONG_CALL_WALL_MIN_ROOM_PCT` | `1.5` | `float`（%） | `D-S6-6/7/8`：貼近 CallWall 距離門檻（與 `CH1_WALL_MIN_ROOM_PCT` 同值） | `nexus_core/market_analysis/push_engine/long_call_gate.py` |
| `LONG_CALL_ENTRY_WINDOW_ET` | `(10:45, 11:15)`（取自 `clock.LONG_CALL_ENTRY_ET_WINDOW`） | `tuple[time, time]`（ET） | `D-S6-4`（已定案：靜默防火牆通道例外）：進場視窗（冬令 23:45–00:15／夏令 22:45–23:15 UTC+8） | `nexus_core/market_analysis/push_engine/long_call_gate.py` |
| `LONG_CALL_DTE_MIN` | `60` | `int`（日曆天） | `D-S6-9`：推薦新倉最小 DTE（含端點） | `nexus_core/market_analysis/push_engine/long_call_contract_screen.py` |
| `LONG_CALL_DTE_MAX` | `120` | `int`（日曆天） | `D-S6-9`：推薦新倉最大 DTE（含端點） | `nexus_core/market_analysis/push_engine/long_call_contract_screen.py` |
| `LONG_CALL_DTE_HARD_MIN` | `45` | `int`（日曆天） | `D-S6-9`：低於此 DTE 一律淘汰（45–59 不推薦新倉） | `nexus_core/market_analysis/push_engine/long_call_contract_screen.py` |
| `LONG_CALL_DTE_TARGET` | `90` | `int`（日曆天） | `D-S6-9`：選約排序目標 DTE（次要鍵 $|\text{DTE} - 90|$） | `nexus_core/market_analysis/push_engine/long_call_contract_screen.py` |
| `LONG_CALL_BLOCKED_DTE_UNDER_45` | `"BLOCKED_DTE_UNDER_45"` | `str` | DTE $< 45$ 淘汰代碼 | `nexus_core/market_analysis/push_engine/long_call_contract_screen.py` |
| `LONG_CALL_DELTA_MIN` | `0.45` | `float`（Delta） | `D-S6-9`：一般選約最小 Delta（含端點，容差 $10^{-9}$） | `nexus_core/market_analysis/push_engine/long_call_contract_screen.py` |
| `LONG_CALL_DELTA_MAX` | `0.65` | `float`（Delta） | `D-S6-9`：一般選約最大 Delta（含端點，容差 $10^{-9}$） | `nexus_core/market_analysis/push_engine/long_call_contract_screen.py` |
| `LONG_CALL_DELTA_FLOOR` | `0.30` | `float`（Delta） | `D-S6-9`：低於此值為深價外（0.30–0.45 不推薦） | `nexus_core/market_analysis/push_engine/long_call_contract_screen.py` |
| `LONG_CALL_DELTA_TARGET` | `0.55` | `float`（Delta） | `D-S6-9`：選約排序目標 Delta（主要鍵 $|\Delta - 0.55|$） | `nexus_core/market_analysis/push_engine/long_call_contract_screen.py` |
| `LONG_CALL_DEEP_OTM_EXCEPTION_MAX_PCT_NAV` | `0.25` | `float`（% NAV） | `D-S6-9`：$< 0.30\Delta$ 深價外破例之單口及總權利金上限 | `nexus_core/market_analysis/push_engine/long_call_contract_screen.py` |
| `LONG_CALL_HARD_STOP_PCT` | `-40.0` | `float`（%） | `D-S6-5`：硬停損觸發線（區間 $-40\%\text{～}-50\%$ 較早端） | `nexus_core/market_analysis/push_engine/long_call_exits.py` |
| `LONG_CALL_HARD_STOP_FLOOR_PCT` | `-50.0` | `float`（%） | `D-S6-5`：硬停損區間深端，僅用於理由標註「不得再延後」 | `nexus_core/market_analysis/push_engine/long_call_exits.py` |
| `LONG_CALL_TIME_STOP_HARD_DTE` | `21` | `int`（日曆天） | `D-S6-11`：硬時間停損，剩餘 DTE $\le 21$ 無條件全數出場 | `nexus_core/market_analysis/push_engine/long_call_exits.py` |
| `LONG_CALL_TIME_STOP_SOFT_DTE` | `30` | `int`（日曆天） | `D-S6-11`：軟時間停損上限，DTE $22\text{–}30$ 且未達標／D 動能 $\le 0$ 出場 | `nexus_core/market_analysis/push_engine/long_call_exits.py` |
| `LONG_CALL_PARTIAL_TP_PCT` | `50.0` | `float`（%） | `D-S6-14`：分批止盈觸發線（區間 $+50\%\text{～}+80\%$ 較早端，須 $\ge 2$ 口） | `nexus_core/market_analysis/push_engine/long_call_exits.py` |
| `LONG_CALL_PARTIAL_TP_UPPER_PCT` | `80.0` | `float`（%） | `D-S6-14`：分批止盈區間上端，僅作理由標註「已達 +80% 區間上端」 | `nexus_core/market_analysis/push_engine/long_call_exits.py` |
| `LONG_CALL_FULL_TP_PCT` | `100.0` | `float`（%） | `D-S6-14`：全數止盈觸發線（$+100\%$） | `nexus_core/market_analysis/push_engine/long_call_exits.py` |
| `LONG_CALL_MAX_PAIN_HOT_PREMIUM_PCT` | `15.0` | `float`（%） | `D-S6-15`：Max Pain 過熱溢價門檻（與 `MAX_PAIN_MAX_PREMIUM_PCT["CH1"]` 同值） | `nexus_core/market_analysis/push_engine/long_call_exits.py` |

### 4.2 跨模組引用之既有常數

| 常數名稱 | 數值 | 用途說明 | 來源檔案路徑 |
| :--- | :--- | :--- | :--- |
| `DAILY_CIRCUIT_BREAKER_MAX_TRADES` | `3` | 單日主動換倉總筆數（含通道 4）熔斷上限 | `nexus_core/market_analysis/push_engine/silence_gate.py` |
| `CASH_SCENARIO_NON_CH4_CAP` | `{"A": 1, "B": 2}` | 現金情境 A／B 非通道 4 單日主動換倉上限 | `nexus_core/market_analysis/push_engine/silence_gate.py` |
| `MOMENTUM_GAP_WINDOW_ET` | `10:15–11:30 ET` | 靜默防火牆動能缺口期（僅 `LONG_CALL` 通道 P1 新倉在進場窗內例外） | `nexus_core/market_analysis/push_engine/clock.py` |
| `FIRST_ROUND_EXECUTION_WINDOW_ET` | `10:00–10:15 ET` | 首輪例行限價執行期（冬令 23:00–23:15／夏令 22:00–22:15 UTC+8） | `nexus_core/market_analysis/push_engine/clock.py` |
| `REGIME_PROFILE_CONSERVATIVE.mdd_yellow_dd` | `-0.065`（`-6.5%`） | 基準版（保守模式）30D 滾動 MDD 黃燈封鎖門檻 | `nexus_core/market_analysis/regime_profile.py` |
| `REGIME_PROFILE_AGGRESSIVE.mdd_yellow_dd` | `-0.100`（`-10.0%`） | 擴張版（跑贏大盤積極模式）30D 滾動 MDD 黃燈封鎖門檻 | `nexus_core/market_analysis/regime_profile.py` |

---

## 5. 邊界條件、風控熔斷與例外處理

### 5.1 使用者原文規格 15 條落點與狀態對照

| # | 原文規格條目 | 程式落點與實作說明 | 目前狀態與決策代號 |
| :--- | :--- | :--- | :--- |
| 1 | **定位與單腿限制** | 僅單腿 `CALL`／`C`，排除 Put 與多腿；`long_call_contract_screen.py::_evaluate()` | **已接線** |
| 2 | **開放體制** | 僅 Regime A（`FULL`）與 Regime B（`HALF`）開放；`C`／`UNKNOWN` 關閉；`long_call_gate.py::evaluate_long_call_market_gate()` | **已接線**；`D-S6-2`（`PRE_CALIBRATION`） |
| 3 | **關閉紅線** | 體制 `C`／`UNKNOWN`、VTS $> 1.00$、HY OAS 🟠／🔴／不可用、逃生閥啟動或未知、MDD 黃／紅燈或回撤 $\le$ 守門黃燈線、同日長倉停損（或未知）；`long_call_gate.py` | **已接線** |
| 4 | **時間與額度防火牆** | 單日 3 筆熔斷與非通道 4 上限（情境 A=1／B=2）**已在 `long_call_gate.py::_daily_quota_blocks()` 實作**；進場窗 `is_within_long_call_entry_window` 已實作 `[10:45, 11:15)` ET | **已接線**；進場窗以靜默防火牆通道例外處理（`D-S6-4` 定案） |
| 5 | **DTE** | `60–120` 推薦；`< 45` 一律淘汰（`BLOCKED_DTE_UNDER_45`）；`45–59` 與 `> 120` 不推薦；排序貼近 `90`；`long_call_contract_screen.py` | **已接線**；`D-S6-9`（`PRE_CALIBRATION`） |
| 6 | **Delta** | `0.45–0.65` 推薦；`0.30–0.45` 與 `> 0.65` 不推薦；`< 0.30` 深價外預設淘汰，破例須 `allow_deep_otm_exception=True` 且權利金 $\le 0.25\%$ NAV 並排在一般合約之後；排序貼近 `0.55` | **已接線**（接線時深價外破例固定關閉）；`D-S6-9`（`PRE_CALIBRATION`） |
| 7 | **波動率與情緒濾網** | `IVR < 60`、Skew 百分位 $\le 85$（$> 90$ 結構背離）、距財報 `0–14` 日曆天封鎖；`long_call_gate.py::evaluate_long_call_symbol_filters()` | **已接線**；`D-S6-6`／`D-S6-7`／`D-S6-8`（`PRE_CALIBRATION`） |
| 8 | **微觀結構濾網** | 淨 GEX $> 0$（`LONG_GAMMA`）或跌深反轉（`m65 > 0` 且 `momentum_d > momentum_d_prev` 且 `momentum_d <= 0`，`REVERSAL`）；排除當日漲幅 $> +8.0\%$ 且貼近 CallWall（$\le 1.5\%$）或週選釘住雜訊者 | **已接線**；`D-S6-6`／`D-S6-7`／`D-S6-8`（`PRE_CALIBRATION`） |
| 9 | **保守額度** | `HALF` 體制或 `FULL`＋基準版（保守模式）為單筆 `1.0%` NAV、總槽位 `1.5%` NAV、最多 `1` 檔；`long_call_gate.py::caps_for_tier()` | **已接線**；`D-S6-2`（`PRE_CALIBRATION`） |
| 10 | **積極額度** | `FULL` 體制（Regime A）＋擴張版（跑贏大盤積極模式）為單筆 `2.0%` NAV、總槽位 `3.0%` NAV、最多 `2` 檔；`long_call_gate.py::caps_for_tier()` | **已接線**；`D-S6-2`（`PRE_CALIBRATION`） |
| 11 | **資金來源與保證金** | 只使用純帳上可用現金 `cash`，不假設賣出 BOXX、不動用融資／保證金；`long_call_gate.py::evaluate_long_call_budget()` | **已接線**（可用現金＝現金 − Put 擔保金，且僅現金情境 B） |
| 12 | **禁止攤平** | 同標的已有 Long Call 且權利金損益 $< 0$ 或未知，禁止加碼（`evaluate_long_call_symbol_filters`）與 Roll Down（`long_call_exits.py::is_add_or_roll_down_allowed()`） | **已接線**（接線時同標的已持有即不出卡，不做第 2 批） |
| 13 | **硬停損（次日首輪窗）** | 權利金虧損 $\le -40\%$（$-50\%$ 標註不得再延後）或正股 RTH 收盤 $<$ 失效線 $\to$ `CLOSE_ALL` 並排入次交易日首輪窗（`10:00–10:15 ET`）；`long_call_exits.py` | **已接線**；`D-S6-5`（`PRE_CALIBRATION`） |
| 14 | **時間停損** | 剩餘 `DTE <= 21` 無條件全數出場；`21 < DTE <= 30` 且未達 `+50%` 或 D 動能 $\le 0$ 亦全數出場；`long_call_exits.py::_time_stop()` | **已接線**；`D-S6-11`（`PRE_CALIBRATION`） |
| 15 | **分批止盈／全數止盈** | 獲利 $\ge +50\%$（$+80\%$ 標註上端）且 $\ge 2$ 口平一半；$\ge +100\%$、正股觸及 CallWall 或 Max Pain 溢價 $\ge +15\%$ 全數出場；`long_call_exits.py::_partial_tp()`、`_full_tp()` | **已接線**；`D-S6-14`／`D-S6-15`（`PRE_CALIBRATION`） |

### 5.2 邊界條件與 Fail-Closed 原則

1. **全輸入清洗**：`None`、`bool`（在 Python 中為 `int` 子類別）、`NaN`、`+inf`、`-inf` 在三個模組皆被 `_valid_num`／`_finite`／`_valid` 嚴格拒絕，不當 `0` 也不放行。`HyOasState.last_fred_date` 若為 `datetime`（為 `date` 子類別）會被顯式拒絕，避免與 `date` 混淆。
2. **不短路收集理由**：`evaluate_long_call_market_gate`、`evaluate_long_call_symbol_filters` 與 `evaluate_long_call_exit` 皆跑完所有檢核並彙整全部理由，便於後續乾跑稽核診斷。
3. **出場規則的不可判定隔離**：在 `evaluate_long_call_exit` 中，若單一規則所需輸入缺失（例如 `max_pain` 為 `None` 或 `mark_premium` 缺失），該規則回傳 `fired = None`（「不可判定」），**不會壓制其他已確定觸發的規則**（例如若硬停損或 CallWall 已確定觸發 `CLOSE_ALL`，整體仍採 `CLOSE_ALL`）；僅當沒有任何規則確定觸發、而至少有一條規則不可判定時，整體動作回傳 `UNKNOWN`。
4. **深價外破例的雙重約束**：`screen_long_call_candidates` 在 `allow_deep_otm_exception=True` 下，若 `nav` 缺值或 $\le 0$，破例不成立；若單口權利金大於 $0.25\% \times \text{NAV}$，亦不成立。即使破例入選，排序鍵首項為 `1`（一般合約為 `0`），保證永遠排在所有一般合格合約之後。
5. **軟時間停損之 D 動能缺值處理**：當 `21 < DTE <= 30` 且 `d_momentum` 缺值時，若已知 `pnl < +50%` 仍確定觸發 `CLOSE_ALL`（附註「以未達標單獨判定」）；若 `pnl >= +50%` 且無其他規則觸發，則該規則回傳 `HOLD` 並附註說明，不會誤發 `UNKNOWN`。

### 5.3 衝突、定案事項與既有規格對照

| 項目 | 衝突／定案內容與差異說明 | 證據檔案路徑 |
| :--- | :--- | :--- |
| **進場窗與動能缺口期（`D-S6-4`，已定案）** | `[10:45, 11:15)` ET 落在 `MOMENTUM_GAP_WINDOW_ET`（`10:15–11:30 ET`）內，靜默防火牆僅對 `LONG_CALL` 通道的 P1 新倉開例外；該通道新倉在窗外一律禁止。出場排程窗沿用 `FIRST_ROUND_EXECUTION_WINDOW_ET`（`10:00–10:15 ET`）。 | `nexus_core/market_analysis/push_engine/silence_gate.py`、`clock.py` |
| **HY OAS 閘門沿用節流閥層級** | Long Call 不再使用自有的 400／500 bps 級距，改用 [`01_macro_escape_top_matrix.md`](../macro_sentiment/01_macro_escape_top_matrix.md) 節流閥的生效層級（見 §2.1）；`/market` 面板的顯示色階不影響本閘門。 | `nexus_core/market_analysis/hy_oas_throttle.py`、`long_call_gate.py` |
| **第 2 批進場（使用者定案：不做）** | 原文規格要求分兩批進場；只做第 1 批，同標的已持有即不出卡。 | `nexus_core/cogs/trading/push_engine_long_call.py` |
| **現金情境非通道 4 上限差異** | `long_call_gate.py` 共用 `silence_gate.py` 之 `CASH_SCENARIO_NON_CH4_CAP`（`A: 1`、`B: 2`）與 `DAILY_CIRCUIT_BREAKER_MAX_TRADES = 3`（**已在 gate leaf 實作**）。接線端另要求現金情境必須為 B。差別在於 `silence_gate.py` 對 `cash_scenario=None` 按情境 A 放行，而 Long Call 閘門對 `cash_scenario` 缺值採 fail-closed 直接封鎖。 | `nexus_core/market_analysis/push_engine/silence_gate.py`、`long_call_gate.py` |
| **MDD 門檻與額度隨 `guard_profile` 連動** | `long_call_gate.py` 依 `guard_profile` 決定兩件事：(1) `_mdd_blocks` 採用 `guard_profile.mdd_yellow_dd`（基準版 `-6.5%`／擴張版 `-10.0%`）；(2) `caps_for_tier` 僅在 `FULL` 且為擴張版（跑贏大盤積極模式）時給予 `2.0% / 3.0% / 2 檔`，保守模式或 `HALF` 一律為 `1.0% / 1.5% / 1 檔`。 | `nexus_core/market_analysis/regime_profile.py`、`long_call_gate.py` |
| **Max Pain 30% 斷路與「痛點嚴重過熱」** | 斷路器觸發（以及降級、過期快取）時接線端把 Max Pain 視為缺值：進場不出卡；持倉中該規則只標「不可判定」，不壓制其他已觸發規則（見 [預期波幅與最大痛點規格](../valuation_pricing/02_expected_move_and_max_pain.md) §5.1.1）。 | `nexus_core/cogs/trading/push_engine_long_call.py`、`long_call_exits.py` |
| **持倉資料與狀態表** | 部位讀自 `assets` 表 `context_type = 'TRADE'`（`get_trade_positions_strict`）；出卡與部位狀態（含失效線、分批日）另存 `push_engine_long_call_state`（遷移 `v122`；平倉指示送達日與原因為 `v123`）。 | `nexus_core/database/portfolio.py`、`long_call_state.py` |

### 5.4 限制

**出場範圍限制**

- 推播引擎盤中掃描開關關閉時沒有任何出場卡（含盤後驗證、排程提醒／執行、逾期補發與每日未平倉提醒）。
- `push_engine_p0_risk` 頻道關閉期間收不到任何 P0。排程平倉與平倉指示後的每日提醒在重開後補上；但**即時出場卡與排程版出場卡本身不重送**：盤中停損等須條件在重開後仍成立才會再發，且因即時卡從未送達，也不會起算每日提醒。
- 關閉 `push_engine_p2_watch` 頻道會丟掉無卡部位的每日提醒與出場無法判定彙整。
- 出場標記價優先取即時資料，但盤中仍約每 30 分鐘才評估一次，硬停損與止盈最多約晚一個評估週期；即時抓取失敗而回退 edge 快照時，該次價格另可能落後至多 30 分鐘（卡片不標示來源）。兩者皆失敗，或即時報價單邊／交叉時，該輪沒有標記價，以權利金為準的規則不可判定。
- 每日提醒只針對收過全數平倉指示的本模組部位；無卡部位只有 P2 提醒。移除登記後若在兩次成功同步之前又登記回同一合約，視為同一部位、提醒不歸零。
- 送達紀錄寫入失敗時當日逐輪重試；若期間重啟且規則不再成立，即時出場卡的紀錄可能補不回，該次不會起算每日提醒（排程列則保持未結案、照常補發）。
- 每日提醒之後，當日若有規則新觸發，仍會另發出場卡。
- 出場規則不看財報日，跨財報持倉不會因此收到任何卡片。
- 只涵蓋已登記的 `CALL` 部位：未登記的部位看不到；避險類別、Put 不在範圍；賣出 Call 只作警示。
- 無卡部位（含超過待登記期才登記者）沒有失效線且不補算，結構失效規則不可判定，只收 P2 提醒，並且持有期間每日都會列在盤後的無法判定彙整 P2。
- 結構失效只在盤後驗證視窗以收盤價判定；出場不在延長時段或隔夜評估。
- 部分平倉後再加買時，「是否已分批」以最初口數比較（初始口數不更新）。
- 未確認送達的重送決策、缺席計數僅存記憶體，重啟即重置。

**進場限制**

- 財報日未知一律不出卡，因此沒有財報的 ETF 永遠不會出卡。
- 期權鏈可能取自 edge 快照（上限 30 分鐘），卡片限價（ask）可能最多落後約 30 分鐘，下單前請自行核對報價。
- 只有情境 B、只做第 1 批、僅評估自選清單；半日市與總經黑窗不出卡。
- 進場卡走 `push_engine_p1_entry`，該頻道由所有 P1 進場卡共用，關閉會一併關掉 Long Call；頻道關閉時該標的當日定案。
- 未提供深價外破例（`allow_deep_otm_exception` 固定 `False`）。

---

## 6. 核心程式碼檔案路徑關聯

- `nexus_core/market_analysis/push_engine/long_call_gate.py`：`resolve_long_call_hy_tier()`、`caps_for_tier()`、`evaluate_long_call_market_gate()`、`evaluate_long_call_budget()`、`evaluate_long_call_symbol_filters()`、`is_within_long_call_entry_window()`（市況閘門、額度、標的濾網與進場窗純函式 leaf）。
- `nexus_core/market_analysis/push_engine/long_call_contract_screen.py`：`screen_long_call_candidates()`、`LongCallCandidate`、`LongCallPick`、`LongCallScreenResult`（單腿 Call 選約篩選、深價外破例、排序與口數計算純函式 leaf）。
- `nexus_core/market_analysis/push_engine/long_call_exits.py`：`premium_pnl_pct()`、`is_add_or_roll_down_allowed()`、`evaluate_long_call_exit()`、`next_first_round_window()`、`LongCallPositionInputs`、`LongCallExitDecision`（持倉出場規則與次日首輪執行窗計算純函式 leaf）。
- `nexus_core/market_analysis/push_engine/clock.py`：`MOMENTUM_GAP_WINDOW_ET`、`FIRST_ROUND_EXECUTION_WINDOW_ET`、`LONG_CALL_ENTRY_ET_WINDOW`、`to_et()`。
- `nexus_core/market_analysis/push_engine/silence_gate.py`：`CASH_SCENARIO_NON_CH4_CAP`、`DAILY_CIRCUIT_BREAKER_MAX_TRADES`、`non_ch4_cap()`、`LONG_CALL_CHANNEL`、`evaluate_silence_gate()`。
- `nexus_core/market_analysis/push_engine/router.py`：`REGIME_C_MIN_VTS_EXCLUSIVE`、`Regime`。
- `nexus_core/market_analysis/regime_profile.py`：`REGIME_PROFILE_CONSERVATIVE`、`REGIME_PROFILE_AGGRESSIVE`、`RegimeRiskProfile`。
- `nexus_core/market_analysis/mdd_guard.py`：`STATE_NORMAL`、`STATE_YELLOW`、`STATE_RED`。
- `nexus_core/market_analysis/sentiment/skew_taxonomy.py`：`SKEW_DIVERGENCE_HIGH_PERCENTILE`、`SKEW_HIGH_DEFENSE_PERCENTILE`。
- `nexus_core/market_analysis/sentiment/max_pain.py`：`get_unified_max_pain()`（30% 斷路器、`circuit_breaker_triggered`、`breaker_deviation_pct`）。
- `nexus_core/market_analysis/hy_oas_throttle.py`：`HyOasState`、`effective_throttle_tier()`（HY OAS 節流閥層級）。
- `nexus_core/market_analysis/push_engine/dte5_wall.py`：DTE $\ge 5$ CallWall 純函式（經 `services/dte5_wall_service.py::load_entry_call_wall()` 取得後傳入選約篩選）。
- `nexus_core/database/portfolio.py`：`get_trade_positions_strict()`（期權持倉來源）。
- `nexus_core/tests/unit/test_long_call_gate.py`、`nexus_core/tests/unit/test_long_call_contract_screen.py`、`nexus_core/tests/unit/test_long_call_exits.py`：三個 leaf 模組的單元測試。
- `nexus_core/cogs/trading/push_engine_long_call.py`：`LongCallPhase`（`run_entry()`、`run_exits()`、`run_verify()`、`deliver_action()`）進出場接線。
- `nexus_core/services/long_call_inputs_service.py`：`group_long_calls()`、`resolve_invalidation()`、`classify_overhead_swamp()`、`load_entry_candidates()`、`load_contract_mark()`、`load_ivr()`、`load_daily_momentum_pair()`。
- `nexus_core/market_analysis/push_engine/long_call_cards.py`：進場、出場、排程與無法判定彙整卡。
- `nexus_core/database/long_call_state.py`、`nexus_core/database/migrations/v122_add_push_engine_long_call_state.py`、`v123_add_long_call_close_all_sent.py`：狀態表。
- `nexus_core/tests/unit/test_push_engine_long_call_entry.py`、`test_push_engine_long_call_exits.py`、`test_long_call_cards.py`、`test_long_call_inputs_service.py`、`test_long_call_state.py`。
