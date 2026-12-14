# 回測校準工具與前向蒐集管線規格書

---

## 1. 核心哲學與適用市場環境

### 1.1 為什麼需要兩條路徑
本系統大量門檻是「推導值」而非「校準值」：做空 VIX 倒 U 形乘數、做空凱利勝率先驗、`_REGIME_V_RSI_MAX = 45`（對 Regime III 的 55 以 50 為軸鏡像）、空間門檻的 ATR 倍數。它們需要歷史證據，但證據的可得性分成兩類：

| 條件類型 | 例子 | 可否回測 | 原因 |
| :--- | :--- | :--- | :--- |
| 純價格／量能／VIX | RSI、VWAP、放量、ATR、掃描器訊號、VIX 階梯 | **現在就能回測** | yfinance 日線數十年、1h 約 730 天、`^VIX` 日線數十年 |
| GEX 相關 | Put Wall、Call Wall、Gamma Flip、次級負 GEX 節點、$2.2 \times \text{Risk}$ | **無法回測** | edge `gex_snapshot` 與 core `kv_cache gex_metrics_*` 全是 upsert、只留最新值；Regime 分類與進場評估從未被記錄 |

因此校準分成兩條互補的路徑：

1. **(A) 離線事件研究** (`nexus_core/calibration/`)：以純價格代理 GEX 條件，立即對價格／VIX 相關參數產出建議。
2. **(B) 前向蒐集** (production)：從現在開始記錄每次評估「當下實際使用」的 GEX 數值，由離峰排程回填事後走勢；資料累積數週後，GEX 相關門檻才有真正的證據。

### 1.2 工具永不自動改參數
兩條路徑的輸出**只有報告**（`report.md` / `results.json`）。任何常數變更都必須人工審核後另開 PR；工具不寫入程式碼、不寫入資料庫（`test_calibration_report_and_offline.py` 以 AST 掃描強制）。統計上「建議值」與「應採用值」之間隔著倖存者偏差、代理薄弱、多重比較與未模擬選擇權損益，這個判斷必須由人做。

### 1.3 適用環境
- (A) 在**開發機**執行，不在 1GB VPS 上跑。啟動時檢查 `is_memory_safe()`，逐標的處理、以 float32 載入快取，目標峰值 < 300MB。
- (B) 在 production 常駐：熱路徑只做 O(1) 緩衝區 append，標註排程 03:30 ET、leader-only、記憶體閘門保護。

---

## 2. 數學模型與量化推導

### 2.1 事件定義與無前視約束
事件在 K 棒 $t$ 收盤時成立，**進場價為次一根開盤** $O_{t+1}$；VIX 取進場前最後一個已收盤交易日。日線特徵一律 `shift(1)` 後才對應到交易日 $D$。純價格代理：

$$
\begin{aligned}
\text{PutWall} &\approx \min_{i \in [D-10, D-1]} \text{Low}_i, \qquad \text{CallWall} \approx \max_{i \in [D-10, D-1]} \text{High}_i\\
\text{GammaFlip} &\approx \text{SMA}_{20}(D-1), \qquad \text{NextPutPeak} \approx \min_{i \in [D-60, D-1]} \text{Low}_i\\
\text{ATR}_{15m} &\approx \text{ATR}_{1h} / 2, \qquad \text{RSI}_{15m} \approx \text{RSI}_{1h}
\end{aligned}
$$

事件類型：`SCANNER_BTO_PUT`／`SCANNER_BTO_CALL`（日線，**精確複製** `_determine_strategy_signal`，連續訊號只取第一天）、`REGIME_V_PROXY`／`REGIME_III_PROXY`／`REGIME_I_PROXY`（1h）、`RANDOM_CONTROL`（同數量隨機抽樣，量測 lift）。

### 2.2 方向中性的事後走勢標註
兩條路徑共用 `market_analysis/outcome_labeling.py`。只使用 index **嚴格晚於**進場時點的 K 棒，窗口為進場日與其後 $N = 5$ 個交易日。對 $k \in \{1.0, 1.5, 2.0\}$：

$$\text{touch}_k = \begin{cases}
+1 & \text{High} \ge E + k \cdot \text{ATR}_{1D} \text{ 先發生}\\
-1 & \text{Low} \le E - k \cdot \text{ATR}_{1D} \text{ 先發生}\\
\ \ 2 & \text{同一根 K 棒兩側皆觸及}\\
\ \ 0 & \text{窗口內皆未觸及}
\end{cases}$$

方向由分析端套用：$\text{outcome} = +1$（有利帶先觸及）、$-1$（不利帶先觸及，**同根雙觸一律算不利**）、$0$（逾時）。R 倍數：

$$R = \begin{cases} \text{outcome} & \text{outcome} \ne 0\\ \text{clip}\Big(d \cdot \dfrac{r_{5d}}{k \cdot \text{ATR}_{1D} / E},\ -1,\ 1\Big) & \text{逾時}\end{cases}, \qquad d = \begin{cases}+1 & \text{LONG}\\ -1 & \text{SHORT}\end{cases}$$

凱利先驗改用 $1.8 : 1$ 非對稱屏障（目標 $1.8\,\text{ATR}_{1D}$、停損 $1.0\,\text{ATR}_{1D}$），且**只用已分勝負的樣本**——凱利假設的是二元賭局，把逾時當輸會系統性壓低勝率。

### 2.3 統計推論
**Wilson 區間**（勝率）：

$$\hat p \pm \text{CI} = \frac{\hat p + \frac{z^2}{2n} \pm z\sqrt{\frac{\hat p(1-\hat p)}{n} + \frac{z^2}{4n^2}}}{1 + \frac{z^2}{n}}, \qquad z = 1.96$$

**依交易日叢集的 bootstrap**（期望值）：同一天橫斷面上的事件高度相關，逐筆重抽會嚴重低估區間。以交易日 $c$ 為重抽單位，$B = 2000$、固定 seed：

$$\bar R^{*(b)} = \frac{\sum_{c \in S^{(b)}} \sum_{j \in c} R_j}{\sum_{c \in S^{(b)}} |c|}, \qquad \text{CI}_{95} = [\bar R^*_{2.5\%},\ \bar R^*_{97.5\%}]$$

**充足性**：$n \ge 100$、交易日數 $\ge 30$、且樣本外期望值與樣本內同號。樣本外切點：切點前樣本占比在 $[40\%, 85\%]$ 時用固定切點 `2024-01-01`，否則用事件日期 70% 分位數（1h 資料只有約兩年）。

**收縮估計**（向現行值靠攏）：

$$\theta_{\text{proposed}} = \theta_{\text{current}} + \frac{n}{n + n_0}\big(\hat\theta - \theta_{\text{current}}\big), \qquad n_0 = 200$$

### 2.4 各校準器的估計與護欄
| 參數 | 估計 | 護欄 |
| :--- | :--- | :--- |
| 做空 VIX 乘數 | $\text{clip}\big(\bar R_{\text{tier}} / \bar R_{\text{all short}},\ 0,\ 1\big)$；全體做空期望值 $\le 0$ 時整組不提案 | 夾在 $[0, 1]$；Extreme 永遠維持 $0$，即使 $n \ge 300$ 且 CI 下界 $> 0$ 也只標「需人工政策覆核」 |
| 凱利勝率先驗 | 1.8:1 屏障已分勝負勝率，提案用 Wilson 下界再收縮 | 做空提案 $\le$ 同 RSI 桶做多提案 |
| `_REGIME_V_RSI_MAX` | 訓練期 $\arg\max_\theta \text{CI}_{\text{lo}}(\bar R)$，$\theta \in \{30, 32.5, \dots, 55\}$ | 樣本外期望值須 $> 0$；揭露比較次數 |
| 空間 ATR 倍數 | 最小 $m$ 使 $\text{EV}_{\text{lo}}(m) = p_{\text{lo}} \cdot r - (1 - p_{\text{lo}}) > 0$，$r = m\,\text{ATR}_{1D} / (2.5\,\text{ATR}_{15m})$ | 啟發式，報告列出整條曲線 |
| `_ROOM_ABSOLUTE_FLOOR_PCT` | — | 風險政策，只報告不提案 |

### 2.5 前向蒐集的資料量
每個 15 分鐘週期約 10 列評估（去重鍵 $(\text{symbol}, \text{evaluator}, \text{source}, \text{bar\_ts})$，不含 user_id）：

$$\approx 10 \times 26 = 260 \text{ 列/日} \approx 0.3\text{MB/日}, \qquad \text{保留 365 天} \approx 100\text{MB}$$

標註截點採不依賴交易日曆的保守下限：評估時間早於 $\text{now} - (\lceil 5 \times 7/5 \rceil + 1)$ 日曆日才標註。

---

## 3. 決策邏輯與狀態機 / 流程圖

```mermaid
flowchart TD
    subgraph Offline["(A) 離線事件研究 (開發機)"]
        Fetch["python -m calibration fetch<br/>日線 2005 起 / 1h 729 天 / ^VIX<br/>csv.gz 磁碟快取 (naive index 視為美東)"] --> Run["python -m calibration run --offline"]
        Run --> PerSymbol["逐標的：特徵 (shift 1) → 事件偵測 → 共用標註 → gc"]
        PerSymbol --> Calibrators["四個校準器<br/>統計 + 充足性 + 收縮 + 護欄"]
    end

    subgraph Forward["(B) 前向蒐集 (production)"]
        Eval["classify_dynamic_regime / 右側 / 左側 / evaluate_short_entry"] -->|"evaluation_source 脈絡內"| Buffer["有界 deque (512)<br/>O(1) append，無 I/O"]
        Buffer -->|"週期結尾 / 回應送出後"| Flush["flush_evaluations()<br/>單一交易批次 INSERT OR IGNORE"]
        Flush --> Log[("regime_evaluation_log")]
        Labeler["03:30 ET regime_outcome_labeler<br/>leader-only + is_memory_safe"] -->|"已走完 5 個交易日"| Log
        Labeler -->|"逐標的抓 15m/1h K 線 → 共用標註"| Outcome[("regime_evaluation_outcome")]
        Edge["edge save_gex_snapshot"] -->|"同交易 15 分鐘分桶"| GexHist[("gex_snapshot_history")]
    end

    Calibrators --> Report["report.md + results.json<br/>{out}/calibration/{UTC 時間戳}/"]
    Snapshot["VPS DB .backup 快照"] --> FwdReport["python -m calibration forward-report<br/>條件勝率 / 只差一條件 / GEX 量值分佈"]
    Log -.-> Snapshot
    Outcome -.-> Snapshot
    FwdReport --> Report
    Report --> Human{"人工審核"}
    Human -->|"採用"| PR["另開 PR 修改常數"]
    Human -->|"不採用"| Keep["維持現行值"]
```

---

## 4. 關鍵具名常數與物理約束

| 常數名稱 | 數值 / 門檻 | 物理約束與代碼意涵 | 程式碼檔案路徑 |
| :--- | :--- | :--- | :--- |
| `min_events` / `min_dates` | `100` / `30` | 單一參數桶的充足性下限 | `nexus_core/calibration/config.py` |
| `shrinkage_n0` | `200` | 收縮估計的先驗強度 | `nexus_core/calibration/config.py` |
| `n_boot` | `2000` | 叢集 bootstrap 重抽次數（固定 seed） | `nexus_core/calibration/config.py` |
| `oos_split` | `"2024-01-01"` | 預設樣本外切點（占比不合理時改 70% 分位數） | `nexus_core/calibration/config.py` |
| `EDGE_DIVIDEND_FIX_SINCE` | `"2026-10-30"` | edge GEX 股息率單位修正的樣本切分日（含當日）：edge 來源的 GEX 衍生研究只用該日起樣本（§5.13、§5.19；[`../microstructure/03_gamma_flip_estimation.md`](../microstructure/03_gamma_flip_estimation.md) §5.w） | `nexus_core/calibration/config.py` |
| `_SPLIT_MIN_TRAIN_SHARE` / `_SPLIT_MAX_TRAIN_SHARE` | `0.40` / `0.85` | 固定切點可沿用的訓練期占比範圍 | `nexus_core/calibration/stats.py` |
| `hourly_period` | `"729d"` | yfinance 1h 上限 730 天，取 729 避開邊界拒絕 | `nexus_core/calibration/config.py` |
| `KELLY_TARGET_ATR` / `KELLY_STOP_ATR` | `1.8` / `1.0` | 凱利先驗校準的非對稱屏障（對應先驗賠率 1.8） | `nexus_core/calibration/labeling.py` |
| `ROOM_STOP_ATR15_MULT` | `2.5` | 空間倍數校準的停損代理（條件二緩衝下界） | `nexus_core/calibration/labeling.py` |
| `_EXTREME_REVIEW_MIN_N` | `300` | Extreme 做空正期望值「需人工政策覆核」的樣本門檻 | `nexus_core/calibration/calibrators/vix_short.py` |
| `DEFAULT_K_GRID` / `DEFAULT_MAX_SESSIONS` | `(1.0, 1.5, 2.0)` / `5` | 共用標註的屏障倍數與窗口 | `nexus_core/market_analysis/outcome_labeling.py` |
| `LABEL_VERSION` | `1` | 標註定義版本（變更定義時遞增） | `nexus_core/market_analysis/outcome_labeling.py` |
| `_BUFFER_MAXLEN` | `512` | 前向蒐集緩衝上限（flush 長期失敗時丟最舊） | `nexus_core/market_analysis/evaluation_recorder.py` |
| `_REASON_DIGEST_MAX` / `_FEATURES_JSON_MAX` | `512` / `2048` | 單列文字欄位上限（不存完整 GEX Profile） | `nexus_core/market_analysis/evaluation_recorder.py` |
| `ENABLE_REGIME_EVALUATION_LOG` | `true`（環境變數） | 前向蒐集總開關 | `nexus_core/config.py` |
| `_INTRADAY_15M_MAX_AGE_DAYS` | `55` | 超過即改抓 1h K 線標註（15m 上限 60 天） | `nexus_core/services/regime_outcome_labeler.py` |
| `retention_days` / `no_data_days` | `365` / `30` | 評估紀錄與 NO_DATA 標註保留期 | `nexus_core/database/regime_evaluation_log.py` |
| `FORWARD_MIN_ROWS` | `100` | 前向報告每決策類「資料累積中」門檻 | `nexus_core/calibration/forward_log.py` |
| `SHADOW_MIN_N` | `10` | 影子否決分組每組（旗標成立／放行）最少事件數；PRE_CALIBRATION／僅紀錄，不參與判定（§5.18） | `nexus_core/calibration/forward_log.py` |
| `SQUEEZE_MIN_DATES` | `20` | G.2／G.3 與影子否決判讀所需最少事件交易日數（處理組／各組不同事件日），與 micro-report「≥20 個可標註日」一致；不足時 G.2 顯示「樣本不足（交易日數 n／20）」、影子否決僅顯示「樣本不足」，皆不判讀 t 值與達標（§5.8 G、§5.18） | `nexus_core/calibration/forward_log.py` |
| `SQUEEZE_T1_WINDOW_SINCE` | `date(2026, 11, 14)` | T1 盤中觸發窗口變更的樣本切分日：事件日早於此日的等級 1 決策列不計入 G.1、G.2 處理組與影子否決事件，仍排除在對照組之外（§5.8 G） | `nexus_core/calibration/forward_log.py` |
| `SKEW_MIN_CANONICAL_DATES` | `60` | Skew 門檻判讀所需的 `CANONICAL` 紀錄交易日數（以實際紀錄日計：已標註、全體不重複事件日、不分標的；§5.13）；未達時報表標示不判讀 | `nexus_core/calibration/forward_log.py` |
| `DRAWDOWN_SYMBOL` / `DRAWDOWN_THRESHOLD` / `DRAWDOWN_PEAK_LOOKBACK` | `"SPY"` / `0.10` / `252` | 總經三態「≥ 10% 回檔」檢核：SPY 收盤價相對前 252 個交易日（含當日）最高收盤的跌幅（§5.15） | `nexus_core/calibration/macro_forward_report.py` |
| `EXIT_BREAKDOWN_EXCLUDED_SYMBOLS` | `BOXX, BIL, SHV, SGOV` | 出場分層表排除的現金等價標的（不分大小寫）；與 `evaluation_recorder._EXIT_RECORD_EXCLUDED_SYMBOLS` 內容相同（§5.12） | `nexus_core/calibration/forward_log.py` |
| `SHADOW_FLAG_KEYS` | `sv_f_ceil, sv_f_skew, sv_f_mp, sv_f_rr, sv_f_wide, sv_f_mev, sv_any, sv_f_hy_lvl, sv_f_hy_chg` | 影子否決旗標鍵，與 `features_json` 契約逐字一致（§5.18） | `nexus_core/calibration/forward_log.py` |
| `SHADOW_DERIVED_RR_THRESHOLD` | `2.2` | 報表端衍生分組 `sv_f_rr22`（`sv_rr < 2.2`）的門檻；PRE_CALIBRATION／僅紀錄，報表端衍生，不參與判定、不寫入 `features_json`（§5.18） | `nexus_core/calibration/forward_log.py` |
| `SHADOW_RETIRED_KEYS` | `sv_f_ceil, sv_f_rr, sv_any, sv_f_rr22` | 判讀已退役的影子否決分組（2026-11-27 使用者決定）：紀錄與分組數據照列，判讀欄固定為「已退役」（§5.18） | `nexus_core/calibration/forward_log.py` |
| `SHADOW_HY_OAS_BPS` / `SHADOW_HY_CHG1M_BPS` | `400` / `50` | 影子旗標 `sv_f_hy_lvl`／`sv_f_hy_chg`：HY OAS ≥ 400 bps、1M 變動 ≥ +50 bps；PRE_CALIBRATION／僅紀錄，不參與判定（§5.18） | `nexus_core/market_analysis/squeeze_entry/shadow_vetoes.py` |
| `SHADOW_CREDIT_STALE_DAYS` | `5` | 信用利差觀測日距 today 超過此日曆天數時，兩個信用旗標為 `null`（原始值照記）；PRE_CALIBRATION／僅紀錄，不參與判定（§5.18） | `nexus_core/market_analysis/squeeze_entry/shadow_vetoes.py` |
| `SHADOW_CREDIT_TIMEOUT_SECONDS` | `1.5` | `_compute_shadow` 等待 `get_credit_spreads()` 的秒數上限，逾時信用欄位為 `null`；非判定門檻，僅紀錄（§5.18） | `nexus_core/market_analysis/squeeze_entry/shadow_vetoes.py` |

