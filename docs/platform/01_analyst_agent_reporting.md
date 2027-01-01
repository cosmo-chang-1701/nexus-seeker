# Analyst Agent 報告排程與盤前盤後智能簡報

## 1. 功能總覽

`cogs/analyst_agent.py` 負責排程並派送以下報告族群：

- 宏觀掃描（內建 14 天前瞻財報風險視窗）
- 盤前財報／估值調整報告
- 盤後綜合摘要
- 板塊資金流向／輪動報告
- 隔日策略報告

Analyst Agent 是與「Watchlist 30 分鐘深度掃描」（見 [`../architecture/01_dual_watchlist_pipelines.md`](../architecture/01_dual_watchlist_pipelines.md)）完全獨立的報告族群，兩者共用部分底層量化引擎但排程與觸發時機不同，切勿混為一談。

## 2. 盤前財報與估值調整：正式路徑與孤兒路徑

### 2.1 正式生產路徑（實際發送）
`AnalystAgent.pre_market_loop` → `dispatch_pre_market_briefing()`（`cogs/analyst_agent.py`），實際送出 `🌅 報告：盤前綜合宏觀與自選股` DM：

- **14 天前瞻財報風險視窗**：盤前財報掃描視窗固定為 **14 天**（`warning_days = 14`），直接併入宏觀報告。標的來源為每位使用者持倉＋自選股的聯集，透過 `calendar_service.get_symbol_earnings_batch()` 解析，過濾至 `0 <= days_left <= 14`，並由 `TradingService.get_pre_market_alerts_data()`（`services/trading_service.py`）依到期日升冪排序——此步驟回傳**完整、無上限**的警示清單，不做 triage／深度掃描篩選。
- **無顯示上限**：`build_pre_market_briefing_embed()`（`cogs/embed_builders/order_embeds/pre_market_briefing.py`）將財報雷達渲染為每 **10 檔標的**一個 Discord embed field（維持在 Discord 1024 字元欄位值上限內），超過一個 chunk 時在欄位名稱標註 `(第 X/Y 批)`。所有符合條件的標的均會顯示，不會被靜默捨棄。

- **宏觀區塊（`macro_runner.fetch_macro_data()` / `build_macro_alerts()` / `build_macro_healthy_status()`）**：
  - **資料來源**：`DXY`、`^TNX`（10Y）、`^VIX` 走 yfinance（`call_yf`）；**2Y 殖利率與 10Y−2Y 利差**不抓網路，改讀 16:15 ET FRED 排程已存入 `macro_series_observation` 的 `DGS2`／`DGS10`（`database/macro_signal_log.load_observations`，經 `asyncio.to_thread`）。2Y 取 `available_date <= 今日` 的最新值並標註觀測日（`MM/DD`）；利差取 DGS10 − DGS2 **同一觀測日**的最新值。觀測日距今超過 `_FRED_YIELD_STALE_DAYS = 5` 個日曆天（`# PRE_CALIBRATION`）、DB 讀取例外或序列缺值時為 `None`，簡報以 `--` 顯示（讀取失敗記 warning，不中斷簡報）。`DGS10` 僅供記錄與此利差，不參與任何總經指標判定；不得再由 `tnx` 推算 2Y 或利差。三檔以 `period="5d"` 一次抓取；因交易時段不同，各自取自己的最新與前一個有效收盤，不跨欄比同一列。只有一個有效值時變動為 0。某檔當日尚無資料時，其水位與變動是**前一個交易日**的值（非當日），警示規則中的「當日變動」在此時段指該檔最近一個有效交易日。
  - **部署後首次簡報**：`DGS10` 於本次改動才加入 `FRED_SERIES`，沒有回補，故部署後第一份盤前簡報的利差顯示 `--`，直到下一次 16:15 ET FRED 排程存入 DGS10 為止。
  - **五條警示規則**：（1）曲線深度倒掛：利差 < -0.2；（2）曲線接近解除倒掛：-0.1 ≤ 利差 ≤ 0.2 且 10Y 當日變動 < 0 bps（兩條皆含利差數值與觀測日，利差缺值時略過）；（3）10Y > 4.5% 且當日升幅 > 8 bps；（4）VIX > 20 且單日升幅 > 2.0；（5）DXY > 105。
  - **文字原則**：僅陳述已檢查的事實與風險（例如「高 Beta／高估值成長股波動可能放大」），**不得建議減碼、降低曝險或轉進防禦型資產**（使用者為長期持有，系統僅提供顧問資訊）；狀態文字只描述實際檢查過的數值（VIX 分級、10Y 水位與 bp 變動、利差與觀測日或「2Y 無資料」、DXY ≤ 103 溫和／103–105 偏強），指引為「未觸發總經警示，維持既有持有計畫」。利差缺值有兩種寫法：2Y 本身缺值寫「2Y 無資料」；2Y 有值但利差缺值寫「利差無資料（10Y 未入庫或與 2Y 無同日資料）」。2Y 觀測日標在表格列標籤 `US2Y MM/DD 2Y`，利差備註標的是利差的觀測日 `curve_date`（兩者可不同日）。
  - **降級規則**：標題 `[盤前數據未更新/降級模式]`（孤兒 `create_macro_scan_embed` 為 `[降級模式]`）只由 `dxy`、`tnx`、`vix` 缺值觸發；僅 2Y／利差缺失時只在該列顯示 `--`，不降級、也不改變宏觀狀態判讀。

