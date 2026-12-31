# Long Call 衛星模組技術規格書

> 狀態：**目前未接線、無推播**（第一波純函式 leaf 與單元測試已合併；沒有背景排程、沒有 Discord 推播、沒有 `push_engine_dry_run_log` 乾跑紀錄，亦不影響任何既有推播引擎頻道或 `/x` 面板）。第二波（乾跑接線，旗標預設關閉）與第三波（實推）待使用者決策與校準後啟動。
>
> 本規格收錄的數值常數均標示 `PRE_CALIBRATION`，對應使用者決策代號 `D-S6-x` 之建議預設值；實際執行邏輯以第一波合併之三個純函式 leaf（`long_call_gate.py`、`long_call_contract_screen.py`、`long_call_exits.py`）為準。

---

## 1. 核心哲學與適用市場環境

### 1.1 核心定位與設計邊界

Long Call 衛星模組是建立於 [推播引擎 v2.2](11_push_engine_v22.md) 體制框架之上的**純買方單腿選擇權衛星策略**。與推播引擎既有現股通道（通道 1／2／3／4）相比，本模組定位如下：

1. **僅限單腿買進買權（Long Call）**：只做單腿 `CALL`（`opt_type` 僅接受 `"CALL"` 或 `"C"`），嚴禁買權／賣權多腿價差、嚴禁 Put，亦不得作為現股零股替代方案而繞過體制或現金限制。
2. **純帳上現金支應、禁止融資與假設變現**：買進權利金嚴格受可用帳上現金（`cash`）上限約束，不假設可賣出 `BOXX` 換現，亦不動用保證金或槓桿。
3. **純函式、嚴格 Fail-Closed 架構**：三個 leaf 模組均不做 I/O、不讀寫資料庫、不連網、不呼叫 `now()` 或 `today()`（時間與狀態一律由呼叫端顯式注入）。所有輸入遇 `None`、`NaN`、`±inf` 或 `bool` 一律視為無效——缺值永遠不當 `0`、未知永遠不放行；帶時區時間若為 naive `datetime` 一律拋出 `ValueError`。

### 1.2 適用市場環境與雙軌額度分級

本模組複用推播引擎第二層體制路由器（`router.py`）的體制定義（`A`／`B`／`C`／`UNKNOWN`），但加上信用利差（HY OAS）節流閥層級、極端防禦逃生閥與日內額度防火牆，並依 `guard_profile`（`regime_profile.py`）連動額度檔位與 MDD 黃燈門檻：

| 體制狀態 | `guard_profile` 模式 | 閘門檔位（`Tier`） | 單筆上限（% NAV） | 總槽位上限（% NAV） | 最多同時持有檔數 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Regime A**（現貨 $\ge$ Gamma Flip） | 擴張版（跑贏大盤積極模式，`AGGRESSIVE`） | `FULL` | `2.0%` | `3.0%` | `2` 檔 |
| **Regime A**（現貨 $\ge$ Gamma Flip） | 基準版（保守模式，`CONSERVATIVE` 或未知） | `FULL` | `1.0%` | `1.5%` | `1` 檔 |
| **Regime B**（現貨 $<$ Gamma Flip，未達體制 C） | 基準版或擴張版 | `HALF` | `1.0%` | `1.5%` | `1` 檔 |
| **Regime A／B** 且 HY OAS 🟡 `CAUTION` | 任意 | `HALF` | `1.0%` | `1.5%` | `1` 檔 |
| HY OAS 🟠 `REDUCE`／🔴 `SYSTEMIC`／不可用，或逃生閥啟動／未知 | 任意 | `CLOSED` | `0%`（無額度） | `0%`（無額度） | `0` 檔 |
| **Regime C**（深層破位三重硬鎖）或 **UNKNOWN** | 任意 | `CLOSED` | `0%`（無額度） | `0%`（無額度） | `0` 檔 |

---

## 2. 數學模型與量化推導

### 2.1 市況閘門、HY OAS 層級與逃生閥

