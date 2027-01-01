# 多時間框架擠壓進場與加碼技術規格書 (Multi-Timeframe Squeeze Entry)

> 狀態：2026-10 上線，**`/x` 面板即時顯示判定**；原 30 分鐘背景進場顧問推播（`advisory_entry_signal`）及其總閘門已於遷移 `v106` 退役，自選標的盤中推播統一由推播引擎 v2.2（[`11_push_engine_v22.md`](11_push_engine_v22.md)）承擔。本規則仍供 `/x` 的「🔐 進場檢核」頁籤與持倉 `PYRAMID_ADD` 條件二～四使用；`SQUEEZE_ENTRY_DRY_RUN = true` 與 [`../architecture/05_calibration_harness_and_forward_collection.md`](../architecture/05_calibration_harness_and_forward_collection.md) §5.8 G 保留為歷史校準脈絡（日線事件研究 §3.2 顯示各等級**沒有統計顯著的擇時優勢**）。

## 1. 核心哲學與適用市場環境

### 1.1 為什麼取代右側六重鐵律

系統的主策略是 Buy & Hold，定位是「自選標的的建倉／加碼時機顧問」。右側六重鐵律（[`02_right_side_momentum_ironclad.md`](02_right_side_momentum_ironclad.md)）不適用這個定位：

1. **設計目的已消失**：它原本是衛星輪動（情境二 `OPPORTUNITY_COST`）與 `CORE_DEPLOYMENT` 的放行閘門，兩者已於 v1.15.0 刪除。
2. **時間尺度不合**：以 15 分鐘放量陽線判定事件式突破，停損綁在 GEX Put Wall 且上限 8%，屬於短線衛星的風控，不是 B&H 的建倉邏輯。
3. **依賴期權流動性**：正 GEX 底牆需 ≥ 500k、UOA 名目需 ≥ \$200k。期權流動性差的小型股高機率 fail-closed，結果是永遠收不到建議。
4. **與區間中段的突破買點互斥**：若壓力位低於 60 日高點（晴空擴展不啟動），Call Wall 空間門檻會把「正在衝擊壓力區」的標的判成 Regime IV 封頂。

使用者的實際進場依據是多時間框架 PowerSqueeze、Daily Squeeze + Green Dots、3 日 Turbo 與橫向壓力區突破，搭配 1／1.5／2.5% 的部位。本規格把這套判斷系統化。

### 1.2 加碼為什麼也要換

`PYRAMID_ADD`（[`04_dynamic_rollover_state_machine.md`](04_dynamic_rollover_state_machine.md) §2.11）的條件二要求 `ratchet_stop >= avg_cost`。所有多頭現貨持倉都是顧問模式（`advisory_only = True`），而顧問模式會丟棄帶有 `dynamic_state_patch` 的 HOLD 指令（`advisory_mode.py` 規則一），所以棘輪停損**永遠不會寫入**——條件二恆不成立，加碼對 B&H 持倉從未觸發。條件二改為以擠壓參考停損即時計算，「停損 ≥ 成本」的不變式語意不變。

### 1.3 適用範圍

- `/x` 的「進場檢核」頁籤（`symbol_view.py::btn_entry_rules` 呼叫 `entry_advisor.py::_evaluate_squeeze_long`，僅按需顯示、永不推播 DM；原 30 分鐘背景推播頻道 `advisory_entry_signal` 已於遷移 `v106` 退役）：交易策略為 `RIGHT_SIDE`，或 `DYNAMIC` 且 Regime 不是 I（左側）／V（做空）時。
- `PYRAMID_ADD` 條件二～四。
- 左側（[`03_left_side_mean_reversion_ironclad.md`](03_left_side_mean_reversion_ironclad.md)）與做空（[`07_short_side_breakdown_ironclad.md`](07_short_side_breakdown_ironclad.md)）鐵律不受影響。

## 2. 數學模型與量化推導

### 2.1 時間框架矩陣

六個時間框架：W、3D、D、65m、15m、5m。只需三次抓取：

| 時間框架 | 來源 | 重採樣規則 | 「已收盤」判定 |
| :--- | :--- | :--- | :--- |
| W | 2 年日線 | 週五為界 | 該週最後一日 < 今日 |
| 3D | 2 年日線 | 比照 TradingView Bar alignment：只計交易日，從每年第一個交易日起算、每年重新計數，當年第 $n$ 個交易日歸入第 $\lfloor n/3 \rfloor$ 組（年底最後一組可能不足 3 日） | 不含今日，且滿 3 日或該年度已結束 |
| D | 2 年日線 | — | 日期 < 今日（今日一律視為未確認） |
| 65m | 1 個月 5m | 每日 09:30 起每 65 分鐘一根（一日恰 6 根），只取常規時段 | 起始 + 65 分 + 60 秒 ≤ 現在 |
| 15m | 5 日 15m | — | 起始 + 15 分 + 60 秒 ≤ 現在 |
| 5m | 1 個月 5m | — | 起始 + 5 分 + 60 秒 ≤ 現在 |

**判定只用已收盤 K 棒**；盤中那一根另算一份「未確認預覽」只供顯示。日內 K 棒（5m／15m／65m）收盤後還要再過 60 秒 Yahoo 定案寬限（`_BAR_SETTLE_GRACE_SECONDS`）才算已確認，因為深度掃描的 :10／:40 剛好落在 5m 邊界（與 11:40 的 65m 邊界），剛收盤的那一根可能尚未定案；寬限內的 K 棒只進預覽。3D 以年度為錨，分組邊界每天不變——若以資料視窗起點分組，每多一天整串 3D K 棒都會位移。W（週一至週五、週五收）與 65m（每日自開盤起算）也與 TradingView 的切法一致。