---

## 5. 邊界條件、風控熔斷與例外處理

### 5.1 時區陷阱
`services.market_data_service.get_history_df` 回傳的 index 是**去掉時區的美東時間**（例如 1h K 棒 `09:30`）。若當成 UTC：日線日期錯一天、日內時點偏 4–5 小時，直接造成前視或落後。`outcome_labeling._to_utc_index()` 與 `calibration/data_store.to_utc_index()` 一律把 naive index 視為美東；DB 的 `evaluated_at`（`CURRENT_TIMESTAMP`）則為 UTC。兩者皆有迴歸測試。

### 5.2 記錄器永不影響交易路徑
- 只有在 `evaluation_source()` 脈絡內才記錄；單元測試、臨時腳本的呼叫一律略過。
- 所有記錄函式包在 `try/except` 內，失敗只記 debug log。
- 寫入走 `execute_write_many_async` 單一交易；不在持有寫入交易時 `await`，符合單一寫入者不變式。
- `classify_dynamic_regime` 拆成公開包裝與 `_classify_dynamic_regime_impl`，既有 `patch("...classify_dynamic_regime")` 仍命中公開函式。
- 進場鐵律的條件遮罩以正則解析 `條件X✅/❌/⏭️`，屬 best-effort；做空評估直接讀 `ShortEntryEvaluation.conditions`。

### 5.3 容器權限
核心服務映像以 uid 1001 執行，無法寫入 bind-mount 的 repo（通常 uid 1000）。離線工具須以宿主使用者的 uid／gid 執行容器並把 `HOME` 指向可寫目錄（實際指令見貢獻者文件 `AGENTS.md`）；權限不足時 CLI 會印出正確的執行方式並以代碼 2 結束。快取 `nexus_core/.calibration_cache/` 與報告 `nexus_core/reports/` 皆已 gitignore，且刻意不放在 production 的 `/app/data` named volume。

### 5.4 前向報告只讀快照
`forward-report` 預設透過 `database.connection.get_read_connection()` 讀取 `NEXUS_DB_NAME` 指向的**複製快照**（VPS 上以 `sqlite3 ... ".backup"` 產生），絕不直接讀 production 資料庫檔；也可用 `--snapshot-db <path>` 以 `connect_external_readonly()` 唯讀開啟快照（與 `notif-report` 相同）。

報告除條件勝率、只差一條件與 GEX 量值分佈外，另有兩個段落：**體制分組**（`build_regime_breakdown`）依 `REGIME_CLASSIFIER` 的 (體制, 來源) 分開統計——Regime III／III-B 的多頭建倉自 v1.16.0 起交給擠壓規則，分類器的 `decision = 1` 不再等於「進場」，必須依體制解讀；**擠壓乾跑翻轉檢核**（`build_squeeze_flip_check`，見 §5.8 G）直接讀 `ENTRY_SQUEEZE` 全部判定列（含尚未標註者），20 日報酬由日線自行計算，不依賴 labeler，也不改 `LABEL_VERSION`。價格不可得（`--offline` 或取價失敗）時 G.2 顯示「價格不可得」，不會讓整份報告失敗。

### 5.5 已知限制（報告必須揭露）
1. **倖存者偏差**：標的池取自現在的 watchlist／持倉與固定流動性清單。
2. **GEX 代理薄弱**：(A) 的 GEX 相關建議僅供參考；正式調整須等待 (B) 的資料。
3. **週期代理**：1h RSI 代理 15m RSI；ATR₁₅ₘ 以 ATR₁ₕ/2 近似。
4. **未模擬選擇權損益**：只標註標的價格路徑，不含權利金、Theta、IV Crush 與滑價。
5. **多重比較**：RSI 門檻掃描的訓練期最佳值有偏高傾向。
6. **edge 為選用服務**：離線時 `gex_snapshot_history` 不累積，core 的評估紀錄才是主要資料源。

### 5.6 決定性
`python -m calibration run --offline --seed 7` 在同一份快取上重跑，`results.json`（除 `git_sha` 與產出時間外）必須完全相同；測試以合成資料與 socket 守衛驗證離線流程不發動任何網路連線。

### 5.7 上線後觀察清單
部署後依下表檢查前向紀錄與做空訊號是否正常運作。查詢皆為唯讀，可直接對 VPS 上的資料庫執行（或對 `.backup` 快照執行）。

| 項目 | 何時看 | 正常範圍 | 異常代表什麼 |
| :--- | :--- | :--- | :--- |
| 評估紀錄寫入量 | 部署後第一個交易日收盤 | 每交易日約 $260$ 列（隨做空／動態使用者與候選數增減） | $0$ 列：記錄器未 flush——檢查 `ENABLE_REGIME_EVALUATION_LOG`、log 中的 `[EvalRecorder]` 錯誤 |
| 評估器分佈 | 同上 | 有 `DYNAMIC` 使用者才有 `REGIME_CLASSIFIER`；有 `SHORT_SIDE`／`DYNAMIC` 使用者才有 `ENTRY_SHORT` | 有對應使用者卻為 $0$：評估來源脈絡未設定，或候選來源一直是空的 |
| 結果標註 | 部署後第 6–8 個交易日 03:30 ET 之後 | 出現 `regime_evaluation_outcome` 列，`LABELED` 占比 $\ge 90\%$ | `NO_DATA` 偏高：K 線抓取失敗（yfinance 被擋、edge 離線），或紀錄的 `spot`／ATR 為空 |
| 做空訊號觸發頻率 | 每週 | 稀疏：平均每位做空使用者每週數筆以內 | 每天多筆：閘門過鬆；連續數週為 $0$：確認使用者策略模式、通知頻道與 log 中的 `[SHORT_ENTRY]` 略過原因 |
| VIX 極端區閘門 | 每週 | VIX $\ge 35$ 的交易日沒有任何 `SHORT_ENTRY` 稽核列 | 有：做空乘數閘門失效，立即調查 |
| edge GEX 歷史 | 部署 edge 後第一個交易日 | 每標的每日 $\le 26$ 列 | 超過：分桶去重失效；$0$：edge 離線或 `GEX_HISTORY_ENABLED` 關閉 |
| 資料庫成長 | 每月 | core 約 $0.3\text{MB}$／日、edge 約 $0.8\text{MB}$／日，保留期清理後趨於平穩 | 持續線性成長不回落：03:30 ET 標註任務的保留期清理未執行 |

常用查詢：

```sql
-- 每日寫入量與評估器分佈
SELECT date(evaluated_at) AS d, evaluator, source, COUNT(*) AS n, SUM(decision) AS passed
FROM regime_evaluation_log GROUP BY d, evaluator, source ORDER BY d DESC LIMIT 40;

-- 標註進度與 NO_DATA 占比
SELECT l.evaluator, o.label_status, COUNT(*) AS n
FROM regime_evaluation_log l LEFT JOIN regime_evaluation_outcome o ON o.evaluation_id = l.id
GROUP BY l.evaluator, o.label_status;

-- 做空訊號觸發頻率
SELECT date(created_at) AS d, COUNT(*) AS n, COUNT(DISTINCT user_id) AS users
FROM rollover_audit_log WHERE scenario = 'SHORT_ENTRY' GROUP BY d ORDER BY d DESC LIMIT 30;

-- 做空確認時的 VIX 分佈 (VIX >= 35 應只出現在 decision = 0 或根本不出現在稽核紀錄)
SELECT CASE WHEN vix_spot IS NULL THEN 'unknown' WHEN vix_spot >= 35 THEN '>=35'
            WHEN vix_spot >= 30 THEN '30-35' ELSE '<30' END AS vix_band,
       decision, COUNT(*) AS n
FROM regime_evaluation_log WHERE evaluator = 'ENTRY_SHORT' GROUP BY vix_band, decision;
```

### 5.8 決策準則
工具只產出證據，下列決定一律由人做，並以 PR 落地。原則是**不對稱**：往保守方向調整（降低係數、提高門檻）可以只憑離線證據；往激進方向調整（提高係數、放寬門檻、開啟推播）必須有**前向紀錄**支持，因為離線研究無法驗證 GEX 條件。

**A. 開啟做空訊號推播（`SHORT_ENTRY_DRY_RUN` 改為 `false`）**，須同時成立：

1. `ENTRY_SHORT` 且 `decision = 1` 的已標註紀錄 $\ge 100$ 筆、橫跨 $\ge 30$ 個交易日（`forward-report` 該區段狀態為 `OK`）。
2. 這些紀錄以自身停損／目標計算的結果（`plan_outcome`）勝率，高於其 R:R 中位數對應的損益兩平勝率 $\frac{1}{1 + \text{R:R}}$。
3. `forward-report` 的期望值為正，且高於 §5.9 基準中「隨機做空」的 $-0.089\text{R}$ 至少一個區間寬度的一半——只贏過零還不夠，要贏過「隨便放空」。
4. §5.7 的觸發頻率與 VIX 極端區閘門檢查皆正常。

**B. 修改可校準常數**：

| 參數 | 可以只憑離線報告 | 需要前向紀錄 | 備註 |
| :--- | :--- | :--- | :--- |
| 做空 VIX 乘數 | 調降 | 調升 | Extreme ($\ge 35$) 維持 $0$ 屬政策決定，工具不提案放寬 |
| 凱利勝率先驗 | 調降 | 調升 | 若調降後做空凱利值恆 $\le 0$，等同關閉做空進場——應明確決定是否停用，而不是悄悄改常數 |
| `_REGIME_V_RSI_MAX` | 僅限報告「充足」時 | 是（真實 15m RSI 與 GEX 條件） | 1h RSI 只是代理 |
| 空間 ATR 倍數 | 調高 | 調低 | GEX 牆體在離線研究中只有價格代理 |
| `_ROOM_ABSOLUTE_FLOOR_PCT` | 否 | 否 | 風險政策 |

離線報告的建議值僅在「充足」欄為 ✅ 時才納入考慮；並應以至少 40 檔、涵蓋非多頭年份的標的池重跑確認，而不是只用當下的強勢自選清單。

**D. 開啟 Regime III-B 趨勢延續推播——判準已退役（2026-11-27 使用者決定），對應乾跑旗標已移除（2026-12）**。以下四條原文僅供歷史參考，不再作為翻轉依據：

1. `ENTRY_RIGHT_B` 且 `decision = 1` 的已標註紀錄 $\ge 100$ 筆、橫跨 $\ge 30$ 個交易日。該路徑刻意使用**獨立的 evaluator 名稱**（而非沿用 `ENTRY_RIGHT`）：`regime_evaluation_log` 的去重鍵為 `(symbol, evaluator, source, bar_ts)`，同名會讓同一根 K 棒的嚴格／放寬兩套判定互相覆蓋，A/B 分離統計即不可能。
2. `ENTRY_RIGHT_B` 的期望值**高於同期 `ENTRY_RIGHT`**。只贏過零不夠——若放寬後的期望值低於嚴格版，代表多出來的那些進場機會是負向的。
3. （離線回測已封存，此項無法再量測；改以前向資料判定）原準則為 A/B 的**索提諾比率不下降**，且「超額報酬 vs 減碼 B&H（下行差對齊）」一列差異為正。總報酬上升但這一列下降，代表 III-B 只是把曝險加回去而未創造 alpha——那用調高 `max_satellite_budget_pct` 就能達成，不需要一條新的進場路徑。
4. `uoa_history` 已累積 $\ge 5$ 個交易日（否則條件四的回看窗實質等同未放寬，樣本代表的不是放寬後的行為）。

> **退役說明（2026-11-27 使用者決定）**：右側六重鐵律已於 2026-10-04 移除（commit `e8044d05`，v1.16.0），多頭建倉改由擠壓規則判定（`ENTRY_SQUEEZE`，翻轉依本節 G），`ENTRY_RIGHT`／`ENTRY_RIGHT_B` 自此沒有任何寫入端（快照最後一筆 `ENTRY_RIGHT_B` 為 2026-10-01，共 3 列），第 1、2 條結構上無法達成。現行程式中帶 `entry_regime` 的指令只來自做空進場（Regime V）與切換引擎路徑一（Regime I），沒有任何指令帶 III-B，原乾跑旗標攔不到任何指令，已於 2026-12 移除；III-B 體制分類仍保留。本節不再有任何翻轉判準。

> ⚠️ 回測的兩項已知侷限必須計入判讀：回測引擎只有 1h K 線，III-B 的「持續站穩」以 4 根 1h 代理 6 根 15m；且回測引擎**完全沒有 UOA 條件**，因此量測不到條件四回看窗放寬的效果。兩者都使回測**低估** production 的實際觸發頻率，結論應往保守方向折扣。

**2026-09-19 A/B 結果：無法判定，條件 3 視為尚未成立。**（下表為舊判準的總波動對齊數字；2026-09-23 以 Sortino 判準重跑見 §5.12：aggressive Sortino $+0.01$、defensive $-0.02$，結論不變。）

| 模式 | 右側開倉（基準 → III-B） | 超額報酬 vs 減碼 B&H | 獲利因子 |
| :--- | :--- | :---: | :---: |
| aggressive | III 5 次 → III 4 + III-B 1 次（總數不變） | −4.14 → −4.04 pp（**+0.09 pp**） | 1.85 → 1.88 |
| defensive | III 3 次 → III 1 + III-B 3 次（+1 次） | −1.76 → −1.92 pp（**−0.16 pp**） | 3.28 → 3.48 |

- 樣本是個位數；aggressive 的 III-B 並未新增進場，而是比 Regime III 早一根觸發、**取代**了原本的進場。
- 兩個模式方向相反，只看 aggressive 宣稱通過屬於挑選結果。
- 唯一值得記下的訊號是兩個模式的獲利因子都上升（defensive 勝率下降而獲利因子上升），符合「賺賠比改善」的期待形狀，但 n=1~3 只能列為待前向資料驗證的假設。
- 階段 2 是在階段 0／1／3 上線同日提交的（2026-09-18），原本「觀察 4 週前向資料後才開工」的節奏未被遵循。程式碼先行是刻意取捨（乾跑旗標使其對使用者零行為變化），但**上列四項判準一項都不放寬**。

**F. 開啟順勢金字塔加碼推播（`PYRAMID_ADD_DRY_RUN` 改為 `false`）**，須同時成立：

1. 乾跑期累積 $\ge 20$ 個獨立加碼事件。**資料來源是 `rollover_audit_log`（`scenario = 'PYRAMID_ADD'`），不是 `regime_evaluation_log`**——本情境沒有接前向蒐集記錄器，`forward-report` 看不到它，也沒有自動標註。
2. 計數以「同一部位的首次觸發」為單位，而非列數。乾跑時推播被抑制，`dynamic_state_patch` 依設計不會提交（`pyramid_count`／`last_pyramid_at` 永不前進），因此同一部位只要條件持續成立，每個交易日都會被每日去重鍵放行一次、重複入列；次數上限與冷卻在乾跑期**觀察不到**。
3. 以人工比對每個事件之後 5 個交易日的走勢：加碼價位之後先觸及原停損（`ratchet_stop`）的比例，必須低於「風險預算 ÷ 停損距離」模型隱含的損益兩平勝率。條件二不變式保證原始部位無本金風險，所以要驗證的只有**新增那一筆**的期望值。
4. （離線回測已封存，此項無法再量測）原準則為 A/B 兩個模式的索提諾比率皆不下降，且「超額報酬 vs 減碼 B&H」差異皆不為負（2026-09-23：aggressive Sortino **1.13 → 1.87**、超額 **+5.45 pp**／defensive $+0.00$、+0.03 pp，加碼僅 4／2 次，屬個位數樣本，見 §5.12，不能單獨構成證據）。

> 若 1~3 項因人工比對成本過高而難以持續，應先把 `PYRAMID_ADD` 接上 `evaluation_recorder`（比照 §5.12 的 `EXIT_*`），讓 03:30 labeler 自動標註，而不是降低門檻。

**G. 開啟多時間框架擠壓進場推播（`SQUEEZE_ENTRY_DRY_RUN` 改為 `false`）**，須同時成立：

