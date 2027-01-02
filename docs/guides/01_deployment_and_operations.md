# 部署、系統架構與維運指南

本文件彙整 Nexus Seeker 的雙服務系統架構、專案目錄結構、Docker Compose 快速部署、Cloudflare Access 邊緣存取控制滾動／回滾手冊，以及完整的環境變數參考（以 `HEAD` `f55a63bc` 為準）。

量化模型、策略規格與回測結論請參閱 [`../README.md`](../README.md)；雙服務代理與邊緣驗證機制細節請參閱 [`../architecture/03_dual_service_and_proxy.md`](../architecture/03_dual_service_and_proxy.md)；開發規範請參閱 [`../../AGENTS.md`](../../AGENTS.md)。

---

## 1. 系統架構

系統採雙服務架構，可部署於低記憶體 VPS：

- **`nexus_core/`**：主 Discord Bot。負責 slash commands、背景排程、風控引擎、持久化 DM 推播佇列、SQLite leader lock 與主 SQLite 資料庫。多使用者掃描以標的層級去重，盤前 08:45 ET 預熱快取。
- **`nexus_edge_scraper/`**：邊緣爬蟲服務（FastAPI + Playwright）。隔離高耗能的網頁渲染與容易被封鎖的作業（SEC 財報擷取、FedWatch、總經日曆），在核心端 yfinance 遭機房 IP 封鎖時代抓 K 線與期權鏈，並維護本地 SQLite GEX／期權鏈快照快取，透過 Cloudflare Tunnel 提供給 Core 呼叫。

```mermaid
graph TD
    User((Discord User))

    subgraph Core["nexus_core (Discord Bot)"]
        Bot["NexusBot"]
        Cogs["Cogs (11 extensions): unified_terminal / terminal / trading / analyst_agent / intelligence / sentiment / hedging / calendar / order_ui / cc_recovery / fundamental_terminal"]
        Services["Services: market_data_service / rate_gate / edge_auth / alpaca_stream_service / alt_data_service / polymarket_service / hedge_monitor_service / fundamental_service / sec_edgar_client / notification_dispatcher / calendar_service / llm_service / memory_manager"]
        Queue["Persistent DM Queue"]
        Leader["SQLite Leader Lock"]
        DB[("SQLite (nexus_data.db)")]
    end

    subgraph Edge["nexus_edge_scraper (FastAPI)"]
        EdgeAPI["FastAPI + Playwright + Scheduler"]
        EdgeDB[("SQLite (edge_cache.db)")]
        Tunnel["Cloudflare Tunnel (cloudflared)"]
    end

    User --> Bot
    Bot --> Cogs
    Cogs --> Services
    Services --> DB
    Queue --> DB
    Leader --> DB
    Queue --> User

    Services -->|"X-Edge-Token + CF Access"| Tunnel
    Tunnel --> EdgeAPI
    EdgeAPI --> EdgeDB
```

### 已載入的 Cogs（共 11 個延伸模組，`nexus_core/bot.py:289-299`）

1. `cogs.unified_terminal`：整合終端（`/x`、`/market`、批次掃描、雷達與深度剖析視圖）
2. `cogs.terminal`：帳務、持倉、期權部位、自選標的、轉倉與 `/sys_health` 診斷指令
3. `cogs.trading`：背景排程、盤前／盤後、推播引擎、持倉監控與管理員指令
4. `cogs.analyst_agent`：LLM 分析師代理人與摘要
5. `cogs.intelligence`：情報與市場訊息整合
6. `cogs.sentiment`：輿情與新聞掃描
7. `cogs.hedging`：對沖紀錄與結算指令
8. `cogs.calendar`：財報與總經事件日曆
9. `cogs.order_ui`：掛單看板與互動面板
10. `cogs.cc_recovery`：Covered Call 救援與調整工具
11. `cogs.fundamental_terminal`：基本面事件與財報終端

---

## 2. 專案目錄結構