**空資料重試**（`fetch_psq_matrix()`）：任一來源回空且 Yahoo 未處於限流冷卻（`is_yahoo_rate_limited()`）時，等待 `_EMPTY_FRAME_RETRY_DELAY_SECONDS`（1.5 秒）後只重抓空的來源一次（參數不變）；冷卻中不重試。重試後仍為空時記 warning（標的、來源），並把該缺漏組合節流 `_EMPTY_FRAME_THROTTLE_SECONDS`（1800 秒，即 30 分鐘）：期間不重抓、不重複 warning，缺漏組合改變時移除舊紀錄。冷卻中缺資料時，warning 每個標的每 30 分鐘最多一次（其餘記 DEBUG）；這類缺漏不寫入節流紀錄（冷卻結束後的第一輪照常重試），也不清除既有紀錄。W／3D／D 一律出自同一份日線（重試亦然），維持「有 D 無 W ⇒ 週線根數不足」的不變式。

### 2.2 PowerSqueeze 指標（`psq_engine.py`）

布林通道與三條 Keltner 通道（長度 $L = 20$）：

$$
\text{BB}_{\pm} = \text{SMA}_{20} \pm 2.0\,\sigma_{20}, \qquad \text{KC}^{(k)}_{\pm} = \text{EMA}_{20}(\text{Close}) \pm k \cdot \text{EMA}_{20}(\text{TR}),\quad k \in \{1.0, 1.5, 2.0\}
$$

擠壓等級取 BB 完全落在哪一條 KC 內：$k=1.0$ 為高強度、$1.5$ 為中強度、$2.0$ 為一般，皆不成立為「解除」。擠壓中 $\text{SQ}_t = [\text{BB} \subset \text{KC}^{(2.0)}]$。

動能為線性回歸終點值：

$$
M_t = \text{LinReg}_{20}\Big(\text{Close} - \tfrac{1}{2}\big(\tfrac{\max_{20}\text{High} + \min_{20}\text{Low}}{2} + \text{SMA}_{20}\big)\Big)
$$

動能色：$M_t > 0$ 且 $\Delta M_t > 0$ 為淺藍，$M_t > 0$ 且 $\Delta M_t \le 0$ 為深藍，$M_t < 0$ 且 $\Delta M_t < 0$ 為紅，$M_t < 0$ 且 $\Delta M_t \ge 0$ 為金。

- **Green Dot**（使用者定義：擠壓解除點）：近 $N$ 根內出現 $\text{SQ}_{j-1} \wedge \neg \text{SQ}_j$，且當前 $\neg\text{SQ}_t \wedge M_t > 0$。$N$ 見 §4。
- **Turbo**（Claude 建議、經使用者同意的定義）：動能色由非淺藍翻回淺藍。「3 日 Turbo」即 3D 時間框架的 Turbo。盤中 T1 觸發另有回看窗：當前仍為淺藍，且「非淺藍 → 淺藍」的翻轉發生在近 $K$ 根內（$K$ 見 §4 `TURBO_LOOKBACK`；15m 為 2 根、5m 為 6 根，其餘時間框架 $K=1$ 即只認當根翻轉）。原因是深度掃描每 30 分鐘（:10/:40 ET）才評估一次，窗口須涵蓋 ≥ 30 分鐘，否則兩次評估之間的觸發會被漏掉。

### 2.3 自動壓力區（`squeeze_entry/resistance.py`）

近 60 個已收盤交易日中，High 為左右各 2 根內最高者為擺盪高點；依價位排序後，與群組錨點相距 $\le 0.5 \times \text{ATR}_{1D}$ 者併為同一區 $[Z_{\text{bottom}}, Z_{\text{top}}]$。

- **衝擊中**：最近的上方壓力區（$Z_{\text{top}} \ge \text{Spot}$）滿足 $\text{Spot} \ge Z_{\text{bottom}} - 0.5 \times \text{ATR}_{1D}$。**只標註、不擋**（§2.4）。
- **突破**：以突破前 3 根以前的 K 棒推得的壓力區，滿足 $\text{Close}_{t-3} \le Z_{\text{top}} < \text{Close}_t$ 且 $\text{Spot} > Z_{\text{top}}$；或日線未確認時，最後一根已收盤 65m 收盤站上前一日收盤上方的 $Z_{\text{top}}$。

### 2.4 等級與建議部位（`squeeze_entry/rules.py`）

前提（不成立即無訊號）：$M^{D} > 0$ 且 W 動能色不是紅。上市未滿 40 週（沒有週線）時略過 W 條件，並在理由中揭露。設 $n_{\text{sq}}$ 為擠壓中的時間框架數。

| 等級 | 條件 | 建議部位（占總資產） |
| :--- | :--- | :--- |
| T3 | D Green Dot；或 3D Turbo 且 $n_{\text{sq}} \ge 3$ | 2.5% |
| T2 | $n_{\text{sq}} \ge 3$、D 擠壓中且 D 動能淺藍 | 1.5% |
| T1 | W／3D／D 任一擠壓中，且 15m/5m 出現 Green Dot 或 Turbo（或壓力區突破） | 1% |
| 觀察 | $n_{\text{sq}} \ge 2$，尚無觸發（不推播） | — |

