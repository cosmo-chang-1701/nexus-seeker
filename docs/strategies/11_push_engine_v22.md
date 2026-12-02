# 推播引擎 v2.2 技術規格書（靜默防火牆與大盤體制路由）

> 狀態：**乾跑中（dry-run only）**。本引擎的所有新推播一律只寫入乾跑決策日誌（`push_engine_dry_run_log`；該表每一列都是乾跑判定，無 `mode` 欄），**不發送任何 Discord 私訊（DM）**。既有的閘門與推播路徑完全不變，本規格與它們並行存在，尚未取代任何一條。
>
> 本版僅涵蓋第一階段已合併的部分：第一層（靜默防火牆）、第二層（Regime A／B／C 路由器）、附錄 A（狀態表）、附錄 B（排程時刻對照）與第三層的共通否決積木。通道 1／2／3、出場判定與推播卡片屬「後續階段補齊」，本文不描述。

## 1. 核心哲學與適用市場環境

### 1.1 設計目標

推播引擎的目標是把「何時可以推、推什麼」拆成三層純函式，每一層只回答一個問題：

1. **第一層：靜默防火牆**（`silence_gate.py`、`clock.py`）。現在這個時刻、這一天的狀態，允不允許發出一則新倉訊息？
2. **第二層：體制路由器**（`router.py`）。大盤在 Gamma Flip 之上還是之下？哪些通道（Channel）此刻可以開？
3. **第三層：通道與共通否決**（`common.py` 為共用積木；通道 1／2／3 本體為後續階段補齊）。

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

通道本體的進場評估為「後續階段補齊」。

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

通道 1／2／3 的進場規則與出場判定為「後續階段補齊」。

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
- **共通否決**：Max Pain 乖離以容差 $10^{-9}$ 比較；財報日未知不構成否決，只附備註「財報日未知，放行（請自行確認）」。

### 5.3 與既有規格之差異對照

本引擎**不修改**任何既有閘門；下表所列既有規格全部維持原樣，新引擎的數值僅用於乾跑日誌，且**目前僅乾跑（只寫日誌、不發 DM）**。兩者並存，差異如下：

| 項目 | 既有規格 | 本引擎（v2.2） | 備註 |
| :--- | :--- | :--- | :--- |
| 大盤危機判定 | `SHORT_GAMMA_CRITICAL`：VIX > 20、VTS ≥ 1.0、現貨 < Flip（來源為程式 `nexus_core/market_analysis/index_microstructure.py` 的 `get_market_regime()`；體制概述見 [`01_regime_routing_matrix.md`](01_regime_routing_matrix.md)） | Regime C：緩衝 < −1.0%、VIX ≥ 22、VTS > 1.00 | 本引擎的門檻較深（C 需破位逾 1%），淺負 Gamma 區落在 Regime B |
| 財報鎖 | 3 天（`_EARNINGS_PRE_EVENT_BUFFER_DAYS = 3`，`nexus_core/market_analysis/dynamic_rollover/constants.py`；僅用於機會成本輪動候選，`opportunity_cost.py`；左側／做空條件五另有「距財報 > 3 天」描述） | 48 小時（ET 日曆日 0～2 天，`EARNINGS_LOCK_DAYS = 2`） | 本引擎沿用 `EARNINGS_ISOLATION_DAYS` |
| 冷卻 | 4 小時（`COOLDOWN_HOURS = 4`，`nexus_core/cogs/trading/scan.py`；`WHIPSAW_COOLDOWN_SECONDS = 14400`，`nexus_core/services/alert_filter.py`） | 60 分鐘（可被更高階級升級覆寫） | 冷卻鍵與階級見 §2.7 |
| −3x 出場 | SPY 收復 Flip（`spy_spot >= gamma_flip`，即緩衝 ≥ 0%）觸發次日無條件平倉（`evaluate_minus3x_exit`，`regime_hedge_sizing.py`） | 緩衝 ≥ −1.0% 即觸發清倉 | 本引擎出場邏輯為後續階段補齊；「Regime C 才開放 −3x」屬路由器（§3.1） |
| CC 平倉 | 局部 50%／全額 80%（`_COVERED_CALL_PROFIT_LOCK_PARTIAL_DECAY_PCT`、`_COVERED_CALL_PROFIT_LOCK_FULL_DECAY_PCT`，`nexus_core/market_analysis/dynamic_rollover/constants.py`） | 50%～75% | 本階段僅有 `unlock_full_cc` 旗標，CC 出場規則為後續階段補齊 |
| 報酬風險比（R/R） | 2.2（`_ROOM_RISK_MULTIPLIER`，`nexus_core/market_analysis/room_threshold.py`） | `CH1_MIN_RR` 1.50（嚴格模式 2.20） | R/R 判定屬通道評估，為後續階段補齊 |
| VTS 倒掛否決 | VTS ≥ 1.10 否決（[`10_multi_timeframe_squeeze_entry.md`](10_multi_timeframe_squeeze_entry.md)） | Regime C 以 VTS > 1.00 為其中一鎖 | 兩者用途不同：前者否決擠壓進場，後者為體制分界 |

再次強調：既有閘門（`SHORT_GAMMA_CRITICAL`、財報 3 天、4 小時冷卻、擠壓進場的 VTS ≥ 1.10 否決等）**一概不變**；v2.2 新引擎目前僅乾跑，結果只寫入 `push_engine_dry_run_log`，不發送任何 DM，也不影響任何現行推播。通道 1／2／3、出場判定與推播卡片屬「後續階段補齊」。

### 5.4 後續階段補齊事項

- 通道 1／2／3 的進場規則與評估：後續階段補齊。
- 出場判定（`ExitDecision` 的實際判定邏輯）：後續階段補齊。
- 推播卡片與 DM 發送：後續階段補齊（現階段一律乾跑，不發 DM）。
- 排程動作（`MINUS3X_LIQUIDATE`、`BREAKDOWN_EXECUTE`）的實際執行：後續階段補齊。

## 6. 核心程式碼檔案路徑關聯

- `nexus_core/market_analysis/push_engine/router.py`：`route_regime()`、`compute_spx_buffer_pct()`、`RegimeDecision`（第二層體制路由）。
- `nexus_core/market_analysis/push_engine/silence_gate.py`：`evaluate_silence_gate()`、`active_macro_blackout()`、`classify_macro_tier()`、`signal_rank()`、`cooldown_key()`（第一層靜默防火牆）。
- `nexus_core/market_analysis/push_engine/clock.py`：ET 視窗常數、`is_within()`、`is_half_day()`、`tail_core_time()`、`post_close_scan_time()`、`utc8_window_label()`、`session_anchor_date()`。
- `nexus_core/market_analysis/push_engine/common.py`：`evaluate_common_vetoes()`、`max_pain_premium_pct()`、`risk_reward_ratio()`、`MomentumSnapshot`、`EntryEvaluation`、`ExitDecision`（第三層共用積木）。
- `nexus_core/database/push_engine_state.py`：每日計數、持倉、CC 旗標、冷卻、排程動作與乾跑日誌的 CRUD。
- `nexus_core/database/migrations/v100_add_push_engine_state.py`：v100 遷移，建立六張狀態表與索引。
- `nexus_core/market_analysis/index_microstructure.py`：既有的深層破位常數與 `is_deep_breakdown_triple_lock()`、`compute_gamma_flip_breach_pct()`。
- `nexus_core/market_analysis/dynamic_rollover/regime_hedge_sizing.py`：既有的 `EARNINGS_ISOLATION_DAYS`、`TIER1_PSQ_MIN_PCT`、`TIER1_PSQ_MAX_PCT`。