- **批次量化雷達總覽表（嚴控 $\le 10$ 欄）**：搭配自選與持倉掃描的批次量化雷達表（`build_radar_scan_embed`）嚴格限制於 `10` 欄以內（`<= 10` 欄），升級整合 **`MTF共振`**（多時間框架擠壓與趨勢共振燈號）、**`R/R (停損)`**（潛在盈虧比與對應結構停損價位）、**`事件/痛點`**（近期財報／總經事件倒數與 Max Pain 重力位），並將隱含波動率與預期波幅 Z-Score 整併為單一複合欄位 **`IV / EM-Z`**，兼顧量化資訊完整度與行動／桌面終端單行不折行可讀性。雷達與 `/x` 面板共用 `market_analysis/x_guards.py` 與 `services/macro_state_service.py` 同一份大盤體制與防護規則：
  - **大盤體制行、覆寫統計與優先排序**：頁首 `description` 呈現「`大盤體制：{detail_label}`」（體制、緩衝、VTS、使用者的風險模式與 MDD 目標；沿用舊快照時附年齡），若有標的受規則影響則列出非零覆寫統計（`本頁覆寫 X/Y：數據 …・宏觀 …・VWAP …・週選 …`），STO 追蹤未啟用時頁首顯示一次「`STO 封頂未追蹤`」。僅大盤體制 `A` 且非盤中週選主導時才允許 `🥇#1` 優先追蹤與排序；盤中 DTE≤2 淨 GEX 絕對值佔比 $\ge 50\%$（週選主導）會取消高 Skew 豁免與正 Gamma 支撐並加註警示。
  - **`R/R (停損)` 新公式與 `8.5%` 上限**：採 `compact_stop_plan`（門檻 `RR_MIN = 2.20`，雷達自身的保守顯示門檻），停損公式與推播引擎通道 4 同源（`market_analysis/push_engine/entry_geometry.py`）：停損距離取 $\max(1.5 \times \text{ATR}_{15\text{m}},\; 2.5\% \times \text{現價},\; \text{現價} - (\text{近端正 GEX 支撐} - 0.5 \times \text{ATR}_{15\text{m}}))$，停損價進位至分；支撐僅在現價下方不到 `2.0%` 時納入，更遠者忽略。
    - **ATR15 缺失 fail-closed**：快取中的 ATR15 缺值或無效時顯示「`--`」，不以日線 ATR 折算，也不當成 0。
    - **上方目標**：`min(Call Wall, 現價上方未過期 CONFIRMED_HARD_CAP)`（不採暫定／週選釘住雜訊履約價）；Call Wall 缺失或目標不高於現價時不給 R/R，顯示「`--（$停損價）`」。
    - **停損過寬**：寬度超過 `8.5%` 仍顯示實際寬度與 R/R，寬度取兩位小數（無條件進位），格式「`⛔寬9.10% 0.40x`」（無 R/R 時「`⛔寬9.10% --`」）；超寬以原始停損距離判定，若進位至分後的寬度不高於上限（低價股可能發生）顯示「`>8.50%`」。
  - **`🎯 逼近 Flip 重點盯盤名單`（僅呈現，不推播、不接閘門）**：掃描結果中現價位於有效 Gamma Flip 下方且距離 $0 < (\text{Flip} - \text{現價}) / \text{現價} < 1.5\%$、日線動能 `D > +20.0`（價格尺度字面值；缺值略過）的標的，列於第一頁獨立欄位（涵蓋整份掃描，依距離由近到遠，最多 10 列，超過顯示「`其餘 n 檔`」），每列為「`代號 距 Flip +1.12%｜D +23.4`」（距離無條件捨去至兩位小數，不足 0.01% 顯示「`<0.01%`」；D 低於 20.05 時改用兩位小數，避免顯示成門檻值）；無符合者不顯示欄位。欄末註記「跨過 Flip 後由推播引擎優先執行通道 4 完整檢核；D 動能為價格尺度」。門檻皆為 PRE_CALIBRATION。
  - **STO 物理封頂阻擋**：僅現價上方且未過期之 `CONFIRMED_HARD_CAP` 才觸發「`⛔ 禁止進場：偵測到 STO 物理封頂`」（不認 DTE 2／3–4／暫定紀錄）；封頂表讀取失敗時不阻擋，僅於該列洞察註記「`STO 狀態未知`」。
  - **戰術建議覆寫優先序**：依序為 **(1) 數據降級 fail-closed**（Max Pain 降級／MTF `D` 或 `15m` 缺失／盤中 GEX 整包缺失（`GEX 資料缺失`）或 UOA 抓取失敗（`UOA 抓取失敗`）／盤中 GEX 資料年齡逾 30 分鐘（`GEX 快取逾時`）或 UOA 快取逾 30 分鐘（`UOA 快取逾時`）／盤後非最近 RTH 快照（`GEX 非最近 RTH 快照`）；缺報價一律改為數據降級標籤；依原因性質分三類：(1a) 全部屬快取時效類（`GEX 快取逾時`、`GEX 沿用舊快照`、`UOA 快取逾時`、`GEX 非最近 RTH 快照`，允許併有 `UOA 尚無快取`）→ 保留 🔴／🚨／🛑／⛔ 防護性警示並加註「（快取逾時）」，其餘改為「`⏸ 觀察名單（快取逾時）`」；(1b) 僅有 `UOA 尚無快取`（雷達快速路徑尚未輪詢、背景補抓中，非抓取失敗）→ 保留防護性警示並加註「（等待補抓）」，其餘改為「`⏸ 觀察名單（等待補抓）`」；(1c) 其餘真正的降級或缺失（如 `GEX 資料缺失`、`UOA 抓取失敗`、`MP 降級`）→ 保留防護性警示並加註「（數據降級）」，其餘改為「`⏸ 觀察名單（數據降級/缺失）`」）$>$ **(2) 宏觀覆寫**（體制 `C` 或 `B 深負`；保留防護性警示，其餘改為「`⏸ 觀察名單（宏觀負 Gamma 降級覆寫）`」）$>$ **(3) 盤中 VWAP 鎖定**（RTH 且現價低於當日 Session VWAP；保留防護性警示，其餘改為「`⏸ 觀察名單（現價低於 VWAP）`」）。
  - **雷達 GEX 缺失與尚未補抓的判定（2026-12）**：「GEX 缺失」指四類 GEX 結構欄位（Put Wall、Call Wall、Net GEX、GEX profile）全數缺席；固定收益標的 `BOXX`／`BIL`／`SHV` 沒有 GEX 曝險屬正常，不列 GEX 缺失，盤前亦不列。列帶 `is_rth=True` 時，不採 IV 快取的盤前旗標（盤前預熱的快取在盤中 IV 降級時不會被覆寫），該列不顯示 🌙，GEX 缺失、UOA 抓取失敗／尚未抓取與快取逾時照實列出。**無期權標的豁免**：Yahoo 明確確認「沒有任何期權」且該列四類 GEX 欄位全缺、又無任何期權存在跡象（非空的 UOA 快取、`market_cache` 的到期日或 Max Pain、`gex_metrics_{SYM}` 的 GEX 資料、雷達快照中的對應欄位）時，fast／slow 兩路徑都不列 `GEX 缺失`／GEX 快取逾時／`GEX 非最近 RTH 快照`，也不列 UOA 尚未抓取／抓取失敗／逾時，盤中亦不再為其觸發 GEX 背景自癒（UOA 背景自癒照常，用以更新確認）。確認只存於記憶體、有效 12 小時（重啟即失效）；限流、edge 忙碌／逾時、例外或結果不明一律不算確認，不得據此豁免。UOA 尚未輪詢（RTH 快速路徑 `uoa_{SYM}` 快取未命中、且雷達快照中也沒有 `uoa` 清單，`uoa_unpolled`）與 UOA 抓取失敗（`uoa_fetch_failed`）分列：前者不計入快取逾時，戰術建議為 `⏸ 觀察名單（等待補抓）`，頁面標題加 `[等待補抓]`，洞察區條列「• 🕓 UOA 尚未抓取（背景補抓中，非抓取失敗）：」列出代號；後者屬數據降級。頁面標題依列的性質加註：同時有數據降級與快取逾時列為 `[快取/降級]`，僅數據降級列為 `[數據降級]`，僅快取逾時列為 `[快取逾時]`，僅有尚未輪詢列為 `[等待補抓]`。洞察區 🕓 條列依序為「• 🕓 數據缺失/降級（請謹慎採信）：」（列 `GEX 缺失`、`UOA 抓取失敗`、`MP 降級` 等）、「• 🕓 快取逾時（>30m，非資料缺失）：」（只列快取逾時來源，不列尚未補抓者）與「• 🕓 UOA 尚未抓取（背景補抓中，非抓取失敗）：」。

