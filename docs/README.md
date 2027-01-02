# 🌌 Nexus Seeker 量化架構與交易策略技術全景導讀

> **版本**：v1.21.0 ｜ **系統核心**：Production Quant Engine ｜ **語言**：100% 繁體中文規範
> **單一真實來源 (SSOT)**：本全景導讀與 46 篇核心量化技術規格書為 Nexus Seeker 核心量化模型、做市商微觀結構、期權定價、投資組合風控與事件防衛體系之最高權威技術規格定義；另於 §7–§8 索引 8 篇平台工程補充文件、3 篇維運部署與開發指南及歷史稽核歸檔。

---

## 1. 架構願景與核心定位

Nexus Seeker 是一套專為低延遲、高資訊密度美股期權風險控制與量化交易運作打造的生產級非同步架構。系統以做市商庫存對沖微觀結構為基石，深度融合 Black-Scholes-Merton 定價模型、高階希臘字母敏感度推導、事件驅動日曆防衛以及大語言模型（LLM）結構化推論輔助。

本技術文檔庫（Documentation Suite）嚴格遵循模組化量化架構設計，劃分為 **6 大專業子系統**，共計 **46 篇深度技術規格書**。每一篇規格書均包含嚴謹的數學模型公式推導、Mermaid 決策狀態機流程圖、具名常數與物理邊界約束表、風控熔斷處理機制，並精確對應至專案生產環境原始碼路徑。

---

## 2. 系統即時互動全景架構圖

Nexus Seeker 內部 6 大量化子系統並非孤立運作，而是在毫秒至分鐘級的排程與事件驅動下，形成緊密耦合的閉環反饋網路：

```mermaid
flowchart TB
    subgraph External_Feeds["外部數據輸入層 (Market Data & External Feeds)"]
        FD_OP["期權鏈與即時報價<br/>(CBOE / yfinance / Polygon)"]
        FD_MC["宏觀與利率期貨<br/>(CME 30-Day Fed Funds ZQ)"]
        FD_COMM["大宗商品期貨<br/>(NYMEX WTI 原油 CL)"]
        FD_POLY["去中心化預測市場<br/>(Polymarket Orderbook)"]
        FD_SEC["監管與基本面申報<br/>(SEC EDGAR 10-K/10-Q/8-K)"]
    end

    subgraph Architecture_Layer["6. 系統運行管線與工程規範 (architecture/)"]
        direction TB
        A03["雙服務架構與三階式降級代理<br/>(03_dual_service_and_proxy.md)"]
        A02["盤前 08:45 預熱與 SQLite Cache-Aside<br/>(02_pre_market_cache_aside.md)"]
        A01["雙自選標的心跳管線架構與排程隔離<br/>(01_dual_watchlist_pipelines.md)"]
        A04["量化系統工程規範與 Discord 防爆分頁<br/>(04_engineering_standards.md)"]
        A05["回測校準工具與前向蒐集管線<br/>(05_calibration_harness_and_forward_collection.md)"]
        A06["基本面管線與事件時鐘架構<br/>(06_fundamental_pipeline_and_event_clock.md)"]
        A07["對外 API 統一限流閘門（RateGate）<br/>(07_outbound_rate_gate.md)"]
    end

    subgraph Macro_Sentiment_Layer["5. 總體經濟與輿情預測 (macro_sentiment/)"]
        direction TB
        M01["宏觀逃頂推演矩陣與流動性退潮<br/>(01_macro_escape_top_matrix.md)"]
        M02["SEC 財報護城河自動掃描與排除條款<br/>(02_sec_filing_moat_scanner.md)"]
        M03["WTI 原油期貨 24/7 監控與板塊衝擊<br/>(03_wti_crude_oil_monitor.md)"]
        M04["Polymarket VWBP 加權與雙頁籤輿情雷達<br/>(04_polymarket_vwbp_sentiment_radar.md)"]
        M05["央行淨流動性與宏觀預期差<br/>(05_liquidity_regime_and_macro_surprise.md)"]
        M06["SEC 申報直連與治理審查閘門<br/>(06_sec_event_stream_and_governance_gate.md)"]
        M07["實體替代數據與 17 條產業鏈因果檢驗<br/>(07_alt_data_and_channel_checks.md)"]
    end

    subgraph Valuation_Pricing_Layer["3. 定價模型與波動率策略 (valuation_pricing/)"]
        direction TB
        V01["TDP 估值三擊與 DDP 雙重折價定價模型<br/>(01_tdp_valuation_model.md)"]
        V02["預期波幅 (EM) 與多 DTE 最大痛點重力<br/>(02_expected_move_and_max_pain.md)"]
        V03["Skew 偏斜與 Volume PCR 瀑布流背離<br/>(03_skew_pcr_divergence_confluence.md)"]
        V04["IVR 波動率位階與做市商賣方禁售閘門<br/>(04_ivr_regime_and_seller_lockout.md)"]
        V05["財務預期差綜合評分與管理層指引語意解析<br/>(05_earnings_surprise_and_guidance_delta.md)"]
        V06["分析師修正動能、兩段式 DCF 與同業倍數估值<br/>(06_revision_momentum_and_fair_value.md)"]
    end

    subgraph Microstructure_Layer["2. 做市商微觀結構與訂單流 (microstructure/)"]
        direction TB
        U01["做市商 Net GEX 拓撲與三階牆體體系<br/>(01_gex_topology_and_walls.md)"]
        U02["做市商底牆現價物理約束定理 (K < Spot)<br/>(02_wall_physical_constraints.md)"]
        U03["個股與大盤 Gamma Flip 翻轉線估算<br/>(03_gamma_flip_estimation.md)"]
        U04["異常期權活動 (UOA) 權利金排序與進度正規化<br/>(04_uoa_notional_and_paced_ratio.md)"]
        U05["成交量分佈 (VP) 與 Volume-POC 磁吸模型<br/>(05_volume_profile_and_dp_poc.md)"]
        U06["已退役：Gamma Squeeze 引擎與 SPEAR 進攻訊號<br/>(06_gamma_squeeze_engine_and_spear.md)"]
        U07["GEX 牆突破／跌破資料管線與 T+1 推播引擎收斂（未校準）<br/>(07_wall_break_verification.md)"]
    end

    subgraph Strategies_Layer["1. 交易策略與進出場體系 (strategies/)"]
        direction TB
        S01["6-Regime 市場環境動態路由矩陣<br/>(01_regime_routing_matrix.md)"]
        S02["右側動能突破進場六重鐵律<br/>(02_right_side_momentum_ironclad.md)"]
        S03["左側均值回歸接刀六重鐵律<br/>(03_left_side_mean_reversion_ironclad.md)"]
        S04["動態轉倉情境狀態機（B&H 優先精簡版）<br/>(04_dynamic_rollover_state_machine.md)"]
        S05["雙軌防洗盤動態停損與出場決策矩陣<br/>(05_dual_track_anti_washout_stop_loss.md)"]
        S06["動態自適應波動率空間門檻<br/>(06_dynamic_adaptive_room_threshold.md)"]
        S07["做空交易六重嚴格過濾鐵律<br/>(07_short_side_breakdown_ironclad.md)"]
        S08["大盤三態切換 + 動能輪動（候選，回測未通過）<br/>(08_regime_momentum_rotation.md)"]
        S09["固定比例配置 + 定期再平衡（選項 A）<br/>(09_static_allocation_rebalance.md)"]
        S10["多時間框架擠壓進場與加碼（取代右側六重鐵律）<br/>(10_multi_timeframe_squeeze_entry.md)"]
        S11["推播引擎 v2.2（LIVE 即時派發）<br/>(11_push_engine_v22.md)"]
        S12["Long Call 衛星模組<br/>(12_long_call_satellite.md)"]
    end

    subgraph Risk_Portfolio_Layer["4. 投資組合風控與數學模型 (risk_portfolio/)"]
        direction TB
        R01["Beta 加權 Delta 與二階 Gamma 曝險推導<br/>(01_beta_weighted_greeks.md)"]
        R02["VIX 戰情階梯 6 階矩陣與動態分數凱利公式<br/>(02_vix_battle_ladder_and_kelly.md)"]
        R03["年化資本回報率 (AROC) 效率與硬鎖閘門<br/>(03_aroc_capital_efficiency.md)"]
        R04["DITM 深價內凸性防護與獲利鎖定階梯<br/>(04_ditm_convexity_profit_lock.md)"]
        R05["提領跑道與歷史壓力重演<br/>(05_financial_runway_and_liquidity.md)"]
        R06["對沖績效 Brinson 歸因與動態 Tau 自我進化<br/>(06_brinson_performance_attribution.md)"]
        R07["下行風險評估：Sortino 為主、MDD 與 VaR/CVaR 為輔<br/>(07_downside_risk_sortino_var_cvar.md)"]
    end

    %% 連線拓撲 (跨系統資料流)
    External_Feeds --> A03
    A03 --> A02 --> A01

    A01 --> Macro_Sentiment_Layer
    A01 --> Microstructure_Layer
    A01 --> Valuation_Pricing_Layer

    Macro_Sentiment_Layer -.->|"逃頂分數 / 原油衝擊 / 財報靜默"| S01
    Valuation_Pricing_Layer -->|"TDP 折價 / 痛點重力 / IVR 策略閘門"| S01
    Microstructure_Layer -->|"Net GEX / 實體牆約束 / UOA 大單"| S01

    S01 --> S10
    S01 --> S11
    S01 --> S03
    S10 --> S04
    S11 --> S04
    S03 --> S04
    S04 --> S05

    S05 --> Risk_Portfolio_Layer
    Risk_Portfolio_Layer -->|"凱利倉位縮放 / AROC 硬鎖 / 凸性平倉"| S01
    Risk_Portfolio_Layer -->|"Brinson 歸因 / Tau 閉環回饋"| A01
    Strategies_Layer --> A04
```

