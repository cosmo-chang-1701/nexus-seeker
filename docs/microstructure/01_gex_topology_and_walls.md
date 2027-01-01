# 做市商 Net GEX 拓撲與三階牆體體系技術規格書

## 1. 核心哲學與適用市場環境

美股期權市場的日內走勢與波動特徵，在微觀層面上高度受到**期權做市商（Option Market Makers）動態對沖盤**的支配。做市商作為期權訂單流的對手方，通常維持投資組合的 Delta 中性（Delta-Neutral）。當標的現貨價格波動時，期權的 Delta 會隨之改變（即二階導數 Gamma），逼使做市商必須在現貨或期貨市場買賣相應股數進行連續對沖。

做市商的總體伽馬曝險（Gamma Exposure, GEX）決定了市場的根本物理體系（Regime）：
1. **Long Gamma 體系（全鏈 $\text{Net GEX} > 0$）**：
   做市商持有正 Gamma 頭寸。當價格下跌時，做市商 Delta 變空，必須在現貨市場**買入股票**進行再平衡；當價格上漲時，做市商 Delta 變多，必須在現貨市場**賣出股票**獲利了結。這種「低買高賣」的被動對沖行為對市場波動形成天然的自穩定壓制，使價格傾向於在關鍵履約價之間進行均值回歸收斂。
2. **Short Gamma 體系（全鏈 $\text{Net GEX} \le 0$）**：
   做市商持有負 Gamma 頭寸。當價格下跌時，做市商被迫**順向砸盤賣出股票**；當價格上漲時，被迫**順向追買股票**。這種「追漲殺跌」的被動行為會極度放大市場波動，引發單邊滑步暴跌或爆發性擠壓（Gamma Squeeze）。

Nexus Seeker 的微觀結構引擎構建了**三階做市商牆體體系**與**泥淖拓撲模型**，精準量化做市商意圖映射，杜絕在流動性泥淖中盲目做多。

---

## 2. 數學模型與量化推導