- **第二則 DM：宏觀逃頂簡報**：同一個 `dispatch_pre_market_briefing()` 對每位使用者另送 `🧭 宏觀逃頂：總經流動性狀態與逃頂評分 (Macro Escape Matrix)`（`strategy_runner.run_fomc_escape_window_analysis` → `create_fomc_escape_window_embed`，通知類型 `briefing_pre_market`）。Embed 採 `NexusEmbed` 三欄位去重排版（`📊 多因子監測結果` 呈現四因子流動性狀態、`🛡️ 宏觀逃頂綜合評分` 呈現五因子逃頂評分與衛星亢奮廣度、`💡 推演邏輯與風控分析` 呈現流動性推演與動作指引，同一因子嚴禁跨欄重複）；因子 4 取自 `get_market_regime()` 與進場閘門同源，動作指引依逃頂分級給單一建議（NORMAL 維持持有；WATCH／ELEVATED／CRITICAL 考慮 SPY 保護性 Put；UNKNOWN 資料不足）。不再有「逃頂窗口」與位移天數，也不含任何減倉建議；規格見 [`../macro_sentiment/01_macro_escape_top_matrix.md`](../macro_sentiment/01_macro_escape_top_matrix.md) §2.8。
- **30D 滾動回撤守門欄位（09:00 ET 盤前簡報）**：`dispatch_pre_market_briefing()` 會呼叫 `services/mdd_guard_service.py::build_mdd_report_field(uid)`，將 **`🛡️ 30D 滾動回撤守門`** 欄位（`mdd_fields`）附於盤前簡報 Embed 末端（不拋例外），呈現：`30D 回撤`（不足 2 筆有效快照顯示「資料不足（NAV 快照少於 2 筆）」）、`30D 峰值淨值`、`距 -6.5% 黃燈安全空間`、`距 -9.0% 紅燈安全空間`、`目前 MDD 等級`（`正常`／`黃燈降檔 首段 15 股・單槽`／`紅燈鎖定（剩 N 個交易日）`／`讀取失敗（新倉推播暫停，fail-closed）`／`現金儲備未設定，MDD 守門停用`）與 `資料日期`（標註盤中即時／收盤；若收盤讀值早於最近已收盤交易日則加註「（資料過舊）」）。

