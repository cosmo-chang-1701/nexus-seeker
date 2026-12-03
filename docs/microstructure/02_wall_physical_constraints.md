# 做市商底牆現價物理約束定理技術規格書

## 1. 核心哲學與適用市場環境

在量化交易與做市商微觀結構分析中，「支撐」與「阻力」具有不可違背的物理空間定義：
- **支撐底牆（Support Wall）**：在物理定義上必然位於當前標的價格的**下方**（$K < \text{Spot}$），代表當價格下跌觸及該處時，做市商的被動買盤與多頭籌碼將對下行形成物理阻尼。
- **阻力天花板（Resistance / Call Wall）**：在物理定義上必然位於當前標的價格的**上方**（$K > \text{Spot}$），代表價格上漲將遭遇做市商拋售對沖或獲利了結壓制。

### 歷史系統性缺陷與架構重構
在早期期權分析演算法中，普遍存在一個嚴重的邏輯漏洞：直接以「全鏈期權最大正 GEX 峰值」作為支撐牆。當個股上方存在極其龐大的價外 Call Wall（例如大量散戶買入 OTM Call 導致做市商在上方聚集巨大正 Gamma 峰值）時，傳統演算法會將這個遠在現價「上方」的阻力峰值錯誤識別為「支撐底牆」。

這種「指天為地」的致命缺陷會引發災難性後果：
1. **進場檢核誤殺或盲信**：策略誤以為現價「站在巨大支撐之上」，甚至在現價早已跌破真正支撐時，仍因上方虛假支撐而給出安全信號。
2. **停損計算紊亂**：以現價上方的價位減去 ATR 計算停損，導致算出的「停損價位竟高於現價」，引發交易邏輯崩潰。

Nexus Seeker 在 `_scan_gex_walls` 與 `structural_signals.py` 中正式確立並實作了**做市商底牆現價物理約束定理**，在數學層面上強制將支撐牆候選範圍約束在現價下方，徹底消除了此類誤判。

---

## 2. 數學模型與量化推導

### 2.1 底牆現價物理約束定理 (The Physical Constraint Theorem)
給定期權鏈履約價集合 $\mathcal{K} = \{K_1, K_2, \dots, K_N\}$ 及其對應的淨 GEX 曝險函數 $\text{GEX}(K)$。當前標的現貨價格為 $\text{Spot} > 0$。

定義合格支撐履約價子集 $\Omega_{\text{Support}}$ 必須嚴格滿足物理空間約束：
$$
\Omega_{\text{Support}} = \{K \in \mathcal{K} \mid K < \text{Spot} \land \text{GEX}(K) > 0\}
$$

支撐底牆的確定依據以下兩階段判定：
1. **極值檢索**：
   若 $\Omega_{\text{Support}} \neq \emptyset$，則最大正 Gamma 支撐候選履約價 $K^*$ 為：
   $$
   K^* = \operatorname{argmax}_{K \in \Omega_{\text{Support}}} \big(\text{GEX}(K)\big)
   $$
2. **深度有效性驗證**：
   $$
   \text{Support Wall} =
   \begin{cases}
   K^*, & \text{若 } \Omega_{\text{Support}} \neq \emptyset \land \text{GEX}(K^*) \ge \text{GEX\_THIN\_WALL\_THRESHOLD} \\
   0.0, & \text{若 } \Omega_{\text{Support}} = \emptyset \lor \text{GEX}(K^*) < \text{GEX\_THIN\_WALL\_THRESHOLD}
   \end{cases}
   $$
   其中 $\text{GEX\_THIN\_WALL\_THRESHOLD} = 500,000$ 美元。

**推論**：若標的價格持續下殺，跌破所有現價下方的正 GEX 峰值，則 $\Omega_{\text{Support}} = \emptyset$。此時系統強制返回 $\text{Support Wall} = 0.0$，代表下方無任何有效做市商防護底牆，絕不向現價上方借取 Call Wall 作為替代。

### 2.2 阻力牆帶正負號距離判定
傳統邏輯往往默認 Call Wall 必然在現價上方。當價格突破或貫穿 Call Wall 時，若僅計算絕對值距離，會誤判為「阻力空間無限大」。

