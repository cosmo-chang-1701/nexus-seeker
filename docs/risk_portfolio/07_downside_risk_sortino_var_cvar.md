# 下行風險評估體系：索提諾比率、最大回撤與 VaR / CVaR (Downside Risk: Sortino, MDD, VaR / CVaR)

## 1. 核心哲學與適用市場環境

### 1.1 為什麼以 Sortino 為主，而不是 Sharpe
使用者的主策略是 **Buy & Hold**。對長期持有者而言，「風險」指的是淨值向下的偏離——被迫在低點認賠、回撤過深而無法等待均值回歸——而不是淨值向上的波動。

- **夏普比率 (Sharpe)** 以總標準差為分母，上漲與下跌一視同仁。任何「在上漲中分批停利」的操作都會降低總波動，使 Sharpe 看起來改善，即使它只是把上行砍掉、下行一分未減。
- **索提諾比率 (Sortino)** 只以「低於最低可接受報酬 (MAR) 的部分」為分母。截斷上行不會讓分母變小，只會讓分子變小——它正確地把「砍獲利部位」判為淨損失。

因此本系統的評估優先序為：**Sortino 為主判讀指標，最大回撤 (MDD) 與 VaR / CVaR 為輔**。Sharpe、Calmar、勝率與交易頻率只保留為回測報告中的描述欄位，**不得作為任何判讀、放行或優化目標**。

### 1.2 三個輔助指標各自回答的問題
| 指標 | 回答的問題 | 為什麼 Sortino 不夠 |
| :--- | :--- | :--- |
| 最大回撤 (MDD) | 最壞時從高點跌了多深 | Sortino 是平均意義的下行，看不到路徑上的單一深谷；深谷才是 B&H 投資人被迫出場的時點 |
| VaR95（1 日） | 正常的壞日子會虧多少 | 描述左尾的起點 |
| CVaR95（1 日，Expected Shortfall） | 真正的壞日子平均虧多少 | VaR 對分位數以下的尾部形狀完全盲目；CVaR 是尾部的期望值，對肥尾敏感 |

### 1.3 適用範圍
- 離線回測：2025 轉倉回測引擎已刪除（結論見 `docs/strategies/04` §2.10）；日線策略回測（`calibration/regime_momentum_backtest.py`、`static_allocation_backtest.py`）沿用同一套指標。
- 即時投組監控：`services/downside_risk_service.py` 以使用者目前的部位建構模擬報酬序列，盤中檢查回撤、收盤檢查回撤與 CVaR，經 `risk_portfolio_downside` 頻道推播；盤後戰報附上快照欄位。
- **30D 滾動回撤守門（MDD Guard）**：`market_analysis/mdd_guard.py` 與 `services/mdd_guard_service.py` 以 16:15 ET 累積的新格式淨值指數（§2.9）追蹤近 30 個交易日回撤，於盤中每 15 分鐘與 16:15 ET 收盤判定 `NORMAL`／`YELLOW_COOLDOWN`／`RED_LOCKOUT` 燈號，經 `risk_portfolio_downside` 推播黃燈 `[P2]`／紅燈 `[P0]` 清倉回 `BOXX` 建議，並封鎖紅燈期間所有新倉推播；盤前／盤後戰報皆附「🛡️ 30D 滾動回撤守門」欄位。
- 任何新的績效或風險評估（包括通知成效評估）都必須呼叫同一個模組 `market_analysis/downside_risk.py`，不得另行實作。

### 1.4 即時監控：為什麼推播回撤與 CVaR，而不推播 Sortino
Sortino 是一年尺度的平均意義指標，一天之內幾乎不動，也沒有「越過某條線就該行動」的自然門檻，因此只出現在戰報中用於評估（VTR 週報已移除）。會在數日內惡化到需要檢視部位的是左尾：**回撤深度**（B&H 投資人被迫認賠的直接原因）與**尾部損失的量級與體制轉換**（CVaR）。推播只由這兩者觸發。

---

## 2. 數學模型與量化推導

### 2.1 下行差 (Downside Deviation)
對單期報酬序列 $r_1, \dots, r_N$ 與單期 MAR $m = \text{MAR}_{\text{年}} / P$（$P = 252$）：

$$
DD = \sqrt{\frac{1}{N} \sum_{t=1}^{N} \min(0,\ r_t - m)^2}, \qquad DD_{\text{年}} = DD \times \sqrt{P}
$$

分母為**全部樣本數 $N$**。只對負報酬樣本取均值（舊版回測的作法）會讓「虧損次數少但每次都大」與「虧損次數多但每次都小」得到相同的下行差，等於丟掉了虧損頻率。

### 2.2 索提諾比率
$$
\text{Sortino} = \frac{R_{\text{年}} - \text{MAR}_{\text{年}}}{DD_{\text{年}}}
$$

$R_{\text{年}}$ 為年化幾何報酬（回測呼叫端傳入以期初本金精算的 CAGR）。本系統取 $\text{MAR} = R_f = 4.5\%$，使分子與分母以同一條基準線衡量。

### 2.3 最大回撤
$$
\text{MDD} = \max_{t} \frac{\max_{s \le t} V_s - V_t}{\max_{s \le t} V_s}
$$

### 2.4 歷史模擬 VaR 與 CVaR
以信賴水準 $c = 0.95$，$q = Q_{1-c}(r)$ 為報酬的 5% 分位數：

$$
\text{VaR}_c = \max(0,\ -q), \qquad \text{CVaR}_c = \max\!\Big(0,\ -\mathbb{E}\big[r \mid r \le q\big]\Big)
$$

兩者皆以**正值的損失比例**表示，且恆有 $\text{CVaR} \ge \text{VaR}$。

### 2.5 減碼 B&H 對照組：以下行差對齊
策略的下行風險若只有 B&H 的一半，報酬低於 B&H 是必然的。對照組取與策略**同等下行差**的「$w$ × B&H + $(1-w)$ × 無風險資產」：