### 2.2 孤兒路徑（未接入生產排程，僅供測試）
`market_analysis/analyst_runners/earnings_runner.py::run_premarket_earnings()` 實作了一套更重量級的管線（標的分析數上限 10 檔、`days_left <= 2` 深/淺掃描分流、透過 `SentimentEngine.calculate_pcr` 計算 PCR、公司檔案解析、LLM 上下文剪裁、`asyncio.Semaphore(3)` 速率限制），輸出獨立的 `create_earnings_report_embed()`（`📊 Nexus Seeker 盤前財報與估值調整`）。`AnalystAgent.run_premarket_earnings` 只是它的一層薄包裝，但**目前排程、slash command 或任何 `dispatch_*` 方法都沒有呼叫它**——只有 `tests/unit/test_analyst_agent.py` 會執行到。應視為未接線的遺留程式碼，而非生產環境實際的財報雷達行為，除非未來重新接回某條實際的派送路徑。

## 3. 系統提示詞規範與數學交叉驗證

`generate_analyst_report` 的系統提示詞強制：

- 100% 流暢、金融等級的繁體中文，使用台灣期權市場慣用術語（`選擇權` = Options、`履約價` = Strike、`權利金` = Premium、`價差期權/價差策略` = Spreads、`隱含波動率` = Implied Volatility、`乖離率` = Deviation）。
- 明確的 Markdown 標題結構：
  1. 📊 多空大盤交叉驗證解讀
  2. ⚠️ 潛在陷阱與風險提示
  3. 🛡️ 高勝率交易策略推薦