1. 前向紀錄（`regime_evaluation_log`，`evaluator = 'ENTRY_SQUEEZE'`、`decision = 1`）累積 $\ge 30$ 個獨立事件（同標的同等級 10 個交易日內只計第一次），且三個等級各自 $\ge 5$ 個。
2. 以 03:30 labeler 的前向標註比較「`decision = 1`」與同期間 `decision = 0` 的 20 日報酬：超額報酬不得為負。
3. 日線事件研究（[`../strategies/10_multi_timeframe_squeeze_entry.md`](../strategies/10_multi_timeframe_squeeze_entry.md) §3.2）已顯示 W／3D／D 層級**沒有**顯著擇時優勢；盤中時間框架（65m／15m／5m）只能靠前向紀錄證明。若前向結果同樣 $|t| < 2$，推播的價值僅止於「把使用者自己的判斷規則自動化、省去看盤」，翻轉與否由使用者決定，不得宣稱有 alpha。
4. 抽查至少 3 檔標的的 W／3D／65m K 棒與 Alpaca SIP 重組值一致（`feed=sip`、`adjustment=all`；W 與 3D 由日線、65m 由 1 分 K 依系統切法重組）。此項只防資料源差異，不驗證切法本身（切分規則依 TradingView Bar alignment 實作；使用者未使用 TradingView，2026-12-09 決定改以 Alpaca 比對）。**2026-12-09 已通過**：AAPL／NVDA／TSLA 各取最近 6 根 W、6 根 3D、12 根 65m；W 與 3D 各 72 個開高低收值皆差在 0.011 美元內；65m 的 144 個值中 126 個差在 0.011 美元內、4 個差超過 0.05%（最大 0.72%，為開盤價；PSQ 不使用開盤價）。

G.2／G.3 另需處理組 20 日報酬已可得的事件分布於 $\ge 20$ 個不同事件日（`SQUEEZE_MIN_DATES`）才判讀 t 值：事件日過少時日期叢集 bootstrap 退化，信賴區間與 t 值失去意義。不足時報表仍列出超額與 CI 供描述，但 `t_stat`、`g2_passed` 皆為空值，G.2 顯示「樣本不足（交易日數 n／20）」，G.3 顯示「交易日數不足（n／20），不判讀 t 值」，不輸出「達標」或「達統計顯著」。

第 1–3 條由 `forward-report` 的「擠壓乾跑翻轉檢核」段落計算（主結果只用歷史來源 `source = 'WATCHLIST_ADVISOR'`；`SYMBOL_VIEW` 有選樣偏差，僅列為參考）；第 4 條為人工項目。該段落只供離線歷史研究審核，不會自動翻轉 `SQUEEZE_ENTRY_DRY_RUN`。

**G.2 對照組（2026-11-26 使用者決定）**：對照組為主結果同來源（`WATCHLIST_ADVISOR`）、處理組首末事件日之間、`decision = 0` 的 (標的, 日)（每組只取一列）；同一 (標的, 日) 只要在**任何來源**有 `ENTRY_SQUEEZE` 且 `decision = 1` 的列——含 `SYMBOL_VIEW`（`/x` 手動檢核）的進場紀錄、被 10 交易日去重丟棄的列與 T1 窗口切分排除的列——一律不得當對照組，避免已出現進場訊號的標的日混入對照組。本段只載入 `ENTRY_SQUEEZE` 判定列（`forward_log.load_squeeze_rows`），其他 evaluator（如 `ENTRY_LEFT`、`ENTRY_SHORT`）的 `decision = 1` 不影響對照組。價格可得時，報表以 `g2.control_excluded_other_source` 揭露僅因其他來源進場而排除的 (標的, 日) 數；此數在取價與 20 日報酬篩選之前計數，不等於 `n_control` 的減少量。「全部來源（參考）」本來就以全部來源 `ENTRY_SQUEEZE` 的 `decision = 1` 排除，不受影響。

> 註：自選標的背景進場顧問推播（原 `advisory_entry_signal` 與其外層乾跑總閘門）已於遷移 `v106` 退役（§5.11），現行自選進場推播統一改由推播引擎 v2.2（[`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md)）負責；G.1／G.2 僅作為歷史 `WATCHLIST_ADVISOR` 樣本的離線研究口徑。

G.2 另附「分層」參考輸出（`g2.strata`，**不影響 `g2_passed`、超額與 t 值**）：(1) **日期匹配**——每個處理組事件減去同事件日對照組的平均 20 日報酬（無同日對照者略過並計數），以事件日叢集 bootstrap 給出超額與 95% CI；(2) **市況分層**——以基準 `SQUEEZE_BENCHMARK`（VOO）自該日起的 20 日報酬分「下跌（< −2%）／盤整／上漲（> +2%，`SQUEEZE_MARKET_BAND`）」，各狀態內重做處理組對照組比較；基準報酬未滿 20 日者排除並計數，基準無價格時顯示「基準價格不可得」。原因：目前已標註的事件集中在單一週，標的池含高 beta 與槓桿／反向 ETF，混合比較的差值主要反映 beta 與日期組成，而非擠壓進場本身的擇時價值。

**T1 盤中觸發窗口變更（2026-11-14 後部署生效）**：T1 的 15m／5m 觸發原本只檢視評估當下最後一根已收盤 K 棒（5m Green Dot 回看 3 根、Turbo 只看當根），但深度掃描每 30 分鐘（:10/:40 ET）才評估一次，兩次評估之間的觸發會被漏掉（實測 15m Turbo 約漏 1/2、5m Turbo 約 5/6、5m Green Dot 約 1/2）。現改為窗口涵蓋 ≥ 30 分鐘：`GREEN_DOT_LOOKBACK["5m"]` 3→6、新增 `TURBO_LOOKBACK`（15m 2 根、5m 6 根）。`evaluation_recorder` 所記錄的 `{tf}_turbo`（15m／5m）語意因此從「當根翻轉」改為「近 N 根內翻轉」。此日期前後的 T1 前向樣本（事件數與觸發率）**不可直接比較**，G.1／G.2 以部署後樣本另行累積判讀；W／3D／D／65m 與 T2／T3 不受影響。報表實作：`forward-report` 以 `forward_log.SQUEEZE_T1_WINDOW_SINCE`（2026-11-14）切分，`decision = 1`、`conditions_mask = 1` 且事件日（`bar_ts` 的美東日期）早於該日的列，在 10 交易日去重**之前**即移除，不計入 G.1、G.2 處理組與影子否決事件；其 (標的, 日) 仍排除在對照組之外。切分只看最終等級（`conditions_mask`），不看觸發條件（`features_json.triggers`）：僅由壓力區突破或 15m Green Dot 觸發的 T1，以及 T2 因逃頂警戒降一級而記為等級 1 的列，雖不受窗口變更影響，也一併移除；主結果（`WATCHLIST_ADVISOR`）與「全部來源（參考）」各自套用同一切分。報表另列排除筆數與「未切分」的 G.1 數字，後者僅供參考、不參與達標判定。

**E. 檢視週期**：每 4 週跑一次 `forward-report`；每季以同一標的池重跑離線研究，與 §5.9 基準比較。若修改了標註定義，須遞增 `LABEL_VERSION`，新舊結果不可直接比較。

### 5.9 基準：2026-09-16 試跑結果
作為日後比較的起點。條件：使用者自選清單 36 檔（含 TZA、SOXL 等槓桿／反向 ETF 與 IBIT、ETHA 加密 ETF）、日線自 2005 年或上市日起、1h 為 2023-10 至 2026-09、seed $7$、期望值以 $1.5 \times \text{ATR}_{1D}$ 為 $\pm 1\text{R}$。

| 事件 | n | 期望值 R [95% CI] | 相對同方向隨機對照 |
| :--- | :--- | :--- | :--- |
| 隨機對照 LONG | 1082 | $+0.072$ [$+0.010$, $+0.125$] | — |
| 隨機對照 SHORT | 568 | $-0.089$ [$-0.163$, $-0.009$] | — |
| `SCANNER_BTO_CALL` | 5803 | $+0.070$ [$+0.042$, $+0.096$] | $\approx 0$ |
| `SCANNER_BTO_PUT` | 5062 | $-0.031$ [$-0.061$, $-0.002$] | $+0.06$ |
| `REGIME_I_PROXY` | 467 | $+0.107$ [$+0.011$, $+0.200$] | $+0.035$ |
| `REGIME_III_PROXY` | 638 | $+0.001$ [$-0.091$, $+0.102$] | $-0.07$ |
| `REGIME_V_PROXY` | 588 | $-0.176$ [$-0.267$, $-0.082$] | $-0.09$ |

做空期望值依 VIX 階梯（`SCANNER_BTO_PUT` 與 `REGIME_V_PROXY` 合併）：

| 階梯 | 休兵 | 少買 | 摩拳擦掌 | 大買 | 重砲 | All-in |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| n | 1657 | 1493 | 1613 | 554 | 207 | 126 |
| 期望值 R | $-0.018$ | $-0.037$ | $-0.043$ | $-0.060$ | $-0.168$ | $-0.302$ |
| 95% CI | [$-0.071$, $+0.028$] | [$-0.089$, $+0.021$] | [$-0.099$, $+0.013$] | [$-0.150$, $+0.025$] | [$-0.323$, $+0.015$] | [$-0.470$, $-0.134$] |

凱利勝率（$1.8:1$ 屏障、排除逾時）：做多 RSI $\ge 50$ 為 $0.350$ [$0.336$, $0.364$]、做空 RSI $< 50$ 為 $0.280$ [$0.266$, $0.295$]，皆低於 $1.8:1$ 的損益兩平 $0.357$。Regime V 的 RSI 上限在 $30$–$55$ 間期望值皆為負；兩個空間倍數在 $0.5$–$3.0$ 格點內皆無期望值下界為正的設定。排除槓桿／反向／加密 ETF 與上市未滿半年標的（29 檔）後，所有結論方向不變。

**基準解讀**：
- VIX $\ge 35$ 做空乘數為 $0$ 有明確證據（區間完全在零以下）；「中段乘數 $1.0$」的倒 U 形沒有證據支持——做空期望值隨 VIX 單調惡化。
- 現行凱利先驗（做多 $0.55$／$0.45$、做空 $0.45$／$0.40$）以此定義衡量明顯偏樂觀。
- 當時未採用任何建議值、維持 `SHORT_ENTRY_DRY_RUN=true`。理由：標的池偏多頭強勢股、1h 資料全落在多頭年份、GEX 條件僅為價格代理、未模擬選擇權損益。
- 下一步的關鍵證據是前向紀錄中 `ENTRY_SHORT` 真實 GEX 條件的結果，依 §5.8 A 判定。

### 5.10 2025 全年度多資產動態轉倉回測基準（已封存）
（離線回測引擎 `backtest_engine_2025.py`、回測腳本與報告已於引擎精簡時刪除，下方回測結果僅為歷史紀錄，無法再重現。）結論保留於 [`../strategies/04_dynamic_rollover_state_machine.md`](../strategies/04_dynamic_rollover_state_machine.md) §2.10：所有動態轉倉組合的 Sortino 皆低於單純持有（B&H）。

### 5.11 自選標的進場顧問上線觀察與判讀準則（歷史校準脈絡，背景推播已於 `v106` 退役）

> **現況說明**：原掛載於 30 分鐘盤中掃描的自選標的進場顧問背景推播（`advisory_entry_signal` 頻道與其外層總乾跑閘門）已於遷移 `v106` 退役（[`../platform/03_notification_center.md`](../platform/03_notification_center.md)）；`/x` 進場檢核頁籤（`symbol_view.py::btn_entry_rules` 呼叫 `entry_advisor.py::_evaluate_squeeze_long()` 與左／做空／Regime 評估器；`evaluate_entry_advice()` 為協調函式）現僅供終端按需檢核（不派發 DM，惟開啟 `ENABLE_REGIME_EVALUATION_LOG` 時仍持續寫入 `source = 'SYMBOL_VIEW'`），自選標的盤中主動推播全面收斂至推播引擎 v2.2（[`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md)）。本節保留為歷史 `source = 'WATCHLIST_ADVISOR'` 前向蒐集資料之解讀脈絡，不再代表現行線上推播開關。

本節原衡量**投遞品質**（觸發頻率是否在可接受範圍），不是引擎的決策品質；
判讀原則沿用 §5.8 的不對稱性——往保守方向（不放行、收緊門檻）可只憑觀察期
資料，往激進方向（放行推播）須先確認觸發頻率落在合理區間。

**陷阱一：乾跑期的去重是結構性失效的。** 乾跑期間 `save_kv_cache` 從不執行
$\Rightarrow$ `get_kv_cache` 永遠回 `None` $\Rightarrow$ 去重不會抑制任何東西
（與乾跑閘門和去重檢查的先後順序無關）。因此原始紀錄是「進場判定通過次數」而非
「會送出的 DM 數」。盤中 09:30–16:00 共 13 個 30 分鐘週期，一個成立一整天的
setup 會留下最多 13 筆紀錄但只會送 1 則 DM——**直接計數會高估 4～13 倍**，必須
依下方查詢 1 以 (symbol, 日期, evaluator) 離線去重後再判讀；`ENTRY_SQUEEZE` 另以等級（`conditions_mask`）入鍵，即 (symbol, 日期, `conditions_mask`)，與當時擠壓推播的去重鍵一致（見下方判準口徑）。

**陷阱二：不要用 `docker logs` 當主要來源。** `docker-compose.yml` 的
`max-size: "10m"` / `max-file: "3"`（總計 30MB）會在一週內把日誌輪替掉，撈到的
可能只剩最後一兩天。**主要來源是 `regime_evaluation_log`**（見 §6），它是結構化
的且附帶當下實際使用的牆體／ATR／條件遮罩，可直接診斷觸發原因。

**歷史主判準（去重後的模擬 DM 總量，非進場判定通過次數）**：

| 去重後 DM／週（全標的加總） | 歷史判定 |
| :--- | :--- |
| $\le 5$ | **放行**（當時供決定是否解除進場顧問總乾跑門檻；該路徑現已退役） |
| $5 \sim 15$ | 收緊後再觀察一週。優先收緊條件三的空間門檻，**不要動去重鍵**（僅適用左側／做空鐵律；擠壓路徑見下方口徑） |
| $> 15$ | **不放行** |

錨定依據：2025 回測三檔標的全年僅觸發右側 3 次、III-B 0 次、左側 4 次，合計 7 次 $\Rightarrow$ 2.33 次/檔/年，外推至 88 檔約 **3.9 則／週**。該回測未實作 UOA 條件、且以 1h K 線代理 15m，會**低估** production 頻率，當時據此認為 5 則/週的放行線已含餘裕。**此錨定不涵蓋擠壓路徑**：回測只含右側、III-B 與左側三條路徑；右側（含 III-B）六重鐵律已於 2026-10-04 移除（§5.8 D 退役說明），多頭建倉改由擠壓路徑（`ENTRY_SQUEEZE`）判定。擠壓路徑另有日線事件研究（[`../strategies/10_multi_timeframe_squeeze_entry.md`](../strategies/10_multi_timeframe_squeeze_entry.md) §3.2），但 5 則/週的放行線並非依該研究訂定，本節也未據以重新錨定；擠壓路徑的實際則數見下方判準口徑（截至 2026-11-25 快照）。

**次要指標**：單檔觸發頻率每檔每週 0–2 次（抓「單一標的天天觸發」的異常，
非主判準，見 [`01_dual_watchlist_pipelines.md`](01_dual_watchlist_pipelines.md)
§5.4）；訊號後 5 日前向報酬（`source='WATCHLIST_ADVISOR'` → `forward-report`，
見下方時間軸）；通知關閉率（原 `advisory_entry_signal` 頻道開啟狀態）；每輪
管線耗時。

**evaluator → Regime／策略對照表**（`record_gate_reason()` 不寫 `regime` 欄位，
但 `evaluator` 是忠實代理）：

| `evaluator` | 對應 Regime／策略 |
| :--- | :--- |
| `ENTRY_RIGHT` | `REGIME_III_RIGHT_MOMENTUM` / `RIGHT_SIDE`（已退役：2026-10-04 起無寫入端，只剩歷史列，見 §5.8 D 退役說明） |
| `ENTRY_RIGHT_B` | `REGIME_III_B_TREND_CONTINUATION`（已退役，同上） |
| `ENTRY_LEFT` | `REGIME_I_LEFT_CATCH` / `LEFT_SIDE` |
| `ENTRY_SHORT` | `REGIME_V_BREAKDOWN_CHASE` / `SHORT_SIDE` |
| `ENTRY_SQUEEZE` | `RIGHT_SIDE` 與 `DYNAMIC` 中非左側、非做空的 Regime（多時間框架擠壓，[`../strategies/10_multi_timeframe_squeeze_entry.md`](../strategies/10_multi_timeframe_squeeze_entry.md)）；`conditions_mask` 存等級；現行仍由 `/x` 進場檢核（`SYMBOL_VIEW`）寫入，另有 `WATCHLIST_ADVISOR` 歷史列（`PORTFOLIO_MONITOR` 不寫） |
| `REGIME_CLASSIFIER` | 僅分類，不代表進場判定通過，查詢須排除 |

> ⚠️ 上表 `ENTRY_RIGHT`／`ENTRY_RIGHT_B` 自 2026-10-04 起已無寫入端，`WATCHLIST_ADVISOR` 背景推播亦自 `v106` 退役，只剩歷史列。其餘 evaluator 另有其他來源：
> `SYMBOL_VIEW`（`/x` 手動檢核）相關紀錄與 `PORTFOLIO_MONITOR`（持倉監控）的 `ENTRY_SHORT` 與 `REGIME_CLASSIFIER`（做空進場情境 `SHORT_ENTRY` 的候選評估；不寫 `ENTRY_LEFT` 與 `ENTRY_SQUEEZE`；另寫的出場分層 `EXIT_*` 見 §5.12）需注意區分。
> 下列歷史查詢的 `source = 'WATCHLIST_ADVISOR'` 過濾**不可省**，混在一起算會嚴重高估。