> 注意：`nexus_edge_scraper/local_api/` 為 FastAPI 路由與驗證套件目錄（包含 `__init__.py`、`auth.py`、`cache_and_sync.py`、`fundamental.py`、`json_safe.py`、`macro.py`、`macro_calendar.py`），並非單一模組檔案。

```text
nexus-seeker/
├── nexus_core/                    # 核心 Discord Bot 服務
│   ├── bot.py                     # Bot 進入點、11 個 Cog 載入、leader lock 與健康監控
│   ├── config.py                  # 環境變數／Docker Secrets 讀取與全域參數設定
│   ├── main.py                    # 啟動入口
│   ├── cli.py                     # CLI 工具入口
│   ├── docker-compose.yml         # Core Docker Compose 部署定義（mem_limit: 850m）
│   ├── .env.example               # Core 環境變數範本
│   ├── cogs/                      # Discord 指令、背景排程與 UI 元件
│   │   ├── embed_builders/        # Discord Embed／ANSI 建構子套件
│   │   ├── terminal/              # 帳務、持倉、部位、自選、設定與 sys_health
│   │   ├── unified_terminal/      # 統一終端、雷達、批次掃描與標的分析視圖
│   │   └── trading/               # 推播引擎、監控排程、基本面管線與管理員指令
│   ├── market_analysis/           # 量化引擎（掃描管線、提領跑道、總經訊號、微結構）
│   ├── services/                  # 外部 API 與核心背景服務封裝
│   │   └── market_data_service/   # 統一市場資料層（含 Yahoo/Edge 降級與節流）
│   ├── database/                  # SQLite Schema、遷移、leader lock 與通知頻道定義
│   ├── risk_engine/               # 風控路由（自選標的戰術路由 nro.py）
│   ├── calibration/               # 離線回測、前向驗證與校準管線
│   ├── models/                    # 資料模型與 Pydantic Schema（asset/execution/quant/schemas）
│   ├── scripts/                   # 回測、演練與線上稽核腳本
│   ├── ui/                        # ANSI 格式化與表格渲染
│   └── tests/                     # 單元與整合測試
├── nexus_edge_scraper/            # 邊緣爬蟲服務（FastAPI + Playwright）
│   ├── local_api/                 # FastAPI 路由與驗證套件
│   │   ├── __init__.py            # App 組裝與路由註冊（停用 /docs、/redoc、/openapi.json）
│   │   ├── auth.py                # require_edge_token 應用層標頭驗證（secrets.compare_digest）
│   │   ├── cache_and_sync.py      # GEX／期權鏈快取查詢與自選標的同步端點
│   │   ├── fundamental.py         # 基本面與 SEC 擷取端點
│   │   ├── json_safe.py           # JSON 安全序列化工具
│   │   ├── macro.py               # 總經與 FedWatch 端點
│   │   └── macro_calendar.py      # 總經日曆爬蟲端點
│   ├── gex_scraper.py             # 期權鏈與 GEX 快照計算爬蟲
│   ├── yf_api.py                  # Yahoo Finance K 線／期權代理端點
│   ├── scheduler.py               # 定期輪詢與 GEX 歷史保留期清理排程
│   ├── database.py                # Edge 本地 SQLite 快取（edge_cache.db，WAL 模式）
│   ├── pin_noise.py               # 週選釘住量測與 CallWall 修正
│   ├── section_extractor.py       # SEC 財報結構化段落擷取
│   ├── docker-compose.yml         # Edge + cloudflared Compose 定義（僅綁 127.0.0.1:8000）
│   ├── .env.example               # Edge 環境變數範本
│   └── tests/                     # 爬蟲端測試
├── scripts/                       # 輔助腳本與工具（文件檢查、Docker 測試、worktree）
├── docs/                          # 技術規格、策略文件與維運指南
│   ├── architecture/              # 系統架構規格
│   └── guides/                    # 部署與維運指南（本文件）
├── AGENTS.md                      # 專案開發規範與測試要求
└── README.md                      # 專案總覽
```