HY OAS 不另設 bps 級距，一律沿用 [節流閥狀態機](../macro_sentiment/01_macro_escape_top_matrix.md) 的生效層級 `effective_throttle_tier(effective_tier, hysteresis_locked)`（`hy_oas_throttle.py`；🟢 卻遲滯鎖定視為 `REDUCE`）。`resolve_long_call_hy_tier` 在下列情形回傳不可用（`None`）：狀態缺值、`data_available = False`、層級或鎖定旗標非法、從未觀測，或觀測日 $d_{\text{obs}}$（`last_fred_date`）相對當日美東日期的年齡 $\Delta d < 0 \;\lor\; \Delta d > 5$。

| 生效層級 | 閘門結果 |
| :--- | :--- |
| 🟢 `NORMAL` | 依體制：A → `FULL`、B → `HALF` |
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

> **解讀待使用者確認**：原文規格寫「履約價 `<=` 負 Gamma 泥淖 / `DTE >= 5 CallWall`」，本實作取兩者較低者 $\min(W_5,\; M_{\text{neg}})$；此為實作解讀，尚未經使用者確認。
>
> **接線注意**：`index_microstructure.find_overhead_negative_gex_swamp` 對「沒有泥淖」與「缺資料」（空的 GEX 分布或現價 $\le 0$）都回傳 `(0.0, 0.0)`。呼叫端必須自行區分：缺資料傳 `has_overhead_neg_gamma_swamp = None`；確定沒有泥淖傳 `False` 且 `neg_gamma_swamp_strike = None`。另外該函式回傳的是現價上方負 GEX **最深**（絕對值最大）的履約價，不是距現價最近的一個。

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

### 3.1 進場篩選與建議流程（純函式管線，目前未接線）

```mermaid
flowchart TD
    Start(["盤中評估觸發（尚未接線）"]) --> EntryWin{"is_within_long_call_entry_window<br/>10:45–11:15 ET？<br/>（D-S6-4 待決策衝突）"}
    EntryWin -- 否 --> EndSkip(["不評估進場"])
    EntryWin -- 是 --> MktGate["evaluate_long_call_market_gate<br/>體制／VTS≤1.00／HY OAS 🟢🟡／逃生閥未啟動／MDD正常／無同日停損／單日額度"]

    MktGate -- "紅線任一成立 → CLOSED" --> EndClosed(["封鎖新倉並回報全部理由"])
    MktGate -- "Regime B 或 HY 🟡 → HALF (1.0%/1.5%/1檔)" --> SymFilter
    MktGate -- "Regime A 且 HY 🟢 → FULL<br/>(積極 2.0%/3.0%/2檔；保守 1.0%/1.5%/1檔)" --> SymFilter

    SymFilter["evaluate_long_call_symbol_filters<br/>IVR<60、Skew≤85、財報>14d、<br/>淨GEX>0或跌深反轉、排除+8%貼牆/釘住、禁攤平"]
    SymFilter -- "任一不符 → passed=False" --> EndVeto(["標的濾網否決"])
    SymFilter -- "通過 → LONG_GAMMA / REVERSAL" --> Screen

    Screen["screen_long_call_candidates<br/>單腿Call、DTE 60–120（<45淘汰）、<br/>履約價≤DTE≥5牆／負Gamma泥淖、<br/>Delta 0.45–0.65（<0.30破例≤0.25% NAV）"]
    Screen -- "無合格合約" --> EndNoOpt(["無推薦合約"])
    Screen -- "排序取 best" --> Budget

    Budget["evaluate_long_call_budget<br/>單筆上限、總槽位剩餘、檔數上限、<br/>純帳上現金（不賣BOXX）"]
    Budget -- "allowed=False" --> EndNoCap(["額度或現金不足，不放行"])
    Budget -- "allowed=True" --> Card(["產出 Long Call 建議卡<br/>（第二波乾跑／第三波實推待接線）"])
```

### 3.2 持倉出場與次日首輪窗排程流程（純函式規則，目前未接線）

