# 推播引擎 v2.2 技術規格書（靜默防火牆、大盤體制路由與通道進場評估）

> 狀態：**乾跑中（dry-run only）**。本引擎的所有新推播一律只寫入乾跑決策日誌（`push_engine_dry_run_log`；該表每一列都是乾跑判定，無 `mode` 欄），**不發送任何 Discord 私訊（DM）**。既有的閘門與推播路徑完全不變，本規格與它們並行存在，尚未取代任何一條。
>
> 本版涵蓋已合併的部分：第一層（靜默防火牆）、第二層（Regime A／B／C 路由器）、附錄 A（狀態表）、附錄 B（排程時刻對照）、第三層的共通否決積木，以及通道 1／2／3 的進場評估器（純函式）。**通道的執行端尚未接線**：自選清單的執行期掃描（取得各通道輸入、呼叫評估器）為後續工作，目前評估器只能由測試或乾跑呼叫端以固定輸入驅動。出場判定、推播卡片與排程動作的實際執行屬「後續階段補齊」，本文不描述。

## 1. 核心哲學與適用市場環境

### 1.1 設計目標

推播引擎的目標是把「何時可以推、推什麼」拆成三層純函式，每一層只回答一個問題：

1. **第一層：靜默防火牆**（`silence_gate.py`、`clock.py`）。現在這個時刻、這一天的狀態，允不允許發出一則新倉訊息？
2. **第二層：體制路由器**（`router.py`）。大盤在 Gamma Flip 之上還是之下？哪些通道（Channel）此刻可以開？
3. **第三層：通道與共通否決**（`common.py` 為共用積木；`channel1_right_side.py`、`channel2_stage0.py`、`channel3_rs_leader.py` 為通道 1／2／3 的進場評估器）。評估器只回答「此刻此標的符不符合進場條件、建議幾股、停損在哪」；出場判定與推播卡片屬「後續階段補齊」。

三層都是**純函式**：不做 I/O、不讀資料庫、不連網、不呼叫 `now()`；時間與狀態一律由呼叫端傳入。這讓每一條規則都可以用固定輸入逐項單元測試，也讓乾跑日誌能完整重現當時的判定。

### 1.2 適用市場環境

- 只針對美股常規交易時段（America/New_York，以下稱 ET）。非交易日、半日市、開盤價差期與動能斷層期一律不發新倉訊息。
- 大盤以 SPY 作為 SPX 的代理（見 §5.1 的命名假設），以 Gamma Flip 為體制分界：
  - **Regime A**：現貨在 Flip 之上（緩衝 ≥ 0%），只開放通道 1。
  - **Regime B**：現貨在 Flip 之下但未達深層破位，開放通道 2／3，僅允許 −1x 避險。
  - **Regime C**：深層破位三重硬鎖成立，封鎖所有新倉通道，只開放 P0 避險路徑。
  - **UNKNOWN**：輸入不足以判定時，所有通道旗標皆為 `False`（fail-closed）。

### 1.3 與既有規格的關係

本引擎不修改任何既有閘門。它沿用既有常數（深層破位門檻、財報隔離天數、−1x 避險比例區間），不重複寫死數字；差異與並存關係見 §5.3 的「與既有規格之差異對照」。相關既有規格：[`01_regime_routing_matrix.md`](01_regime_routing_matrix.md)、[`10_multi_timeframe_squeeze_entry.md`](10_multi_timeframe_squeeze_entry.md)。

## 2. 數學模型與量化推導

### 2.1 SPX 緩衝

令 $S$ 為現貨（SPY 代理），$F$ 為 Gamma Flip，緩衝以百分比表示：

$$
\text{buffer} = \frac{S - F}{F} \times 100\%
$$

實作上取既有函式 `compute_gamma_flip_breach_pct`（跌破幅度，正值代表現貨在 Flip 之下）的負值：$\text{buffer} = -\text{breach}$。現貨或 Flip 缺失、非有限或非正時回傳 `None`，體制為 UNKNOWN。

### 2.2 Regime C 深層破位三重硬鎖

令 $\varepsilon = 10^{-9}$。三個條件**同時**成立才是 Regime C：

$$
\text{RegimeC} \iff \big(\text{buffer} < -1.0\%\big) \;\wedge\; \big(\text{VIX} \ge 22.0\big) \;\wedge\; \big(\text{VTS} > 1.00\big)
$$

判定委託既有函式 `is_deep_breakdown_triple_lock`：破位幅度為嚴格大於 $1.0\% + \varepsilon$、VIX 為 $\ge 22.0 - \varepsilon$、VTS 為嚴格大於 $1.00 + \varepsilon$。三者任一缺失（非有限值）不成立。

### 2.3 Regime A 與 unlock_full_cc

$$
\text{RegimeA} \iff \text{buffer} \ge 0\%
$$

$$
\text{unlock\_full\_cc} \iff \big(\text{buffer} > 1.5\% + \varepsilon\big) \;\wedge\; \big(\text{cc\_open\_blocked} = \text{False}\big)
$$

`unlock_full_cc` 只在 Regime A 內才可能為真；`cc_open_blocked` 為 `None`（未知）視同被擋，不解鎖。解鎖條件為**嚴格大於** 1.5%，剛好等於 1.5% 不解鎖。

### 2.4 Regime B 與 −1x 避險區間

不屬於 C 也不屬於 A 的情況（$-1.0\% \le \text{buffer} < 0\%$，或深層破位但 VIX／VTS 已知且未達三重硬鎖）一律為 B。B 回傳的 −1x（PSQ／SH）建議比例區間取自既有常數 `TIER1_PSQ_MIN_PCT`～`TIER1_PSQ_MAX_PCT`，即 $[10\%, 30\%]$。

### 2.5 UNKNOWN 的 fail-closed 條件

若 $\text{buffer} < -1.0\% - \varepsilon$ 但 VIX 或 VTS 未知，無法排除 Regime C，**不得誤判為 B**，回傳 UNKNOWN。

### 2.6 總經黑窗

令事件時間為 $T$（UTC）。Tier-1 事件的黑窗為半開區間，Tier-2 同理：

$$
\text{Blackout}_1 = [\,T - 8\,\text{h},\; T + 30\,\text{min}\,), \qquad \text{Blackout}_2 = [\,T - 4\,\text{h},\; T + 30\,\text{min}\,)
$$

總經日曆未知（`calendar_known = False`）時 fail-closed，視為黑窗。

### 2.7 冷卻階級與到期

階級（rank）由優先級與階段組成，$\text{order}(P2)=1,\ \text{order}(P1)=2,\ \text{order}(P0)=3$：

$$
\text{rank} = 10 \cdot \text{order}(\text{priority}) + \text{stage}, \qquad \text{stage} \in \{0, 1, 2, \dots\}\ (\text{缺值視為 } 0)
$$

冷卻到期時間為 $t_{\text{until}} = t_{\text{now}} + 60\,\text{min}$。新請求被冷卻擋下的條件：

$$
t_{\text{now}} < t_{\text{until}} \;\wedge\; \text{rank}_{\text{new}} \le \text{rank}_{\text{cooldown}}
$$

只有階級嚴格高於既有冷卻者（升級）才能在冷卻期內放行並覆寫冷卻。

### 2.8 尾盤核心與盤後掃描時刻

令收盤時間為 $C$（常規日 16:00 ET，半日市為實際收盤時間）：

$$
t_{\text{tail core}} = C - 30\,\text{min}, \qquad t_{\text{post scan}} = C + 15\,\text{min}
$$

常規日分別為 15:30 與 16:15。收盤時間未知時以 16:00 計。

### 2.9 第三層共通否決（積木）

共通否決在 `common.py`，三個通道共用，皆為純函式：

- 財報隔離：財報日與 ET 今日相差 $0 \sim 2$ 個日曆日（≈ 48 小時）否決；財報日未知放行並附「財報日未知」備註；已過去的財報日不影響。
- 資料新鮮度：使用快取資料、GEX 資料年齡未知、GEX 年齡超過 30 分鐘、15 分 K 微觀資料不可用，皆否決。
- Max Pain 正乖離：$(S - \text{MP}) / \text{MP} \times 100\%$ 超過通道上限否決（CH1 與 STAGE0 為 15.0%，RS_LEADER 為 25.0%）；Max Pain 缺失或降級也否決。
- 資料有效性：現價非有限值時否決（「現價無效」）；Max Pain 降級與 Max Pain 缺失是兩條獨立原因，且依序只回報其一（降級優先）。