依序判 T3 → T2 → T1。衝擊中且未突破時**只標註、不擋**：照常給等級、部位並推播，理由附上「⚠️ 正在衝擊壓力區 X，尚未突破」，是否等突破由使用者看圖決定（使用者 2026-10-04 決定；依據見 §3.2：被標註組的報酬不比未標註組差，且自動偵測的價位不一定是使用者認定的那條線）。即使剛突破較低的壓力區，又頂到上方下一個壓力區時同樣標註。逃頂警戒 tier ≠ NORMAL 時降一級（T1 降級即為觀察）。

**強結構高 Skew 豁免與第一順位追蹤晉升**：若標的同時處於 `LONG_GAMMA`（個股 $\text{NetGEX} > 0$）、日線 `SQZ` 動能擴張（expanding daily `SQZ`）且出現動態 `CallWall` 向上重錨定（Upward Re-anchoring），即使盤中出現 High Skew（例如 `Skew > 80%` 或 `> 90%`），亦豁免於高 Skew 恐慌減碼與偽突破單邊否決；一旦**大盤轉正**，該類標的應直接晉升為**第一順位**追蹤標的（見 [`../valuation_pricing/03_skew_pcr_divergence_confluence.md`](../valuation_pricing/03_skew_pcr_divergence_confluence.md) §2.4）。

### 2.5 參考停損

$$
\text{Stop} = \min\big(\text{D 最近一段擠壓區間最低價},\ \text{SMA}^{D}_{20}\big) - 0.5 \times \text{ATR}_{1D}
$$

刻意不用 15m/5m 的擠壓區間：日內區間對 B&H 部位過窄，會被日內雜訊洗掉。

**`/x` 的通道路由覆寫**：上式日線結構停損只在**沒有通道路由**時適用，`/x` 標示為 `日線結構參考停損`（提醒它不是通道硬停損）。當標的路由到 Tier 1／通道 4（[`../valuation_pricing/03_skew_pcr_divergence_confluence.md`](../valuation_pricing/03_skew_pcr_divergence_confluence.md) §5.6 第 12 點）時，`/x` 的「現貨擠壓」欄、「🔐 進場檢核」頁籤與 🚦 閘門改用通道停損與通道寬度上限（8.0%／8.5%）：`apply_channel_stop()` 以 `evaluate_squeeze_entry(stop_override=…, use_reference_stop=False)` 重算，日線停損不再顯示也不否決；通道停損無法計算時否決（fail-closed）。等級、觸發、動能條件與部位比例不變；加碼、回測與前向紀錄不傳覆寫值，行為不變。

### 2.6 加碼條件二～四（`dynamic_rollover/pyramid_add.py`）

2. $\text{Stop} \ge \text{AvgCost}$（§2.5；算不出來 fail-closed）。
3. $M^{D} > 0$，且 65m／D／3D／W 任一出現 Green Dot，或壓力區突破。
4. 壓力區只標註、不擋：衝擊尚未突破的壓力區時，加碼理由附上警示。

倉位模型沿用原情境十，但**不再乘 VIX 倍數**：$Q_{\text{add}} = \big\lfloor \text{NAV} \cdot \min(0.5\%, f_{\text{kelly}}) / (\text{Spot} - \text{Stop}) \big\rfloor$。

## 3. 決策邏輯與狀態機 / 流程圖

```mermaid
flowchart TD
    A[自選標的 / 持倉] --> B{交易策略}
    B -- LEFT_SIDE / Regime I --> L[左側六重鐵律]
    B -- SHORT_SIDE / Regime V --> S[做空六重鐵律]
    B -- RIGHT_SIDE / DYNAMIC 其餘 Regime --> M[抓 1d / 15m / 5m，組六欄 PSQ 矩陣<br/>只用已收盤 K 棒]
    M --> D{D 資料齊全?}
    D -- 否 --> X[資料不足：不給建議]
    D -- 是 --> P{D 動能 > 0 且 W 非紅?}
    P -- 否 --> N[無訊號]
    P -- 是 --> G[依序判 T3 → T2 → T1]
    G -- 未達等級 --> W[觀察 / 無訊號]
    G -- 達等級 --> V{否決：財報 / 大盤危機 / VIX 深度倒掛}
    V -- 成立 --> VX[否決]
    V -- 否 --> DG{逃頂 tier ≠ NORMAL?}
    DG -- 是 --> DN[降一級]
    DG -- 否 --> R
    DN --> R{衝擊未突破的壓力區?}
    R -- 是 --> RW[附上壓力區警示：只標註、不擋]
    R -- 否 --> E[建議建倉：等級 + 部位 + 參考停損]
    RW --> E
    E --> DR{僅 /x 按需檢核（背景推播已退役）}
    DR -- "/x 進場檢核頁籤" --> FL[顯示於 /x 並以 source=SYMBOL_VIEW 寫入前向紀錄（不推播）]
    DR -- "歷史背景掃描（v106 前）" --> HIST[regime_evaluation_log WATCHLIST_ADVISOR 歷史列]
```

### 3.1 前向紀錄與退役說明

- 前向樣本存於 `regime_evaluation_log`（`evaluator = ENTRY_SQUEEZE`，`sub_mode` 存狀態、`conditions_mask` 存等級、矩陣與壓力區存 `features_json`）。
- 原背景進場顧問獨立推播（`advisory_entry_signal`）已於遷移 `v106` 退役（`WATCHLIST_ADVISOR` 來源僅留歷史列）；`/x` 進場檢核頁籤（`symbol_view.py::btn_entry_rules` 呼叫 `entry_advisor.py::_evaluate_squeeze_long()`）僅互動顯示且**永不派發 DM**，惟當 `ENABLE_REGIME_EVALUATION_LOG` 開啟時仍會以 `source="SYMBOL_VIEW"` 將前向評估寫入 `regime_evaluation_log`。

