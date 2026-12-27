import math
from datetime import datetime
from typing import Any, List, Optional, Sequence
import sqlite3
import logging
from dataclasses import dataclass
import config

from database.connection import execute_write_many, get_read_connection

logger = logging.getLogger(__name__)

# 帳戶資料讀取失敗時附在口數建議上的警示（須含「暫停」，/x 據此略過「0 口原因」行）
USER_CONTEXT_LOAD_FAILED_WARNING = "帳戶資料讀取失敗：暫停口數建議"


@dataclass
class UserContext:
    user_id: int
    capital: float  # 總資金
    risk_limit: float  # 基準風險上限 %
    total_weighted_delta: float  # 組合總加權 Delta (目前持倉)
    total_theta: float  # 組合總每日 Theta (目前持倉)
    total_gamma: float  # 組合總 Gamma (目前持倉)
    total_vanna: float = 0.0  # 組合總 Vanna
    last_rehedge_alert_time: int = 0  # 上次發送回補警報的時間 (Unix Timestamp)
    dynamic_tau: float = 1.0  # 自動優化對沖係數
    option_alert_mode: int = 1  # 期權警報模式: 0=OFF, 1=ALL, 2=PORTFOLIO_ONLY
    enable_vtr: bool = True  # 是否啟用虛擬交易室 (GhostTrader) 自動跟單
    enable_psq_watchlist: bool = False  # 是否對 add_watch 標的執行 PowerSqueeze 追蹤
    enable_analyst_agent: bool = False  # 是否啟用 Wall Street Analyst Agent 每日推播
    polymarket_threshold: float = 10000.0  # Polymarket 巨鯨監控門檻 (USD, 0=關閉)
    polymarket_use_llm: bool = True  # 是否使用 LLM 進行 Polymarket 交易分析
    polymarket_slippage: float = 2.0  # Polymarket 巨鯨判定目標滑價百分比 (預設 2.0%)
    is_professional_mode: bool = True  # 專業模式 / 觀戰模式切換
    monthly_expense: float = 0.0  # 每月支出預算

    tax_reserve_rate: float = 0.20  # 稅務預留比例 (預設 20%)
    cash_reserve: float = 0.0  # 現金儲備 (用於生存天數計算)
    cash_reserve_is_set: bool = False  # 是否已明確設定現金儲備 (區分 NULL 與顯式 0)
    can_trade_spreads: bool = False  # 是否具備複式選擇權 (Spread) 交易權限
    cash_reserve_protection: bool = True  # 是否啟動備用金與新資金動用率的風控防禦
    enable_macro_top_escape_defense: bool = (
        False  # 是否啟用宏觀逃頂前瞻防禦 (Dynamic Rollover Scenario 6)，嚴格 opt-in
    )
    trading_strategy: str = (
        "RIGHT_SIDE"  # 交易策略模式: RIGHT_SIDE/LEFT_SIDE/SHORT_SIDE/DYNAMIC
    )
    risk_appetite: str = "DEFENSIVE"  # 風險偏好: DEFENSIVE/AGGRESSIVE
    # 提領跑道（docs/risk_portfolio/05）：withdrawal_amount = 0 代表未啟用
    withdrawal_amount: float = 0.0  # 每次提領額（基準月購買力，USD）
    withdrawal_anchor_month: Optional[str] = None  # 通膨調整基準月 YYYY-MM
    withdrawal_months: str = "1,7"  # 每年提領月份
    withdrawal_target_weights: Optional[str] = None  # JSON；None = 現有持股等權
    # 宣告的股票占比 0–100，其餘為 BOXX＋現金；-1 = 未啟用
    target_equity_pct: float = -1.0
    # 體制風控模式: AUTO_SWITCH（自動切換，預設）/LOCKED_CONSERVATIVE（固定保守）
    # 持久化於 regime_profile_mode_choice 欄位
    regime_profile_mode: str = "AUTO_SWITCH"
    # True = 讀取帳戶資料失敗，其餘欄位僅為佔位值，呼叫端須 fail closed
    load_failed: bool = False


# ==========================================
# 使用者設定檔 (User Settings) CRUD
# ==========================================