---

## 3. 六大專業技術領域全景索引

### 3.1 交易策略與進出場體系 (`docs/strategies/`)

本模組定義 Nexus Seeker 的核心戰術執行層，將市場微觀結構與估值特徵轉換為確定性的進出場決策狀態機。

| 序號 | 技術規格書檔案 | 核心主題與量化突破 | 關鍵量化門檻與約束 | 核心對應程式碼 |
|:---|:---|:---|:---|:---|
| S01 | [`01_regime_routing_matrix.md`](strategies/01_regime_routing_matrix.md) | 6-Regime 市場環境動態路由矩陣 | `VTS >= 1.10`, Call Wall 空間 < 動態門檻, `RegimeMarketData` 快照複用 | `market_analysis/intraday_pipeline/pipeline.py` |
| S02 | [`02_right_side_momentum_ironclad.md`](strategies/02_right_side_momentum_ironclad.md) | 右側動能突破進場六重鐵律（**已退役**，多頭建倉改由 `10` 判定；條件五仍由左側／做空共用） | 15m 實體陽線放量 1.5x, 站穩 VWAP, 底牆 $K < \text{Spot}$, 主力買盤 DTE $\ge 7$ | `market_analysis/dynamic_rollover/opportunity_cost.py` |
| S03 | [`03_left_side_mean_reversion_ironclad.md`](strategies/03_left_side_mean_reversion_ironclad.md) | 左側均值回歸接刀六重鐵律 | 負乖離 $\le -1.5\text{ATR}$, RSI $\le 30$, Put Wall 密著帶 $[-1.0\%, +1.5\%]$, 回歸空間 $\ge$ 動態門檻 | `market_analysis/dynamic_rollover/left_side_entry.py` |
| S04 | [`04_dynamic_rollover_state_machine.md`](strategies/04_dynamic_rollover_state_machine.md) | 動態轉倉情境全景狀態機（B&H 優先精簡版） | 保留情境 1（Covered Call）、3（多頭現股顧問告知）、4（保證金防禦）、5、6（僅保護性 Put）、7（僅告知）、8–10；情境 2 已刪除；11（兩級體制避險 `REGIME_HEDGE`：淺負 Gamma $0\%$ 至 $-1.0\%$ 含僅許減碼 $\to$ `BOXX`／$-1\times$ `PSQ`/`SH`，第二級僅清倉轉 `BOXX`、不建議任何 `-3x`；既有 `-3x` 仍受 `1–10` 交易日上限、`STOP MARKET` 停損及 `VTS < 1.00`／收復 `Gamma Flip` 次日無條件清倉約束）；舊 2025 回測僅存結論（程式已刪除、無法重現）, 做空確認下游隔離, Delta $\ge 0.85$ 硬鎖 | `market_analysis/dynamic_rollover/` |
| S05 | [`05_dual_track_anti_washout_stop_loss.md`](strategies/05_dual_track_anti_washout_stop_loss.md) | 雙軌防洗盤動態停損與出場決策矩陣 | 軌道一 $0.5\times\text{ATR}$ 實體 K 收盤撤退線, 軌道二 $3.0\times\text{ATR}$ 瞬時硬熔斷 | `market_analysis/dynamic_rollover/constants.py` |
| S06 | [`06_dynamic_adaptive_room_threshold.md`](strategies/06_dynamic_adaptive_room_threshold.md) | 動態自適應波動率空間門檻 | $\max(2.2\times\text{Risk}, 1.5\times\text{ATR}_{1D}, 3.5\%)$, 停損距離雙邊界 $[2.5\times\text{ATR}_{15m}, 8\%]$ | `market_analysis/room_threshold.py` |
| S07 | [`07_short_side_breakdown_ironclad.md`](strategies/07_short_side_breakdown_ironclad.md) | 做空交易六重嚴格過濾鐵律與 SHORT_ENTRY 做空進場訊號 | 15m 實體陰線放量 1.5x, 頂牆 $K > \text{Spot}$, 破位追空次級節點 $\ge 2.0\times\text{ATR}_{1D}$, DTE $\ge 14$, 倉位 $\min(0.5\%, f_{\text{kelly}}) \times m_{\text{VIX}}^{\text{short}}$ ÷ 停損距離 | `market_analysis/dynamic_rollover/short_side_entry.py` |
| S08 | [`08_regime_momentum_rotation.md`](strategies/08_regime_momentum_rotation.md) | 大盤三態切換 + 12-1 動能輪動（取代動態轉倉引擎的**候選**策略；2007–2025 日線回測**未通過**及格標準） | SPY 50／200 日均線三態＋連續 3 日確認, GOOD：動能前 5 名等權、VOO 0%, WEAK：防禦 ETF 前 2 名＋VOO, BAD：BOXX, 持有期間高點回落 25% 出場、不設停利 | `calibration/regime_momentum_backtest.py` |
| S09 | [`09_static_allocation_rebalance.md`](strategies/09_static_allocation_rebalance.md) | 固定比例配置 + 定期再平衡（選項 A）：不擇時，股票／BOXX 固定比例，依可承受回撤查表挑比例（2007–2025 日線回測） | $w_{\text{TECH}} = E \cdot T$、$w_{\text{VOO}} = E(1-T)$、$w_{\text{BOXX}} = 1-E$；每年／每季／偏離 ≥5pp 再平衡；目標 MDD 查表；production 僅上線配置偏離提醒（§7，偏離 ≥5pp 推播） | `calibration/static_allocation_backtest.py`、`market_analysis/allocation_drift.py`、`services/allocation_drift_service.py`、`cogs/embed_builders/alert_embeds/allocation_alerts.py` |
| S10 | [`10_multi_timeframe_squeeze_entry.md`](strategies/10_multi_timeframe_squeeze_entry.md) | 多時間框架擠壓進場與加碼（取代右側六重鐵律的多頭建倉判定與 `PYRAMID_ADD` 條件二～四；乾跑中，日線事件研究無顯著擇時優勢） | W／3D／D／65m／15m／5m PSQ 矩陣、只用已收盤 K 棒；T1 1%／T2 1.5%／T3 2.5%；壓力區 $\pm 0.5\times\text{ATR}_{1D}$ 群聚、衝擊未突破只標註、不擋 | `market_analysis/squeeze_entry/` |
| S11 | [`11_push_engine_v22.md`](strategies/11_push_engine_v22.md) | 推播引擎 v2.2：第一層靜默防火牆、第二層 Regime A／B／C 體制路由與**收盤體制遲滯狀態機**（`AB_ALERT`）、第三層 Tier 1／Tier 2 高時間框架探針／第 0 段探針／RS 龍頭零股／通道 4／**新股輕倉事件例外（`IpoLightEventPhase`）**評估與共通否決、第四層出場／避險／CC／BOXX 目標水位與分批制、第五層 P0／P1／P2 卡片與排程／即時派發架構（**LIVE 即時派發中**，經 `/notif_settings` 之 `push_engine_p0_risk`／`push_engine_p1_entry`／`push_engine_p2_watch` 控制、`push_live_*` 去重、送達後寫入冷卻；決策一律寫入 `push_engine_dry_run_log` 並保留 90 天；已接線各通道與 T+1 突破收斂） | 緩衝 $(S-F)/F$；Regime C：緩衝 < −1.0% 且 VIX ≥ 22 且 VTS > 1.00；`unlock_full_cc` 緩衝 > 1.5%；體制 A↔B 非對稱遲滯（`spx_flip_buffer.py`、`regime_hysteresis.py`）；**總個股槽位 8 檔**與跨層 Open Risk／主題與 GICS 相關性上限；體制 B 深負（`VTS <= 1.00`）開放通道 4 減半零股 `4.0%／0.20% NAV`（`VTS > 1.00` 封鎖新倉）；通道 4 路徑 A／B／C 皆須 `R/R >= 1.00x`、保本觸發依路徑（基準組路徑 A +3.0%，其餘 +2.5%）；每日 3 筆熔斷（非通道 4 上限情境 A 1 筆／B 2 筆，第 3 筆保留給通道 4）、同日多單停損即鎖住所有新倉與加碼、冷卻 60 分鐘；Tier-1 黑窗 −8h／+30m；Tier 1 R/R 1.50（嚴格 2.20）、三段 30／40／30 股（上限）；個股進場卡股數再經三取小與日線停損（§2.27）；Tier 2 高時間框架探針（日線 8／21 EMA 出場與升級 Tier 1）；新股輕倉事件例外 `IpoLightEventPhase`（上市 1–59 日、市值 ≥ $10B、名目 1.5%／風險 0.15% NAV，§2.32）；第 0 段探針總額 12%／單筆 6%／虧損 0.2% NAV；RS 龍頭零股單檔 10% NAV、虧損 1% NAV；Max Pain 乖離上限 15%／25%／18%；−3x 清倉緩衝 ≥ −1.0%／持有 10 日；CC 平倉獲利 50%／DTE 14／財報 48 小時；CC 賣出距牆 1.5%；BOXX 目標水位與分批制、最低行動金額 $\max(\$500,\ 1\% \times \text{NAV})$；第 0 段時間停損 5 日 | `market_analysis/push_engine/`、`market_analysis/push_engine/ipo_light_event.py`、`services/entry_sizing_service.py`、`cogs/trading/push_engine_dry_run.py`、`cogs/trading/push_engine_ch1.py`、`cogs/trading/push_engine_tier2.py`、`cogs/trading/push_engine_ipo_event.py`、`cogs/embed_builders/push_engine_embeds.py` |
| S12 | [`12_long_call_satellite.md`](strategies/12_long_call_satellite.md) | Long Call 衛星模組：僅限單腿買進買權、市況閘門（體制 A／B、HY OAS、VTS、MDD、同日停損、單日 3 筆／非通道 4 額度）、標的微觀濾網、合約篩選與持倉出場規則（**已接線推播**：第 1 批進場卡與出場卡掛在推播引擎既有 tick，僅現金情境 B 出進場卡，常數皆 `PRE_CALIBRATION`） | VTS ≤ 1.00、HY OAS 節流閥層級 🟢 放行（🟡 `CAUTION`，≥ 420 bps 僅 HALF；🟠 `REDUCE`，≥ 450 bps／🔴 `SYSTEMIC`，≥ 550 bps 封鎖；逾 5 日封鎖）、額度依 `guard_profile`（積極版 FULL `2.0%／3.0%／2` 檔；保守版或 HALF `1.0%／1.5%／1` 檔）、純帳上現金支應；IVR < 60、Skew ≤ 85、財報 > 14 日、淨 GEX > 0 或跌深反轉、排除 +8% 貼牆／釘住；DTE `60–120`（`< 45` 淘汰）、Delta `0.45–0.65`（`< 0.30` 破例 ≤ 0.25% NAV）；硬停損 `-40%`／`-50%`、時間停損 `21／30` DTE、分批 `+50%／+80%`、全數 `+100%`／CallWall／Max Pain 溢價 `15%` | `market_analysis/push_engine/long_call_gate.py`、`long_call_contract_screen.py`、`long_call_exits.py`、`cogs/trading/push_engine_long_call.py` |