- 數學交叉驗證規則（**條件式**：僅在對應欄位存在且非 None 時才套用，缺欄位不得推論）：
  - **IV 泡沫驗證**：若技術面過熱（乖離率 > 10% 或 RSI > 65）同時 `IV Rank > 90%` 且 `days_to_earnings > 20`，標記為人為 IV 泡沫，避免建議單腿買方期權。
  - **市場背離驗證**：若 `Option Skew` 為負但 `PCR > 1.5`，需解釋此背離為散戶動能 vs. 機構避險的分歧，而非單純看多訊號。

報告派送使用 `split_embed_by_fields()`，大型多段報告會被拆分成**每個欄位區塊一則訊息**，以避免觸及 Discord embed／content 長度限制。

## 4. 盤後綜合風險結算與現貨部位整合

盤後風險報告（`post_market_intelligence`）由 `cogs/analyst_agent.py` 產生、`build_post_market_intelligence_embed()`（`cogs/embed_builders/order_embeds/post_market_intelligence.py`）格式化，整合完整量化投組與 LLM 分析：

1. **現貨資產（`HOLDING`）完整整合**：
   - `database.get_all_portfolio()` 同時查詢 `TRADE`（期權）與 `HOLDING`（現貨）兩類資產。
   - 現貨持倉被標準化為 `PERPETUAL` 合約，以 `avg_cost` 作為履約價、Delta 乘數固定為 `1.0`。
   - `PortfolioStatusOrchestrator` 計算現貨未實現損益與 Beta 加權 Delta（`quantity * beta * (spot_price / spy_price)`），累加進 `total_beta_delta`，確保即使是純現貨帳戶也一定會產出 **🌐 宏觀風險 (Macro Risks)** 區塊。