_VALID_TRADING_STRATEGIES: frozenset[str] = frozenset(
    {"RIGHT_SIDE", "LEFT_SIDE", "SHORT_SIDE", "DYNAMIC"}
)
_VALID_RISK_APPETITES: frozenset[str] = frozenset({"DEFENSIVE", "AGGRESSIVE"})
# 必須與 market_analysis.regime_profile.PROFILE_MODES 同步 (database 層不直接
# 匯入以避免循環相依；test_regime_profile_setting.py 有同步測試)。
_VALID_REGIME_PROFILE_MODES: frozenset[str] = frozenset(
    {"LOCKED_CONSERVATIVE", "AUTO_SWITCH"}
)


def _normalize_regime_profile_mode(value: Any) -> str:
    """僅明確的 LOCKED_CONSERVATIVE 為固定保守；未知值、NULL 或型別不符回自動切換。

    讀取失敗不經此函式，由呼叫端 fail-closed。
    """
    if isinstance(value, str) and value in _VALID_REGIME_PROFILE_MODES:
        return value
    return "AUTO_SWITCH"


# CPIAUCSL 自 1947-01 起有資料；基準月早於此或晚於本月都查不到 CPI，
# 通膨調整會靜默失效，因此一律拒絕。
ANCHOR_MONTH_MIN = "1947-01"
# 任一欄位變動都讓既有跑道快照失效（刪除，待下次收盤以新設定重算）
_WITHDRAWAL_KEYS: frozenset[str] = frozenset(
    {"withdrawal_amount", "withdrawal_anchor_month", "withdrawal_months"}
)


def _normalize_anchor_month(value: Any) -> Optional[str]:
    """`YYYY-MM`，介於 1947-01 與本月之間；不合法回傳 None（該欄位不更新，不靜默寫入壞值）。"""
    text = str(value).strip()
    parts = text.split("-")
    if len(parts) != 2 or not (parts[0].isdigit() and parts[1].isdigit()):
        return None
    year, month = int(parts[0]), int(parts[1])
    if len(parts[0]) != 4 or not 1 <= month <= 12:
        return None
    normalized = f"{year:04d}-{month:02d}"
    this_month = datetime.now().strftime("%Y-%m")
    if not ANCHOR_MONTH_MIN <= normalized <= this_month:
        return None
    return normalized


def _normalize_withdrawal_months(value: Any) -> Optional[str]:
    """逗號分隔的 1–12 月份，去重排序；空或含非法值回傳 None。"""
    try:
        months = sorted({int(x) for x in str(value).split(",") if x.strip()})
    except ValueError:
        return None
    if not months or any(not 1 <= m <= 12 for m in months):
        return None
    return ",".join(str(m) for m in months)


