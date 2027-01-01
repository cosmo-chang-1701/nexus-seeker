# 宏觀逃頂推演矩陣與流動性退潮防禦規格書

---

## 1. 核心哲學與適用市場環境

### 1.1 核心哲學
在現代美股選擇權市場中，做市商（Market Makers）的流動性供應與 Gamma 曝險水位，根本性地受到總體經濟貨幣政策與資金利率定價的制約。傳統技術分析的擇時指標（例如均線死叉或超買振盪器指標）屬於落後指標，當個股價格確認向下破位時，做市商往往早已因流動性退潮而撤除流動性買單，引發買賣價差（Bid-Ask Spread）擴大與滑價衝擊。

Nexus Seeker 確立**「宏觀流動性狀態引導風險判讀，微觀微結構確認踩踏臨界」**之核心哲學，建構兩套互為表裡的宏觀防禦引擎：
1. **即時流動性狀態矩陣（Escape Window Regime Matrix，函式名 `evaluate_escape_window_regime` 沿用）**：監控 FOMC 聯準會利率期貨、通膨/能源（CPI/WTI）、VIX 期限結構與大盤 Net GEX，輸出流動性狀態（收縮／寬鬆／均衡）。系統採 Buy & Hold 為主、以顧問角色提示風險，不再產生任何轉倉／防禦窗口的平移天數，使用者自訂的「逃頂窗口」已退役（見 §2.8）。
2. **五因子複合逃頂評分階梯（Macro Top-Escape Score）**：疊加極端市場情緒（CNN Fear & Greed 指數）與使用者衛星持倉的亢奮廣度（Euphoria Breadth），形成多頭極致過熱的領先量化預警階梯，依 WATCH／ELEVATED／CRITICAL 三級分別聯動動態轉倉引擎之情境 6（Scenario 6）採取動作——一律建議買保護性 Put 保留上檔，不減碼（見 §2.5）。

### 1.2 適用市場環境與制度角色
- **牛市末期極度亢奮**：當市場指數屢創新高、零售情緒陷入極度貪婪，但利率期貨已悄然隱含鷹派緊縮、或 VIX 期限結構出現倒掛時，流動性狀態轉為收縮，逃頂評分同步抬升。
- **降息預期落空與流動性再定價**：在 FOMC 會議前夕，若利率定價發生劇烈階梯位移，流動性狀態轉為收縮，逃頂評分抬升時僅建議 SPY 保護性 Put（情境 6），不減碼。
- **大盤負 Gamma 踩踏加速區間**：當大盤微觀結構跌入負 Gamma 區間時，做市商將由「逢低買進逆向穩定」轉為「順向追殺放量對沖」，流動性狀態與逃頂評分皆計入緊縮。

---

## 2. 數學模型與量化推導

### 2.1 CME 30 天聯邦基金期貨 (ZQ) 官方階梯定價反推模型
聯邦公開市場委員會（FOMC）利率決策定價由芝加哥商業交易所（CBOT）30 天期聯邦基金期貨合約（合約代號格式 `ZQ{MonthCode}{YearSuffix}.CBT`）即時反推。

期貨報價 $P_{ZQ}$ 反映該月份隔夜有效聯邦基金利率（EFFR）的日曆日算術平均值：
$$\bar{R} = 100.0 - P_{ZQ}$$

設當前目標 FOMC 會議月份的總日曆天數為 $N$。會議召開於該月第 $d_{prior}$ 天，則會議前維持舊利率 $R_1$ 之天數為 $d_{prior}$ 天，會議後新基準利率 $R_2$ 之生效天數為：
$$d_{post} = \max(1, N - d_{prior})$$

會議月份取自 `fomc_schedule` 中第一個不早於今天的**決議日**（兩日會議的第二天，依 [Fed 官方日程](https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm) 逐年維護，目前涵蓋至 2028-01-26）。日程用盡時直接拋錯轉備援，不推估日期——錯一週就會錨錯合約月份（2026-10 曾把 10/28 寫成 11/04）。

$R_1$／$R_2$ 的錨定依 CME 慣例分兩種：
- **(a) 前一月份無會議**：前月合約均價即進入會議月時的利率，$R_1 = 100.0 - P_{prior}$，再以下式反推 $R_2$。
- **(b) 前一月份本身有會議、且次月無會議**：前月均價混合了會前與會後利率，不能當 $R_1$；改以次月合約均價作為會後利率 $R_2 = 100.0 - P_{post}$，反推 $R_1 = (N \cdot \bar{R} - d_{post} \cdot R_2) / d_{prior}$。例：2026-10-28 會議的前月 9 月有 9/16 會議，必須走 (b)；誤用 9 月合約會算出 +570% 加息。

相鄰合約報價皆缺時，$R_1$ 預設錨為 NY Fed 公布的實際 EFFR（`markets.newyorkfed.org/api/rates/unsecured/effr/last/1.json`，`httpx` 逾時 10 秒）；`current_target` 同樣取自該回應的 `targetRateFrom`／`targetRateTo`（格式 `3.75%-4.00%`），抓不到則為空字串。不再以 13 週國庫券（`^IRX`）推算——其殖利率會偏離目標區間約 20bp，曾使 $R_1$ 高估一檔、誤判降息 2 碼+。相鄰合約與 EFFR **皆缺**時直接拋錯、不輸出 ZQ 結果，轉入備援路徑，不以任何常數猜 $R_1$。

回傳另含 `effr`（可為 null）；當 EFFR 與合約反推的 $R_1$ 相差超過 10bp 時，記 warning 並附 `anchor_gap_bp`（$R_1 - \text{EFFR}$，bp，四捨五入到 0.1），機率算法不變。

根據日曆加權平均等式：
$$N \cdot \bar{R} = d_{prior} \cdot R_1 + d_{post} \cdot R_2$$

推導出會議後隱含目標利率 $R_2$ 與利率變動預期 $\Delta R$：
$$R_2 = \frac{N \cdot \bar{R} - d_{prior} \cdot R_1}{d_{post}}$$
$$\Delta R = R_2 - R_1$$

以聯準會標準 25 個基點（25 bp = 0.25%）為一階梯單位，進行多桶階梯分解（Ladder Decomposition）：
$$\text{steps} = \frac{|\Delta R|}{0.25}$$
$$\text{floor\_steps} = \lfloor \text{steps} \rfloor$$
$$\text{frac\_pct} = \operatorname{round}\left( (\text{steps} - \text{floor\_steps}) \times 100.0, 1 \right)$$
$$\text{ladder\_saturated} = (\text{floor\_steps} \ge 1)$$

在降息情境（$\Delta R < 0$）下的離散機率分佈推導如下：
$$P_{\text{cut}} = \begin{cases} \text{frac\_pct} & \text{floor\_steps} = 0 \\ 100.0 & \text{floor\_steps} \ge 1 \end{cases}$$
$$P_{\text{cut\_25}} = \begin{cases} \text{frac\_pct} & \text{floor\_steps} = 0 \\ 100.0 - \text{frac\_pct} & \text{floor\_steps} = 1 \\ 0.0 & \text{floor\_steps} \ge 2 \end{cases}$$
$$P_{\text{cut\_50}} = \begin{cases} 0.0 & \text{floor\_steps} = 0 \\ \text{frac\_pct} & \text{floor\_steps} = 1 \\ 100.0 & \text{floor\_steps} \ge 2 \end{cases}$$
$$P_{\text{maintain}} = 100.0 - P_{\text{cut}}$$

在升息情境（$\Delta R \ge 0$）下的機率分佈採對稱推導。