2. **Target Center 2.0 視覺階層與精簡 ANSI 儀表板**：
   - **標頭儀表板**：整合於高密度 ANSI 區塊內，含 UTC+8 時間戳、結算狀態、財務生存跑道天數，以及未實現損益的語意化 ANSI 配色（綠 `+$`、紅 `-$`、中性 `$0.00`）。
   - **持倉樹狀卡片**：使用標準 ` ├─ ` 與 ` └─ ` 樹狀縮排，區分現貨（`💎 NVDA 現貨 HOLDING | 10 股`）與期權（`🎯 AAPL 期權 BTO CALL | 1 口`）標籤，正確計算現貨 1 倍與期權 100 倍的現金佔用。
   - **可操作的空手狀態**：對於 100% 現金投組，渲染具指引性的防禦確認卡片，附零下行風險確認與 `/x` 雷達掃描建議。
   - **結算失敗卡片**：`get_after_market_report_data()` 對讀取使用者設定失敗（含 `load_failed` 佔位 context）或結算計算失敗的使用者回傳 `{"report_failed": True}`（整批彙整失敗則全員視為失敗），`build_post_market_intelligence_embed(report_failed=True)` 渲染「持倉結算失敗」卡片取代空手卡片，且不帶對沖／下行欄位；`cogs/trading/after_market.py` 備援／dry-run 路徑同樣略過並計入 `users_failed`。
   - **對稱對沖歸因**：以獨立 ANSI 配色分別呈現 Alpha 選股損益 vs 對沖損益、對沖比率、有效性百分比與健康狀態評估（`OPTIMAL (對沖結構健康)`）。歸因範圍為**實單持倉（含現貨）、自建倉起累計**（`analyze_hedge_performance(uid, include_virtual=False, include_holdings=True)`），無法計價的部位數以 `unpriced_count` 標示。
   - **相關性與 Theta**：板塊相關性採 60 個交易日 Pearson 係數，共同交易日不足時顯示「資料不足，未評估」；Theta 依狀態分級（無 Theta 部位／淨買方時間價值流失／收益率 < 0.05% 過低／> 0.30% 過度收租／健康）。
   - **LLM `raw_data` 契約**（與嵌入同一次結算，由 `run_portfolio_status()` 提供 `MacroRiskMetrics` 與逐部位摘要）：`report_status`（`ok`／`failed`／`no_positions`）、`macro_snapshot`（`vix`、`vix_tier`、`spy_price`，價格 ≤ 0 為 None）、`pnl_attribution_since_entry`（`scope`、`total_net_pnl`、`alpha_selection_pnl`、`hedge_pnl`、`unpriced_count`）、`aggregate_risk_metrics`（`total_theta`、`total_beta_delta`、`net_delta_exposure_pct`、`margin_heat_pct`、`total_margin_used`、`withdrawal_runway`）、`positions`（至多 20 筆：`symbol`、`type`、`direction`、`quantity`、`dte`、`iv_pct`、`iv_rank_pct`、`pnl_pct`）、`sectors`、`poly_events`、`spy_max_pain`。
   - **Vega 單位**：報告 Vega 為未加權的「$ / IV +1 點」，Vanna 仍為 Beta 加權（顯示 ÷100）。
   - **板塊輪動聚焦矩陣**：將 11 大廣義市場板塊分組為 `🔥 領漲板塊 (Top Inflows)` 與 `❄️ 領跌板塊 (Top Outflows)`，優化行動裝置可讀性。
   - **30D 滾動回撤守門欄位（16:15 ET 收盤後，UTC+8 冬令 05:15／夏令 04:15）**：`dispatch_post_market_intelligence()` 在未發生結算失敗（`not report_failed`）時，將 `build_mdd_report_field(uid)` 附加於 `downside_fields` 末端，輸出與盤前簡報同構的 **`🛡️ 30D 滾動回撤守門`** 欄位（含 `30D 回撤`、`30D 峰值淨值`、`距 -6.5% 黃燈安全空間`、`距 -9.0% 紅燈安全空間`、`目前 MDD 等級`與`資料日期`；定義見 [`../risk_portfolio/07_downside_risk_sortino_var_cvar.md`](../risk_portfolio/07_downside_risk_sortino_var_cvar.md) §2.9）。

