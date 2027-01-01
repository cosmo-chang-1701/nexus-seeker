# 🌌 Nexus Seeker - AGENTS.md

## Project Overview

Nexus Seeker is a multi-tenant **Discord-first options risk-control and trading operations platform**. It combines technical structure, Black-Scholes-Merton pricing, Greeks-based portfolio risk, event-aware calendar defenses, and LLM-assisted structured commentary.

Current released core version: **`1.20.21`**

The codebase is optimized for:
- **Low-RAM VPS deployment** (1GB–2GB RAM safe, 85% RAM memory gate)
- **Persistent Discord DM delivery** with rate-limit backoff and code-block friendly splitting
- **Field-based, centralized embed output** (`NexusEmbed`)
- **SQLite-first caching for recurring event and market data**

---

## Runtime Architecture & Service Boundaries

### Services
1. **`nexus_core`**: Main Discord bot container (`docker-compose.yml`). Owns all slash commands, background schedulers, embeds, portfolio risk engines, watchlist deep-scan pipeline, and DM queueing.
2. **`nexus_edge_scraper`**: Optional FastAPI + Playwright edge container (`docker-compose.yml`). Handles SEC section extraction and acts as a local proxy tunnel for `yfinance` to gracefully bypass datacenter IP blocks (HTTP 403/429).

### Watchlist & Pipeline Distinctions
- **15-minute Intraday Patrol** (`dynamic_market_scanner` in `cogs/trading/scheduler.py`): macro cache + VIX tail-risk alert, edge watchlist sync (`_sync_edge_watchlist`, no-op without `TUNNEL_URL`), and the DDP scan (`alpha_market_signals`, once per user per symbol per fiscal quarter per tier; watchlist high-IV auto-scan, NRO option scan, cheap-option and Re-hedge pushes were removed). The former watchlist radar DM (`heartbeat_watchlist`) and market-scenario alerts (`intel_market_scenario`) were removed; the radar panel is on-demand via `/x` only, and `bot._latest_radar_data_cache` has no writer (readers fall back to fetching).
- **Watchlist 30-minute Structure & UOA Scan**: Run by `IntradayScanPipeline` in `market_analysis/intraday_pipeline/`, refreshes the UOA cache once per non-green symbol (sole writer of `uoa_history`), runs GEX wall-break ingestion (`wall_anchor` / `wall_break_events`) and T+1 settlement, and converges T+1 breakout entry/watch cards onto Push Engine channels `push_engine_p1_entry` / `push_engine_p2_watch` (`push_live_t1_*`). Independent `asyncio.Task`, gated by leader status and `is_memory_safe()`. The per-symbol deep-heartbeat DM (`v104`), `advisory_entry_signal` background push (`v106`), and intraday/breakdown `alpha_wall_break` DMs (`v106`) were retired (`entry_advisor.py` serves `/x` on-demand only).
- **Push Engine v2.2 Watchlist & Exit Pipeline** (`push_engine_dry_run.py` / `push_engine_ch1.py`): Runs Ch1/Ch3/Ch4 (`CONFIRMATION_WINDOW_ET` 11:30–15:20 ET) and Ch2 `STAGE0` (`TAIL_WINDOW_ET` 15:20–15:40 ET) watchlist scanning, plus tracked position exits (`evaluate_tail_confirmation`, `evaluate_rs_leader_regime_exit`, `evaluate_stage0_time_stop`, `evaluate_post_close_breakdown` / `ACTION_BREAKDOWN_EXECUTE`), Ch4 intraday/macro/T+3 rules (breakeven trigger depends on entry path: Ch4 path A + conservative profile +3.0%, others +2.5%; path C = post-earnings PEAD odd-lot for spot > $450, evaluated first inside the existing confirmation window), a first-phase position sync (`_phase_position_sync`, `services/push_engine_position_sync.py`, entry-card ledger `push_engine_entry_cards`, migration v107; holdings without an attributable P1 card are not tracked), a covered-call sell card phase (`push_engine_cc_sell.py`, after Ch1, inside the confirmation window), long stop-out P0 cards, Long Call entry/exit phases (`push_engine_long_call.py`, strategies/12; state table `push_engine_long_call_state`, migration v122), −3x/CC schedules, and BOXX sweep via `push_engine_p0_risk` / `push_engine_p1_entry` / `push_engine_p2_watch` with cooldown-after-notify.
- **Analyst Agent**: Independent scheduled report family in `cogs/analyst_agent.py` (09:00 ET pre-market briefing, post-market summary).
- Detailed comparison and channel routing: [`docs/architecture/01_dual_watchlist_pipelines.md`](docs/architecture/01_dual_watchlist_pipelines.md).