### 2.1 履約價簽約 GEX 與全鏈 Net GEX
在 Black-Scholes-Merton 框架下，單一口期權的 Gamma 定義為標的價格 $S$ 對 Delta $\Delta$ 的一階偏導數：
$$
\Gamma = \frac{\partial^2 V}{\partial S^2} = \frac{N'(d_1)}{S \sigma \sqrt{T}}
$$
其中 $d_1 = \frac{\ln(S/K) + (r - q + \frac{1}{2}\sigma^2)T}{\sigma \sqrt{T}}$。

針對履約價 $K$，期權做市商在該價位的美元伽馬曝險（Dollar GEX）計算如下：
$$
\text{GEX}(K) = \big(\text{Call OI}(K) \times \Gamma_{\text{Call}}(K) - \text{Put OI}(K) \times \Gamma_{\text{Put}}(K)\big) \times S^2 \times 100
$$
全鏈總體淨伽馬曝險（Net GEX）為所有履約價的代數和：
$$
\text{Net GEX} = \sum_{i=1}^N \text{GEX}(K_i)
$$
- $\text{Net GEX} > 0 \implies \text{LONG\_GAMMA}$（自穩定均值回歸環境）
- $\text{Net GEX} \le 0 \implies \text{SHORT\_GAMMA}$（高波動順向放大環境）

> **/x 的涵蓋範圍（2026-10-08 起）**：`/x` 的 GEX 來自 edge 爬取的 Yahoo 預設期權頁，沒有帶 `?date=`，因此實際是**單一最近到期**、全履約價加總，並非跨到期全鏈。呈現層以 `_resolve_gex_expiry()` 取得該到期日：實際值優先（edge 回傳新增的 `expiry`＝被計入 GEX 的合約最常見到期日，只增欄位、向下相容）、推定後備（完整期權到期日清單 `option_expiries` 中最近一檔未結算者，`max_pain.next_unsettled_expiry()`；到期當日 16:00 ET 後無法確定預設頁停在哪一檔，不標註，不跳下一檔）；`_is_stale_cache` 過期快取不標註。體制標題寫成「Net GEX Regime (MM-DD 到期)」，取不到時寫「Net GEX Regime (最近到期)」，不再稱全鏈加總。⚠買與〔跨到期〕共用同一個結果，為 None 時兩者都不輸出。UOA 與 PutWall 分歧警示若其到期日與此不同，會標註〔跨到期〕。熱力圖另對該到期日當日 BTO 的履約價標 `⚠買Nk`：今日主動買入尚未反映於前日 OI，做市商實際 Γ 可能低於顯示（流量與存量的符號衝突，屬模型限制，僅揭露）。

### 2.2 三階做市商牆體分類體系 (`classify_gex_wall`)
令全鏈最大正 GEX 曝險值為 $M_{\text{pos}} = \max_{K} \{\text{GEX}(K) \mid \text{GEX}(K) > 0\}$。對任一履約價的曝險值 $\text{GEX}(K)$，做市商意圖映射函式定義如下：
$$
\text{Wall Type} =
\begin{cases}
\text{SUPPORT\_GEX\_WALL}, & \text{若 } \text{GEX}(K) > 0 \land |\text{GEX}(K) - M_{\text{pos}}| < 10^{-6} \land \text{GEX}(K) \ge \text{GEX\_THIN\_WALL\_THRESHOLD} \\
\text{THIN\_SUPPORT\_WALL}, & \text{若 } \text{GEX}(K) > 0 \land |\text{GEX}(K) - M_{\text{pos}}| < 10^{-6} \land \text{GEX}(K) < \text{GEX\_THIN\_WALL\_THRESHOLD} \\
\text{RESISTANCE\_CALL\_WALL}, & \text{若 } \text{GEX}(K) < 0 \lor \text{is\_heavy\_otm\_call} == \text{True} \\
\text{NEUTRAL}, & \text{其他中性區域}
\end{cases}
$$
其中薄牆門檻依標的流動性正規化，且不低於絕對下限：
$$\text{GEX\_THIN\_WALL\_THRESHOLD}(\text{ADV}) = \max\left(500{,}000,\ \rho_{\min} \times \text{ADV}_{20} \times 100\right), \quad \rho_{\min} = 10^{-5}$$

GEX 原始值為 $OI \times 100 \times \Gamma \times S^2$，是「每 100% 價格變動」的尺度；乘 0.01 才是每 1% 變動的做市商避險名目。$\rho = (\text{GEX} \times 0.01) / \text{ADV}_{20}$ 稱為**牆體深度比**（每 1% 避險名目 ÷ 20 日平均成交額）。固定的 500k 門檻對大型股形同虛設（原始值隨 $S^2$ 與合約數成長），因此正規化項只會讓門檻**變嚴**、只對 ADV > \$500M 的標的生效；小型股仍以 500k 為下限（避險名目過小的牆不論標的多小都是紙牆）。成交額未知時門檻即為 500k。
- **`SUPPORT_GEX_WALL`**：做市商實質護盤底牆，逢低具備充裕被動買盤。
- **`THIN_SUPPORT_WALL`**：單薄紙牆（終端標註 `(薄)`）。其曝險不足 50 萬美元，在量化策略進場檢核（如右側條件二）中，保守設計直接視為無支撐，不予採信。
- **`RESISTANCE_CALL_WALL`**：上方阻力天花板，做市商順向拋售或避險阻尼。

### 2.3 上方負 Gamma 泥淖 (Overhead Negative GEX Swamp)
當標的現價上方聚集極大規模的負 GEX 峰值時，價格反彈觸及該區域將遭遇做市商劇烈拋售壓制，形成阻力泥淖：
$$
\text{Swamp Strike} = \operatorname{argmin}_{K > \text{Spot}, \; \text{GEX}(K) \le -5,000,000} \big(\text{GEX}(K)\big)
$$
若存在此類履約價，系統將其標註為 `阻$K`（例如 `阻$500`），並作為 Covered Call 賣出履約價的物理下限依據。

### 2.4 現價下方正 GEX 總厚度 (Positive GEX Depth Below)
衡量當前價格下方做市商被動買盤緩衝的深厚程度：
$$
\text{Depth}_{\text{Below}} = \sum_{K < \text{Spot}, \; \text{GEX}(K) > 0} \text{GEX}(K)
$$
- **枯竭警報**：若 $\text{Depth}_{\text{Below}} < 500,000$，代表現價下方做市商被動買盤幾近真空。一旦遭遇突發拋單，極易引發「無量滑步暴跌」（Air Pocket Crash）。

---

### 2.5 呈現單位（2026-10-07 起）

/x 面板的 GEX 數值（熱力圖各列、欄位標題的全鏈 Net GEX）一律顯示為**每 1% 價格變動的做市商避險名目**：原始值 × 0.01，自動換算 $K／$M／$B（`_fmt_gex_notional()`）。先前標示的「K」是原始值除以 1000，並非美元。門檻與閘門仍使用原始值，本節只影響顯示。

## 3. 決策邏輯與狀態機 / 流程圖

### 3.1 做市商避險行為與市場環境對照

```mermaid
flowchart TD
    SpotMove[現貨價格 Spot 變動] --> NetGEXCheck{全鏈 Net GEX 正負號?}

    NetGEXCheck -- "Net GEX > 0 (Long Gamma)" --> LongGammaMode[做市商處於正 Gamma 區間]
    LongGammaMode --> LG_Down[現價下跌] --> LG_Buy[做市商買入現貨股票] --> LG_Stabilize[波動率被壓制 / 價格均值回歸]
    LongGammaMode --> LG_Up[現價上漲] --> LG_Sell[做市商賣出現貨股票] --> LG_Stabilize

    NetGEXCheck -- "Net GEX <= 0 (Short Gamma)" --> ShortGammaMode[做市商處於負 Gamma 區間]
    ShortGammaMode --> SG_Down[現價下跌] --> SG_Sell[做市商順向砸盤賣出] --> SG_Cascade[單邊滑步暴跌 / 踩踏加劇]
    ShortGammaMode --> SG_Up[現價上漲] --> SG_Buy[做市商順向追買股票] --> SG_Squeeze[爆發性 Gamma 擠壓]
```

### 3.2 GEX 牆體分類與泥淖識別管線

```mermaid
flowchart TD
    GEXProfile[解析期權鏈各履約價 GEX Profile] --> CalcNet[計算全鏈 Net GEX = Sum GEX]
    GEXProfile --> FindMaxPos[找出最大正 GEX 履約價 StrikeMax]

    FindMaxPos --> CheckPosVal{"GEX StrikeMax >= max(500k, ρ×ADV×100)?"}
    CheckPosVal -- 是 --> MarkSupport[標記為 SUPPORT_GEX_WALL: 實質底牆]
    CheckPosVal -- 否 --> MarkThin[標記為 THIN_SUPPORT_WALL: 單薄紙牆 薄]

    GEXProfile --> ScanNeg[掃描現價上方負 GEX 峰值]
    ScanNeg --> CheckSwamp{是否存在 Strike > Spot 且 GEX <= -5,000,000?}
    CheckSwamp -- 是 --> MarkSwamp[鎖定 Overhead Negative GEX Swamp 泥淖阻力線]
    CheckSwamp -- 否 --> NoSwamp[上方無重度負 Gamma 泥淖]

    GEXProfile --> CalcDepth[加總現價下方正 GEX: Depth Below]
    CalcDepth --> CheckDepth{Depth Below < 500,000?}
    CheckDepth -- 是 --> AlertDepth[🚨 下方買盤緩衝枯竭: 警戒無量滑步]
    CheckDepth -- 否 --> NormalDepth[下方做市商買盤緩衝充足]
```

---

## 4. 關鍵具名常數與物理約束

| 常數名稱 | 數值 / 門檻 | 物理 / 代碼約束 | 程式碼檔案路徑 |
| :--- | :--- | :--- | :--- |
| `GEX_THIN_WALL_THRESHOLD` | `500,000.0` | 薄牆門檻的絕對下限（成交額未知時即為門檻） | `nexus_core/market_analysis/index_microstructure.py` |
| `min_negative_threshold` | `-5,000,000.0` | 上方負 Gamma 泥淖（阻力天花板）判定門檻 | `nexus_core/market_analysis/index_microstructure.py` |
| `_MICROSTRUCTURE_SL_NET_GEX_THRESHOLD` | `0.0` | 個股 Net GEX 翻轉視為做市商避險邏輯消亡 | `nexus_core/market_analysis/dynamic_rollover/constants.py` |
| `min_effective_gex` | `thin_wall_threshold(ADV)` | `classify_gex_wall` 底牆有效性門檻（`structural_signals` 以 `gex_profile_data["adv_dollar_20d"]` 計算） | `nexus_core/market_analysis/dynamic_rollover/structural_signals.py` |
| `GEX_WALL_MIN_DEPTH_RATIO` | `1e-5` | 牆體深度比下限 $\rho_{\min}$。依 2026-09-22 的 94 檔橫斷面快照：$\rho < 10^{-5}$ 的牆幾乎都距現價 8–66%（雜訊牆），$\rho \ge 3\times10^{-5}$ 的都貼近現價。PRE_CALIBRATION，守住率以 `calibration micro-report` 逐日累積的標註驗證 | `nexus_core/market_analysis/gex_wall_depth.py` |

---

## 5. 邊界條件、風控熔斷與例外處理

1. **單薄紙牆的保守落空設計**：
   在 `_scan_gex_walls` 掃描函式中，當某履約價被分類為 `THIN_SUPPORT_WALL` 時，代碼刻意不為其建立有效支撐回傳，使其維持 `support_wall = 0.0`。此舉杜絕了系統對低於 `thin_wall_threshold(ADV)`（§2 的成交額正規化門檻，下限 500k）之微弱紙牆產生錯誤的避險信任。成交額讀自 `gex_profile_data["adv_dollar_20d"]`，雷達（`radar_data.py`）與 `/x`（`symbol_deep_dive.py` 經 `with_adv_dollar_20d`）以同一公式注入（20 日均量 × 現價）；缺值時薄牆門檻退回 500k。
2. **負 Gamma 泥淖的極值唯一性**：
   若現價上方存在多個 $\le -5,000,000$ 的負 GEX 峰值，`find_overhead_negative_gex_swamp` 透過 `argmin` 鎖定最深凹陷的最小 GEX 履約價，提供做市商最強砸盤拋售阻力的精確定位。
3. **數據畸形與非數值過濾**：
   解析 `gex_profile` 字典時，若履約價或 GEX 曝險值含有 NaN、Inf 或無法轉為浮點數之無效字串，一律在日誌除錯層級記錄並跳過該筆，防止污染累積加總。

4. **牆體深度比門檻的後續觀察事項**：
   `GEX_WALL_MIN_DEPTH_RATIO = 1e-5` 只依據單日（2026-09-22，94 面支撐牆）的橫斷面分布決定，**尚未**以事後守住率驗證。需要觀察：
   - **守住率 × 深度四分位**：`calibration micro-report` 直接讀取 edge 盤中累積的 `gex_snapshot_history`（每個交易日取收盤前最後一個 15 分鐘分桶），不需另外排程抓取；可標註的日期達 $\ge 20$ 個後判讀。每組至少 30 次 tested 才下結論，只判讀上調方向：若 Q2 仍明顯低於 Q3/Q4，代表門檻應上調到 Q2/Q3 分界。下調方向已於 2026-11-26 由使用者決定擱置（淺牆多半離現價較遠，距離混淆未控制前不判讀），見 [`../architecture/05_calibration_harness_and_forward_collection.md`](../architecture/05_calibration_harness_and_forward_collection.md) §5.13。
   - **production 前向驗證**：`regime_evaluation_log.features_json` 記錄了 `support_gex` 與 `adv_dollar_20d`，`calibration forward-report` 的「牆體深度比四分位」表以事後走勢分組，每組 $n \ge 100$ 後可與 `micro-report` 交叉確認。
   - **觸發面變化**：改版後 ADV \$500M–\$5B 的標的通過率由 84% 降到 75%（ORCL、CRM、XOM、COST 等遠處薄牆被剔除）。右側條件二、做空條件二與 Regime 分類都依賴這道門檻，上線後留意這類標的的 `ENTRY_RIGHT` 通過率是否明顯下降。
5. **edge GEX 只涵蓋最近一檔到期日（已知結構限制）**：
   `nexus_edge_scraper/gex_scraper.py` 解析的是 Yahoo 期權頁的預設表格，也就是最近一檔到期日，牆的深度因此普遍偏淺（週選集中的大型股較不受影響）。深度比門檻是在同一個限制下校準的，所以兩者一致；若日後 edge 改為多到期日加總，`GEX_WALL_MIN_DEPTH_RATIO` 必須重新校準。
6. **熱力圖局部視窗 ≠ 全鏈 Net GEX（呈現口徑）**：
   （2026-12 起 `/x` 改為錨定式熱力圖：不再固定現價 ±3 檔，而是 CallWall、最大磁鐵、現價、Flip、PutWall 五個錨點必收，再依 $|\text{GEX}|$ 補位至 6–8 列、雜訊門檻 $0.2$，標頭為 `🧲 GEX 結構與體制 (Net …｜…)`；選取規則與 `find_pin_magnet()`、失效／加速線見 [`02_wall_physical_constraints.md`](02_wall_physical_constraints.md) §5 第 8 點。以下 ±3 檔描述是已移除的 30 分鐘個股深度心跳卡的舊版呈現，目前沒有呼叫端使用，僅保留其「表列部分履約價 ≠ 全鏈」的觀念。）
   （舊版）分析中心與心跳的「曝險熱力圖」只畫離現價最近的 ±3 檔（共 7 檔）履約價，`Net GEX Regime` 則是 edge 回傳的全鏈 $\sum_{i=1}^N 	ext{GEX}(K_i)$（與 `gex_profile` 全部履約價加總完全相等）。視窗外履約價的貢獻可達表列加總的數倍，兩者本來就不應相等；畫面上分別標示「(現價±3檔，非全鏈)」與「(全鏈加總)」，避免被誤讀為加總算錯。

7. **個股 GEX 降級備援順序與年齡上限**：
   `fetch_symbol_gex_metrics()` 在即時 scrape 回傳空／全 0 profile、HTTP 失敗、例外或 `TUNNEL_URL` 未設定（盤前與夜間常見）時，從「本機 kv 舊快取」與「edge 背景快照」中挑**資料時間最新且 profile 有效**者；`force_live=True` 亦適用。候選資料超過 `_GEX_STALE_FALLBACK_MAX_AGE_SECONDS`（96 小時，涵蓋長週末）則視為不可信，回傳空 fallback。所有降級結果帶 `_is_stale_cache=True` 與 `_data_ts`（快照實際產生的 epoch 秒），呼叫端據此顯示資料時間；**盤中例外（RTH 限定，2026-12）**：`_scrape_symbol_gex_raw()` 的降級分支（即時 scrape 失敗、回空或 profile 無效後的回退，無論由 `force_live=True` 或背景 SWR 刷新觸發）若挑中的 kv 快取或 edge 快照距資料時間 $< 1800$ 秒（`_EDGE_SNAPSHOT_MAX_AGE_SECONDS`），且當下為常規交易時段，則視為新鮮資料：回傳值**不帶** `_is_stale_cache`、保留 `_data_ts`；挑中者為 edge 快照且與 kv 舊快取非同一筆時，以 `_write_back_edge_gex()` 寫回 kv（寫回內容不含 `_data_ts`）。資料時間 $\ge 1800$ 秒者仍帶 `_is_stale_cache=True`（盤後改由第 8 點的 `_rth_locked_gex()` 處理）。牆突破錨點仍只採用非 `_is_stale_cache` 的資料。即時 profile 無效時**不寫入 kv**（舊資料不會被重設為新鮮，空 profile 也不會被當作新鮮快取）；`_is_stale_cache` 與 `_data_ts` 不落地。非 `force_live` 的 SWR 降級時，若 edge 背景快照比 kv 新（超過 `_GEX_SWR_WRITEBACK_MIN_ADVANCE_SECONDS` 60 秒容差）、profile 有效且未超過 96 小時，以其真實資料時間寫回 kv（不標記為新鮮），讓直接讀 kv 的 `/x` 批次雷達追上最新 edge 快照。此 SWR 寫回與 edge 新鮮快照（未超過 30 分鐘）直接回傳前的寫回共用 `_write_back_edge_gex()`，寫入前會重讀一次 kv：現值若 profile 有效、非舊版殘留，且資料時間（`data_timestamp`，缺值或為 0 時退回 `timestamp`）不早於該快照減 60 秒容差，就不寫回（`_kv_gex_supersedes()`；資料時間無法解析者視為可覆蓋），避免蓋掉讀 edge 期間背景即時抓取剛寫入的資料；重讀或寫入失敗只記日誌、不影響回傳值（`get_kv_cache()` 讀取失敗時回 `None`，視同無現值而照常嘗試寫入）。重讀與寫入佇列之間仍有毫秒級競態（未做 DB 層 CAS）：最壞情況是這段空檔剛寫入的較新 kv 被本次的 edge 快照（同一份或較舊）覆蓋，下一次成功抓取即恢復。profile 有效的定義為：現價 ±25% 內至少 3 個 |值| > 1e-4 的相異履約價（現價缺失時改為全 profile 至少 3 個非零履約價；PRE_CALIBRATION），夜間 OI 未就緒只剩單一遠端履約價的 profile 視為無效，新鮮 kv／edge 捷徑與即時寫入 kv 皆套用同一規則。舊版程式（#185 前）曾把重新蓋章的舊資料連同 `_is_stale_cache=True` 寫入 kv，這類殘留條目的信封時間不可信，一律視為資料時間未知：不走 30 分鐘新鮮捷徑，也會被 96 小時上限排除而不優先於 edge 快照。edge 端 `scrape_symbol_gex_core` 同樣套用此有效性規則（無效時直接回 `FALLBACK_GEX`），背景輪詢也不會以稀疏或 fallback 結果覆蓋 `gex_snapshot` 或寫入 `gex_snapshot_history`（需重新部署 edge 才生效）。

   **未過期快取的 edge 探看（RTH 限定）**：kv 資料年齡達 `_GEX_EDGE_PEEK_MIN_KV_AGE_SECONDS`（$600$ 秒）後，即使仍未滿 30 分鐘，`fetch_symbol_gex_metrics()` 的新鮮捷徑（非 `force_live`）與 `/x` 批次雷達快速路徑（kv 有 GEX 資料且年齡 $> 600$ 秒）會呼叫 `peek_newer_edge_gex()`，只讀 edge 的 SQLite 快照，不呼叫 `/scrape/` 端點也不走 Yahoo。快照須 profile 有效、資料時間比 kv 新超過 60 秒且未超過 96 小時才採用：以真實資料時間經 `_write_back_edge_gex()` 寫回 kv，當次即使用（快速路徑以採用後的資料時間重新判斷過期，仍超過 30 分鐘者照樣標示過期並排程背景自癒）；其餘沿用 kv。kv 完全沒有 GEX 時不探看。為免拖慢掃描：單次逾時 `_GEX_EDGE_PEEK_TIMEOUT_SECONDS`（2 秒）、同一標的 `_GEX_EDGE_PEEK_COOLDOWN_SECONDS`（120 秒）內只嘗試一次、逾時或單次回應超過 `_GEX_EDGE_PEEK_SLOW_SECONDS`（1 秒）後全域暫停 `_GEX_EDGE_PEEK_PAUSE_SECONDS`（60 秒）。

8. **非常規交易時段的 RTH 鎖定**：
   盤後的 OI 與報價不足以重算 GEX。非常規交易時段（16:00–09:30 ET，含週末與假日；`_gex_session_is_regular()`，行事曆查詢失敗亦視為非盤中）`fetch_symbol_gex_metrics()` 不論 `force_live` 都不即時抓取、不走 SingleFlight、不排背景任務，只從 kv 快取與 edge 背景快照挑選。合格者須 profile 有效且 `is_last_rth_snapshot_ts()` 成立：資料時間落在最近一個已開盤交易時段的 `[開盤, 收盤 + 2400 秒]`（寬限涵蓋 edge 的收盤抓取窗口；資料時間非有限值或行事曆查詢失敗一律不合格）。取最新一筆，帶 `_rth_locked=True`、`_data_ts`、`_is_stale_cache=False`；edge 快照較新時以真實資料時間寫回 kv。沒有合格者時沿用第 7 點的降級挑選（`_is_stale_cache=True`、96 小時上限），再沒有就回空 fallback；兩者皆帶 `_rth_locked=True`。`get_last_rth_close_ts()` 回傳該時段收盤時間戳（查詢失敗回 `None`）。第 7 點描述的即時抓取與 SWR 行為僅適用於盤中。已知限制：edge 不處理假日與半日市，這些日子 core 可能回 stale 降級結果。

---

### 5.1 推播引擎使用的兩種 CallWall

edge 的 CallWall 供突破偵測與牆位追蹤；推播引擎的進場空間、R/R、CC 賣出與保本鎖另用 core 自算的 DTE ≥ 5 CallWall（`services/dte5_wall_service.py`），缺值或紙牆時不出卡。兩者的分工、缺值處理與限制見 [`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §2.9.1。`/x` 與雷達仍顯示最近到期日的牆。

core 端 DTE ≥ 5 的 GEX 以每 1% 價格變動計（$\Gamma \times \text{OI} \times 100 \times S^2 \times 0.01$）；與 `thin_wall_threshold` 比較前須除以 $0.01$ 還原為本文件 §2 的原始尺度。

---

## 6. 核心程式碼檔案路徑關聯

- `nexus_core/market_analysis/index_microstructure.py`：
  - 核心常量：`GEX_THIN_WALL_THRESHOLD`、`GEX_WALL_MIN_DEPTH_RATIO`、`thin_wall_threshold()`（`nexus_core/market_analysis/gex_wall_depth.py`，stdlib 葉模組，`index_microstructure.py` 重新匯出）
  - 有效性檢驗：獨立的 `is_gex_wall_effective()` 已移除（無呼叫端）；底牆是否為薄牆由 `classify_gex_wall()` 的 `min_effective_gex` 參數判定（低於者回傳 `THIN_SUPPORT_WALL`），門檻由呼叫端以 `thin_wall_threshold(ADV)` 計算
  - 負 Gamma 泥淖搜索：`find_overhead_negative_gex_swamp()`（第 553–576 行）
  - 下方正 GEX 深度計算：`calculate_positive_gex_depth_below()`（第 578–595 行）
  - 牆體意圖分類：`classify_gex_wall()`（第 597–626 行）
- `nexus_core/market_analysis/gex_pin_structure.py`：`find_pin_magnet()`、`select_heatmap_strikes()`、`level_line()`（/x 熱力圖與 Pin Magnet，見 [`02_wall_physical_constraints.md`](02_wall_physical_constraints.md) §5 第 8 點）
- `nexus_core/market_analysis/dynamic_rollover/structural_signals.py`：`_scan_gex_walls()`
- `nexus_core/cogs/embed_builders/market_embeds.py`：Radar Terminal 終端機 GEX 牆體渲染