```mermaid
flowchart TD
    Pos(["持有 Long Call 部位<br/>（擬讀既有 portfolio/assets TRADE，不建 v108）"]) --> AddCheck{"擬加碼或 Roll Down？"}
    AddCheck -- "PnL < 0 或未知" --> BlockAdd(["is_add_or_roll_down_allowed=False<br/>嚴禁攤平與 Roll Down"])
    AddCheck -- "檢核現有持倉出場" --> EvalExit["evaluate_long_call_exit<br/>逐條評估六大規則（缺值回不可判定，不壓制已觸發者）"]

    EvalExit --> R1["1. 硬停損：PnL ≤ −40%（≤ −50% 註記不得延後）<br/>→ CLOSE_ALL + schedule_next_first_round=True"]
    EvalExit --> R2["2. 結構失效：RTH 收盤 < 失效線<br/>→ CLOSE_ALL + schedule_next_first_round=True"]
    EvalExit --> R3["3. 時間停損：DTE ≤ 21 無條件 CLOSE_ALL；<br/>21 < DTE ≤ 30 且 (D動能 ≤ 0 或 PnL < +50%) → CLOSE_ALL"]
    EvalExit --> R4["4. 分批止盈：PnL ≥ +50%（+80% 註記上端）<br/>且未分批且 ≥ 2 口 → CLOSE_HALF (平 contracts//2)"]
    EvalExit --> R5["5. 全數止盈：PnL ≥ +100%、或現價 ≥ CallWall、<br/>或 Max Pain 溢價 ≥ +15% → CLOSE_ALL"]

    R1 & R2 & R3 & R4 & R5 --> Aggregate{"聚合最高嚴重度動作<br/>CLOSE_ALL > CLOSE_HALF"}
    Aggregate -- "有確定觸發（CLOSE_ALL / CLOSE_HALF）" --> NextWin{"schedule_next_first_round？"}
    NextWin -- True --> FirstRound["next_first_round_window<br/>排入次交易日 10:00–10:15 ET 首輪執行窗"]
    NextWin -- False --> Immediate["產出即時出場建議（待接線）"]
    Aggregate -- "無觸發但有規則缺值" --> UnknownAct(["action = UNKNOWN（列出不可判定理由）"])
    Aggregate -- "全數正常" --> HoldAct(["action = HOLD（續抱）"])
```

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
| `LONG_CALL_ENTRY_WINDOW_ET` | `(10:45, 11:15)` | `tuple[time, time]`（ET） | `D-S6-4`（待決策）：進場視窗（冬令 23:45–00:15／夏令 22:45–23:15 UTC+8） | `nexus_core/market_analysis/push_engine/long_call_gate.py` |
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
| `MOMENTUM_GAP_WINDOW_ET` | `10:15–11:30 ET` | 靜默防火牆動能缺口期（與 `LONG_CALL_ENTRY_WINDOW_ET` 衝突） | `nexus_core/market_analysis/push_engine/clock.py` |
| `FIRST_ROUND_EXECUTION_WINDOW_ET` | `10:00–10:15 ET` | 首輪例行限價執行期（冬令 23:00–23:15／夏令 22:00–22:15 UTC+8） | `nexus_core/market_analysis/push_engine/clock.py` |
| `REGIME_PROFILE_CONSERVATIVE.mdd_yellow_dd` | `-0.065`（`-6.5%`） | 基準版（保守模式）30D 滾動 MDD 黃燈封鎖門檻 | `nexus_core/market_analysis/regime_profile.py` |
| `REGIME_PROFILE_AGGRESSIVE.mdd_yellow_dd` | `-0.100`（`-10.0%`） | 擴張版（跑贏大盤積極模式）30D 滾動 MDD 黃燈封鎖門檻 | `nexus_core/market_analysis/regime_profile.py` |

---

## 5. 邊界條件、風控熔斷與例外處理

### 5.1 使用者原文規格 15 條落點與狀態對照

