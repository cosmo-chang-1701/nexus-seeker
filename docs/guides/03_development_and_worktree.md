# 開發、測試與 Git Worktree 多工作區指南

本文件彙整 Nexus Seeker 的容器化型別檢查與測試流程、品質門檻（pre-commit／pre-push／CI）、六個 AST 架構不變式測試、純文件變更驗證豁免規則，以及 Bare Repo Git Worktree 多分支開發工作流。

> [!TIP]
> 開發與架構規範總綱請一併參閱：[`../../CONTRIBUTING.md`](../../CONTRIBUTING.md)、[`../../AGENTS.md`](../../AGENTS.md) 與 [`../architecture/04_engineering_standards.md`](../architecture/04_engineering_standards.md)。

---

## 目錄

- [1. 容器化型別檢查與測試（Docker）](#1-容器化型別檢查與測試docker)
  - [1.1 Core Mypy 型別檢查](#11-core-mypy-型別檢查)
  - [1.2 Core Pytest 測試套件](#12-core-pytest-測試套件)
  - [1.3 Edge Scraper 測試與全量 Mypy](#13-edge-scraper-測試與全量-mypy)
  - [1.4 六個 AST 架構不變式測試](#14-六個-ast-架構不變式測試)
  - [1.5 品質門檻與 Marker 規則](#15-品質門檻與-marker-規則)
- [2. 純文件變更豁免與完整性驗證](#2-純文件變更豁免與完整性驗證)
- [3. Git Worktree 多工作區（Bare Repo）工作流](#3-git-worktree-多工作區bare-repo工作流)
  - [3.1 目錄拓撲與執行位置提醒](#31-目錄拓撲與執行位置提醒)
  - [3.2 `scripts/wt.sh` 常用指令](#32-scriptswtsh-常用指令)
  - [3.3 遷移與回滾](#33-遷移與回滾)
- [4. 相關文件](#4-相關文件)

---

## 1. 容器化型別檢查與測試（Docker）

本專案啟用 Mypy 嚴格模式，所有程式碼提交須通過型別檢查與自動化測試。請在 Docker 環境內執行以確保依賴與執行環境一致；更新 `pyproject.toml` 依賴後，須先執行 `docker compose build` 重建映像。

### 1.1 Core Mypy 型別檢查

於 `nexus_core/` 目錄下執行：

```bash
cd nexus_core
docker compose run --rm nexus-seeker python -m mypy --config-file pyproject.toml .
```

> [!NOTE]
> `pre-push` hook（`scripts/docker_test.sh:19`）內執行的全量掃描範圍為：
> `mypy $(find . -maxdepth 3 -name "*.py" ! -path "*/build/*" ! -path "*/.venv/*" ! -path "*/.*")`，與上方指令皆涵蓋 `nexus_core` 之嚴格型別檢查。

### 1.2 Core Pytest 測試套件

`docker-compose.yml` 對 `nexus-seeker` 容器設有 **`mem_limit: 850m`** 記憶體上限。實測每個 xdist worker 約消耗 330 MB anon memory，`-n 2` 峰值約 655–715 MB，`-n 3` 起即觸頂換頁，因此**切勿使用 `-n auto`**，一律維持 `-n 2 --dist loadfile`。

於 `nexus_core/` 目錄下執行：

```bash
cd nexus_core

# CI 全量測試（對應 .github/workflows/ci.yml；worker 被強殺時立即失敗並印出測試名）
docker compose run --rm nexus-seeker python -m pytest tests -n 2 --dist loadfile -p no:cacheprovider --max-worker-restart=0

# 本機全量測試（不帶 -m 篩選）
docker compose run --rm nexus-seeker python -m pytest tests -n 2 --dist loadfile

# 快速子集（與 pre-push hook scripts/docker_test.sh 相同）
docker compose run --rm nexus-seeker python -m pytest tests -m "not slow and not integration" -n 2 --dist loadfile

# 單一測試檔範例
docker compose run --rm nexus-seeker python -m pytest tests/unit/test_edge_detection_sentiment.py
```

### 1.3 Edge Scraper 測試與全量 Mypy

- **Edge 單元測試**（於工作區根目錄執行，對應 `.github/workflows/ci.yml` 與 `scraper-test` hook）：

```bash
PYTHONPATH=nexus_edge_scraper pytest nexus_edge_scraper/tests -v
```

- **Edge 容器內全量 Mypy**（對應 `edge-mypy` pre-push hook；pre-commit 的 `mypy-edge-scraper` 未安裝 Playwright／pandas／yfinance／pytest 等完整依賴，須透過此腳本於容器內補齊完整型別檢查）：

```bash
bash scripts/docker_edge_mypy.sh
```

### 1.4 六個 AST 架構不變式測試

下列六個測試以 AST 靜態掃描強制保護架構邊界，**嚴禁標記為 `slow`**，必須保留於快速子集中：

| 測試檔案 | 保護的架構不變式 |
| :--- | :--- |
| `test_db_write_centralization.py` | 所有資料庫寫入必須集中經由 `nexus_core/database/connection.py` 單一寫入者佇列。 |
| `test_output_centralization.py` | 禁止於 cogs／views／services 直接建構 `discord.Embed`，輸出須集中於 `cogs/embed_builders/`。 |
| `test_notification_dispatch_centralization.py` | 集中化通知派發：限制 `queue_dm()` 呼叫位置並驗證頻道 key 皆登錄於註冊表。 |
| `test_kv_cache_dedup_whitelist.py` | 驗證所有 `dedup_key=` 去重旗標皆已登記至清理白名單。 |
| `test_rate_gate_centralization.py` | 所有對外限流 API 呼叫須經由 `services/rate_gate.py` 命名閘門。 |
| `test_edge_auth_centralization.py` | 所有呼叫 `nexus_edge_scraper` 之 HTTP 請求須使用 `services/edge_auth.py` 建構驗證標頭。 |

### 1.5 品質門檻與 Marker 規則

- **Marker 規範**：單一測試執行時間達約 1 秒以上者須逐一標記 `@pytest.mark.slow`；成本分散整檔累計約 3 秒以上者於檔首設 `pytestmark = pytest.mark.slow`。`tests/integration/` 下的測試由 `tests/conftest.py` 自動標記為 `integration`。
- **pre-push hook 與全量覆寫**：
  - 預設 `git push` 觸發 `core-test`（`scripts/docker_test.sh`），執行 core 全量 Mypy 與快速子集；`nexus_edge_scraper/` 有變更時另觸發 `scraper-test` 與 `edge-mypy`。
  - 若欲於本機推送前強制跑全量測試：`NEXUS_FULL_TESTS=1 git push`。
  - 僅在 CI 確定會完整把關的情況下（例如 rebase 後重推同一批已驗證提交），才可使用 `SKIP=core-test,scraper-test,edge-mypy git push` 或 `git push --no-verify` 略過。
- **pre-commit hooks**（`.pre-commit-config.yaml`）：涵蓋 `ruff`、`ruff-format`、YAML／JSON／AST 檢查、`mypy-core`、`mypy-edge-scraper` 與 `pre-push` 階段的 `semgrep`。

---

## 2. 純文件變更豁免與完整性驗證

僅修改 Markdown（`.md`）的**純文件變更豁免執行 Docker Pytest／Mypy 套件**，改以文件完整性驗證腳本把關：

```bash
# 執行 docs/ 全量驗證（繁體中文純淨度、連結完整性、結構與規格檢查）
python3 scripts/verify_docs_integrity.py

# 一併啟用根目錄 README.md 精簡度守衛（Battery 5 SEPARATION）
python3 scripts/verify_docs_integrity.py --check-root-readme

# 執行驗證腳本本身之內建自測
python3 scripts/verify_docs_integrity.py --self-test
```

> [!IMPORTANT]
> `docs/**`（包含 `docs/guides/**`）皆受 **Battery 4（語言純淨度：零簡體中文字）** 與 **Battery 6（相對連結與 `#anchor` 完整性）** 檢查約束。

---

## 3. Git Worktree 多工作區（Bare Repo）工作流

### 3.1 目錄拓撲與執行位置提醒

專案支援以 `.bare/` 集中託管 Git 物件的 Bare Repo Worktree 架構，主分支位於 `main/`、各功能分支位於平行子目錄 `<branch-name>/`，並提供 `nexus-seeker.code-workspace` 供 VS Code 統一載入多個工作區。

> [!WARNING]
> **進入具體工作區子目錄再執行 Docker 指令**：所有開發、測試與 `docker compose` 指令都必須先進入對應的工作區服務目錄（例如 `cd main/nexus_core` 或 `cd <branch-name>/nexus_core`），切勿在 Bare Repo 容器根目錄直接執行服務層級指令。

### 3.2 `scripts/wt.sh` 常用指令

```bash
./scripts/wt.sh list                              # 列出所有 active worktrees
./scripts/wt.sh status                            # 檢視各工作區 Dirty / Clean 狀態與上游同步進度（簡寫：st）
./scripts/wt.sh st --check                        # 若有 dirty 或 missing 工作區則退出碼為 1
./scripts/wt.sh add feat-new-feature origin/main  # 建立新工作區並自動複製 nexus_core/.env 與 nexus_edge_scraper/.env
./scripts/wt.sh remove feat-new-feature           # 安全移除工作區並清理 refs（內建保護禁止移除 main）
```

`status`／`st` 另支援 `-v`（`--verbose`，顯示完整變更清單）與 `-s`（`--short`，單行緊湊輸出）。

### 3.3 遷移與回滾

- **遷移至 Bare Repo**：`./scripts/migrate_to_bare.sh`（執行前會檢查工作目錄是否乾淨，自動於 `/tmp` 建立備份快照、轉換 `.git` 為 `.bare/`、搬移未版控狀態、修復虛擬環境 shebang 並重新註冊 hooks）。
- **回滾為單一工作區**：`./scripts/rollback_bare.sh`（自最新 `/tmp/nexus_seeker_migration_backup_*` 快照還原）。

---

## 4. 相關文件

- [`../../CONTRIBUTING.md`](../../CONTRIBUTING.md)：分支規範、PR 流程與提交前檢查清單。
- [`../../AGENTS.md`](../../AGENTS.md)：AI 與貢獻者架構守則、排程總覽與開發不變式。
- [`../architecture/04_engineering_standards.md`](../architecture/04_engineering_standards.md)：SQLite 單一寫入者、Single-Flight、集中化輸出與工程防禦規範。
- [`02_command_reference.md`](02_command_reference.md)：Discord Slash／前綴指令與主機端 CLI 完整參考。
