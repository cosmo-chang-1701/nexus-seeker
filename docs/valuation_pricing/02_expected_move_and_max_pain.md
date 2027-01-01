# 預期波幅 (Expected Move) 與多 DTE 最大痛點重力過濾體系 (Expected Move & Multi-DTE Max Pain Gravity Filter)

## 1. 核心哲學與適用市場環境

### 1.1 預期波幅 (Expected Move, EM) 的微觀結構本質
預期波幅（Expected Move, EM）代表期權市場造市商在無套利定價（No-Arbitrage Pricing）原則下，對標的資產在指定期限內隱含價格波動空間的群體共識。

傳統技術分析習慣依賴歷史波動率（HV）或固定標準差通道（如布林帶），但這些指標均屬於**滯後性指標**，無法反映即時事件風險（如財報公布、CPI 數據發布、FOMO 資金湧入）。在現代期權市場中，**平價跨式期權（ATM Straddle）的權利金總和直接量化了造市商承擔 Gamma 與 Vega 雙向對沖風險所需的最低保險費**。因此，由 ATM 跨式期權推導出的預期波幅，精確定義了標的資產約 68.2% 概率（1-Sigma）的分佈邊界，是市場公認的「非線性流動性邊界」。

### 1.2 最大痛點 (Max Pain, MP) 重力引力哲學
最大痛點理論指出：**在期權到期結算日，標的資產現貨價格往往具有向「使所有未平倉期權買方總虧損最大、賣方與做市商總利潤最高」的履約價聚集的強烈趨勢**。

其微觀驅動機制並非玄學，而是源自做市商的動態 Delta 對沖行為：
1. 當價格大幅偏離最大痛點時，做市商手中累積了龐大的非對稱 Delta 曝險（如價內 Call 或 Put 的 Delta 逼近 $\pm 1.0$）。
2. 在接近到期日時，時間價值衰減加速（Theta 耗損爆發），若標的價格回歸痛點附近，多數期權將歸零失效（Worthless），做市商即可平倉現貨對沖部位並完整收取時間價值利潤。
3. 因此，最大痛點猶如一個動態重力中心（Gravity Well）。當價格出現極端偏離時，將觸發強烈的均值回歸磁吸效應。

### 1.3 多 DTE 重力過濾體系 (Multi-DTE Gravity Ladder)
單一到期日的最大痛點容易受到單一合約主力異動的干擾；近到期痛點又會在數日內失效。因此磁吸判讀只採 $\text{DTE} \ge 5$（`MAGNET_MIN_DTE`）的到期日：
- **磁吸痛點**：主痛點合格就用主痛點，否則取月內最近的合格痛點；都沒有則不產生任何磁吸警示、標籤或操作建議。
- **5–14 DTE 次週痛點壓制**：次週痛點反映中期籌碼壁壘。若現價大幅高於該痛點，代表上方未平倉 Call 牆沉重，上方空間嚴重受限，將觸發下行磁吸預警。

---

## 2. 數學模型與量化推導

### 2.1 雙軌融合預期波幅計算模型

#### 1. ATM 跨式期權隱含波幅 (Straddle-Implied EM)
在 $\text{DTE} \in [2, 14]$（日曆日）的到期日中，選取 DTE 最接近 7 天的一檔（同距取較短者），鎖定最接近現價 $S$ 之 ATM Call 與 Put：
$$\text{Target DTE} = \arg\min_{d \in [2, 14]} \left(|d - 7|, d\right)$$
$$\text{Mid}_{\text{Call}} = \frac{\text{Bid}_C + \text{Ask}_C}{2}, \quad \text{Mid}_{\text{Put}} = \frac{\text{Bid}_P + \text{Ask}_P}{2}$$
$$\text{Straddle Price} = \text{Mid}_{\text{Call}} + \text{Mid}_{\text{Put}}$$

ATM 跨式權利金約為 $\sqrt{2/\pi}\, S \sigma \sqrt{t} \approx 0.798\, S\sigma\sqrt{t}$（平均絕對離差），乘上 $\sqrt{\pi/2} \approx 1.2533$ 還原為 1-Sigma，再依實際 DTE 平移至每週 7 天基準：
$$\text{EM}_{\text{straddle}} = \text{Straddle Price} \times \sqrt{\frac{\pi}{2}} \times \sqrt{\frac{7.0}{\text{Target DTE}}}$$

**關鍵物理約束（到期日選擇）**：
- **排除 0-DTE／1-DTE**：到期前幾小時的跨式只剩日內 Gamma 與殘餘時間價值，無法以時間平方根外推成一週。舊實作取「最近一檔」並把 DTE 鉗制為 1，週五盤中會選到 0-DTE，再乘 $\sqrt{7}$ 放大，週 EM 被系統性低估。
- **取最接近 7 天**：讓 $\sqrt{7/\text{DTE}}$ 趨近 1，縮放誤差最小。`calibration micro-snapshot`（2026-09-22，106 檔）量測到的偏差：以 1-DTE 推算的週 EM 中位數比直接量測的約 7-DTE 高 26%，3-DTE 高 20%（日曆日縮放把 3 個交易日當成 3/7 週）；4–14 DTE 的中位數偏差約 5%。
- **找不到合格到期日**（例如只剩 0/1-DTE）時回傳 `None`，由下方融合機制退回 IV 公式。

#### 2. BSM 波動率預期波幅 (IV-Derived EM)
根據 Black-Scholes-Merton 模型的擴散假設，7 天期週波動幅度公式為：
$$\text{EM}_{\text{iv}} = S \times \sigma_{\text{IV}} \times \sqrt{\frac{7.0}{365.0}}$$