---

### 3.2 做市商微觀結構與訂單流 (`docs/microstructure/`)

本模組揭示選擇權做市商（Market Maker）在 Delta 對沖過程中的機械化部位暴露，捕捉市場 Gamma 拓撲結構與主力異常金流。

| 序號 | 技術規格書檔案 | 核心主題與量化突破 | 關鍵量化門檻與約束 | 核心對應程式碼 |
|:---|:---|:---|:---|:---|
| U01 | [`01_gex_topology_and_walls.md`](microstructure/01_gex_topology_and_walls.md) | 做市商 Net GEX 拓撲與三階牆體體系 | Long Gamma 自穩定 vs Short Gamma 助漲助跌, 深度單薄紙牆 $< 500\text{k}$ | `market_analysis/structural_signals.py` |
| U02 | [`02_wall_physical_constraints.md`](microstructure/02_wall_physical_constraints.md) | 做市商底牆現價物理約束定理 | 支撐底牆強制限制於現價下方 ($K < \text{Spot}$), 帶符號 Call Wall 空間判定 | `market_analysis/structural_signals.py` |
| U03 | [`03_gamma_flip_estimation.md`](microstructure/03_gamma_flip_estimation.md) | 個股與大盤 Gamma Flip 翻轉線估算模型 | 六步零交叉點演算法, $\pm 30\%$ Bracket 雜訊過濾, Regime 方向一致性校驗 | `market_analysis/index_microstructure.py` |
| U04 | [`04_uoa_notional_and_paced_ratio.md`](microstructure/04_uoa_notional_and_paced_ratio.md) | 異常期權活動 (UOA) 權利金排序與時段正規化 | 名目價值排序 (`trade_price * vol * 100`), 時段進度正規化 `paced_ratio`, SWEEP/BLOCK/CROSS | `market_analysis/uoa_detector.py` |
| U05 | [`05_volume_profile_and_dp_poc.md`](microstructure/05_volume_profile_and_dp_poc.md) | 成交量分佈 (VP) 與 Volume-POC 磁吸模型 | 20 日 50-Bin 等寬分箱演算法, HVN/LVN 識別, 1% 共振磁吸底牆 | `market_analysis/volume_profile.py` |
| U06 | [`06_gamma_squeeze_engine_and_spear.md`](microstructure/06_gamma_squeeze_engine_and_spear.md) | 已退役（2026-10-17）：Gamma Squeeze 引擎與 SPEAR 進攻訊號體系 | 退役紀錄：四項退役原因、取代方案（擠壓進場規格 10）、已移除檔案清單 | 已退役，無現行程式碼 |
| U07 | [`07_wall_break_verification.md`](microstructure/07_wall_break_verification.md) | GEX 牆突破／跌破資料管線與 T+1 推播引擎收斂（自選標的，未校準） | 前一交易日收盤牆為錨、緩衝 $0.5\times\text{ATR}_{15m}$, 六關卡 Kleene 三值判定, T+1 ΔOI／遲滯 $1.10$, 盤中與跌破 DM 已退役、T+1 突破卡收斂至 `push_engine_p1_entry`／`push_engine_p2_watch`, 全部門檻 PRE_CALIBRATION | `market_analysis/wall_break.py` |