def upsert_user_config(user_id: int, **kwargs) -> bool:  # type: ignore
    """
    單一更新路徑 (Single Update Path)：
    根據傳入的關鍵字參數動態更新 user_settings 表中的欄位。
    """
    if not kwargs:
        return False

    try:
        # 2. 轉譯別名 (Aliases) 確保與 README/CLI 參數對齊
        if "expense" in kwargs and kwargs["expense"] is not None:
            kwargs["monthly_expense"] = kwargs.pop("expense")

        # 3. 動態構建 SQL SET 子句 (白名單防護)
        allowed_keys = {
            "capital",
            "risk_limit",
            "last_rehedge_alert_time",
            "dynamic_tau",
            "option_alert_mode",
            "enable_vtr",
            "enable_psq_watchlist",
            "enable_analyst_agent",
            "polymarket_threshold",
            "polymarket_use_llm",
            "polymarket_slippage",
            "monthly_expense",
            "tax_reserve_rate",
            "cash_reserve",
            "can_trade_spreads",
            "cash_reserve_protection",
            "enable_macro_top_escape_defense",
            "trading_strategy",
            "risk_appetite",
            "withdrawal_amount",
            "withdrawal_anchor_month",
            "withdrawal_months",
            "withdrawal_target_weights",
            "target_equity_pct",
            "regime_profile_mode",
            "tactical_buffer",
            "formal_single_name_cap",
        }
        update_pairs = []
        values = []
        touched_withdrawal = False

        for key, value in kwargs.items():
            if key in allowed_keys and value is not None:
                if key == "capital":
                    value = max(float(value), 1.0)
                elif key == "risk_limit":
                    value = max(1.0, min(value, 50.0))
                elif key == "option_alert_mode":
                    value = max(0, min(int(value), 2))
                elif key in [
                    "polymarket_threshold",
                    "monthly_expense",
                    "cash_reserve",
                    "withdrawal_amount",
                ]:
                    value = max(0.0, float(value))
                elif key == "polymarket_slippage":
                    value = max(0.1, min(float(value), 10.0))
                elif key == "tax_reserve_rate":
                    value = max(0.0, min(float(value), 1.0))
                elif key == "trading_strategy":
                    # 必須與 dynamic_rollover.models.TradingStrategyMode 同步
                    # (不直接匯入：database 層匯入引擎套件會形成循環)。曾漏掉
                    # SHORT_SIDE，使 /settings 選擇「做空交易」被靜默改寫為
                    # RIGHT_SIDE；test_short_entry_scenario.py 有對 enum 的同步測試。
                    value = (
                        value if value in _VALID_TRADING_STRATEGIES else "RIGHT_SIDE"
                    )
                elif key == "risk_appetite":
                    # 必須與 dynamic_rollover.models.RiskAppetite 同步 (同上，
                    # 不直接匯入以避免循環相依)。未知值一律回退 DEFENSIVE。
                    value = value if value in _VALID_RISK_APPETITES else "DEFENSIVE"
                elif key == "regime_profile_mode":
                    value = _normalize_regime_profile_mode(value)
                elif key in ("tactical_buffer", "formal_single_name_cap"):
                    # 僅接受 True/False/0/1；其他值略過此欄位、保留原值
                    if not isinstance(value, int) or value not in (0, 1):
                        continue
                    value = int(value)

                elif key == "target_equity_pct":
                    # < 0 → -1.0（未啟用）；0 是合法目標（全數 BOXX）；> 100 夾到 100
                    # NaN 會被 SQLite 存成 NULL 並被讀回 -1.0，等於靜默關閉；
                    # 因此 NaN 一律視為無效輸入，略過此欄位、保留原值
                    num = float(value)
                    if math.isnan(num):
                        continue
                    value = -1.0 if num < 0 else min(num, 100.0)
                elif key == "withdrawal_anchor_month":
                    value = _normalize_anchor_month(value)
                    if value is None:
                        continue
                elif key == "withdrawal_months":
                    value = _normalize_withdrawal_months(value)
                    if value is None:
                        continue

                # 對外鍵名不變，實際寫入 v112 的新欄位
                column = (
                    "regime_profile_mode_choice"
                    if key == "regime_profile_mode"
                    else key
                )
                update_pairs.append(f"{column} = ?")
                values.append(value)
                touched_withdrawal = touched_withdrawal or key in _WITHDRAWAL_KEYS

        if not update_pairs:
            return False

        # 4. 參數化執行更新
        sql = f"UPDATE user_settings SET {', '.join(update_pairs)} WHERE user_id = ?"
        values.append(user_id)

        # 「確保使用者紀錄存在」與「更新欄位」必須同屬一個交易，否則兩者之間
        # 可能被其他寫入插隊。走批次寫入入口，整批共用一個交易、只 commit 一次。
        statements: list[tuple[str, tuple[Any, ...]]] = [
            (
                """
            INSERT OR IGNORE INTO user_settings (user_id, capital, risk_limit, cash_reserve)
            VALUES (?, 100000.0, 15.0, NULL)
        """,
                (user_id,),
            ),
            (sql, tuple(values)),
        ]
        if touched_withdrawal:
            # 舊快照是以舊設定算的，留著會讓面板顯示與新設定不符的跑道
            statements.append(
                (
                    "DELETE FROM withdrawal_runway_snapshot WHERE user_id = ?",
                    (user_id,),
                )
            )
        # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        execute_write_many(statements)
        return True

    except Exception as e:
        logger.error(f"執行 upsert_user_config 失敗 (User: {user_id}): {e}")
        return False