#### 3. 市場定價優先與三階保底融合機制
跨式權利金是真實的市場定價，有效時優先採用；否則依序降級：
$$\text{EM}_{\text{weekly}} = \begin{cases} \text{EM}_{\text{straddle}}, & \text{若 Straddle 有效} \\ \text{EM}_{\text{iv}}, & \text{若僅 IV 有效} \\ S \times \max(\text{HV}_{20}, 0.15) \times \sqrt{\frac{7.0}{365.0}}, & \text{若均失效 (降級至 20日歷史波動率)} \\ S \times 0.15 \times \sqrt{\frac{7.0}{365.0}}, & \text{終極保底 (15% 年化波動率底線)} \end{cases}$$

#### 4. EM 邊界軌道與標準化 Z-Score
以參考基準價 $S_{\text{ref}}$ 建立對稱軌道：
$$\text{EM}_{\text{upper}} = S_{\text{ref}} + \text{EM}_{\text{weekly}}, \quad \text{EM}_{\text{lower}} = S_{\text{ref}} - \text{EM}_{\text{weekly}}$$

現價在預期波幅軌道中的相對標準化位置（EM Z-Score）推導如下：
$$\text{Pos}_{\%} = \frac{S - \text{EM}_{\text{lower}}}{\text{EM}_{\text{upper}} - \text{EM}_{\text{lower}}} \times 100\%$$
$$\text{EM Z-Score} = \frac{\text{Pos}_{\%} - 50.0}{50.0} = \frac{S - S_{\text{ref}}}{\text{EM}_{\text{weekly}}}$$
- 當 $\text{Z-Score} > +0.90\sigma$：現價逼近 EM 上軌，多頭動能耗盡，需防洗盤壓回。
- 當 $\text{Z-Score} < -0.90\sigma$：現價逼近 EM 下軌，做市商下行超跌，容易觸發磁吸反彈。

### 2.2 最大痛點 (Max Pain) 損益最佳化數學推導
設有效履約價集合為 $\mathcal{K} = \{K_1, K_2, \dots, K_M\}$，且滿足物理邊界條件：
$$\mathcal{K}_{\text{valid}} = \left\{ K \in \mathcal{K} \;\middle|\; 0.25 \times S_{\text{spot}} \le K \le 4.0 \times S_{\text{spot}} \right\}$$

對於假定的到期結算價 $S \in \mathcal{K}_{\text{valid}}$，全市場買方的總內含價值損失函數 $\text{Pain}(S)$ 定義為：
$$\text{Pain}(S) = \sum_{K_i < S} W_{\text{Call}}(K_i) \cdot (S - K_i) + \sum_{K_j > S} W_{\text{Put}}(K_j) \cdot (K_j - S)$$

其中權重 $W(K)$ 優先採用未平倉合約數 $\text{OI}(K)$，盤中資料缺失時平滑降級為當日成交量 $\text{Volume}(K)$。
最大痛點價位即為使該損失函數達到全域最小值的履約價：
$$\text{Max Pain} = \arg\min_{S \in \mathcal{K}_{\text{valid}}} \text{Pain}(S)$$

### 2.3 多 DTE 重力過濾階梯規則
計算現價 $S$ 相對於各到期日最大痛點的偏離百分比：
$$\text{dev} = \frac{S - \text{MP}}{\text{MP}} \times 100\%$$

判定分兩步：
1. **磁吸痛點挑選**（`max_pain.py::select_magnet_pain()`）：主痛點 $\text{DTE} \ge$ `MAGNET_MIN_DTE`（$5$）時用主痛點，否則取 `month_max_pains` 中合格且最近者；到期日缺值、無法解析（含 `"WEEKLY"`）、痛點非正有限值或已觸發斷路器一律不可用。批次雷達的磁吸標籤、EM 下緣磁吸洞察、戰術欄的磁吸／壓回字句與高階磁吸過濾皆以此結果重新計算偏離；即時洞察僅在磁吸痛點偏離 $> 10\%$ 時採用它，否則主痛點偏離 $> 10\%$ 時仍以主痛點呼叫（磁吸不可用，保留底牆危機等風險警示）；沒有合格痛點時標籤回到「正常運行」（負 Gamma、結構未止跌、動能轉弱等風險標籤照舊，改看主痛點偏離）。
2. **次週/遠期痛點階梯 ($5 \le \text{DTE} \le 14$)**：
   $$\text{dev} > +10.0\% \implies \text{觸發【下行磁吸預警 ⚠️】，上方空間受限，標記 } \text{mp_gravity_strong_down} = \text{True}$$

$\text{DTE} < 5$ 的痛點不設 `mp_gravity_strong_down`，不會單獨促成「三重結構性風險合流」。

---

## 3. 決策邏輯與狀態機 / 流程圖

```mermaid
flowchart TD
    Start([請求標的 EM 與 Max Pain]) --> CacheCheck{"SQLite 快取是否存在<br/>且年齡 < 6小時?"}

    CacheCheck -- 是 --> DriftCheck{"現價偏離基準價 > 2%<br/>且冷卻時間 > 30秒?"}
    DriftCheck -- 否 (命中快取) --> ReturnCache[直接返回快取數值]
    DriftCheck -- 是 (偏離過大) --> Recompute[觸發 Cache-Aside 即時重算]
    CacheCheck -- 否 (快取缺失) --> Recompute

    Recompute --> FetchChain[拉取即時期權鏈與 IV]
    FetchChain --> CalcEM["計算 ATM Straddle EM<br/>與 BSM IV EM 取大"]
    FetchChain --> CalcMP[遍歷履約價求解 Pain 最小值]

    CalcMP --> CBCheck{|MaxPain - Spot| / Spot > 30%?}
    CBCheck -- 是 --> TriggerCB["🚨 觸發 30% 異常斷路器<br/>max_pain=None, 背景清快取"]
    CBCheck -- 否 --> MultiDTE[遍歷月度合約計算各 DTE 痛點]

    MultiDTE --> GravityLadder{DTE 階梯評估}
    GravityLadder -->|DTE < 5| Muted[不作磁吸判讀]
    GravityLadder -->|5 <= DTE <= 14 且 dev > +10%| FarGravity["觸發: 下行磁吸預警 ⚠️<br/>設 mp_gravity_strong_down=True"]
    GravityLadder -->|正常範圍| NormalState[正常運行 / 磁吸回升]

    NormalState --> SaveCache[非同步寫回 SQLite market_cache]
    Muted --> SaveCache
    FarGravity --> SaveCache
    TriggerCB --> ReturnDegraded[返回降級 EM 數據]
    SaveCache --> Complete([輸出量化雷達欄位])
```