### 3.2 日線事件研究結果（2026-10-04）

`scripts/run_squeeze_entry_backtest.py --start 2015-01-01`；快取內 27 檔個股、60,472 個標的日。t+1 開盤進、t+h 收盤出；超額 = 報酬 − 同標的無條件平均；t 值的標準誤以獨立事件數（同標的同組 10 日冷卻）估。

| 分組 | 事件數 | 獨立事件 | 20 日超額 | 20 日 t | 60 日超額 | 60 日 t |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| T1 | 4,188 | 1,295 | +0.26% | +0.60 | −0.15% | −0.17 |
| T2 | 579 | 203 | +1.26% | +1.09 | −2.64% | −1.23 |
| T3 | 2,557 | 872 | +0.69% | +1.16 | +1.46% | +1.15 |
| 任一等級 | 7,324 | 1,650 | +0.49% | +1.21 | +0.22% | +0.26 |
| 　其中衝擊壓力區中 | 4,329 | 1,340 | +0.62% | +1.38 | +0.17% | +0.19 |
| 　其中未在壓力區 | 2,995 | 1,238 | +0.31% | +0.65 | +0.29% | +0.30 |
| 觀察 | 3,251 | 756 | −1.06% | −1.99 | −2.91% | **−2.48** |

**判讀**：

- 三個等級的超額報酬 $|t|$ 都 < 2：**與任意一天進場無法區分**。這與 [`09_static_allocation_rebalance.md`](09_static_allocation_rebalance.md) 的結論一致（日線擇時規則都沒有可驗證的 alpha）。
- 唯一顯著的是負向：多時間框架擠壓中、但動能還沒觸發的「觀察」狀態，之後明顯落後。支持「只看擠壓、沒有觸發就買」是錯的，等級規則要求觸發是對的。
- 原本的「待突破」閘門會擋下過半訊號（衝擊壓力區中 4,329 vs 未在壓力區 2,995 個標的日），而被擋那組的超額報酬並不比較差（20 日 +0.62% vs +0.31%，皆 |t| < 2）：**沒有證據顯示擋下有幫助**，因此改為只標註、不擋（使用者 2026-10-04 決定）。
- 限制：只有日線，T1 只能由壓力區突破觸發、T2 只能由 W／3D／D 湊滿，都比 production 嚴格；盤中路徑只能靠前向紀錄驗證。未套用財報否決與逃頂降級。選股池事後挑選，只看相對基準的差異。

## 4. 關鍵具名常數與物理約束