> **歷史判準口徑（2026-11-26 使用者決定）**：主判準納入擠壓路徑（`ENTRY_SQUEEZE`）。`ENTRY_RIGHT`／`ENTRY_RIGHT_B` 自 2026-10-04 起已無寫入端，多頭建倉改記 `ENTRY_SQUEEZE`；不納入則「$\le 5$ 則／週」只涵蓋左側與做空路徑，失去意義。
> - **計的是全部路徑開啟時的總量**：當時背景派發函式先檢查進場顧問總乾跑旗標，再檢查 `SQUEEZE_ENTRY_DRY_RUN`（擠壓）與 `SHORT_ENTRY_DRY_RUN`（做空），三條路徑一起計數，確保任何旗標組合下的 DM 總量都不超過放行線；§5.8 G 本身沒有推播頻率條款。
> - **擠壓路徑依等級去重**：當時擠壓推播的去重鍵以等級入鍵（`advisory_entry_{uid}_{SYM}_SQZ_T{n}_{日期}`），查詢對 `ENTRY_SQUEEZE` 以 (標的, 日期, `conditions_mask`) 去重；其餘路徑沿用 (標的, 日期, evaluator)。
> - **依週判讀（口徑隨 2026-11-26 計畫核可）**：查詢 1 依週分組，週鍵 `wk` 為該週週一的日期（`date(d, 'weekday 0', '-6 days')`：先推到當週週日再退 6 天，週一起算），判讀取最近一個完整週。不用 `strftime('%Y-%W', …)`：1 月 1 日不是週一的年份，該格式會把跨年週拆成兩組（例：2025-12-29～31 為 `2025-52`、2026-01-01～04 為 `2026-00`）。擠壓 T1 的盤中觸發窗口於 2026-11-14 變更（§5.8 G），該日之前的週會低估擠壓頻率，不納入判讀。
> - **擠壓路徑超量時的收緊方式（2026-11-27 使用者決定）**：上表「優先收緊條件三的空間門檻、不要動去重鍵」只適用左側／做空鐵律（擠壓規則沒有條件三）。擠壓路徑原擬於推播層加 10 交易日冷卻（與 §5.8 G.1 獨立事件的去重同口徑 `forward_log.SQUEEZE_DEDUP_TRADING_DAYS`）；後隨背景進場顧問推播於 `v106` 退役，該推播冷卻不再實作，查詢 1 的擠壓則數維持未套冷卻之歷史口徑。

```sql
-- 1. 主判準：去重後的實際 DM 則數（依週，wk 為該週週一；含擠壓路徑，擠壓依等級另計）
SELECT date(d, 'weekday 0', '-6 days') AS wk, COUNT(*) AS dm_per_week FROM (
  SELECT DISTINCT symbol, substr(bar_ts, 1, 10) AS d, evaluator,
         CASE WHEN evaluator = 'ENTRY_SQUEEZE' THEN conditions_mask END AS tier
  FROM regime_evaluation_log
  WHERE source = 'WATCHLIST_ADVISOR' AND decision = 1
    AND evaluator IN ('ENTRY_RIGHT', 'ENTRY_RIGHT_B', 'ENTRY_LEFT', 'ENTRY_SHORT', 'ENTRY_SQUEEZE')
) GROUP BY wk ORDER BY wk;

-- 2. 次要：單檔排行（抓「單一標的天天觸發」的異常）
SELECT symbol, COUNT(*) AS n FROM (
  SELECT DISTINCT symbol, substr(bar_ts, 1, 10) AS d, evaluator,
         CASE WHEN evaluator = 'ENTRY_SQUEEZE' THEN conditions_mask END AS tier
  FROM regime_evaluation_log
  WHERE source = 'WATCHLIST_ADVISOR' AND decision = 1
    AND evaluator IN ('ENTRY_RIGHT', 'ENTRY_RIGHT_B', 'ENTRY_LEFT', 'ENTRY_SHORT', 'ENTRY_SQUEEZE')
) GROUP BY symbol ORDER BY n DESC LIMIT 15;

-- 3. 健全性：管線確實有在跑（decision=0 的拒絕紀錄應遠多於 decision=1）
SELECT evaluator, decision, COUNT(*) FROM regime_evaluation_log
WHERE source = 'WATCHLIST_ADVISOR' GROUP BY 1, 2 ORDER BY 1, 2;

-- 4. 健全性：乾跑期絕不可燒去重旗標，本列必須為 0
SELECT COUNT(*) FROM kv_cache WHERE key LIKE 'advisory_entry_%';
```

**歷史部署檢核註記（已退役）**：當時須確認 `v075`（`regime_evaluation_log` 與 `regime_evaluation_outcome`）已套用且 `ENABLE_REGIME_EVALUATION_LOG` 開啟；原 `advisory_entry_signal` 頻道開關已隨 `v106` 退役，現行不再有背景 `WATCHLIST_ADVISOR` 寫入。

**一週後判讀不了前向報酬**：`regime_outcome_labeler`（03:30 ET）要等已走完
5 個交易日才回填走勢標註，跑滿一週只有第 1～2 天的訊號會被標註；
`forward_log.py` 的 `FORWARD_MIN_ROWS = 100` 會讓樣本不足 100 筆的分組只印
「資料累積中」。**這不阻塞放行決策**——放行閘門本來就只看觸發頻率（上表）；
前向報酬是後續調參與翻轉各路徑旗標（擠壓依 §5.8 G、做空依 §5.8 A）用的，
需累積一個月以上才有統計意義。

**上線閘門**：`pytest tests` 全綠 + 嚴格 mypy 全綠 + `verify_docs_integrity.py`
全綠 + 乾跑滿一週後依上表主判準人工（Opus）判讀。


### 5.12 出場分層前向蒐集 (`EXIT_*`) 與回測功能開關

**為什麼需要**：`SATELLITE_REBALANCE` 在 2025 回測的勝率只有 54.2%，代表結構性停損有近半數可能是被洗盤掃出。
要找出是哪一層在製造假訊號，必須分層統計「觸發後的走勢」。但 `regime_evaluation_log` 原本只記錄 Regime 分類與
進場鐵律，**從未記錄出場分層**；`rollover_audit_log` 也只存 scenario/action，沒有分層、現價與停損價，且只記通知頻道開啟並通過派發去重的指令（含乾跑攔下者；`delivery_status` 欄自 v099 起記錄 `QUEUED`（已排入推播佇列）／`DRY_RUN`（乾跑攔下）／`NOT_QUEUED`（派發途中頻道被關閉，或實例已非 leader），更早的列為 NULL）。

**前向記錄點**：`anti_washout.py::check_satellite_rebalancing_impl` 在 `_generate_rule_based_rebalance_report()`
決定 `exit_tier` 之後、**顧問模式轉換之前**呼叫 `_record_exit_tier()` → `evaluation_recorder.record_exit_signal()`。
記錄的是引擎的原始訊號而非推播結果：B&H 顧問持倉的分層多半被丟棄或改寫為位階告知，但要評估的是訊號本身準不準，
因此照樣記錄，並在 `features_json.advisory` 標記。

| 欄位 | 內容 | 理由 |
| :--- | :--- | :--- |
| `evaluator` | `EXIT_<tier>`，空頭部位加 `_SHORT` 後綴 | 去重鍵不含 user_id；共用 evaluator 會讓同一根 K 棒不同使用者的不同分層互相覆蓋 |
| `direction` | 平倉類分層＝與部位**相反**；`SL_TRAILING_BREAKEVEN`／`TP1_TREND_EXEMPT`＝與部位**相同** | `direction` 是「訊號押注方向」，讓 `forward-report` 的 win 維持「訊號正確」單一語意 |
| `sub_mode` | 分層名稱 | 便於 SQL 篩選 |
| `stop_price` | **刻意留空**，停損價放 `features_json.stop_level` | labeler 的 `plan_outcome` 會把 `stop_price` 當進場計畫的停損解讀，對出場訊號語意不符 |
| `decision` | 恆為 1 | 只記錄觸發事件，不記錄未觸發 |

`forward-report` 新增「出場分層洗盤率」表（`forward_log.py::build_exit_tier_breakdown`），依 evaluator × 顧問旗標分組：
**訊號正確率**（先觸及訊號方向的 1.5×ATR₁D 帶）、**洗盤率**（反向先觸及）、逾時率、5 日報酬中位數。
表中另列各組的標的數與交易日數（`n_symbols`／`n_dates`），避免單一標的或單日主導。現金等價標的（`BOXX`／`BIL`／`SHV`／`SGOV`，`EXIT_BREAKDOWN_EXCLUDED_SYMBOLS`）的選擇權鏈極薄、淨 GEX 常為負而每 15 分鐘觸發 `SL_REGIME_FLIP`，會讓洗盤率恆為 100%，故不納入此表；記錄器也不再記錄這些標的（同一批次由 `evaluation_recorder` 端實作），報表排除則用來擋掉歷史列，被排除的列數另列於 `exit_tiers_excluded` 並在報表註記。
`EXIT_*` 列會從 GEX 量值四分位分析中排除（win 的語意與進場相反，混入會失真）。

**判讀準則（已退役，2026-11-27 使用者決定；原文僅供歷史參考）**：
1. 同一分層、`advisory=否` 的已標註紀錄 $\ge 100$ 筆前，只能用來排定觀察優先序，不得調整 SL 常數。
2. 洗盤率顯著高於訊號正確率（Wilson 區間不重疊）的分層，才列為候選調整對象；調整走 `calibration/` 報告 → 人工審核 → PR。
3. 被顧問模式丟棄的分層 (`advisory=是`) 不影響任何使用者，其統計只用來佐證同一分層在指令持倉上的結論。

> **退役說明（2026-11-27 使用者決定）**：派發端對所有多頭現貨一律寫入 `advisory_only = True`（`nexus_core/cogs/trading/portfolio_monitor.py`），`advisory=否` 的 `EXIT_*` 只可能來自空頭現貨或期權部位（期權併入 `ENABLE_OPTIONS_ROLLOVER_INGESTION` 預設關閉）；快照中排除現金等價標的後的 `EXIT_*` 列全數為 `advisory=是`，第 1 條在現行持倉型態下結構上無法達成。上列三條判讀準則一併退役：`EXIT_*` 前向紀錄與「出場分層洗盤率」表保留、僅供觀察，不作為調整任何 SL 常數的依據；要重新啟用須另定判準。

**回測功能開關（已封存）**：（離線回測引擎 `backtest_engine_2025.py`、回測腳本與報告已於引擎精簡時刪除，下方回測結果僅為歷史紀錄，無法再重現。）2026-09-23 的 A/B 結論：僅 `PYRAMID_ADD` 在 2025 單年對 aggressive 模式有正向 Sortino 變化（1.13 → 1.87），但在 2022–2025 多資產期間不成立；逃頂三級階梯以截斷上行換取低回撤，Sortino 下降。

### 5.13 微結構與 Skew 門檻校準研究 (`micro-snapshot` / `micro-report` / `skew-proxy`)

GEX 牆體深度（D-04）與 Skew 分位門檻都**無法回測**：GEX 快取全是 upsert，歷史期權鏈與個股 25-Delta Skew 歷史都拿不到。這三個子命令在開發機上取得替代資料，只寫 `.calibration_cache/` 與 `reports/calibration/`，不寫 DB、不改程式碼。

| 子命令 | 資料 | 用途 |
|---|---|---|
| `micro-snapshot` | 標的池最近一檔**未到期**（DTE ≥ 1）的期權鏈（與 edge 相同公式重算 GEX：$t \ge 2$ 天、$|\Delta| < 0.02$ 雜訊過濾、$OI \times 100 \times \Gamma \times S^2$），外加 20 日平均成交額、ATR、各到期日推算的週 EM。經 `market_data_service` 抓取（edge 快照 → edge 即時 → 本地 yfinance），期權鏈不裁減履約價 | 每個交易日收盤後跑一次，逐日累積 `microstructure/snapshot_YYYY-MM-DD.jsonl`（以美東日期命名） |
| `micro-report` | 所有快照（`--source edge` 的 GEX 衍生段落只用 `EDGE_DIVIDEND_FIX_SINCE` 起的快照，週 EM 仍用全部）+ 快照日**之後**的日線 | 牆體深度比分布、新舊薄牆門檻通過率、週 EM 到期日偏差、支撐牆守住率 × 深度四分位（觀察期 5 個交易日，未走完的快照不標註）；四種支撐定義的守住率並列與 PutWall 處淨 GEX $< 0$ 比例（見 [`../microstructure/02_wall_physical_constraints.md`](../microstructure/02_wall_physical_constraints.md) §5 第 7 點）；`GammaFlip重要性`：閘門 Flip 的重要性比分位與 2%／5%／10% 門檻下的剔除、改選、消失次數（見 [`../microstructure/03_gamma_flip_estimation.md`](../microstructure/03_gamma_flip_estimation.md) §5.6） |
| `skew-proxy` | CBOE ^SKEW × SPY 日線（2000 年起） | 以「日級、252 交易日、只用過去資料的 midrank」計算分位，統計各門檻的觸發率、5 日報酬（bootstrap CI）與 5 日內跌幅 > 3% 的機率 |

執行方式與其他子命令相同（`python -m calibration micro-snapshot --max-symbols 200`、`micro-report`、`skew-proxy`，容器內執行參數見 `AGENTS.md` 的 Testing 段落）。標的池為 watchlist ∪ 固定流動性清單，讀取 watchlist 時 `NEXUS_DB_NAME` 應指向複製的快照。

**`micro-snapshot` 的排程保護**（`snapshot_skip_reason()`，`--any-time` 可略過）：美東當天不是 NYSE 交易日、尚未收盤（半日市以 13:00 ET 為界），或當天快照已存在時直接結束，因此 cron 可以在週一至週五固定時間執行、重跑也安全。另有兩道資料品質保護：
- 當天到期（DTE = 0）的合約在收盤後已結算，不用來算 GEX 牆。
- 期權鏈未平倉量全為 0 的標的不寫入。Yahoo 約在美東午夜到開盤前重置期權鏈（未平倉量歸 0、IV 1e-5），這個時段的資料不代表當日收盤的牆體結構；排程必須在美東當天午夜前完成。

**資料來源的分工**：Droplet 只執行 Discord bot，不跑任何校準任務（1GB RAM，且 Yahoo 封鎖資料中心 IP）。校準資料一律由 edge 服務蒐集：

| 資料 | 蒐集者 | 內容 |
|---|---|---|
| `gex_snapshot_history` | edge 盤中輪詢（每 15 分鐘一個分桶） | bot 實際使用的 GEX 剖面（現價 ±25% 內的履約價）、現價、淨 GEX、Call／Put Wall。保留 180 天 |
| `em_snapshot_history` | edge 收盤後任務 `record_em_snapshot_once()`，美東平日 16:20～20:00 之間每天一次 | 追蹤標的在 DTE 1～14 各到期日（最多 6 檔）的價平跨式：取 Call 與 Put 都有報價、最接近收盤價的共同履約價，mid 定義與 core 相同。每個 (標的, 交易日, 到期日) 只保留第一筆；以 DB 判斷當天是否已完成，服務重啟不重抓；完全沒抓到資料時 5 分鐘後重試。保留 180 天 |

edge 不處理國定假日（維持輕量、不引入 NYSE 行事曆），假日與盤外的紀錄由 `calibration/edge_history.py` 依 NYSE 行事曆濾除。時間窗在美東 20:00 結束，避開 Yahoo 的夜間重置。

**`micro-report --source edge`（預設）**：經 `TUNNEL_URL` 呼叫 edge 的 `/api/v1/cache/history/symbols`、`/api/v1/cache/gex/history/{symbol}`、`/api/v1/cache/em/history/{symbol}`（皆分頁讀完），或以 `--edge-db` 直接讀取從 edge 主機複製來的 `edge_cache.db`（以 `connect_external_readonly()` 唯讀開啟）。每個標的、每個交易日取盤中最後一個 15 分鐘分桶作為當日收盤的牆體結構，支撐牆取現價下方淨 GEX 最大正值；20 日平均成交額與 ATR 以快照日當天（含）之前的日線計算，無前視偏差。日線為未調整日線（yfinance `auto_adjust=False`，與 GEX 履約價同口徑）；此敘述只適用 `--source edge`，前向收集快照（`micro-snapshot`）仍用還原日線，兩來源的 ADV／ATR 口徑不同。由於 edge 的 GEX 歷史自前向蒐集上線起就在累積，報告不必從零開始等待，已走完 5 個交易日觀察期的日期可以直接標註守住率。`--source snapshot` 讀取 `micro-snapshot` 的快取，保留給開發機臨時量測使用。

**前向蒐集新欄位**：`regime_evaluation_log.features_json` 於 `REGIME_CLASSIFIER` 與右側／左側進場閘門紀錄中加入 `support_wall`、`support_gex`（現價下方淨 GEX 最大正值，不套薄牆門檻）、`put_wall_gex`、`adv_dollar_20d`，以及閘門紀錄的 `skew_percentile`、`skew_percentile_source`（`CANONICAL`／`INTRADAY_FALLBACK`，雷達快速路徑可能為空，可由 `sentiment_daily_canonical` 在該日之前的筆數離線推回）。有了這些欄位，production 資料就能以事後走勢驗證牆體深度比與 Skew 門檻。