---

## 4. 關鍵具名常數與物理約束

| 常數名稱 / 門檻 | 數值 / 設定 | 物理意義與代碼約束 | 核心程式碼檔案路徑 |
|---|---|---|---|
| `_MARKET_CACHE_MAX_AGE_SECONDS` | `21600` (6 小時) | SQLite `market_cache` 絕對過期淘汰時間 | `nexus_core/market_analysis/sentiment/max_pain.py` |
| `spot_deviation_threshold` | `0.02` ($2.0\%$) | 現價相對於快取基準價偏離超過 2% 強制觸發重算 | `nexus_core/market_analysis/sentiment/max_pain.py` |
| `cooldown_seconds` | `30.0` 秒 | 短時間內防止高頻重複計算的冷卻窗口 | `nexus_core/market_analysis/sentiment/max_pain.py` |
| `circuit_breaker_threshold` | `0.30` ($30.0\%$) | 痛點與現價偏離逾 30% 判定數據污染，啟動自癒斷路 | `nexus_core/market_analysis/sentiment/max_pain.py` |
| `_SPLIT_ADJUST_LOOKBACK_DAYS` | `30` 天 | 拆股未調整 Strike 校正只採計此窗口內的拆股比率 | `nexus_core/market_analysis/sentiment/max_pain.py` |
| `max_expiry_days` | `30` 天 | 痛點與波幅計算嚴格限制在 30 天內合約，逾期阻斷 | `nexus_core/market_analysis/sentiment/max_pain.py` |
| `straddle_sigma_factor` | $\sqrt{\pi/2} \approx 1.2533$ | ATM Straddle（平均絕對離差）還原為 1-Sigma 預期波幅的係數 | `nexus_core/market_analysis/sentiment/iv_metrics.py` |
| `_STRADDLE_EM_MIN_DTE` / `_STRADDLE_EM_TARGET_DTE` / `_STRADDLE_EM_MAX_DTE` | `2` / `7` / `14` 天 | 跨式到期日選擇範圍與目標：排除 0/1-DTE，取最接近一週者 | `nexus_core/market_analysis/sentiment/iv_metrics.py` |
| `weekly_days_baseline` | `7.0` 天 | 預期波幅時間標準化週基準天數 | `nexus_core/market_analysis/sentiment/iv_metrics.py` |
| `_IV_STRADDLE_SCALE_MISMATCH` | `4.0` 倍 | 即時 IV 與跨式反推 IV 相差超過此倍數判定為尺度錯誤，改用跨式反推值 | `nexus_core/market_analysis/sentiment/iv_metrics.py` |
| `MAGNET_MIN_DTE` | `5` 天 | 磁吸警示、標籤與操作建議的最小 DTE | `nexus_core/market_analysis/sentiment/max_pain.py` |
| `far_dte_dev_limit` | `10.0%` | 5–14 DTE 合約正偏離觸發下行壓制的百分比門檻 | `nexus_core/cogs/embed_builders/market_embeds.py` |
| `min_volatility_floor` | `0.15` ($15.0\%$) | 所有預期波幅計算降級失敗時的年化波動率絕對底線 | `nexus_core/market_analysis/sentiment/iv_metrics.py` |

---

## 5. 邊界條件、風控熔斷與例外處理

### 5.1 30% 異常偏離斷路器與快取自癒 (Circuit Breaker)
在極端行情或期權流動性突發枯竭（如合約報價出現錯單或價外合約異常成交）時，數值計算可能得出偏離現價數倍的荒謬痛點。`max_pain.py:270` 設立 30% 風控斷路器：
```python
if spot_price > 0 and abs(max_pain - spot_price) / spot_price > 0.30:
    logger.warning(f"[{symbol}] Max pain {max_pain} deviates >30% from spot {spot_price}")
    max_pain = None
    circuit_breaker_triggered = 1
```
一旦觸發，系統將 `max_pain` 設為 `None`，向資料庫寫入 `circuit_breaker_triggered = 1`，並發起非同步背景任務清除受污染的本地快取，防止錯誤數據持久化。`market_cache` 的 stale 標記只作用於**發生異常的到期日列**（`check_and_reconcile_max_pain_anomaly()` 與 `_trigger_background_cache_clear()` 帶入已解析的到期日），遠月異常不會讓近月列失效；到期日無法解析時才標記該標的所有列。記憶體、期權鏈與 `kv_cache` 的清除仍以標的為單位。