| 常數 | 值 | 說明 | 位置 |
| :--- | :--- | :--- | :--- |
| `GREEN_DOT_LOOKBACK` | W 2、3D/D/65m/15m 3、5m 6 | Green Dot 解除後仍有效的根數（5m 6 根 = 30 分鐘，涵蓋深度掃描間隔） | `squeeze_entry/timeframes.py` |
| `TURBO_LOOKBACK` | 15m 2、5m 6（其餘預設 1） | Turbo 翻回淺藍後仍有效的根數（≥ 30 分鐘深度掃描間隔） | `squeeze_entry/timeframes.py` |
| `MISSING_FETCH_FAILED` | `抓取失敗` | `/x` 缺列原因：該列的來源 K 線抓取回空（僅呈現） | `squeeze_entry/timeframes.py` |
| `_MIN_CONFIRMED_BARS` | 40 | 缺列原因「K 棒不足 n/40」與「週線不足 40 週」的最少根數（對齊 `analyze_psq` 的最少根數；僅呈現） | `squeeze_entry/timeframes.py` |
| `_EMPTY_FRAME_RETRY_DELAY_SECONDS` | 1.5 | 空資料重抓一次前的等待秒數 | `squeeze_entry/timeframes.py` |
| `TIER_SIZE_PCT` | T1 1.0／T2 1.5／T3 2.5 | 建議部位（占總資產 %） | `squeeze_entry/rules.py` |
| `MAX_STOP_WIDTH_PCT` | 8.0 | 停損寬度上限（%）：超過即淘汰右側訊號並於 `/x` 與推播降為觀察名單 | `squeeze_entry/rules.py` |
| `_MIN_SQUEEZE_MULTI` | 3 | 「多時間框架擠壓」門檻 | `squeeze_entry/rules.py` |
| `_MIN_SQUEEZE_FOR_WATCH` | 2 | 觀察狀態門檻 | `squeeze_entry/rules.py` |
| `_STOP_ATR_BUFFER` | 0.5 | 參考停損的 ATR 緩衝 | `squeeze_entry/rules.py` |
| `_LOOKBACK_SESSIONS` | 60 | 壓力區回看交易日數 | `squeeze_entry/resistance.py` |
| `_PIVOT_WING` | 2 | 擺盪高點左右根數 | `squeeze_entry/resistance.py` |
| `_CLUSTER_ATR_MULT` | 0.5 | 壓力區群聚容差（× ATR₁D） | `squeeze_entry/resistance.py` |
| `APPROACH_ATR_MULT` | 0.5 | 衝擊判定距離（× ATR₁D；只用於標註） | `squeeze_entry/resistance.py` |
| `_BREAKOUT_LOOKBACK` | 3 | 日線突破回看根數 | `squeeze_entry/resistance.py` |
| `SQUEEZE_ENTRY_DRY_RUN` | `true` | 只記錄、不推播 | `config.py` |
| `SHADOW_CEILING_ATR` | 1.5 | 影子旗標 `sv_f_ceil`：CallWall／上方負 GEX 泥淖距現價 ≤ 1.5 ATR₁D；PRE_CALIBRATION／僅紀錄，不參與判定 | `market_analysis/squeeze_entry/shadow_vetoes.py` |
| `SHADOW_SKEW_PCTL` | 80.0 | 影子旗標 `sv_f_skew`：`skew_percentile` ≥ 80；PRE_CALIBRATION／僅紀錄，不參與判定（解讀與後續校準須適用 `LONG_GAMMA`＋日線 `SQZ` 擴張＋動態 `CallWall` 向上重錨定之高 Skew 豁免，大盤轉正時晉升第一順位追蹤） | `market_analysis/squeeze_entry/shadow_vetoes.py` |
| `SHADOW_MP_MAX_DTE` / `SHADOW_MP_DIST_PCT` | 2 / 3.0 | 影子旗標 `sv_f_mp`：Max Pain 到期 ≤ 2 日、淨 GEX 為正且現價高於 Max Pain 逾 3%；PRE_CALIBRATION／僅紀錄，不參與判定 | `market_analysis/squeeze_entry/shadow_vetoes.py` |
| `SHADOW_MIN_RR` | 2.0 | 影子旗標 `sv_f_rr`：牆位盈虧比 < 2；PRE_CALIBRATION／僅紀錄，不參與判定 | `market_analysis/squeeze_entry/shadow_vetoes.py` |
| `SHADOW_MAX_STOP_PCT` | 10.0 | 影子旗標 `sv_f_wide`：停損寬度 > 10%；PRE_CALIBRATION／僅紀錄，不參與判定 | `market_analysis/squeeze_entry/shadow_vetoes.py` |
| `SHADOW_MACRO_EVENT_HOURS` / `SHADOW_MACRO_POST_HOURS` | 48.0 / 2.0 | 影子旗標 `sv_f_mev`：高影響總經事件前 48 小時至公布後 2 小時；PRE_CALIBRATION／僅紀錄，不參與判定 | `market_analysis/squeeze_entry/shadow_vetoes.py` |
| `SHADOW_HY_OAS_BPS` | 400 | 影子旗標 `sv_f_hy_lvl`：HY OAS ≥ 400 bps（對齊 /market 黃色下限）；PRE_CALIBRATION／僅紀錄，不參與判定 | `market_analysis/squeeze_entry/shadow_vetoes.py` |
| `SHADOW_HY_CHG1M_BPS` | 50 | 影子旗標 `sv_f_hy_chg`：HY OAS 1M 變動 ≥ +50 bps；PRE_CALIBRATION／僅紀錄，不參與判定 | `market_analysis/squeeze_entry/shadow_vetoes.py` |
| `SHADOW_CREDIT_STALE_DAYS` | 5 | 信用利差觀測日距今超過 5 日曆天，兩個信用旗標為 null；PRE_CALIBRATION／僅紀錄，不參與判定 | `market_analysis/squeeze_entry/shadow_vetoes.py` |
| `SHADOW_CREDIT_TIMEOUT_SECONDS` | 1.5 | `_compute_shadow` 等待信用利差的秒數上限，逾時信用欄位為 null；非判定門檻，僅紀錄 | `market_analysis/squeeze_entry/shadow_vetoes.py` |
| `RSI_LENGTH` | 14 | 週線／日線 Wilder RSI 計算期數；PRE_CALIBRATION／僅呈現與前向紀錄，不參與判定 | `market_analysis/rsi_reentry.py` |
| `WEEKLY_RSI_OVERSOLD` / `WEEKLY_RSI_NEAR_OVERSOLD` / `WEEKLY_RSI_OVERBOUGHT` | 30.0 / 35.0 / 70.0 | 週線 RSI(14) 超賣／近超賣／過熱顯示門檻；PRE_CALIBRATION／僅呈現與前向紀錄，不參與判定 | `market_analysis/rsi_reentry.py` |
| `DAILY_RSI_OVERSOLD` | 30.0 | 日線 Wilder RSI(14) 超賣門檻；PRE_CALIBRATION／僅呈現與前向紀錄，不參與判定 | `market_analysis/rsi_reentry.py` |
| `DAILY_REENTRY_LOOKBACK_BARS` / `DAILY_REENTRY_SMA_LENGTH` | 5 / 20 | 日線超賣重返前向回看根數與參考均線長度；PRE_CALIBRATION／僅呈現與前向紀錄，不參與判定 | `market_analysis/rsi_reentry.py` |

## 5. 邊界條件、風控熔斷與例外處理

- **fail-closed**：D 缺資料、參考停損算不出來、記憶體超過 85%（`is_memory_safe()`）時一律不給建議／不加碼。
- **否決**（`squeeze_entry/vetoes.py` 與 `rules.py`）：財報緩衝期、大盤 `SHORT_GAMMA_CRITICAL`／`SYSTEMIC_LIQUIDITY_CRISIS`／`UNKNOWN`（沿用左側／做空共用的條件五），以及 VIX 期限結構 $\ge 1.10$ 深度倒掛；於 `evaluate_squeeze_entry()` 另設三項結構與風控硬否決（成立即回傳 `STATUS_VETOED`）：
  1. **個股負 Gamma（`is_short_gamma=True`）**：嚴禁右側追多，僅限第 0 段探針左側評估。
  2. **低於當日 Session VWAP（`spot < session_vwap`）**：淘汰右側追多訊號。
  3. **停損寬度超限（`MAX_STOP_WIDTH_PCT = 8.0%`）**：當 $0 < \text{stop} < \text{spot}$ 且 $(\text{spot} - \text{stop}) / \text{spot} \times 100 > 8.0\%$ 時淘汰訊號，防止深停損標的（例如 `-26.97%`）進入建議建倉。