系統採用帶正負號的相對距離公式：
$$
\Delta_{\text{CallWall}} = \frac{\text{CallWall} - \text{Spot}}{\text{Spot}}
$$
- 當 $\Delta_{\text{CallWall}} < \text{Threshold}_{\text{dynamic}} = \max\big(2.2 \times \text{Risk}_{\text{actual}},\ 1.5 \times \text{ATR}_{1D\_pct},\ 0.035\big)$ 時（門檻自固定 $5\%$ 升級為動態自適應波動率門檻，完整推導見 [`../strategies/06_dynamic_adaptive_room_threshold.md`](../strategies/06_dynamic_adaptive_room_threshold.md)）：
  - 若 $\Delta_{\text{CallWall}} \in [0, 0.05)$：上方空間過窄，盈虧比不足。
  - 若 $\Delta_{\text{CallWall}} \le 0$：現價已觸及或跌破 Call Wall（即現價 $\ge$ Call Wall），做市商阻尼與滯留拋售壓制依然存在，此負值明確表示「空間耗竭且壓制沉重」，判定空間不足拒絕進場。

### 2.2.1 阻力頂牆鏡像定理 (Resistance Wall Mirror Theorem)

做空系統需要的是現價**上方**的壓制頂牆，其物理約束與支撐底牆完整鏡像：

$$\text{ResistanceWall} = \underset{K > \text{Spot}}{\arg\max}\ \text{NetGEX}(K), \qquad \text{NetGEX}(K) > 0$$

物理意義同樣對稱：做市商在該履約價持有大量正 Gamma，價格漲上去時必須賣出對沖形成天花板；正如支撐牆處他們必須買進對沖而形成地板。牆體厚度沿用同一套 $\text{GEX} \ge 500{,}000$ 薄紙牆門檻。

⚠️ 此掃描**刻意不重用** `_scan_gex_walls()` 既有的 `resistance_wall` 回傳值：那一路分支走的是 `classify_gex_wall(...) == "RESISTANCE_CALL_WALL"`（針對重倉價外 Call 的分類），且**沒有** $K > \text{Spot}$ 的物理約束，語意與本定理不同；改動它會連帶影響 `anti_washout.py` 的 `_correct_wall_topology`，故另立函式 `_scan_resistance_wall_above_spot()`。

### 2.2.2 牆體現價動態重錨 (Dynamic Wall Re-anchoring)

期權未平倉量快取每交易日僅更新一次（隔夜），而現價在盤前與盤中連續移動。因此**快取中的牆體隨時可能失效**：現價跌穿 Put Wall、或漲過 Call Wall。此時該牆體既不再提供物理防護，也不該被當成有效數據渲染或餵進風控計算。

設 $\epsilon = 10^{-4}$ 為平值判定容差。牆體有效性判定與重錨規則：

$$
\text{PutWall}_{\text{eff}} =
\begin{cases}
\text{PutWall}_{\text{cache}}, & \text{若 } \text{PutWall}_{\text{cache}} < \text{Spot} - \epsilon \\[4pt]
\underset{K < \text{Spot}}{\arg\max}\ \text{NetGEX}(K), & \text{否則，且下方存在合格正 GEX 峰值} \\[4pt]
0.0, & \text{否則}
\end{cases}
$$

$$
\text{CallWall}_{\text{eff}} =
\begin{cases}
\text{CallWall}_{\text{cache}}, & \text{若 } \text{CallWall}_{\text{cache}} > \text{Spot} + \epsilon \\[4pt]
\underset{K > \text{Spot}}{\arg\max}\ \text{NetGEX}(K), & \text{否則，且上方存在合格正 GEX 峰值} \\[4pt]
0.0, & \text{否則}
\end{cases}
$$

三項關鍵語意：