---

## Key Technologies

- **Runtime & Bot**: Python 3.12, `discord.py`, `FastAPI`, `Pydantic v2` (strict), `mypy` (strict)
- **Market Data & Quant**: `finnhub-python`, `yfinance`, `pandas-ta`, `py_vollib`, `numpy`, `pandas`, `scipy`
- **Persistence & Architecture**: SQLite WAL, single-writer thread queue, schema migration engine
- **Infra & Quality**: Docker, Docker Compose, `pytest-xdist`, `ruff`, `semgrep`

---

## Background Schedulers & Pipelines

All background schedules follow `US/Eastern` time. US equity monitoring follows the 23/5 session model (`OVERNIGHT` 20:00–03:00 incl. Sun 20:00 ET when Mon is an NYSE trading day, `MAINTENANCE` 03:00–04:00 ET daily clearing/DB maintenance window, `PRE_MARKET` 04:00–09:30 ET, `REGULAR` 09:30–16:00 ET / 13:00 half-day, `AFTER_HOURS` 16:00–20:00 ET / 13:00–17:00 half-day) with `get_23x5_session_date()` anchoring overnight dedup keys, while options/GEX/streaming pipelines remain RTH-only (`REGULAR`). Heavy jobs require `_is_leader_instance is True` and pass the `is_memory_safe()` (85% RAM) gate. Full 24-hour timeline specification: [`docs/platform/08_scheduled_jobs_and_background_pipelines.md`](docs/platform/08_scheduled_jobs_and_background_pipelines.md).

