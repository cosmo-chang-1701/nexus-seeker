# 個股 15 分鐘價量突破警報系統

## 1. 功能總覽

不同於 WTI 監控（單一固定標的 `CL=F`，見 [`../macro_sentiment/03_wti_crude_oil_monitor.md`](../macro_sentiment/03_wti_crude_oil_monitor.md)），這是一套**每使用者、多標的**的自選警戒清單：每位使用者最多可註冊 15 組獨立的 `(symbol, target_price, direction, volume_multiplier)` 監控。排程器在美股 **23/5 活躍交易時段**（`OVERNIGHT` 20:00–03:00 ET 含週日 20:00、`PRE_MARKET` 04:00–09:30、`REGULAR` 09:30–16:00／半日市 13:00、`AFTER_HOURS` 16:00–20:00／半日市 13:00–17:00，並保留收盤後 15 分鐘窗 `16:02`／半日市 `13:02` 評估最後一根常規收盤棒；排除 `MAINTENANCE` `03:00–04:00 ET` 每日維護空窗與 `CLOSED`）於每小時 `:02／:17／:32／:47（ET）` 評估所有已註冊監控（15m K 棒 `:00／:15／:30／:45` 收盤後留約 2 分鐘讓 Yahoo 定案，並與 `:00` 巡邏、`:05` 持倉監控錯開）。

## 2. K 棒完整性防呆（`market_analysis/price_volume_alert.py::get_confirmed_15m_bar`）

觸發條件是**15 分鐘實體 K 棒收盤價**相對於目標價，結合放量門檻：

- 透過 `services.market_data_service.get_history_df(symbol, period="5d", interval="15m", force_refresh=True[, prepost=True])` 取得真實 `interval="15m"` OHLCV：常規／收盤後模式（`include_extended=False`）維持預設簽名；23/5 延長／夜盤模式（`include_extended=True`）傳入 `prepost=True` 抓取盤前、盤後與夜盤 K 棒，並與 `prepost=False` 之記憶體快取鍵隔離。
- **`force_refresh=True` 為必要條件**：`get_history_df` 預設快取結果 6 小時（`_HISTORY_CACHE_TTL`），若不強制刷新，15 分鐘節奏的呼叫方可能拿到過期／不完整的 K 棒。這是刻意與已刪除的舊版右側六重鐵律檢核（原 `opportunity_cost.py`，2026-10 移除）分歧的設計——舊檢核同樣使用 `interval="15m"`，但**不**繞過快取、也**不**檢查 K 棒是否已收盤，新的盤中 K 棒邏輯不應照抄該模式。
- **已收盤 K 棒偵測**：yfinance 的 15m K 棒索引是該 K 棒的*起始*時間。唯有 `bar_start + 15min <= now (ET)` 時才視為「已收盤」，否則引擎退回倒數第二根 K 棒，避免仍在形成中的 K 棒即時價觸發誤判警報。這與 `market_analysis/gamma_cliff_confirmation.py::is_gamma_cliff_confirmed` 不同——後者儘管命名為「15分鐘」，實際操作的是 1 分鐘 K 棒，並非真正的 15m K 棒。
- **`trim_to_confirmed_15m_bars(df)` 是唯一的截斷定義來源**，抽取出來讓 `get_confirmed_15m_bar` 與 `dynamic_rollover` 左側進場閘門／盤勢分類器無法互相漂移。它回傳截斷至最後一根已收盤 K 棒的資料框（若剩餘 K 棒數不足以計算 20 根均量基準，或索引非 datetime 型別，則回傳 `None`——寧可失效也不假設「已收盤」）。對於*縮量*類條件（如左側進場閘門的縮量窒息 `volume <= 0.7× avg`）尤其危險：一根才進行 2 分鐘的 K 棒只累積了一小部分成交量，若誤用未收盤 K 棒，該子條件在大多數時間都會被誤判為真。
- **放量門檻**：比較已收盤 K 棒的成交量與「前幾個交易日同一時段」K 棒的均量（`tod_avg_volume`，由 `volume_base()` 選取）；同時段樣本不足（或串流路徑無此值）時退回前 20 根 K 棒（`_VOLUME_LOOKBACK_BARS`）的均量，20 根回看窗呼應 `opportunity_cost.py` 進場確認邏輯已使用的 20 根回看窗（該路徑使用 1.2 倍門檻，本功能預設使用者可調整的 1.5 倍門檻）。

### 2.1 資料來源分派（yfinance／Alpaca 串流）