1. **平值（$|K - \text{Spot}| \le \epsilon$）一律排除**。牆體恰落在現價上時緩衝為 $0.00\%$，在物理上不構成支撐或阻力；把它算成有效牆體會讓下游把 $0.00\%$ 的牆距當成真實數據渲染。此容差同時消除浮點誤差使 ATM 巨額 GEX 在兩側候選池之間來回翻轉的不確定性。
2. **重錨不成功時歸 $0.0$，絕不向另一側借牆**——沿用 §2.1 的推論。
3. **重錨是風控必要條件，不只是顯示修正**。失效底牆會讓動態空間門檻的停損推導落入拓撲逆轉 fallback（$\text{Stop} = \text{Spot} - 2.0 \times \text{ATR}_{15m}$），使 $\text{Risk}_{\text{actual}}$ 退化成與真實支撐位置完全脫鉤的固定 ATR 代理而**系統性低估**風險。數值範例：現價 $\$100$、失效底牆 $\$102$、次一道真實支撐 $\$90$、$\text{ATR}_{15m} = 1.0$ 時，代理值給出 $\text{Risk} = 2.0\%$（門檻 $4.4\%$），重錨後為 $\text{Risk} = 10.5\%$（門檻 $23.1\%$）——相差逾五倍。

### 2.3 拓撲逆轉修復公式 (Topology Inversion Correction)
在異常期權結構或資料源偶發翻轉時，若偵測到 $\text{Put Wall} > \text{Call Wall}$，系統啟動拓撲逆轉修復：
$$
\text{Anchor Base} = \min(\text{Put Wall}, \; \text{Call Wall})
$$
$$
\text{Effective Resistance Wall} = \max(\text{Put Wall}, \; \text{Call Wall})
$$
確保較低者歸位為防守底牆，較高者歸位為天花板。

---

## 3. 決策邏輯與狀態機 / 流程圖

```mermaid
flowchart TD
    Start([呼叫 _scan_gex_walls 進行牆體掃描]) --> InputCheck{現價 Spot > 0?}

    InputCheck -- 否 --> Unconstrained[退回不設限的全鏈掃描]
    InputCheck -- 是 --> FilterSupport["強制物理約束過濾:<br/>選取所有 Strike < Spot 且 GEX > 0 之履約價"]

    FilterSupport --> CheckEmpty{合格集合是否為空?}
    CheckEmpty -- 是 (下方無正 GEX 峰值) --> WallZero["Support Wall = 0.0<br/>Support GEX = 0.0"]

    CheckEmpty -- 否 --> FindArgMax[找出下方最大正 GEX 履約價 Strike*]
    FindArgMax --> CheckThreshold{GEX Strike* >= 500,000?}

    CheckThreshold -- 否 (屬於薄紙牆) --> WallZero
    CheckThreshold -- 是 --> WallValid["Support Wall = Strike*<br/>Support GEX = GEX Strike*"]

    WallZero --> Out([輸出: 正 Gamma 支撐底牆判定完畢])
    WallValid --> Out
```

---

## 4. 關鍵具名常數與物理約束

| 常數名稱 | 數值 / 門檻 | 物理 / 代碼約束 | 程式碼檔案路徑 |
| :--- | :--- | :--- | :--- |
| `GEX_THIN_WALL_THRESHOLD` | `500,000.0` | 支撐底牆有效性之最低 GEX 深度門檻 | `nexus_core/market_analysis/index_microstructure.py` |
| `thin_wall_threshold()` / `GEX_WALL_MIN_DEPTH_RATIO` | `max(500k, 1e-5×ADV×100)` | `/x` PutWall 紙牆判定門檻（PRE_CALIBRATION／僅呈現）；ADV 與雷達同源 | `nexus_core/market_analysis/gex_wall_depth.py` |
| `_LEGACY_BUFFER_MAX_PCT` | `0.05` ($5\%$) | ATR 兩項皆缺時退回的舊版單邊上限（降級路徑） | `nexus_core/market_analysis/room_threshold.py` |
| `_ROOM_RISK_MULTIPLIER` / `_ROOM_ATR_1D_MULTIPLIER` / `_ROOM_ABSOLUTE_FLOOR_PCT` | `2.2` / `1.5` / `0.035` | 帶正負號 Call Wall 空間率的動態門檻三項；取代退役的 `_ENTRY_ASYMMETRIC_ROOM_PCT` 固定 $5\%$ | `nexus_core/market_analysis/room_threshold.py` |
| `_BUFFER_MULTIPLIERS` | `RIGHT/SHORT: (2.5, 1.8)`, `LEFT: (1.0, 1.2)` | 牆體緩衝雙邊界倍率；取代退役的固定 $5\%$ 上限 | `nexus_core/market_analysis/room_threshold.py` |