通道本體的進場評估見 §2.10～§2.12。原因的累積方式各通道不同：通道 1 累積全部原因；通道 2 在資料否決（價格、NAV、ATR 或持倉佔比無效）時立即回傳，否則累積；通道 3 遇到第一個失敗即回傳（共通否決的多條原因一次回傳；見 §3.5）。

### 2.10 通道 1：右側三段式建倉（僅 Regime A）

段位由持有段位 `held_stage` 決定：`None`／0 → 第一段、1 → 第二段、2 → 第三段；其他值（已滿倉的 3、負數等）視為段位無效，回傳 `BLOCKED`。三段目標股數為 `CH1_STAGE_SHARES = {1: 30, 2: 40, 3: 30}`，合計 `CH1_FULL_SHARES = 100`（Q19：以 100 股為整手單位；`CH1_FULL_SHARES` 僅是三段之和的記錄，評估邏輯不直接引用）。`held_stage = 0`（第 0 段試單部位）進第一段時，目標股數為補齊至 30 股的差額。

令 $S$ 為現價，$W$ 為目標牆（第一段為 `call_wall`，第二、三段為 `new_call_wall`），$C_{\text{STO}}$ 為 STO 封頂價（可缺），目標價 $P^{*}$ 取兩者較小值（只有 $W$ 有效時才計算）：

$$
P^{*} = \min(W,\ C_{\text{STO}}), \qquad \text{Reward} = P^{*} - S, \qquad \text{room} = \frac{\text{Reward}}{S} \times 100\%
$$

風險取三者最大值，並以 8% 為上限；停損為現價減風險：

$$
\text{Risk} = \max\big(2.5 \times \text{ATR}_{15m},\ 2.0\% \times S,\ S - L_{\text{inv}}\big), \qquad \text{Risk} \le 8.0\% \times S + \varepsilon, \qquad \text{Stop} = S - \text{Risk}
$$

其中 $L_{\text{inv}}$ 為結構失效線；結構失效線或 ATR15 缺失（或 ATR15 ≤ 0）時直接否決、不計算風險（fail-closed）。報酬風險比：

$$
\text{R/R} = \frac{\text{Reward}}{\text{Risk}}
$$

第一段 R/R 門檻為 $\ge 1.50 - \varepsilon$（Q2：計畫預設值）；`strict_mode = True` 時改為 $\ge 2.20 - \varepsilon$。非嚴格模式下仍會在備註記錄「嚴格模式（R/R ≥ 2.20）通過／未通過」。第二段 R/R 固定要求 $\ge 2.20 - \varepsilon$；第三段不檢查 R/R。第一段動能（Q6）：W、3D、65m 須皆 > 0，日線 D 須 $\ge 0$（含 0；D 顏色為 Golden 時僅附備註）。

加碼鎖（皆含 $\varepsilon = 10^{-9}$ 容差）：

$$
\text{1→2 鎖：}\ S \ge \bar{P}_1 \times 1.01 - \varepsilon\ \ \vee\ \ S \ge \bar{P}_1 + 0.5 \times \text{ATR}_{15m} - \varepsilon
$$

$$
\text{2→3 鎖：}\ S > \bar{P}_{\text{total}}\ \ \wedge\ \ \text{Stop}_{\text{merged}} \ge \bar{P}_{\text{total}} - \varepsilon, \qquad S < W_{\text{new}} \times (1 - 0.5\%)
$$

$\bar{P}_1$ 為第一段均價，$\bar{P}_{\text{total}}$ 為總均價，$\text{Stop}_{\text{merged}}$ 為合併後新停損。第三段的 0.5% 牆緩衝（Q18）實際上恆被 1.5% 牆距鎖涵蓋，兩者並存是為了對應規格的兩條文字。

### 2.11 通道 2：第 0 段受控左側試單（僅 Regime B）

令 $P_c$ 為前收、$P_o$ 為今開、$L$ 為盤中低點。殺幅（pin depth）以前收與今開中較高者起算：

$$
\text{drop} = \max(P_c, P_o) - L, \qquad \text{drop} \ge 1.5 \times \text{ATR}_{1D} - \varepsilon
$$

停損以盤中低點（若有 LVN 下緣且為有限值則取兩者較低）再下移 2.0%（Q16）：

$$
\text{Stop} = \min(L,\ L_{\text{LVN}}) \times (1 - 2.0\%), \qquad \text{Risk} = S - \text{Stop}, \qquad \text{R/R} = \frac{T_{\text{up}} - S}{\text{Risk}} \ge 1.50 - \varepsilon
$$

$T_{\text{up}}$ 為上方目標價，由呼叫端提供，計畫定義為 min(Gamma Flip, 首道 CallWall)（Q16）；缺失時 R/R 無法計算、視為不足；反彈 R/R 須 ≥ 1.50。股數取四個上限的最小值，再以虧損上限逐股回退校正：

$$
n = \min\Big(15,\ \Big\lfloor \tfrac{6\% \cdot \text{NAV}}{S} \Big\rfloor,\ \Big\lfloor \tfrac{(12\% - u)^{+} \cdot \text{NAV}}{S} + \varepsilon \Big\rfloor,\ \Big\lfloor \tfrac{0.2\% \cdot \text{NAV}}{\text{Risk}} \Big\rfloor\Big)
$$

$u$ 為現有第 0 段持倉合計佔 NAV 的百分比。若 $n \cdot (S - \text{Stop}) / \text{NAV} > 0.2\% + \varepsilon$，則逐股減一直到符合；$n < 1$ 即否決。資金佔比 $= n \cdot S / \text{NAV} \times 100\%$。目標股數區間 10～15 股中，10 只是備註門檻：$n < 10$ 仍可進場，但附「受上限壓縮」備註。

### 2.12 通道 3：RS Leader 小倉突擊（僅 Regime B）

令 $W_0$ 為原 CallWall、$W_1$ 為新 CallWall。突破判定與逼近觀察（Q17：2.0%）：

$$
\text{突破} \iff \text{放量突破旗標} \wedge S > W_0, \qquad \text{WATCH} \iff \text{非突破} \wedge 0 < \frac{W_0 - S}{W_0} \times 100\% \le 2.0\% + \varepsilon
$$

進場另須 $W_1 > W_0$ 且 $W_1 > S$。風險與股數（無結構失效線，也不計算 R/R）：

$$
\text{Risk} = \max\big(2.0 \times \text{ATR}_{15m},\ 2.0\% \times S\big) \le 10.0\% \times S + \varepsilon, \qquad \text{Stop} = S - \text{Risk}
$$

$$
n = \min\Big(\Big\lfloor \tfrac{10\% \cdot \text{NAV}}{S} \Big\rfloor,\ \Big\lfloor \tfrac{1.0\% \cdot \text{NAV}}{\text{Risk}} \Big\rfloor\Big)
$$

$n \le 0$ 即否決。同時最多持有 1 檔（`RS_MAX_ACTIVE`），已有任何 RS Leader 持倉時回傳 `BLOCKED`。

## 3. 決策邏輯與狀態機 / 流程圖

### 3.1 第二層：體制路由器

判定順序嚴格為 if／elif／else：C → UNKNOWN（深層破位但輸入未知）→ A → B。

```mermaid
flowchart TD
    IN["route_regime(spot, gamma_flip, vix, vts_ratio, cc_open_blocked)"] --> BUF{"緩衝可計算?<br/>(現貨與 Flip 有效)"}
    BUF -- 否 --> UNK1["UNKNOWN<br/>所有通道旗標 False"]
    BUF -- 是 --> C1{"深層破位三重硬鎖?<br/>buffer &lt; -1.0%<br/>VIX ≥ 22.0<br/>VTS &gt; 1.00"}
    C1 -- 是 --> RC["Regime C<br/>通道 1/2/3 全封鎖<br/>allow_minus3x = True<br/>allow_inverse_etf = True"]
    C1 -- 否 --> C2{"buffer &lt; -1.0%<br/>且 VIX 或 VTS 未知?"}
    C2 -- 是 --> UNK2["UNKNOWN<br/>無法排除 C，不得判 B"]
    C2 -- 否 --> A1{"buffer ≥ 0%?"}
    A1 -- 是 --> RA["Regime A<br/>僅通道 1<br/>unlock_full_cc 視條件"]
    A1 -- 否 --> RB["Regime B<br/>通道 2/3 開放、通道 1 封鎖<br/>禁 -3x，僅 -1x（PSQ/SH）"]
```