---

### 3.3 定價模型與波動率策略 (`docs/valuation_pricing/`)

本模組涵蓋基本面折價定價模型、期權隱含波幅預期、期限結構偏斜與做市商負 Gamma 賣方禁售防禦。

| 序號 | 技術規格書檔案 | 核心主題與量化突破 | 關鍵量化門檻與約束 | 核心對應程式碼 |
|:---|:---|:---|:---|:---|
| V01 | [`01_tdp_valuation_model.md`](valuation_pricing/01_tdp_valuation_model.md) | TDP 估值三擊與 DDP 雙重折價定價模型 | DDP 戴維斯雙擊 $P = \text{EPS} \times (P/E)$, EPS YoY $\ge 15\%$, 兩級分級與進場狀態鎖、每人每財季每等級一次, TDP 三重折價共振 | `market_analysis/ddp_inspector.py` |
| V02 | [`02_expected_move_and_max_pain.md`](valuation_pricing/02_expected_move_and_max_pain.md) | 預期波幅 (EM) 與多 DTE 最大痛點重力過濾體系 | ATM Straddle 0.85 經驗因子, $\max(7.0, \text{DTE})$ 分母約束, 痛點最小化損失函數 | `market_analysis/sentiment/iv_metrics.py` |
| V03 | [`03_skew_pcr_divergence_confluence.md`](valuation_pricing/03_skew_pcr_divergence_confluence.md) | Skew 偏斜與 Volume PCR 瀑布流背離及三重結構性風險合流閘門 | Skew 252 交易日百分位數, Volume PCR $\ge 1.2$ 破位順向殺盤, 三重結構風險合流 | `market_analysis/insights_engine.py` |
| V04 | [`04_ivr_regime_and_seller_lockout.md`](valuation_pricing/04_ivr_regime_and_seller_lockout.md) | IVR 波動率位階、做市商負 Gamma 賣方禁售與期權策略匹配閘門 | 252 日 IVR 四階矩陣, 期限結構倒掛 $\text{Term Ratio} > 1.05$, 做市商負 Gamma 賣方一票否決 | `market_analysis/ivr_strategy_gate.py` |
| V05 | [`05_earnings_surprise_and_guidance_delta.md`](valuation_pricing/05_earnings_surprise_and_guidance_delta.md) | 財務預期差綜合評分、管理層指引語意解析與共識快照（SEC 同步之 8-K Item 2.02 事件觸發，NYSE 交易日 17:30 ET PENDING 重試，只入庫不推播） | 雙維預期差 (EPS 60%, REV 40%), FLOOR_EPS 0.05 物理奇點防護, 四維管理層語意態度 | `market_analysis/fundamental_pipeline/earnings_surprise.py` |
| V06 | [`06_revision_momentum_and_fair_value.md`](valuation_pricing/06_revision_momentum_and_fair_value.md) | 分析師修正動能、兩段式現金流折現與同業倍數估值 | 2-Stage FCF DCF, 分母安全利差 $r - g_T \ge 0.010$, NFCI 流動性懲罰 Comps, MOS $\ge 25\%$ 深度價值, PEAD 共振 | `market_analysis/fundamental_pipeline/fair_value.py` |