#### 5.1.1 斷路時的偏離值與「痛點嚴重過熱」呈現（2026-12，僅呈現）
- 新欄位 `breaker_deviation_pct`：斷路觸發時為帶號偏離 `(現價 − 痛點) / 現價 × 100`（取 1 位小數，分母一律是現價，與斷路定義一致）；非斷路、快取命中路徑、或痛點 ≤ 0（含 `market_cache` 的 0.0 佔位值）一律為 `None`——0.0 佔位值回到第 5 步會被算成 100% 偏離，**不得**當偏離值顯示。優先採用 `_calculate_max_pain_raw` 30% 分支帶出的 `raw_deviation_pct`（原始履約價的偏離）。
- `max_pain` **仍為 `None`**、`save_market_cache` 仍寫 `0.0`、不參與任何判定：資料可能被污染（快照樣本含明顯錯誤如 −270%）、寫入原始值會讓只讀該欄不看旗標的 watchlist 讀者 fail-open、推播引擎 `common.py` 只檢查溢價上限而負偏離會放行。
- 呈現層（UI 不再顯示成「缺失」）：`/x` 通道 4 理由 `觀察：痛點嚴重過熱（Max Pain 偏離現價 {pct:+.1f}%，超出 ±30% 斷路器）`（verdict 仍為觀察，降級優先序：資料降級 ＞ 斷路 ＞ 缺失 ＞ 超限）；雷達 MP 欄 `MP:過熱`（雷達無偏離值）；`/max_pain` `痛點嚴重過熱：現價偏離痛點 {pct:+.1f}%（超出 ±30%，已觸發自動斷路）`，且只看旗標（單純缺值顯示「缺少痛點」）；`/skew_scan` `🔥 痛點嚴重過熱（偏離 {pct:+.1f}%）`；乾跑 `data_gaps` `痛點嚴重過熱（偏離超出 30% 斷路器）`。負偏離（痛點遠高於現價，實例多為資料錯誤）仍依使用者指示顯示為「過熱」。推播引擎否決理由字串本輪不改。

### 5.1a 不指定到期日時的快取列選擇
`market_cache` 以 `(symbol, expiry)` 為鍵，同一標的可能同時存在多個到期日列（例如深度分析寫入 30 天內各到期日）。Max Pain 讀取端——`get_unified_max_pain()`（未指定到期日）、雷達快速路徑與觀察清單價格摘要——以 `get_market_cache(symbol, near_term=True)` 讀取，不採用「`updated_at` 最新列」：
1. 只考慮到期日可解析且未過期（美東今日起）的列；`WEEKLY`（牆位追蹤列）等非日期列永不選中。
2. 依計算端同一規則 `select_default_expiry()` 挑選：目標週五（`_current_week_friday()`）與其前 2、4 天為週到期，優先週五、否則最早的週到期；沒有週到期則取 14 天內最近一檔；14 天內也沒有（只有月選的標的）則取 30 天內（含）最近一檔。30 天上限與指定到期日的阻斷線共用。
3. 沒有符合者取最近的未到期列；沒有任何未到期列則視為快取缺失（觸發重算），但有以下例外與回退：
   - **雷達快速路徑節流**：預設到期日計算失敗且沒有選出任何到期日（無到期日清單、30 天內無到期或抓取清單即失敗）時，`save_market_cache()` 會把結果寫入 `WEEKLY` 列，該列即「最後一次失敗紀錄」（已選出到期日但取不到資料時，寫入的是該到期日列；沒有可用後備值、且該列已有健康痛點時不寫入；已載入的健康後備列仍照常以 stale／degraded 寫回）。雷達快速路徑在沒有近月列時，以此列的 `updated_at` 節流背景重算 6 小時（`_MARKET_CACHE_MAX_AGE_SECONDS`）；`is_stale` 不影響節流，`updated_at` 無法解析則照常重算。`save_wall_levels()` 新建的牆位列帶紀元時間戳（1970-01-01），不受節流。
   - 節流期間不採用 `WEEKLY` 列的任何數值：Max Pain、預期區間與新鮮度欄位仍按快取缺失處理。
   - 節流只限雷達快速路徑；其他非強制重算路徑（例如 30 分鐘深掃、盤前預熱、更新按鈕）不受影響。
   - **慢速路徑背景重算**：雷達慢速路徑在 Max Pain 回退舊快取（`is_stale`）時觸發的背景重算，與快速路徑共用 `_schedule_market_cache_revalidation()`（同一 `mc_{SYM}` 去重與 `Semaphore(3)` 併發上限）；上述 6 小時節流不套用於此觸發。
   - **觀察清單回退**：沒有近月列時改讀最新列，`reference_spot_price` 大於 0 就只顯示 `$價格`（不附 MP 偏離與標籤），否則顯示「-- (尚未預熱)」。

**即時計算失敗時的回退與寫回**：
- 只有快取列的 `max_pain` 為有限且大於 0 的數值才可作後備值（失敗紀錄列存 0.0，不得當作痛點，也不得觸發 30% 斷路器）。
- 本次目標到期日為呼叫端指定者，或計算端已選出但取不到資料者。回退列的到期日與目標相同時，照舊把降級旗標寫回該列。
- 回退列屬於其他到期日（含沒有選出目標）時，回傳值仍標記 `is_stale`／`is_degraded`／`fallback_source="SQLite"` 並帶該列到期日，但不寫回 `market_cache`、也不觸發背景清快取，避免污染健康的列。
- 沒有可用後備值時（例如呼叫端指定 `max_cache_age_s` 而未載入快取列，或未指定到期日且預設到期日列不是目標列），寫回前一律重讀實際會寫入的目標到期日列（不沿用抓取前讀到的內容）：該列的 `max_pain` 為有限且大於 0、且未被斷路器標記時，**不寫回**（數值、`is_stale`、`updated_at` 原封不動），避免以 0.0 覆寫健康值。回傳值的 `max_pain` 仍為缺值，不把該列舊值交給呼叫端。目標列不存在、`max_pain` 為 0.0 佔位值，或沒有選出目標（`WEEKLY` 列）時，照舊寫入失敗紀錄。
- 快取列已由 30% 斷路器標記、且到期日與本次目標相同時，重算失敗仍保留 `circuit_breaker_triggered` 並標記 `is_stale`（`max_pain` 維持缺值），雷達不會退回快照中的舊痛點；重算成功即解除。該列在 30 秒冷卻內仍直接命中快取、不重抓。因帶 `is_stale`，推播通道的否決理由為「Max Pain 資料降級」（仍否決，非放行）。其他到期日或沒有目標時不沿用此旗標。
- 批次雷達的 `exclude_martial_law` 篩選把斷路旗標視為痛點極端偏離並排除（此時偏離百分比為 0.0，不能只看數值）。