各體制的旗標一覽：

| 體制 | 通道 1 | 通道 2 | 通道 3 | −3x | 反向 ETF | −1x 區間 |
| :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| A | 開 | 關 | 關 | 關 | 關 | 無 |
| B | 關 | 開 | 開 | 關 | 開 | 10%～30% |
| C | 關 | 關 | 關 | 開 | 開 | 無 |
| UNKNOWN | 關 | 關 | 關 | 關 | 關 | 無 |

通道 1／2／3 的進場評估見 §3.5；出場判定為「後續階段補齊」。

### 3.2 第一層：靜默防火牆

`evaluate_silence_gate` **蒐集所有阻擋原因、不短路**；`allowed` 為「無任何原因」。

```mermaid
flowchart TD
    REQ["SignalRequest + now + SessionContext<br/>+ 總經事件 + 每日計數 + 冷卻紀錄"] --> TZ{"now 帶時區?"}
    TZ -- 否 --> ERR["拋出 ValueError<br/>（含白名單路徑）"]
    TZ -- 是 --> M3{"kind = MINUS3X_BUY<br/>且今日多單已停損?"}
    M3 -- 是 --> R1["加入原因：−3x 買入鎖定<br/>（P0 也適用）"]
    M3 -- 否 --> WL
    R1 --> WL{"白名單?<br/>priority = P0 或 kind ∈ WHITELIST_KINDS"}
    WL -- 是 --> KEY
    WL -- 否 --> S1{"交易日?"}
    S1 -- 否 --> R2["原因：非交易日"]
    S1 -- 是 --> S2{"半日市?<br/>收盤 &lt; 16:00 ET"}
    S2 -- 是 --> R3["原因：半日市全日禁止新倉"]
    S2 -- 否 --> S3{"在正規時段內?"}
    S3 -- 否 --> R4["原因：非正規交易時段"]
    S3 -- 是 --> S4{"09:30-10:00 ET?"}
    S4 -- 是 --> R5["原因：開盤點差期"]
    S4 -- 否 --> S5{"10:00-11:30 ET?"}
    S5 -- 是 --> R6["原因：動能斷層期"]
    S5 -- 否 --> MB
    R2 --> MB
    R3 --> MB
    R4 --> MB
    R5 --> MB
    R6 --> MB
    MB["總經黑窗檢查<br/>（日曆未知 fail-closed）"] --> CB["每日 2 筆熔斷檢查"]
    CB --> CD["冷卻檢查<br/>now &lt; until 且 rank ≤ 冷卻 rank"]
    CD --> KEY{"無任何原因<br/>且有冷卻鍵?"}
    KEY -- 是 --> NCD["放行並寫入新冷卻<br/>until = now + 60 分鐘"]
    KEY -- 否 --> END["回傳 GateDecision"]
    NCD --> END
```

白名單（`WHITELIST_KINDS`）為 `PRE_EXECUTION_REMINDER`、`SCHEDULED_EXECUTION`、`BOXX_SWEEP`、`EXIT`、`CC_CLOSE`；另外所有 P0 也視為白名單。白名單請求**略過**交易日、半日市、時段、黑窗、每日熔斷與冷卻檢查，**唯一例外**是 −3x 停損鎖（連 P0 也被擋）。

### 3.3 附錄 A：狀態表（`push_engine_state.py`）

六張表中，五張帶 `mode`（`DRY_RUN`｜`LIVE`），本輪僅寫入 `DRY_RUN`；`push_engine_dry_run_log` 沒有 `mode` 欄（每一列都是乾跑判定）：

| 表 | 主鍵／唯一鍵 | 用途 |
| :--- | :--- | :--- |
| `push_engine_daily_state` | (user_id, mode) | 每日計數：`active_trades_today`、`has_long_stopout_today` |
| `push_engine_positions` | (user_id, mode, symbol) | 引擎持倉與所屬通道（CH1／STAGE0／RS_LEADER）、階段、突破牆 |
| `push_engine_cc_flags` | (user_id, mode, symbol) | 各標的是否有進行中的備兌買權 |
| `push_engine_cooldown` | (user_id, mode, cooldown_key) | 冷卻階級與到期時間（UTC） |
| `push_engine_scheduled_actions` | UNIQUE (user_id, mode, symbol, action_kind, execute_trade_date) | 排程動作佇列，狀態 PENDING／REMINDED／EXECUTED／CANCELLED |
| `push_engine_dry_run_log` | id | 乾跑決策日誌：事件種類、通道、標的、優先級、體制、判定、原因 JSON、附帶資料 JSON |

**惰性每日重置**：呼叫端傳入 ET 的 `session_date`。讀取時若存列的 `trade_date` 與 `session_date` 不同，回傳 0／False；寫入以 UPSERT 同步重置另一欄位（`increment_active_trades` 跨日重置計數為 1 並清除停損旗標；`mark_long_stopout` 跨日重置計數為 0）。沒有定時重置工作。

時間欄位為 UTC `YYYY-MM-DD HH:MM:SS`，交易日為 ET `YYYY-MM-DD`，標的一律大寫儲存。寫入一律經 `database.connection` 的單一寫入者；讀取使用 `get_read_connection()`。乾跑日誌寫入失敗只記錄 log、不中斷主流程。遷移為 v100（`v100_add_push_engine_state.py`），全部使用 `CREATE TABLE IF NOT EXISTS`。

### 3.4 附錄 B：排程時刻對照（UTC+8 ↔ ET）

規格中的節點皆為**固定 ET 時間**；UTC+8 為換算結果：美東冬令（EST）時 UTC+8 = ET + 13 小時，夏令（EDT）時 UTC+8 = ET + 12 小時。「+1」表示 UTC+8 的隔日。

| 節點 | ET（固定） | UTC+8 冬令 | UTC+8 夏令 | 說明 |
| :--- | :--- | :--- | :--- | :--- |
| 開盤 | 09:30 | 22:30 | 21:30 | `SESSION_OPEN_ET`，開盤價差期起點 |
| 執行前提醒 | 09:55 | 22:55 | 21:55 | `PRE_EXECUTION_REMINDER_ET` |
| 執行 | 10:00 | 23:00 | 22:00 | `EXECUTION_ET`；開盤價差期終點、動能缺口期起點 |
| 開盤價差期 | 09:30–10:00 | 22:30–23:00 | 21:30–22:00 | `OPEN_SPREAD_WINDOW_ET`，禁止新倉 |
| 動能缺口期 | 10:00–11:30 | 23:00–00:30（+1） | 22:00–23:30 | `MOMENTUM_GAP_WINDOW_ET`，禁止新倉 |
| 確認期 | 11:30–15:20 | 00:30–04:20（+1） | 23:30–03:20（+1） | `CONFIRMATION_WINDOW_ET`，允許新倉 |
| 尾盤期 | 15:20–15:40 | 04:20–04:40（+1） | 03:20–03:40（+1） | `TAIL_WINDOW_ET` |
| 尾盤核心（常規日） | 15:30 | 04:30（+1） | 03:30（+1） | `TAIL_CORE_ET`；等於收盤前 30 分 |
| 收盤 | 16:00 | 05:00（+1） | 04:00（+1） | `REGULAR_CLOSE_ET` |
| 盤後掃描（常規日） | 16:15 | 05:15（+1） | 04:15（+1） | `POST_CLOSE_SCAN_ET`；等於收盤後 15 分 |
| 半日市交易時段 | 09:30–13:00 | 22:30–02:00（+1） | 21:30–01:00（+1） | 收盤 < 16:00 ET；全日禁止新倉 |
| 半日市尾盤核心 | 12:30 | 01:30（+1） | 00:30（+1） | 收盤 13:00 − 30 分 |
| 半日市盤後掃描 | 13:15 | 02:15（+1） | 01:15（+1） | 收盤 13:00 + 15 分 |