**生效日 2026-10-09（ADV 同源注入）**：此日起 `/x`（`SYMBOL_VIEW` 來源，含「進場檢核」按鈕）的 `gex_profile_data` 帶 `adv_dollar_20d`，其 regime 紀錄的牆體門檻（`_scan_gex_walls`、`_scan_resistance_wall_above_spot`、`_shared.py` 重錨）改用 ADV 正規化的薄牆門檻，與雷達來源一致；先前 `SYMBOL_VIEW` 紀錄只有 500K 絕對下限。calibration 比較前後樣本須以此日分段。ADV 與雷達同公式（`avg_vol_20d × 現價`），皆含當日未完成 K 棒，盤中會偏低。PutWall 真偽可離線重建：`put_wall_gex < thin_wall_threshold(adv_dollar_20d)` 為紙牆，`put_wall_gex < 0` 為助跌區。

此外，`gex_profile` 可用時會再記錄 Gamma Flip 重要性：`gamma_flip_raw`（閘門用的 `estimate_symbol_gamma_flip()`）、`gamma_flip_ratio`、`gamma_flip_neg_peak`、`gamma_flip_material_5pct`（排除重要性比 < 5% 的交叉後的 Flip）。沿用 `_num()` 慣例，0 記為 None，因此 `gamma_flip_raw` 有值而 `gamma_flip_material_5pct` 為空，代表排除雜訊後就沒有 Flip。

**基準結果（2026-09-22 單日快照，106 檔；^SKEW 2000-01 ~ 2026-09，6,586 個交易日）**：

- **D-03 週 EM**：以 1-DTE 推算的週 EM 中位數比直接量測的約 7-DTE 高 26%、3-DTE 高 20%，4–14 DTE 約 5%。已改為取最接近 7 DTE 的到期日（見 `valuation_pricing/02_expected_move_and_max_pain.md`）。
- **D-04 牆體深度比**：94 面支撐牆的深度比中位數約 $1.6\times10^{-4}$，p10 約 $10^{-6}$；$< 10^{-5}$ 的牆幾乎都距現價 8–66%。舊 500k 絕對門檻通過率 81.9%，新門檻 76.6%。差異全部落在 ADV \$500M–\$5B 組（84.3% → 74.5%，剔除 ORCL／CRM／XOM／COST 等遠處薄牆）；ADV > \$5B 與 < \$500M 兩組不變。
- **Skew 門檻（指數層級代理）**：日級母體下 ≥98 分位的觸發率為 4.9%（連續觸發算一次則為 146 段），高於「2%」的直覺值，因為分位序列有趨勢。高分位日之後 SPY 的 5 日跌幅 > 3% 機率（≥98：10.3%、≥90：9.9%、≥85：9.4%）**不高於**基準的 11.6%，5 日報酬 CI 都與基準重疊；反而低分位日（≤5：18.4%）的下跌風險較高（低 SKEW 常與高 VIX 的恐慌期重疊）。**結論：代理資料不支持 handoff 提議的 97.5／88／82 調降**（調降只會增加觸發、沒有預測力依據），現行門檻維持不變；是否調整以個股日級母體的前向蒐集資料為準。

**`forward-report` 的門檻前向驗證**：報告新增「門檻前向驗證」段落（`forward_log.build_threshold_studies()`），從 `features_json` 取出上述欄位（其中 edge GEX 衍生的牆體深度比、`gamma_flip_materiality` 與牆距分佈 `magnitudes` 只取事件日在 `EDGE_DIVIDEND_FIX_SINCE`（含）之後的列，並揭露排除筆數；Skew 分位用全部樣本），輸出三張表：
- 牆體深度比（`support_gex × 0.01 ÷ adv_dollar_20d`）四分位 × 勝率／逆向先觸及率；
- 以上各分桶表（D-04、Skew、依評估器拆分）的勝率與逆向先觸及率皆附日期叢集 bootstrap 95% CI（`win_ci95`／`adverse_ci95`；無日期欄時為空）。同一交易日的樣本高度相關，n 很大但交易日數很少時 CI 會很寬，方向翻轉不代表訊號；
- Skew 分位依現行門檻區間（$<15$、15–85、85–90、90–98、$\ge 98$）× 勝率，並依母體來源（`CANONICAL`／`INTRADAY_FALLBACK`）分開統計——兩者的分位語意不同，混在一起無法判讀。
- 自 PR-2 起 `REGIME_CLASSIFIER` 與 `ENTRY_SQUEEZE` 紀錄也帶 `skew_percentile`／`skew_percentile_source`（純記錄，不參與分類或擠壓判定）；報表另提供「依評估器拆分」子表（`REGIME_CLASSIFIER`／`ENTRY_SQUEEZE`／其他），避免不同母體混在一起；依母體來源的總表則依 (symbol, bar_ts, source) 對同一根 K 棒去重，只計一次（優先保留 `REGIME_CLASSIFIER` 的列）。`CANONICAL` 需每標的 ≥ 20 個交易日的日級快照，未滿前一律為 `INTRADAY_FALLBACK`，屬預期。`/x` 手動檢核（`SYMBOL_VIEW`）同樣帶 skew：hub 資料的 `skew_percentile_source` 取自計算分位的同一次 `calculate_skew` 結果（取不到則為空），不顯示於 embed。
- `gamma_flip_materiality`：只取閘門 Flip 存在的紀錄，依重要性比分成「雜訊交叉」（< 5%）與「重要交叉」兩組，比較勝率與逆向先觸及率（依日期叢集 bootstrap 的 95% CI），並附重要性比四分位。判讀規則見 [`../microstructure/03_gamma_flip_estimation.md`](../microstructure/03_gamma_flip_estimation.md) §5.6。

每組 $n < 100$ 時標示「資料累積中」。EXIT_* 紀錄不納入（其勝率語意與進場相反）。

**上線檢查清單**（部署 v080 與本節功能時）：
1. 部署前先備份 production DB：03:00 ET 的保留期清理首次執行時會刪除 60 個交易日以前的 `sentiment_history`，刪除後無法復原（v080 回填在 migration 階段執行，順序上不受影響）。
2. 部署後以 `.backup` 取得快照，確認 `sentiment_daily_canonical` 回填了多少標的、每標的多少個交易日；回填 0 筆代表舊資料都落在盤外時段或只有舊 `SKEW` 序列，屬預期情形，由每日排程累積。
3. 次一交易日確認 16:15 ET 的 `📸 [Canonical 日級快照]` 與 08:45 ET 的補寫日誌都有出現。
4. 部署新版 edge 後，第一個交易日收盤後確認 edge 日誌出現 `[em_snapshot] … 寫入 N 筆到期日跨式`。edge 離線的日子不會有 EM 與 GEX 歷史，只會少樣本，不影響其他日的標註。

**停損墊片比較（`micro-report` 的「停損墊片比較」段落）**：母體為 `edge_PutWall` 且 `tested` 的事件（與「支撐定義比較」同一個 tested 定義；`atr_1d` 缺失而排除的件數另列於報表「atr_1d缺失排除」與備註，與「支撐定義比較」的 edge_PutWall tested 件數差即為此數），對 `0.5×ATR15m(現行)`、`0.25×ATR1D`、`0.5×ATR1D` 三種墊片（倍數取自 `room_threshold._ROOM_STOP_ATR_15M_MULTIPLIER`／`_DAILY_NOISE_STOP_ATR_1D_MULT`，標籤動態組成），以 $\text{stop} = \text{wall} - \text{buffer}$ 計算：觸發率（觀察期最低價 $\le$ stop）、掃損收回率（觸發且最後收盤 $\ge$ wall）、真破率（觸發且最後收盤 $<$ stop），CI 同樣依日期叢集 bootstrap。**條件率的分母是該墊片的觸發數**，另輸出「掃損無條件率」「真破無條件率」（分母皆為全部 tested 事件，三種墊片共用，才能互比）。統計鍵為中性的 `{n, hits, n_dates, rate, ci}`（支撐守住率沿用既有鍵）。snapshot 沒有 15m ATR，ATR₁₅ₘ 以 ATR₁D/$\sqrt{26}$ 折算（沿用 `room_threshold._BARS_PER_SESSION`）。樣本門檻沿用可標註日期 $\ge 20$、tested $\ge 30$，不足時輸出「樣本不足，不判讀，維持現行 0.5×ATR₁₅ₘ」；**每種墊片的觸發數也須 $\ge 30$**，未達者標「觸發樣本不足」，其條件率不可判讀（可先比較無條件率）。每種墊片另列成本面：`停損距離%`（墊片 ÷ 牆價，平均與中位數）、`停損距離ATR1D`，以及 `每事件模擬報酬`（左側於牆價進場；觀察期最低價 $\le$ stop 則以 stop 成交、報酬 $\text{stop}/\text{wall}-1$，未計跳空與滑價，否則以觀察期最後收盤平倉；平均與日期叢集 95% CI，單位 %）與 `每事件模擬報酬_觸牆子集`（僅最低價 $\le$ wall、進場確實會成交的事件）。寬墊片掃損較少，但每次停損虧損較大，樣本充足時須併看各墊片 `每事件模擬報酬` 的 CI 再決定。標註事件上的 `_path` 僅供計算，輸出報表前剔除。`/x` 目前只並列日線噪音帶參考停損，閘門不動。

**判讀準則**：
- `GEX_WALL_MIN_DEPTH_RATIO`：累積 ≥ 20 個快照日後看 `micro-report` 的守住率 × 深度四分位，**只判讀上調方向**：若 Q2 仍明顯低於 Q3/Q4，代表門檻應上調到 Q2/Q3 分界。每組至少 30 次 tested 才下結論。`micro-report` 的深度四分位表每組附日期叢集 95% CI 與自動「判讀」：可標註日期 < 20 或任一組 tested < 30 輸出「樣本不足」；Q2 的 CI 上界低於 Q3 與 Q4 的 CI 下界才提示可提案上調，否則維持現行門檻（閘門仍不得先改）。
  - **下調方向擱置（2026-11-26 使用者決定）**：原「Q1（最淺）與 Q2 的守住率相近且顯著高於『未測試』基準即可下調」的條件擱置，不定義該基準、不提案下調。理由：淺牆多半離現價較遠（上方基準結果：深度比 $< 10^{-5}$ 的牆幾乎都距現價 8–66%），守住率高可能只反映距離而非牆體強度；距離混淆未控制前，即使定義「未測試」基準也難以解讀。`micro-report` 深度四分位表的 `下調判讀` 鍵註明此決定。
- Skew 門檻：`CANONICAL` 紀錄交易日數累積 ≥ 60 後，以 `features_json.skew_percentile` 分組比較閘門紀錄的事後走勢（`regime_evaluation_outcome`）。高分位組的逆向觸碰率須顯著高於基準（bootstrap CI 不重疊）才有調整依據。
  - **計數口徑（2026-11-26 使用者決定以實際紀錄日計；細部口徑隨同日計畫核可）**：以實際紀錄日計，不是日級母體（`sentiment_daily_canonical`）累積的天數。紀錄交易日＝`forward-report`「Skew 分位區間」母體 `CANONICAL` 所用的列（已標註、非 `EXIT_*`、`skew_percentile` 有值且 `skew_percentile_source = 'CANONICAL'`，不分來源、評估器與標的）之事件日（`bar_ts` 的美東日期）不重複數；報表以 `skew_canonical_dates`（門檻 `forward_log.SKEW_MIN_CANONICAL_DATES`）輸出。

### 5.14 通知成效前向評估 (`notification_dispatch_log` / `notif-report`)

**問題**：每個通知頻道「讓使用者照做」究竟改善還是傷害了 B&H 投組的下行風險表現，過去沒有任何資料可以回答。回測只能評估引擎，看不到使用者實際收到、實際可能照做的訊號。

**資料流**：
1. `services/notification_dispatcher.notify()` / `notify_many()` 的呼叫端對**帶標的且可行動**的推播傳入 `record=DispatchRecord(...)`（動態轉倉指令經 `rollover_dispatch_record()` 映射、DITM 獲利鎖定、Covered Call 解套、自選進場顧問、SEC 論點破滅、價量突破）。只有**實際入列之後**才記錄：頻道關閉、去重擋下、乾跑抑制、入列失敗都不記錄；只有 leader 實例記錄（`bot._is_leader_instance is True`，單元測試的 mock bot 不會污染資料）。
2. 紀錄進有界 deque，於各排程週期結尾一次批次寫入 `notification_dispatch_log`（v083，唯一鍵：使用者／頻道／標的／情境／動作／交易日）。`ENABLE_NOTIFICATION_DISPATCH_LOG=false` 時完全 no-op。
3. 03:30 ET `run_dispatch_outcome_labeling()`：送達已滿 20 個交易日（`market_time.get_trading_days_ago_utc(21)` 截點）且非 INFO 的紀錄，以日線計算「照做」與「持有不動」兩條逐日報酬路徑（`market_analysis/notification_outcome.py`），寫入 `notification_dispatch_outcome`。資料不足時延後重試，超過 90 天仍不足才標 `NO_DATA`。**延伸視窗**：已以 20 日標註者，滿 60 個交易日後以 60 日路徑覆寫同一列（送達後 150 天內持續重試；逾期則保留 20 日結果）。20 日路徑恰為 60 日路徑的前 21 期，兩個視窗可直接並列比較。
4. 開發機以 `python -m calibration notif-report --snapshot-db <快照>` 產出報告；**只讀快照、不寫 DB、不改參數**。

**反事實建構**（每則通知獨立、1 單位名目部位；現金報酬為 $R_f = 4.5\%$）：

| 訊號 | 持有不動曝險 | 照做曝險 | 來源 |
| :--- | :---: | :---: | :--- |
| ENTRY | $0$ | $\pm$ratio | 進場顧問、`OPEN_PYRAMID`、`OPEN_SHORT`、價量向上突破 |
| REDUCE | $1$ | $1 - $ratio | 轉倉 `REDUCE`（`sell_ratio`）、Covered Call 解套（ratio = 0.3，典型價外 call 的 Delta） |
| EXIT | $1$ | $0$ | `LIQUIDATE`、結構失效類顧問告知（`SL*`）、DITM 獲利鎖定、SEC 論點破滅、價量向下跌破、保護性 Put（上限近似） |
| INFO | — | — | `HOLD`、`BTC`、目標區顧問告知、所有期權部位指令（標的價格路徑無法近似期權損益） |

路徑起點無前視：送達於美東 16:00 前，當日收盤為第一個觀測；之後則從下一個交易日開始。參考價優先用送達當下價格，缺值時用第一個觀測日之前最後一根收盤。

**報告合併**：同一 (頻道, 情境, 視窗) 內把所有事件的逐日報酬**串接成一條序列**再計算 Sortino（MAR = $R_f$）與 CVaR95，而不是逐筆計算後平均——單一事件只有 21 個觀測，逐筆 Sortino 會被下行差接近 0 的極端小樣本主導，也不足以估計 95% 尾部。MDD 與總報酬由截斷後的序列重算，取逐事件差的平均。信賴區間以事件為單位 bootstrap 重抽樣（保留事件內的時間相關性；固定 seed，可重現）。

**雙視窗**：報告並列 20 日（全部已標註事件，取前 21 期）與 60 日（已延伸者）。防護類訊號（停損、逃頂、基本面出場）的價值常在更長期間才顯現——2025 年 NVDA 在 SL1 結構失效出場後三個月才跌到 −37%——只看 20 日會系統性低估它們；減碼類訊號的機會成本同樣可能在 60 日才完整顯現。**兩個視窗結論相反時視為無法判定。**

**判讀準則**（Sortino 為主，見 [`../risk_portfolio/07_downside_risk_sortino_var_cvar.md`](../risk_portfolio/07_downside_risk_sortino_var_cvar.md)）：

| 條件 | 結論 |
| :--- | :--- |
| 該組已標註事件 $< 20$ | 樣本不足，只描述不判讀 |
| ΔSortino 95% CI 上界 $\le 0$，且 ΔCVaR95 $\ge 0$（照做沒有降低尾部損失） | **建議該頻道（或該情境）在 B&H 預設情境下關閉**——人工審核後另開 PR 調整註冊表，工具不自動改 |
| ΔSortino 95% CI 下界 $> 0$ | 照做顯著改善 Sortino，維持開啟 |
| 其他 | 無法判定，繼續累積 |

ΔMDD 與 Δ總報酬只作輔助描述：B&H 使用者最在意的是「照做是否以截斷上行換取低回撤」，這正是 Sortino 會抓出、而 MDD 單獨看不出的情形。

**已知限制**：反事實忽略交易成本與稅；轉倉類指令（機會成本、核心資金部署）只評估「賣出來源標的」這一腿，不含買進目標標的；ENTRY 以 1 單位計，與實際倉位模型不同；保護性 Put 以「完全出場」近似會高估其效果；空頭部位的 REDUCE／EXIT 需指令帶 `direction == "SHORT"` 才會取負號（目前只有做空進場指令帶此欄位）。


### 5.15 總經訊號乾跑前向記錄 (`macro_signal_log` / `macro-forward-report`)

**問題**：使用者的目標是平時 100% 持有科技股，依總經狀況轉到 VOO，甚至 BOXX。歷史回測（2007–2025）顯示信用利差、Sahm、升息等指標都在崩跌開始後才亮；而 LLM 時代（2023 起）的市場結構可能已改變，歷史關係未必成立，且新時代的資料太短、無法回測驗證。因此改用**前向乾跑**：每天計算候選指標與三態判定，**只寫入資料庫、不推播、不影響任何建議**，累積真實資料後再判讀哪些指標真的領先。

**三態判定**（`market_analysis/macro_signals.py`，門檻皆 PRE_CALIBRATION，事先依經濟邏輯訂定，**不得依回測回頭調整**）：