$$
w = \operatorname{clip}\!\left(\frac{DD_{\text{策略}}}{DD_{\text{B\&H}}},\ 0,\ 1\right), \qquad
R_{\text{對照}} = w \cdot R_{\text{B\&H}} + (1 - w) \cdot R_f \cdot T
$$

**為什麼是下行差而不是總波動**：混合組合每期超額報酬為 $w (r^{\text{B\&H}}_t - R_f/P)$，因此

$$
DD\big(w\,r^{\text{B\&H}} + (1-w) R_f/P;\ \text{MAR}=R_f\big) = w \cdot DD\big(r^{\text{B\&H}};\ \text{MAR}=R_f\big)
$$

對照組與策略承擔**完全相同的 Sortino 分母**，其 Sortino 近似等於 B&H 本身。以總波動對齊（Sharpe 式建構）則會把策略「砍掉的上行波動」也算成降低的風險，替對照組多扣曝險；該版本保留為描述欄位 `excess_return_vs_vol_scaled`。

### 2.6 即時監控的報酬序列：現權重 × 一年歷史
系統沒有淨值歷史，因此以**目前的部位**回推過去一年。對標的 $i$ 的帶號 Delta 等值股數 $q_i$（現貨為股數；期權為 $\Delta_i \times$ 口數 $\times 100$）與最後收盤價 $P_i$：

$$
V = \sum_{i \in \text{現貨}} |q_i| P_i + \sum_{j \in \text{期權}} |n_j| \cdot 100 \cdot c_j + C, \qquad
w_i = \frac{q_i P_i}{V}, \qquad
r_t = \sum_i w_i \, r_{i,t}
$$

$c_j$ 為進場權利金、$C$ 為現金儲備（報酬視為 0）。權重固定（等同每日再平衡），只取所有標的共同交易日，保留最近 252 日。盤中的當下報酬為 $r_{\text{今日}} = \sum_i w_i (P_i^{\text{即時}} / P_i - 1)$，附加在序列尾端計算當下回撤。

### 2.7 已實現淨值：免疫加減碼的日報酬
每個交易日 16:15 ET 寫入 `portfolio_nav_daily`（NAV 與各標的持股、收盤價）。日報酬以**前一日的持股**計算：

$$
r_t = \frac{\sum_i q_{i,t-1} \, (P_{i,t} - P_{i,t-1})}{V_{t-1}}
$$

加碼、減碼、入金只改變下一天的 $q$ 與 $V$，不會被算成當天的報酬。累積 $\ge 60$ 個交易日後，戰報並列顯示已實現的 Sortino / MDD / CVaR。

### 2.8 推播條件
- **回撤階梯**：當下回撤 $DD$ 跨越 $\{10\%, 15\%, 20\%\}$ 中比已觸發階梯更深的一階時推播最深的那一階；$DD$ 回升到「已觸發階梯 $- 2.5\%$」之上才重新武裝。
- **CVaR 預算**：$\text{CVaR}_{95} > \text{risk\_limit} \times 0.20$（risk_limit 預設 15% → 預算 3.0%）。
- **尾部體制轉換**：近 63 日 $\text{CVaR}_{95} \ge 1.5 \times$ 過去 60 個交易日滾動 63 日 $\text{CVaR}_{95}$ 的中位數。
- CVaR 條件只在「進入」時推播一次，持續超出不重複；條件解除後再次進入才會再推。

### 2.9 30D 滾動回撤守門（MDD Guard，D2 現金流中性淨值指數）
不同於 §2.6 的固定權重一年模擬回測與 §2.8 的年度階梯提醒，**30D 滾動回撤守門**以部署日起逐日寫入 `portfolio_nav_daily.positions_json["mdd"]`（`v = 1` 且 `ok = true`）的新格式快照建構現金流中性指數，只採計自部署日以後連續的實盤損益（舊格式列一律忽略，不回溯補算；全數出清成現金時仍透過 `_liquidated_row` 寫入當日列，使出清當日損益留在指數中）。

設相鄰兩筆有效快照為 $d-1$ 與 $d$（須滿足 `cur.base_date == prev.date`），投組日報酬、累積淨值指數、30D 滾動回撤與安全空間為：
$$
r_d = \frac{\sum_i q_{i,d-1} \left(P_{i,d} - P_{i,d-1}\right)}{\text{NAV}_{d-1}} = \frac{\sum_i q_{i,d-1} \, P_{i,d-1} \, r_{i,d}}{\text{NAV}_{d-1}}, \qquad I_0 = 1.0, \qquad I_d = I_{d-1}(1 + r_d)
$$
$$
dd = \frac{I_{\text{cur}}}{\max I_{30}} - 1, \qquad \text{黃燈安全空間} = dd - (-6.5\%), \qquad \text{紅燈安全空間} = dd - (-9.0\%)
$$
上式的 $-6.5\%$／$-9.0\%$ 是**基準組**門檻；本節以下未特別註明者皆同。擴張組代入 $-10.0\%$／$-14.0\%$（見本節末「基準／擴張兩組門檻與降檔遲滯」）。

其中 $\max I_{30}$ 取含今日在內最近 `MDD_WINDOW_SIZE` = $30$ 個 NYSE 交易日（至少 $2$ 個有效值）的指數峰值。個股報酬 $r_{i,d}$ 由 `downside_risk_service._build_mdd_payload` 於同一次日線抓取（`force_refresh=True`，同一還原口徑）計算 $P^{\text{同源}}_{i,d} / P^{\text{同源}}_{i,d-1} - 1$；盤中即時評估 `intraday_reading` 則取報價源同源的現價與前收比值 $(P_{\text{live}} / P_{\text{prev}} - 1)$，現金等價物（`CASH_EQUIVALENT_SYMBOLS`）缺報價時損益計 $0$ 但計入覆蓋率權重，且總曝險權重覆蓋率須達 `MDD_MIN_LIVE_COVERAGE` = $80\%$（含容差 $\varepsilon = 10^{-12}$）。