- **不需要期權資料**：雷達（GEX）缺失時擠壓路徑照常評估，否則期權流動性差的小型股永遠收不到建議；左側與做空仍需要雷達。
- **新上市股**：上市未滿 40 週時週線不足、W 缺席（`/x` 的 W 列顯示「週線不足 40 週（現 n 週，可能為新上市）」；週線不足也可能來自資料缺漏，故不斷言為新上市），略過 W 條件（使用者 2026-10-04 決定）；D 缺資料仍 fail-closed。
- **刻意偏離原計畫的兩處**：
  1. **不套用 VIX 倉位乘數**（建倉與加碼皆然，使用者 2026-10-04 決定）。`get_vix_sizing_multiplier(vix, "DIRECTIONAL_LONG")` 走的是賣方階梯，VIX < 15 時乘數為 0，會讓平靜行情（擠壓最常出現的時候）所有建議變成 0%、加碼股數恆為 0。VIX 階梯只保留作顯示。
  2. **進場顧問不套用 `max_satellite_budget_pct`**：判定以 `(strategy:symbol, 15m bar)` 跨使用者共用快取，與使用者無關；部位上限只在加碼（條件七）套用。
- **錨點**：W、3D、65m 依 TradingView 文件的 Bar alignment 規則切分；Yahoo 與 TradingView 的資料源若有缺漏日，個別 K 棒仍可能不同。
- **翻轉 `SQUEEZE_ENTRY_DRY_RUN`（歷史規則）**：原依 architecture/05 §5.8 G 人工判定；隨背景進場顧問（`advisory_entry_signal`）於遷移 `v106` 退役，本模組不再執行背景自選推播，僅作為 `/x` 進場檢核頁籤與 `PYRAMID_ADD` 的判定依據（自選標的盤中推播改由 [`11_push_engine_v22.md`](11_push_engine_v22.md) 統一負責）。
- **推播冷卻（歷史設計）**：原於 [`05_calibration_harness_and_forward_collection.md`](../architecture/05_calibration_harness_and_forward_collection.md) §5.11 記載「同一標的同一等級 10 個交易日內只推播一次」的頻率收緊方案，因背景進場顧問推播路徑退役而不再套用於主動推播（離線報告 `forward_log.SQUEEZE_DEDUP_TRADING_DAYS` 仍沿用該 10 日去重口徑）。

### 5.x /x 面板顯示（2026-10-07）

`/x` 的 D 列維持日線即時值（含今日成型中 K 棒，盤中成型時 D 列時間標「（盤中成型中）」），日線 Green Dot 回看窗改用 `GREEN_DOT_LOOKBACK["D"]`（3 根，先前誤用 1 根）。（2026-12 奧卡姆版面：原「日線即時」擠壓強度／方向狀態／轉弱三行、Green Dot 獨立行與資料時間行已刪除，資訊併入下方矩陣與欄名；欄名格式為 `🌊 多時間框架動能 (週線 RSI x｜⚠️ 短線轉弱：…)`，由 `_x_momentum.render_momentum_field_name()` 組成。）矩陣含 W／3D／D／65m／15m／5m（`evaluate_symbol()` 的 `PsqMatrix`，只用已收盤 K 棒；成型中等級與已收盤不同時才附註；缺列顯示原因，共四種：`—（抓取失敗）`（來源 K 線抓取回空）、`—（週線不足 40 週（現 n 週，可能為新上市））`（僅 W 列；已收盤週線少於 40 根）、`—（K 棒不足 n/40）`（其他時間框架已收盤 K 棒少於 40 根）、`—（資料不足）`（原因不明，如 NYSE 交易日序號計算失敗導致 3D 缺席）；六列全缺時不列出矩陣），判定顯示在「🛡️ 執行與風控」欄位（2026-12 起已無 Target Lock 欄位）：非 `ENTRY` 一律單行 `現貨擠壓: {⚪ 無訊號|🟡 觀察|⛔ 否決|— 資料不足}（{原因}）`（狀態為無訊號且全局閘門有動能阻擋原因時用該原因，否則用判定 `reason` 去掉前綴）；只有 `ENTRY` 才展開 `現貨擠壓: 🟢 可進場 T{n} → 建議部位 x%`（T1 1%／T2 1.5%／T3 2.5%）及子行參考停損、日內衝突、觸發條件與壓力警示。**全局判定阻擋時**（`🚦 判定` 為 ⏸ 觀察名單，`verdict.blocked`，見 [`../valuation_pricing/03_skew_pcr_divergence_confluence.md`](../valuation_pricing/03_skew_pcr_divergence_confluence.md) §5.6），`ENTRY` 主行改為 `現貨擠壓: ⏸ 進場訊號 T{n} → 部位上限 x%（全局判定：觀察名單）`（T 缺失時只有「⏸ 進場訊號」，`⚠封頂` 標籤原樣保留於部位之後）；子行與推播獨立邏輯不變（但 `evaluate_squeeze_entry()` 本身對負 Gamma、低於 VWAP 與停損 $> 8.0\%$ 已直接回傳 `STATUS_VETOED`）。「🔐 進場檢核」頁籤與推播卡片（`create_squeeze_entry_embed()`）亦會同步檢核停損寬度：當進場價與停損價皆為正且 `stop_loss < entry_price` 時，若停損距離 $> 8.0\%$（`MAX_STOP_WIDTH_PCT`），即使 `status == "ENTRY"` 亦改為 `discord.Color.dark_magenta()` 與 `⏸ 觀察名單（停損超寬淘汰）`、`建議部位` 改為 `部位上限`，並於參考停損註記尾端附加 `⚠ 停損超寬（-x.xx% > 8.0%）`（仍保留「（D 擠壓區間低點與 20SMA 較低者 − 0.5×ATR₁D）」原句）；若僅由 `gate_note` 阻擋而停損未超寬，則改為 `⏸ 進場訊號（全局判定：觀察名單）`、`建議部位` 改為 `部位上限`，左側／做空鐵律全數通過改為 `⏸ 全數通過（全局判定：觀察名單）`；逐條件的通過標記不變。主面板互動查詢（`symbol_deep_dive.py`）**不**呼叫 `evaluation_recorder`，不寫 DB；唯有「🔐 進場檢核」頁籤（`symbol_view.py::btn_entry_rules`）會於 `ENABLE_REGIME_EVALUATION_LOG` 開啟時以 `source="SYMBOL_VIEW"` 記錄前向評估，且同樣不派發 DM。