| # | 原文規格條目 | 程式落點與實作說明 | 目前狀態與決策代號 |
| :--- | :--- | :--- | :--- |
| 1 | **定位與單腿限制** | 僅單腿 `CALL`／`C`，排除 Put 與多腿；`long_call_contract_screen.py::_evaluate()` | **已實作（leaf）**；排程／推播**待接線** |
| 2 | **開放體制** | 僅 Regime A（`FULL`）與 Regime B（`HALF`）開放；`C`／`UNKNOWN` 關閉；`long_call_gate.py::evaluate_long_call_market_gate()` | **已實作（leaf）**；`D-S6-2`（`PRE_CALIBRATION`） |
| 3 | **關閉紅線** | 體制 `C`／`UNKNOWN`、VTS $> 1.00$、HY OAS 🟠／🔴／不可用、逃生閥啟動或未知、MDD 黃／紅燈或回撤 $\le$ 守門黃燈線、同日長倉停損（或未知）；`long_call_gate.py` | **已實作（leaf）**；排程／推播**待接線** |
| 4 | **時間與額度防火牆** | 單日 3 筆熔斷與非通道 4 上限（情境 A=1／B=2）**已在 `long_call_gate.py::_daily_quota_blocks()` 實作**；進場窗 `is_within_long_call_entry_window` 已實作 `[10:45, 11:15)` ET | 額度**已實作（leaf）**；進場窗與 `MOMENTUM_GAP_WINDOW_ET` 衝突**待接線／待決策 `D-S6-4`** |
| 5 | **DTE** | `60–120` 推薦；`< 45` 一律淘汰（`BLOCKED_DTE_UNDER_45`）；`45–59` 與 `> 120` 不推薦；排序貼近 `90`；`long_call_contract_screen.py` | **已實作（leaf）**；**待決策 `D-S6-9`**（`PRE_CALIBRATION`） |
| 6 | **Delta** | `0.45–0.65` 推薦；`0.30–0.45` 與 `> 0.65` 不推薦；`< 0.30` 深價外預設淘汰，破例須 `allow_deep_otm_exception=True` 且權利金 $\le 0.25\%$ NAV 並排在一般合約之後；排序貼近 `0.55` | **已實作（leaf）**；**待決策 `D-S6-9`**（`PRE_CALIBRATION`） |
| 7 | **波動率與情緒濾網** | `IVR < 60`、Skew 百分位 $\le 85$（$> 90$ 結構背離）、距財報 `0–14` 日曆天封鎖；`long_call_gate.py::evaluate_long_call_symbol_filters()` | **已實作（leaf）**；**待決策 `D-S6-6`／`D-S6-7`／`D-S6-8`** |
| 8 | **微觀結構濾網** | 淨 GEX $> 0$（`LONG_GAMMA`）或跌深反轉（`m65 > 0` 且 `momentum_d > momentum_d_prev` 且 `momentum_d <= 0`，`REVERSAL`）；排除當日漲幅 $> +8.0\%$ 且貼近 CallWall（$\le 1.5\%$）或週選釘住雜訊者 | **已實作（leaf）**；**待決策 `D-S6-6`／`D-S6-7`／`D-S6-8`** |
| 9 | **保守額度** | `HALF` 體制或 `FULL`＋基準版（保守模式）為單筆 `1.0%` NAV、總槽位 `1.5%` NAV、最多 `1` 檔；`long_call_gate.py::caps_for_tier()` | **已實作（leaf）**；**待決策 `D-S6-2`**（`PRE_CALIBRATION`） |
| 10 | **積極額度** | `FULL` 體制（Regime A）＋擴張版（跑贏大盤積極模式）為單筆 `2.0%` NAV、總槽位 `3.0%` NAV、最多 `2` 檔；`long_call_gate.py::caps_for_tier()` | **已實作（leaf）**；**待決策 `D-S6-2`**（`PRE_CALIBRATION`） |
| 11 | **資金來源與保證金** | 只使用純帳上可用現金 `cash`，不假設賣出 BOXX、不動用融資／保證金；`long_call_gate.py::evaluate_long_call_budget()` | **已實作（leaf）**；帳上現金與帳務整合**待接線**（第二波） |
| 12 | **禁止攤平** | 同標的已有 Long Call 且權利金損益 $< 0$ 或未知，禁止加碼（`evaluate_long_call_symbol_filters`）與 Roll Down（`long_call_exits.py::is_add_or_roll_down_allowed()`） | **已實作（leaf）**；持倉損益讀取（既有 `portfolio`／`assets` `TRADE`）**待接線**（第二波） |
| 13 | **硬停損（次日首輪窗）** | 權利金虧損 $\le -40\%$（$-50\%$ 標註不得再延後）或正股 RTH 收盤 $<$ 失效線 $\to$ `CLOSE_ALL` 並排入次交易日首輪窗（`10:00–10:15 ET`）；`long_call_exits.py` | **純規則已實作（leaf）**；**待決策 `D-S6-5`**；排程／推播**待接線** |
| 14 | **時間停損** | 剩餘 `DTE <= 21` 無條件全數出場；`21 < DTE <= 30` 且未達 `+50%` 或 D 動能 $\le 0$ 亦全數出場；`long_call_exits.py::_time_stop()` | **純規則已實作（leaf）**；**待決策 `D-S6-11`**；持倉追蹤**待接線** |
| 15 | **分批止盈／全數止盈** | 獲利 $\ge +50\%$（$+80\%$ 標註上端）且 $\ge 2$ 口平一半；$\ge +100\%$、正股觸及 CallWall 或 Max Pain 溢價 $\ge +15\%$ 全數出場；`long_call_exits.py::_partial_tp()`、`_full_tp()` | **純規則已實作（leaf）**；**待決策 `D-S6-14`／`D-S6-15`**；持倉追蹤**待接線** |