`get_confirmed_15m_bar(symbol, include_extended=...)` 是唯一的分派點，排程器不需要知道資料來自哪裡。23/5 延長／夜盤時段（`include_extended=True`）因 Alpaca IEX 串流僅涵蓋常規盤，會直接跳過串流並改以 yfinance `prepost=True` 抓取延長時段 K 棒；常規盤與收盤後（`include_extended=False`）且 Alpaca 即時串流（見 [`07_alpaca_realtime_stream.md`](07_alpaca_realtime_stream.md)）啟用時，`get_confirmed_15m_bar_from_stream()` 會以串流的 1 分 K 聚合出同一語意的已收盤 15 分 K（`bar_time` 為 tz-naive 美東時間，與 yfinance 相同）：

| `ALPACA_PV_ALERT_LIVE` | 大型股白名單 | 其他標的 |
|---|---|---|
| `false`（預設，影子模式） | yfinance 判定；串流有結果時以 `📊 [價量影子比對]` 記錄兩者的收盤價與放量倍數 | 同左 |
| `true` | 串流結果判定（串流回傳 `None` 時退回 yfinance） | yfinance 判定 |

串流量能只來自 IEX 單一交易所（約佔全市場 2~3%），中小型股多數分鐘沒有 IEX 成交，放量倍數雜訊極大，因此即使開啟 live 模式也只信任大型股白名單（`config.ALPACA_LARGE_CAP_SYMBOLS`）。串流的 20 根均量基準與當根量能同為 IEX 來源，比例語意自洽，但與 yfinance（全市場量）的倍數不可直接互換——翻轉前請以影子比對紀錄確認觸發分佈。

### 2.2 同時段量能基準與 `/x` 15m 微觀結構呈現

20 根滾動均量跨越日內 U 型量能曲線：開盤 09:30 與收盤 15:45 兩根含競價量，對以午盤為主的前 20 根必然「放量」。2026-10-01 MU 15:45 K 棒實測：20 根均量 1,202,233 股 → 量比 $2.45\times$；前 4 日同時段均量約 1,582,624 股 → 同時段量比 $1.86\times$。

- `Confirmed15mBar` 新增 `tod_avg_volume`／`tod_sample_count`：yfinance 路徑以 `compute_time_of_day_avg_volume()` 計算確認根在前幾個交易日**同一時段**的均量（5d 週期最多 4 個樣本，少於 `_TOD_MIN_SAMPLES` = 3 為 `None`）。串流路徑不提供。**價量警報的觸發判定與推播 embed 的量能行以同時段均量為基準**（`volume_base()`，無同時段基準時退回 20 根均量並標示「20根均量」），避免 09:30／15:45 競價量對前 20 根必然放量而恆觸發。
- `/x` 的「即時量比」行並列 20 根量比與同時段量比，狀態（「🟢 放量 >= 1.5x」／「❌ 缺乏放量代償」）優先以同時段量比判定（採同時段基準時狀態括號前綴為「同時段:」，無同時段基準時為「狀態:」，讀者不會把狀態誤當成對左側 20 根量比的判定；括號標示實際採用的統計：中位數，缺失時退回平均；樣本 < 3 標「樣本少」；統計由 `compute_time_of_day_volume_stats()` 單一函式產出，排程行為不變）；無同時段基準且確認根為 09:30／15:45 時附註「開盤／收盤競價時段，量比天然偏高」。狀態文案不再寫「放量突破」——量比只代表量能，不代表價位突破。
- 盤前／休市時最近一根已收盤 K 棒與 Session VWAP（yfinance `period=1d`）都屬於前一交易日，`/x` 分別標註「@MM-DD HH:MM [前一交易日]」與「[前一交易日 MM-DD]」。
- 15m ATR 由 `pandas_ta.atr()` 預設 `mamode="rma"` 計算，即 Wilder 平滑，標籤為「15m ATR (Wilder 14)」（舊標籤誤寫 EMA14；同一資料 EMA 版本約高 3%）。

## 3. 門檻比對與純價格警報支援（`evaluate_watch_trigger`）

刻意與 K 棒抓取邏輯分離，讓多位監控同一標的的使用者共用同一次 yfinance 呼叫：

- `direction = "above"` → `Close >= target_price`（突破）
- `direction = "below"` → `Close <= target_price`（跌破）
- **雙模支援**：
  - **價量突破模式（`volume_multiplier > 0`，預設 1.5x）**：要求當根 15 分鐘收盤價達標且成交量大於同時段均量（缺失時為前 20 根均量）的倍數，防止假突破／雜訊。
  - **純價格警報模式（`volume_multiplier = 0`）**：若將 `volume_multiplier` 設為 `0`，量能檢查條件將無條件通過（`volume_condition = True`），轉為單純的實體 K 線價格觸及／破位警報。

## 4. 每使用者監控設定（`database/price_volume_watch.py`，遷移 `v063`）