### 2.2 鷹派傾向純量壓縮分數 (Hawkish Intensity Probability)
為了將離散的升息/降息百分比轉化為可納入全域風控矩陣的連續純量 $prob \in [0.05, 0.95]$，系統實施以下分段壓縮映射：
$$prob = \begin{cases}
\min\left(0.95, \frac{50.0 + P_{\text{hike}} / 2.0}{100.0}\right) & \text{若 } P_{\text{hike}} \ge 50.0 \lor (P_{\text{hike}} \ge 30.0 \land P_{\text{hike}} > P_{\text{cut}} \land P_{\text{hike}} > P_{\text{maintain}}) \\
\max\left(0.05, \frac{50.0 - P_{\text{cut}} / 2.0}{100.0}\right) & \text{若 } P_{\text{cut}} \ge 50.0 \lor (P_{\text{cut}} \ge 30.0 \land P_{\text{cut}} > P_{\text{hike}} \land P_{\text{cut}} > P_{\text{maintain}}) \\
\operatorname{clamp}\left(0.05, 0.95, \frac{50.0 + (P_{\text{hike}} - P_{\text{cut}}) / 2.0}{100.0}\right) & \text{其餘中性維持或分歧情境}
\end{cases}$$

### 2.3 四因子宏觀流動性狀態矩陣
`evaluate_escape_window_regime` 整合四項宏觀總經與微觀結構因子：
1. **因子 1：FedWatch 利率定價**
   $$\text{緊縮評分 } T_1 = \mathbb{I}(prob > 0.70), \quad \text{寬鬆評分 } E_1 = \mathbb{I}(prob \le 0.40)$$
2. **因子 2：通膨與原油衝擊 (CPI / WTI)**
   $$\text{緊縮評分 } T_2 = \mathbb{I}(cpi\_dev > 0.1 \lor wti > 85.0), \quad \text{寬鬆評分 } E_2 = \mathbb{I}(cpi\_dev \le 0.0 \land wti \le 80.0)$$
3. **因子 3：VIX 期限結構比例 (VTS Ratio)**
   $$VTS = \frac{VIX}{VIX3M}$$
   $$\text{緊縮評分 } T_3 = \mathbb{I}(VTS \ge 1.0), \quad \text{寬鬆評分 } E_3 = \mathbb{I}(VTS < 0.90)$$
4. **因子 4：大盤微觀結構 Net GEX 狀態**
   $$\text{緊縮評分 } T_4 = \mathbb{I}(is\_negative\_gamma = \text{True}), \quad \text{寬鬆評分 } E_4 = \mathbb{I}(is\_negative\_gamma = \text{False})$$

   `/market` 面板（`cogs/unified_terminal/utils.py`，列名「流動性狀態」）的 $is\_negative\_gamma$ 以 SPY 現價對 SPY Gamma Flip 判定；Flip 快取逾 3 天時傳入 `None`（面板仍顯示 Flip 並標示「N 天前快取・不納入判定」）。VTS 快取逾 3 天同樣視為 `None`，且面板 VTS 列顯示逾時效標示（§2.7）。

   **離群 Flip 同樣傳 `None` 或自癒**：Flip 相對現價落在大盤合理性區間外（高於現價 $> 20\%$ 或低於現價 $> 8\%$，`is_macro_gamma_flip_outlier`，規格見 [`../microstructure/03_gamma_flip_estimation.md`](../microstructure/03_gamma_flip_estimation.md) §2.2）時，面板先丟棄 KV 值並走自癒（重抓大盤端點，仍缺值或離群再以 SPY 個股期權鏈估算）；自癒成功即以新值判定，失敗才傳入 `None`。`get_market_regime()` 與 last-known-good 快取套用同一判定。上方容許 20% 是為了在崩跌（Flip 遠高於現價的真負 Gamma）時保留訊號。

**未知輸入不計分**：任一因子的輸入未知（`None`，例如 CPI 偏差未公布、WTI／VTS 抓取失敗、`is_negative_gamma` 因 Gamma Flip 缺值或大盤 GEX 快取逾 `MACRO_GEX_STALE_MAX_AGE_SECONDS`（3 天）而無法判定）時，該因子的 $T_i = E_i = 0$——不再以 $cpi\_dev = 0$、$wti = 75$、$VTS = 0.88$ 之類偏寬鬆的常數補值，否則「資料缺失」會被誤判為寬鬆。因子 2 只要任一已知值超標即計緊縮，必須 CPI 與 WTI 皆已知且平穩才計寬鬆；$prob$ 未知時 $prob > 0.70$ 與 $prob \le 0.40$ 皆不成立。

加總總緊縮分 $T = \sum_{i=1}^4 T_i$ 與總寬鬆分 $E = \sum_{i=1}^4 E_i$。流動性狀態（不再含任何天數位移）遵循：
$$\text{State} = \begin{cases}
\text{收縮} & \text{若 } T \ge 2 \lor (prob > 0.70 \land is\_negative\_gamma) \\
\text{寬鬆} & \text{若 } prob \le 0.40 \land E \ge 2 \land T = 0 \\
\text{均衡} & \text{其餘情況}
\end{cases}$$

函式回傳 `(tightening_score, easing_score, direction, tier_title, status_desc)`，`direction ∈ {"收縮","寬鬆","均衡"}`；舊版 `shift_days`（±5／8 天）與「前移／後推／維持」字樣已移除，`T`／`E` 計分與門檻完全不變。

**收縮歸因標籤**：收縮時狀態文字為「⚠️ 收縮 (標籤₁+標籤₂+…)」（寬鬆為「🟢 寬鬆擴張 (流動性擴張)」，均衡為「🟢 均衡」），每個計入 $T_i = 1$ 的因子各一個標籤，判定門檻與上方計分**完全相同**，因此標籤數恆等於 $T$，全數列出不截斷（$T \ge 3$ 時不會擠掉第三個因子）：

| 因子 | 計分條件 | 標籤 |
| :--- | :--- | :--- |
| $T_1$ | $prob > 0.70$ | 高利率 |
| $T_2$ | $cpi\_dev > 0.1$ 且 $wti > 85.0$ | 通膨油價雙升 |
| $T_2$ | 僅 $cpi\_dev > 0.1$ | 通膨升溫 |
| $T_2$ | 僅 $wti > 85.0$ | 高油價 |
| $T_3$ | $VTS \ge 1.0$ | 波動倒掛 |
| $T_4$ | $is\_negative\_gamma = \text{True}$ | 結構承壓 |

CPI 與 WTI 同屬因子 2，只占一個標籤。面板著色：含「收縮」為紅色，其餘（寬鬆、均衡）為綠色；`evaluate_escape_window_regime` 不會產生「未知／資料不足」文字。

### 2.4 五因子複合逃頂評分階梯 (Macro Top-Escape Score)
`evaluate_macro_top_escape_score` 計算逃頂綜合評分 $S_{esc} \in [0, 5]$，融合持倉端微觀過熱廣度：
$$S_{esc} = \mathbb{I}(VTS \ge 1.0) + \mathbb{I}(FearGreed \ge 75.0) + \mathbb{I}(prob > 0.70) + \mathbb{I}(is\_negative\_gamma) + \mathbb{I}(Ratio_{sat} \ge 0.50)$$

其中衛星持倉亢奮比例 $Ratio_{sat}$ 計算如下：
$$Ratio_{sat} = \frac{\sum_{k \in \text{Satellite}} \left[ \mathbb{I}(Spot_k \ge CallWall_k \lor \frac{|Spot_k - CallWall_k|}{CallWall_k} < 0.005) \lor \mathbb{I}(Skew_k < 0 \land SkewPct_k \le 20.0\%) \right]}{N_{\text{Satellite}}}$$

若使用者未持有任何衛星持倉，則該項傳入 `None`，不參與評分。$VTS$、$FearGreed$、$prob$、$is\_negative\_gamma$ 未知時同樣不計分並顯示「資料不足」（不補 $0.88$／$48$）；此時 $S_{esc}$ 只是下限，若已知分數為 $0$ 但把未知因子計入後可能落入更高分級，回傳 `UNKNOWN` 而非 `NORMAL`，讓以 `NORMAL` 為放行條件的閘門（例如 `PYRAMID_ADD`）fail-closed。分級判斷：
$$\text{Tier} = \begin{cases}
\text{CRITICAL (🚨🚨 逃頂確認)} & S_{esc} \ge 3 \\
\text{ELEVATED (🚨 逃頂警戒)} & S_{esc} = 2 \\
\text{WATCH (⚠️ 前哨觀察)} & S_{esc} = 1 \\
\text{NORMAL (🟢 常態)} & S_{esc} = 0
\end{cases}$$