def calculate_auto_capital(
    user_id: int, conn: sqlite3.Connection | None = None
) -> float:
    """
    自動計算總資金：加總持倉 (HOLDING)、期權 (TRADE) 與現金儲備 (cash_reserve)
    持倉價值 = avg_cost * quantity
    期權價值 = entry_price * quantity * 100
    現金儲備 = cash_reserve
    """
    should_close = False
    if conn is None:
        conn = get_read_connection()
        should_close = True
    try:
        cursor = conn.cursor()
        # 1. 取得現金儲備
        cursor.execute(
            "SELECT cash_reserve FROM user_settings WHERE user_id = ?", (user_id,)
        )
        row = cursor.fetchone()
        cash_reserve = float(row[0]) if row and row[0] is not None else 0.0

        # 2. 取得 HOLDING 和 TRADE 的 metadata
        cursor.execute(
            "SELECT context_type, metadata FROM assets WHERE user_id = ? AND context_type IN ('HOLDING', 'TRADE')",
            (user_id,),
        )
        rows = cursor.fetchall()

        holdings_value = 0.0
        options_value = 0.0

        import json

        for ctx_type, metadata_json in rows:
            if not metadata_json:
                continue
            try:
                meta = json.loads(metadata_json)
                qty = float(meta.get("quantity", 0.0))
                # 一律取絕對值：本函式算的是「帳戶規模」，而帳戶規模是資本
                # 佔用的**量值**，與部位方向無關。
                #
                # 早期版本用帶號 qty，使空頭部位從總資本中**扣除**自身名目
                # 價值。由於 capital 是曝險百分比、portfolio_heat、凱利預算與
                # 財務跑道的共同分母，一個夠大的空頭會把分母壓向 max(..., 1.0)
                # 的地板，讓所有百分比同時爆表。空頭選擇權 (Covered Call / CSP)
                # 早已存在，只是名目較小所以症狀不明顯；空頭現貨會放大它。
                if ctx_type == "HOLDING":
                    avg_cost = float(meta.get("avg_cost", 0.0))
                    holdings_value += abs(qty) * avg_cost
                elif ctx_type == "TRADE":
                    entry_price = float(meta.get("entry_price", 0.0))
                    options_value += abs(qty) * entry_price * 100.0
            except Exception as ex:
                logger.error(f"解析 asset metadata 失敗: {ex}")

        # 帳戶全空 (無持倉、無現金儲備) 時不以 $100,000 之類的常數冒充：落到
        # 1.0 下限，部位建議自然歸零 (fail-closed)，直到使用者設定現金儲備。
        total_val = holdings_value + options_value + cash_reserve
        return max(total_val, 1.0)
    finally:
        if should_close:
            conn.close()


def get_user_capital(user_id: int) -> float:
    """取得自動計算的總資金：加總持倉 (HOLDING)、期權 (TRADE) 與現金儲備 (cash_reserve)"""
    return calculate_auto_capital(user_id)


def get_user_risk_limit(user_id: int) -> float:
    """從資料庫獲取使用者的個人化風險上限 (Base Risk Limit %)"""
    conn = None
    try:
        conn = get_read_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT risk_limit FROM user_settings WHERE user_id = ?", (user_id,)
        )
        row = cursor.fetchone()
        return float(row[0]) if row and row[0] is not None else 15.0
    except Exception as e:
        logger.error(f"無法讀取使用者 {user_id} 的風險限制: {e}")
        return 15.0
    finally:
        if conn:
            conn.close()


def get_all_user_ids() -> Any:
    """取得資料庫中所有出現過的使用者 ID"""
    conn = None
    try:
        conn = get_read_connection()
        cursor = conn.cursor()
        # UNION 自動去重
        cursor.execute("""
            SELECT user_id FROM portfolio
            UNION
            SELECT user_id FROM watchlist
            UNION
            SELECT user_id FROM user_settings
            UNION
            SELECT user_id FROM assets
        """)
        rows = cursor.fetchall()
        return [row[0] for row in rows]
    except Exception as e:
        logger.error(f"獲取所有使用者 ID 失敗: {e}")
        return []
    finally:
        if conn:
            conn.close()


def get_user_ids_by_trading_strategy(strategies: Sequence[str]) -> List[int]:
    """取得 `trading_strategy` 落在指定集合內的使用者 ID (單次查詢)。

    SHORT_ENTRY 情境用它把「沒有任何持倉的做空／動態使用者」併入 15 分鐘
    評估迴圈——該迴圈原本只涵蓋有持倉的使用者，純現金的做空使用者永遠不會
    被評估。讀取失敗回傳空清單 (fail-closed：不評估)。
    """
    if not strategies:
        return []
    conn = None
    try:
        conn = get_read_connection()
        cursor = conn.cursor()
        # 靜態 SQL + Python 端過濾：避免依集合大小動態組出 IN (?, ?, ...) 字串。
        # user_settings 每位使用者一列，資料量極小。
        wanted = {str(s) for s in strategies}
        cursor.execute("SELECT user_id, trading_strategy FROM user_settings")
        return [int(row[0]) for row in cursor.fetchall() if row[1] in wanted]
    except Exception as e:
        logger.error(f"依交易策略查詢使用者 ID 失敗: {e}")
        return []
    finally:
        if conn:
            conn.close()