| 層級 | 指標 | 資料 | 警訊條件 |
| :--- | :--- | :--- | :--- |
| 第二層（系統性危機 → BOXX） | `vix_term_inversion` | ^VIX ÷ ^VIX3M（每日） | $\ge 1.0$ |
| | `fin_stress` | FRED `STLFSI4`（每週） | $\ge 0$ |
| | `claims_surge` | FRED `ICSA`（每週） | 4 週平均較過去 52 週內 4 週平均低點上升 $\ge 20\%$ |
| 第一層（利率衝擊 → VOO） | `real_yield_jump` | FRED `DFII10`（每日） | 126 筆觀測變化 $\ge +1.0$ pp |
| | `two_year_jump` | FRED `DGS2`（每日） | 126 筆觀測變化 $\ge +1.0$ pp |
| | `tech_relative_weak` | 固定科技池（`config.MACRO_TECH_POOL`）等權 vs VOO | 63 交易日報酬差 $\le -5$ pp |
| 對照組（只記錄，不參與判定） | `credit_spread_widen` | FRED `BAA10Y` | $\ge$ 126 筆均值 $\times 1.2$ |
| | `sahm_rule` | FRED `SAHMREALTIME` | $\ge 0.50$ |
| | `fed_hike_cycle` | FRED `DFF` | 126 筆觀測變化 $\ge +1.0$ pp |
| | `hy_oas_widen` | FRED `BAMLH0A0HYM2`（高收益債 OAS，每日） | $\ge$ 126 筆均值 $\times 1.2$ |
| | `ig_oas_widen` | FRED `BAMLC0A0CM`（投資級債 OAS，每日） | $\ge$ 126 筆均值 $\times 1.2$ |

- 第二層任一亮 → `WORST`（建議 BOXX）；否則第一層任一亮 → `CAUTION`（建議 VOO）；否則 `GOOD`（100% 科技股）。資料不足（`flag = NULL`）不視為亮起。
- 狀態需連續 5 個交易日（`CONFIRM_DAYS`）成立才切換；同時記錄未經確認的原始狀態。上線初期未滿 5 天且無前一確認狀態時，確認狀態為 `NULL`（暖機期）。
- HY／IG OAS 在 FRED 僅約 3 年歷史（2023-11 起），僅記錄、不參與判定；與 `credit_spread_widen`（BAA10Y）並列，以前向比較哪個利差序列先亮。
- 科技池刻意使用固定清單、不讀使用者持倉，前向資料才能跨時間比較。

**前視防護（資料可用日）**：每筆 FRED 觀測同時存「所屬日期」與「可用日」，判定只用 `available_date <= 當天` 的觀測（`available_date_for()`，寧晚勿早）：

| 序列 | 可用日規則 |
| :--- | :--- |
| 每日序列（DFII10、DGS2、DGS10、BAA10Y、BAMLH0A0HYM2、BAMLC0A0CM、DFF） | 觀測日的下一個平日（FRED 次一營業日更新） |
| STLFSI4 | 觀測日（週五）+ 6 天（隔週四公布） |
| ICSA | 觀測日（週六，週結束）+ 5 天（隔週四公布） |
| SAHMREALTIME | 次月 10 日，遇週末順延（實際於次月第一個週五就業報告後可算，採保守近似） |

**修正偏差防護**：`macro_series_observation` 以 `(series_id, obs_date)` 為主鍵、`INSERT OR IGNORE`——FRED 事後修正（ICSA、Sahm 最常見）時**保留首次看到的值**。上線當天一次載入的 3 年歷史是當時的最新版本；上線之後的觀測才是真正的「當時所見」。

**資料流**：
1. 16:15 ET `dynamic_after_market_report`（leader-only、`is_memory_safe()`、`ENABLE_MACRO_SIGNAL_LOG`）呼叫 `services/macro_signal_service.run_macro_signal_job()`。
2. 以 `fredgraph.csv` 抓取最近 3 年的 FRED 序列（經 `services/single_flight.py`；單一序列失敗不影響其他序列），寫入 `macro_series_observation`（v084）。
3. 以 `get_vix_term_structure()` 取 VIX 期限結構；以 `get_history_df()`（`Semaphore(3)`）取科技池與 VOO 日線。
4. 計算 11 個指標、原始與確認三態，單一交易寫入 `macro_signal_log`（唯一鍵：交易日 + 指標）與 `macro_regime_log`（唯一鍵：交易日），`INSERT OR REPLACE`，同日重跑冪等。任何一步失敗只記 log、不拋出，不影響同一排程的其他任務。

**離線報告**：開發機以 `python -m calibration macro-forward-report --snapshot-db <快照>`，只讀快照、不寫 DB、不改參數。輸出已確認三態的區段（起訖日、天數）、各指標亮起時段，以及每段狀態開始後 20／60 個交易日科技池（等權）、VOO、BOXX 的報酬與「科技池 − VOO」差。**判讀**：`CAUTION`／`WORST` 開始後科技池相對轉弱，代表訊號領先；科技池反而較強，代表訊號落後（在反彈期才防守，正是歷史回測中三態切換失敗的原因）。

**需要累積多久**：60 個交易日的前向報酬需要約 3 個月；要看到指標在一次真正的回檔／崩跌前後的行為，則取決於市場何時出現壓力事件——平靜期間多數指標不會亮起，只能確認「沒有誤報」。在累積到至少一次 $\ge 10\%$ 回檔之前，不應據此啟用任何切換或推播。 **回檔定義（2026-11-26 使用者決定量 SPY 收盤價自高點回落；高點與期間口徑隨同日計畫核可）**：不挑當時跌最多的標的。前向紀錄期間（`macro_regime_log` 首日至末日）任一交易日的收盤價，相對其前 252 個交易日（含當日）最高收盤價跌幅 $\ge 10\%$，即視為出現一次；報表以「SPY 回檔檢核」段落（`spy_drawdown`；常數 `macro_forward_report.DRAWDOWN_SYMBOL`／`DRAWDOWN_THRESHOLD`／`DRAWDOWN_PEAK_LOOKBACK`）輸出最大回落、日期與是否已出現。

---

### 5.16 多資產歷史資料來源與資料品質判定（Alpaca／Yahoo）

本節保留歷史 1h 資料的來源與品質判定方法（`fetch-alpaca-1h`、`alpaca-seam`）。（離線回測引擎 `backtest_engine_2025.py`、回測腳本與報告已於引擎精簡時刪除，下方回測結果僅為歷史紀錄，無法再重現。）

**資料來源**

| 資料 | 來源 | 說明 |
| :--- | :--- | :--- |
| 日線 | Yahoo（`python -m calibration fetch`） | 回溯至上市日；200 日均線等特徵需要暖機期 |
| 1h 線 2021-11 → 2025-12 | Alpaca SIP（`python -m calibration fetch-alpaca-1h`） | Yahoo 1h 只有最近約 730 天；多資產快取整段改由 Alpaca 提供，不與 Yahoo 1h 接合 |
| BOXX | Yahoo 日線；2022-12-28 上市前以 BIL 日報酬代理 | 供日線策略回測使用 |

Alpaca 慣例：價格用 `adjustment=all`（分割 + 股息，與 Yahoo `auto_adjust` 一致）；**成交量自行做分割調整**（原始量 × raw 收盤 ÷ 僅分割調整的收盤）——Alpaca 調整後的成交量不可靠（TSLA 2022-08 分割前被多乘 3 倍）。只用 `feed=sip`（IEX 只有全市場約 2.5% 的量，會讓量比失真）。TSLA 2022-08、GOOGL 2022-07、NVDA 2024-06 三次分割前後的量連續。

**資料品質判定：以同一根 K 棒的量比為準**

判定 Alpaca 與 Yahoo 是否一致時，比較**同一根 1h K 棒**的成交量（`alpaca-seam` 子命令，`calibration/alpaca_history.py::compare_with_cache`）：逐根量比中位數偏離 1 不超過 10%，且兩者各自計算的 `vol_ratio` 在進場門檻（1.15／1.25）上的判定翻轉比例不超過 5%。

**不可**拿「Alpaca 當日小時量加總」對「Yahoo 日線成交量」：兩個來源的小時線都只含常規時段，日線含盤前盤後，Yahoo 自己的小時加總對自己的日線也只有 0.80–0.94，會讓任何小時資料都不及格。2026-09 的重疊期間（2023-10 → 2025-12）實測：

| 標的 | 逐根量比 A/Y 中位數 [p10, p90] | 小時加總 A / Yahoo 日線 | 對照：Yahoo 小時加總 / Yahoo 日線 | vol_ratio 判定翻轉 @1.15／@1.25 |
| :--- | :---: | :---: | :---: | :---: |
| VOO | 1.000 [0.926, 1.001] | 0.907 | 0.933 | 2.6%／2.9% |
| NVDA | 1.000 [0.980, 10.000]\* | 0.866 | 0.862 | 3.3%／2.4% |
| META | 1.000 [0.947, 1.012] | 0.826 | 0.840 | 2.0%／2.1% |
| GOOGL | 1.000 [0.948, 1.015] | 0.786 | 0.798 | 2.0%／1.9% |
| TSLA | 1.000 [0.934, 1.007] | 0.913 | 0.941 | 2.4%／1.7% |
| MU | 1.000 [0.948, 1.003] | 0.823 | 0.841 | 2.1%／1.9% |
| PLTR | 1.000 [0.935, 1.001] | 0.911 | 0.941 | 1.6%／1.5% |
| FCX | 1.000 [0.982, 1.000] | 0.828 | 0.834 | 1.8%／1.4% |
| MRNA | 1.000 [0.974, 1.004] | 0.869 | 0.874 | 2.0%／1.5% |
| GLD | 1.000 [0.912, 1.000] | 0.910 | 0.941 | 3.0%／2.9% |

\* NVDA 2024-06-10 分割前的比值為 10.0：**Yahoo 的小時成交量沒有做分割調整**，Alpaca 才是正確的一方；分割後為 1.0。價格方面，FCX 的 Alpaca 與 Yahoo 日線有約 0.36% 的股息調整差異，其餘在 0.02% 以內。結論：繼續使用 Alpaca SIP。

**BOXX 大盤退場實驗（已封存）**：回測顯示 6 次退場中只有 1 次真正避開下跌、其餘 5 次是 whipsaw，2022 年 Sortino 反而變差；結論與總經三態一致——擇時無效（見 [`../strategies/09_static_allocation_rebalance.md`](../strategies/09_static_allocation_rebalance.md)）。

**重現資料抓取**（於 `nexus_core/` 以 AGENTS.md「Offline Calibration」的容器方式執行；Alpaca 金鑰只以環境變數傳入——不得把 `.env` 複製進映像）：

```bash
python -m calibration fetch --universe VOO,SPY,NVDA,META,GOOGL,TSLA,MU,PLTR,FCX,MRNA,GLD,BIL,BOXX --cache-dir /app/.calibration_cache/multi_asset
python -m calibration fetch-alpaca-1h --universe VOO,NVDA,META,GOOGL,TSLA,MU,PLTR,FCX,MRNA,GLD --start 2021-11-01 --end 2025-12-31 --cache-dir /app/.calibration_cache/multi_asset
```

### 5.17 /x 閘門決策的前向紀錄（呈現先行，判定不動）

下列四項閘門一律「呈現先行＋前向紀錄」，待 `forward-report` 樣本足夠再決定要不要接進判定；在此之前**不得**改閘門：

- **(a) 擠壓 T3 遇日內破位是否否決**：`record_squeeze_entry` 的 `features_json` 新增 `65m_mv`、`15m_mv`（`momentum_value` 取兩位小數，缺框架為 `null`）與 `intraday_conflict`（`assess_intraday_conflict(matrix)`，僅判「65m／15m 動能負且增強」）。
- **(b) 貸方價差賣出腿是否納入 STO 封頂**：`classify_dynamic_regime` 公開入口 wrapper 以相同參數重算 `detect_uoa_sto_call_physical_cap`，經 `record_regime_classification(extra_features=...)` 併入 `sto_cap_base_strike`（現行判定）與 `sto_cap_shadow_strike`（`include_credit_short_legs=True` 的影子值；皆為 0 時存 `null`），以及 `sto_cap_shadow_changes_decision`（`base` 無封頂而 `shadow` 有封頂＝納入貸方腿會改變判定）。影子運算只在紀錄器啟用（已標記評估來源且功能開啟）時才執行；計算失敗時改記 `sto_cap_shadow_error = true`，以區分「沒算」與「沒命中」。分類結果與 `is_structural_cap` **不使用**影子值；`include_credit_short_legs` 預設 `False`，行為不變。
- **(c) PutWall 紙牆／助跌是否改停損錨點**：不需新欄位。`put_wall_gex`（PutWall 處**淨** GEX）與 `adv_dollar_20d` 已在 `features_json`，離線重建：`put_wall_gex < thin_wall_threshold(adv_dollar_20d)` 為紙牆，`put_wall_gex < 0` 為助跌。
- **(d) 週線 RSI(14) 超賣與日線超賣重返是否納為放行或加碼閘門**：`evaluate_symbol()` 重用既有的 2 年日線呼叫純函式 `market_analysis/rsi_reentry.py::compute_rsi_reentry()`（`PRE_CALIBRATION` 具名常數：`WEEKLY_RSI_OVERSOLD = 30.0`、`WEEKLY_RSI_NEAR_OVERSOLD = 35.0`、`WEEKLY_RSI_OVERBOUGHT = 70.0`、`DAILY_RSI_OVERSOLD = 30.0`、`DAILY_REENTRY_LOOKBACK_BARS = 5`），並由 `record_squeeze_entry` 於 `features_json` 寫入四個影子欄位：`w_rsi_14`（已收盤週線 Wilder RSI(14) 取兩位小數）、`w_rsi_os`（`true`/`false`/`null`）、`d_rsi_14`（已收盤日線 Wilder RSI(14) 取兩位小數）與 `d_reentry`（`TRIGGERED`／`OVERSOLD_WATCH`／`NONE`／`NO_DATA`）。`w_rsi_14` 與 `d_rsi_14` 不經 `_num()`（保留合法的 `0.0`），四欄合計約 85 bytes，總 JSON 長度仍須嚴格遵守 `_FEATURES_JSON_MAX = 2048`。現行實盤策略閘門（`squeeze_entry/rules.py`、`dynamic_rollover/left_side_entry.py`、`strategy/indicators.py`、`signal_calculator.py`）**一律維持不動**，須待 `forward-report` 累積足夠前向樣本並驗證「週線超賣＋日線重返」確實帶來統計顯著的超額或勝率改善後，方得另案評估是否接線。

### 5.18 擠壓進場影子否決（「管線式一票否決」提案的前向紀錄）

**提案背景**：技術面（擠壓進場）喊進場，但微結構（上方 CallWall／負 Gamma 泥淖貼近、Max Pain 引力）、盈虧比、停損寬度或總經事件亮紅燈時，兩邊結論互相衝突。提案是把這些改成「一票否決」，由微結構／盈虧比／總經任一項擋下技術面進場。

**為何不直接硬擋**：既有證據不支持。strategies/10 §3.2 的壓力區閘門研究顯示，被擋下的「衝擊壓力區中」組 20 日超額為 +0.62%，放行組為 +0.31%，皆 $|t| < 2$：沒有證據顯示擋下有幫助。PutWall 的定義差異見 [`../microstructure/02_wall_physical_constraints.md`](../microstructure/02_wall_physical_constraints.md) §5 第 7 點與本檔 §5.13 的 micro-report 段落；GEX 只使用最近到期日、配息標的 q 的修正見 [`../microstructure/03_gamma_flip_estimation.md`](../microstructure/03_gamma_flip_estimation.md) §5.w。因此比照 §5.17：呈現先行、前向紀錄，**判定、停損與推播一律不動**。

**契約欄位**（`record_squeeze_entry` 的 `features_json`，不參與任何判定；缺輸入寫 `null`，三值為 `true`／`false`／`null`＝無資料；`features_json` 上限 `_FEATURES_JSON_MAX = 2048` 字元，超過時整列 features 變 `null`）。旗標門檻皆為 PRE_CALIBRATION／僅紀錄、不參與判定的具名常數，定義於 `market_analysis/squeeze_entry/shadow_vetoes.py`：