### 2.5 聯動情境 6 宏觀逃頂防禦：保護性 Put

情境 6 只有一種動作：買入 SPY 保護性 Put（組合層級單一建議）。WATCH／ELEVATED／CRITICAL 三級都建議買 Put，$\text{Tier} = \text{NORMAL}$ 無動作。原 ELEVATED／CRITICAL 的「衛星減碼轉入 BOXX」分支（25%／50%）已隨引擎精簡刪除——系統以買入並持有為主，減碼會放棄上檔並壓低 Sortino（見 [`../strategies/04_dynamic_rollover_state_machine.md`](../strategies/04_dynamic_rollover_state_machine.md) §2.10）。

**保護性 Put，不減碼**（適用所有分級）——減碼會放棄上檔曝險；改買大盤 ETF 保護性 Put，保留 100% 上檔曝險，只付出權利金成本，是唯一能同時滿足「不錯過上漲」與「暴跌前出場」兩個需求的機制：

$$
Q_{\text{put}} = \left\lceil \frac{\Delta_{\beta\text{-weighted}} \times \_WATCH\_TIER\_HEDGE\_RATIO}{|\Delta_{\text{put}}| \times 100} \right\rceil, \qquad \_WATCH\_TIER\_HEDGE\_RATIO = 0.30
$$

$\Delta_{\beta\text{-weighted}}$ 直接複用 `user_ctx.total_weighted_delta`（[`01_beta_weighted_greeks.md`](../risk_portfolio/01_beta_weighted_greeks.md) 的單一權威來源，`hedging.py` 對沖建議引擎已採同一欄位）；標的固定為 $\_MACRO\_TOP\_ESCAPE\_HEDGE\_SYMBOL = \text{SPY}$（沿用 `hedging.py` 既有以 SPY 作為組合對沖代理的慣例——逃頂訊號是系統性的，指數 Put 的流動性與價差優於個股）；建議合約 Delta $\approx -0.275$（範圍 $-0.25 \sim -0.30$）、DTE $30\sim60$ 天。組合已淨平/淨空（$\Delta_{\beta\text{-weighted}} \le 0$）時無下檔方向性曝險可對沖，fail-safe 不建議一筆語意矛盾的「加碼防護」。

**核心持倉（$\ge 100$ 股）與零股（$< 100$ 股）防禦優先序協調**：與兩級體制避險（[`../strategies/04_dynamic_rollover_state_machine.md`](../strategies/04_dynamic_rollover_state_machine.md) §2.12）一致，任何持倉都不建議開立或加碼 `-3x` 反向 ETF；個股不因大盤體制減碼（結構失效者除外），資金依體制配置目標；可評估單腿個股／大盤保護性 Put（Protective Put）。

⚠️ **保護性 Put 指令必須標記 `trade_category = "HEDGE"`**：對沖績效引擎（`hedging.analyze_hedge_performance`）以此欄位區分「對沖」與「刻意建立的方向性部位」，標記錯誤會使對沖績效與 Brinson 歸因失真。（原先依此欄位建議解除對沖的函式已隨死碼移除，不再有自動建議平掉保護的路徑。）

### 2.6 現金底線（已移除）
`/market` 面板不再顯示固定金額的提領現金底線，程式亦無對應判定。應保留的防守部位改由各體制的 BOXX 下限決定（見 [`../strategies/11_push_engine_v22.md`](../strategies/11_push_engine_v22.md) §2.26）。

### 2.7 /market 面板呈現層標示（僅呈現，不接任何閘門；衰退警告與 CC 閘門同源）

以下七項的使用者可見變更集中於 `build_market_macro_overview_embed()` 與 `get_macro_overview_data()`：前六項為面板呈現（例外：VTS、TED 與信用利差三項另於 `get_macro_overview_data` 新增呈現用鍵，其中信用利差的 `credit_spreads` 鍵由 `services/credit_spread_service.py` 抓取；TED 項另使 `build_radar_scan_embed` 不再顯示宏觀區塊），`short_gamma_critical` 三條件完全不動；第七項（經濟衰退警告三態）與 `is_covered_call_unlock_allowed()` 共用 `evaluate_recession_warning()` 單一權威判定：