def any_user_local_tunnel_enabled() -> bool:
    """檢查 TUNNEL_URL 是否已配置（向下相容既有調用）。"""
    return bool(getattr(config, "TUNNEL_URL", ""))


def _sum_user_greeks(
    cursor: sqlite3.Cursor, user_id: int
) -> tuple[float, float, float, float]:
    """單一使用者 TRADE／HOLDING 部位的 (delta, theta, gamma, vanna) 加總。

    沿用呼叫端的連線與 cursor。無部位時 SUM 為 NULL，一律以 0.0 取代。
    metadata.theta 由 refresh_portfolio_greeks 以 py_vollib 的 analytical theta
    (已是每日值) × 口數 × 100 寫入，本身就是每部位每日 Theta 美元值，不可再除以 365。
    """
    cursor.execute(
        """
        SELECT
            SUM(COALESCE(CAST(json_extract(metadata, '$.weighted_delta') AS REAL), 0.0)),
            SUM(COALESCE(CAST(json_extract(metadata, '$.theta') AS REAL), 0.0)),
            SUM(COALESCE(CAST(json_extract(metadata, '$.gamma') AS REAL), 0.0)),
            SUM(COALESCE(CAST(json_extract(metadata, '$.vanna') AS REAL), 0.0))
        FROM assets
        WHERE user_id = ? AND context_type IN ('TRADE', 'HOLDING')
        """,
        (user_id,),
    )
    g = cursor.fetchone()
    return (
        float(g[0] or 0.0),
        float(g[1] or 0.0),
        float(g[2] or 0.0),
        float(g[3] or 0.0),
    )


def get_cash_reserve_strict(user_id: int) -> Optional[float]:
    """嚴格讀取現金儲備。

    查無設定列、值為 NULL、非有限或為負時回傳 None（不補 0）。DB 例外直接拋出，
    由呼叫端視為未知。
    """
    conn = get_read_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT cash_reserve FROM user_settings WHERE user_id = ?", (user_id,)
        )
        row = cursor.fetchone()
    finally:
        conn.close()

    if row is None or row[0] is None:
        return None
    try:
        value = float(row[0])
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and value >= 0 else None


def get_regime_profile_mode_strict(user_id: int) -> str:
    """嚴格讀取體制風控模式。

    查無設定列、NULL 或未知值回自動切換；DB 例外直接拋出，由呼叫端 fail-closed。
    """
    conn = get_read_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT regime_profile_mode_choice FROM user_settings WHERE user_id = ?",
            (user_id,),
        )
        row = cursor.fetchone()
    finally:
        conn.close()
    return _normalize_regime_profile_mode(None if row is None else row[0])


def get_tactical_buffer_strict(user_id: int) -> bool:
    """嚴格讀取戰術緩衝設定。

    查無設定列或 NULL 回 False；0／1 以外的值拋出 ValueError；DB 例外直接拋出。
    """
    conn = get_read_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT tactical_buffer FROM user_settings WHERE user_id = ?", (user_id,)
        )
        row = cursor.fetchone()
    finally:
        conn.close()

    if row is None or row[0] is None:
        return False
    value = row[0]
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    raise ValueError(f"tactical_buffer 值異常: {value!r}")


def get_formal_single_name_cap_strict(user_id: int) -> bool:
    """嚴格讀取正式期單檔上限開關。

    查無設定列或 NULL 回 False；0／1 以外的值拋出 ValueError；DB 例外直接拋出。
    """
    conn = get_read_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT formal_single_name_cap FROM user_settings WHERE user_id = ?",
            (user_id,),
        )
        row = cursor.fetchone()
    finally:
        conn.close()

    if row is None or row[0] is None:
        return False
    value = row[0]
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    raise ValueError(f"formal_single_name_cap 值異常: {value!r}")