| Time (ET) / Interval | Job Name | Primary Responsibility |
| :--- | :--- | :--- |
| **03:00–04:00 (`MAINTENANCE`)** | `kv_cache_dedup_purge` (`03:00`) & `regime_outcome_labeler` (`03:30`) | Daily clearing/DB maintenance window: purge stale dedup keys (3d), UOA history (10d), sentiment retention, SQLite checkpoint (`03:00`); leader-only forward path labeling for `regime_evaluation_log` (5d) & notification dispatch (20d/60d) (`03:30`) |
| **08:00** | `fundamental_filing_scan` | Holdings-only SEC 10-K/10-Q/8-K automated scanning (Scenario 7: notify-only, no liquidation command) |
| **08:45** | `pre_market_risk_monitor` | Pre-warm quant metrics, IV, Max Pain, Squeeze, and portfolio downside return series |
| **09:00** | `pre_market_loop` | Analyst Agent pre-market outlook and macro briefings |
| **23/5 (:00,:15,:30,:45; RTH options/edge)** | `dynamic_market_scanner` | 15m patrol across 23/5 active sessions for macro cache & VIX tail-risk alert (`get_23x5_session_date` dedup); RTH-only (`REGULAR`) for SPY GEX, edge watchlist sync, and the DDP scan (`alpha_market_signals`; no watchlist radar DM, no watchlist high-IV auto-scan, no NRO option scan push) |
| **23/5 (every 30m, not clock-aligned)** | `monitor_order_telemetry_alignment_task` | Session-validity-aware pending-order telemetry alignment (all buy validities in `REGULAR`; `EXT_DAY`/`GTC_90` in `PRE_MARKET`/`AFTER_HOURS`; `NIGHT`/`GTC_90` in `OVERNIGHT`; `include_extended=True` quotes/fallback outside `REGULAR`; `get_23x5_session_date` dedup; `telemetry_orders`) |
| **23/5 (:05,:20,:35,:50; RTH full / ext spot)** | `monitor_real_portfolio_task` | Staggered portfolio Greeks & rollover audit in `REGULAR` (fetches via `Semaphore(3)`); lightweight spot downside drawdown check (`_run_extended_hours_downside_monitor` with `include_extended=True` quotes, no options/GEX/rollover) in 23/5 extended/overnight sessions |
| **RTH-only (every 30m)** | `monitor_vtr_task` | Virtual Trading Room (VTR) position management (`manage_vtr_positions`: virtual positions + roll), leader-only, silent (no DM; no new VTR entries since NRO is gone) (`is_market_open()`, `portfolio_monitor.py`) |
| **RTH-only 09:30–16:03 (:03,:18,:33,:48)** | `IntradayScanPipeline` fast pass | Wall-break fast ingestion on cached deep-scan evals (`detect_only`: record-only, no anchor upsert / T+1 / new chain fetch / DM); also runs at close+3 min (16:03 / 13:03) for the closing bar |
| **RTH-only 09:30–16:00 (:10,:40)** | `IntradayScanPipeline` | 30m watchlist scan: UOA cache refresh (`uoa_history` sole writer), wall-break `wall_anchor` / `wall_break_events` ingestion & T+1 settlement (T+1 breakout cards converged onto `push_engine_p1_entry` / `push_engine_p2_watch`; `advisory_entry_signal` & intraday/breakdown `alpha_wall_break` DMs retired), `is_memory_safe()` gated |
| **Weekdays 09:30–16:30 (every 5m)** | `push_engine_dry_run` & `push_engine_ch1` | Push Engine v2.2 LIVE DM dispatch (`push_engine_p0_risk` / `push_engine_p1_entry` / `push_engine_p2_watch`, cooldown-after-notify): Regime A/B/C routing, Ch1/Ch3/Ch4 confirmation scan (`11:30–15:20 ET`), Ch2 `STAGE0` tail scan (`15:20–15:40 ET`), tracked position exits (`NODE_POS_TAIL`, `NODE_POS_VERIFY`, Ch3 Regime C), Ch4 intraday/macro/T+3, Long Call entry (`10:45–11:15 ET`) and exits, BOXX sweep, OpEx archive/reeval, optional `push_engine_dry_run_log` |
| **Every 5m (08:30/10:00/16:15)** | `fundamental_pipeline_clock` | Event clock patrol: 08:30/10:00 macro surprise & 16:15 Fed net liquidity regime (dry-run, no DM); also drives the five ClockJobs below |
| **Weekdays 07:00–20:00 (hourly)** | `sec_filing_sync_hourly` (ClockJob) | SEC EDGAR direct sync for holdings+watchlist universe (Form 4, 8-K 4.02/5.02 governance flags, 13D activist gate log-only); new 8-K Item 2.02 (incl. backfill) triggers `EarningsSurpriseService` earnings surprise + guidance LLM extraction (record-only, no DM); background task, no overlap, dry-run by default |
| **17:30 (NYSE trading days)** | `earnings_pending_retry_1730` (ClockJob) | Re-evaluate earnings surprises still `PENDING` within 14 calendar days (Finnhub only, no LLM, record-only) |
| **18:00 (NYSE trading days)** | `channel_check_1800` (ClockJob) | 17-link physical channel checks for the two most recent completed calendar quarters (SEC XBRL companyconcept / TSA / FRED / TWSE·TPEx) into `channel_check_log` (record-only, no DM) |
| **19:00 (NYSE trading days)** | `eps_estimate_snapshot_1900` (ClockJob) | Daily analyst EPS consensus snapshot (with `fiscal_period`) for the holdings+watchlist universe; Finnhub free tier only yields 0q/+1q via calendar fallback; background task, no overlap, per-symbol leader/memory re-check (record-only, no DM) |
| **20:00 (NYSE trading days)** | `fundamental_watch_candidate_2000` (ClockJob) | DCF/Comps fair value, fiscal-period-paired revision momentum & PEAD, next-day `fundamental_watch_candidate` ranking (CRITICAL governance excluded, HIGH capped at WATCH); waits for the 19:00 snapshot task; background task, no overlap (record-only, no DM; read by `/fa` and the 09:00 briefing) |
| **16:15** | `dynamic_after_market_report` | Close maintenance, daily sentiment snapshot, NAV history, CVaR tail risk check, macro-signal dry-run log (record-only, no notifications), and the allocation-drift reminder (`risk_allocation_drift`, after the withdrawal-runway snapshot) |
| **Post-market** | Analyst Post-Market | Comprehensive post-market summary (the weekly VTR report was removed) |
| **Futures 23/5 (30m) / 4h / Workers** | `wti_oil_monitor`, Calendar & Workers | `wti_oil_monitor` (Futures 23/5 every 30m `:00,:30`, CL=F closed Fri 17:00–Sun 18:00 & Mon–Thu 17:00–18:00 ET, `03:00–04:00 ET` quiet window aligned with 23/5 maintenance, `get_23x5_session_date` dedup), 4h macro/FedWatch checker, persistent DM queue, health & RTH-only stream workers |