視窗皆為半開區間 $[\text{start}, \text{end})$。`utc8_window_label` 依日期自動判斷冬令或夏令並產生標籤。

### 3.5 第三層：通道 1／2／3 進場評估

三個評估器共用 `EntryEvaluation` 回傳型別，狀態為 `ENTRY`（可進場）、`WATCH`（僅通道 3 的逼近觀察）、`VETOED`（有鎖未過）、`BLOCKED`（體制、時窗、持倉等前置條件不成立）。ENTRY 的優先級為 P1，WATCH 為 P2。三者的差別在於如何累積原因：

- 通道 1：BLOCKED 檢查通過後，**累積所有**否決原因（共通否決、偽突破鎖、牆距鎖、風險鎖與各段專屬鎖），再統一判 `VETOED` 或 `ENTRY`。
- 通道 2：先累積 BLOCKED 原因；資料有效性失敗（價格、NAV、ATR 無效或持倉佔比無效）時**立即回傳** VETOED；其後的鎖 1、2、3 與 R/R、部位大小累積後統一判定。
- 通道 3：依序判斷、**遇到第一個失敗即回傳**（只有共通否決會一次回傳多條原因）。

#### 通道 1 流程

```mermaid
flowchart TD
    I1["evaluate_channel1(inputs, regime, now, strict_mode)"] --> B1{"Regime A<br/>且 allow_channel1?"}
    B1 -- 否 --> X1["BLOCKED：僅限體制 A"]
    B1 -- 是 --> B2{"在 11:30-15:20 ET?"}
    B2 -- 否 --> X2["BLOCKED：不在進場時窗"]
    B2 -- 是 --> B3{"held_stage ∈ {None, 0, 1, 2}?"}
    B3 -- 否 --> X3["BLOCKED：已滿倉或段位無效"]
    B3 -- 是 --> V0["共通否決 CH1<br/>財報／資料新鮮度／Max Pain ≤ 15%"]
    V0 --> V1["偽突破鎖<br/>現價 ≤ 鎖定牆 且 Skew 百分位 &gt; 90<br/>（第三段不套用；豁免見 §5.2）"]
    V1 --> V2["牆距鎖：到牆或 STO 上限空間 ≥ 1.5%<br/>且報酬 &gt; 0"]
    V2 --> V3["風險：ATR15 與結構失效線須存在<br/>風險 ≤ 8% 現價"]
    V3 --> ST{"目標段位"}
    ST -- "第一段" --> S1["W、3D、65m &gt; 0，D ≥ 0<br/>現價 &gt; 個股 Flip<br/>UOA 掃單階梯<br/>R/R ≥ 1.50（嚴格 2.20）<br/>0→1 鎖（僅 held_stage = 0）"]
    ST -- "第二段" --> S2["帶量突破原牆、原牆翻支撐<br/>新牆 &gt; 原牆 且 &gt; 現價<br/>現價 &gt; 原牆、R/R ≥ 2.20<br/>D &gt; 0 且淺藍擴張<br/>1→2 鎖"]
    ST -- "第三段" --> S3["現價 &lt; 新牆 × 0.995<br/>2→3 鎖（總均價、合併停損）<br/>unlock_full_cc"]
    S1 --> R1{"累積原因為空?"}
    S2 --> R1
    S3 --> R1
    R1 -- 否 --> VT["VETOED"]
    R1 -- 是 --> EN["ENTRY P1<br/>第一段 30 股（或補齊差額）／第二段 40／第三段 30"]
```

#### 通道 2 流程

```mermaid
flowchart TD
    I2["evaluate_channel2(inputs, regime, now)"] --> C0{"15:20-15:40 ET<br/>且 allow_channel2<br/>且未持有同標的<br/>且持有標的 &lt; 2 檔?"}
    C0 -- 否 --> X4["BLOCKED（原因一併列出）"]
    C0 -- 是 --> C1["共通否決 STAGE0<br/>Max Pain ≤ 15%"]
    C1 --> C2{"價格／NAV／ATR／持倉佔比有效<br/>且現價、NAV、ATR1D &gt; 0?"}
    C2 -- 否 --> X5["VETOED（立即回傳）"]
    C2 -- 是 --> L1["鎖 1：W &gt; 0 或週線 RSI ≤ 30<br/>且非基本面爆雷"]
    L1 --> L2["鎖 2：殺幅 ≥ 1.5×ATR1D<br/>且觸及支撐"]
    L2 --> L3["鎖 3：尾盤反轉 K<br/>且現價 ≥ 當日 VWAP"]
    L3 --> RR["停損 = min(低點, LVN 下緣) × 0.98<br/>反彈 R/R ≥ 1.50"]
    RR --> SZ["股數 = min(15, 單筆 6%, 總 12% 餘額, 虧損 0.2% NAV)<br/>零股允許；&lt; 1 股否決"]
    SZ --> R2{"累積原因為空?"}
    R2 -- 否 --> VT2["VETOED"]
    R2 -- 是 --> EN2["ENTRY P1 第 0 段<br/>附「零股不得開 CC 或 −3x」"]
```

#### 通道 3 流程

```mermaid
flowchart TD
    I3["evaluate_channel3(inputs, regime, now)"] --> D0{"allow_channel3?<br/>且無 RS Leader 持倉?"}
    D0 -- 否 --> X6["BLOCKED"]
    D0 -- 是 --> D1{"現價有效?<br/>W／3D／D 動能皆 &gt; 0?<br/>原 CallWall 有效?"}
    D1 -- 否 --> X7["VETOED"]
    D1 -- 是 --> D2{"放量突破<br/>且現價 &gt; 原 CallWall?"}
    D2 -- 否 --> D3{"低於原牆 0 ~ 2.0%?"}
    D3 -- 是 --> W3["WATCH P2（任何時間皆可）"]
    D3 -- 否 --> X8["VETOED：尚未突破"]
    D2 -- 是 --> D4{"在 11:30-15:20 ET?"}
    D4 -- 否 --> X9["BLOCKED：不在時窗"]
    D4 -- 是 --> D5{"新 CallWall &gt; 原牆<br/>且 &gt; 現價?"}
    D5 -- 否 --> X10["VETOED"]
    D5 -- 是 --> D6["共通否決 RS_LEADER<br/>Max Pain ≤ 25%"]
    D6 --> D7["風險 = max(2×ATR15, 2%×現價) ≤ 10%<br/>股數 = min(10% NAV, 1% NAV 風險)"]
    D7 --> E3["ENTRY P1（股數 ≥ 1，否則 VETOED）"]
```

## 4. 關鍵具名常數與物理約束