---

## 3. 快速上手與 Docker 部署

專案以 Docker 部署；`nexus_core` 的 SQLite 資料庫存於 Named Volume `nexus_data`（掛載至 `/app/data`），並設 `TZ=America/New_York`。`nexus_edge_scraper` 與 `cloudflared` Sidecar 透過 Compose 內部網路互連，主機埠僅綁定 `127.0.0.1:8000`。

### 3.1 必備條件

- Docker 與 Docker Compose
- Discord Bot Token（`DISCORD_TOKEN`）
- Finnhub API Key（`FINNHUB_API_KEY`）
- Cloudflare Tunnel Token（邊緣爬蟲用，`CF_TUNNEL_TOKEN`）
- 邊緣存取權杖 `EDGE_API_TOKEN`（強烈建議；兩端共用，設定順序見第 4 節）

### 3.2 啟動 `nexus_edge_scraper`

```bash
git clone https://github.com/star-netrunners/nexus-seeker.git
cd nexus-seeker/nexus_edge_scraper

cp .env.example .env
# 編輯 .env 設定 CF_TUNNEL_TOKEN（首次部署的 EDGE_API_TOKEN 請先參照第 4 節滾動順序）

docker compose up -d --build
```

### 3.3 啟動 `nexus_core`

取得 `nexus_edge_scraper` 的 Cloudflare Named Tunnel 公網 HTTPS URL 後填入 Core 的 `.env`：

```bash
cd ../nexus_core

cp .env.example .env
# 編輯 .env 填入 DISCORD_TOKEN、FINNHUB_API_KEY、TUNNEL_URL

docker compose up -d --build
```

### 3.4 首次 Discord 設定（建議順序）

1. `/settings`：配置風險上限、提領參數（每月支出、提領額、基準月、提領月份、稅務預留比例、現金儲備）、交易策略（`RIGHT_SIDE`／`LEFT_SIDE`／`SHORT_SIDE`／`DYNAMIC`）、Regime 配置模式（`regime_profile_mode`）以及盤中掃描器開關（`intraday_scanners`）。總資金 `capital` 會由持倉與現金**自動計算**，不可手動覆寫（`nexus_core/cogs/terminal/settings.py:66-70`）。
2. `/add_holding`、`/add_trade`：登錄現貨與期權持倉。
3. `/add_watch`：加入自選標的（可一次加入多檔）。
4. `/notif_settings`：套用「🧭 B&H 防守」情境，再依需要微調。

---

## 4. 邊緣存取控制與 Cloudflare Access 維運手冊