---

## Business Logic & Spec Index (SSOT)

All quantitative models, risk matrices, and platform designs are specified in [`docs/README.md`](docs/README.md). **Always update the corresponding specification under `docs/` instead of expanding this file:**
- **Trading Strategies** ([`docs/strategies/`](docs/strategies/)): 6-Regime routing matrix (`01`), Right-side momentum (`02`), Left-side mean-reversion (`03`), Dynamic Rollover slimmed scenarios (`04`), Dual-track anti-washout SL (`05`), Dynamic adaptive room threshold (`06`), Short-side breakdown (`07`), Multi-timeframe squeeze entry & add-on (`10`, replaces right-side `02` for `/x` entry check and `PYRAMID_ADD` conditions 2–4), Push Engine v2.2 (`11`, Ch1/Ch2/Ch3/Ch4 live watchlist scans, tracked exits & T+1 convergence), Long Call satellite module ([`12`](docs/strategies/12_long_call_satellite.md), live first-tranche entry card in [10:45, 11:15) ET (cash scenario B only) and exit cards, wired into the existing Push Engine tick); offline-only replacement candidates for the rollover engine, not wired into production: Regime-switched momentum rotation (`08`), Static allocation & rebalance / macro 3-state switch (`09`; only its allocation-drift reminder is in production, §7).
- **Microstructure** ([`docs/microstructure/`](docs/microstructure/)): Net GEX topology & walls (`01`), Physical wall constraint $K < \text{Spot}$ (`02`), Gamma flip (`03`), UOA paced ratio (`04`), Volume Profile & POC (`05`), Gamma squeeze & SPEAR 退役紀錄 (`06`, 已退役 2026-10-17), GEX wall break verification (`07`).
- **Valuation & Volatility** ([`docs/valuation_pricing/`](docs/valuation_pricing/)): TDP/DDP valuation (`01`), Expected move & Max Pain gravity (`02`), Skew 25-Delta & PCR divergence (`03`), IVR & seller lockout gate (`04`), Earnings surprise & guidance delta (`05`), Revision momentum & fair value (`06`).
- **Portfolio & Risk** ([`docs/risk_portfolio/`](docs/risk_portfolio/)): Beta-weighted Greeks (`01`), VIX battle ladder & Kelly (`02`), AROC gate (`03`), DITM convexity (`04`), Runway & liquidity (`05`), Brinson attribution (`06`), Downside risk (Sortino/MDD/CVaR) (`07`).
- **Macro & Sentiment** ([`docs/macro_sentiment/`](docs/macro_sentiment/)): Macro escape top (`01`), SEC filing moat scanner (`02`), WTI crude monitor (`03`), Polymarket VWBP sentiment for `/poly_list` and `/x` (`04`; no pushes), Liquidity regime & macro surprise (`05`), SEC event stream & governance gate (`06`), Alt data & channel checks (`07`).
- **Architecture & Platform** ([`docs/architecture/`](docs/architecture/) & [`docs/platform/`](docs/platform/)): Dual watchlist pipelines (`arch/01`), Pre-market cache-aside (`arch/02`), Dual service & proxy (`arch/03`), Engineering standards & DB single writer (`arch/04`), Calibration harness (`arch/05`), Fundamental pipeline & event clock (`arch/06`), Outbound rate gate (`arch/07`), Notification center (`platform/03`), Scheduled jobs (`platform/08`).

---

## Codebase Architecture by Layer