使用專用 SQLite 表（`price_volume_watches`，主鍵 `(user_id, symbol)`）而非 `kv_cache`，因為排程器需要跨使用者、跨標的的批次查詢（`get_all_watches()`），單鍵 KV 儲存無法高效支援。`upsert_watch()` 強制 `_MAX_WATCHES_PER_USER = 15` 上限（VPS 記憶體／API 呼叫保護），此上限只套用於*新增*標的——更新既有監控的價格／方向／倍數不計入上限。

## 5. 排程器（`cogs/trading/price_volume_alert_monitor.py`）

- `@tasks.loop(time=_pv_alert_times)`（每小時 `:02/:17/:32/:47 ET`），依當前時段分派三條閘門路徑（`MAINTENANCE` `03:00–04:00 ET` 與 `CLOSED` 休市一律略過）：
  - **常規盤（`market_time.is_market_open()`）**：以 `include_extended=False` 評估常規 K 棒與 Alpaca 串流影子比對。
  - **收盤後 15 分鐘定案窗（`market_time.is_within_post_close_window()`）**：於 `16:02 ET`（半日市 `13:02 ET`）仍以 `include_extended=False` 補評估最後一根 `15:45`（`12:45`）常規收盤棒。
  - **23/5 延長／夜盤時段（`market_time.is_equity_23x5_open()`，排除上述兩者）**：以 `include_extended=True`（即 `prepost=True`）評估盤前、盤後延長與夜盤 K 棒。
- 先依標的分組所有已註冊監控，每個唯一標的每輪只抓取一次已收盤 K 棒，即使多位使用者監控同一標的。
- **K 棒時段有效性與新鮮度守衛（`_is_evaluable_session_bar`）**：
  - `include_extended=False`：僅允許 `bar_time.date() == now_et.date()` 且 `bar_time < close_et` 的常規盤 K 棒；前一場次的棒（例如隔日 `09:32` 讀到昨日 `15:45` 棒）以及起始時間在今日收盤時刻（含）之後的列（如 `16:00` 列）一律跳過。
  - `include_extended=True`：要求 K 棒與當前時刻屬於同一 23/5 交易日（`market_time.get_23x5_session_date(bar.bar_time) == market_time.get_23x5_session_date(now_et)`），且通過嚴格新鮮度檢查 $15\text{ 分鐘} \le (\text{now\_et} - \text{bar\_time}) \le 45\text{ 分鐘}$，避免無夜盤成交的冷門股拿數小時前舊棒觸發過期警報。
- **KV Cache 防重複發送**：`price_volume_alert_{user_id}_{symbol}_{YYYYMMDD}` —— `YYYYMMDD` 取自 `market_time.get_23x5_session_date(bar.bar_time)`（常規盤等同 K 棒日曆日；跨午夜夜盤 `20:00–24:00 ET` 歸屬至隔日交易日，避免跨日被拆成兩個去重鍵）——每位使用者、每個標的、每個 23/5 交易日最多一則警報。去重旗標改由 `notify(dedup_key=...)` 寫入，只在警報實際入列後才寫，頻道關閉或入列失敗不會燒掉旗標。

## 6. 互動指令與 `/notif_settings`

- `/price_alert_set <symbol> <target_price> <direction> [volume_multiplier=1.5]`：新增／更新監控（採參數化指令而非 Modal，因所有欄位皆為簡單純量；可將 `volume_multiplier: 0` 開啟純價格警報）。
- `/price_alert_list`：列出呼叫者目前的活躍監控。
- `/price_alert_remove <symbol>`：移除一組監控。
- `/notif_settings`：受 **🎯 Alpha 策略與情報** 模組下的正式頻道 `alpha_price_volume_watch` 管控。

## 7. 核心程式碼檔案路徑關聯

- `nexus_core/market_analysis/price_volume_alert.py`：`get_confirmed_15m_bar()`（資料來源分派）, `get_confirmed_15m_bar_from_stream()`, `trim_to_confirmed_15m_bars()`, `evaluate_watch_trigger()`
- `nexus_core/database/price_volume_watch.py`：`price_volume_watches` 表 CRUD，`upsert_watch()`, `get_all_watches()`
- `nexus_core/cogs/trading/price_volume_alert_monitor.py`：排程器（`tasks.loop(time=_pv_alert_times)`，`:02/:17/:32/:47 ET`）、`_is_evaluable_session_bar()`、KV Cache 防重複發送
- `nexus_core/market_time.py`：`is_equity_23x5_open()`、`is_within_post_close_window()`、`get_23x5_session_date()`
- `nexus_core/database/migrations/v063_add_price_volume_watches.py`：`price_volume_watches` 表註冊遷移