---

## 5. 邊界條件、風控熔斷與例外處理

1. **現價缺失或無效時的回退機制**：
   若呼叫端傳入 $\text{Spot} \le 0$（例如極早期尚未取得最新報價），代碼自動退回不設限的全鏈掃描，以維持舊有組件的向後相容性。但只要在實時交易與進場檢核路徑中，現價皆保證大於零，強制啟用 $K < \text{Spot}$ 約束。
2. **多個相同正 GEX 峰值之唯一性選取**：
   若現價下方存在多個相同數值的正 GEX 峰值，Python 內建的列表推導與 `max` 函式將按排序穩定返回，確保演算法執行的確定性（Deterministic）。
3. **Call Wall 穿透後的狀態標記**：
   當現價突破 Call Wall 時，系統不會將阻力標記為「無阻力」，而是透過 $\Delta_{\text{CallWall}} \le 0$ 觸發 TP2 獲利了結，同時在進場端關閉買進權限，防範高位滯留風險。
4. **空候選集的缺失 sentinel 為 $0.0$**：
   邊緣爬蟲 (`nexus_edge_scraper/gex_scraper.py`) 在某一側無任何合格候選履約價時回傳 $0.0$，**不回傳現價**。回傳現價與「確實存在一道牆且恰落在現價上」在數值上無法區分，會讓下游把 $0.00\%$ 牆距渲染成真實數據；$0.0$ 與該檔硬失敗時的 `FALLBACK_GEX` 共用同一個「缺失」語意，而 `nexus_core` 全部消費端皆以 `> 0` 為閘門。
5. **重錨失敗時的強制揭露**：
   重錨歸 $0.0$ 後，動態空間門檻的 $\text{Risk}$ 項會被自 $\max()$ 中剔除並標記 `is_degraded`。分析中心的 GEX 空間欄位**一律**輸出該降級原因，不限於「判定不利」時——空間充足的結論若建立在降級門檻上，靜默通過等於讓使用者誤以為那是完整數據下的判定（見 [`../strategies/06_dynamic_adaptive_room_threshold.md`](../strategies/06_dynamic_adaptive_room_threshold.md) §5）。

6. **CallWall 重錨失敗 = 負 Gamma 真空（呈現層）**：
   現價已突破 edge 回傳的 CallWall、且 `_scan_resistance_wall_above_spot()` 在現價上方找不到任何通過薄牆門檻的正淨 GEX 節點時，代表上方全為負 Gamma。分析中心改顯示「上方無正 Gamma 牆（負 Gamma 真空）」並註明原 CallWall 已被突破，不再印出低於現價的舊牆加「數據異常」——那不是資料錯誤，是市場狀態。
   **深度驗證（呈現層）**：面板最終採用的 CallWall（edge 給的或重錨得到的）都須通過「深度 $\ge \max(\text{thin\_wall\_threshold(ADV)},\ 1\% \times \text{profile 最大正淨 GEX})$」（`is_wall_depth_sufficient()`，常數 `CALLWALL_MIN_PEAK_RATIO`，PRE_CALIBRATION）。相對項是因為 ADV 未注入時絕對下限 500K 擋不住遠端薄牆（2026-10-16 VOO：790 深度 2.04e6 對 710 的 3.04e8 被重錨選中）。edge 牆未通過先嘗試重錨，重錨結果亦須通過；都無有效牆即走真空區塊，並可附「（$X 深度不足已略過）」。履約價不在 profile（深度未知）或淨 GEX $\le 0$ 者不判定、維持原行為。距現價空間／貼牆／盈虧比一律不得使用被拒價位。僅限呈現層，`_scan_resistance_wall_above_spot()` 與做空進場閘門不動。