### 5.y 日內交叉檢核與前向紀錄（僅呈現，判定不動）

日線／週線的 T3 前提落後於日內走勢。`squeeze_entry/intraday_conflict.py::assess_intraday_conflict()` 為純函式，`/x` 在判定為 `ENTRY` 時於「現貨擠壓」子行／行尾追加：

- `⚠ 日內衝突`：(1) 65m 或 15m `momentum_value < 0` 且 `momentum_color == "Red"`（負且增強；Golden 為負但減弱，不算）；(2) 最新 15m 為實體陰線、有效量比 $\ge$ `INTRADAY_BREAK_RVOL`（直接引用 `dynamic_rollover/constants.py::_ENTRY_VOLUME_SURGE_MULTIPLIER`，$1.5$，與 `RVOL_EXPANSION_THRESHOLD` 同源）且 $\text{Close} < \text{LVN} \le \text{Open}$。文案附「（判定未改）」。
- 判定行尾附 `⚠封頂`：CallWall 貼牆（距離 $<$ 1×ATR₁₅ₘ，見 strategies/06 §5）時（不另立一行以節省字數）。
- 未貼牆但報酬小於風險時判定行尾附 `⚠封頂R{x}`：$x = (\text{CallWall}-\text{現價})/(\text{現價}-\text{擠壓參考停損})$，$x <$ `_SQUEEZE_CAP_RR_MIN`（$1.0$，PRE_CALIBRATION／僅呈現）時標示，例如 `⚠封頂R0.4`；CallWall 未取得／降級、或停損不在現價之下則不標。僅呈現，判定與部位不變。（舊版區塊標題「現貨擠壓進場 (strategies/10)」已隨 2026-12 版面移除。）
- 參考停損距離 $>$ `room_threshold._BUFFER_MAX_STOP_DISTANCE_PCT`（$8\%$，與 `MAX_STOP_WIDTH_PCT` 一致）時，參考停損子行仍尾附 `⚠ 超寬（{部位}%倉≈{部位×停損%}% NAV）`，且主面板全局閘門 `_x_track_gate.py` 與 `evaluate_squeeze_entry()` 同步阻擋為 `⏸ 觀察名單`（不輸出 `🟢 可進場` 或綠色 `✅ 建議建倉`）。
- 參考停損高於現價（價格已跌破 D 擠壓區間低點與 20SMA 錨點）時，`/x` 改印「⚠ 高於現價 +x%，錨點已失守」且不附 `⚠ 超寬`，推播同樣標示「高於進場價」；停損數值與判定不變。
- **短線轉弱文案（2026-12 起動態產生，取代舊「⚠ 日內轉弱」寫死的「65m/15m 動能<0」）**：`_x_momentum.short_term_weakness(matrix)` 逐一檢查 65m、15m（`_WEAK_TFS`）：動能值 $<0$ 印「{tf} 轉負」；動能值 $>0$ 且 `momentum_color == "DarkBlue"`（▽ 正值遞減）印「{tf} 減速」；其餘（正且未減速、缺值）不列。有任一項時輸出「⚠️ 短線轉弱：65m 減速、15m 轉負」（以「、」連接）並放在動能欄名括號內，沒有則不印。例：65m $= +41.85$ 且 DarkBlue、15m $= -0.28$ 且 Red → `65m 減速、15m 轉負`。這只是呈現層文案，**不影響** `evaluate_squeeze_entry()` 判定、T 等級與部位。本條與下方日內衝突的差異：短線轉弱涵蓋「轉負」與「減速」兩種弱化，且與 W／3D 全局閘門的「動能 $<0$ 才阻擋」（見 [`../valuation_pricing/03_skew_pcr_divergence_confluence.md`](../valuation_pricing/03_skew_pcr_divergence_confluence.md) §5.6）相互獨立；日內衝突另要求 Red（負且增強），因此 65m 為 DarkBlue（減速）時動能欄有「減速」而「現貨擠壓」子行無「日內衝突」，屬強度分級而非矛盾。
- 15m 陽線量比 $<$ `_LOW_VOLUME_BOUNCE_RVOL`（$0.7$，PRE_CALIBRATION／僅呈現）且 15m 動能為負增強（Red）→ 即時量比狀態改印「無量反彈＋15m 空方動能加速（疑似熊旗）」。