---

### 3.4 投資組合風控與數學模型 (`docs/risk_portfolio/`)

本模組建構多標的、跨到期日之投資組合整體曝險度量，以數學推導保證資金生存與動態成長。

| 序號 | 技術規格書檔案 | 核心主題與量化突破 | 關鍵量化門檻與約束 | 核心對應程式碼 |
|:---|:---|:---|:---|:---|
| R01 | [`01_beta_weighted_greeks.md`](risk_portfolio/01_beta_weighted_greeks.md) | Beta 加權 Delta 與投資組合二階 Gamma 曝險數學模型 | SPY 基準 60 日對數協方差 Beta, 二階連鎖律 $\Gamma_{\text{SPY}, i} = \Gamma_i \cdot (w_i)^2$ 推導證明 | `market_analysis/portfolio.py` |
| R02 | [`02_vix_battle_ladder_and_kelly.md`](risk_portfolio/02_vix_battle_ladder_and_kelly.md) | VIX 戰情階梯 6 階矩陣與動態分數凱利資金配置公式 | 6 階 VIX 戰情梯次, 交易意圖分流 (賣方／做多／方向性做空倒 U 形 $\le 1.0$), 方向感知凱利勝率先驗, 分數凱利縮放與動態線性插值 | `market_analysis/risk_engine.py` |
| R03 | [`03_aroc_capital_efficiency.md`](risk_portfolio/03_aroc_capital_efficiency.md) | 年化資本回報率 (AROC) 資本效率衡量與進場硬鎖閘門 | 監管保證金模型, STO AROC 15.0% 進場硬鎖, BTO AROC 30.0% 進場硬鎖 | `market_analysis/strategy/liquidity_risk.py` |
| R04 | [`04_ditm_convexity_profit_lock.md`](risk_portfolio/04_ditm_convexity_profit_lock.md) | DITM 深價內凸性防護與獲利鎖定決策階梯 | 伊藤引理證明極限深價內 $\lim \Gamma = 0$ 凸性衰竭, DTE 7 天與 21 天轉倉/平倉狀態機 | `market_analysis/risk_engine.py` |
| R05 | [`05_financial_runway_and_liquidity.md`](risk_portfolio/05_financial_runway_and_liquidity.md) | 提領跑道與歷史壓力重演（三階段皆已實作；取代 Theta 跑道） | 通膨調整提領額, 零報酬跑道, 2008×Beta／2000 QQQ 壓力重演取較差, 提領賣出清單兼再平衡, 3／2／1 年警示 | `market_analysis/withdrawal_runway.py`、`services/withdrawal_runway_service.py` |
| R06 | [`06_brinson_performance_attribution.md`](risk_portfolio/06_brinson_performance_attribution.md) | 對沖績效 Brinson 歸因分析與動態 Tau 自我進化閉環 | Alpha vs Hedge 正交分解, 對沖有效性公式, 7 日線性加權動態 Tau 自我調適閉環 | `market_analysis/hedging.py` |
| R07 | [`07_downside_risk_sortino_var_cvar.md`](risk_portfolio/07_downside_risk_sortino_var_cvar.md) | 下行風險評估體系：索提諾比率為主判讀指標，MDD 與 VaR / CVaR 為輔；Sharpe 降為回測描述 | 全樣本分母下行差 (MAR = $R_f$), 歷史模擬 VaR95 / CVaR95 (樣本 $\ge 60$), 下行差對齊的減碼 B&H 對照組 $w = DD_{\text{策略}}/DD_{\text{B\&H}}$ | `market_analysis/downside_risk.py` |

---

### 3.5 總體經濟、事件日曆與輿情預測 (`docs/macro_sentiment/`)

本模組跨越傳統純技術分析視角，整合利率期貨隱含降息機率、SEC 監管申報、商品期貨與預測市場訊號。

| 序號 | 技術規格書檔案 | 核心主題與量化突破 | 關鍵量化門檻與約束 | 核心對應程式碼 |
|:---|:---|:---|:---|:---|
| M01 | [`01_macro_escape_top_matrix.md`](macro_sentiment/01_macro_escape_top_matrix.md) | 宏觀逃頂推演矩陣與流動性退潮防禦 | CME ZQ 30 天期聯邦基金期貨反推, 利率倒掛壓縮模型, 情境 6 逃頂 SPY 保護性 Put | `nexus_edge_scraper/local_api/macro.py` |
| M02 | [`02_sec_filing_moat_scanner.md`](macro_sentiment/02_sec_filing_moat_scanner.md) | SEC 財報護城河自動掃描器與嚴格排除條款 | 每日 08:00 ET 持倉掃描, RAM > 85% 防護, 5 大主題關鍵字錨點, 14 天事件靜默期 | `cogs/trading/fundamental_filing_monitor.py` |
| M03 | [`03_wti_crude_oil_monitor.md`](macro_sentiment/03_wti_crude_oil_monitor.md) | WTI 原油期貨 24/7 監控與板塊衝擊矩陣 | 24/7 半小時 48 時點對齊, 00:00–06:00 ET 靜默保護, 階梯油價風險權重 $w_{\text{oil}}$ | `cogs/trading/wti_monitor.py` |
| M04 | [`04_polymarket_vwbp_sentiment_radar.md`](macro_sentiment/04_polymarket_vwbp_sentiment_radar.md) | Polymarket VWBP 加權勝率與雙頁籤輿情共振雷達 | 13 組看跌語義反轉, 保底名義流動性加權 VWBP, 雙頁籤就地切換與三維共振雷達 | `cogs/unified_terminal/utils.py` |
| M05 | [`05_liquidity_regime_and_macro_surprise.md`](macro_sentiment/05_liquidity_regime_and_macro_surprise.md) | 央行淨流動性體制與宏觀預期差標準化 | 淨流動性 WALCL-WTREGEN-RRPONTSYD, 13 週變更率, 流動性三態狀態機, 12 期滾動 Z-Score, NFCI 動態 ERP 擾動 | `market_analysis/fundamental_pipeline/liquidity_regime.py` |
| M06 | [`06_sec_event_stream_and_governance_gate.md`](macro_sentiment/06_sec_event_stream_and_governance_gate.md) | SEC 申報直連、內部人交易與治理審查閘門（平日 07:00–20:00 ET 每整點同步，預設乾跑） | 限速 8 req/s, 1.5MB 截斷, defusedxml 解析, SGML 表頭權威受理時間, 4.02 CRITICAL / 5.02 預設 REVIEW 審查 30 天, 4/A 去重與 CIK 身分鍵, 10b5-1 聚類增持, 13D 5 個 SEC 營業日審查 | `market_analysis/fundamental_pipeline/sec_item_router.py` |
| M07 | [`07_alt_data_and_channel_checks.md`](macro_sentiment/07_alt_data_and_channel_checks.md) | 實體替代數據攝取與 17 條產業鏈因果檢驗（NYSE 交易日 18:00 ET 排程寫入） | 17 條產業鏈對照矩陣, 曆季期別對齊與前視防護, SEC XBRL capex/RPO/DIO 單季年增率, 傳導極性, 美股/台股分群等權, CAUSAL 背離度點數, NOWCAST 方向命中率, TSA/FRED/TWSE/TPEx, 實驗性 🧪 標示 | `market_analysis/fundamental_pipeline/channel_check.py` |