7. **PutWall 與淨 GEX 不同源的揭露（呈現層）**：
   edge 的 PutWall 定義為 $\arg\max_{K<\text{Spot}} \text{PutGamma}(K)$（**只看 Put 端**），熱力圖與 `_scan_gex_walls()` 使用的是**淨** GEX。當 PutWall 履約價的淨 GEX $< 0$ 時，做市商在該處需跟著賣現貨避險（助跌），分析中心會揭露此矛盾，並另列 `_scan_gex_walls()` 的「淨 GEX 最大支撐」（該支撐較 PutWall 更貼近現價時亦列出；它取的是現價下方淨 GEX **最大**且通過薄牆門檻的履約價，不是最近的一道）；（2026-12 起 `/x` 已無獨立停損行：上下檔區塊刪除，失效線／加速線改由第 8 點的熱力圖列內標示；以下為舊版呈現，閘門語意不變。）PutWall 落在淨 GEX 助跌區或紙牆時，`/x` 的停損行改以「參考失效線（淨 GEX 最大支撐 − 0.5×ATR₁₅ₘ）」為**主行**，原本的結構失效線（`compute_reference_stop()`，PutWall − 0.5×ATR₁₅ₘ）降為次行「PutWall 失效線」（PutWall 行已帶〔助跌區／紙牆〕標籤，不再另加說明行）；`/x` GEX 區塊自 2026-11 起不再印盈虧比或進場判定（見 [`../strategies/06_dynamic_adaptive_room_threshold.md`](../strategies/06_dynamic_adaptive_room_threshold.md) §5 第 8 點）。⚠️ 這是**僅限呈現層**的揭露：所有進場／停損閘門仍以 edge PutWall 為準，統一定義需先經 `calibration` 比對，避免 edge `gex_snapshot_history` 的校準序列在中途改變語意。

   **CallWall 淨 GEX < 0 對稱處理（呈現層）**：CallWall 履約價淨 GEX 已知且 $< 0$（edge 以 Call 端 Gamma 選牆）時，行內嵌〔淨GEX …，突破轉助漲區〕（Flip 位於 CallWall 上方時附「；Flip $X」，表示正 Gamma 阻尼自該處起）、區塊標頭改「⚠️ 上檔助漲」並省略「深度」行；該牆不再用於「貼牆壓制」標示、📌 體制結論的「上檔壓制突破」與擠壓進場「封頂」，封頂價改取 Gamma Flip（現價之上才採用，否則不封頂）；2026-12 起熱力圖的 CallWall 列對淨 GEX < 0 的牆改標 `CallWall 助漲`，貼牆時標 `CallWall (±x%，貼牆壓制)`，原「📌 釘住效應」與「📌 貼牆」文案已由第 8 點的 Pin Magnet 與 📌 體制結論取代。淨 GEX 未知或為正者行為不變。僅呈現層，`_scan_resistance_wall_above_spot()` 與所有閘門不動。

   PutWall 為助跌區時，區塊標頭由「🛡️ 下檔支撐」改為「⚠️ 下檔助跌」（等長、不增字數）；PutWall 行內〔淨GEX …，實為助跌區〕維持不變。

   **PutWall 真偽三分類（呈現層，PR fix/x-panel-wall-integrity）**：以 PutWall 履約價的淨 GEX（`gex_profile` 以 float 正規化查表，`"370"` 與 `"370.0"` 等價；PutWall 履約價不在 profile 時淨 GEX 視為**未知**，不分類、Kelly「牆淨GEX」顯示 `—`，不讀成 $0$；同一履約價有多個鍵時依 `str(float)` 鍵 > float 物件鍵 > 其他鍵取值並去重）分為：助跌區（淨值 $< 0$）、紙牆（$0 \le$ 淨值 $<$ `thin_wall_threshold(adv_dollar_20d)`）、實牆（其餘）。助跌區與紙牆都視為 `put_wall_weak`：PutWall 行內嵌〔淨GEX …，實為助跌區〕或〔紙牆：淨GEX … < 門檻 …〕，並列「淨 GEX 最大支撐」與參考失效線，Kelly 賣方前提的「牆淨GEX」亦改為 `put_wall_weak` 時 ❌。薄牆門檻的 ADV 由 `/x`（`symbol_deep_dive.py`）以 `avg_vol_20d × 現價` 淺拷貝注入 `gex_profile_data["adv_dollar_20d"]`，與雷達（`radar_data.py`）同源；因此 `/x` 的「進場檢核」按鈕（`classify_dynamic_regime`）也改吃帶 ADV 的 profile，與正式引擎 `entry_advisor` 對齊，閘門定義未變。**閘門、`compute_reference_stop()`、edge PutWall 一律不動**；前向重建公式見 [`../architecture/05_calibration_harness_and_forward_collection.md`](../architecture/05_calibration_harness_and_forward_collection.md)（`put_wall_gex < thin_wall_threshold(adv_dollar_20d)` 為紙牆，`< 0` 為助跌）。

   **同一三分類在雷達、心跳與 CRO 洞察的套用（呈現層）**：自選雷達的「逼近 PutWall」洞察、30 分鐘心跳 embed 的 PutWall 厚薄標籤（`[助跌]`／`[薄]`／`[厚]`）、`InsightsEngine.generate_cro_insight()` 的薄牆判定，以及雷達表格的 `tactical_adv`，一律依 `classify_putwall_gex()` 分類：淨 GEX $< 0$ 為助跌區（洞察改述「淨 GEX 為負，屬助跌區而非承接支撐」，CRO 標籤為「⚠️ PutWall 助跌區(淨GEX為負)」），只有 $0 \le$ 淨值 $<$ 門檻才稱紙牆，不再以 `abs()` 把負值誤讀成紙牆或漏標。2026-10-21 校準顯示淨 GEX $< 0$ 與 $\ge 0$ 的 5 日守住率無差異，因此文字**不宣稱會破位**，只是不再稱其為強支撐。閘門、部位與引擎決策不動。

   停損墊片（0.5×ATR₁₅ₘ 是否被日線牆掃穿）另有校準，見 [`../architecture/05_calibration_harness_and_forward_collection.md`](../architecture/05_calibration_harness_and_forward_collection.md) §5.13「停損墊片比較」。

   **後續觀察事項（PutWall 定義是否統一為淨 GEX，決定前不得改動閘門）**：
   目前進場、停損與 Regime 分類讀的都是 edge 的 Put 端 PutWall（`regime_classifier.py`、`left_side_entry.py`、`short_side_entry.py`、`dynamic_rollover/_shared.py`、`anti_washout.py`、`portfolio_monitor.py`、`intraday_pipeline/`）。候選方案是讓 edge 改輸出「現價下方、通過 `thin_wall_threshold()` 的**最近**淨 GEX 正牆」（`_scan_gex_walls()` 取的是淨 GEX 最大，兩者不同，報表分開比較）。需要依序完成：
   - **擴充 `micro-report`**：它已讀取 edge 的 `put_wall` 與 `support_wall_from_profile()`（現價下方淨 GEX **最大**正值），還要再加第三種定義「淨 GEX 最近強牆」，三者以同一個 5 交易日觀察期標註守住率並並列比較；另外統計 edge PutWall 處淨 GEX $< 0$ 的比例，量化這個矛盾實際多常發生。**已完成**：`micro-report` 的「支撐定義比較」以 `support_definitions()` 並列四種定義——`edge_PutWall`、`淨GEX最大`（無門檻）、`淨GEX最大_過薄牆門檻`（＝`_scan_gex_walls()`）、`淨GEX最近強牆`（候選）——各自輸出 tested 率、距現價中位數、守住率與依日期叢集 bootstrap 的 95% CI（2000 次、seed 7），並自動套用下方判讀準則；「PutWall處淨GEX」輸出淨 GEX $< 0$ 比例及兩組各自的守住率。門檻與 PutWall 處淨 GEX 一律在報表執行時由快照的 `net_profile`（edge `gex_profile`）以現行 `thin_wall_threshold()` 重算；舊版 `micro-snapshot` 快照沒有剖面，只能比較前兩種定義。
     *2026-10-02 首跑（edge 歷史 11 個交易日、6 天走完觀察期，樣本不足、不判讀）*：PutWall 處淨 GEX $< 0$ 占 67%（288/430），但兩組守住率無差異（57% vs 51%，CI 重疊）；守住率 edge_PutWall 55%、淨GEX最大 46%、淨GEX最近強牆 31%（距現價中位數 0.73%，tested 率 83%）——初步跡象與「改用最近淨 GEX 牆」的假設相反。
   - **production 前向驗證**：以正式環境 DB 快照跑 `calibration forward-report`，把 `ENTRY_*` 紀錄依 `features_json.put_wall_gex < 0` 與否分組，比較逆向先觸及率。
   - **判讀準則**：可標註日期 $\ge 20$ 個、每種定義至少 30 次 tested 後才判讀。淨 GEX 定義的守住率須顯著高於 edge PutWall（bootstrap CI 不重疊）才改；否則維持現行定義，只保留呈現層揭露。
   - **切換時的連帶工作**：edge `gex_snapshot_history.put_wall` 的語意會在改版日中途改變，必須在 [`../architecture/05_calibration_harness_and_forward_collection.md`](../architecture/05_calibration_harness_and_forward_collection.md) §5.13 記錄改版日期，`micro-report` 也要依日期分段，或一律由 `gex_profile` 重算；`GEX_WALL_MIN_DEPTH_RATIO`（見 [`01_gex_topology_and_walls.md`](01_gex_topology_and_walls.md) §5 第 4 點）要以新定義重新確認。