- **VIX 期限結構 (VTS)**：位於「📊 大盤與核心指標」欄 VIX 之後，格式 `x.xx (狀態)`：< `_VTS_INVERTED_RATIO`（1.00）綠 正價差；1.00 至 < `_VTS_SEVERE_INVERTED_RATIO`（1.10）黃 期限倒掛；≥ 1.10 紅 嚴重倒掛。兩常數為 PRE_CALIBRATION／僅呈現：1.00 與 `is_backwardation` 及 VIX 尾部預警「期限倒掛」對齊，1.10 與「嚴重倒掛」及 scheduler 恐慌門檻對齊。來源 kv `macro_vts_ratio`（15 分鐘巡邏，僅 0.5–3.0 且有效時寫入）；快取逾 `MACRO_GEX_STALE_MAX_AGE_SECONDS`（3 天）顯示 `⚪ 未知 [N 天前快取・不納入判定]`，絕不顯示舊值；缺值或 ≤ 0 顯示「獲取數據失敗」。`get_macro_overview_data` 輸出 `vts_is_expired`／`vts_cache_age_seconds`。不接任何閘門。
- **零 Gamma 踩踏三態（區分淺負 Gamma 與深跌破位三重硬鎖）**：以 SPY 現價與 SPY Gamma Flip（與閘門同基準，避開 SPX/SPY 10 倍基差）計算緩衝 $buf = (S_{SPY} - Flip_{SPY}) / Flip_{SPY} \times 100$。判定順序：(1) `short_gamma_critical` 成立 → `🚨 CRITICAL`（並依 `buf < -1.0%` 嚴格超過 `1.0%` 且 `VIX >= 22.0` 且 `VTS > 1.00` 之深跌破位三重硬鎖是否成立，區分 `/market` 文案中的三重硬鎖狀態；避險政策上不建議開立或加碼任何 `-3x`）；(2) 若 (1) 未成立且 $buf < 0\%$（窮舉所有低於 Flip 情境，不因缺值或過期落入 `NORMAL`）：若 `-1.0% <= buf < 0%`（即低於 Flip `0%` 至 `-1.0%` 含）→ `🟡 淺負 Gamma 區（0% 至 -1.0% 含，低於 Flip）`，明確註明嚴禁 `-3x` 反向 ETF，防禦優先直接現股減碼 $\to$ `BOXX`（至多允許 `-1x` `PSQ`／`SH`）、網格維持；若 `buf < -1.0%`（包含 `VIX < 22.0`、`VTS <= 1.00`，或 `VIX`／`VTS` 任一缺值或快取過期）→ `🟡 負 Gamma 區（低於 Flip 逾 1%，但 VIX／VTS 未達三重硬鎖門檻或資料缺失）`，同樣凍結 `-3x` 並導向 `BOXX`；(3) $0 \le buf <$ `_FLIP_KNIFE_EDGE_PCT`（0.5%）→ `🟡 臨界，盤中轉負即踩踏`；(4) 其餘 `🟢 NORMAL`。Flip 或 SPY 現價缺值、或 GEX 快取過期時不算緩衝，維持原顯示。GEX Flip 行另附 `(SPY 緩衝 ±x.xx%)`。2026-10-09 實跑稽查：SPY 773.93／Flip 774.17（緩衝 −0.03%），SPX 7765.36／Flip 線 7767.77，兩個尺度一致、快取無過期，未重現 −520 點。現行程式碼下基差結構上不可能造成 520 點（`unified_terminal/utils.py` 在 SPX/SPY 比值落於 [9.8, 10.3] 時以該比值換算 Flip 線，兩尺度的百分比恆等）；可能是不同時點的快照，或 edge Flip 高於現價且落在離群閘門 20% 上限以內的雜訊（520 點約為 SPX 的 6.7%）。比值超出該區間時，Flip 行不附 SPY 緩衝後綴。🟡 負 Gamma 區文案只列出實際未成立的條件（VIX < 22.0／缺值、VTS <= 1.00／缺值或 Flip 跌幅未嚴格超過 1.0%）；🟡 狀態的邊框為警示色。
- **CP−T-Bill 利差（TED 代理）**：計算 $DCPF3M - DTB3$（金融商業本票減國庫券，取兩序列共同最新日期），是融資成本利差，**不反映二級市場訂單簿深度**，故使用者可見標籤由「TED Spread (流動性指標)」改為「CP−T-Bill 利差 (TED 代理)」。資料源優先呼叫 edge `/api/v1/scrape/macro/liquidity`；當未設定 `TUNNEL_URL` 或 edge 失敗／回傳備援值時，core 端 `fetch_liquidity_metrics()` 會經 `fred` 限流閘門直連 FRED 抓取 `DCPF3M` 與 `DTB3`（並盡力一併抓取 `BAMLH0A0HYM2`）作為備援計算。kv key `macro_ted_spread` 與 $0.5$ 警戒判定不變。顯示位置為 `/market`「📈 流動性與總經指標」欄、投資級債利差下方：值 > $0.5$ 紅色附「⚠️ 流動性警戒」，否則青色（0 與負值為合法利差）。快取逾 `MACRO_GEX_STALE_MAX_AGE_SECONDS`（3 天）附黃色 `[N 天前快取]`；未過期但最近一次抓取（含 edge 與直連 FRED 備援）皆失敗（kv `macro_liquidity_is_fallback` = 1，保留舊值）附黃色 `[即時抓取失敗，沿用快取]`；缺值或無法解析顯示「獲取數據失敗」（僅於 edge 與直連 FRED 備援皆失敗且無可用快取時發生）。`get_macro_overview_data` 輸出 `ted_spread`／`ted_cache_age_seconds`／`ted_is_expired`／`ted_is_fallback`。批次雷達（`build_radar_scan_embed`）不再顯示宏觀區塊（原 GEX Flip 與 TED 兩列）。`get_market_regime()` 的流動性危機判定不受面板呈現影響。
- **RRP 小基數**：現值與 30 天前（$past = RRP / (1 + \Delta\%/100)$）兩端皆低於 `RRP_MATERIAL_BALANCE_BILLIONS`（\$20B）時，30 日變動百分比不具意義，面板改顯示絕對變動 `(30天 +x.xB，小基數不計%)`（$past = RRP / (1 + \Delta\%/100)$）；$\Delta\% \le -100$ 時無法反推 $past$，仍印百分比。
- **低波自滿（參考級）**：VIX < `_COMPLACENCY_VIX_MAX`（20，與 short_gamma_critical 的 VIX > 20 閘門對齊；原 16 在 VIX 16.68 配 10Y 5.146%、WTI \$98 時漏報）且下列任一成立時，於風控面板末端附加一行：10Y ≥ `_COMPLACENCY_US10Y`（5.0%）、WTI ≥ `_COMPLACENCY_WTI`（\$90）、FedWatch 升息機率 ≥ `_COMPLACENCY_HIKE_PROB_PCT`（15%，資料過期、缺值或備援值略過；更新失敗但沿用的 12 小時內真實定價（`carried_over`）非備援值，照常採用）。四個常數皆為 PRE_CALIBRATION／僅呈現。**盤前延後**：美股交易日 09:30 ET 開盤前，`^VIX` 仍是前日收盤，而 10Y／WTI／FedWatch 已重新定價，此時條件成立改印「⚪ 低波自滿：盤前 VIX 為前日收盤，開盤後判讀」，不印 ⚠ 判定；週末、假日與 09:30 起維持原判定。
- **信用利差（HY／IG OAS，參考級）**：「📈 流動性與總經指標」於「聯準會資產負債表」下方新增兩列：高收益債利差（FRED `BAMLH0A0HYM2`）與投資級債利差（FRED `BAMLC0A0CM`，ICE BofA 選擇權調整利差），單位 bps（FRED 百分比值 × 100，取整），格式如 `343 bps (1M +29) 11/02`。1M 變動 = 最新觀測 − 觀測日 ≤ 最新觀測日 − 30 天的最近一筆（無此筆則省略 `(1M …)`）；末尾為觀測日 MM/DD。著色（`_HY_OAS_*`／`_IG_OAS_*`，PRE_CALIBRATION／僅呈現，不接任何閘門；另供擠壓進場影子否決前向紀錄（architecture/05 §5.18）讀取，不參與判定）：HY < 400 綠、400–499 黃、≥ 500 紅；IG < 150 綠、150–199 黃、≥ 200 紅。觀測日距今逾 `_CREDIT_SPREAD_STALE_DAYS`（5 日曆天，PRE_CALIBRATION）加黃色 `[逾 N 天]`。FRED 約落後 1 個營業日，故一律顯示觀測日。資料由 `services/credit_spread_service.py` 經 `fred` 閘門抓取，kv_cache 鍵 `macro_credit_spreads`，快取 4 小時、失敗退避 15 分鐘、單次逾時 8 秒；刷新（抓取＋與舊值逐側合併＋寫入 kv）作為共享任務執行：外層 8 秒逾時只代表呼叫端不再等待，背景刷新仍會完成並寫入快取，下一次呼叫於 4 小時內直接命中。單側失敗（另一側成功）時該側保留舊的有效值，不以 None 覆蓋；兩側皆有時取 `obs_date` 較新者（日期無效不得勝出）。刷新失敗（含逾時與 15 分鐘退避窗內）改讀資料庫 `macro_series_observation` 既有觀測，僅在觀測日嚴格較新於舊值時取代，且不寫入 kv（不重設 4 小時 TTL）；資料庫值可能落後 1 日以上，觀測日照常顯示，讀取失敗回舊值，兩者皆無則該列顯示「獲取數據失敗」。失敗 WARNING log 含例外型別與訊息、自呼叫起的耗時秒數與逾時上限，逾時另註明「背景刷新仍持續，完成後寫入快取」；單側失敗 log 逐筆列出序列代號。任何失敗沿用舊值，缺值該列顯示「獲取數據失敗」，不影響 /market 其他欄位。`recession_warning`、`short_gamma_critical` 與流動性狀態判定完全不讀這兩個值。另於投資級債利差列下方（CP−T-Bill 利差列上方）新增「HY−IG 利差差值」列（僅呈現、不著色、不加逾期標示、不寫入任何前向紀錄且不新增 kv 鍵）：當兩側 `bps` 皆為有效數值（非布林值、有限）且兩側 `obs_date` 皆可解析（`YYYY-MM-DD`）且相同時，顯示 `{hy − ig} bps`，若兩側 1M 變動皆為有效數值則附 ` (1M {hy_chg − ig_chg:+d})`；任一側無效顯示 `--（需 HY 與 IG 同日資料）`；兩側皆有效但觀測日不同顯示 `--（HY／IG 觀測日不同）`。
- **經濟衰退警告三態、觸發歸因與輸入時效邊界**：`/market` 的 `get_macro_overview_data()` 與 Covered Call 解鎖閘門 `is_covered_call_unlock_allowed()` 共用純三值函式 `evaluate_recession_warning(sahm_rule, us10y, vix)` → `RecessionWarningStatus(state, triggers, missing)`（觸發條件：$\text{Sahm} \ge \text{RECESSION\_SAHM\_THRESHOLD} (0.50)$，或 $US10Y > \text{RECESSION\_US10Y\_THRESHOLD} (4.5\%) \land VIX > \text{RECESSION\_VIX\_THRESHOLD} (20)$）。面板輸出 `recession_state`（`"WARNING"`／`"NORMAL"`／`"UNKNOWN"`）、`recession_triggers` 與 `recession_missing`：
  - **WARNING**：紅色顯示 `🚨 WARNING (CC 開倉阻斷已生效：{觸發明細})`（如 `US10Y 4.94% > 4.5% & VIX 23.81 > 20` 或 `薩姆規則 0.55 ≥ 0.50`；同時成立時以 `；` 並列）。
  - **UNKNOWN（Fail-Closed）**：當輸入缺失或逾時效（`macro_us10y` 退回 KV 且逾 `MACRO_US10Y_CACHE_MAX_AGE_SECONDS` 3 天、`macro_sahm_rule` 逾 `MACRO_SAHM_CACHE_MAX_AGE_SECONDS` 45 天，或即時 `^VIX` 抓取失敗改用 KV 備援）導致無法排除衰退時，面板顯示黃色 `⚪ 未知 (資料不足，CC 開倉保守阻斷：{缺失項目})` 並將綠色邊框升級為金色，與 `is_covered_call_unlock_allowed()` 回傳 `False` 完全一致；VIX／US10Y 列於使用 KV 快取時附 `[快取]` 或 `[N 天前快取・不納入判定]`。若部分核心指標刷新失敗（例如 `sahm_rule` 為 `None`），`_fetch_core_macro_metrics_uncached()` 寫入 `macro_core_is_fallback = 1`，且 `get_macro_overview_data()` 個別追蹤 `sahm_cache_age`（僅當 `sahm_rule` 實際刷新時才歸零）。
  - **NORMAL**：兩條件皆確定不成立時顯示 `🟢 NORMAL (CC 開倉正常)`。