- `nexus_core/bot.py`: bot bootstrap and persistent DM queue (`queue_dm`).
- `nexus_core/cogs/`: Discord presentation layer (`trading/` schedulers, watchlist scans & fundamental pipeline monitor, `fundamental_terminal.py` (/fa), `analyst_agent.py`, `unified_terminal/`, `calendar.py`, `order_ui.py`, `settings_ui.py`, `hedging.py`).
- `nexus_core/market_analysis/`: Pure quantitative algorithms and decision engines (`fundamental_pipeline/`, `intraday_pipeline/`, `dynamic_rollover/` slimmed scenarios (B&H-first advisory engine; also holds `structural_signals.py` GEX walls and the `short_side_entry.py` / `left_side_entry.py` entry confirmations), `room_threshold.py` adaptive volatility leaf, `downside_risk.py` leaf, `sentiment_engine.py`, `wall_break.py` GEX wall-break verdict leaf, `allocation_drift.py` allocation-drift leaf).
- `nexus_core/services/`: Asynchronous service orchestrators and I/O pipelines (`sec_edgar_client.py`, `filing_event_service.py`, `liquidity_service.py`, `macro_surprise_service.py`, `fundamental_universe.py`, `alt_data_service.py`, `downside_risk_service.py`, `allocation_drift_service.py`, `notification_dispatcher.py`, `single_flight.py` request deduplication, `alpaca_stream_service.py`, `regime_outcome_labeler.py`, `llm_service.py`).
- `nexus_core/database/`: SQLite WAL persistence layer (`connection.py` single-writer queue worker & `connect_db()`, `core.py` migration engine, `fundamental_pipeline.py`, `portfolio.py`, `orders.py`, `cache.py`, `notification_channels.py`).
- `nexus_core/calibration/`: Offline backtest and parameter calibration harness (`microstructure.py`, `notif_report.py`, daily-bar strategy backtests `regime_momentum_backtest.py` / `static_allocation_backtest.py` / `macro_regime.py`; runs on dev machine only, never writes to live DB).
- `nexus_edge_scraper/`: Standalone scraper and proxy microservice (Playwright scrapers, yfinance proxy endpoints, SEC section extraction).

---

## Critical Development Conventions

### 1. Database Single-Writer Architecture & Migrations
- **Single-Writer Invariant**: Never open independent write connections. All writes must route through `nexus_core/database/connection.py` (`execute_write_async`, `execute_write_many_async`, `execute_write_rowcount_async`). AST scans in CI strictly enforce this rule (`tests/unit/test_db_write_centralization.py`).
- **Dedicated Worker Thread**: Writes execute on the dedicated `nexus-db-writer` thread. Never perform synchronous SQLite calls inside the Discord asyncio event loop.
- **No Network I/O in Worker / No Await in Transactions**: Resolve network data in callers before queueing; stage data in memory and batch write.
- **Event Loop Thread Guard**: `put_task_sync()` raises `RuntimeError` if called from the event loop thread (use `execute_write_async` or `asyncio.to_thread`).
- **Connection Lifecycle & Coalescing**: Always obtain connections via `connect_db()` with unified `_BUSY_TIMEOUT_MS` (15s). SQLite context managers do NOT close connections; always use `try ... finally: conn.close()`. Coalesce hot-path reads via `asyncio.to_thread` (`get_kv_cache_many`, `_load_symbol_caches`). Read functions must have zero write side-effects.
- **Cross-Process Retries & Maintenance**: Blue-green container overlap uses 4 retries with jittered exponential backoff. Routine WAL checkpoints and `PRAGMA optimize` execute in `run_maintenance()` at 03:00 ET.
- **Migration Contract**: Migrations in `database/migrations/` must export `version`, `description`, and `sql` module attributes (functions like `upgrade(cursor)` are silently skipped). The runner only executes versions $> \text{MAX}(version)$.

### 2. Position Direction Semantics (Long/Short Coexistence)
- **Signed Quantities**: Short positions are represented solely by negative quantities (`qty < 0`). Never filter active holdings with `qty > 0` (use `qty != 0`).
- **Magnitude vs. Direction**: Use `abs()` for capital allocation, margin, and portfolio heat; preserve signs for directional exposure (Beta-weighted Delta, Greeks summation).
- **Direction Helpers in `market_analysis/risk_engine.py`**:
  - `position_delta_sign()`: Buy vs. sell sign for projecting contract Delta. Buy Put returns `+1`.
  - `classify_trade_intent()`: `PREMIUM_SELL` / `DIRECTIONAL_LONG` / `DIRECTIONAL_SHORT` (drives VIX ladder & Kelly priors). Never use `"STO"` / `"BTO"` strings.
  - `is_short_exposure_strategy()`: Boolean net short direction for display/decision (never as a Delta multiplier).