| 旗標鍵 | 成立條件 | 常數 |
| :--- | :--- | :--- |
| `sv_f_ceil` | `sv_cw_atr ≤ 1.5` 或 `sv_sw_atr ≤ 1.5`（CallWall／上方負 GEX 泥淖距現價 ≤ 1.5 ATR₁D）；兩者皆無資料時 `null` | `SHADOW_CEILING_ATR = 1.5` |
| `sv_f_skew` | `skew_percentile ≥ 80`；無資料時 `null`（解讀與後續校準接線須適用 `LONG_GAMMA`＋日線 `SQZ` 擴張＋動態 `CallWall` 向上重錨定之高 Skew 豁免，該條件下不視高 Skew 為否決且於大盤轉正時晉升第一順位追蹤） | `SHADOW_SKEW_PCTL = 80.0` |
| `sv_f_mp` | `sv_mp_dte ≤ 2` 且 `sv_ngex == 1` 且 `sv_mp_dist > 3.0`（Max Pain 距到期日近、淨 GEX 為正、現價高於 Max Pain 逾 3%）；任一輸入無資料時 `null` | `SHADOW_MP_MAX_DTE = 2`、`SHADOW_MP_DIST_PCT = 3.0` |
| `sv_f_rr` | `sv_rr < 2.0`（牆位盈虧比：目標 `min(CallWall, 泥淖)`，停損 `PutWall − 0.5×ATR₁D`）；無資料時 `null` | `SHADOW_MIN_RR = 2.0` |
| `sv_f_wide` | `sv_stop_pct > 10.0` 或 `sv_wstop_pct > 10.0`；兩者皆無資料時 `null` | `SHADOW_MAX_STOP_PCT = 10.0` |
| `sv_f_mev` | 高影響總經事件 `−2 ≤ sv_mev_h ≤ 48`（事件前 48 小時＋公布後 2 小時，與既有 `has_macro_guard` 一致；`sv_mev_h` 以事件 ISO 時間與當下重算，不用凍結的 `tte_hours`）；日曆成功且無事件為 `false`，日曆失敗為 `null` | `SHADOW_MACRO_EVENT_HOURS = 48.0`、`SHADOW_MACRO_POST_HOURS = 2.0` |
| `sv_any` | 上述六旗標任一為 `true` → `true`；全為 `false` → `false`；否則（無 `true` 但有 `null`）→ `null`；**不含信用利差旗標** | — |
| `sv_f_hy_lvl` | `sv_hy_oas ≥ 400`（對齊 /market 高收益債利差黃色下限）；HY 缺值、`sv_hy_age_d` 為 `null`、`< 0`（觀測日晚於 today）或 `> 5` 時 `null` | `SHADOW_HY_OAS_BPS = 400`、`SHADOW_CREDIT_STALE_DAYS = 5` |
| `sv_f_hy_chg` | `sv_hy_chg1m ≥ 50`（HY OAS 1M 變動 ≥ +50 bps）；1M 變動缺值、`sv_hy_age_d` 為 `null`、`< 0`（觀測日晚於 today）或 `> 5` 時 `null` | `SHADOW_HY_CHG1M_BPS = 50`、`SHADOW_CREDIT_STALE_DAYS = 5` |
| *報表衍生* `sv_f_rr22`（不在契約內） | 由原始 `sv_rr` 於報表端計算：`sv_rr < 2.2` 為 `true`；`sv_rr` 缺值、`null`、非數字（字串／布林）或 NaN 時 `null`。**不寫入 `features_json`、不屬 `SHADOW_FLAG_KEYS`、不計入 `sv_any`**；與 `sv_f_rr`（`< 2.0`）分開，原供 2.2 切點的前向判讀，判讀已於 2026-11-27 退役 | `SHADOW_DERIVED_RR_THRESHOLD = 2.2`（報表標籤「牆位盈虧比 <2.2（報表衍生）」） |

原始值鍵（`sv_cw`、`sv_cw_atr`、`sv_sw`、`sv_sw_atr`、`sv_pw`、`sv_rr`、`sv_wstop_pct`、`sv_stop_pct`、`sv_mp_dist`、`sv_mp_dte`、`sv_ngex`、`sv_mev_h`、`sv_gex_stale`，以及信用利差的 `sv_hy_oas`、`sv_hy_chg1m`、`sv_hy_age_d`、`sv_ig_oas`）一併寫入供離線重算；信用利差原始值（整數 bps，0 保留）不論是否過期都照記，過期只讓旗標為 `null`；`sv_hy_age_d` 為 `today − 觀測日` 的日曆天數（觀測日解析失敗為 `null`；負值代表觀測日晚於 today，兩旗標為 `null`）；IG 只記原始值、無旗標；`sv_*` 數值不得經過 `evaluation_recorder._num()`（它把 `0.0` 轉成 `None`，會讓 DTE=0、偏離 0.0%、tte 0.0h 消失）。

**信用利差旗標為何不併入 `sv_any`**：`sv_any` 的口徑維持原六旗標，使新舊樣本可比；`sv_f_hy_lvl`／`sv_f_hy_chg` 於報表中各自獨立分組。資料來源為 `services/credit_spread_service.get_credit_spreads()`（FRED，約落後 1 個營業日；觀測日距今 > 5 日曆天旗標為 `null`）。`_compute_shadow` 以 `asyncio.wait_for(asyncio.shield(...), timeout=SHADOW_CREDIT_TIMEOUT_SECONDS)` 取值（`/x` 與自選雷達的評估路徑 inline await，快取過期時 FRED 抓取最長 8 秒，不得讓使用者等）；逾時或任何例外只讓信用欄位為 `null`，其餘 `sv_*` 照記，背景刷新由 `shield` 繼續完成並寫入快取。僅紀錄，不參與任何判定。

**報表**：`calibration forward-report` 的「擠壓乾跑翻轉檢核」每個來源區塊（主結果 `WATCHLIST_ADVISOR`、全部來源參考）末尾新增「影子否決分組（僅參考，判定不動）」。分組順序為契約旗標（`SHADOW_FLAG_KEYS`）後接報表衍生分組 `sv_f_rr22`。對每個旗標，只取 20 日報酬已可得的獨立事件，分「成立」與「放行」兩組（旗標為 `null` 者計入「無資料」、不進任一組），以事件日期分群 bootstrap 比較「成立組 − 放行組」的 20 日報酬差。舊快照沒有 `features_json` 欄時，所有旗標視為無資料、判讀「樣本不足」，報表照常產出；價格不可得時顯示「價格不可得」。

**判讀規則**（`SHADOW_MIN_N = 10`、`SQUEEZE_MIN_DATES = 20`；不適用於下方退役說明所列的四組）：

| 條件 | 判讀 |
| :--- | :--- |
| 任一組 $< 10$ 筆，或任一組事件交易日數 $< 20$ | 樣本不足 |
| 差的 95% CI 上界 $< 0$ | 影子否決組顯著較差（支持評估接進判定，仍須人工審核） |
| 差的 95% CI 下界 $> 0$ | 影子否決組反而較好（不支持否決） |
| 其他 | 無顯著差異（不支持否決） |

只有「顯著較差」且各組 n 足夠時，才由使用者決定是否把該否決接進判定；接進判定須另開 PR 並重新審核，本報表不會自動變更任何常數或閘門。

> **退役說明（2026-11-27 使用者決定）**：`sv_f_ceil`、`sv_f_rr`、`sv_any` 與報表衍生 `sv_f_rr22` 的判讀退役。自 2026-10-30 起的擠壓評估中四者幾乎恆為 `true`（以標的日計，`sv_f_ceil` 放行約 1%）：edge CallWall 取現價以上 Call GEX 最大的履約價（`nexus_edge_scraper/gex_scraper.py`），通常緊貼現價（`sv_cw_atr` 中位數約 0.4–0.5 ATR₁D）；相對於 1.5 ATR₁D 與盈虧比 2.0 的尺度，放行組在可預見期間內難以達到「各組 ≥ 10 筆且 ≥ 20 個事件日」（截至 2026-11-25 快照，影子期獨立事件的 `sv_f_rr22` 放行組為 0）。因此這四組不再據以評估接進判定，原定約 12/1 的 `sv_f_rr22` 審查取消。紀錄欄位照寫、報表照列分組數據，判讀欄固定為「已退役」（`forward_log.SHADOW_RETIRED_KEYS`）；其餘旗標（`sv_f_skew`、`sv_f_mp`、`sv_f_wide`、`sv_f_mev`、`sv_f_hy_lvl`、`sv_f_hy_chg`）的判讀規則不變。要重啟須另定定義（例如改 CallWall 口徑或門檻）。

**刻意不納入**：
- 大盤負 Gamma：已是硬否決（`SHORT_GAMMA_CRITICAL`），不重複。
- Kelly 0 口：依帳戶而定，而擠壓紀錄跨使用者共用，無法放進同一份紀錄。

**日曆限制**：總經日曆只從今天起抓，`sv_f_mev` 只涵蓋今日起的事件；公布後 48 小時那半段沒有資料，刻意不判。

### 5.19 體制停損 κ 離線比較（`regime-stop-report`）

**目的**：回答「持有於 GEX 錨點之上的部位，依體制調整停損墊片 κ（$\text{stop} = \text{anchor} - \kappa \times ATR_{15m}$）是否優於現行固定 $\kappa = 0.5$」。假說（已放棄的規格提案 `08_factor_covariance_and_regime_stop_pipeline.md` §2.4／§3.2，未合併）為 Long Gamma $\kappa = 1.75$、Short Gamma $\kappa = 0.40$、財報／重大總經事件前 48 小時 $\kappa = 0$。本命令只產出報告，**不修改任何正式參數**（現行常數 `_MICROSTRUCTURE_SL_STRUCTURAL_ATR_MULT = 0.5`）。

**資料來源**：edge GEX 歷史（沿用 `build_edge_snapshots`，與 `micro-report --source edge` 相同的 `--edge-db`／`TUNNEL_URL`）、production 快照 DB（`--snapshot-db`，唯讀）的 `sec_filing_event`（8-K 且 Item 含 `2.02` 視為財報）與 `economic_calendar_events`，以及快照日之後的**未調整**日線（yfinance `auto_adjust=False`，與 GEX 履約價同口徑）。edge GEX 快照只取 `EDGE_DIVIDEND_FIX_SINCE`（含）起者（股息率單位修正，[`../microstructure/03_gamma_flip_estimation.md`](../microstructure/03_gamma_flip_estimation.md) §5.w），結果以 `edge_gex_since`、`n_snapshots_before_gex_since` 揭露排除筆數。

**體制定義**（快照日收盤後起算）：

| 體制 | 條件 |
| :--- | :--- |
| `EVENT_RISK` | 該標的財報或重大總經事件落在收盤後 $0 < \Delta \le 48$ 小時 |
| `SHORT_GAMMA` | 個股淨 GEX $\le 0$（原因 `個股淨GEX<=0`），或 PutWall 處淨 GEX $< 0$（原因 `PutWall處淨GEX<0`）；兩種原因分開列出，因 micro-report 曾發現 PutWall 淨 GEX $< 0$ 的牆守住率反而較高 |
| `LONG_GAMMA` | 其餘 |
| `UNKNOWN` | 無 GEX 資料，不納入各分組，只計數 |

重大總經關鍵字：`FOMC`、`Interest Rate`、`利率決策`、`CPI`、`Inflation Rate`、`Non Farm`／`Nonfarm`／`Non-Farm`、`非農`（不分大小寫子字串），排除含 `Minutes`、`Revision` 者。這與該規格提案的 `Non-Farm`／`NFP` 寫法不同：實際日曆以 `Non Farm Payrolls` 與 `非農就業人數` 命名，照規格寫法會漏掉。

**錨點與模擬**：錨點為 `_resolve_canonical_anchor_base(support_strike, put_wall, call_wall, 0, 0, spot)`（edge 歷史沒有 Gamma Flip／HVN）。無結構錨點（退回現價）、錨點不低於現價、`atr_1d <= 0` 的快照排除並分別計數。$ATR_{15m} = ATR_{1D}/\sqrt{26}$。對 $\kappa \in \{0, 0.4, 0.5, 1, 1.75, 3\}$ 與觀察期 5、10 個交易日，逐日走快照日**之後**的日線：開盤價 $\le$ stop 以開盤價成交（跳空）；否則最低價 $\le$ stop 以 stop 成交；都沒觸發則以最後收盤出場。持有報酬為最後收盤 ÷ 現價 − 1；`超額` = 出場報酬 − 持有報酬。未走完整段觀察期的快照不標註（無前視、無部分路徑）。

**指標**（每觀察期 × 分組 × κ；統計鍵沿用 `_rate_stats`／`_mean_stats`，依日期叢集 bootstrap）：`觸發率`、`停損相對持有超額`、`掃損率`（觸發事件中超額 $< 0$ 的比例）、`CVaR10_出場`／`CVaR10_持有`（最差 10% 的平均報酬）、`停損距離%`。每個體制分組另有 `規格κ對現行κ` 成對比較（同一事件規格 κ 出場報酬減 0.5 出場報酬的平均與 CI）。

**判讀規則**：可標註日期 $< 20$ 或件數 $< 30$ 輸出「樣本不足，不判讀，維持現行 0.5×ATR15m」；CI 下界 $> 0$ 為「規格κ優於現行（仍不得直接改閘門，需前向驗證）」；CI 上界 $< 0$ 為「規格κ劣於現行」；其餘「無顯著差異，維持現行」。`全部` 分組與 `UNKNOWN` 不做成對比較。

**限制**：
- **沒有 SPY Gamma Flip 歷史**（edge 不追蹤 SPY，`regime_evaluation_log.macro_regime` 全為 NULL），規格中「SPY 低於 Flip 即 Short Gamma」的總經腿無法檢驗，報告備註明確揭露。
- 錨點不含 Flip／HVN；以日線近似盤中 1m／15m 觸發；ATR15m 為折算值；未計滑價。
- 連續交易日的觀察期互相重疊，日期叢集 CI 只能部分修正自相關。

**執行**：`python -m calibration regime-stop-report --snapshot-db /app/.calibration_cache/snapshot.db`（容器內執行參數見 `AGENTS.md` 的 Testing 段落；可加 `--edge-db`、`--universe`）。缺 `--snapshot-db` 時輸出中文訊息並以代碼 2 結束。

**首跑（2026-11-11，edge 72 檔、2026-09-17～11-10；5 日觀察期 1230 件、10 日 1067 件）**：各分組皆為 κ 越小（停損越緊）越佳，排序不隨體制改變。Long Gamma 的規格 κ 1.75 對現行 0.5 成對差 −0.28%（CI [−0.66, 0.06]），方向與假說相反且不顯著；Short Gamma 的 0.4 對 0.5 為 +0.04%（CI [0.03, 0.07]），顯著但經濟意義可忽略；事件組交易日數 15／11，不判讀。結論：依體制調整 κ 沒有實益，**維持現行 0.5×ATR₁₅ₘ**，不實作體制停損管線。此期間含大跌（持有 CVaR10 約 −24%），停損整體優於續抱屬樣本期特有，且未計停損後回補，不得據此收緊停損。SPY 已於 2026-11-11 加入自選，待 edge 累積 SPY GEX 歷史後可補驗總經腿。

### 5.20 MQA 顧問機械化年初至今回測（`advisor-ytd-report`）

**目的**：把外部「總經量化選擇權顧問」(Macro Quant Options Advisor, MQA) 的建議機械化成可重播的日線規則，與專案自己的策略（專案定案規則：100% 股票、一次到位、偏離 ≥ 5 個百分點才再平衡，即 `StaticAllocationParams(equity_share=1.0, tech_share=1.0, rebalance="THRESHOLD")`）放在同一個科技標的池、同一段期間（2026-01-02 → 最後一個收盤）比較，回答「照顧問做是否比專案策略更好」。本命令只產出報告，**不修改任何正式參數**，不寫任何資料庫。

**資料來源**：`DEFAULT_UNIVERSE` ＋ `SPY`、`VOO`、`QQQ`、`BOXX`、`BIL`、`^VIX` 的日線（`daily_panel.fetch_daily(fetch_from="2024-01-01")`；VOO 以 SPY 串接、BOXX 以 BIL 再以固定利率串接，與其他日線回測一致）；各標的財報日（yfinance `get_earnings_dates(limit=12)`，逐檔間隔 1.5–3 秒、任何例外只略過該檔，快取為 `{cache_dir}/earnings/{SYM}.json`；`--offline` 只用快取，無財報日的標的不套用財報封鎖並列於報告的 `財報日缺漏`）；`--snapshot-db`（唯讀）的 帳戶 NAV（以起點 100,000 正規化，只列百分比，不輸出任何絕對金額或持倉）與 `historical_iv`（真實 IV，僅用來驗證 IV 代理）。FOMC 2026 決議日為模組常數：1/28、3/18、4/29、6/17、7/29、9/16、10/28、12/9。

**機械化規則**（全部為凍結的 `AdvisorParams` 欄位；第 D 日收盤的訊號只用 ≤ D 的資料，D+1 開盤執行；選擇權的停利、轉倉、到期與財報出場在當日收盤；逐日收盤計價；閒置現金含 CSP 擔保依 BOXX 指數計息；不放空、不買反向 ETF，`shorts` 計數須為 0）：