**為何入金、提領、手動改現金儲備與股票分割不會誤觸**：$r_d$ 以**前一列持股 $q_{i,d-1}$ × 前一列收盤 $P_{i,d-1}$ × 個股同口徑報酬 $r_{i,d}$** 計算損益並除以 $\text{NAV}_{d-1}$；入金、提領或手動修改 `cash_reserve` 僅改變當日或隔日的現金與 $\text{NAV}$，既不改變 $q_{i,d-1}$ 也不產生非零的 $r_{i,d}$；而股票分割在同一次抓取的還原日線序列（或同報價源的現價／前收比值）下相互抵消，因此四者皆不會被算成投組損益而誤觸回撤守門。

**戰報呈現欄位（`format_mdd_report_field`）**：盤前（09:00 ET）與盤後（16:15 ET）戰報皆固定附上欄位 **`🛡️ 30D 滾動回撤守門`**（`MDD_FIELD_NAME`），逐行列示：
- `30D 回撤`（有效快照 $< 2$ 筆時顯示「資料不足（NAV 快照少於 2 筆）」）
- `30D 峰值淨值`（以 $\text{NAV}_{\text{cur}} / (1 + dd)$ 反推）
- `距 -6.5% 黃燈安全空間`（$dd - (-6.5\%)$）
- `距 -9.0% 紅燈安全空間`（$dd - (-9.0\%)$）
- `目前 MDD 等級`（`正常`／`黃燈降檔 首段 15 股・單槽`（擴張組為 `黃燈降檔 首段 20 股・2 槽`）／`紅燈鎖定（剩 N 個交易日）`／`讀取失敗（新倉推播暫停，fail-closed）`／`現金儲備未設定，MDD 守門停用`）
- `資料日期`（標註「盤中即時」或「收盤」；若收盤讀值早於最近已收盤交易日則加註「（資料過舊）」）

**紅線設計目標（基準 10.0%／擴張 16.0%）**：基準組黃燈門檻為 $-6.5\%$（`MDD_YELLOW_DD`）、紅燈門檻為 $-9.0\%$（`MDD_RED_DD`），設計目標是將 30D 回撤控制在 $10.0\%$ 以內。這是**設計目標而非保證**：紅燈判定僅在盤中每 15 分鐘與 16:15 ET 收盤評估，跳空或兩次評估之間的跌幅可能使實際回撤超過 $-9.0\%$；$-9.0\%$ 與 $-10.0\%$ 之間的 $1.0$ 個百分點即是留給此類超跌的緩衝。再武裝線沿用 `MDD_RED_DD`（與紅燈門檻同值，不另立常數），通道 4 新倉封鎖／強制清倉門檻只跟隨守門參數組的黃燈線（執行期讀 `guard_profile.mdd_yellow_dd`）；`router.py` 的 `CH4_MDD_CLOSE_THRESHOLD` 與 `CH4_MDD_RED_THRESHOLD` 兩者都沒有正式環境讀取端，僅保留為測試釘住的基準值。擴張組黃燈 $-10.0\%$、紅燈與再武裝線 $-14.0\%$，設計目標為將 30D 回撤控制在 $16.0\%$ 以內（中間 $2.0$ 個百分點為緩衝），同樣**是設計目標而非保證**。**降檔遲滯期間，有效的設計目標仍是 16.0%**，即使使用者已改選固定保守。

**門檻調整的切換行為**（不遷移 `mdd_guard_state`）：部署時處於 `NORMAL` 且 $dd$ 介於 $-5.0\%$ 至 $-6.5\%$ 者維持 `NORMAL`（不再進黃燈）；已處於 `YELLOW_COOLDOWN` 者維持黃燈，直到收盤 $dd \ge 0$ 才解除（解除規則未改）（2026-12 起另含零部位解除，見下）；已處於 `RED_LOCKOUT` 者依既有 T+1..T+3 鎖定流程，期滿後轉黃燈，再武裝線為 $-9.0\%$。

#### 基準／擴張兩組門檻與降檔遲滯