### 5.2 邊界條件與 Fail-Closed 原則

1. **全輸入清洗**：`None`、`bool`（在 Python 中為 `int` 子類別）、`NaN`、`+inf`、`-inf` 在三個模組皆被 `_valid_num`／`_finite`／`_valid` 嚴格拒絕，不當 `0` 也不放行。`HyOasState.last_fred_date` 若為 `datetime`（為 `date` 子類別）會被顯式拒絕，避免與 `date` 混淆。
2. **不短路收集理由**：`evaluate_long_call_market_gate`、`evaluate_long_call_symbol_filters` 與 `evaluate_long_call_exit` 皆跑完所有檢核並彙整全部理由，便於後續乾跑稽核診斷。
3. **出場規則的不可判定隔離**：在 `evaluate_long_call_exit` 中，若單一規則所需輸入缺失（例如 `max_pain` 為 `None` 或 `mark_premium` 缺失），該規則回傳 `fired = None`（「不可判定」），**不會壓制其他已確定觸發的規則**（例如若硬停損或 CallWall 已確定觸發 `CLOSE_ALL`，整體仍採 `CLOSE_ALL`）；僅當沒有任何規則確定觸發、而至少有一條規則不可判定時，整體動作回傳 `UNKNOWN`。
4. **深價外破例的雙重約束**：`screen_long_call_candidates` 在 `allow_deep_otm_exception=True` 下，若 `nav` 缺值或 $\le 0$，破例不成立；若單口權利金大於 $0.25\% \times \text{NAV}$，亦不成立。即使破例入選，排序鍵首項為 `1`（一般合約為 `0`），保證永遠排在所有一般合格合約之後。
5. **軟時間停損之 D 動能缺值處理**：當 `21 < DTE <= 30` 且 `d_momentum` 缺值時，若已知 `pnl < +50%` 仍確定觸發 `CLOSE_ALL`（附註「以未達標單獨判定」）；若 `pnl >= +50%` 且無其他規則觸發，則該規則回傳 `HOLD` 並附註說明，不會誤發 `UNKNOWN`。

### 5.3 衝突、待決事項與既有規格對照