只需要最新參考現價或牆位的讀取端維持原行為（不帶 `near_term`，取最新列）；指定到期日的讀寫不受影響。

### 5.2 0-DTE 時間縮放失真防護 (Expiry Selection Guard)
到期當天的跨式只剩幾小時的日內 Gamma 與殘餘時間價值，無論分母怎麼鉗制，都無法用 $\sqrt{7/\text{DTE}}$ 外推成一週。防護方式是**不選它**：`_calculate_straddle_implied_em()` 只在 $\text{DTE} \in [2, 14]$ 中選取最接近 7 天的到期日；沒有合格到期日時回傳 `None`，由 §2.1 的融合機制退回 IV 公式。

**後續觀察事項**：
- **資料來源**：edge 在每個交易日收盤後（美東 16:20～20:00）記錄 DTE 1～14 各到期日的價平跨式（`em_snapshot_history`），`calibration micro-report` 的「週EM相對7DTE直接量測之比值」即由此計算。
- **3-DTE 的殘餘偏差**：縮放用的是日曆日。當最接近 7 天的到期日只有 3 DTE（例如週二看週五），$\sqrt{7/3}$ 把 3 個日曆日（可能只含 2~3 個交易日）當成 3/7 週，2026-09-22 的快照量測到中位數偏高約 20%。若 `calibration micro-report` 的「週EM相對7DTE直接量測之比值」在 DTE 4–14 組持續偏離 1.0 超過 ±10%，再評估改用交易日縮放 $\sqrt{5 / \text{交易日數}}$。
- **退回 IV 公式的頻率**：只剩 0/1-DTE 的標的（多為週選流動性差的小型股）會退回 $S \sigma \sqrt{7/365}$；若 `[Straddle-Implied EM]` 日誌在自選標的中大量缺席，檢查到期日清單是否只含週選。

### 5.2a 近到期痛點不作磁吸判讀 (Near-Expiry Magnet Mute)
$\text{DTE} < 5$ 的 Max Pain 不產生磁吸警示、磁吸標籤或磁吸操作建議（挑選規則見 §2.3）：
- 批次雷達與高階磁吸過濾只採 `select_magnet_pain()` 的結果；沒有合格痛點時過濾器判為不符。雷達的痛點欄顯示缺值、不判「痛點區間」，高風險標示以磁吸偏離判定。
- `/max_pain` 的「價格正向最大痛點收斂中」與自選清單、情緒掃描的收斂標籤僅在痛點合格時顯示（否則 `--`）；`/x` 的痛點列只列合格痛點。
- `compute_realtime_insights(data, magnet_available=False)` 預設不可用：只陳述偏差百分比，不寫磁吸效應或拉回壓力，也不給以磁吸為理由的操作建議。
- `get_scenario_guidance(..., magnet_available=False)` 偏離超過門檻時僅陳述痛點價位。
- `/x` 已移除結算日引力／結算日風險短註。

**個股週一／週三到期**：Nasdaq／MIAX 自 2026-01-26 起對合格個股（含 MU 等大型股）掛牌週一、週三到期，`get_all_option_expiries()` 不做星期過濾是正確行為；DTE ≤ 7 的非週五到期標為「期中特約/末日週線」。

### 5.2b 結算後重心轉移提示（僅 /x）
磁吸合格（$\text{DTE} \ge$ `MAGNET_MIN_DTE` = 5）的月內痛點依到期日排序，前兩檔的差距 $|MP_{2} - MP_{1}| / \text{Spot} \ge$ `_MP_SHIFT_MIN_PCT`（$3\%$，PRE_CALIBRATION／僅呈現）時，📌 體制結論句尾追加 `結算後重心轉移` 短註（不附兩檔價位；📌 句列的是最近週選與最近月線痛點，不保證就是本節比較的兩檔，見 §5.7）；合格痛點不足兩檔時不提示。無效痛點（缺值、NaN、$\le 0$）不列入。不影響評級與 Kelly。

### 5.3 買賣價差過大與零成交量防護 (Wide Bid-Ask Spread Guard)
若 ATM 期權無有效成交價且未提供 Bid/Ask 報價（`call_mid <= 0` 且 `put_mid <= 0`），系統自動跳過 Straddle 計算，平滑切換至 BSM 公式與歷史波動率降級管線，確保不拋出未捕捉異常。