守門門檻依持久化的守門參數組（`regime_profile_state.guard_profile`）決定；查無狀態列即基準組。升降檔條件見 [`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §2.24。

| 門檻 | 基準 | 擴張 |
| :--- | :--- | :--- |
| 黃燈（含通道 4 MDD 強平） | $-6.5\%$ | $-10.0\%$ |
| 紅燈與再武裝線 | $-9.0\%$ | $-14.0\%$ |
| 設計目標（非保證） | $10.0\%$ | $16.0\%$ |

- 燈號狀態機、紅燈鎖定 3 個交易日與黃燈解除規則（$dd \ge 0$；零部位視為回到峰值）兩組相同。
- **評估順序**：16:15 ET 先用上一次持久化的參數組判定燈號，再更新選擇器；新門檻自下一次評估起生效。
- **降檔遲滯**：進場參數降回基準後，守門門檻維持擴張組，直到某次收盤 $dd > -6.5\%$ 且不在紅燈鎖定中。改選「固定保守」**不會**立即恢復基準門檻。
- 戰報欄位的兩行安全空間依守門組門檻顯示；黃燈的等級文字與黃燈推播的倉位文字依**收盤持久化的進場組**（`regime_profile_state.entry_profile` 且個人模式為自動切換（預設）；不看即時體制，收盤推播取本次更新前的值）（基準「30 股降為 15 股、槽位 2 降 1」，擴張「40 股降為 20 股、槽位 3 降 2」，皆為 100 股一手中的股數）。遲滯期間兩者可能不同組。
- **狀態讀取失敗分兩種**（`mdd_guard_service`）：
  - **資料列毀損**（`ValueError`，或 UTF-8 解碼造成的 `sqlite3.OperationalError`；重試不會恢復）：本次收盤與盤中改以**基準（較嚴）門檻**判定並照常重送未送達的通知，記 ERROR，倉位文字用基準組；盤中不覆寫該列，僅收盤作業於 NYSE 交易日將其重置。
  - **暫時性錯誤**（I/O、資料庫鎖定等）：略過該使用者本輪（含重送），下一輪重試；不以基準門檻代替。
  - 戰報欄位在任一失敗時以基準門檻顯示，並加註「守門參數讀取失敗：本欄暫以基準門檻（較嚴）顯示；參數列毀損時燈號判定亦改用基準門檻」。
  - **自動重置**：毀損的狀態列只由收盤作業（僅 NYSE 交易日）重置為保守初始狀態（基準組），重置失敗僅記錄、下次收盤再試；重置前該使用者以基準門檻判定。
- **回滾風險**：啟用過擴張組後回滾到沒有本功能的版本，舊版的基準紅線比本版的 $-9.0\%$ 更緊，回撤介於該紅線與 $-14.0\%$ 之間的擴張守門使用者會立刻被判紅燈（見 `11` §5.5）。

---

## 3. 決策邏輯與狀態機 / 流程圖

回測或 A/B 對照的判讀順序：

```mermaid
flowchart TD
    Start["回測 / A-B 結果"] --> Trig{"新增觸發次數<br/>是否為個位數?"}
    Trig -- 是 --> Undecided["結論：本回測無法判定<br/>只排定前向觀察重點"]
    Trig -- 否 --> Sortino{"Sortino 是否不低於基準線?"}
    Sortino -- 否 --> Reject["否決：截斷上行或放大下行"]
    Sortino -- 是 --> Excess{"超額報酬 vs 下行差對齊減碼 B&H<br/>差異 > 0 ?"}
    Excess -- 否 --> Exposure["只是改變曝險，未創造 alpha<br/>（調整預算即可達成）"]
    Excess -- 是 --> Tail{"MDD 與 CVaR95<br/>是否未惡化?"}
    Tail -- 否 --> Review["人工審視：以左尾換取報酬<br/>是否符合使用者承受度"]
    Tail -- 是 --> Pass["通過離線判準<br/>仍須前向紀錄才可翻轉 DRY_RUN"]
```

Sharpe、Calmar、勝率不出現在這條路徑上。

即時監控的判定流程（`risk_portfolio_downside` 頻道）：

```mermaid
flowchart TD
    Pre["08:45 ET 盤前預熱<br/>建構報酬序列"] --> Cache[("報酬序列快取")]
    Close["16:15 ET 收盤任務"] --> Rebuild["重建序列 + 寫入 NAV 快照"] --> Cache
    Intraday["盤中每 15 分鐘<br/>monitor_real_portfolio_task"] --> Live{"即時報價覆蓋 ≥ 80%<br/>且快取有序列?"}
    Live -- 否 --> Skip["略過（不抓歷史）"]
    Live -- 是 --> DD
    Rebuild --> DD{"當下回撤跨越<br/>更深的階梯?"}
    DD -- 是 --> Notify["notify(risk_portfolio_downside)"]
    Notify -- 已送達 --> Arm["武裝狀態前進"]
    Notify -- 頻道關閉 --> Keep["狀態不前進<br/>重新開啟後仍會收到"]
    DD -- 否 --> Rearm{"回升超過緩衝?"} -- 是 --> Reset["重新武裝"]
    Rebuild --> CVaR{"CVaR 超出預算<br/>或體制轉換（新進入）?"}
    CVaR -- 是 --> Notify
```

**30D 滾動回撤守門（MDD Guard）燈號狀態機**：

```mermaid
stateDiagram-v2
    [*] --> NORMAL: INITIAL_MDD_STATE (red_armed=True)
    NORMAL --> YELLOW_COOLDOWN: 盤中或收盤 黃燈回撤 <= -6.5% (寫入 pending_push=YELLOW)
    NORMAL --> RED_LOCKOUT: 盤中或收盤 red_armed 且 dd <= -9.0% (鎖 T+1..T+3 交易日, pending_push=RED)
    YELLOW_COOLDOWN --> RED_LOCKOUT: 盤中或收盤 red_armed 且 dd <= -9.0% (鎖 T+1..T+3 交易日, pending_push=RED)
    RED_LOCKOUT --> YELLOW_DISARMED: 僅 T+4 收盤 eod=True 且 trade_date > red_lockout_until (red_armed=False)
    state "YELLOW_COOLDOWN (red_armed=False)" as YELLOW_DISARMED
    YELLOW_DISARMED --> YELLOW_COOLDOWN: 僅收盤 eod=True 且 dd > -9.0% (red_armed=True 重新武裝)
    YELLOW_DISARMED --> NORMAL: 僅收盤 eod=True 且 黃燈回撤 >= 0 或零部位 (紅燈武裝依完整 30D 回撤)
    YELLOW_COOLDOWN --> NORMAL: 僅收盤 eod=True 且 黃燈回撤 >= 0 或零部位
```

- **時點與僅收盤解除／再武裝**：盤中每 15 分鐘（`portfolio_monitor.py` 呼叫 `run_mdd_intraday_checks`，早於同輪所有開倉推播）與 16:15 ET 收盤（`after_market.py` 於 `run_daily_downside_job` 寫入 NAV 快照後呼叫 `run_mdd_eod_job`）皆評估進入門檻；**盤中只允許進入黃／紅燈，絕不解除或重新武裝**（`eod=False` 不解除）。
- **T+1..T+3 鎖定與 T+4 解除**：紅燈觸發日為 $T$，鎖定期間為 $T+1$ 至 $T+3$ 個 NYSE 交易日（`red_lockout_until = nth_trading_day_after(T, 3)`）；進入第 $T+4$ 個交易日起查詢函式 `effective_view` 即以唯讀視圖呈現為 `YELLOW_COOLDOWN`（`red_armed = False`），並於 $T+4$ 16:15 ET 收盤評估正式寫庫解除鎖定（`EVENT_RED_RELEASED`）。解除後紅燈暫不武裝（`red_armed = False`），須待後續收盤 $dd > -9.0\%$ 時才重新武裝，或黃燈回撤 $\ge 0$／零部位時直接回歸 `NORMAL`（紅燈武裝依完整 30D 回撤，$dd > -9.0\%$ 才武裝），避免連續在 $-9.0\%$ 以下反覆觸發 3 日清倉鎖定。
- **零部位視為回到峰值（2026-12，僅影響黃燈）**：「零部位」指除現金等價物（`BOXX`／`BIL`／`SHV`／`SGOV`，即 `CASH_EQUIVALENT_SYMBOLS`）外沒有任何非零部位——現股多頭與空頭（數量 $\ne 0$）與任何未平倉期權都算部位，數量非有限值不算零部位。NAV 快照的 `shares` 符合此條件、且 `open_options` 為否（同一標的的 Delta 淨額可能恰好歸零，故另行記錄是否仍有期權）即為零部位快照；圖中的「黃燈回撤」即下述從零部位快照起算的回撤。黃燈的進入與解除改用「從 30D 窗口內最近一筆零部位快照起算」的回撤（最後一筆就是零部位快照時為 $0$；窗口內沒有零部位快照時即 30D 回撤本身），因此全數出清當日收盤即解除黃燈，之後的盤中判定與重新進場不會以舊峰值重新觸發黃燈。收盤時若沒有當日讀值（例如現金儲備未設定、出清後不再寫列）且燈號為黃燈，改以嚴格持倉讀取判定，規則與紅燈清倉清單相同（未到期且口數非 0 或缺值的期權、數量非 0 或缺值的非現金等價物現股都算部位）；持倉讀取失敗一律**不**視為零部位（fail-closed），黃燈維持。每位使用者各自判定。例外：出清時沒有寫出零部位快照（現金儲備為 0 且未持有現金等價物）時，黃燈雖經持倉讀取解除，重新進場後仍以完整 30D 回撤判定，可能再次觸發黃燈。**紅燈完全不變**：仍以完整 30D 窗口判定，出清當日的虧損照樣可觸發紅燈；以零部位解除黃燈時，若完整 30D 回撤仍在紅燈門檻以下，紅燈維持未武裝，回升至門檻以上才重新武裝。通道 4 的回撤閘門（`_mdd_blocks_ch4`）同樣沿用完整 30D 回撤，出清解除黃燈後仍可能持續阻擋通道 4 新倉，直到舊峰值移出窗口。
- **參數組**：上圖與本段的數值為基準組；擴張組的進入／再武裝門檻代入 $-10.0\%$／$-14.0\%$（§2.9）。
- **黃燈與紅燈行為**：黃燈（`[P2]`）將 Tier 1／T+1 第一段試單由 30 股降為 15 股（慢牛豁免同為 15 股；三段合計一手 100 股）且 Tier 1 並行槽位由 2 降為 1；紅燈（`[P0]`）附 `BOXX`／`BIL`／`SHV`／`SGOV` 以外的期權與現股清倉清單，建議清倉並將資金轉回 `BOXX`，鎖定期內封鎖所有新倉／加倉／CC 賣出／反向 ETF 買入／移入股票提醒，放行出場資金一律轉 `BOXX`（詳見 [`../platform/03_notification_center.md`](../platform/03_notification_center.md)）。

**2025 回測現況（2026-09-23 重跑）**：Defensive Sortino 1.45、Aggressive 1.13，皆低於 B&H 1.73，超額報酬 vs 減碼 B&H 分別為 −2.08 / −4.44 pp；唯一在 Sortino 上超越 B&H 的組合是 Aggressive + `PYRAMID_ADD`（1.87，+1.01 pp）。逃頂三級階梯雖使 MDD 與 CVaR95 下降，Sortino 卻降至 0.21（Aggressive），是「以截斷上行換取低回撤」的典型。詳見 [`../strategies/04_dynamic_rollover_state_machine.md`](../strategies/04_dynamic_rollover_state_machine.md) §2.10 與 [`../architecture/05_calibration_harness_and_forward_collection.md`](../architecture/05_calibration_harness_and_forward_collection.md) §5.12。

**極端防禦逃生閥（收盤評估與新倉推播封鎖皆已接線；各路徑處置見 [`../platform/03_notification_center.md`](../platform/03_notification_center.md) §2.2.6）**：

純函式位於 `market_analysis/escape_valve.py`，每位使用者狀態存於 `escape_valve_state`（v110）。比例一律用小數（$0.010 = 1\%$），每日 RTH 收盤評估，依 `last_eval_date` 冪等。

```mermaid
stateDiagram-v2
    [*] --> INACTIVE
    INACTIVE --> ACTIVE_COOLDOWN: HY OAS 🔴（5 日）或逼近上限（3 日）或紅燈（靜默 3 日）
    ACTIVE_COOLDOWN --> ACTIVE_COOLDOWN: 🔴 黏性升級 5 日且歸零 / 紅燈重新靜默
    ACTIVE_COOLDOWN --> RECOVERY_STAGE_1: 冷卻日數達標
    RECOVERY_STAGE_1 --> ACTIVE_COOLDOWN: [P0] 跌破 Flip、VTS > 1.00 或任一新觸發
    RECOVERY_STAGE_1 --> INACTIVE: 觀察日達標、🟢、恢復鎖已解、緩衝 > 0.010、VTS <= 1.00
```

| 常數 | 值 |
| :--- | :--- |
| `NEAR_LIMIT_DD_CONSERVATIVE` / `_AGGRESSIVE` | $-0.080$ / $-0.125$ |
| `RED_LIGHT_DD_CONSERVATIVE` / `_AGGRESSIVE` | $-0.090$ / $-0.140$ |
| `COOLDOWN_DAYS_DEFAULT` / `COOLDOWN_DAYS_HY_OAS_RED` | $3$ / $5$ |
| `RED_SILENCE_DAYS` | $3$ |
| `STAGE1_REQUIRED_DAYS_DEFAULT`（僅接受 1–2） | $2$ |
| `RECOVERY_MIN_SPX_BUFFER_EXCLUSIVE` / `MAX_VTS_INCLUSIVE` | $0.010$ / $1.00$ |
| BOXX 下限：靜默 / 冷卻 / 第 1 階（🟡 或體制要求） / 第 1 階 | $1.00$ / $0.40$ / $0.30$ / $0.30$ |

- **每日順序**：靜默中只倒數（仍記錄 🔴 黏性升級）；跌破 Flip 或 $VTS > 1.00$ 歸零冷卻；緩衝 $> 0.010$、$VTS \le 1.00$、層級 🟡/🟢 且 HY OAS 未創 5 日高三項全成立才加 1；其餘不變。第 1 階僅在緩衝 $> 0$ 且 VTS、層級、30D 回撤與守門參數組皆有值時累計觀察日或解除，任一缺漏則計數不變。
- **武裝旗標**：逼近與紅燈各觸發一次後解除武裝，回撤回到該門檻之上才重新武裝（守門紅燈鎖定期間紅燈旗標不重新武裝）；`ACTIVE_COOLDOWN` 期間的逼近觸發不重置計數。
- **再觸發規則（`retrigger_ref_mdd`）**：逼近上限解除武裝期間記錄回撤基準（新欄位；冷卻中追蹤最差值）；離開冷卻後回撤比基準再惡化 `RETRIGGER_WORSENING_DD`（$0.010$）以上即重新進入冷卻（不清倉）。
- **守門參數組**：`guard_mode` 必須取自持久化的 `ProfileSelectorState.guard_profile`（經 `guard_profile_of(state)`），不得使用 `get_guard_profile()`，也不是進場模式；為 `None` 或未知時不評估 MDD 觸發與重新武裝。
- **缺值與讀取失敗**：缺值不加計、不解除、不觸發也不歸零。唯讀的 `load_escape_valve_state_or_fail_closed` 在查無列、毀損或 DB 例外時回傳 `ACTIVE_COOLDOWN`（5 日、解除武裝）且不寫回。
- **政策**：冷卻與第 1 階禁止積極進場、加碼、通道 4、第 0 段試單、新 Long Call、`2x` ETF，新多頭預算 $0$。第 1 階僅首輪限價窗（由呼叫端傳入）可補回 `SPY`/`QQQ`，層級未知、🟠/🔴 或跌破 Flip 時不補回。回補可能於首輪限價窗以核心輪動卡呈現（仍須通過 [`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §2.26 的全部條件）；限價窗外或政策不允許回補時，輪動不建議買進 `SPY`/`QQQ`。

**收盤評估（`services/escape_valve_service.py::run_escape_valve_eod`）**：由 16:15 ET `run_mdd_eod_job` 於最後呼叫一次（僅 NYSE 交易日），任何例外不影響 MDD 守門；持股／追蹤清單讀取失敗時仍評估納入名單與全體使用者；記憶體閘門擋下整個收盤作業時只記 log。

- **對象**：持股者 ∪ MDD 追蹤者 ∪ 納入名單（`escape_valve_enrollment`，v111）∪ `get_all_user_ids()`。納入名單讀取失敗記 error 後續跑其他來源。
- **納入與載入**：有狀態列即評估；無列且未納入（既有使用者一律由 `INACTIVE` 起算並立即評估）以初始狀態評估、存檔、納入；無列但已納入、或狀態列毀損，以失敗安全狀態評估、存檔並記 error；狀態或納入名單 DB 例外則不評估、不寫入。
- **輸入**：`guard_mode` 取當日 MDD 判定實際使用的參數組（更新選擇器之前），選擇器毀損或讀取失敗為 `None`；`account_flat` 僅在無當日讀值時以嚴格持倉判定；`mdd_guard_red_today` 只在守門紅燈觸發日（`red_lockout_trigger_date` 等於當日）為 True；`mdd_guard_locked` 取當日 EOD 轉移後的狀態；`spx_buffer` 由百分比除以 100；HY 狀態不可用時層級與鎖定為 `None`。
- **通知**（`risk_portfolio_downside`，`cogs/embed_builders/alert_embeds/escape_valve_alerts.py`，去重鍵 `escape_valve_{event}_{uid}_{yyyymmdd}`）：`ENTER_COOLDOWN`、`HY_OAS_RED_ESCALATION`、`ENTER_STAGE_1`、`P0_REVERT`、`UNLOCKED`；`P0_RED_CLEAR` 僅在守門當日未觸發紅燈時發送（告知新倉暫停），守門紅燈當日不發 `P0_RED_CLEAR`／`P0_REVERT`。卡片不含任何出場指示；靜默期的卡片與封鎖原因改用中性標頭「[極端防禦逃生閥｜紅燈靜默・暫停新倉（剩餘 N 日）]」。`ENTER_STAGE_1` 卡片註明使用者可自行於首輪限價窗手動補回 `SPY`／`QQQ`、系統不推播回補卡。狀態先存檔再推播，**推播失敗或頻道關閉不補送**（已接受的限制；封鎖仍依存檔狀態生效）。

**新倉封鎖查詢（`get_escape_valve_entry_block`）**：回傳 `None`（放行）或 `EscapeValveBlock(reason, read_failed)`。狀態 DB 例外、毀損、已納入者查無列、HY 或回撤狀態讀取失敗一律封鎖（`read_failed=True`）；非 `INACTIVE` 以政策標頭封鎖，靜默中改用中性標頭；`INACTIVE`（含未納入新使用者）另做即時複查：HY 有效層級為 🔴，或存檔的 `last_dd` 已達目前守門參數組（未知時取保守）的逼近上限則封鎖（`near_limit_armed=False` 時略過回撤部分）；缺值不封鎖。

---

## 4. 關鍵具名常數與物理約束

| 常數 | 值 | 說明 | 位置 |
| :--- | :--- | :--- | :--- |
| `TRADING_DAYS_PER_YEAR` | $252$ | 年化期數 | `market_analysis/downside_risk.py` |
| `DEFAULT_VAR_CONFIDENCE` | $0.95$ | VaR / CVaR 信賴水準 | 同上 |
| `MIN_VAR_SAMPLES` | $60$ | 歷史模擬的最低樣本數；95% 下左尾僅 3 筆，再少只是在描述單一事件 | 同上 |
| `_DOWNSIDE_DEV_EPS` | $10^{-7}$ | 年化下行差低於此值視同 0（Sortino 回傳 0.0），吸收 8 位小數捨入殘差 | 同上 |
| 回測 MAR / $R_f$ | $4.5\%$ | 2025 年無風險利率基準，兼作 Sortino 的 MAR | `calibration/static_allocation_backtest.py` |
| 減碼權重上限 | $w \le 1$ | 本引擎不使用槓桿，$w > 1$ 只會是估計雜訊，放行會讓對照組憑空虛增 | 同上 |
| `LOOKBACK_DAYS` | $252$ | 模擬報酬序列長度 | `market_analysis/downside_monitor.py` |
| `SORTINO_WINDOWS` | $(63, 252)$ | 戰報顯示的 Sortino 視窗（一季、一年） | 同上 |
| `DRAWDOWN_TIERS` | $(10\%, 15\%, 20\%)$ | 距一年高點的回撤階梯（PRE_CALIBRATION） | 同上 |
| `DRAWDOWN_REARM_BUFFER` | $2.5\%$ | 重新武裝緩衝（PRE_CALIBRATION） | 同上 |
| `CVAR_BUDGET_PER_RISK_LIMIT` | $0.20$ | 1 日 CVaR95 預算 = risk_limit × 此係數（PRE_CALIBRATION） | 同上 |
| `CVAR_SHORT_WINDOW` / `CVAR_BASELINE_DAYS` | $63$ / $60$ | 尾部體制轉換的短窗與基準天數 | 同上 |
| `CVAR_EXPANSION_RATIO` | $1.5$ | 尾部體制轉換倍數（PRE_CALIBRATION） | 同上 |
| `_FALLBACK_OPTION_DELTA` | $\pm 0.5$ | 舊期權資料缺原始 Delta 時的近似（Call 正、Put 負） | `services/downside_risk_service.py` |
| `_MIN_LIVE_PRICE_COVERAGE` | $80\%$ | 盤中報酬所需的即時報價權重覆蓋率 | 同上 |
| `MDD_YELLOW_DD` | $-0.065$ ($-6.5\%$) | 30D 滾動回撤黃燈降檔門檻（第一段 15 股、Tier 1 單槽） | `nexus_core/market_analysis/mdd_guard.py` |
| `MDD_RED_DD` | $-0.090$ ($-9.0\%$) | 30D 滾動回撤紅燈鎖定門檻（需 `red_armed=True`） | `nexus_core/market_analysis/mdd_guard.py` |
| `REGIME_PROFILE_AGGRESSIVE.mdd_yellow_dd` / `.mdd_red_dd` / `.mdd_design_target_dd` | $-0.100$ / $-0.140$ / $-0.160$ | 擴張組黃燈、紅燈（再武裝）與設計目標；基準組為 $-0.065$ / $-0.090$ / $-0.100$ | `nexus_core/market_analysis/regime_profile.py` |
| `UPGRADE_DEBOUNCE_EOD_COUNT` | $3$ | 升為擴張組所需的連續交易日收盤數 | `nexus_core/market_analysis/regime_profile.py` |
| `MDD_EPS` | $10^{-12}$ | 30D 回撤守門浮點比較容差（閾值與覆蓋率皆套用） | `nexus_core/market_analysis/mdd_guard.py` |
| `MDD_WINDOW_SIZE` | $30$ | 30D 滾動回撤視窗長度（NYSE 交易日） | `nexus_core/market_analysis/mdd_guard.py` |
| `RED_LOCKOUT_TRADING_DAYS` | $3$ | 紅燈強制鎖定交易日數（T+1..T+3 鎖定，T+4 解除） | `nexus_core/market_analysis/mdd_guard.py` |
| `MDD_MIN_LIVE_COVERAGE` | $0.8$ ($80\%$) | 30D 回撤守門盤中即時報價覆蓋率下限 | `nexus_core/market_analysis/mdd_guard.py` |

---

## 5. 邊界條件、風控熔斷與例外處理

- **下行差為 0**（整段期間沒有任何一期低於 MAR）：`sortino_ratio()` 回傳 $0.0$ 而非無限大，避免排序與比較失去意義。判定以年化下行差 $\le 10^{-7}$（`_DOWNSIDE_DEV_EPS`）為準，涵蓋現金腿等序列經 8 位小數捨入後與 MAR 僅差捨入殘差的情形；此容忍值遠低於任何真實報酬序列的下行差，對真實資料無影響。
- **VaR / CVaR 樣本不足**：`historical_var_cvar()` 回傳 `None`，呼叫端必須視為「無法評估」而非「零風險」；回測報告在此情況填 $0.0$。
- **左尾仍為正報酬**：VaR / CVaR 以 $0$ 為下限，不回報負的損失。
- **非有限值**：NaN / inf 在計算前濾除。
- **淨值非正**：幾何年化報酬回傳 $-1.0$；MDD 對非正高點視為 $0$ 回撤。
- **Sortino 定義修正使既有回測數字改變**：這是預期行為。總報酬與 MDD 不受影響；早期文件中的 Sortino 值不得與新值直接比較。
- **期權以 Delta 等值近似**：忽略 Gamma / Vega，對深價外或臨到期合約會低估尾部；`TradeMetadata.delta` 為舊資料的 `None` 時以 $\pm 0.5$ 近似，直到下一次 `refresh_portfolio_greeks`。
- **盤中不抓歷史**：盤中檢查只使用 08:45 預熱或 16:15 建好的快取序列；程序在盤中重啟且尚未預熱時，當天盤中不檢查，16:15 收盤任務照常執行。
- **盤中建構丟棄今日 K 棒**：yfinance 日線在盤中會含未完成的今日 K 棒，建構時丟棄，使「最後收盤價」恆為前一交易日收盤。
- **頻道關閉不前進武裝狀態**：推播未送達時回撤階梯狀態不前進，使用者重新開啟後仍會收到仍在回撤中的階梯。武裝狀態鍵刻意使用 `downside_state_` 前綴（不在 03:00 ET 去重清理白名單內），否則三天後會在仍處回撤中時重複推播同一階。
- **30D MDD 守門 fail-closed 與推播不遺失**：
  - 任一持股／期權口數缺值、現金儲備未設定或讀取失敗、`base_date` 不連續、日線缺 K 棒或非正值、或盤中即時報價覆蓋率 $< 80\%$ 時，`eod_reading`／`intraday_reading` 一律回傳 `None`，不轉換狀態（絕不把缺值當 0）。
  - 收盤時若本日 NAV 快照缺漏或 `ok=False`，不得以前一日讀值轉換燈號，但仍推進紅燈鎖定期（`trade_date > red_lockout_until` 時解除）與補送未送達推播。
  - `is_red_lockout_active` 與 `mdd_guard_state` 讀取（含資料毀損拋 `ValueError`）任何失敗一律 **fail-closed 視為紅燈鎖定**，阻擋新倉推播；戰報若狀態讀取失敗顯示「讀取失敗（新倉推播暫停，fail-closed）」，現金儲備未設定顯示「現金儲備未設定，MDD 守門停用」。
  - `pending_push` 隨狀態先存檔，僅在 `notify(risk_portfolio_downside)` 回傳 `True` 時清除；頻道關閉時保留待後續補送（過期的紅燈待推播絕不補發清倉訊息；尚未送達的紅燈推播不得被黃燈覆蓋）。去重前綴 `mdd_guard_` 已列入 `database/cache.py` 每日清理白名單。
- **遷移順序**：`v082` 依賴遷移執行器「只套用大於目前最大版本」的行為；部署時必須先套用 `v081`（通知頻道分類重整），否則 `v081` 會被永久跳過。
- **判讀政策**：若新判準推翻既有預設（例如 `RiskAppetite.AGGRESSIVE` 的採用前提），只在文件與報告中標記並交由人工決策，不自動變更預設值。

---

## 6. 核心程式碼檔案路徑關聯

- `nexus_core/market_analysis/downside_risk.py`：下行差、Sortino、MDD、歷史模擬 VaR / CVaR 的單一權威實作（numpy 葉模組）；`sharpe_ratio()` 僅供回測描述。
- `nexus_core/tests/unit/test_downside_risk.py`：全樣本分母、MAR 界線、上行波動不影響 Sortino、VaR / CVaR 手算、下行差線性縮放性質。
- `nexus_core/market_analysis/downside_monitor.py`：即時監控的純邏輯（快照、回撤階梯與重新武裝、CVaR 預算與體制轉換、NAV 快照報酬還原）與 PRE_CALIBRATION 常數。
- `nexus_core/services/downside_risk_service.py`：持倉曝險讀取、模擬報酬序列與快取、盤中 / 收盤檢查、NAV 快照寫入、戰報快照。
- `nexus_core/database/migrations/v082_add_portfolio_nav_daily.py`：`portfolio_nav_daily` 表。
- `nexus_core/cogs/embed_builders/alert_embeds/downside_alerts.py`：`create_portfolio_downside_alert_embed()`、`create_downside_snapshot_fields()`。
- `nexus_core/cogs/trading/pre_market.py`（08:45 預熱）、`cogs/trading/portfolio_monitor.py`（盤中檢查）、`cogs/trading/after_market.py`（16:15 收盤任務）、`cogs/analyst_agent.py`（盤後戰報快照）。
- `nexus_core/tests/unit/test_downside_monitor.py`、`test_downside_risk_service.py`：階梯與重新武裝、CVaR 只在進入時推播、加碼不被算成報酬、盤中只走快取、頻道關閉不前進狀態。
- `nexus_core/market_analysis/mdd_guard.py`：30D 滾動回撤守門純邏輯（D2 現金流中性淨值指數、狀態機、`effective_view`、戰報欄位格式化與常數）。
- `nexus_core/services/mdd_guard_service.py`：MDD 守門唯讀查詢（`is_red_lockout_active`、`get_effective_mdd_view`、`build_mdd_report_field`）與收盤／盤中判定推播（`run_mdd_eod_job`、`run_mdd_intraday_checks`）。
- `nexus_core/market_analysis/regime_profile.py`、`nexus_core/services/regime_profile_service.py`、`nexus_core/database/regime_profile_state.py`：基準／擴張守門參數組、降檔遲滯與狀態讀寫。
- `nexus_core/database/mdd_guard_state.py`、`nexus_core/database/migrations/v102_add_mdd_guard_state.py`：`mdd_guard_state` 狀態表與遷移。
- `nexus_core/cogs/embed_builders/alert_embeds/mdd_alerts.py`：`create_mdd_yellow_embed()`、`create_mdd_red_embed()`。
- `nexus_core/market_analysis/escape_valve.py`、`nexus_core/database/escape_valve_state.py`、`nexus_core/database/migrations/v110_add_escape_valve_state.py`：極端防禦逃生閥狀態機、狀態讀寫與遷移（含 `v111` 納入名單）。
- `nexus_core/services/escape_valve_service.py`、`nexus_core/cogs/embed_builders/alert_embeds/escape_valve_alerts.py`：逃生閥收盤評估、通知與新倉封鎖查詢。
- `nexus_core/market_analysis/mdd_lockout_policy.py`：紅燈鎖定攔截、出場轉 `BOXX` 改寫與盤中報價萃取（`extract_mdd_quotes`）。