| 項目 | 衝突／待決內容與差異說明 | 證據檔案路徑 |
| :--- | :--- | :--- |
| **進場窗與動能缺口期衝突（`D-S6-4`）** | `LONG_CALL_ENTRY_WINDOW_ET`（`10:45–11:15 ET`，冬令 `23:45–00:15`／夏令 `22:45–23:15 UTC+8`）完全落在 `silence_gate.py` 所封鎖的 `MOMENTUM_GAP_WINDOW_ET`（`10:15–11:30 ET`）之內。未來接線時須由使用者決策 `D-S6-4`：是為 Long Call 在靜默防火牆新增進場窗例外，或是將進場窗延後至 `11:30 ET` 確認期。出場排程窗則直接沿用 `FIRST_ROUND_EXECUTION_WINDOW_ET`（`10:00–10:15 ET`），屬靜默防火牆白名單（`SCHEDULED_EXECUTION`／`EXIT`）。 | `nexus_core/market_analysis/push_engine/long_call_gate.py`、`clock.py`、`silence_gate.py` |
| **HY OAS 閘門沿用節流閥層級** | Long Call 不再使用自有的 400／500 bps 級距，改用 [`01_macro_escape_top_matrix.md`](../macro_sentiment/01_macro_escape_top_matrix.md) 節流閥的生效層級（見 §2.1）；`/market` 面板的顯示色階不影響本閘門。 | `nexus_core/market_analysis/hy_oas_throttle.py`、`long_call_gate.py` |
| **第 2 批進場規則（未決，未實作）** | 原文規格要求分兩批進場（積極模式各 $\le 1.0\%$、保守／體制 B／HY 🟡 各 $\le 0.5\%$），第 2 批禁攤平，須回測正 GEX `PutWall`／`HVN` 後重站 `Session VWAP` 且無 IV 倒掛／紅線。目前只有單筆與總槽位上限及虧損中禁止加碼；分批上限與回測條件**尚未定義實作方式**。 | `nexus_core/market_analysis/push_engine/long_call_gate.py` |
| **現金情境非通道 4 上限差異** | `long_call_gate.py` 共用 `silence_gate.py` 之 `CASH_SCENARIO_NON_CH4_CAP`（`A: 1`、`B: 2`）與 `DAILY_CIRCUIT_BREAKER_MAX_TRADES = 3`（**已在 gate leaf 實作**）。差別在於 `silence_gate.py` 對 `cash_scenario=None` 按情境 A 放行，而 Long Call 閘門對 `cash_scenario` 缺值採 fail-closed 直接封鎖。 | `nexus_core/market_analysis/push_engine/silence_gate.py`、`long_call_gate.py` |
| **MDD 門檻與額度隨 `guard_profile` 連動** | `long_call_gate.py` 依 `guard_profile` 決定兩件事：(1) `_mdd_blocks` 採用 `guard_profile.mdd_yellow_dd`（基準版 `-6.5%`／擴張版 `-10.0%`）；(2) `caps_for_tier` 僅在 `FULL` 且為擴張版（跑贏大盤積極模式）時給予 `2.0% / 3.0% / 2 檔`，保守模式或 `HALF` 一律為 `1.0% / 1.5% / 1 檔`。 | `nexus_core/market_analysis/regime_profile.py`、`long_call_gate.py` |
| **Max Pain 30% 斷路與「痛點嚴重過熱」** | 當 Max Pain 偏離現價 $> 30\%$ 觸發斷路器時，`max_pain.py` 將 `max_pain` 設為 `None` 並寫入 `circuit_breaker_triggered=True`（S3 UI 與乾跑 `data_gaps` 呈現為「痛點嚴重過熱」，見 [預期波幅與最大痛點規格](../valuation_pricing/02_expected_move_and_max_pain.md) §5.1.1）。因 `max_pain` 為 `None`，`long_call_exits.py::_full_tp()` 目前會將 Max Pain 過熱規則判為「不可判定」（有其他規則觸發則不壓制，無其他觸發則整體回 `UNKNOWN`）；第二波接線時須把斷路器旗標與偏離符號納入轉接層設計。 | `nexus_core/market_analysis/sentiment/max_pain.py`、`docs/valuation_pricing/02_expected_move_and_max_pain.md`、`long_call_exits.py` |
| **持倉追蹤資料來源（不建 v108）** | 第二波持倉追蹤擬直接讀取既有期權持倉資料（即 `database/portfolio.py` 讀取之 `assets` 表 `context_type = 'TRADE'`，該表自 `v028` 自原 `portfolio` 表整併而來），**不新增 `v108` 資料庫遷移**；開倉成本、口數與既有損益即源自此表。 | `nexus_core/database/portfolio.py`、`nexus_core/database/migrations/v028_unified_assets.py` |

### 5.4 分階段落地與現況聲明