---

### 3.6 系統運行管線與工程規範 (`docs/architecture/`)

本模組定義 Nexus Seeker 分散式非同步架構、低記憶體快取策略、降級代理機制與 Discord API 防爆規範。

| 序號 | 技術規格書檔案 | 核心主題與量化突破 | 關鍵量化門檻與約束 | 核心對應程式碼 |
|:---|:---|:---|:---|:---|
| A01 | [`01_dual_watchlist_pipelines.md`](architecture/01_dual_watchlist_pipelines.md) | 雙自選標的心跳管線架構與排程隔離 | 15m 巡邏僅負責任務：總經快取、VIX 警報、edge 同步與 DDP（高 IV 自動推播與雷達 DM 已移除）；30m 管線負責 UOA 快取刷新與牆突破 T+1 推播引擎收斂；統一自選進場／出場已由推播引擎 v2.2（Tier 1／第 0 段探針／RS 龍頭零股／通道 4／新股輕倉事件例外 `IpoLightEventPhase`）承擔；另含 `/x` 批次雷達細分主題漲幅共振警示（`market_analysis/theme_resonance.py`） | `market_analysis/intraday_pipeline/pipeline.py`、`market_analysis/theme_resonance.py` |
| A02 | [`02_pre_market_cache_aside.md`](architecture/02_pre_market_cache_aside.md) | 盤前 08:45 預熱與 SQLite Cache-Aside 機制 | 08:45 ET 盤前全標的預熱, 30s 冷卻, 2% 價格偏離度重算, SingleFlight 併發摺疊 | `cogs/trading/pre_market.py` |
| A03 | [`03_dual_service_and_proxy.md`](architecture/03_dual_service_and_proxy.md) | 雙服務架構與三階式降級代理 | 第 1 階 Edge 快照 $\to$ 第 2 階 Playwright 實時 Scrape $\to$ 第 3 階 本地 yfinance 直連 | `services/market_data_service/options.py` |
| A04 | [`04_engineering_standards.md`](architecture/04_engineering_standards.md) | 量化系統工程規範與 Discord 防爆分頁原則 | 10 標的分頁 (37.7% 安全裕度), `chunk_embeds` 雙約束背包, 單訊息就地換頁 | `cogs/embed_builders/market_embeds.py` |
| A05 | [`05_calibration_harness_and_forward_collection.md`](architecture/05_calibration_harness_and_forward_collection.md) | 回測校準工具與前向蒐集管線 | 次一根開盤進場無前視, 方向中性 $\pm k\,\text{ATR}_{1D}$ 屏障標註, 2025 全量多資產轉倉回測基準, Wilson + 交易日叢集 bootstrap, $n \ge 100$／收縮 $n_0 = 200$, 只產報告不改參數 | `calibration/pipeline.py` |
| A06 | [`06_fundamental_pipeline_and_event_clock.md`](architecture/06_fundamental_pipeline_and_event_clock.md) | 基本面分析管線與事件時鐘架構 | 5 分鐘固定巡邏步長, 開閉原則全域時鐘註冊表, 15 分鐘時間桶去重, 80 檔持倉優先標的池 | `market_analysis/fundamental_pipeline/event_clock.py` |
| A07 | [`07_outbound_rate_gate.md`](architecture/07_outbound_rate_gate.md) | 對外 API 統一限流閘門（RateGate） | 雙通道優先佇列（互動永遠優先）, 滑動窗口 $N(t) < W - R$ 互動保留額, 配額於核發當下才扣, 全域 429 冷卻指數退避, 排隊逾時與佇列深度上限 | `services/rate_gate.py` |

---

## 4. 三大多維專業導讀路徑

為協助不同專業背景之讀者快速建立完整的知識圖譜，本技術文檔庫精心設計了 3 條專業導讀路徑：

### 路徑一：實盤操盤手與交易執行路徑 (Trader / Execution Path)
*目標客群：日間交易員、美股期權實盤操盤手、宏觀對沖決策者。*

```mermaid
graph LR
    P1_1["1. 判盤路由<br/>(01_regime_routing_matrix.md)"] --> P1_2["2. 進場判定<br/>(10_multi_timeframe_squeeze_entry / 11_push_engine_v22 / 03_left_side / 07_short_side)"]
    P1_2 --> P1_3["3. 資金與部位管理<br/>(02_vix_battle_ladder_and_kelly.md)"]
    P1_3 --> P1_4["4. 防洗盤與出場<br/>(05_dual_track_anti_washout.md)"]
    P1_4 --> P1_5["5. 獲利動態轉倉<br/>(04_dynamic_rollover_state_machine.md)"]
```