- **Negative Portfolio Delta != Hedge**: Distinguish short alpha from hedges via `trade_category == "HEDGE"`.
- **Directional Confirmations**: Short-side confirmation lives only in `short_side_entry.py` (`evaluate_short_entry` → `ShortEntryEvaluation`; `_confirm_short_entry_signal` is its tuple wrapper). The scenario flow consumes it solely via `SHORT_ENTRY` (`_find_best_short_target`); the `/x` panel and `entry_advisor` (on-demand `/x` entry check) read it only as an explicit SHORT direction. A short confirmation must never enter buy-candidate downstream flows. Long-side entries come from the squeeze rule (strategies/10) and the left-side gate (`left_side_entry._confirm_left_entry_signal`).

### 3. Market Data & Timezone Conventions
- **Timezone Invariant**: `get_history_df` returns **tz-naive US/Eastern** indexes (never UTC). Treating them as UTC shifts intraday bars by 4–5 hours and daily bars by one day.
- **Single-Flight Deduplication**: Concurrent market requests must route through `services/single_flight.py::SingleFlightManager.run()` to prevent redundant inflight API calls.

### 3b. Outbound API Rate Limiting
- Every rate-limited external API call (Finnhub, Yahoo, SEC, LLM, FRED, …) must go through a named gate in `nexus_core/services/rate_gate.py` (`get_gate(name).slot()`); never add a private `AsyncLimiter`/semaphore. Gate parameters live in `rate_gate.POLICIES`; spec: [`docs/architecture/07_outbound_rate_gate.md`](docs/architecture/07_outbound_rate_gate.md). Enforced by `tests/unit/test_rate_gate_centralization.py`.

### 3c. Edge HTTP Auth
- Every HTTP call to `nexus_edge_scraper` must use an `httpx.AsyncClient` built with `edge_client_kwargs()` (or headers from `edge_auth_headers()`) in `nexus_core/services/edge_auth.py`; never hand-roll `X-Edge-Token` or Cloudflare Access headers. Enforced by `tests/unit/test_edge_auth_centralization.py`. Design and rollout order: [`docs/architecture/03_dual_service_and_proxy.md`](docs/architecture/03_dual_service_and_proxy.md) §5.4.

### 4. Memory & VPS Safety (1GB–2GB RAM)
- Use `BoundedCache` for high-frequency in-memory caching.
- Gate all background loops and LLM pipelines with `is_memory_safe()` (85% RAM threshold).
- Reuse existing shared in-memory caches across modules instead of adding parallel ones; confirm a cache has a writer before relying on it (`bot._latest_radar_data_cache` has none).

### 5. Strict Typing & Code Quality
- Strict mypy compliance (`disallow_untyped_defs = true`). Explicit types on empty collections (`_my_set: set[str] = set()`, `_my_list: list[str] = []`).
- Nullability safety: explicit check-guards (`if obj is not None:`) before accessing properties on optional objects (e.g. `interaction.message`, `self.view`).
- Dynamic UI state passing: use safe dynamic helpers `getattr(obj, "attr", default)` / `setattr(obj, "attr", val)`.
- Security: parameterized SQL queries only; never use raw string interpolation in SQL execution.
- User-facing text must be **100% Traditional Chinese**. Private settings use `ephemeral=True`.

