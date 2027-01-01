# 個股 15 分鐘價量突破警報系統（已退役）

> **已退役（v106）**：原「個股 15 分鐘價量突破警報」排程監控、`price_volume_watches` 資料庫寫入端與前端警報指令已整體移除（通知頻道 `alpha_price_volume_watch` 由遷移 `v106` 清除），統一收斂由推播引擎 v2.2 負責自選標的掃描與進出場推播。本文件僅保留為退役紀錄與歷史設計摘要；原分析模組 `nexus_core/market_analysis/price_volume_alert.py` 中的**15 分鐘已收盤 K 棒截斷與同時段量能基準工具**仍保留共用，不再承載警報門檻比對或獨立私訊推播。檔名維持不變，以免外部連結與文件完整性檢查失效。

---

## 1. 核心哲學與適用市場環境

### 1.1 退役原因與架構收斂

1. **職責重複與雜訊分散**：每使用者自訂目標價的 15 分鐘價量警報屬於自訂門檻提醒，與做市商 GEX 結構、體制路由及風控資金守門脫節，導致自選標的通知同時分散於多條獨立管線。
2. **統一收斂至推播引擎 v2.2**：Tier 1／第 0 段探針／RS 龍頭零股／通道 4 的盤中自選掃描、GEX 牆突破 T+1 確認與持倉風控已整合至統一推播引擎（[`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md)），並以 `push_engine_p0_risk`、`push_engine_p1_entry`、`push_engine_p2_watch` 三個頻道集中控管，故透過遷移 `v106_retire_legacy_watchlist_channels.py` 退役 `alpha_price_volume_watch` 並拆除專屬排程與指令。

### 1.2 保留與已移除項目

- **保留的共用基礎工具（`nexus_core/market_analysis/price_volume_alert.py`）**：
  - `Confirmed15mBar` 資料結構；
  - `trim_to_confirmed_15m_bars()`：15 分鐘已收盤實體 K 棒截斷之單一真實來源（供 `/x`、體制分類器、左側閘門、牆突破與推播引擎共用）；
  - `get_confirmed_15m_bar()`／`get_confirmed_15m_bar_from_stream()`：yfinance 15m 抓取與 Alpaca IEX 串流 15m 影子比對（`📊 [價量影子比對]`）；
  - `compute_time_of_day_volume_stats()`、`compute_time_of_day_avg_volume()`、`compute_time_of_day_median_volume()`、`volume_base()`：同時段均量／中位數與 20 根均量基準計算。
- **已移除項目**（以下僅為純文字紀錄，對應原始碼檔案已自倉庫移除）：
  - 15 分鐘價量警報排程器 Cog（`PriceVolumeAlertMonitorCog`，原 `:02/:17/:32/:47 ET` 循環）與 `price_volume_alert_` 去重鍵寫入端；
  - `price_volume_watches` 資料表 CRUD 模組與單人 15 檔監控上限邏輯；
  - 門檻比對函式 `evaluate_watch_trigger`、價量警報專屬 Embed builder、自選警報互動視圖及專屬斜線指令群組；
  - 環境設定開關與 Alpaca 價量警報 live 切換旗標。

---

## 2. 數學模型與量化推導

本節保留之共用計算公式定義於 `nexus_core/market_analysis/price_volume_alert.py`，退役之觸發判定公式僅列為歷史紀錄。

### 2.1 已收盤 15 分鐘 K 棒時間窗約束（現行共用）

yfinance 15m K 棒索引為該根之**起始時間** $t_{\text{start}}$（tz-naive 美東時間）。唯有滿足收盤條件之 K 棒才納入計算，避免成型中 K 棒之部分成交量誤導放量／縮量判斷：
$$
\text{is\_closed}(t_{\text{start}}) \iff t_{\text{start}} + 15\text{ 分鐘} \le t_{\text{now (ET)}}
$$
截斷後總根數必須滿足 $N_{\text{confirmed}} \ge \text{\_VOLUME\_LOOKBACK\_BARS} + 1 = 21$，否則回傳 `None`（fail-closed）。

### 2.2 同時段（TOD）與 20 根均量基準（現行共用）

為消除美股日內 U 型成交量曲線（開盤 `09:30` 與收盤 `15:45` 競價放量）對 20 根滾動均量的扭曲，定義同時段前日基準與相對量比：
$$
\overline{V}_{\text{TOD}} = \frac{1}{n} \sum_{d=1}^{n} V_{d, \text{slot}}, \qquad \overline{V}_{20} = \frac{1}{20} \sum_{i=1}^{20} V_{t-i}
$$
當同時段前日樣本數 $n \ge \text{\_TOD\_MIN\_SAMPLES} = 3$ 且 $\overline{V}_{\text{TOD}} > 0$ 時，`volume_base()` 優先採用 $\overline{V}_{\text{TOD}}$，否則退回 $\overline{V}_{20}$：
$$
\text{RVOL} = \frac{V_t}{\text{volume\_base}(B_t)}
$$

### 2.3 原價量觸發判定式（已退役，不再生效）

退役前系統以同時段（或 20 根）放量門檻 $m_{\text{vol}} \ge 0$ 與方向條件判定警報觸發，現已全面停用：
$$
\text{Trigger}_{\text{retired}} \iff \Big((C_t \ge P_{\text{target}}) \text{ 或 } (C_t \le P_{\text{target}})\Big) \land \Big(m_{\text{vol}} = 0 \;\lor\; V_t \ge m_{\text{vol}} \cdot \text{volume\_base}(B_t)\Big)
$$

---

## 3. 決策邏輯與狀態機 / 流程圖

原 `PriceVolumeAlertMonitorCog` 排程與 `alpha_price_volume_watch` 通知路徑已退役；現行 `price_volume_alert.py` 僅作為純資料與 15m K 棒基準工具，依 `include_extended` 分派 yfinance 與 Alpaca 串流影子比對，供 `/x`、體制分類器與推播引擎呼叫。

```mermaid
flowchart TD
    Caller(["下游呼叫端：/x、體制分類器、牆突破、推播引擎"]) --> ExtCheck{"include_extended?"}
    ExtCheck -- "True (延長／夜盤)" --> YfPre["yfinance get_history_df(prepost=True)"]
    ExtCheck -- "False (常規盤)" --> YfReg["yfinance get_history_df(force_refresh=True)"]
    ExtCheck -- "False (常規盤)" --> StreamBar["Alpaca IEX 串流 15m 聚合"]
    YfReg --> Trim["trim_to_confirmed_15m_bars()<br/>嚴格排除未收盤 K 棒"]
    YfPre --> Trim
    Trim --> Stats["compute_time_of_day_volume_stats()<br/>同時段均量／中位數與 20 根均量"]
    StreamBar -.->|"雙邊皆有值時記錄差異"| ShadowLog["📊 價量影子比對日誌 (不取代判定)"]
    Stats --> ReturnBar(["回傳 Confirmed15mBar"])

    Legacy(["原 PriceVolumeAlertMonitorCog<br/>:02/:17/:32/:47 ET 推播循環"]) --> Retired(["已退役 (v106)<br/>移除排程、CRUD 與 alpha_price_volume_watch"])
```

---

## 4. 關鍵具名常數與物理約束

| 常數名稱 | 數值 / 設定 | 狀態與物理／代碼約束 | 程式碼檔案路徑 |
| :--- | :--- | :--- | :--- |
| `_VOLUME_LOOKBACK_BARS` | `20` | **現行共用**：放量基準所需回看已收盤 15m K 棒根數（不含確認根） | `nexus_core/market_analysis/price_volume_alert.py` |
| `_HISTORY_PERIOD` | `"5d"` | **現行共用**：抓取 15m K 線之回看期間（遠低於 Yahoo 60 天保留上限） | `nexus_core/market_analysis/price_volume_alert.py` |
| `_HISTORY_INTERVAL` | `"15m"` | **現行共用**：15 分鐘 K 線週期識別 | `nexus_core/market_analysis/price_volume_alert.py` |
| `_TOD_MIN_SAMPLES` | `3` | **現行共用**：計算同時段前日均量／中位數所需最少樣本數（5d 最多 4 筆） | `nexus_core/market_analysis/price_volume_alert.py` |
| `_MAX_WATCHES_PER_USER` | `15` | **已退役**：原單一使用者價量監控標的數上限 | 已退役（無現行程式碼） |
| `alpha_price_volume_watch` | 通知頻道 key | **已退役（v106）**：原自訂價量突破通知頻道，已自註冊表移除並清除設定列 | `nexus_core/database/migrations/v106_retire_legacy_watchlist_channels.py` |

---

## 5. 邊界條件、風控熔斷與例外處理

1. **禁止復原舊版獨立推播**：任何新的盤中價格或結構突破提醒需求，應納入推播引擎 v2.2 通道架構（[`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md)），不得重建獨立的 `alpha_price_volume_watch` 輪詢迴圈。
2. **未收盤 K 棒排除不變式（`trim_to_confirmed_15m_bars`）**：若 `df_15m` 為空、索引不具備 `to_pydatetime`（非時間序列）、或截斷後不足 `21` 根，一律 fail-safe 回傳 `None`，嚴禁將成型中 K 棒當作已收盤使用。
3. **延長時段略過 IEX 串流**：當 `include_extended=True` 時，`get_confirmed_15m_bar()` 直接跳過僅涵蓋常規盤的 Alpaca IEX 串流，改由 `yfinance` 以 `prepost=True` 取得延長／夜盤 K 棒；常規盤（`include_extended=False`）維持以 `yfinance` 回傳結果為主，串流僅於雙邊皆可用時輸出 `📊 [價量影子比對]` 日誌。
4. **遷移快照凍結與去重鍵殘留**：歷史遷移 `v063` 與 `v097` 仍保留原資料表結構或歷史 key 字面值作為凍結快照，不得修改；遷移 `v106` 已刪除 `user_notification_settings` 中之 `alpha_price_volume_watch` 列，而 `price_volume_alert_` 前綴亦已自 `database/cache.py` 清理白名單移除。

---

## 6. 核心程式碼檔案路徑關聯

- `nexus_core/market_analysis/price_volume_alert.py`：`Confirmed15mBar`、`trim_to_confirmed_15m_bars()`、`get_confirmed_15m_bar()`、`get_confirmed_15m_bar_from_stream()`、`compute_time_of_day_volume_stats()`、`compute_time_of_day_avg_volume()`、`compute_time_of_day_median_volume()`、`volume_base()`（保留之 15m 已收盤 K 棒與同時段量能共用工具）
- `nexus_core/market_time.py`：`ny_tz`、23/5 美股時段與交易日判斷工具
- `nexus_core/services/alpaca_stream_service.py`：`get_confirmed_15m_bar()`（常規盤 IEX 串流 15 分 K 聚合與影子比對來源）
- `nexus_core/database/migrations/v106_retire_legacy_watchlist_channels.py`：退役 `alpha_price_volume_watch` 等三個舊版自選推播頻道之資料庫清理遷移
- `nexus_core/tests/unit/test_price_volume_alert.py`、`nexus_core/tests/unit/test_price_volume_alert_tod.py`：保留的 15m 已收盤 K 棒與同時段量能統計單元測試