| 項目 | 規則 |
| :--- | :--- |
| 預算 | 起始日 point-in-time 成員（前一日有收盤、起始日有開盤），單檔預算 $B = NAV_{前收} / N$ |
| 指標 | RSI14（Wilder）、EMA20、SMA50、RV20（日對數報酬 20 日標準差 × $\sqrt{252}$）；IV 代理 $= \max(RV_{20} + \max(VIX/100 - RV_{20,SPY}, 0), 0.05)$，SPY 選擇權用 $VIX/100$；IVP 為今日 IV 在過去 252 日（含今日）的百分位，不足 126 筆為 NaN（視為低於任何門檻） |
| 左側第一批 | 無部位且 RSI14 < 30：IVP ≥ 50 且允許選擇權時賣 CSP（名目 $0.15B$），否則買現貨 $0.15B$；記錄 `tier1_ref`＝D 日收盤 |
| 左側第二批 | 第一批已做、未暫停、收盤 ≤ `tier1_ref` × 0.95：同上選擇，名目 $0.25B$ |
| 左側上限 | 單檔（左側現貨成本＋CSP 擔保）≤ $0.5B$；全帳戶 ≤ $0.4\,NAV$；超過即跳過並計 `skipped_left_cap` |
| 時間停損 | 第一批後 15 個交易日收盤仍 < `tier1_ref` → 暫停左側加碼，直到該標的重置 |
| 硬性停損 | 左側現貨未實現虧損 ≥ 1% NAV → 次日開盤賣出並重置 |
| 右側進場 | 收盤同時站上 EMA20 與 SMA50：現貨低於目標（$B$ − 該檔 CSP 擔保）的 90% 時補到目標，並標記 `confirmed`（左側持股併入） |
| 右側出場 | 僅 `confirmed` 標的，連續 2 日收盤同時跌破 EMA20 與 SMA50 → 次日開盤全賣並買回 CC、重置 |
| 選擇權 | 單腳、Black-Scholes（利率 4%、無股息）、35 日曆日到期、賣出價＝模型價 × 0.97、買回價＝模型價 × 1.03、允許小數口數；CSP 於 Put Delta −0.15 反解連續履約價並鎖定 $K \times qty$ 擔保；CC 於 Delta 0.25，僅對 `confirmed` 標的未被覆蓋的股數（且 `cc_on_right`）與被指派股數 |
| 停利／轉倉 | 模型價值 ≤ 權利金的 50% 即買回；DTE ≤ 21 且被測試（CSP 現價 < 履約價；CC 現價 > 履約價）時買回並對同口數轉倉到 35 日、同 Delta（現金不足則跳過，每張選擇權只計一次 `roll_skipped`） |
| 到期 | CSP 價內＝被指派（以履約價買股並立即補一張 CC）；CC 價內＝以履約價被買走；價外則歸零 |
| FOMC 封鎖 | 決議日開盤不新增現貨買進與空方選擇權（出場不受限），計 `fomc_blocked` |
| 財報封鎖 | 財報日 E 前 2 個交易日**收盤**買回該標的所有選擇權並（`earnings_exit_spot=True` 時）賣出現貨、重置；自出場日前一個收盤（避免當日開盤進場又於收盤賣出的無謂來回）至 E 收盤不得產生新的進場訊號（出場與停損訊號不受限），E 後第 1 個交易日收盤起才可有訊號，故最早於 E 後第 2 個交易日開盤再進場 |
| 保護性 Put | 股票市值 ≥ 50% NAV、SPY 收盤 < SPY SMA50 且無避險時，買 SPY Put（35 日、Delta −0.25、權利金預算 0.4% NAV），持有至到期以內含價值結算，同時間最多一組 |
| 起始狀態 | `CASH`（預設，起始日全現金）或 `INVESTED`（第一個開盤等權買滿 100% NAV，全部 `confirmed`） |

**報告列**（初始資金 10 萬、Sortino MAR 4.5%，每列含 YTD 報酬、Sortino、MDD、VaR95、CVaR95、平均股票曝險、對專案 D 的超額報酬）：`MQA 基準`、`MQA 期初滿倉`、`MQA 財報只平期權`（`earnings_exit_spot=False`）、`MQA 無期權`（選擇權與避險全關）、`MQA 右側不賣 CC`、`專案 D（100% 科技池）`、`專案 80%`（`equity_share=0.8`，80% 股票對照）、對照組 `VOO B&H`／`QQQ B&H`／`BOXX`／`科技池等權`。另有各 MQA 變體的事件計數、選擇權損益拆解（權利金收入、買回、到期結算、避險、期末未平倉市值）與現貨成本累計、IV 代理驗證（與 `historical_iv` 重疊的筆數、proxy/real 中位數、MAE 波動點、Pearson 相關）、與帳戶實際 NAV 同窗（起訖為帳戶 NAV 資料的首末日）的報酬與 MDD、`財報日缺漏`清單。

**限制（報告的「機械化解讀與限制」段落逐項揭露）**：
- GEX／Put Wall／PCR／Max Pain 沒有歷史資料，未建模。
- CPI／NFP／PCE 公布前後 4–8 小時鎖定在日線開盤執行下永遠不會觸發，只建模 FOMC 與財報。
- 基本面失效判斷屬於投資人自己的工作，機械化版本沒有基本面濾網。
- 允許小數口數：以模擬初始資金 10 萬計，每檔預算僅數千美元，實際上無法對每檔各持有一口 CSP，選擇權損益偏樂觀。
- 以代理 IV 的 Black-Scholes 定價，無股息、無真實價差與偏斜。
- 無出入金：全程以時間加權報酬計算；實際帳戶若有出入金，與本表不可直接比較。
- 單一年度樣本；選股池有存活者偏差與事後偏誤。
- 現貨市價成交一律計單邊 0.15%（`AdvisorParams.spot_cost_rate`；MQA、專案策略、科技池等權皆同，VOO／QQQ／BOXX 買進持有不計），指派與被買走以履約價成交不計；選擇權另計 3% 價差。
- 深價內 CC 的轉倉需要買回現金，滿倉帳戶通常無力負擔而被跳過（計入 `roll_skipped`），這是規格「不得為負現金」的後果。

**執行**：`python -m calibration advisor-ytd-report --snapshot-db /app/.calibration_cache/snapshot.db`（容器內執行參數見 `AGENTS.md` 的 Testing 段落；可加 `--ytd-start`（預設 `2026-01-02`）、`--ytd-end`（預設＝面板最後一個交易日）、`--offline`、`--universe`；既有的 `--start`／`--end` 屬於 Alpaca 指令，本命令不使用）。非 `--offline` 時會先補抓日線與財報日。`--offline` 且日線快取缺少選股池、SPY、QQQ 或 ^VIX 時輸出中文訊息並以代碼 2 結束。輸出 `{out_dir}/calibration/advisor-ytd-report_{stamp}/results.json` 與 `report.md`。

### 5.21 GEX 牆突破推播事後走勢評估（`wall-break-report`）

**目的**：事後檢視 GEX 牆突破／跌破推播（[`../microstructure/07_wall_break_verification.md`](../microstructure/07_wall_break_verification.md)）發出後，價格是否朝推播方向走得比大盤多。本命令唯讀、只產出報告：不寫任何資料庫、不改參數、不改通知。

**資料**：`--snapshot-db` 的 `wall_break_events` 與 `notification_dispatch_log`（取歷史 `channel = 'alpha_wall_break'` 對帳紀錄；`alpha_wall_break` 已於遷移 `v106` 退役、T+1 突破卡收斂至推播引擎 `push_engine_p1_entry`／`push_engine_p2_watch`；派送表不存在時略過對帳，事件表不存在則直接失敗）；各事件標的與 `VOO` 的調整後日線收盤（沿用 `macro_forward_report.load_prices`）。單一標的抓取失敗或無資料記為「價格不可得」；`VOO` 不可得則整份報告不產出。交易日曆＝美東今日**之前**的 `VOO` 日期，今日（含）以後的 K 棒不採用。

**分組與參考日**：只評估 `CLOSE_BEYOND`（`WICK_REJECT` 只計入涵蓋率）；同一 (標的, 日期, 方向) 重複會記為涵蓋率錯誤。各分組再依方向拆成 `BREAKOUT`／`BREAKDOWN`。

| 階段 | 參考日 $d_0$ | 分組（★＝推播組） |
| :--- | :--- | :--- |
| 盤中 | `trade_date` | `CANDIDATE`★／`FAKE`／`UNDETERMINED` |
| T+1 | `t1_trade_date` | `CONFIRMED`★／`FAKE`／`UNDETERMINED` |

`t1_verdict` 為 NULL（未結算）與 `EXPIRED`（逾期）的列**只從 T+1 階段**排除並計數（其盤中觀測照常採用）；有判定但缺 `t1_trade_date` 記為「資料不一致」；未知的判定字串歸「其他」，不重新對應。

**視窗與帶方向超額報酬**：$h \in \{1, 5, 10\}$ 個交易日，主要視窗 $h = 5$。令 $s = +1$（`BREAKOUT`）或 $-1$（`BREAKDOWN`）：
$$
r = \frac{S_{d_0+h}}{S_{d_0}} - 1,\quad v = \frac{VOO_{d_0+h}}{VOO_{d_0}} - 1,\quad \text{signed\_ret} = s \cdot r,\quad \text{signed\_excess} = s \cdot (r - v)
$$
排除原因逐組逐視窗計數：「價格不可得」（整檔無資料）、「價格缺漏」（$d_0$ 未晚於日曆最後一日卻不是日曆日，或該標的缺 $d_0$／$d_0+h$ 收盤；絕不移到鄰近日期）、「視窗未滿」（$d_0+h$ 超出日曆，含 $d_0$ 晚於日曆最後一日，例如當日事件或 `VOO` 資料落後）。缺值永遠不當作 0。

**統計**：每組列出 n、交易日數、平均帶方向報酬與超額、以 $d_0$ 叢集的 bootstrap 95% CI（交易日數 < 2 時不給 CI）、勝率（超額 > 0）與 Wilson 區間。推播組另列對同階段同方向 `FAKE` 組的差（僅描述）。「全部推播」列合併盤中 `CANDIDATE` 與 T+1 `CONFIRMED`（兩方向），**每個事件只計一筆**：取最早的推播階段（盤中已是 `CANDIDATE` 者一律用盤中觀測，即使其視窗被排除也不退回 T+1），各視窗的 n、交易日數與排除筆數同此規則。

**判讀**（只對推播組與「全部推播」、主要視窗的帶方向超額）：

| 條件（依序） | 判讀 |
| :--- | :--- |
| n < `MIN_EVENTS`（30）或交易日數 < `MIN_DATES`（20） | 樣本不足（僅描述，不判讀），並列出尚缺事件數與交易日數 |
| CI 不可得 | 無法判定 |
| CI 下界 > 0 | 支持保留 |
| CI 上界 ≤ 0 | 不支持保留（人工審核） |
| 其他 | 無法判定 |

**非重疊敏感度**：同 (標的, 方向) 依 $d_0$ 排序（「全部推播」列跨階段一起挑選），只保留日曆序距上一筆保留事件 ≥ 5 者，列出 n 與平均超額（不下判讀）；與主結果正負相反時標註「重疊敏感：方向相反」。

**推播對帳**：`scenario` 含 `BREAKDOWN` 為跌破，否則為突破。`WALL_BREAK_CLOSE_BEYOND` 以 (標的, `trade_date`, 方向) 對盤中 `CANDIDATE`；`WALL_BREAK_T1*` 以 (標的, `t1_trade_date`, 方向) 對 T+1 `CONFIRMED`。`trade_date` 早於最早事件日的派送（事件列已逾 180 天保留期）不列入對帳，另計為「超出事件保留期」。多使用者的重複派送只算一次，推播價取該事件最早一筆。報告列出各 action 對得上／對不上的筆數，以及判定應推播卻沒有派送紀錄的事件。另以描述性欄位列出「推播價→當日收盤」帶方向報酬（盤中用事件 K 棒收盤、T+1 用派送價；不給 CI）；$S_{d_0}$／參考價超出 $[2/3, 1.5]$ 記為「價格口徑不符（疑似分割）」。

**限制**：使用調整後日線；基準價是 $d_0$ 收盤（推播當下到收盤的變動只作描述）；對 `VOO` 的超額沒有扣除產業 beta；樣本涵蓋一段大盤下跌與反彈；事件只保留 180 天；牆突破門檻皆為 `PRE_CALIBRATION`；本報告不改變任何行為，調整必須人工審核後另開 PR。

**執行**：`python -m calibration wall-break-report --snapshot-db /app/.calibration_cache/snapshot.db`（容器內執行參數見 `AGENTS.md` 的 Testing 段落；可加 `--seed`，預設 7、bootstrap 2000 次）。未帶 `--snapshot-db` 或帶 `--offline`（本命令需抓日線，不支援）時以代碼 2 結束。輸出 `{out_dir}/calibration/wall-break-report_{stamp}/results.json` 與 `report.md`。

## 6. 核心程式碼檔案路徑關聯

- **離線事件研究** (`nexus_core/calibration/`)
  - `nexus_core/calibration/__main__.py`：CLI（`fetch | run | forward-report | all | micro-snapshot | micro-report | regime-stop-report | advisor-ytd-report | skew-proxy | notif-report | macro-forward-report | wall-break-report | fetch-alpaca-1h | alpaca-seam`）
  - `nexus_core/calibration/alpaca_history.py`：Alpaca SIP 歷史 1h 線（常規時段聚合、成交量分割調整、區間取代、同根 K 棒資料品質判定）（§5.16）
  - `nexus_core/calibration/notif_report.py`：通知成效「照做 vs 持有」報告（§5.14）
  - `nexus_core/calibration/macro_forward_report.py`：總經訊號乾跑前向報告（§5.15）
  - `nexus_core/calibration/wall_break_report.py`：GEX 牆突破推播事後走勢評估（§5.21）
  - `nexus_core/calibration/microstructure.py`：GEX 牆體深度與週 EM 統計、守住率標註（§5.13）
  - `nexus_core/calibration/regime_stop_report.py`：體制停損 κ 離線比較（§5.19）
  - `nexus_core/calibration/advisor_backtest.py`：MQA 機械化日線回測引擎（BS 定價、指標、事件封鎖、左右側規則）（§5.20）
  - `nexus_core/calibration/advisor_ytd_report.py`：MQA 年初至今報告（財報日抓取與快取、snapshot 唯讀整合、Markdown）（§5.20）
  - `nexus_core/calibration/edge_history.py`：讀取 edge 的 GEX／EM 歷史並轉成每日快照（§5.13）
  - `nexus_core/calibration/skew_proxy.py`：^SKEW 代理的 Skew 分位門檻研究（§5.13）
  - `nexus_core/calibration/pipeline.py`：`fetch_all()`、`process_symbol()`、`run_event_study()`
  - `nexus_core/calibration/features.py`、`nexus_core/calibration/events.py`：特徵與事件偵測（`scanner_signal()` 複製版）
  - `nexus_core/calibration/labeling.py`、`nexus_core/calibration/stats.py`：方向化標註與統計
  - `nexus_core/calibration/parameter_registry.py`：可校準參數登錄表
  - `nexus_core/calibration/calibrators/vix_short.py`、`kelly_priors.py`、`rsi_threshold.py`、`room_atr.py`
  - `nexus_core/calibration/forward_log.py`：前向蒐集報告（含擠壓影子否決分組，§5.18）
  - `nexus_core/calibration/report.py`：報告輸出與路徑限制
- **共用標註**：`nexus_core/market_analysis/outcome_labeling.py`
- **前向蒐集 (core)**
  - `nexus_core/market_analysis/evaluation_recorder.py`：熱路徑記錄器。`_LONG_ENTRY_REGIMES` 是「會放行多頭新開倉」的 Regime 白名單——新增這類 Regime 時必須同步加入，否則它會被記成 `direction=None` / `decision=0`，該路徑的校準資料靜默歸零。`record_exit_signal()`／`HOLD_EXIT_TIERS` 為出場分層記錄（§5.12）
  - `nexus_core/market_analysis/squeeze_entry/shadow_vetoes.py`：擠壓進場影子否決旗標計算（純函式，僅紀錄，§5.18）
  - `nexus_core/market_analysis/dynamic_rollover/anti_washout.py`：`_record_exit_tier()` 出場分層記錄點（顧問模式轉換之前）
  - `nexus_core/database/migrations/v075_add_regime_evaluation_log.py`：資料表定義
  - `nexus_core/database/regime_evaluation_log.py`：存取層
  - `nexus_core/services/regime_outcome_labeler.py`：事後走勢標註；`run_dispatch_outcome_labeling()` 為通知送達紀錄的反事實標註（§5.14）
  - `nexus_core/services/notification_dispatch_recorder.py`：通知送達記錄器（`DispatchRecord`、`rollover_dispatch_record()`、`flush_dispatch_records()`）
  - `nexus_core/market_analysis/notification_outcome.py`：「照做 vs 持有」反事實路徑（純函式，labeler 與報告共用）
  - `nexus_core/database/migrations/v083_add_notification_dispatch_log.py`、`nexus_core/database/notification_dispatch_log.py`：通知送達紀錄資料表與存取層
  - `nexus_core/market_analysis/macro_signals.py`：總經候選指標、可用日規則與三態判定（純函式，§5.15）
  - `nexus_core/services/macro_signal_service.py`：FRED／市場資料抓取與每日乾跑記錄（§5.15）
  - `nexus_core/database/migrations/v084_add_macro_signal_log.py`、`nexus_core/database/macro_signal_log.py`：總經觀測、指標與三態紀錄的資料表與存取層
  - `nexus_core/cogs/trading/scheduler.py`：`regime_outcome_labeler`（03:30 ET）
  - `nexus_core/cogs/trading/portfolio_monitor.py`、`nexus_core/cogs/unified_terminal/symbol_view.py`：評估來源標記與 flush
- **前向蒐集 (edge)**：`nexus_edge_scraper/database.py`（`gex_snapshot_history`、`em_snapshot_history`）、`nexus_edge_scraper/scheduler.py`（盤中 GEX 輪詢、收盤後 `record_em_snapshot_once()`）、`nexus_edge_scraper/local_api/cache_and_sync.py`（歷史端點）
- **測試**：`nexus_core/tests/unit/test_outcome_labeling.py`、`test_regime_evaluation_forward_collection.py`、`test_calibration_events.py`、`test_calibration_stats.py`、`test_calibration_registry.py`、`test_calibration_report_and_offline.py`.py`、`test_exit_tier_forward_collection.py`、`test_calibration_microstructure.py`、`test_calibration_edge_history.py`、`test_notification_dispatch_outcome.py`、`test_macro_signals.py`、`test_macro_signal_service.py`、`test_macro_forward_report.py`、`test_wall_break_report.py`、`nexus_edge_scraper/tests/test_em_snapshot.py`、`nexus_core/tests/unit/.py`