### 2.8 09:00 ET 盤前「宏觀逃頂」簡報 Embed

第二則 09:00 ET 盤前 DM（`🧭 宏觀逃頂：總經流動性狀態與逃頂評分 (Macro Escape Matrix)`，`AnalystAgent.run_fomc_escape_window_analysis` → `strategy_runner.run_fomc_escape_window_analysis`）只呈現兩件事：§2.3 的流動性狀態與 §2.4 的逃頂綜合評分，並依逃頂分級給出單一動作指引。

- **`NexusEmbed` 三欄位不重複因子呈現規範**：嚴格遵守 `NexusEmbed` 排版與欄位去重規範，每個因子的原始數值與單項燈號僅呈現一次，嚴禁於不同欄位間重複堆疊：
  1. `📊 多因子監測結果`：集中呈現四因子流動性矩陣（FedWatch 升息／緊縮機率 `prob`、CPI 偏離與 WTI 油價、VTS 期限結構、大盤 Net GEX 體制狀態）之即時數值與狀態燈號。
  2. `🛡️ 宏觀逃頂綜合評分`：集中呈現五因子逃頂綜合分數 $S_{esc} \in [0, 5]$、分級標籤（`NORMAL`／`WATCH`／`ELEVATED`／`CRITICAL`／`UNKNOWN`）、衛星持倉亢奮廣度 $Ratio_{sat}$ 與僅屬逃頂維度的獨立因子（如恐懼貪婪指數），不重印已在 `📊 多因子監測結果` 列出的原始指標讀值。
  3. `💡 推演邏輯與風控分析`：集中呈現流動性狀態推演結論、依逃頂分級給出的單一動作指引及資料缺漏／備援的風控註記，不重述前兩欄的因子列表。

- **因子 4 與進場閘門同源**：大盤負 Gamma 取自 `get_market_regime()`，推導與 `squeeze_entry/vetoes.py`（`compute_macro_escape_tier`）、`macro_top_escape_defense.py` 完全相同：`UNKNOWN` → `None`（⚪ 未知（不計分），不計入緊縮也不計入寬鬆）；`SHORT_GAMMA_CRITICAL`／`SYSTEMIC_LIQUIDITY_CRISIS` → `True`（🚨 負 Gamma 踩踏）；其餘 → `False`（🟢 未達踩踏條件，**不稱為「正 Gamma」**）。同一組輸入下，簡報的逃頂 tier 必等於擠壓進場閘門算出的 tier（`tests/unit/test_escape_briefing_regime.py` 以同一組 mock 輸入斷言）。**FedWatch 輸入同源**：簡報經 `get_latest_fedwatch_probability` 讀 KV `macro_fedwatch_probability`；無資料（冷啟動）時回傳 `(None, True, False)`，不查 `economic_calendar_events` 備援（該欄位與 KV 同一次寫入、無年齡上限）、不捏造 0.50，簡報顯示「暫無數據」，tier 與閘門一致（其餘因子常態時為 `UNKNOWN`、指引為「資料不足」）；過期同理。簡報／閘門一致性僅保證於無資料與過期情境，KV 值超出 (0.01, 0.99) 時簡報視為未知而閘門仍以原始值計分（edge 寫入端已拒收此類值）。舊版讀取無任何寫入者的 KV 鍵 `macro_short_gamma_critical`（恆為 False）已移除。
- **指引依逃頂分級**：NORMAL → 維持持有（無需額外避險）；WATCH／ELEVATED／CRITICAL → 考慮 SPY 保護性 Put（情境 6，對沖約 30% Beta 加權 Delta，保留上檔），措辭依分級升高（前哨／警戒升高／確認級）但動作相同；使用者已開啟 `enable_macro_top_escape_defense` 時附「具體口數見盤中情境 6 推播」，未開啟則提示「可於 /settings 開啟「宏觀逃頂前瞻防禦」以收到口數建議」；UNKNOWN → 資料不足，無法判定逃頂分級。指引不含任何減倉、撤退、網格或裸賣建議。
- **逃頂窗口已退役**：使用者自訂的「逃頂窗口（起~訖）」與 ±5／8 個交易日位移在程式中沒有任何消費端，且與 Buy & Hold 設計牴觸，已自簡報、`/market`（列名改為「流動性狀態」）、`/calendar`（「總經防護聯動」只陳述狀態）與 `/settings` 移除。DB 欄位 `escape_window_start`／`escape_window_end`、migration v048 保留於 DB 但不再使用；`UserSettings`／`UserContext` 已不讀寫這兩欄，既有使用者已存的值不受影響。
- **Embed 顏色**：收縮紅、寬鬆綠、均衡金；標題後綴 `[歷史快取/備援]`／`[資料過期]` 不變。

### 2.9 HY OAS 三段式曝險降速器

實作於 `market_analysis/hy_oas_throttle.py`（純函式），由 `services/hy_oas_service.py` 持久化於 `hy_oas_state`。原則：**任何非綠燈層級（含 🟡）都強制保守**。

**分級門檻**（水位或 1M 變動任一達標即屬該級，取最嚴格者）

| 層級 | HY OAS (bps) | 1M 變動 (bps) |
| :--- | :--- | :--- |
| 🟢 `NORMAL` | $<420$ | 且 $<+60$ |
| 🟡 `CAUTION` | $\ge 420$ | 或 $\ge +60$ |
| 🟠 `REDUCE` | $\ge 450$ | 或 $\ge +75$ |
| 🔴 `SYSTEMIC` | $\ge 550$ | 或 $\ge +120$ |

1M 變動缺值且水位未達 🟡 時**無法分類**，不得判為綠燈：狀態機沿用前值；鎖定中且為新的 FRED 觀測日時，恢復計數歸零。前一狀態為綠燈時沿用綠燈（殘留風險）。面板在無持久化狀態且無法分類時顯示「資料不足」。

**確認**：連續 2 個 FRED 觀測日達標，或任一交叉確認（VTS $>1.00$、IG OAS 1M $\ge +15$ bps）成立即升級。同一觀測日重算不推進計數。

**鎖定**：確認進入任何非綠燈層級即上遲滯鎖。舊版寫入的「🟡 未鎖定」列視同已鎖定、恢復計數 0。鎖定期間 🟡 維持 🟡（不會升成 🟠，因此不觸發核心轉 BOXX）；🟠 維持 🟠；🔴 在原始層級回落後降為 🟠。

**恢復**：HY OAS $\le 425$ bps 且 1M $<+40$ bps，連續 5 個 FRED 日；任一日不成立即歸零。滿 5 日時原始層級為 🟢 才解鎖；仍為 🟡（420–425 bps）則轉為（或維持）🟡 並保持鎖定、計數停在 5，待原始層級回到 🟢 且恢復條件仍成立的第一個 FRED 日解鎖。

