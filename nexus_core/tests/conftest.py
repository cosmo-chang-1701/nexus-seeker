from typing import Any
import os
from pathlib import Path
import pytest
import sqlite3
from unittest.mock import AsyncMock, patch
from tests.unit.network_guard import NetworkGuard

# Ensure API keys are set for tests to avoid collection errors
os.environ["OPENAI_API_KEY"] = "sk-dummy-key-for-tests"
os.environ["FINNHUB_API_KEY"] = "dummy-finnhub-key-for-tests"
os.environ["FRED_API_KEY"] = ""

# Use a shared in-memory database for testing
TEST_DB_NAME = "file:testdb?mode=memory&cache=shared"
os.environ["NEXUS_DB_NAME"] = TEST_DB_NAME

# Monkey-patch sqlite3.connect to force uri=True for shared in-memory URI paths and set busy timeout
_original_connect = sqlite3.connect


def _patched_connect(database: Any, *args, **kwargs):  # type: ignore
    if isinstance(database, str) and database.startswith("file:"):
        kwargs["uri"] = True
    if "timeout" not in kwargs:
        kwargs["timeout"] = 30.0
    return _original_connect(database, *args, **kwargs)


sqlite3.connect = _patched_connect

_INTEGRATION_DIR = Path(__file__).parent / "integration"


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """自動把 `tests/integration/` 底下的測試標記為 `integration`。

    pre-push 快速子集以 `-m "not slow and not integration"` 排除它們；CI 仍跑全量。
    以目錄判定而非要求每個檔案手寫 `pytestmark`，新增的整合測試不會漏標。"""
    integration_marker = pytest.mark.integration
    for item in items:
        if _INTEGRATION_DIR in item.path.parents:
            item.add_marker(integration_marker)


@pytest.fixture(scope="session", autouse=True)
def mock_tasks_loop_start() -> Any:
    """Globally prevent background loop tasks from starting and leaking in tests."""
    with patch("discord.ext.tasks.Loop.start") as mock:
        yield mock


@pytest.fixture(scope="session", autouse=True)
def mock_finnhub_client() -> Any:
    """Globally mock finnhub.Client to avoid real API calls."""
    with patch("finnhub.Client") as mock:
        yield mock


@pytest.fixture(autouse=True)
def _global_network_block() -> Any:
    """全域連網守衛：只阻擋、不讓測試失敗，使全套測試預設離線、結果確定。

    本層刻意不呼叫 `assert_clean()`；呼叫端看到的是一般的 `OSError`／
    `socket.gaierror`，會走各自的降級路徑。需要嚴格模式（任何連網嘗試都失敗）的
    測試檔，另以 autouse fixture 安裝自己的 `NetworkGuard`，並在 teardown 呼叫
    `assert_clean()`：它晚於本 fixture 安裝、包在最外層，嘗試會記在該檔的守衛上。

    使用獨立的 `MonkeyPatch`，不改變各測試共用 `monkeypatch` fixture 的建立與
    拆除順序。"""
    guard = NetworkGuard()
    with pytest.MonkeyPatch.context() as monkeypatch:
        guard.install(monkeypatch)
        yield guard


@pytest.fixture(autouse=True)
def reset_rate_gates() -> Any:
    """對外 API 限流閘門（冷卻、統計、佇列）是 process 全域狀態；每個測試前後清空，
    避免前一個測試觸發的 429 冷卻讓下一個測試被快速熔斷。"""
    from services import rate_gate

    rate_gate.reset_for_tests()
    yield
    rate_gate.reset_for_tests()


@pytest.fixture(autouse=True)
def mock_fetch_symbol_gex_metrics() -> Any:
    """全域 mock `fetch_symbol_gex_metrics`，避免微觀結構出場決策矩陣的
    force_live GEX 刷新 (portfolio_monitor.py) 在單元測試中真的發動網路呼叫
    (Edge Scraper Tunnel/Playwright)。預設回傳空 dict（falsy），讓呼叫端的
    `if not fresh_data: continue` 略過合併，等同「本次刷新無新資料，沿用既有
    雷達快取」——與此函式引入前的既有測試行為完全一致。個別測試如需驗證
    force_live 刷新確實生效，可自行以更內層的 patch 覆寫此 fixture。

    刻意採用函式層級 (非 session) 作用域：`test_macro_risk_upgrade.py` 需要
    測試 `fetch_symbol_gex_metrics` 本身的真實邏輯，以同名 fixture 在模組層級
    覆寫此 fixture。若本 fixture 為 session 作用域，一旦被「其他」測試檔案先
    觸發過一次，`with patch(...)` 便會持續開著直到整個 session 結束——同名
    覆寫只能讓特定模組的測試「改用」不同的 fixture 函式，無法追溯撤銷另一個
    fixture 執行個體早已生效、仍開著的 mock.patch（因為 patch 直接改寫的是
    真實模組屬性，並非受 pytest fixture 解析機制管轄的狀態）。函式作用域確保
    每個測試前後都乾淨地進入/離開 patch，同名覆寫才能真正在該模組內生效。"""
    with patch(
        "market_analysis.index_microstructure.fetch_symbol_gex_metrics",
        new_callable=AsyncMock,
        return_value={},
    ) as mock:
        yield mock


@pytest.fixture(autouse=True)
def mock_gex_regular_session() -> Any:
    """GEX 抓取在非常規交易時段會走「RTH 鎖定」分支；預設固定為盤中，避免測試
    結果隨執行時刻改變。需要盤後情境的測試自行覆寫為 False。"""
    with patch(
        "market_analysis.index_microstructure._gex_session_is_regular",
        return_value=True,
    ) as mock:
        yield mock