| 常數 | 值 | 說明 | 位置 |
| :--- | :--- | :--- | :--- |
| `REGIME_C_MAX_BUFFER_PCT` | −1.0 | Regime C 緩衝上限（嚴格低於）；取自 `-GAMMA_FLIP_DEEP_BREACH_PCT` | `nexus_core/market_analysis/push_engine/router.py` |
| `REGIME_C_MIN_VIX` | 22.0 | Regime C 最低 VIX（含）；取自 `DEEP_BREAKDOWN_MIN_VIX` | `nexus_core/market_analysis/push_engine/router.py` |
| `REGIME_C_MIN_VTS_EXCLUSIVE` | 1.0 | Regime C VTS 下限（嚴格大於）；取自 `DEEP_BREAKDOWN_MIN_VTS` | `nexus_core/market_analysis/push_engine/router.py` |
| `REGIME_A_MIN_BUFFER_PCT` | 0.0 | Regime A 最低緩衝（含） | `nexus_core/market_analysis/push_engine/router.py` |
| `UNLOCK_FULL_CC_MIN_BUFFER_PCT` | 1.5 | `unlock_full_cc` 緩衝門檻（嚴格大於） | `nexus_core/market_analysis/push_engine/router.py` |
| `TIER1_PSQ_MIN_PCT`／`TIER1_PSQ_MAX_PCT` | 10.0／30.0 | Regime B 的 −1x 建議比例區間（沿用既有常數） | `nexus_core/market_analysis/dynamic_rollover/regime_hedge_sizing.py` |
| `MACRO_TIER1_PRE_HOURS` | 8.0 | Tier-1 總經黑窗事前小時數 | `nexus_core/market_analysis/push_engine/silence_gate.py` |
| `MACRO_TIER2_PRE_HOURS` | 4.0 | Tier-2 總經黑窗事前小時數 | `nexus_core/market_analysis/push_engine/silence_gate.py` |
| `MACRO_POST_MINUTES` | 30.0 | 總經黑窗事後分鐘數 | `nexus_core/market_analysis/push_engine/silence_gate.py` |
| `MACRO_TIER1_TERMS` | 利率決策、FED DECISION、INTEREST RATE DECISION、CPI、非農就業、NONFARM、NON FARM | Tier-1 關鍵字（不分大小寫；刻意不用單獨的「FOMC」與「非農」，以免誤中會議紀要、經濟預測與小非農） | `nexus_core/market_analysis/push_engine/silence_gate.py` |
| `MACRO_TIER2_TERMS` | PCE、ISM、JOLT | Tier-2 關鍵字 | `nexus_core/market_analysis/push_engine/silence_gate.py` |
| `DAILY_CIRCUIT_BREAKER_MAX_TRADES` | 2 | 每日進行中交易數達此值即熔斷 | `nexus_core/market_analysis/push_engine/silence_gate.py` |
| `SIGNAL_COOLDOWN_MINUTES` | 60.0 | 冷卻時間（分鐘） | `nexus_core/market_analysis/push_engine/silence_gate.py` |
| `WHITELIST_KINDS` | PRE_EXECUTION_REMINDER、SCHEDULED_EXECUTION、BOXX_SWEEP、EXIT、CC_CLOSE | 靜默白名單訊息種類 | `nexus_core/market_analysis/push_engine/silence_gate.py` |
| `_PRIORITY_ORDER` | P2 = 1、P1 = 2、P0 = 3 | 冷卻階級的優先級權重（階級 = 權重 × 10 + stage） | `nexus_core/market_analysis/push_engine/silence_gate.py` |
| `OPEN_SPREAD_WINDOW_ET` | 09:30–10:00 | 開盤價差期 | `nexus_core/market_analysis/push_engine/clock.py` |
| `MOMENTUM_GAP_WINDOW_ET` | 10:00–11:30 | 動能缺口期（程式碼標籤為「動能缺口期」，防火牆原因文字為「動能斷層期」） | `nexus_core/market_analysis/push_engine/clock.py` |
| `CONFIRMATION_WINDOW_ET` | 11:30–15:20 | 確認期 | `nexus_core/market_analysis/push_engine/clock.py` |
| `TAIL_WINDOW_ET` | 15:20–15:40 | 尾盤期 | `nexus_core/market_analysis/push_engine/clock.py` |
| `SESSION_OPEN_ET` | 09:30 | 開盤時間 | `nexus_core/market_analysis/push_engine/clock.py` |
| `REGULAR_CLOSE_ET` | 16:00 | 常規收盤；早於此即為半日市 | `nexus_core/market_analysis/push_engine/clock.py` |
| `TAIL_CORE_ET` | 15:30 | 常規日尾盤核心 | `nexus_core/market_analysis/push_engine/clock.py` |
| `PRE_EXECUTION_REMINDER_ET` | 09:55 | 執行前提醒 | `nexus_core/market_analysis/push_engine/clock.py` |
| `EXECUTION_ET` | 10:00 | 執行時間 | `nexus_core/market_analysis/push_engine/clock.py` |
| `POST_CLOSE_SCAN_ET` | 16:15 | 常規日盤後掃描 | `nexus_core/market_analysis/push_engine/clock.py` |
| `_TAIL_CORE_OFFSET`／`_POST_CLOSE_OFFSET` | 30 分／15 分 | 尾盤核心＝收盤前 30 分；盤後掃描＝收盤後 15 分 | `nexus_core/market_analysis/push_engine/clock.py` |
| `_LOOKBACK_DAYS` | 10 | `session_anchor_date` 最多回溯天數 | `nexus_core/market_analysis/push_engine/clock.py` |
| `EARNINGS_LOCK_DAYS` | 2 | 財報隔離天數（ET 日曆日 0～2 ≈ 48 小時）；等於既有 `EARNINGS_ISOLATION_DAYS` | `nexus_core/market_analysis/push_engine/common.py` |
| `GEX_MAX_AGE_MINUTES` | 30.0 | GEX 資料年齡上限（分鐘） | `nexus_core/market_analysis/push_engine/common.py` |
| `MAX_PAIN_MAX_PREMIUM_PCT` | CH1 15.0、STAGE0 15.0、RS_LEADER 25.0 | Max Pain 正乖離上限（%） | `nexus_core/market_analysis/push_engine/common.py` |
| `MAX_PAIN_PREMIUM_EPS` | 1e-9 | 乖離比較容差，避免剛好等於上限被誤否決 | `nexus_core/market_analysis/push_engine/common.py` |
| `CH1_FULL_SHARES` | 100 | 通道 1 整手單位（Q19）；僅為三段之和的記錄，評估邏輯不直接引用 | `nexus_core/market_analysis/push_engine/channel1_right_side.py` |
| `CH1_STAGE_SHARES` | {1: 30, 2: 40, 3: 30} | 通道 1 三段目標股數 | `nexus_core/market_analysis/push_engine/channel1_right_side.py` |
| `CH1_MIN_RR` | 1.50 | 第一段 R/R 門檻（Q2，計畫預設值；含 ε 容差，≥） | `nexus_core/market_analysis/push_engine/channel1_right_side.py` |
| `CH1_STRICT_MIN_RR` | 2.20 | 第一段嚴格模式 R/R 門檻；非嚴格模式只在備註記錄是否達標 | `nexus_core/market_analysis/push_engine/channel1_right_side.py` |
| `CH1_STAGE2_MIN_RR` | 2.20 | 第二段 R/R 門檻（≥） | `nexus_core/market_analysis/push_engine/channel1_right_side.py` |
| `CH1_RISK_ATR15_MULT` | 2.5 | 風險 = max(2.5×ATR15, 2.0% 現價, 現價 − 結構失效線) | `nexus_core/market_analysis/push_engine/channel1_right_side.py` |
| `CH1_RISK_MIN_PCT` | 2.0 | 風險下限（% 現價） | `nexus_core/market_analysis/push_engine/channel1_right_side.py` |
| `CH1_RISK_MAX_PCT` | 8.0 | 風險上限（% 現價；超過否決，含 ε 容差） | `nexus_core/market_analysis/push_engine/channel1_right_side.py` |
| `CH1_WALL_MIN_ROOM_PCT` | 1.5 | 牆距鎖：到牆或 STO 上限的空間下限（%；低於否決） | `nexus_core/market_analysis/push_engine/channel1_right_side.py` |
| `CH1_SKEW_PCTL_MAX` | 90.0 | 偽突破鎖：Skew 百分位嚴格大於此值否決 | `nexus_core/market_analysis/push_engine/channel1_right_side.py` |
| `CH1_ADD_MIN_GAIN_RATIO` | 1.01 | 1→2 鎖：現價 ≥ 第一段均價 × 1.01 | `nexus_core/market_analysis/push_engine/channel1_right_side.py` |
| `CH1_ADD_ATR15_MULT` | 0.5 | 1→2 鎖：或現價 ≥ 第一段均價 + 0.5×ATR15 | `nexus_core/market_analysis/push_engine/channel1_right_side.py` |
| `CH1_STAGE3_WALL_BUFFER_PCT` | 0.5 | 第三段（Q18）：現價須低於新 CallWall × (1 − 0.5%) | `nexus_core/market_analysis/push_engine/channel1_right_side.py` |
| `_EPS`（通道 1） | 1e-9 | 通道 1 比較容差 | `nexus_core/market_analysis/push_engine/channel1_right_side.py` |
| `STAGE0_MAX_TICKERS` | 2 | 第 0 段最多同時持有標的數；已達即 BLOCKED | `nexus_core/market_analysis/push_engine/channel2_stage0.py` |
| `STAGE0_MAX_TOTAL_PCT` | 12.0 | 第 0 段合計資金上限（% NAV） | `nexus_core/market_analysis/push_engine/channel2_stage0.py` |
| `STAGE0_MAX_SINGLE_PCT` | 6.0 | 第 0 段單筆資金上限（% NAV） | `nexus_core/market_analysis/push_engine/channel2_stage0.py` |
| `STAGE0_TARGET_SHARES_MIN／STAGE0_TARGET_SHARES_MAX` | 10／15 | 目標股數區間；上限 15 為硬上限，下限 10 僅為備註門檻 | `nexus_core/market_analysis/push_engine/channel2_stage0.py` |
| `STAGE0_PIN_ATR1D_MULT` | 1.5 | 殺幅門檻：max(前收, 今開) − 盤中低點 ≥ 1.5×ATR1D | `nexus_core/market_analysis/push_engine/channel2_stage0.py` |
| `STAGE0_STOP_BUFFER_PCT` | 2.0 | 停損緩衝（Q16）：停損 = 低點 × (1 − 2.0%) | `nexus_core/market_analysis/push_engine/channel2_stage0.py` |
| `STAGE0_STOP_BUFFER_MIN_PCT` | 1.5 | 僅記錄規格範圍下界，計算不使用 | `nexus_core/market_analysis/push_engine/channel2_stage0.py` |
| `STAGE0_MAX_LOSS_PCT_NAV` | 0.2 | 單筆停損虧損上限（% NAV） | `nexus_core/market_analysis/push_engine/channel2_stage0.py` |
| `STAGE0_MIN_REBOUND_RR` | 1.5 | 反彈 R/R 門檻（Q16；含容差，≥） | `nexus_core/market_analysis/push_engine/channel2_stage0.py` |
| `_CMP_EPS`／`_LOSS_EPS`（通道 2） | 1e-9 | 通道 2 門檻比較與虧損上限容差 | `nexus_core/market_analysis/push_engine/channel2_stage0.py` |
| `RS_MAX_ACTIVE` | 1 | 通道 3 最多同時持有檔數 | `nexus_core/market_analysis/push_engine/channel3_rs_leader.py` |
| `RS_MAX_CAPITAL_PCT` | 10.0 | 通道 3 單檔資金上限（% NAV） | `nexus_core/market_analysis/push_engine/channel3_rs_leader.py` |
| `RS_RISK_ATR15_MULT` | 2.0 | 風險 = max(2.0×ATR15, 2.0% 現價) | `nexus_core/market_analysis/push_engine/channel3_rs_leader.py` |
| `RS_RISK_MIN_PCT` | 2.0 | 風險下限（% 現價） | `nexus_core/market_analysis/push_engine/channel3_rs_leader.py` |
| `RS_RISK_MAX_PCT` | 10.0 | 停損寬度上限（% 現價；超過否決，含 ε 容差） | `nexus_core/market_analysis/push_engine/channel3_rs_leader.py` |
| `RS_MAX_LOSS_PCT_NAV` | 1.0 | 單筆停損虧損上限（% NAV） | `nexus_core/market_analysis/push_engine/channel3_rs_leader.py` |
| `RS_P2_APPROACH_PCT` | 2.0 | 逼近觀察（Q17）：現價低於原 CallWall 0 ～ 2.0%（含 ε）給 P2 WATCH | `nexus_core/market_analysis/push_engine/channel3_rs_leader.py` |
| `_EPS`（通道 3） | 1e-9 | 通道 3 比較容差 | `nexus_core/market_analysis/push_engine/channel3_rs_leader.py` |
| `WEEKLY_RSI_OVERSOLD` | 30.0 | 通道 2 鎖 1：週線 RSI ≤ 30 視為超賣（沿用既有常數） | `nexus_core/market_analysis/rsi_reentry.py` |
| `MODE_DRY_RUN`／`MODE_LIVE` | `DRY_RUN`／`LIVE` | 狀態表命名空間；本輪僅寫入 `DRY_RUN` | `nexus_core/database/push_engine_state.py` |
| `CHANNEL_CH1`／`CHANNEL_STAGE0`／`CHANNEL_RS_LEADER` | `CH1`／`STAGE0`／`RS_LEADER` | 持倉通道代碼 | `nexus_core/database/push_engine_state.py` |
| `ACTION_MINUS3X_LIQUIDATE`／`ACTION_BREAKDOWN_EXECUTE` | 同名字串 | 排程動作種類 | `nexus_core/database/push_engine_state.py` |
| `ACTION_STATUS_*` | PENDING、REMINDED、EXECUTED、CANCELLED | 排程動作狀態 | `nexus_core/database/push_engine_state.py` |
| `_EPS`（router） | 1e-9 | 路由器邊界比較容差 | `nexus_core/market_analysis/push_engine/router.py` |