**15m 新鮮度與開盤窗口**（`market_analysis/intraday_consistency.py::assess_15m_bar`，僅呈現）：盤中最新已收盤 15m K 棒若屬於前一交易日（09:30–09:45 首根尚未收盤，或之後尚未更新），延遲改從今日首根應收盤時刻 09:45 起算，不以跨夜時間差誤報「資料源未更新」；超過 `BAR_STALE_AFTER`（30 分鐘）才標「今日 K 棒未更新」。此情況下 `rvol_15m`／`rvol_15m_tod` 一律不顯示（前日收盤競價量比不是即時量比）。今日 K 棒的延遲判定不變。休市時段（如 00:40 ET）最新 K 棒屬前一交易日時，`/x` 量比行改印「量比 (RVOL_15m，前一交易日) … ⏸ 非即時，不判量能」，且不納入背離參考與日內衝突檢核。

`evaluate_squeeze_entry()` 的判定、參考停損與推播閘門**不變**。「日內衝突要不要否決 T3」改由 `record_squeeze_entry` 新增的 `65m_mv`／`15m_mv`／`intraday_conflict` 前向樣本決定（見 architecture/05 §5.17）。

**影子否決（僅紀錄，判定不動）**：使用者提案的「微結構／盈虧比／總經一票否決」，既有證據不支持直接硬擋（§3.2），改為在 `record_squeeze_entry` 的 `features_json` 寫入九個影子旗標（`sv_f_ceil`、`sv_f_skew`、`sv_f_mp`、`sv_f_rr`、`sv_f_wide`、`sv_f_mev`、`sv_any`，另加信用利差旗標 `sv_f_hy_lvl`、`sv_f_hy_chg`；後兩者不併入 `sv_any`）與其原始值，由 `calibration forward-report` 比較「旗標成立」與「放行」兩組的 20 日報酬差。規則、欄位契約與判讀見 [`../architecture/05_calibration_harness_and_forward_collection.md`](../architecture/05_calibration_harness_and_forward_collection.md) §5.18。`evaluate_squeeze_entry()` 的判定、停損與推播**不變**。

**週線 RSI(14) 與日線超賣重返（僅呈現與前向紀錄，判定不動）**：`market_analysis/rsi_reentry.py::compute_rsi_reentry()` 為零 I/O 純函式，直接重用 `evaluate_symbol()` 既有的 2 年日線（經 `split_daily_confirmed` 與 `resample_weekly` 取已收盤週線與已收盤日線）計算 Wilder RSI(14)，並提供 `format_rsi_reentry_line()` 產生供 `/x` 面板顯示的單行繁體中文標註（週線超賣 `<= 30`、近超賣 `<= 35`、過熱 `>= 70`；日線處於超賣為 `OVERSOLD_WATCH`，近 5 根曾超賣且當根回升至 `> 30` 且高於前一根為 `TRIGGERED`）。所有門檻皆標記 `PRE_CALIBRATION`、`evaluate_squeeze_entry()` 與既有左／右側策略閘門**完全不動**；進場評估同步透過 `record_squeeze_entry()` 寫入四個影子欄位（`w_rsi_14`、`w_rsi_os`、`d_rsi_14`、`d_reentry`，保留合法 `0.0`），詳細契約見 [`../architecture/05_calibration_harness_and_forward_collection.md`](../architecture/05_calibration_harness_and_forward_collection.md) §5.17 (d)。

## 6. 核心程式碼檔案路徑關聯

- `nexus_core/market_analysis/psq_engine.py`：`analyze_psq()`（Green Dot 回看窗、Turbo、擠壓區間低點）、`compute_psq_series()`（逐根序列，回測用）。
- `nexus_core/market_analysis/rsi_reentry.py`：`compute_rsi_reentry()`、`wilder_rsi_series()`、`format_rsi_reentry_line()`（週線 RSI(14) 與日線超賣重返，僅呈現與前向紀錄）。
- `nexus_core/market_analysis/squeeze_entry/timeframes.py`：重採樣、已收盤截斷、`build_matrix()`、`fetch_psq_matrix()`。
- `nexus_core/market_analysis/squeeze_entry/resistance.py`：`detect_resistance()`。
- `nexus_core/market_analysis/squeeze_entry/rules.py`：`evaluate_squeeze_entry()`。
- `nexus_core/market_analysis/squeeze_entry/shadow_vetoes.py`：影子否決旗標計算（僅紀錄，不參與判定）。
- `nexus_core/market_analysis/squeeze_entry/vetoes.py`：`resolve_long_entry_vetoes()`、`compute_macro_escape_tier()`。
- `nexus_core/market_analysis/squeeze_entry/evaluator.py`：`evaluate_symbol()`（進場顧問與加碼共用）。
- `nexus_core/market_analysis/intraday_pipeline/entry_advisor.py`：`_evaluate_squeeze_long()`（由 `symbol_view.py::btn_entry_rules` 呼叫）與 `evaluate_entry_advice()` 協調函式（`/x` 進場檢核專用）。
- `nexus_core/database/migrations/v106_retire_legacy_watchlist_channels.py`：退役舊版背景進場顧問頻道 `advisory_entry_signal`。
- `nexus_core/market_analysis/dynamic_rollover/pyramid_add.py`：加碼條件二～四。
- `nexus_core/cogs/embed_builders/squeeze_entry_embeds.py`：`create_squeeze_entry_embed()`。
- `nexus_core/cogs/unified_terminal/symbol_view.py`：`/x` 進場檢核頁籤。
- `nexus_core/calibration/squeeze_entry_backtest.py`、`nexus_core/scripts/run_squeeze_entry_backtest.py`：日線事件研究。