邊緣服務的 API 需同時通過兩層驗證：應用層 `X-Edge-Token`（由 `EDGE_API_TOKEN` 設定）與 Cloudflare Access service token（由 `CF_ACCESS_CLIENT_ID`／`CF_ACCESS_CLIENT_SECRET` 設定）。雙層驗證架構與 AST 不變式細節見 [`../architecture/03_dual_service_and_proxy.md#54-邊緣存取控制雙層驗證`](../architecture/03_dual_service_and_proxy.md#54-邊緣存取控制雙層驗證)。

### 4.1 滾動順序（不可顛倒）

1. **兩端皆留空部署新版本**：行為與舊版相同（edge 為 fail-open）。
2. **先設定 core**：產生權杖 `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`，將 `EDGE_API_TOKEN` 交給 core。此時 edge 仍為 fail-open，會忽略該標頭。
   - 正式環境（Docker Swarm，見 `.github/workflows/deploy.yml`）：映像不含 `.env`，設定只來自 Swarm secrets。在 GitHub repository secrets 新增 `EDGE_API_TOKEN`，再重新部署 core（推送 `v*` tag 或重跑 deploy workflow）。**編輯 `.env` 對正式環境無效。**
   - 本機／compose：在 `nexus_core/.env` 設定 `EDGE_API_TOKEN` 後重啟 core。
3. **再設定 edge**：在 edge 設定相同的 `EDGE_API_TOKEN` 並重啟，開始強制驗證。
4. **最後設定 Cloudflare Access**：建立 service token，將 `CF_ACCESS_CLIENT_ID`／`CF_ACCESS_CLIENT_SECRET` 以步驟 2 相同方式交給 core（正式環境為 GitHub secrets 加重新部署；本機為 `.env`），**之後**才建立 Access application 與 Service Auth policy。

**為何必須維持此順序**：若 edge 先強制驗證而 core 尚未持有權杖，core 會收到 401，依既有降級邏輯改走本地 yfinance 直連；而資料中心 IP 正是被封鎖的來源，直連容易失敗。Access 也是同理：先啟用 policy 而 core 尚無 Client ID／Secret，請求會在 Cloudflare 被拒。

### 4.2 回滾順序（與上相反）

先停用 Cloudflare Access policy → 清空 edge 的 `EDGE_API_TOKEN` 並重啟 edge → 最後才視需要清除 core 的權杖。

### 4.3 驗證方式

將 `edge.example.com` 換成實際的 edge hostname，權杖以環境變數帶入：

```bash
# 1. 無任何驗證標頭：預期 401 或 403
curl -s -o /dev/null -w "%{http_code}\n" https://edge.example.com/api/v1/health/sys

# 2. 只有 X-Edge-Token（尚未設定 Access）：預期 200
curl -s -o /dev/null -w "%{http_code}\n" -H "X-Edge-Token: $EDGE_API_TOKEN" https://edge.example.com/api/v1/health/sys

# 3. 兩層皆帶上：預期 200
curl -s -o /dev/null -w "%{http_code}\n" \
  -H "X-Edge-Token: $EDGE_API_TOKEN" \
  -H "CF-Access-Client-Id: $CF_ACCESS_CLIENT_ID" \
  -H "CF-Access-Client-Secret: $CF_ACCESS_CLIENT_SECRET" \
  https://edge.example.com/api/v1/health/sys
```

此外確認：core 的 `/sys_health` 面板（`nexus_core/cogs/terminal/cog.py:478` 與同目錄 `system.py:34`）可看到 edge 狀態；core log 中沒有 `edge_auth` ERROR。

### 4.4 Cloudflare Access 設定（Zero Trust 儀表板）

1. **建立 service token**：Access → Service credentials → Service Tokens → Create，名稱 `nexus-core`，有效期限可選一年。記下到期日並於到期前輪替。Client ID 與 Client Secret 只會顯示一次，請寫入 core 的設定（見上方步驟 4）。
2. **建立 Application**：Access → Applications → Add → Self-hosted。Application domain 填 edge 的 hostname，path 留空（整個 host）。Session duration 對 service token 無影響。
3. **建立 policy**：Action 選 **Service Auth**，Include → Service Token → `nexus-core`。**不要**新增「Allow everyone」類型的 policy。若需以瀏覽器除錯，可另加一條只允許擁有者 email 的 Allow policy（選用，非必要）。
4. **啟用「對 Service Auth policy 回傳 401」**：在 application 設定中開啟此選項，而非導向登入頁。理由：core 的主要 edge httpx client（`nexus_core/services/market_data_service/_core.py:103`、`nexus_core/market_analysis/index_microstructure.py:1228`）使用 `follow_redirects=True`，若收到登入頁重導向，最後會拿到 200 的 HTML，導致 JSON 解析失敗且難以判讀；開啟後會直接回傳清楚的 401。
5. **Tunnel public hostname**：只指向 edge 的 hostname。compose 部署填 `http://nexus-edge-api:8000`，原生部署填 `http://localhost:8000`。**不要**設定 catch-all 規則。
6. **建議使用新的 hostname**：舊的 hostname 曾提交到本公開 repo（已由 core 相關 PR 移除，但仍存在於 git 歷史中）。建議為 Tunnel 建立新的 hostname，並更新 core 的 `TUNNEL_URL`。

### 4.5 其他注意事項與選用加固

- **原生（非 Docker）執行 edge**（例如 macOS）：uvicorn 請使用 `--host 127.0.0.1`，使埠號無法由區網存取；`cloudflared` 連線至 localhost 即可。
- **選用加固**（非必要）：
  - 將 `cloudflare/cloudflared` 映像固定為特定版本號，不使用 `latest`。
  - **WAF rate-limiting 規則請務必回傳非 429 狀態**（例如 403 或 503）。理由：core 的 `edge_get_yahoo` 會將 edge 回傳的 HTTP 429（`nexus_core/services/market_data_service/_core.py:226-231`）與 JSON `status == "rate_limited"`（`nexus_core/services/market_data_service/_core.py:242-245`）都視為 Yahoo 429，進而啟動全域 Yahoo 冷卻（`60→900` 秒指數退避，定義於 `nexus_core/services/rate_gate.py:296-297`），連本地直連也會一併被阻擋。若 WAF 回傳 429，core 會誤判為 Yahoo 限流。

---

## 5. 環境變數完整參考

`nexus_core/config.py` 透過 `get_env_or_secret()` 讀取設定：優先讀環境變數，若無則嘗試讀取 Docker Secret `/run/secrets/<KEY>`。在正式環境（Docker Swarm，`deploy.yml`）中，設定由 GitHub repository secrets 注入為 Swarm secrets，**不讀取 `.env`**。另須注意：在正式環境（`.github/workflows/deploy.yml:140-144`）中，`ENABLE_ALPACA_STREAM`、`ENABLE_OPTIONS_ROLLOVER_INGESTION` 與 `OPTIONS_ROLLOVER_DRY_RUN` 是透過 GitHub repository variables（`vars.*`）注入，而非 Swarm secrets。

### 5.1 `nexus_core/.env` 核心設定

| 變數名稱 | 必填 | 預設值 | 說明 |
|---|---|---|---|
| `DISCORD_TOKEN` | ✅ 必填 | 無 | Discord 機器人 Token |
| `FINNHUB_API_KEY` | ✅ 必填 | `""` | Finnhub 數據源 API Key；未設定時執行期呼叫 `_get_client()` 會拋出 `RuntimeError`（`nexus_core/services/market_data_service/_core.py:286-287`），對應 `nexus_core/.env.example:12` |
| `DISCORD_ADMIN_USER_ID` | 建議 | `0` | 管理員 Discord 帳號 ID（`nexus_core/config.py:49-53`）；未設定時為 `0`，僅管理員專用指令需要 |
| `TUNNEL_URL` | 選用（啟用 Edge 時必填） | `""` | Edge Scraper 的 Cloudflare Named Tunnel 公開網址（`nexus_core/config.py:62`）；依 `AGENTS.md` 為選用，啟用 Edge 代理時才必填（不建議使用暫時性的 `*.trycloudflare.com`） |
| `EDGE_API_TOKEN` | 建議 | `""` | 應用層權杖，須與 edge 完全相同；未設定時 core 不送 `X-Edge-Token`，edge 將 fail-open（見第 4 節） |
| `CF_ACCESS_CLIENT_ID` | 選用 | `""` | Cloudflare Access service token 的 Client ID；須與 Secret 同時設定才會帶上標頭 |
| `CF_ACCESS_CLIENT_SECRET` | 選用 | `""` | Cloudflare Access service token 的 Client Secret（Zero Trust 儀表板只顯示一次） |
| `FRED_API_KEY` | 選用 | `""` | FRED 官方 API 金鑰；設定後優先走 `api.stlouisfed.org`，留空退回免金鑰的 FRED 圖表 JSON 端點 |
| `LLM_API_BASE` | 選用 | `None` | OpenAI 相容的 LLM API 網址（供 Analyst Agent 與心跳摘要使用） |
| `LLM_MODEL_NAME` | 選用 | `None` | LLM 模型名稱 |
| `API_KEY` | 選用 | `None` | LLM 驗證金鑰 |
| `LOG_LEVEL` | 選用 | `WARNING` | 日誌層級（`DEBUG`、`INFO`、`WARNING`、`ERROR`） |
| `SEC_USER_AGENT` | 啟用 SEC 直連時必填 | `""` | SEC EDGAR 合規識別字串，須含 `@` 聯絡信箱（例如 `'NexusSeeker sample@example.com'`），`nexus_core/config.py:152`；供 SEC 直連同步與 XBRL 檢查使用（`.github/workflows/deploy.yml` 已配置為 Swarm secret） |

### 5.2 `nexus_core/.env` 功能旗標、乾跑與 Alpaca 串流（`.env.example`）

| 變數名稱 | 預設值 | 說明 |
|---|---|---|
| `ENABLE_OPTIONS_ROLLOVER_INGESTION` | `false` | 設為 `true` 後，真實期權部位才會被納入 15 分鐘動態轉倉評估迴圈 |
| `OPTIONS_ROLLOVER_DRY_RUN` | `true` | 期權轉倉乾跑開關；`true` 時派發只寫 log、當日去重鍵與 `rollover_audit_log` 稽核列（`DRY_RUN`），不發 DM |
| `SHORT_ENTRY_DRY_RUN` | `true` | 做空進場訊號乾跑；攔截派發迴圈與自選標的進場顧問的做空推播 |
| `REGIME_HEDGE_TIER1_DRY_RUN` | `true` | 兩級體制避險第一級（NORMAL 盤 PSQ 局部對沖）乾跑；第二級不受此旗標影響 |
| `PYRAMID_ADD_DRY_RUN` | `true` | 順勢金字塔加碼訊號乾跑；只寫稽核軌跡，不發 DM |
| `ENABLE_REGIME_EVALUATION_LOG` | `true` | 記錄每次 Regime 分類、進場判定與出場分層訊號當下數值（含 GEX，約 260 列／日），供事後校準 |
| `ENABLE_ALPACA_STREAM` | `false` | 啟用 Alpaca 即時 1 分 K WebSocket 串流（僅 leader 實例執行，供 `get_quote` Tier 0 與 15 分 K 影子比對） |
| `ALPACA_API_KEY` | `""` | Alpaca API Key（免費 Basic 方案即可） |
| `ALPACA_API_SECRET` | `""` | Alpaca API Secret |
| `ALPACA_DATA_FEED` | `iex` | Alpaca 資料源（Basic 方案為 `iex`） |
| `ALPACA_MAX_STREAM_SYMBOLS` | `30` | 同時訂閱標的上限（持倉優先，其餘依 IEX 成交活躍度排序） |

> 乾跑共通規則：`OPTIONS_ROLLOVER_DRY_RUN`、`SHORT_ENTRY_DRY_RUN`、`PYRAMID_ADD_DRY_RUN`、`REGIME_HEDGE_TIER1_DRY_RUN` 在持倉監控派發迴圈攔下指令時，只要通知頻道開啟且通過當日去重，仍會寫入當日去重鍵與 `rollover_audit_log`（`delivery_status = DRY_RUN`）；因此同日改為 `false` 並重啟後，不會補發當天已攔下的同一則指令。

### 5.3 `nexus_core` 進階執行期環境變數（`config.py` 與 `bot.py`，選用）

以下變數未列於 `.env.example`，均具安全預設值，僅在調整行為或 Swarm／多實例部署時覆寫：

| 變數名稱 | 來源 | 預設值 | 說明 |
|---|---|---|---|
| `NEXUS_ENV` | `config.py` | 未設定 | 設為 `production` 時跳過 `load_dotenv()`，強制只讀環境變數或 Docker Secrets |
| `NEXUS_DB_NAME` | `config.py` | `data/nexus_data.db` | Core 主 SQLite 資料庫路徑 |
| `MEMORY_ALERT_THRESHOLD` | `config.py` | `90.0` | 系統記憶體警報門檻（%） |
| `MEMORY_SWAP_ALERT_THRESHOLD` | `config.py` | `50.0` | Swap 使用率警告門檻（%） |
| `MEMORY_SWAP_CRITICAL_THRESHOLD` | `config.py` | `80.0` | Swap 使用率危急門檻（%） |
| `SQUEEZE_ENTRY_DRY_RUN` | `config.py` | `true` | 多時間框架擠壓進場乾跑；照常寫入 `regime_evaluation_log`，不推播進場 DM |
| `X_IGNORE_OPTION_CACHE` | `config.py` | `true` | `/x` 盤後／盤前沿用上次盤中 IV（`STORED_IV`）時，僅顯示期權快取徽章而不列入阻擋原因 |
| `WALL_BREAK_FAST_PASS_ENABLED` | `config.py` | `true` | 啟用與 15 分 K 收盤對齊（`:03/:18/:33/:48 ET`）的 GEX 牆突破輕量偵測路徑 |
| `ENABLE_FUNDAMENTAL_PIPELINE_LOG` | `config.py` | `true` | 啟用基本面分析管線前向紀錄 |
| `FUNDAMENTAL_PIPELINE_DRY_RUN` | `config.py` | `true` | 基本面分析管線乾跑標記 |
| `SEC_LIMITER_MAX_RATE` | `config.py` | `8` | SEC EDGAR 全 process 每秒請求上限（官方上限 10 req/s，最低強制為 `1`） |
| `FUNDAMENTAL_UNIVERSE_MAX_SYMBOLS` | `config.py` | `80` | 基本面分析管線追蹤標的池上限 |
| `ENABLE_NOTIFICATION_DISPATCH_LOG` | `config.py` | `true` | 啟用可行動通知派發前向蒐集（僅 leader 實例） |
| `ENABLE_MACRO_SIGNAL_LOG` | `config.py` | `true` | 啟用每日 16:15 ET 總經訊號乾跑記錄（僅 leader 實例，不推播） |
| `NEXUS_INSTANCE_ID` | `bot.py:138` | 隨機 UUID4 | 藍綠／Swarm start-first 部署時的實例識別碼 |
| `NEXUS_LEADER_LOCK_TTL` | `bot.py:369`、`bot.py:538` | `30` | SQLite leader lock 租約秒數 |
| `NEXUS_LEADER_LOCK_INTERVAL` | `bot.py:539` | `10` | SQLite leader lock 續約檢查間隔秒數 |

### 5.4 `nexus_edge_scraper/.env`

| 變數名稱 | 必填 | 預設值 | 說明 |
|---|---|---|---|
| `CF_TUNNEL_TOKEN` | ✅ 必填 | 無 | Cloudflare Tunnel token（在 Compose 中映射為 `cloudflared` 的 `TUNNEL_TOKEN`） |
| `EDGE_API_TOKEN` | 強烈建議 | `""` | 與 core 相同的值；未設定時不驗證（fail-open），啟動時會記錄 WARNING |
| `GEX_HISTORY_ENABLED` | 選用 | `true` | 啟用 GEX 快照歷史前向蒐集（每標的每 15 分鐘保留一筆，裁切至現價 ±25%，zlib 壓縮，約 0.8 MB／日） |
| `GEX_HISTORY_RETENTION_DAYS` | 選用 | `180` | GEX 快照歷史保留天數 |
| `FRED_API_KEY` | 選用 | `""` | FRED 官方 API 金鑰；設定後優先走 `api.stlouisfed.org`，留空退回免金鑰的圖表 JSON 端點 |
| `EDGE_CACHE_DB_PATH` | 選用 | `<nexus_edge_scraper>/edge_cache.db` | Edge 本地 SQLite 快取資料庫路徑（`nexus_edge_scraper/database.py:20`）。預設 `nexus_edge_scraper/docker-compose.yml` 未轉發此變數，容器內如需覆寫須另行加入 `environment:` |