## 5. 邊界條件、風控熔斷與例外處理

### 5.1 命名假設（計畫預設值）

以下為本版採用的假設，不是從外部資料驗證出的事實，後續階段若調整須同步更新本節：

1. **SPY 作為 SPX 代理**：緩衝以 SPY 現貨對 SPY 口徑的 Gamma Flip 計算。
2. **UNKNOWN 一律 fail-closed**：輸入不足、深層破位但 VIX／VTS 未知、總經日曆未知，皆視為不放行。
3. **Tier-1／Tier-2 關鍵字與僅限美國**：總經事件需 `country` 為空字串或 `US` 才會列入；名稱以關鍵字（不分大小寫、子字串比對）分級。Tier-1 優先於 Tier-2。
4. **半日市定義**：`session_close_et < 16:00 ET`。收盤時間未知視為非半日市。
5. **冷卻鍵與階級**：鍵為 `<SYMBOL 大寫>|<CHANNEL>`（通道缺值時為空字串），缺 symbol 則無鍵、不產生冷卻；階級見 §2.7。
6. **P2 與 P1 同樣受阻擋**：非白名單請求（含 P1、P2）受時段、黑窗、熔斷與冷卻規則；只有 P0 與白名單種類例外。
7. **DRY_RUN／LIVE 命名空間**：五張狀態表以 `mode` 區隔，本輪只寫入 `DRY_RUN`，`LIVE` 預留；乾跑日誌表沒有 `mode` 欄，每一列皆為乾跑判定。
8. **惰性每日重置**：以 ET `session_date` 比對，無定時重置工作（見 §3.3）。

以下為通道評估器採用的計畫預設值（Q 編號為計畫文件的問題編號），同樣不是外部驗證出的事實，數值若調整須與程式常數同步：

9. **Q2（R/R）**：通道 1 第一段 R/R 門檻採 1.50（`CH1_MIN_RR`），嚴格 2.20（`CH1_STRICT_MIN_RR`）僅在 `strict_mode` 時作為門檻，否則只記錄於備註；第二段固定 2.20。
10. **Q6（PSQ 動能）**：「PSQ」指 PowerSqueeze 動能。通道 1 第一段要求 W、3D、65m 皆 > 0，日線 D 嚴格採 $D \ge 0$（含 0，D 為 Golden 色時放行但附備註）；第二段要求 D > 0 且顏色為淺藍（擴張）。
11. **Q16（通道 2 反彈）**：反彈 R/R ≥ 1.50（`STAGE0_MIN_REBOUND_RR`）、停損緩衝 2.0%（`STAGE0_STOP_BUFFER_PCT`）；規格範圍下界 1.5% 只記錄、不參與計算。
12. **Q17（通道 3 P2）**：現價低於原 CallWall 0～2.0%（含容差）且尚未放量突破，才給 P2 逼近觀察。
13. **Q18（第三段牆緩衝）**：第三段現價須低於新 CallWall × (1 − 0.5%)。
14. **Q19（整手）**：通道 1 以 100 股為整手（30／40／30）；通道 2、3 允許零股，並以備註提醒零股不得開 CC 或 −3x。
15. **Q25（財報）**：財報日與 ET 今日相差 0～2 個日曆日（≈ 48 小時）否決；財報日未知放行並附備註。
16. **通道執行端未接線**：評估器是純函式，輸入（價位、動能、品質旗標、持倉）由呼叫端傳入；自選清單的執行期掃描尚未接線（後續工作），本版不影響任何現行推播。