**🟡 的下游效果**：體制路由關閉積極股票解鎖（VTS $>1.00$ 或未知時封鎖通道 4，CC 全額解鎖不受影響）；新進場參數組鎖定基準版。收盤參數組選擇器中，只因 🟡 造成的降檔**不改**持久化的 `guard_profile`（不論回撤多少；黃燈解除後到重新升檔前亦沿用）；有 HY OAS 以外的降檔原因（非自動模式、非體制 A、緩衝不足、VTS $>1.00$ 或未知、MDD 燈號不符）時仍依既有回撤恢復規則解除，🟠／🔴 立即解除。黃燈期間路由疊加會關閉解鎖旗標，VTS 改由收盤觀測的原始值判定。

MDD 燈號與清倉判定使用**持久化的** `guard_profile`；`get_guard_profile`（通道 4 滾動回撤檢查、卡片標籤）在任何非綠燈層級回基準版。

**讀取失敗處置**

`hy_oas_state` 讀取拋例外或資料毀損時，服務層回傳不可用狀態（🟡、鎖定、`data_available=False`，不寫入資料庫）：只限制新進場，不產生任何賣出建議。查無資料列（全新安裝）仍視為 🟢 初始狀態，由首筆有效觀測啟動。

| 項目 | 不可用時 |
| :--- | :--- |
| 積極股票解鎖、新進場參數組 | 關閉解鎖、基準版 |
| 通道 4 新倉 | 套用 🟡 上限（名目 6%） |
| 通道 4 既有部位時間停損／移動止盈 | 用持久化的 `guard_profile`（擴張版維持 T+4），不套 🟡 持有上限 |
| 以 HY OAS 為理由的退出 +2x ETF（指令與 P0 警報） | 不發出；推播引擎的體制／VTS／緩衝／風控模式條件照常評估（[`04_dynamic_rollover_state_machine.md`](../strategies/04_dynamic_rollover_state_machine.md) §2.13） |
| 核心輪動卡與進場籌資 | 資料不足，不給指令 |
| 收盤參數組選擇器 | 不更新 |
| `get_guard_profile`（僅供出場與燈號） | 回持久化的 `guard_profile` |
| 通道 4 進場回撤閘門（推播引擎 `_guard_profile`） | 基準版（任何非綠燈層級皆同） |
| 通道 4 總經尾盤平倉 | 持久化守門參數組或基準版任一判定保留即保留 |
| 面板、卡片 | 顯示「資料不可用」，不顯示燈號與數值 |

更新過程發生例外時不得回傳 🟢：已持久化的非綠燈狀態沿用，否則回不可用狀態。

---

## 3. 決策邏輯與狀態機 / 流程圖

### 3.1 總經流動性評估與逃頂推演決策流程

```mermaid
flowchart TD
    Start([排程觸發: 04:00/08:45/15m 巡邏]) --> FetchMacro[抓取 CME ZQ 期貨, CPI, WTI, VTS, Net GEX]
    FetchMacro --> SanityCheck{"數值合理性閘門<br/>Sanity Gating"}

    SanityCheck -- 靜態備援/異常/未解釋飽和 --> FallbackState["不寫入本次定價<br/>macro_fedwatch_is_fallback=1"]
    SanityCheck -- 數值正常 --> CalculateProb[反推 R2 並計算緊縮分數 prob]

    FallbackState --> EscapeRegime["評估四因子流動性矩陣<br/>evaluate_escape_window_regime"]
    CalculateProb --> EscapeRegime

    EscapeRegime --> LiqState{矩陣狀態評估}
    LiqState -- "T >= 2 或 (prob>0.7 且 負Gamma)" --> ShiftEarly[🚨 收縮警戒: 流動性狀態=收縮]
    LiqState -- "prob<=0.4 且 E>=2 且 T==0" --> ShiftLate[🟢 寬鬆擴張: 流動性狀態=寬鬆]
    LiqState -- 其他中性條件 --> ShiftNeutral[🟡 中性平衡: 流動性狀態=均衡]

    ShiftEarly --> TopEscapeScore["計算五因子複合逃頂評分<br/>evaluate_macro_top_escape_score"]
    ShiftLate --> TopEscapeScore
    ShiftNeutral --> TopEscapeScore

    TopEscapeScore --> CheckTier{分級判定}
    CheckTier -- "Score >= 3" --> CriticalTier[🚨🚨 CRITICAL 逃頂確認]
    CheckTier -- "Score == 2" --> ElevatedTier[🚨 ELEVATED 逃頂警戒]
    CheckTier -- "Score == 1" --> WatchTier[⚠️ WATCH 前哨觀察]
    CheckTier -- "Score == 0" --> NormalTier[🟢 NORMAL 常態]

    CriticalTier --> Scenario6Gate{"使用者開啟<br/>enable_macro_top_escape_defense?"}
    ElevatedTier --> Scenario6Gate
    WatchTier --> Scenario6Gate

    Scenario6Gate -- 否 --> EndReport[僅呈現終端 Embed 警報]
    Scenario6Gate -- 是 --> TierAction{"依 Tier 查<br/>_MACRO_TOP_ESCAPE_TIER_ACTIONS"}

    TierAction -- WATCH --> DeltaCheck{"total_weighted_delta > 0?"}
    DeltaCheck -- 否 --> EndReport
    DeltaCheck -- 是 --> BuyPut["🛡️ 買 SPY 保護性 Put<br/>對沖 30% Beta 加權 Delta<br/>Delta≈-0.275, DTE 30-60<br/>標記 trade_category=HEDGE"]

    TierAction -- "WATCH／ELEVATED／CRITICAL" --> DeltaCheck

    NormalTier --> EndReport
    BuyPut --> EndReport([結束])
```

---

## 4. 關鍵具名常數與物理約束