@pytest.fixture(autouse=True)
def mock_vwap_and_confirmed_bar() -> Any:
    """全域 mock TP3-終局平倉 (微觀結構出場決策矩陣) 所需的 VWAP 帶量失守判定
    (`_build_symbol_metrics`)，避免任何測試一旦提供非 None 的 radar 資料
    (`r_data`)，就意外觸發 `fetch_session_vwap`/`get_confirmed_15m_bar` 的真實
    網路呼叫。預設 VWAP 回傳 0.0（fail-safe：呼叫端視為抓取失敗，不判定失守）、
    確認 K 棒回傳 None（同樣視為資料不足，不判定觸發）。個別測試如需驗證
    VWAP 帶量失守判定本身，可自行以更內層的 patch 覆寫這兩個 fixture。

    函式（非 session）作用域的理由與上方 `mock_fetch_symbol_gex_metrics`
    相同：確保任何模組需要以同名 fixture 覆寫時真正生效。"""
    with (
        patch(
            "market_analysis.vwap_utils.fetch_session_vwap",
            new_callable=AsyncMock,
            return_value=0.0,
        ) as mock_vwap,
        patch(
            "market_analysis.price_volume_alert.get_confirmed_15m_bar",
            new_callable=AsyncMock,
            return_value=None,
        ) as mock_bar,
    ):
        yield mock_vwap, mock_bar


@pytest.fixture(scope="session", autouse=True)
def mock_symbol_validation() -> Any:
    """Globally mock validate_symbol to return True for common test symbols."""
    from services.market_data_service import validate_symbol as _real_validate_symbol

    with patch(
        "services.market_data_service.validate_symbol", new_callable=AsyncMock
    ) as mock:
        mock.return_value = True
        mock.real_fn = _real_validate_symbol
        yield mock


@pytest.fixture(scope="session", autouse=True)
def mock_db_name() -> Any:
    with patch("config.DB_NAME", TEST_DB_NAME):
        yield


@pytest.fixture(scope="session")
def db_conn() -> Any:
    conn = sqlite3.connect(TEST_DB_NAME)
    # Run migrations
    from database.core import run_migrations

    run_migrations()
    yield conn
    conn.close()


@pytest.fixture(autouse=True)
def clean_db(db_conn: Any):  # type: ignore
    # Clear memory caches to avoid cross-test contamination
    try:
        from market_analysis.sentiment_engine import _iv_cache

        _iv_cache.clear()
    except Exception:
        pass
    try:
        from services.market_data_service import (
            _option_chain_cache,
            _option_expiries_cache,
            _quote_cache,
            _valid_symbol_cache,
        )

        _option_chain_cache.clear()
        _option_expiries_cache.clear()
        if hasattr(_quote_cache, "clear"):
            _quote_cache.clear()
        if hasattr(_valid_symbol_cache, "clear"):
            _valid_symbol_cache.clear()
    except Exception:
        pass

    # 通知設定快取是模組層級狀態；測試會以 db_conn 直接寫入 / 清空資料表，
    # 必須同步清除，否則前一個測試的設定會殘留在快取中
    try:
        from database.notifications import clear_notification_settings_cache

        clear_notification_settings_cache()
    except Exception:
        pass

    try:
        from database.intraday_scanners import clear_intraday_scanner_settings_cache

        clear_intraday_scanner_settings_cache()
    except Exception:
        pass

    # 通知送達記錄器同為模組層級緩衝區
    try:
        from services.notification_dispatch_recorder import (
            clear_buffer as clear_dispatch_buffer,
        )

        clear_dispatch_buffer()
    except Exception:
        pass

    # 前向蒐集記錄器是模組層級緩衝區，避免跨測試殘留
    try:
        from market_analysis.evaluation_recorder import clear_buffer

        clear_buffer()
    except Exception:
        pass

    # Clear tables before each test if needed
    cursor = db_conn.cursor()
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
    tables = cursor.fetchall()

    import re

    table_pattern = re.compile(r"^[a-zA-Z0-9_]+$")

    for (table,) in tables:
        if table != "schema_versions":
            if table_pattern.match(table):
                # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
                cursor.execute(f"DELETE FROM {table}")
    db_conn.commit()
    yield
    try:
        db_conn.rollback()
    except Exception:
        pass


@pytest.fixture
def mock_interaction() -> Any:
    interaction = AsyncMock()
    interaction.response = AsyncMock()
    interaction.followup = AsyncMock()
    interaction.user.id = 123456789
    interaction.user.name = "testuser"
    interaction.guild_id = 987654321
    return interaction


@pytest.fixture
def mock_market_data() -> Any:
    with (
        patch("services.market_data_service.get_quote", autospec=True) as mock_price,
        patch(
            "services.market_data_service.get_history_df", autospec=True
        ) as mock_hist,
    ):
        mock_price.return_value = {"c": 150.0}
        yield mock_price, mock_hist


@pytest.fixture
def mock_llm() -> Any:
    with patch(
        "services.llm_service.generate_market_report", autospec=True
    ) as mock_report:
        mock_report.return_value = "Mocked LLM Report"
        yield mock_report


@pytest.fixture(autouse=True)
def reset_uoa_spot_anchor() -> Any:
    """UOA 首次偵測現價錨點與方向翻轉追蹤是模組層級快取；每個測試前後清空，避免
    前一個測試（同標的／同合約、不同現價或方向）改寫下一個測試的判定。"""
    from market_analysis.sentiment.uoa_detector import (
        _uoa_spot_anchor,
        clear_uoa_direction_history,
    )

    _uoa_spot_anchor.clear()
    clear_uoa_direction_history()
    yield
    _uoa_spot_anchor.clear()
    clear_uoa_direction_history()