### 5.2 邊界條件

- **naive datetime 一律拒絕**：`to_et` 對不帶時區的時間拋出 `ValueError`，防火牆在白名單路徑也先轉換，因此白名單請求同樣會被拒。
- **視窗為半開區間**：10:00:00 屬於動能缺口期、不屬於開盤價差期；15:20:00 屬於尾盤期。
- **非正規時段**：不在 `[session_open_et, session_close_et)` 內者阻擋，且此時不再檢查兩個禁止視窗（if／elif 鏈）。
- **總經黑窗**：同一請求若落在多個事件的黑窗，只回報第一個命中的事件；日曆未知回報「總經日曆未知（fail-closed）」。
- **每日熔斷**：`active_trades_today >= 2` 即阻擋非白名單新倉。
- **−3x 停損鎖**：`MINUS3X_BUY` 且 `has_long_stopout_today` 為真時阻擋，**連 P0 與白名單都不例外**，也是唯一對 P0 生效的規則。
- **冷卻的覆寫與副作用**：
  - 冷卻僅在請求**放行**且有冷卻鍵時寫入新紀錄。
  - `silence_gate` 對允許且帶 symbol 的請求（**含白名單的 P0 與 EXIT**）都會產生 60 分鐘冷卻。
  - 因此 P0 EXIT 之後，同一冷卻鍵（同標的、同通道）的 P1／P2 會在 60 分鐘內被冷卻擋下（階級 P0 = 30 起跳，高於 P1 = 20 起跳與 P2 = 10 起跳）。這是**刻意行為**，避免緊急退場後立刻重新進場。
  - 冷卻只對同一鍵生效；白名單請求本身不檢查冷卻，所以不會被既有冷卻擋下。
- **路由器邊界**：緩衝剛好 −1.0% 不是 C（需嚴格低於）；剛好 0% 是 A；`unlock_full_cc` 在緩衝剛好 1.5% 時為假。VTS 剛好 1.00 不是 C。布林值輸入不被視為有效數值。
- **共通否決**：Max Pain 乖離以容差 $10^{-9}$ 比較；財報日未知不構成否決，只附備註「財報日未知，放行（請自行確認）」。財報日差距為 0～2 天否決，3 天放行；已過去的財報日（差距為負）不影響。GEX 年齡剛好 30 分鐘放行，超過才否決；年齡未知也否決。

**通道 1 邊界**

- **BLOCKED 順序**：先判體制（須為 Regime A 且 `allow_channel1`），再判時窗（11:30–15:20 ET，半開區間），最後判段位。`held_stage` 不在 {None, 0, 1, 2}（例如 3、−1）一律 BLOCKED，不加碼。
- **結構失效線缺失即否決**：ATR15 缺失或 ≤ 0 否決；ATR15 有效但結構失效線缺失（或非有限值）也否決，不以其他價位代替。風險剛好等於現價 8% 放行，超過才否決。
- **牆距鎖**：空間 $< 1.5\%$ 否決，剛好 1.5% 放行；目標價為牆與 STO 上限的較小者，缺 STO 上限時只看牆。第三段維持套用牆距鎖（規格未明文排除）；第三段的 0.5% 牆緩衝恆被 1.5% 牆距鎖涵蓋，兩者並存。
- **偽突破鎖**：僅在「現價 ≤ 鎖定牆」時檢查（第二段的鎖定牆為原 CallWall，原 CallWall 無效時退回 `call_wall`；第一段為 `call_wall`；第三段不套用）。鎖定牆本身缺失或無效時，整個 Skew 鎖被略過（連 Skew 缺失也不否決）。Skew 百分位缺失否決；嚴格大於 90 才否決，剛好 90 放行。豁免條件為個股 Gamma Flip 有效、現價 ≥ Flip 且 CallWall 已向上重錨定，三者同時成立；豁免不能補救 Skew 缺失。
- **R/R 比較**：皆以 $\ge$ 門檻 $-\ \varepsilon$ 判定，剛好等於門檻放行。第三段不檢查 R/R，但仍計算並回報。**已知限制**：第三段的 `rr` 以覆寫停損前的風險（§2.10 的 max 公式）計算，而回傳的 `risk_per_share` 與停損已覆寫為合併停損（風險 $= S - \text{Stop}_{\text{merged}}$），兩者不一致；後續任務處理。
- **加碼鎖**：0→1 鎖只在 `held_stage = 0` 時檢查（現價須高於第 0 段均價；持股已達 30 股則否決；目標為 30 減持股）；1→2、2→3 鎖缺均價（或停損）即否決。第三段另須 `unlock_full_cc` 為真，且停損取合併停損、風險 $= S - \text{Stop}_{\text{merged}}$。
- **輸出**：ENTRY 的優先級為 P1，進場價為現價；不回報資金佔比與最大虧損佔比；第二段回報原牆為突破牆。

**通道 2 邊界**

- **BLOCKED**：不在 15:20–15:40 ET、體制不開放通道 2、已持有同標的（禁止攤平；代號不做大小寫正規化）、或持有標的已達 2 檔，原因一併列出。同標的已持有時不再檢查檔數。
- **資料否決優先**：現價、NAV、前收、今開、盤中低點、ATR1D 非有限值，或現有第 0 段持倉佔比非有限／為負，或現價、NAV、ATR1D ≤ 0，立即回傳 VETOED，不再計算後續鎖。
- **鎖 1**：W 動能 > 0 或週線 RSI ≤ 30（含 30，兩者擇一）；基本面爆雷另外否決。
- **鎖 2／3**：殺幅剛好 1.5×ATR1D 放行；現價 **≥** 當日 VWAP 放行（剛好等於不否決）；VWAP 缺失否決。
- **部位**：總額度餘額為 $12\% - u$，已超過時以 0 計；單筆 6%、虧損 0.2% NAV 之外，最大 15 股。零股允許，股數 < 1 否決；股數 < 10 仍可進場但附備註。風險 ≤ 0（停損不低於現價）時否決並不回報風險。

**通道 3 邊界**

- **判斷順序**：體制 → 已有 RS Leader 持倉（任何代號，含同一標的）→ 現價有效 → 鎖 1（W／3D／D 皆 > 0）→ 原 CallWall 有效 → 突破判定 → 時窗 → 新 CallWall → 共通否決 → ATR15 → 風險上限 → 股數。
- **WATCH 不受時窗限制**：逼近觀察在任何時間皆可產生；現價剛好等於原牆（距離 0）不算逼近，剛好 2.0% 算。放量突破但不在 11:30–15:20 ET 為 BLOCKED，不是 WATCH。
- **已知限制（WATCH 先於共通否決）**：P2 WATCH 在共通否決之前回傳，因此財報窗內、資料過期或 Max Pain 乖離超過 25% 時仍可能產生 WATCH。Q17 未要求 WATCH 通過共通否決，維持現行行為，後續再評估。
- **風險**：停損寬度剛好 10% 放行；通道 3 無結構失效線，也不計算 R/R。股數 = 10% NAV 與 1% NAV 風險兩者較小者，為 0 即否決。

### 5.3 與既有規格之差異對照

本引擎**不修改**任何既有閘門；下表所列既有規格全部維持原樣，新引擎的數值僅用於乾跑日誌，且**目前僅乾跑（只寫日誌、不發 DM）**。兩者並存，差異如下：