| 常數名稱 | 數值 / 門檻 | 物理約束與代碼意涵 | 程式碼檔案路徑 |
| :--- | :--- | :--- | :--- |
| `_MACRO_ESCAPE_WATCH_THRESHOLD` | `1` | 逃頂評分 WATCH 前哨觀察門檻 | `nexus_core/market_analysis/index_microstructure.py:934` |
| `_MACRO_ESCAPE_ELEVATED_THRESHOLD` | `2` | 逃頂評分 ELEVATED 警戒門檻 | `nexus_core/market_analysis/index_microstructure.py:935` |
| `_MACRO_ESCAPE_CRITICAL_THRESHOLD` | `3` | 逃頂評分 CRITICAL 確認門檻（啟動情境 6 保護性 Put） | `nexus_core/market_analysis/index_microstructure.py:936` |
| `_MACRO_ESCAPE_BREADTH_TRIGGER_RATIO`| `0.5` | 衛星持倉亢奮廣度門檻（超過 50% 標的觸頂則觸發因子） | `nexus_core/market_analysis/index_microstructure.py:937` |
| `_FEAR_GREED_EXTREME_GREED_BOUND` | `75.0` | CNN 恐懼貪婪指數極度貪婪臨界值 | `nexus_core/market_analysis/constants.py:141` |
| `_MACRO_TOP_ESCAPE_HEDGE_SYMBOL` | `"SPY"` | WATCH 級保護性 Put 的固定標的（大盤 ETF 而非個股） | `nexus_core/market_analysis/dynamic_rollover/constants.py` |
| `_MACRO_TOP_ESCAPE_HEDGE_RATIO` | `0.30` (30%) | 對沖比例（WATCH／ELEVATED／CRITICAL 共用）：對沖 30% 的組合 Beta 加權方向性曝險 | `nexus_core/market_analysis/dynamic_rollover/constants.py` |
| `_MACRO_TOP_ESCAPE_PUT_TARGET_DELTA` | `-0.275` | WATCH 級建議合約 Delta 中位數（範圍 $-0.25\sim-0.30$） | `nexus_core/market_analysis/dynamic_rollover/constants.py` |
| `_MACRO_TOP_ESCAPE_PUT_DTE_MIN` / `_MAX` | `30` / `60` | WATCH 級建議合約 DTE 範圍 | `nexus_core/market_analysis/dynamic_rollover/constants.py` |
| `_PROFIT_UNLOCK_TOLERANCE` | `0.005` (0.5%) | 衛星持倉現價逼近 Call Wall 的判斷容差 | `nexus_core/market_analysis/dynamic_rollover/constants.py:14` |
| `_EUPHORIA_SKEW_PERCENTILE` | `20.0` | 衛星持倉 Skew 倒掛亢奮門檻 | `nexus_core/market_analysis/dynamic_rollover/constants.py:11` |
| `RRP_CHANGE_30D_STRESS_PCT` | `20.0` (%) | RRP 30 日變動率門檻（百分比，嚴格大於） | `nexus_core/market_analysis/trading_orchestration.py` |
| `RRP_MATERIAL_BALANCE_BILLIONS` | `20.0` ($B) | RRP 小基數門檻：餘額低於此值時百分比變動不觸發 | `nexus_core/market_analysis/trading_orchestration.py` |
| `MACRO_GEX_FLIP_MAX_ABOVE_SPOT_PCT` / `_BELOW_` | `0.20` / `0.08` | 因子 4 所用大盤 Flip 的非對稱合理性區間（§2.3） | `nexus_core/market_analysis/index_microstructure.py` |
| `RECESSION_SAHM_THRESHOLD` | `0.5` | 經濟衰退警告薩姆規則門檻（§2.7） | `nexus_core/market_analysis/trading_orchestration.py` |
| `RECESSION_US10Y_THRESHOLD` | `4.5` (%) | 經濟衰退警告 10 年期美債殖利率門檻（§2.7） | `nexus_core/market_analysis/trading_orchestration.py` |
| `RECESSION_VIX_THRESHOLD` | `20.0` | 經濟衰退警告 VIX 門檻（§2.7） | `nexus_core/market_analysis/trading_orchestration.py` |
| `MACRO_US10Y_CACHE_MAX_AGE_SECONDS` | `259200.0` (3 天) | `macro_us10y` KV 備援快取時效上限（§2.7） | `nexus_core/market_analysis/trading_orchestration.py` |
| `MACRO_SAHM_CACHE_MAX_AGE_SECONDS` | `3888000.0` (45 天) | `macro_sahm_rule` 月度 KV 快取時效上限（§2.7） | `nexus_core/market_analysis/trading_orchestration.py` |
| `CAUTION_HY_OAS_BPS` / `CAUTION_HY_OAS_1M_BPS` | `420.0` / `60.0` | HY OAS 🟡 門檻（§2.9） | `nexus_core/market_analysis/hy_oas_throttle.py` |
| `REDUCE_HY_OAS_BPS` / `REDUCE_HY_OAS_1M_BPS` | `450.0` / `75.0` | HY OAS 🟠 門檻 | `nexus_core/market_analysis/hy_oas_throttle.py` |
| `SYSTEMIC_HY_OAS_BPS` / `SYSTEMIC_HY_OAS_1M_BPS` | `550.0` / `120.0` | HY OAS 🔴 門檻 | `nexus_core/market_analysis/hy_oas_throttle.py` |
| `CROSS_CONFIRM_VTS_EXCLUSIVE` / `CROSS_CONFIRM_IG_OAS_1M_BPS` | `1.00` / `15.0` | 單日交叉確認 | `nexus_core/market_analysis/hy_oas_throttle.py` |
| `CONSECUTIVE_BREACH_CONFIRM_DAYS` | `2` | 無交叉確認時的連日確認 | `nexus_core/market_analysis/hy_oas_throttle.py` |
| `RECOVERY_MAX_HY_OAS_BPS` / `RECOVERY_MAX_HY_OAS_1M_BPS` | `425.0` / `40.0`（嚴格小於） | 恢復條件 | `nexus_core/market_analysis/hy_oas_throttle.py` |
| `RECOVERY_REQUIRED_DAYS` | `5` | 解鎖所需連續 FRED 日 | `nexus_core/market_analysis/hy_oas_throttle.py` |

---

## 5. 邊界條件、風控熔斷與例外處理

### 5.1 CME 期貨休市與數據源異常阻斷（Sanity Gating）
- **ZQ 報價抓取與新鮮度**：edge 端所有 `ZQ` 查詢一律抓 `period="1mo"` 取最後一個非 NaN 收盤（Yahoo 對 CME／CBOT 期貨的 `range=5d` 回傳 0 根 K 棒，2026-12-30 實測）；最後一根距美東今日超過 7 個日曆天（`_FEDWATCH_MAX_BAR_AGE_DAYS`）視為缺值。會議月合約缺值時**不以 `ZQ=F` 頂替**（近月連續合約未必是本次會議月），直接回傳靜態備援（`source="fallback"`，寫死 50/50）。相鄰月合約與會議月合約的最後一根日期相差超過 1 個營業日（`_FEDWATCH_MAX_LEG_GAP_BUSDAYS`，僅排除週末）時，兩腳價差不可信，同樣回傳靜態備援（例外：相鄰月早於本月者合約已到期，最後一根即最終結算價，不做此同步檢查）；相鄰月合約缺值則依錨定法退回 EFFR。
- **靜態備援視為更新失敗**：`update_fedwatch_probability()` 收到 `source="fallback"`，或 `probability` 缺漏／非有限值時不寫入機率、明細與決議事件列，僅設 `macro_fedwatch_is_fallback = 1` 並回傳 `False`。上次的真實值保留：於 12 小時上限內，若 kv 明細仍是真實定價（`source` 非空且非 `fallback`，且其 `probability` 與 kv 機率相差 < 1e-6），`get_latest_fedwatch_info()` 原樣回傳明細並加 `carried_over`（`is_fallback=False`，`/market` 與盤前簡報標示「沿用」、標題不加 `[歷史快取/備援]`，手動刷新訊息為「沿用上次定價（12 小時內）」）；明細不可用時才以反推明細呈現（標示「備援」）。逾齡顯示「資料過期」；從未成功過則顯示「暫無數據」。kv 中舊版誤存的靜態備援明細一律視為查無資料（簡報端立即生效；下次更新失敗時清除機率、明細與未來事件列的定價，進場閘門與避險端同步視為缺值）。
- **異常數值攔截（Sanity Gating）**：
  在 `services/calendar_service.py` 寫入 SQLite 快取前，強制執行合理性檢查：
  若滿足下列任一條件：
  1. $prob \ge 0.99$ 或 $prob \le 0.01$
  2. 任一側 $s \in \{\text{cut}, \text{hike}\}$ 滿足 $P_s \ge 99.0 \land \neg \text{ladder\_saturated} \land \neg \text{zq\_breakdown}_s$，其中 $\text{zq\_breakdown}_s$ 為「`source` 含 `ZQ` 且 $P_s \le 100.0$ 且 $|P_{s,25} + P_{s,50} - P_s| \le 0.2$（缺值視為 0）」

  系統判定為歷史污染或失真數值，立即觸發防禦阻斷，中止資料庫寫入並在快取記錄 `macro_fedwatch_is_fallback = 1`。

  未跨整碼（99.0–100.0%）但拆解吻合的 ZQ 定價會被接受寫入：降息側因此放寬（逃頂分級可由降級回到 `NORMAL`），加息側收緊（$prob$ 計入緊縮評分）。
- **降息側呈現標籤**（`market_analysis/fedwatch_labels.py`，`/market` 與盤前簡報共用；PRE_CALIBRATION／僅呈現，不接任何閘門）：進入降息分支後，$P_{\text{cut}} \ge 70$（`FEDWATCH_CUT_CONFIRMED_PCT`）為「降息確立」；缺降息值或 $P_{\text{cut}} > P_{\text{maintain}}$ 為「降息傾向」；其餘為黃色「均衡定價」。無三桶明細且 $prob \le 0.40$ 時固定顯示「降息傾向」。

