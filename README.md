<p align="center">
  <img src="assets/hero.png" alt="Nexus Seeker" width="140" />
</p>

<h1 align="center">🌌 Nexus Seeker</h1>

<p align="center">
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white" alt="Python 3.12" /></a>
  <a href="docs/guides/01_deployment_and_operations.md"><img src="https://img.shields.io/badge/Docker-Ready-2496ED?logo=docker&logoColor=white" alt="Docker Ready" /></a>
  <a href="docs/README.md"><img src="https://img.shields.io/badge/Version-v1.21.0-6E56CF" alt="Version v1.21.0" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-green.svg" alt="License MIT" /></a>
</p>

<p align="center"><strong>給「Buy &amp; Hold 加上期權」投資人的個人化風險顧問。</strong></p>

Nexus Seeker 將做市商 GEX 結構、總經日曆、SEC 財報與預測市場數據，接到你自己的持倉、掛單與提領計畫上，透過 Discord 主動告知部位是否逼近結構失效、壓力情境下還能支撐幾年提領，以及自選標的何時出現進場條件。它**不替你下單、不承諾勝率**，也不取代你的選股判斷。

---

## 定位與設計原則

| Nexus Seeker 是 | Nexus Seeker 不是 |
|---|---|
| 以**你的部位**為中心的風險告知系統 | 全市場訊號推送服務 |
| 顧問：告知位階、風險與條件是否成立 | 自動交易或代操作引擎 |
| 數據整合層：把分散的資訊收斂到一處 | 機構級數據供應商（見[數據來源與限制](#數據來源與限制)） |
| 可逐欄稽核：推估值一律標註，閘門有前向紀錄 | 黑盒子模型或勝率保證 |

### 適合誰

- 長期持有個股／ETF 為主，自行完成基本面選股的投資人。
- 同時操作期權（買 Call、買 Put 避險、賣 Put、Covered Call），需要掌握 Greeks、IV 與到期風險。
- 帳戶同時是生活費來源，需要估算最壞情境下的可提領年數。
- 習慣使用 Discord，偏好繁體中文介面。

### 設計原則

1. **左尾優先**：截斷下行的推播（保證金、結構失效、財報護城河破滅、提領跑道）不受任何預設情境關閉。
2. **不推你離開自己的策略**：多頭現貨一律以顧問語意呈現目標區與結構失效位階，不發出減碼指令；停利分批類推播在「🧭 B&H 防守」情境預設關閉。
3. **誠實標註**：凡由啟發式規則或代理指標推算的欄位（如 UOA 大單分類），一律註明推估性質，不與一手市場數據混淆。
4. **以 Sortino、MDD 與 CVaR 評估**：永遠附帶 Buy & Hold 對照組，不以勝率作為成效指標。

---

## 核心能力

### 🛡️ 左尾防護（預設開啟，不受預設情境關閉）

| 項目 | 說明 |
|---|---|
| 保證金與槓桿警戒 | 帳戶生存等級的強制平倉與槓桿風險監控 |
| SEC 財報護城河與申報治理 | 每日掃描 10-K／10-Q／8-K 並由 LLM 比對投資假設，同時追蹤申報治理風險 |
| VIX 恐慌與期限結構對沖 | 偵測波動率急升與期限結構倒掛，提供對沖股數與 Delta 再平衡建議 |
| 48 小時事件預警 | 提前提醒自選與持倉標的之財報與重大總經事件 |
| 結構失效與防洗盤停損 | 依 `Put Wall - 1.5 × ATR14` 搭配連續 15 根 1 分鐘收盤確認，期權部位即時判定 |
| 持倉負 Gamma 斷層 | 警示高 IV 環境下的負 Gamma 加速崩跌風險 |
| 30 日滾動回撤與下行風險 | 30 日滾動回撤（MDD）守門，搭配投組 Sortino／MDD／CVaR 階梯警示 |
| 提領跑道 | 以「2008 SPY×Beta」與「2000 QQQ×股票占比」重演取較差者，跌破 3／2／1 年警示並提供賣出清單 |

### 🚀 推播引擎 v2.2 與進場顧問

- **大盤體制路由與模組**：依大盤體制 A／B／C 自動路由 Tier 1／Tier 2／第 0 段探針／通道 4 戰術零股／Long Call 衛星模組／新股輕倉事件例外與 BOXX 現金歸集。
- **多時間框架擠壓進場**：以跨週期 PowerSqueeze 狀態判斷自選標的進場與順勢加碼條件（詳見 [`docs/strategies/10_multi_timeframe_squeeze_entry.md`](docs/strategies/10_multi_timeframe_squeeze_entry.md)）。
- **B&H 目標區與策略路由**：持倉抵達目標區位階時僅作告知；支援切換左側、右側、動態調整與做空路由供期權短線部位使用。

### 🔭 市場結構、基本面與情報

- **標的分析中心**：報價、Session VWAP、GEX 拓撲、Gamma Flip、Put／Call Wall、Skew、UOA 權利金，支援多標的批次雷達與細分主題漲幅共振警示。
- **總經情報中心**：整合 SPX、VIX 期限結構、US10Y、CME FedWatch、FRED 指標與央行淨流動性。
- **總經與財報日曆**：內建 **249** 項總經事件與 **34** 位聯準會官員中文化名稱，提供 **30 日前瞻（顯示前 15 筆）**。
- **基本面雷達與事件管線**：整合 SEC 8-K 財報預期差、17 條實體產業鏈驗證、估值指標與治理閘門。
- **Polymarket 預測市場**：成交量加權看多勝率（VWBP），供按需查詢與快照整合，不主動推播。
- **WTI 原油雙軌警報**：依絕對價位與短週期波動雙軌觸發，標註能源關聯持倉。

### 💼 持倉、掛單與期權工具

- **交易員看板與戰報**：現貨與期權混合持倉看板；盤前與盤後戰報含 **Brinson 代理歸因**與板塊資金流向。
- **掛單遙測與壓力測試**：即時追蹤待成交掛單與現價距離，並評估 GTC 掛單成交後的現金赤字。
- **期權工具組**：Greeks What-if 事件模擬、Covered Call 解套與次交易日平倉排程、−3x 反向 ETF 無條件清倉排程，以及 IV Rank、Skew 與 Max Pain 掃描。
- **虛擬交易室（VTR）**：紙上交易與對沖歸因沙盒，盤中靜默管理、不主動推播，績效可按需查詢。

### 🔔 分層通知管理

將 **25 個推播頻道**分為 6 大模組：🛡️ 左尾防護、🚀 上行捕捉、✂️ 上行削減、📡 盤中情報、🌐 全天候情報、📋 **定時戰報與系統**。

提供 4 個互動預設情境：**🧭 B&H 防守**（建議）、🎯 精準交易、🔕 盤中靜音、🛡️ 戰備全開（另備程式用 `all_off`）；其中 **11 個左尾防護頻道**永不受預設情境關閉。

---

## 數據來源與限制

Nexus Seeker 採用免費或低成本數據源，使用前請留意以下邊界：

| 項目 | 來源 | 限制 |
|---|---|---|
| 報價與 K 線 | Finnhub、yfinance、Alpaca（選用即時 1 分 K 串流；核心端受阻時改由 edge 代抓） | 非交易所直連；盤前盤後可能延遲 |
| 期權鏈與 GEX 結構 | yfinance 期權鏈自行計算 | OI 為每日更新，盤中牆位不反映當日新增部位 |
| UOA 大單分類 | 期權鏈成交量與 OI 啟發式推估 | 非交易所逐筆成交流，僅供參考 |
| 總經與替代數據 | CME FedWatch、FRED、TradingView 總經日曆、NY Fed EFFR、CNN Fear & Greed、Polymarket、TWSE／TPEx、TSA | 部分總經序列為週更或月更 |
| 財報與申報文件 | SEC EDGAR（edge 服務擷取，LLM 輔助判讀） | 投資假設比對依賴 LLM 推論 |

**關於擇時效果**：專案內部回測（2007–2025 日線、2022–2025 多資產）顯示，各種擇時與進出場規則**都未能穩定勝過**同等曝險的 Buy & Hold，降低回撤最可靠的方式仍是固定資產比例配置（詳見 [`docs/strategies/09_static_allocation_rebalance.md`](docs/strategies/09_static_allocation_rebalance.md)）。請將本系統視為**風險告知與省時工具**，而非超額報酬來源。

---

## 文件導覽

| 文件 | 內容 |
|---|---|
| [`docs/guides/01_deployment_and_operations.md`](docs/guides/01_deployment_and_operations.md) | 雙服務架構、目錄結構、Docker 部署、環境變數與 Cloudflare Access |
| [`docs/guides/02_command_reference.md`](docs/guides/02_command_reference.md) | 53 個 Discord Slash 指令、`!sync` 與主機端 CLI 完整手冊 |
| [`docs/guides/03_development_and_worktree.md`](docs/guides/03_development_and_worktree.md) | Docker 開發測試、型別檢查、品質門檻與 Git Worktree 工作流 |
| [`docs/README.md`](docs/README.md) | 46 篇核心量化技術規格書與平台文件全景導讀 |
| [`CONTRIBUTING.md`](CONTRIBUTING.md) | 貢獻指南、分支規範與 PR 審查流程 |
| [`AGENTS.md`](AGENTS.md) | 系統架構不變式與工程開發守則 |

---

## 授權條款

本專案採用 [MIT License](LICENSE) 授權。本專案內容與推播資訊不構成投資建議，所有交易決策與風險均由使用者自行承擔。