1. **宏觀環境辨識**：先閱讀 [`01_regime_routing_matrix.md`](strategies/01_regime_routing_matrix.md)，掌握當前市場處於六大 Regime（6-Regime）的哪一個狀態。
2. **戰術進場過濾**：
   - 若為多頭建倉與擠壓突破態，依循 [`10_multi_timeframe_squeeze_entry.md`](strategies/10_multi_timeframe_squeeze_entry.md) 與 [`11_push_engine_v22.md`](strategies/11_push_engine_v22.md) 執行判定（原 [`02_right_side_momentum_ironclad.md`](strategies/02_right_side_momentum_ironclad.md) 多頭建倉判定已退役，僅條件五仍由左側／做空共用）。
   - 若為超跌接刀態，依循 [`03_left_side_mean_reversion_ironclad.md`](strategies/03_left_side_mean_reversion_ironclad.md) 執行左側均值回歸六重檢核。
3. **資金配置與下注**：參閱 [`02_vix_battle_ladder_and_kelly.md`](risk_portfolio/02_vix_battle_ladder_and_kelly.md)，依據 VIX 戰情階梯與分數凱利公式計算最佳名義部位。
4. **即時持倉防守**：依循 [`05_dual_track_anti_washout_stop_loss.md`](strategies/05_dual_track_anti_washout_stop_loss.md)，落實實體 15m K 線收盤防守線與 3.0x ATR 瞬時熔斷線。
5. **終局管理與轉倉**：參閱 [`04_dynamic_rollover_state_machine.md`](strategies/04_dynamic_rollover_state_machine.md) 與 [`04_ditm_convexity_profit_lock.md`](risk_portfolio/04_ditm_convexity_profit_lock.md)，實現利潤鎖定與合約到期前主動展期。

---

### 路徑二：做市商微觀結構與量化風控研究員路徑 (Microstructure & Quant Risk Path)
*目標客群：金融工程師 (MFE)、期權做市商策略研究員、風險管理總監 (CRO)。*

```mermaid
graph LR
    P2_1["1. 做市商拓撲與約束<br/>(01_gex_topology & 02_wall_physical)"] --> P2_2["2. 訂單流與動態演化<br/>(03_gamma_flip & 04_uoa_notional)"]
    P2_2 --> P2_3["3. 隱含波幅與痛點引力<br/>(02_expected_move & 03_skew_pcr)"]
    P2_3 --> P2_4["4. 跨資產風控敏感度<br/>(01_beta_weighted_greeks.md)"]
    P2_4 --> P2_5["5. 資本效率與績效歸因<br/>(03_aroc & 06_brinson_performance)"]
```

1. **微觀結構物理邊界**：研讀 [`01_gex_topology_and_walls.md`](microstructure/01_gex_topology_and_walls.md) 與 [`02_wall_physical_constraints.md`](microstructure/02_wall_physical_constraints.md)，理解做市商機械化避險原理與 $K < \text{Spot}$ 底牆定理。
2. **零交叉點與機構金流**：研讀 [`03_gamma_flip_estimation.md`](microstructure/03_gamma_flip_estimation.md) 與 [`04_uoa_notional_and_paced_ratio.md`](microstructure/04_uoa_notional_and_paced_ratio.md)，掌握 Gamma 翻轉演算法與盤中累積時間進度正規化。
3. **波動率偏斜與風險共振**：研讀 [`02_expected_move_and_max_pain.md`](valuation_pricing/02_expected_move_and_max_pain.md) 與 [`03_skew_pcr_divergence_confluence.md`](valuation_pricing/03_skew_pcr_divergence_confluence.md)，剖析末日對沖磁吸與三重結構性風險合流。
4. **投資組合二階連鎖律**：研讀 [`01_beta_weighted_greeks.md`](risk_portfolio/01_beta_weighted_greeks.md)，推導跨資產二階 Gamma 平方加權證明。
5. **資本效率與閉環優化**：研讀 [`03_aroc_capital_efficiency.md`](risk_portfolio/03_aroc_capital_efficiency.md) 與 [`06_brinson_performance_attribution.md`](risk_portfolio/06_brinson_performance_attribution.md)，掌握 AROC 門檻與動態 Tau 參數演進閉環。

---

### 路徑三：系統架構師與量化工程師路徑 (System Architecture & Engineering Path)
*目標客群：分散式後端工程師、量化系統架構師、網站可靠性工程師 (SRE)。*

```mermaid
graph LR
    P3_1["1. 雙服務與降級代理<br/>(03_dual_service_and_proxy.md)"] --> P3_2["2. SQLite 預熱與快取<br/>(02_pre_market_cache_aside.md)"]
    P3_2 --> P3_3["3. 心跳排程與解耦隔離<br/>(01_dual_watchlist_pipelines.md)"]
    P3_3 --> P3_4["4. Discord 防爆與工程規範<br/>(04_engineering_standards.md)"]
    P3_4 --> P3_5["5. 跨進程資料庫遷移引擎<br/>(04_engineering_standards.md)"]
```

1. **微服務邊界與降級策略**：研讀 [`03_dual_service_and_proxy.md`](architecture/03_dual_service_and_proxy.md)，理解 `nexus_core` 與 `nexus_edge_scraper` 職責分離及三階式降級穿透機制。
2. **快取穿透防護與預熱**：研讀 [`02_pre_market_cache_aside.md`](architecture/02_pre_market_cache_aside.md)，掌握盤前 08:45 ET 批次計算、SingleFlight 併發請求摺疊與價格偏離快取自癒。
3. **高併發定時任務排程**：研讀 [`01_dual_watchlist_pipelines.md`](architecture/01_dual_watchlist_pipelines.md)，掌握 15m 巡邏與 30m 深度掃描管線在資料來源、記憶體快取與通知頻道的完全隔離。
4. **前端交互與防爆分頁**：研讀 [`04_engineering_standards.md`](architecture/04_engineering_standards.md)，掌握 Discord API 4096 字元限制下之雙約束背包演算法、單訊息就地換頁以及 SQLite 遷移引擎自癒。
5. **參數校準與前向蒐集**：研讀 [`05_calibration_harness_and_forward_collection.md`](architecture/05_calibration_harness_and_forward_collection.md)，掌握哪些門檻現在就能回測、哪些只能從前向蒐集取得證據，以及「工具只產報告、人工審核後才改常數」的流程。

---

## 5. 跨模組核心量化不變量與防禦鐵律

在 Nexus Seeker 的整個系統生命週期中，以下 5 項核心量化不變量貫穿各模組，構成無法被任何單一訊號覆蓋的最高風控約束：

1. **做市商支撐底牆物理約束 (Support Wall Physical Constraint)**：
   $$\text{Support Wall} = \operatorname{argmax}_{K < \text{Spot}} \left( \text{Net GEX}(K) \right)$$
   任何高於當前現價之巨額正 GEX 峰值僅能被歸類為阻力牆（Call Wall），嚴禁誤判為支撐底牆。