### 4.1 盤前／盤後戰報的體制、曝險與停損摘要

`dispatch_pre_market_briefing()` 與 `dispatch_post_market_intelligence()` 共用下列欄位；只呈現引擎的判定，不另行計算。

- **停損單核對（置頂）**：`load_stop_reconciliation()`／`format_stop_reconciliation()`，固定為第一個欄位。無異常不顯示；讀取失敗或逾時顯示「無法確認」。盤前與盤後第一頁放不下時皆透過 `pin_field_to_front()` 另起一頁置頂。
- **體制與遲滯狀態**：以 `MarketRegimeInputs.buffer` 路由後套用 `apply_live_regime_state()`，格式為 `大盤體制：體制 A 遲滯警戒態｜有效緩衝 -0.20%｜連續收在 Flip 下方 1 日`（收盤紀錄非最新時天數顯示「未知」）。各面板緩衝不一致時，欄位第一行為採最小值的註記。SPY 分界價位由最新 Flip 推算並標「約」。
- **Tier 2 與個股槽位**：帳戶層 Tier 2 狀態與 `個股槽位 X/8`。遲滯警戒態或跨層閘門生效時（含體制 B），另列 `跨層 Open Risk x.xx%／1.00%` 與 `留存舊 Tier 1 市值 xx.x%（上限 40%）`；讀不到時顯示「未知（暫停新開 Tier 2）」。
- **主題／板塊**：權重前 3 大主題與前 2 大板塊；超過上限者標示「漂移超限，鎖定新開與加碼，不需減碼」。讀取失敗顯示「主題／板塊資料暫不可用」。欄位超過長度上限時僅由尾端捨棄這幾行。
- **配置目標**：文字取自 `regime_allocation.format_allocation_target()`。

`/market` 總經面板的 SPY Flip 緩衝同樣採 `MarketRegimeInputs.buffer`（含最小值註記）；取不到時沿用面板自身價格計算並標「單一來源」。

## 5. 核心程式碼檔案路徑關聯

- `nexus_core/cogs/analyst_agent.py`：`pre_market_loop`, `post_market_loop`, `dispatch_pre_market_briefing()`, `run_premarket_earnings`（孤兒路徑薄包裝）
- `nexus_core/market_analysis/analyst_runners/earnings_runner.py`：`run_premarket_earnings()`（未接線的重量級孤兒路徑）
- `nexus_core/services/trading_service.py`：`get_pre_market_alerts_data()`
- `nexus_core/cogs/embed_builders/order_embeds/pre_market_briefing.py`：`build_pre_market_briefing_embed()`
- `nexus_core/cogs/embed_builders/order_embeds/post_market_intelligence.py`：`build_post_market_intelligence_embed()`
- `nexus_core/services/mdd_guard_service.py`、`nexus_core/market_analysis/mdd_guard.py`：`build_mdd_report_field()`、`format_mdd_report_field()`（盤前／盤後簡報「🛡️ 30D 滾動回撤守門」欄位）
- `nexus_core/tests/unit/test_analyst_agent.py`：孤兒路徑目前唯一的呼叫方