### 5.4 IV 與跨式 EM 尺度交叉驗證 (Scale Mismatch Guard)
EM 優先採跨式定價，顯示的 IV 過去來自 `yf.Ticker.info["impliedVolatility"]`（來源不明的定義），兩者互不驗證時曾出現「IV 6.9%、EM ±12%」這種 10 倍斷層；現已統一改用期權鏈加權 ATM IV，尺度檢查保留作為防線。`fetch_and_calculate_iv_metrics()` 於**寫入 `historical_iv` 之前**以同一個 $\sqrt{7/365}$ 換算反推跨式隱含 IV：
$$\sigma_{\text{straddle}} = \frac{EM_{\text{weekly}}}{S\sqrt{7/365}}$$
`LIVE_IV` 與 $\sigma_{\text{straddle}}$ 相差超過 `_IV_STRADDLE_SCALE_MISMATCH`（4 倍）即判為尺度錯誤，改用 $\sigma_{\text{straddle}}$ 並設 `iv_scale_corrected`；錯誤值不會寫入 DB 污染 IV Rank。4 倍門檻刻意寬於財報週 2~3 倍的正常事件溢價，實盤觀測到的錯誤值落在 4.6~13 倍。呈現層在 EM 旁並列 `straddle_implied_iv`，讓使用者驗算 EM 時不會誤判數量級。

**後續觀察事項**：
- **修正頻率**：統計日誌 `判定為尺度錯誤，改用跨式反推值` 的出現比例與標的分布。IV 來源已改為期權鏈加權 ATM IV，`historical_iv` 隨之整批重建（`v088`，IV Rank 暖機期見 [`04_ivr_regime_and_seller_lockout.md`](04_ivr_regime_and_seller_lockout.md) §5.1）；若加權 IV 仍頻繁被修正，代表期權鏈的 `impliedVolatility` 欄位本身失真。
- **4 倍門檻**：若出現被修正、但人工核對後屬於正常事件溢價的案例（財報週的週度 IV 超過 30D IV 的 4 倍），需重新檢討 `_IV_STRADDLE_SCALE_MISMATCH`。

### 5.5 財報日與期限結構近月的相對位置
「臨近財報」只代表 14 天內有財報；若財報日**晚於**期限結構近月到期日（`_select_term_expiries()` 選出的 5~20 DTE 合約），近月 IV 本就不含事件溢價，Contango 與財報警告並存並不矛盾。`earnings_after_near_term` 據此讓呈現層改寫文案；「快取波動率可能低估」只在 `STORED_IV`／`HV_PROXY` 時出現。期限結構 0.95~1.05 為刻意死區，標示為「持平 (Flat)」而非「正常」。

### 5.6 拆股未調整 Strike 校正只採計近期拆股
OCC 在拆股生效時會調整既有合約，鏈上出現未調整的 Strike 只會是拆股前後數據源尚未同步的短暫窗口。`calculate_max_pain()` 只以近 `_SPLIT_ADJUST_LOOKBACK_DAYS`（30）日內的拆股比率乘積校正偏離現價 2 倍以上的 Strike（並放大對應 OI／成交量）：
$$F_{\text{split}} = \prod_{i:\ t_i \ge t_{\text{now}} - 30\text{d}} r_i$$
過去使用「所有歷史拆股比率的乘積」，對多次拆股的標的（例如乘積 224）幾乎不會觸發；對只拆過一次的標的，則會把崩跌股殘留的深度價外 Strike 以多年前的因子搬進價平區並放大 OI，扭曲 Max Pain。

---

### 5.x 負 Gamma 否決 Max Pain 磁吸（雷達與即時洞察）

Max Pain 向上磁吸只在做市商處於正 Gamma 時成立。批次雷達（`build_radar_scan_embed`）在 `is_neg_gamma` 為真時（以下磁吸字句僅在有合格磁吸痛點時出現，見 §5.2a）不印「多頭磁吸引力／限價捕獵／坑底捕獸夾」；若已有限價買單，改提示「負 Gamma 環境 Max Pain 磁吸不成立，建議重新評估」。`compute_realtime_insights` 的非危機路徑遇 `gex_status` 含 NEG 且現價低於 Max Pain 時，不稱磁吸效應、不推薦 CSP／Long Call／逢低吸納，改為禁賣 Put 與左側接刀、持股可賣 Covered Call 防禦。負 Gamma 否決一律優先於 Max Pain 偏離度。

### 5.x Max Pain 磁吸僅在正 Gamma 成立（/x 雷達，2026-10-17）

淨 GEX < 0（或現價 < PutWall）時，做市商順勢對沖，Max Pain 磁吸不成立。雷達狀態標籤改為「負Gamma超跌 ⚠️」（距痛點 ≤ -5%）／「負Gamma ⚠️」（-5% ~ 0%），戰術欄改示「🔴 負 Gamma，痛點磁吸不成立，勿抄底」，不再顯示「超跌磁吸」「磁吸回升」；正 Gamma 行為不變。判定與 `is_neg_gamma`（禁賣Put、限價單否決）同源，且移除原本對 AMD 的硬編碼特例。

### 5.x 顯示標籤與中心（2026-10-07，僅 /x；2026-12 版面已改，見 §5.7 修訂註記）

欄位標示為「7 日 1σ（到期日 跨式 ×√(7/DTE)）」，到期日與 DTE 由 `_select_straddle_expiry()` 提供（與 EM 計算同一定義）。只要 `reference_spot_price` 與週度 EM 皆有值（與 IV 來源無關），區間即以 `reference_spot_price`（跨式定價當下的現價）為中心：盤中標「現價」，盤後／盤前標「最新收盤」；因盤後 `quote.pc` 是**昨日**收盤，不得再用前收為中心。`reference_spot_price` 不可得時沿用前收並標「前收」。雷達與 Max Pain 路徑不變。