def get_full_user_context(user_id: int) -> UserContext:
    """
    帳戶上下文提供者 (User Context Provider)：
    一次性獲取帳戶設定與組合希臘字母指標，極大化 I/O 效率。
    使用單一 SQL 查詢同時聚合設定與 Greeks。
    """
    conn = None
    try:
        conn = get_read_connection()
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()

        cursor.execute("SELECT * FROM user_settings WHERE user_id = ?", (user_id,))
        user_row = cursor.fetchone()

        # 🚀 [Unified Asset Lifecycle] 從 assets 表聚合 Greeks（兩條路徑共用）
        sum_delta, sum_theta, sum_gamma, sum_vanna = _sum_user_greeks(cursor, user_id)

        if not user_row:
            # 尚未儲存過帳戶設定的使用者：Greeks 仍取自 assets（唯讀聚合），
            # 其餘欄位維持 dataclass 預設值。
            capital = calculate_auto_capital(user_id, conn)
            return UserContext(
                user_id,
                capital,
                15.0,
                sum_delta,
                sum_theta,
                sum_gamma,
                sum_vanna,
            )

        # metadata.theta 由 refresh_portfolio_greeks 以 py_vollib 的 analytical theta
        # (已是每日值) × 口數 × 100 寫入，本身就是每部位每日 Theta 美元值，
        # 不可再除以 365（見 _sum_user_greeks）。
        # 處理基本設定與空值
        capital = calculate_auto_capital(user_id, conn)
        risk_limit = (
            float(user_row["risk_limit"])
            if user_row["risk_limit"] is not None
            else 15.0
        )

        # Helper for booleans and defaults
        def _get_val(key: str, default: Any) -> Any:
            if key in user_row.keys() and user_row[key] is not None:
                return user_row[key]
            return default

        return UserContext(
            user_id=user_id,
            capital=capital,
            risk_limit=risk_limit,
            total_weighted_delta=sum_delta,
            total_theta=sum_theta,
            total_gamma=sum_gamma,
            total_vanna=sum_vanna,
            last_rehedge_alert_time=_get_val("last_rehedge_alert_time", 0),
            dynamic_tau=_get_val("dynamic_tau", 1.0),
            option_alert_mode=_get_val("option_alert_mode", 1),
            enable_vtr=bool(_get_val("enable_vtr", True)),
            enable_psq_watchlist=bool(_get_val("enable_psq_watchlist", False)),
            enable_analyst_agent=bool(_get_val("enable_analyst_agent", False)),
            polymarket_threshold=_get_val("polymarket_threshold", 10000.0),
            polymarket_use_llm=bool(_get_val("polymarket_use_llm", True)),
            polymarket_slippage=_get_val("polymarket_slippage", 2.0),
            is_professional_mode=bool(_get_val("is_professional_mode", True)),
            monthly_expense=_get_val("monthly_expense", 0.0),
            tax_reserve_rate=_get_val("tax_reserve_rate", 0.20),
            cash_reserve=_get_val("cash_reserve", 0.0),
            cash_reserve_is_set=(
                "cash_reserve" in user_row.keys()
                and user_row["cash_reserve"] is not None
            ),
            can_trade_spreads=bool(_get_val("can_trade_spreads", False)),
            cash_reserve_protection=bool(_get_val("cash_reserve_protection", True)),
            enable_macro_top_escape_defense=bool(
                _get_val("enable_macro_top_escape_defense", False)
            ),
            trading_strategy=_get_val("trading_strategy", "RIGHT_SIDE"),
            risk_appetite=_get_val("risk_appetite", "DEFENSIVE"),
            withdrawal_amount=float(_get_val("withdrawal_amount", 0.0)),
            withdrawal_anchor_month=_get_val("withdrawal_anchor_month", None),
            withdrawal_months=_get_val("withdrawal_months", "1,7"),
            withdrawal_target_weights=_get_val("withdrawal_target_weights", None),
            target_equity_pct=float(_get_val("target_equity_pct", -1.0)),
            regime_profile_mode=_normalize_regime_profile_mode(
                _get_val("regime_profile_mode_choice", None)
            ),
        )

    except Exception as e:
        logger.error(f"獲取 UserContext 失敗 (UID: {user_id}): {e}")
        return UserContext(
            user_id,
            100000.0,
            15.0,
            0.0,
            0.0,
            0.0,
            regime_profile_mode="LOCKED_CONSERVATIVE",
            load_failed=True,
        )
    finally:
        if conn:
            conn.close()