8. **/x Pin Magnet、失效／加速線與熱力圖錨定（2026-12 起，呈現層）**：`/x` 的 GEX 欄位（`🧲 GEX 結構與體制`）由 `market_analysis/gex_pin_structure.py`（純計算）與 `cogs/embed_builders/_x_gex_render.py`（渲染）組成，取代原本的上下檔樹狀區塊與「釘住 = CallWall」寫法。所有門檻為具名常數，標 `PRE_CALIBRATION／僅呈現`，**不改任何進場／停損閘門、`compute_reference_stop()` 與 edge PutWall**。
   - **帶號價差**：全表距離一律 $(\text{target}-\text{spot})/\text{spot}$（`signed_pct()`／`fmt_signed_pct()`，強制帶號），分母為面板統一現價（見 [`../valuation_pricing/02_expected_move_and_max_pain.md`](../valuation_pricing/02_expected_move_and_max_pain.md) §5.7）。
   - **Pin Magnet**（`find_pin_magnet(profile, spot, atr_1d)`）：$[\text{Spot}-\text{ATR}_{1D},\ \text{Spot}+\text{ATR}_{1D}]$ 內**淨 GEX $> 0$ 且最大**的履約價（同值取離現價較近者）。ATR₁D 無效（`is_valid_daily_atr()` 排除 $0.01$ 佔位值）、現價無效或帶內沒有正 GEX 時回 `None`——**無推薦**：不補預設履約價、不退回 CallWall 或現價 $1\%$ 帶，📌 句不印「釘住」，ℹ️ 折疊列標 `釘住目標 (ATR₁D 缺)`／`釘住目標 (±1×ATR₁D 內無正 GEX)`。磁鐵與 CallWall 是兩個獨立概念：CallWall 只代表上檔壓制天花板。
   - **失效線**（`support_failure_line(K, ATR₁₅ₘ)`）：$K - 0.5 \times \text{ATR}_{15m}$（沿用 `room_threshold._ROOM_STOP_ATR_15M_MULTIPLIER`）。僅在該履約價**自己的** GEX $> 0$、$K <$ 現價、且距現價 $< 2\%$（`SUPPORT_FAILURE_MAX_DIST_PCT`）時印；ATR₁₅ₘ 由 `resolve_atr_15m()` 解析：真實 15m ATR 優先，缺值時以日線 ATR 折算（$\text{ATR}_{1D}/\sqrt{26}$），兩者皆無效才不印（「關鍵錨點」行的 `ATR₁₅ₘ` 只顯示真實值）。
   - **加速線**（`putwall_acceleration_line(K, ATR₁D)`）：$K - 0.25 \times \text{ATR}_{1D}$（沿用 `room_threshold._DAILY_NOISE_STOP_ATR_1D_MULT`）。僅限 **PutWall** 列，且該履約價自己的 GEX $< 0$、距現價 $> 3\%$（`PUTWALL_ACCEL_MIN_DIST_PCT`）時印，語意是「跌破後做市商順勢賣出、下跌加速」；與失效線互斥，由 `level_line(strike, strike_gex, spot, …, is_put_wall)` 單一入口決定「失效／加速／無線」。呼叫端必須傳**該履約價自己的 GEX**，不是面板總淨 GEX（總淨 GEX 只用於欄位標題 `render_gex_field_name()`）。
   - **熱力圖列選取**（`select_heatmap_strikes()`）：錨點必收——CallWall、最大磁鐵、現價所在履約價（`spot_strike()`：距現價 $< 1\%$ 的最近履約價，`SPOT_STRIKE_MAX_DIST_PCT`）、Gamma Flip、PutWall；其餘在錨點價格範圍內依 $|\text{GEX}|$ 由大到小補位，總列數 $6$–$8$（`HEATMAP_MIN_ROWS`／`HEATMAP_MAX_ROWS`），非錨點 $|\text{GEX}|$ 低於已選列最大值的 $0.2$ 倍（`HEATMAP_NOISE_RATIO`）視為雜訊略過，不足 6 列才放寬補足。現價不在任何履約價上時補一列虛擬「📍 現價（非履約價）」並由高到低依價格插入；為守住 8 列上限，先丟 $|\text{GEX}|$ 最小的非錨點。長條沿用 `int(|v|/max|v| × 10)`，每列的 GEX 數值是該履約價自己的值（Flip 列也一樣，不借用總淨 GEX）。Flip 為雜訊交叉時標 `Flip ({帶號%}｜雜訊，濾噪 $X)`（無濾噪值寫「無」）。
   - **📌 體制結論**（`render_regime_conclusion()`）：淨 GEX $> 50{,}000$（`GEX_NEUTRAL_ABS`，PRE_CALIBRATION）為正 Gamma——有磁鐵印「釘住 $K 區間震盪為主」，CallWall 有效且非助漲、不等於磁鐵時接「，上檔 $X 壓制突破」，無磁鐵只印 `Long Gamma`；淨 GEX $< -50{,}000$ 印「負 Gamma 體制，波動易擴散」，有磁鐵加「；磁鐵 $K 釘住效力弱」；其餘為「中性 Gamma」。句尾依序接最近週選與月線痛點（含帶號 %）與結算日引力／重心轉移短註；CallWall 全數無效或真空時加 `上方無正 Gamma 牆`。