2. **異常訂單流時段正規化 (UOA Paced Ratio Normalization)**：
   $$\text{Notional} = \text{Trade Price} \times \text{Volume} \times 100, \quad \text{paced\_ratio} = \frac{\text{Volume} / \text{OI}}{\max(\tau_{\text{elapsed}}, 0.05)}$$
   以全日外推異常倍數消除盤中時間累積所帶來的假異常或漏判。

3. **雙軌動態防洗盤停損機制 (Dual-Track Anti-Washout Framework)**：
   - **結構性防守軌道**：$P_{\text{stop1}} = \text{Support Wall} - 0.5 \times \text{ATR}_{15m}$（現貨嚴守 15 分鐘實體 K 線收盤價；期權即時貫穿）。
   - **極端熔斷軌道**：$P_{\text{stop2}} = \text{Support Wall} - 3.0 \times \text{ATR}_{15m}$（無條件市價清倉熔斷）。

4. **跨資產投資組合二階連鎖律 (Beta-Weighted Second-Order Portfolio Greeks)**：
   $$\Gamma_{\text{SPY}, i} = \Gamma_i \cdot \left(\beta_i \frac{S_i}{S_{\text{SPY}}}\right)^2$$
   個股期權二階 Gamma 換算至基準資產 SPY 時，其換算因子必須平方，確保大盤極端波動下對沖組合的凸性精確度。

5. **做市商負 Gamma 踩踏賣方一票否決 (Short Gamma Seller Lockout Gate)**：
   $$\text{Net GEX} < 0 \quad \lor \quad \text{Spot} < \text{PutWall} \implies \text{LOCKOUT\_ALL\_SELLERS}$$
   當做市商落入助跌踩踏之負 Gamma 泥淖時，一票否決所有期權賣方開倉指令（包含 CSP 與 Naked STO），防範極端流動性枯竭風險。

---

## 6. 文件版本與維護指引

- **品質核銷保證**：本文件庫已透過專案專屬之自動化完整性檢核腳本進行嚴格驗證：
  ```bash
  python3 scripts/verify_docs_integrity.py
  ```
- **代碼同步維護合約**：任何對 `nexus_core` 內部具名常數、量化門檻、排程週期或資料庫結構之修改，均須同步更新對應之技術規格書，並通過 7 大自動化完整性檢查電池（Batteries），以確保量化系統的一致性與生產安全。

---

## 7. 平台工程與使用者體驗系統 (`docs/platform/`)

本節為**補充性文件**，涵蓋非量化模型、但同樣重要的平台功能與使用者體驗系統（Discord 互動介面、排程報告、通知偏好、委託單管理等）。這些文件**不計入**上方核心量化規格書 SSOT，格式較自由（不強制 LaTeX／Mermaid／具名常數表三件套），但同樣要求 100% 繁體中文與有效的內部連結。

| 檔案 | 核心主題 |
|:---|:---|
| [`platform/01_analyst_agent_reporting.md`](platform/01_analyst_agent_reporting.md) | Analyst Agent 報告排程：盤前財報／估值調整、盤後綜合風險結算、正式路徑與孤兒路徑辨識 |
| [`platform/02_order_management_and_telemetry.md`](platform/02_order_management_and_telemetry.md) | 委託單管理資料庫與 UI、遙測定價對齊引擎三向量 |
| [`platform/03_notification_center.md`](platform/03_notification_center.md) | 互動設定架構、依下行風險影響分組的 6 模組 25 頻道通知中心、由屬性衍生的預設情境（含 B&H 防守） |
| [`platform/04_calendar_translation_engine.md`](platform/04_calendar_translation_engine.md) | 事件日曆共用閘道、249 項總經事件中英對照與 34 位聯準會官員演講解析引擎 |
| [`platform/05_embed_architecture_and_dm_queue.md`](platform/05_embed_architecture_and_dm_queue.md) | Embed 輸出集中化規範、`NexusEmbed` 視覺一致性、持久化 DM 佇列投遞層 |
| [`platform/06_price_volume_alert_system.md`](platform/06_price_volume_alert_system.md) | **已退役（v106）**：原個股 15 分鐘價量突破警報系統退役紀錄，保留 `price_volume_alert.py` 15m 已收盤 K 棒與同時段量能共用工具 |
| [`platform/07_alpaca_realtime_stream.md`](platform/07_alpaca_realtime_stream.md) | Alpaca 即時 1 分 K 串流：動態訂閱、Forward Fill、資料完整性不變式、`get_quote` Tier 0 與 15m 影子比對 |
| [`platform/08_scheduled_jobs_and_background_pipelines.md`](platform/08_scheduled_jobs_and_background_pipelines.md) | 背景排程與系統自動化管線：24 小時全景排程時間軸矩陣、15+ 背景任務規格、快取錯開調度與守護行程 |

---

## 8. 維運部署、指令與開發指南 (`docs/guides/`) 及歷史稽核歸檔

本節索引日常部署維運、完整指令清單、Docker 與 Git Worktree 開發手冊，以及已封存之歷史稽核報告。這些文件同樣**不計入**上方 46 篇核心量化規格書 SSOT，惟需維持 100% 繁體中文與有效連結。

### 8.1 維運部署與開發指南 (`docs/guides/`)

| 檔案 | 核心主題 |
|:---|:---|
| [`guides/01_deployment_and_operations.md`](guides/01_deployment_and_operations.md) | 部署、系統架構與維運指南：雙服務拓撲與目錄結構、Docker Compose 快速啟動、Cloudflare Access 雙層邊緣存取控制滾動／回滾手冊，以及環境變數完整參考 |
| [`guides/02_command_reference.md`](guides/02_command_reference.md) | 指令參考手冊：全部 53 個 Discord Slash 指令、1 個前綴指令（`!sync`）與主機端開發者 CLI 工具（`nexus_core/cli.py`）完整清單 |
| [`guides/03_development_and_worktree.md`](guides/03_development_and_worktree.md) | 開發、測試與 Git Worktree 多工作區指南：容器化 Mypy／Pytest、品質門檻與 6 個 AST 架構不變式測試、純文件豁免規則及 Bare Repo Worktree 工作流 |

### 8.2 歷史稽核歸檔

| 檔案 | 歸檔說明 |
|:---|:---|
| [`audit_heartbeat_2.0.md`](audit_heartbeat_2.0.md) | **歷史快照（2026-09-11，不再更新）**：原標的分析中心 2.0 每 30 分鐘戰場心跳全鏈路 35 項缺陷稽核報告（該心跳 DM 已移除，現行行為見 [`architecture/01_dual_watchlist_pipelines.md`](architecture/01_dual_watchlist_pipelines.md)） |