| 項目 | 既有規格 | 本引擎（v2.2） | 備註 |
| :--- | :--- | :--- | :--- |
| 大盤危機判定 | `SHORT_GAMMA_CRITICAL`：VIX > 20、VTS ≥ 1.0、現貨 < Flip（來源為程式 `nexus_core/market_analysis/index_microstructure.py` 的 `get_market_regime()`；體制概述見 [`01_regime_routing_matrix.md`](01_regime_routing_matrix.md)） | Regime C：緩衝 < −1.0%、VIX ≥ 22、VTS > 1.00 | 本引擎的門檻較深（C 需破位逾 1%），淺負 Gamma 區落在 Regime B |
| 財報鎖 | 3 天（`_EARNINGS_PRE_EVENT_BUFFER_DAYS = 3`，`nexus_core/market_analysis/dynamic_rollover/constants.py`；僅用於機會成本輪動候選，`opportunity_cost.py`；左側／做空條件五另有「距財報 > 3 天」描述） | 48 小時（ET 日曆日 0～2 天，`EARNINGS_LOCK_DAYS = 2`） | 本引擎沿用 `EARNINGS_ISOLATION_DAYS` |
| 冷卻 | 4 小時（`COOLDOWN_HOURS = 4`，`nexus_core/cogs/trading/scan.py`；`WHIPSAW_COOLDOWN_SECONDS = 14400`，`nexus_core/services/alert_filter.py`） | 60 分鐘（可被更高階級升級覆寫） | 冷卻鍵與階級見 §2.7 |
| −3x 出場 | SPY 收復 Flip（`spy_spot >= gamma_flip`，即緩衝 ≥ 0%）觸發次日無條件平倉（`evaluate_minus3x_exit`，`regime_hedge_sizing.py`） | 緩衝 ≥ −1.0% 即觸發清倉 | 本引擎出場邏輯為後續階段補齊；「Regime C 才開放 −3x」屬路由器（§3.1） |
| CC 平倉 | 局部 50%／全額 80%（`_COVERED_CALL_PROFIT_LOCK_PARTIAL_DECAY_PCT`、`_COVERED_CALL_PROFIT_LOCK_FULL_DECAY_PCT`，`nexus_core/market_analysis/dynamic_rollover/constants.py`） | 50%～75% | 本階段僅有 `unlock_full_cc` 旗標，CC 出場規則為後續階段補齊 |
| 報酬風險比（R/R） | 2.2（`_ROOM_RISK_MULTIPLIER`，`nexus_core/market_analysis/room_threshold.py`） | 通道 1 第一段 `CH1_MIN_RR` 1.50（嚴格模式 2.20），第二段 2.20；通道 2 反彈 R/R 1.50；通道 3 不用 R/R | 通道 1 第一段門檻低於既有 2.2，屬計畫預設值（Q2），嚴格達標與否記錄於備註 |
| 擠壓進場部位 | 擠壓 T1／T2／T3 為 1%／1.5%／2.5%（[`10_multi_timeframe_squeeze_entry.md`](10_multi_timeframe_squeeze_entry.md) §4） | 通道 1 三段為 30／40／30 股（合計 100 股） | 前者是 NAV 比例，後者是股數；兩者並存、互不取代 |
| 左側超跌判定 | 現價 ≤ VWAP − 1.5×ATR15（`_LEFT_ENTRY_VWAP_ATR_MULT`，[`03_left_side_mean_reversion_ironclad.md`](03_left_side_mean_reversion_ironclad.md)） | 通道 2：max(前收, 今開) − 盤中低點 ≥ 1.5×ATR_1D | 前者量測現價相對當日（session）VWAP 的負乖離（以 15 分 ATR 為單位），後者量測當日殺幅（以日線 ATR 為單位）；不同規則集 |
| Skew 門檻 | 擠壓影子旗標 `sv_f_skew`：Skew 百分位 ≥ 80（`SHADOW_SKEW_PCTL`，僅紀錄、不參與判定） | 通道 1 偽突破鎖：Skew 百分位 > 90 否決（可被豁免） | 影子旗標是前向觀察、通道鎖是進場閘門，門檻刻意不同 |
| Max Pain 門檻 | 擠壓影子旗標 `sv_f_mp`：到期 ≤ 2 日、淨 GEX 為正且現價高於 Max Pain 逾 3%（僅紀錄） | 共通否決：正乖離 > 15%（通道 1／2）或 > 25%（通道 3） | 影子旗標較敏感；通道的 15%／25% 為硬否決 |
| VTS 倒掛否決 | VTS ≥ 1.10 否決（[`10_multi_timeframe_squeeze_entry.md`](10_multi_timeframe_squeeze_entry.md)） | Regime C 以 VTS > 1.00 為其中一鎖 | 兩者用途不同：前者否決擠壓進場，後者為體制分界 |

再次強調：既有閘門（`SHORT_GAMMA_CRITICAL`、財報 3 天、4 小時冷卻、擠壓進場的 VTS ≥ 1.10 否決等）**一概不變**；v2.2 新引擎目前僅乾跑，結果只寫入 `push_engine_dry_run_log`，不發送任何 DM，也不影響任何現行推播。通道 1／2／3 的評估器已存在但執行期掃描未接線；出場判定與推播卡片屬「後續階段補齊」。

### 5.4 後續階段補齊事項

- 通道 1／2／3 的執行期掃描：自選清單輸入的取得、呼叫評估器與結果寫入乾跑日誌尚未接線（後續工作）；評估器本身已實作且為純函式。
- 出場判定（`ExitDecision` 的實際判定邏輯）：後續階段補齊。
- 推播卡片與 DM 發送：後續階段補齊（現階段一律乾跑，不發 DM）。
- 排程動作（`MINUS3X_LIQUIDATE`、`BREAKDOWN_EXECUTE`）的實際執行：後續階段補齊。
- 已知限制：通道 1 第三段 `rr` 與 `risk_per_share` 不一致、通道 3 WATCH 先於共通否決（見 §5.2），後續任務處理。
- 程式碼待辦（不在本文件範圍）：`nexus_core/market_analysis/rsi_reentry.py` 第 24 行 `WEEKLY_RSI_OVERSOLD` 的註解（「不參與判定」）已過時，因通道 2 鎖 1 現已使用該常數；待程式碼任務更新註解。

## 6. 核心程式碼檔案路徑關聯

- `nexus_core/market_analysis/push_engine/router.py`：`route_regime()`、`compute_spx_buffer_pct()`、`RegimeDecision`（第二層體制路由）。
- `nexus_core/market_analysis/push_engine/silence_gate.py`：`evaluate_silence_gate()`、`active_macro_blackout()`、`classify_macro_tier()`、`signal_rank()`、`cooldown_key()`（第一層靜默防火牆）。
- `nexus_core/market_analysis/push_engine/clock.py`：ET 視窗常數、`is_within()`、`is_half_day()`、`tail_core_time()`、`post_close_scan_time()`、`utc8_window_label()`、`session_anchor_date()`。
- `nexus_core/market_analysis/push_engine/common.py`：`evaluate_common_vetoes()`、`max_pain_premium_pct()`、`risk_reward_ratio()`、`MomentumSnapshot`、`EntryEvaluation`、`ExitDecision`（第三層共用積木）。
- `nexus_core/market_analysis/push_engine/channel1_right_side.py`：`evaluate_channel1()`、`Ch1Inputs`（通道 1 右側三段式建倉，測試 `nexus_core/tests/unit/test_push_engine_channel1.py`）。
- `nexus_core/market_analysis/push_engine/channel2_stage0.py`：`evaluate_channel2()`、`Ch2Inputs`（通道 2 第 0 段受控左側試單，測試 `nexus_core/tests/unit/test_push_engine_channel2.py`）。
- `nexus_core/market_analysis/push_engine/channel3_rs_leader.py`：`evaluate_channel3()`、`Ch3Inputs`（通道 3 RS Leader 小倉突擊，測試 `nexus_core/tests/unit/test_push_engine_channel3.py`）。
- `nexus_core/tests/unit/test_push_engine_common.py`、`test_push_engine_router.py`：共通否決與路由器的單元測試。
- `nexus_core/market_analysis/rsi_reentry.py`：既有的 `WEEKLY_RSI_OVERSOLD`（通道 2 鎖 1 沿用）。
- `nexus_core/database/push_engine_state.py`：每日計數、持倉、CC 旗標、冷卻、排程動作與乾跑日誌的 CRUD。
- `nexus_core/database/migrations/v100_add_push_engine_state.py`：v100 遷移，建立六張狀態表與索引。
- `nexus_core/market_analysis/index_microstructure.py`：既有的深層破位常數與 `is_deep_breakdown_triple_lock()`、`compute_gamma_flip_breach_pct()`。
- `nexus_core/market_analysis/dynamic_rollover/regime_hedge_sizing.py`：既有的 `EARNINGS_ISOLATION_DAYS`、`TIER1_PSQ_MIN_PCT`、`TIER1_PSQ_MAX_PCT`。