---

## 6. 核心程式碼檔案路徑關聯

- `nexus_core/market_analysis/dynamic_rollover/structural_signals.py`：
  - 核心實作函式：`_scan_gex_walls()`（第 67–151 行）
  - 錨點解析與拓撲修復：`_resolve_canonical_anchor_base()`（第 38–65 行）
- `nexus_core/market_analysis/dynamic_rollover/opportunity_cost.py`：僅剩共用條件五閘門與 EV 代理目標挑選，已無 PutWall 進場邏輯（右側條件二／三已退役）
- `nexus_core/market_analysis/index_microstructure.py`：`classify_gex_wall()`, `GEX_THIN_WALL_THRESHOLD`
- `nexus_core/market_analysis/dynamic_rollover/anti_washout.py`：`_correct_wall_topology()`
- `nexus_core/market_analysis/dynamic_rollover/_shared.py`：`resolve_room_threshold_inputs()` 的 `target_spot` 物理約束校驗（§2.2.2 的 Put Wall 重錨在進場鐵律側的唯一入口；左側條件三經此路徑，做空側刻意不經過——其停損牆在現價上方）
- `nexus_core/market_analysis/dynamic_rollover/short_side_entry.py`：`_find_next_negative_gex_peak()`（破位追空次級節點，同樣套用 $\epsilon$ 平值排除）
- `nexus_core/cogs/embed_builders/portfolio_embeds.py`：分析中心 GEX Profile 欄位的雙側重錨渲染與 `(動態重錨)` 標記（不再消費公式 A／B）
- `nexus_core/market_analysis/gex_pin_structure.py`：`find_pin_magnet()`、`support_failure_line()`、`putwall_acceleration_line()`、`level_line()`、`spot_strike()`、`select_heatmap_strikes()`、`signed_pct()`、`fmt_signed_pct()`（/x 純計算 leaf）
- `nexus_core/cogs/embed_builders/_x_gex_render.py`：`render_gex_field_name()`、`render_gex_rows()`、`render_regime_conclusion()`（/x 熱力圖與 📌 體制結論渲染）
- `nexus_edge_scraper/gex_scraper.py`：`scrape_symbol_gex_core()` 的兩側候選池 $\epsilon$ 平值排除與 $0.0$ 缺失 sentinel