### 6. Git Worktree Bare Repo 拓撲與開發規範
- **架構支援**：專案支援 Git Worktree Bare Repo（`.bare/` + `main/`）拓撲結構。底層 Git 物件由 `.bare/` 集中託管，各分支以獨立 Worktree 目錄形式平行並存（例如主分支位於 `main/`，功能分支位於 `<branch-name>/`），根目錄透過 `.git` 指標導向 `./.bare`。
- **指令執行位置**：所有開發、測試與 Docker 指令必須進入具體工作區目錄內執行（例如 `cd main/nexus_core` 或 `cd <branch-name>/nexus_core`），切勿在容器根目錄直接執行服務層級之 docker compose 指令。
- **分支與工作區管理工具**：統一使用 `./scripts/wt.sh`（或根目錄輔助腳本 `./wt`）管理平行分支工作區：
  - `./scripts/wt.sh list`：列出所有目前活躍的 Git Worktrees。
  - `./scripts/wt.sh status`（或簡寫 `st`）：檢視所有工作區之 dirty / clean 狀態、變更檔案分類計數與上游同步進度。支援 `--verbose`（`-v`）、`--short`（`-s`）與 `--check` 參數。
  - `./scripts/wt.sh add <branch> [base]`：自指定基準分支建立新工作區，並自動同步複製 `nexus_core/.env` 與 `nexus_edge_scraper/.env` 機密設定。
  - `./scripts/wt.sh remove <branch>`：安全移除指定工作區（禁止移除 `main`）並自動清理修剪工作樹參照（`git worktree prune`）。
- **架構遷移與回滾**：透過 `scripts/migrate_to_bare.sh` 執行自動化遷移（含快照備份、目錄搬遷、虛擬環境 shebang 修復與 hooks 註冊）；若需還原，可透過 `scripts/rollback_bare.sh` 自備份快照安全回滾。
- **語言與文檔規範**：嚴格遵守 100% 繁體中文規範，禁止使用簡體中文詞彙。

---

## Testing & Quality Gates

All automated tests run containerized in Docker. Worker count is bound by `mem_limit: 850m` (use `-n 2`, never `-n auto`):
```bash
cd nexus_core
# Full test suite (CI gate)
docker compose run --rm nexus-seeker python -m pytest tests -n 2 --dist loadfile
# Fast test subset (pre-push hook gate)
docker compose run --rm nexus-seeker python -m pytest tests -m "not slow and not integration" -n 2 --dist loadfile
# Type-checking pre-commit check
docker compose run --rm nexus-seeker python -m mypy --config-file pyproject.toml .
# Edge scraper tests (from the worktree root, not nexus_core/)
cd .. && PYTHONPATH=nexus_edge_scraper pytest nexus_edge_scraper/tests
```
- **Markers & Pre-Push Hook**: Tests taking $\ge 1\text{s}$ must be marked `@pytest.mark.slow`. `tests/integration/` is auto-marked `integration`. The 6 AST invariant tests (`test_db_write_centralization.py`, `test_output_centralization.py`, `test_notification_dispatch_centralization.py`, `test_kv_cache_dedup_whitelist.py`, `test_rate_gate_centralization.py`, `test_edge_auth_centralization.py`) must remain in the fast subset. `NEXUS_FULL_TESTS=1 git push` forces the full test suite.
- **Focused Unit Runs**: `docker compose run --rm nexus-seeker python -m pytest tests/unit/test_intraday_pipeline.py` (or `test_embed_builder.py`, `test_order_ui.py`, `test_settings_interactive.py`).
- **Documentation Exemption & Verification**: Pure documentation updates (`.md` files) are exempt from Docker test suite runs. When modifying `docs/`, run `python3 scripts/verify_docs_integrity.py` to audit 100% compliance across all 7 batteries.
- **Offline Calibration**: Run on dev machines via `python -m calibration` (runs as host UID/GID with `-e HOME=/tmp`, see [`docs/architecture/05_calibration_harness_and_forward_collection.md`](docs/architecture/05_calibration_harness_and_forward_collection.md)):
```bash
docker compose run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp nexus-seeker python -m calibration micro-report
docker compose run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp nexus-seeker python -m calibration forward-report --snapshot-db /app/.calibration_cache/snapshot.db
docker compose run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp nexus-seeker python -m calibration macro-forward-report --snapshot-db /app/.calibration_cache/snapshot.db
```

---

## Deployment & Documentation SSOT Guidance

- **Production Droplet**: Runs **only** `nexus_core` bot. Calibration studies run offline on development machines using read-only database copies.
- **Deployment Flow**: Production releases are tag-driven (`v*`). Pre-commit hooks enforce formatting (`ruff`), strict type checking (`mypy`), and security. Pre-push hooks enforce fast tests.
- **Documentation SSOT**: `docs/` is the single source of truth for technical models and system architecture; `AGENTS.md` is contributor and AI onboarding guide.