1. **現況聲明**：**本模組目前尚未接線——沒有背景排程、沒有 Discord 推播、沒有乾跑紀錄**。所有規則僅存在於三個獨立純函式 leaf 與對應單元測試中。
2. **第一波（已完成）**：實作 `long_call_gate.py`、`long_call_contract_screen.py`、`long_call_exits.py` 與單元測試，並完成本規格文件 `12_long_call_satellite.md`。
3. **第二波（待使用者決策與實作）**：拍板 `D-S6-4` 進場窗衝突與 `D-S6-*` 校準方向；撰寫輸入轉接層與 `portfolio`（`assets` `TRADE`）持倉讀取（不建 `v108`）；以預設關閉之環境旗標接線乾跑評估與診斷紀錄。
4. **第三波（待決策）**：乾跑前向紀錄驗證通過並經使用者核可後，才開放實推卡片與通知頻道接線。

---

## 6. 核心程式碼檔案路徑關聯

- `nexus_core/market_analysis/push_engine/long_call_gate.py`：`resolve_long_call_hy_tier()`、`caps_for_tier()`、`evaluate_long_call_market_gate()`、`evaluate_long_call_budget()`、`evaluate_long_call_symbol_filters()`、`is_within_long_call_entry_window()`（市況閘門、額度、標的濾網與進場窗純函式 leaf）。
- `nexus_core/market_analysis/push_engine/long_call_contract_screen.py`：`screen_long_call_candidates()`、`LongCallCandidate`、`LongCallPick`、`LongCallScreenResult`（單腿 Call 選約篩選、深價外破例、排序與口數計算純函式 leaf）。
- `nexus_core/market_analysis/push_engine/long_call_exits.py`：`premium_pnl_pct()`、`is_add_or_roll_down_allowed()`、`evaluate_long_call_exit()`、`next_first_round_window()`、`LongCallPositionInputs`、`LongCallExitDecision`（持倉出場規則與次日首輪執行窗計算純函式 leaf）。
- `nexus_core/market_analysis/push_engine/clock.py`：`MOMENTUM_GAP_WINDOW_ET`、`FIRST_ROUND_EXECUTION_WINDOW_ET`、`to_et()`。
- `nexus_core/market_analysis/push_engine/silence_gate.py`：`CASH_SCENARIO_NON_CH4_CAP`、`DAILY_CIRCUIT_BREAKER_MAX_TRADES`、`non_ch4_cap()`、`evaluate_silence_gate()`。
- `nexus_core/market_analysis/push_engine/router.py`：`REGIME_C_MIN_VTS_EXCLUSIVE`、`Regime`。
- `nexus_core/market_analysis/regime_profile.py`：`REGIME_PROFILE_CONSERVATIVE`、`REGIME_PROFILE_AGGRESSIVE`、`RegimeRiskProfile`。
- `nexus_core/market_analysis/mdd_guard.py`：`STATE_NORMAL`、`STATE_YELLOW`、`STATE_RED`。
- `nexus_core/market_analysis/sentiment/skew_taxonomy.py`：`SKEW_DIVERGENCE_HIGH_PERCENTILE`、`SKEW_HIGH_DEFENSE_PERCENTILE`。
- `nexus_core/market_analysis/sentiment/max_pain.py`：`get_unified_max_pain()`（30% 斷路器、`circuit_breaker_triggered`、`breaker_deviation_pct`）。
- `nexus_core/market_analysis/hy_oas_throttle.py`：`HyOasState`、`effective_throttle_tier()`（HY OAS 節流閥層級）。
- `nexus_core/market_analysis/push_engine/dte5_wall.py`：DTE $\ge 5$ CallWall 純函式（呼叫端取得後傳入選約篩選）。
- `nexus_core/database/portfolio.py`：`get_user_portfolio()`、`get_all_portfolio()`（第二波擬讀取之既有期權持倉來源）。
- `nexus_core/tests/unit/test_long_call_gate.py`、`nexus_core/tests/unit/test_long_call_contract_screen.py`、`nexus_core/tests/unit/test_long_call_exits.py`：三個 leaf 模組的單元測試。