**結算前 1σ 與依體制指引（僅 /x；2026-12 起 /x 不再顯示，見 §5.7）**：有 `straddle_implied_iv` 且 DTE ≥ 1 時，痛點列尾附 `±$x`，σ_exp = straddle_iv × 現價 × √(DTE/365)；DTE 0 改用同日交易時間：美東 09:30 前取整個常規盤、盤中取（距 16:00 分鐘數 / 390）、16:00 後不顯示，σ = straddle_iv × 現價 × √(該比例/252)（交易日 1/252 基準，與 DTE ≥ 1 的日曆 1/365 基準不同，僅呈現）。`get_scenario_guidance` 依序判定：(1) Long Gamma 釘住效應成立 → 以釘住履約價（CallWall）為主、痛點僅供參考；(2) 現價與痛點距離超過最近到期的結算前 1σ → 「收斂機率低」；(3) 其餘維持原三種文案。結算日引力偵測與短註已移除（見 §5.2a）；結算日痛點偏離不列入 Kelly 降級原因、無額度縮減（2026-11-13 #226）。方向性文案（高於／低於痛點）會標明所用痛點的到期日（如 `10/23 痛點`，週五當天頭條痛點滾到下週五，價位見上方 Max Pain 清單）；負 Gamma（局部短 Gamma、全鏈淨 GEX<0 或現價低於 PutWall）時「低於痛點」改述「負Gamma，10/23 痛點磁吸不成立。」並以紅色呈現，不再宣稱回升動能；「高於痛點」的下拉壓制不受影響。

### 5.7 /x 價差口徑、統一現價、月線 OpEx 分類與痛點呈現（2026-12，僅呈現）

`/x` 奧卡姆版面對本檔相關呈現做了下列修訂；斷路器與 Max Pain 計算**一律不動**，只改顯示層。

1. **價差口徑**：全面板的距離一律為帶號的
$$\text{Spread\%} = \frac{\text{target} - \text{spot}}{\text{spot}} \times 100$$
由 `gex_pin_structure.signed_pct(target, spot)` 計算，`fmt_signed_pct()` 強制帶號（`+5.26%`、`-6.77%`、`+0.00%`；`spot <= 0` 或非有限值回 `None`，顯示 `—`）。分母是現價而非痛點，因此舊式 $(\text{price}-\text{MP})/\text{MP}$ 與「不帶號的 ↓／↑ abs%」已全部移除；Max Pain 的 % 由 `max_pain` 價格重新計算，**不再使用**上游的 `distance_pct`。例：現價 $\$332.50$、痛點 $\$310.00$ → $-6.77\%$；VWAP $\$333.49$ → $+0.30\%$。
2. **統一現價**：`/x` 所有 %（GEX 各列、Max Pain、HVN／LVN、VWAP、擠壓停損、UOA 穿價重核對、Kelly 名目）共用同一個面板 spot。取值順序：即時 quote `c`（$> 0$）→ 日線最後一根收盤 `data["price"]` → GEX 快照 `spot`；唯一例外是 quote 帶有 `c` 欄位但 $\le 0$ 時，GEX 快照 `spot` 優先，其不可用才退回 `data["price"]`。沒有即時報價（`c` 缺值或 $\le 0$）時第 1 行印 `{標籤}: $X（暫無即時報價）`：分母取自日線 `data["price"]` 時，標籤依時段為 `前日收盤價`（盤前）、`日線最新價`（盤中，今日 K 棒未收完）、`日線收盤價`（盤後或休市）；分母回退到 GEX 快照 `spot` 時標 `快照現價`（`c` 缺值且日線價也無法作分母，或 `c` 存在但 $\le 0$ 且快照可用）；完全沒有價格才印 `現價: --（暫無即時報價）`。
3. **月線 OpEx 判定**（`market_analysis/option_expiry_calendar.py`）：月線 OpEx 為當月**第三個週五**；若該日 NYSE 休市則提前到前一個交易日（`monthly_opex_date(year, month)`，假日一律透過 `market_time.is_nyse_trading_day`，不自建假日表）。`is_monthly_opex()`／`classify_expiry()` 以此判定，不再用「DTE $> 14$ 即月線主力」：該舊式在 2026-12-02 會把 12-24（週四，因 12-25 休市提前）DTE 22 標成月線，也只是碰巧把 12-18（DTE 16）標對。其餘到期日為「週選」。
4. **📌 只保留最近週選與月線**：`nearest_weekly_and_monthly(month_max_pains, now_ny)` 回傳「最近一檔未結算的非月線」與「最近一檔未結算的月線」，皆需 `max_pain > 0`；已結算判定比照 `max_pain.py`——到期日當天美東 `_EXPIRY_SETTLE_HOUR_ET`（16，PRE_CALIBRATION）之後視為已結算。標籤由 `pain_label()` 組成：月線 → `月線 OpEx MM-DD`；週五週選 → `週五痛點`；其他 → `MM-DD 週選痛點`。例：`週五痛點 $310.00 (-6.77%)／月線 OpEx 12-18 $295.00 (-11.28%)`。
5. **移除項目**：`/x` 不再顯示「結算價操作指引」段落（含 `get_scenario_guidance` 文案、結算前 1σ `±$x` 與「結算引力／結算轉移」overlay 長句；重心轉移改成 📌 句尾的 `結算後重心轉移` 短註）、Max Pain 四檔清單，以及「釘住履約價 = CallWall」的描述（釘住目標改為 Pin Magnet，見 [`../microstructure/02_wall_physical_constraints.md`](../microstructure/02_wall_physical_constraints.md) §5 第 8 點）。`get_scenario_guidance` 等 helper 仍保留於模組內供其他測試引用，但不再接進 /x。
6. **7 日 1σ 區間與 $\sqrt{7/\text{DTE}}$ 近似值註記**：面板欄位為 `7日 1σ 區間: $lo ~ $hi (±$em…)`。跨式 EM 以 $\sqrt{7/\text{DTE}}$ 由 DTE $\in [2,14]$ 的到期日外推為 7 日（§5.2），本質是近似；7 天內（`events_within(catalysts, 168)`）有關鍵事件（非農、CPI、FOMC、ISM、PCE、財報）時，後綴加 `，近似值，含 {A/B…} 集中波動風險`（名稱以「/」連接），提醒事件日集中波動使平方根時間縮放失真。區間以 `expected_move_context.reference_price`（沒有則用面板 spot）為中心；中心價與面板 spot 相差超過 $\$0.005$ 時加 `，基準 {盤前現價|現價|前日收盤價} $x`：`reference_label` 為「現價」時依時段標 `盤前現價`（盤前）或 `現價`（其他時段），否則標 `前日收盤價`。IV 有值但週度 EM 缺值或 $\le 0$ 時整行不印，改在 ℹ️ 折疊列加 `7日 1σ 區間`（IV 本身缺值時只加 `市場 IV`）。事件加載（`event_loading_applied`）且沒有 `straddle_implied_iv` 時，EM 由 IV 推得（$\text{EM} \propto \text{IV}$），/x 將 EM 除以引擎的事件加載倍數（1.4，見 `iv_metrics._should_apply_event_loading()`）還原（見 [`04_ivr_regime_and_seller_lockout.md`](04_ivr_regime_and_seller_lockout.md) §5.4）；有跨式反推 IV 時 EM 不受 ×1.4 影響。引擎端的 ×1.4 行為與 IVR／推播的使用**不變**。
7. **遠月痛點快照年齡後綴（僅呈現）**：📌 句中的週選／月線痛點若來自快照（`month_max_pains` 項目帶 `snapshot_age_s` 鍵），標籤後無空格追加後綴：值為 `None` → `(快照)`；小於 3600 秒 → `(快照{max(1, round(age/60))}m)`；其餘 → `(快照{max(1, round(age/3600))}h)`，例如 `月線 OpEx 10-16(快照13m)`。沒有該鍵（即時列）與頭條 fallback 不加後綴。資料來源：`/x` 深度分析對 30 天內到期日，除「最近一個未結算」到期日（`dte == 0` 且美東時間已達 `_EXPIRY_SETTLE_HOUR_ET` 者視為已結算，與 `nearest_weekly_and_monthly` 同規則）仍即時計算外，其餘到期日改走 edge 快照（`max_cache_age_s = 1800` 秒）；`snapshot_age_s` 由 `time.time() - data_as_of` 計算，小於 60 秒視同即時而省略該鍵，`data_as_of` 缺失（年齡未知）為 `None`。同理 `fetch_gaps`（欄位代號 → `cooldown`／`timeout`／`queue_full`／`busy`）會在 ℹ️ 折疊列最前面標示「排隊逾時：IV·UOA」等缺欄原因；僅呈現，不進 `data_fail_closed_reasons`、進場閘門或 Kelly。