### 5.2 零除與邊界防護
- **除數保護**：在計算 $\Delta R$ 權重時，會議後天數嚴格約束為 $d_{post} = \max(1, N - d_{prior})$，杜絕月底最後一日開會導致除以零崩潰。
- **種子預設值清除**：`v050` 曾以 `INSERT OR IGNORE` 為總經快取種下常數（sahm $0.35$、US10Y $4.25$、VIX $18$、Fear & Greed $48$ 等），未設定 `TUNNEL_URL` 時部分鍵永遠不會被覆寫而被當成真實讀值。`v089` 刪除仍與種子逐字相同的列，之後缺值由讀取端走未知路徑。
- **薩姆規則面板顯示**：全局宏觀風控面板的薩姆規則值依水位上色（$<0.30$ 綠、$0.30\sim0.50$ 黃、$\ge 0.50$ 紅），並附觸發門檻 `0.50` 與 FRED 觀測月份（如 `0.00 / 0.50・2026-09`）。觀測月份由 edge 的 `sahm_rule_date` 提供，core 以 `save_kv_cache_many` 將 `macro_sahm_rule` 與 `macro_sahm_rule_date` 成對原子寫入；edge 未帶月份時寫入 `None`，面板不顯示月份，避免舊月份殘留在新值旁。
- **衛星持倉空集合**：當使用者投資組合中無任何 `SATELLITE` 資產時，`satellite_euphoria_ratio` 返回 `None`，五因子模型自動無縫退化為四因子模型，門檻常數保持一致。

### 5.3 減碼執行衝突隔離（Conflict Isolation）
- 在 `dynamic_rollover` 排程派發器中，情境 6 刻意排在最後順序（3 → 1 → 4 → 6）。
- 若某檔標的已在情境 3（Call Wall 亢奮獲利鎖定）、情境 4（流動性危機停損）或情境 5（核心配置超額）被標記處理，情境 6 自動將該標的加入 `already_flagged_symbols` 跳過，嚴禁對同一標的下發相互矛盾的指令。PROTECTIVE_PUT 分支是組合層級的單一建議、不逐一針對個別持倉，不受 `already_flagged_symbols` 篩選。
- **不減碼**：情境 6 只建議組合層級的保護性 Put（固定標的 `SPY`），不針對個別持倉，因此與 Buy & Hold 策略相容。

### 5.4 WATCH 級 `trade_category` 誤標的下游後果
若買進的保護性 Put 未以 `trade_category = "HEDGE"` 登錄，對沖績效引擎會把它視為一筆刻意建立的方向性部位而排除在對沖曝險之外，造成統計與歸因失真。目前系統已沒有「多頭共振時建議解除對沖」的自動路徑（見 [`06_brinson_performance_attribution.md`](../risk_portfolio/06_brinson_performance_attribution.md) §5.3 的歷史說明），因此後果限於績效歸因，不會反過來建議使用者平掉自己的保護。

### 5.5 WATCH 級組合已淨平/淨空的 Fail-Safe
`total_weighted_delta <= 0` 代表組合已無下檔方向性曝險（淨平或淨空），此時買進保護性 Put 在邏輯上是「加碼防護一個不存在的風險」，語意矛盾。系統偵測到此情形時直接回傳空指令列表，不建議任何動作。

### 5.6 分級文案、同日升級與推播閘門
- **三級同一動作、文案分級**：WATCH／ELEVATED／CRITICAL 都建議同一筆 SPY 保護性 Put（對沖比例同為 `_MACRO_TOP_ESCAPE_HEDGE_RATIO`），只有判讀文案隨分級升高（WATCH「前哨訊號初現」、ELEVATED「警戒升高」、CRITICAL「確認級」）。分級加碼比例沒有校準依據，因此不設。
- **同日升級再推播**：指令攜帶 `macro_tier`，派發端把它併入每日 dedup key；同日由 WATCH 升至 ELEVATED／CRITICAL 會再推播一次。`total_weighted_delta` 已含使用者登錄的期權部位（含先前買進的 HEDGE Put），因此升級後重算的數量是既有對沖之上的增量。
- **不受 `OPTIONS_ROLLOVER_DRY_RUN` 攔截**：該閘門針對尚未經實際流量驗證的期權轉倉指令；逃頂保護性 Put 是使用者 opt-in 的純告知（無執行按鈕），一律實際推播。

---

## 6. 核心程式碼檔案路徑關聯

- `nexus_core/market_analysis/index_microstructure.py`
  - `evaluate_escape_window_regime`: 四因子宏觀流動性狀態矩陣（收縮／寬鬆／均衡，不含天數位移）
  - `evaluate_macro_top_escape_score`: 五因子複合逃頂評分階梯
  - `is_macro_gamma_flip_outlier`: 因子 4 大盤 Gamma Flip 合理性閘門
- `nexus_core/market_analysis/hy_oas_throttle.py`
  - `classify_raw_tier` / `evaluate_hy_oas_throttle` / `resolve_throttle_caps`: HY OAS 降速器分級、狀態機與下游上限（§2.9）
- `nexus_core/services/hy_oas_service.py`、`nexus_core/database/hy_oas_state.py`: 狀態推進與持久化
- `nexus_core/market_analysis/push_engine/router.py`、`nexus_core/market_analysis/regime_profile.py`: 體制路由疊加與參數組鎖定
- `nexus_core/market_analysis/trading_orchestration.py`
  - `evaluate_recession_warning` / `RecessionWarningStatus` / `is_covered_call_unlock_allowed`: 三值 fail-closed 經濟衰退警告評估與 Covered Call 解鎖閘門（§2.7）
- `nexus_core/cogs/embed_builders/market_embeds.py`
  - `build_market_macro_overview_embed`: `/market` 面板三態衰退警告、觸發歸因與快取標示呈現（§2.7）
- `nexus_core/cogs/unified_terminal/utils.py`
  - `get_macro_overview_data`: `/market` 面板四因子輸入組裝、離群 Flip 自癒（輸出 `vts_is_expired`／`vts_cache_age_seconds`、`escape_win_status`／`escape_window_direction`／`escape_window_tier`，鍵名沿用、值為流動性狀態；`escape_window_shift_days` 已移除）
- `nexus_core/market_analysis/analyst_runners/strategy_runner.py`
  - `run_fomc_escape_window_analysis`: 09:00 ET 盤前「宏觀逃頂」簡報（§2.8）
- `nexus_core/cogs/embed_builders/scan_embeds/macro_and_fomc.py`
  - `create_fomc_escape_window_embed`: 簡報 Embed 版面（函式名沿用）
- `nexus_edge_scraper/local_api/macro.py`
  - `scrape_fedwatch`: CME 30 天期聯邦基金期貨（ZQ）反推及階梯定價演算法
- `nexus_core/services/calendar_service.py`
  - `update_economic_calendar`: CME FedWatch 定價寫入與數值合理性閘門（Sanity Gating）
- `nexus_core/market_analysis/dynamic_rollover/macro_top_escape_defense.py`
  - `evaluate_macro_top_escape_defense_impl`: 情境 6 三級階梯化動作分派
  - `_build_protective_put_instruction`: WATCH 級保護性 Put 倉位計算與指令組裝
- `nexus_core/market_analysis/dynamic_rollover/constants.py`
  - 具名常數 `_MACRO_TOP_ESCAPE_HEDGE_SYMBOL`、`_MACRO_TOP_ESCAPE_HEDGE_RATIO`、`_MACRO_TOP_ESCAPE_PUT_TARGET_DELTA`、`_MACRO_TOP_ESCAPE_PUT_DTE_MIN`／`_MAX`
- `nexus_core/database/user_settings.py`
  - `UserContext.total_weighted_delta`：WATCH 級 Put 倉位計算的組合 Beta 加權 Delta 來源
- `nexus_core/cogs/embed_builders/rollover_embeds.py`
  - `create_protective_put_embed`: WATCH 級保護性 Put 專屬 Embed
- `nexus_core/cogs/trading/portfolio_monitor.py`
  - `action == "BUY_PROTECTIVE_PUT"` 分派分支（不掛互動按鈕，需自行至券商終端下單）
- `nexus_core/tests/unit/test_macro_top_escape_defense.py`
  - WATCH／ELEVATED／CRITICAL 三級動作測試、組合已淨平無對沖需求 fail-safe 測試