### 5.8 進場閘門的 Max Pain 到期日與偏離口徑（推播引擎與 /x）

進場閘門看的痛點與面板頭條痛點是兩個不同的值。

1. **到期日**：`entry_max_pain_expiry()` 取 `select_dte5_expiries` 的第一個到期日（日曆 DTE $\in [5, 45]$）。週一至週五都不使用只剩 DTE $< 5$ 的本週到期日。
2. **缺值**：沒有合格到期日、該到期日算不出痛點、或 30% 斷路時一律否決，不退回更近的到期日。`_calculate_max_pain_raw` 對超過 30 天的到期日不計算痛點，因此只有月選的標的在下一個月選超過 30 天的那幾天會被否決。
3. **偏離口徑**：Tier 1、第 0 段與通道 4 用現價分母 $(S - MP) / S$；Tier 1／第 0 段上限 15%，通道 4 路徑 A／B 上限 18%，現價 $\le$ 20 日低點 $\times 1.12$ 時為 22%（低點缺值用 18%）；RS 龍頭零股仍用 $(S - MP) / MP \le 25\%$。完整定義見 [`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §2.9。
4. **/x**：通道路由的 Max Pain 否決自月內痛點列（`month_max_pains`）取同一到期日，套用同一 20 日低點上限，列降級（`is_degraded` 或 `is_stale`）即否決；路由明細顯示該值與到期日。面板頭條 Max Pain、月內痛點列與磁吸判讀（§1.3、§5.2a）的到期日規則不變。

## 6. 核心程式碼檔案路徑關聯

- **預期波幅雙軌計算引擎**:
  - `nexus_core/market_analysis/sentiment/iv_metrics.py`: `_calculate_straddle_implied_em()`, `fetch_and_calculate_iv_metrics()`, `straddle_implied_annual_iv()`, `_select_term_expiries()`
- **最大痛點最佳化與快取斷路器**:
  - `nexus_core/market_analysis/sentiment/max_pain.py`: `_calculate_max_pain_with_weights()`, `get_unified_max_pain()`, `_calculate_max_pain_raw()`, `select_default_expiry()`, `select_magnet_pain()`
  - `nexus_core/database/market_cache.py`: `get_market_cache()`（`near_term` 快取列選擇）
- **/x 月線 OpEx 與痛點挑選（leaf）**:
  - `nexus_core/market_analysis/option_expiry_calendar.py`: `monthly_opex_date()`, `is_monthly_opex()`, `classify_expiry()`, `nearest_weekly_and_monthly()`, `pain_label()`
  - `nexus_core/market_analysis/gex_pin_structure.py`: `signed_pct()`, `fmt_signed_pct()`
- **多 DTE 重力過濾與終端雷達狀態整合**:
  - `nexus_core/cogs/embed_builders/market_embeds.py`: `build_radar_scan_embed()` (多週期引力階梯與 EM Z-Score 渲染)
- **本地 SQLite 預熱快取資料表定義**:
  - `nexus_core/database/schema.py`: `market_cache` 資料表結構
