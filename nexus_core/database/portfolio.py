from typing import Any
import sqlite3
import json

from database.connection import (
    execute_write,
    execute_write_many,
    get_read_connection,
)


# ==========================================
# 交易持倉 (Portfolio) CRUD (綁定 user_id)
# ==========================================
def add_portfolio_record(
    user_id: Any,
    symbol: Any,
    opt_type: Any,
    strike: Any,
    expiry: Any,
    entry_price: Any,
    quantity: Any,
    stock_cost: Any = 0.0,
    weighted_delta: float = 0.0,
    theta: float = 0.0,
    gamma: float = 0.0,
    trade_category: str = "SPECULATIVE",
) -> Any:
    # 🚀 自動抓取目前持倉數據以取得現貨成本 (如果傳入的為 0.0)
    if stock_cost == 0.0:
        conn = get_read_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT metadata FROM assets WHERE user_id = ? AND symbol = ? AND context_type = 'HOLDING'",
                (user_id, symbol.upper()),
            )
            h_row = cursor.fetchone()
        finally:
            conn.close()
        if h_row:
            try:
                m_hold = json.loads(h_row[0]) if h_row[0] else {}
                stock_cost = float(m_hold.get("avg_cost", 0.0))
            except Exception:
                pass

    metadata = {
        "opt_type": opt_type,
        "strike": strike,
        "expiry": expiry,
        "entry_price": entry_price,
        "quantity": quantity,
        "stock_cost": stock_cost,
        "weighted_delta": weighted_delta,
        "theta": theta,
        "gamma": gamma,
        "category": trade_category,
    }

    return execute_write(
        """
        INSERT INTO assets (user_id, symbol, context_type, metadata)
        VALUES (?, ?, 'TRADE', ?)
    """,
        (user_id, symbol.upper(), json.dumps(metadata)),
    )


def archive_expired_portfolio_records() -> None:
    """
    [Requirement Four] 自動將 DTE <= 0 且已經完成交割結算、現價歸零或履約的合約自 assets 中剝離，移入 archived_assets。
    """
    import logging
    from datetime import datetime

    logger = logging.getLogger(__name__)

    conn = get_read_connection()
    cursor = conn.cursor()

    try:
        # 先確認表是否存在，避免在 Migration 還沒跑完時報錯
        cursor.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='archived_assets'"
        )
        if not cursor.fetchone():
            return

        cursor.execute(
            "SELECT id, user_id, symbol, context_type, risk_weight, metadata, last_scan_id, created_at, updated_at FROM assets WHERE context_type = 'TRADE'"
        )
        rows = cursor.fetchall()

        today = datetime.now().date()
        expired_ids = []
        expired_records = []

        for row in rows:
            (
                asset_id,
                user_id,
                symbol,
                context_type,
                risk_weight,
                meta_json,
                last_scan_id,
                created_at,
                updated_at,
            ) = row
            m = json.loads(meta_json) if meta_json else {}
            expiry = m.get("expiry")
            if expiry:
                try:
                    exp_date = datetime.strptime(expiry, "%Y-%m-%d").date()
                    if exp_date <= today:
                        expired_ids.append(asset_id)
                        expired_records.append(
                            (
                                user_id,
                                symbol,
                                context_type,
                                risk_weight,
                                meta_json,
                                last_scan_id,
                                created_at,
                                updated_at,
                            )
                        )
                except Exception as e:
                    logger.error(f"解析到期日失敗 for asset_id={asset_id}: {e}")

        if expired_ids:
            placeholders = ",".join("?" for _ in expired_ids)
            # 存檔 INSERT 與原表 DELETE 必須同屬一個交易，否則中途失敗會造成
            # 「已複製但未刪除」（重複）或「已刪除但未複製」（資料遺失）。
            # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
            execute_write_many(
                [
                    (
                        """
                INSERT INTO archived_assets (user_id, symbol, context_type, risk_weight, metadata, last_scan_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                        expired_records,
                        True,
                    ),
                    (
                        f"DELETE FROM assets WHERE id IN ({placeholders})",
                        tuple(expired_ids),
                    ),
                ]
            )
            logger.info(
                f"成功將 {len(expired_ids)} 筆已過期合約移至歷史存檔資料庫 (Archive DB)"
            )
    except Exception as e:
        logger.exception(f"自動過期存檔處理失敗: {e}")
    finally:
        conn.close()


def get_user_portfolio(user_id: Any):  # type: ignore
    """取得特定使用者的持倉。

    ⚠️ 刻意**不**呼叫 `archive_expired_portfolio_records()`：那是一個全表掃描的
    歸檔**寫入交易**，過去掛在這條純讀取路徑上，等於每次讀取持倉都取得一次寫入
    鎖。盤中高頻迴圈（例如已移除的 15 分鐘自選雷達）反覆呼叫時，是
    `database is locked` 的主要來源之一。歸檔已改由 03:00 ET 的離峰排程負責
    （`cogs/trading/scheduler.py::kv_cache_dedup_purge`）。
    """
    conn = get_read_connection()
    cursor = conn.cursor()
    try:
        # 🚀 自動抓取該用戶的所有目前持倉數據 (HOLDING)
        cursor.execute(
            "SELECT symbol, metadata FROM assets WHERE user_id = ? AND context_type = 'HOLDING'",
            (user_id,),
        )
        holding_map = {}
        for h_row in cursor.fetchall():
            sym, meta_json = h_row
            m_hold = json.loads(meta_json) if meta_json else {}
            holding_map[sym.upper()] = float(m_hold.get("avg_cost", 0.0))

        cursor.execute(
            "SELECT id, symbol, metadata FROM assets WHERE user_id = ? AND context_type = 'TRADE'",
            (user_id,),
        )
        rows = []
        for row in cursor.fetchall():
            asset_id, sym, meta_json = row
            m = json.loads(meta_json) if meta_json else {}
            sym_upper = sym.upper()
            # 🚀 優先從 HOLDING 抓取目前持倉成本，若無則 fallback
            stock_cost = holding_map.get(sym_upper, m.get("stock_cost", 0.0))
            rows.append(
                (
                    asset_id,
                    sym,
                    m.get("opt_type"),
                    m.get("strike"),
                    m.get("expiry"),
                    m.get("entry_price"),
                    m.get("quantity"),
                    stock_cost,
                    m.get("weighted_delta", 0.0),
                    m.get("theta", 0.0),
                    m.get("gamma", 0.0),
                    m.get("category", "SPECULATIVE"),
                )
            )
        return rows
    finally:
        conn.close()


def get_all_portfolio() -> Any:
    """取得全站所有持倉 (包含 TRADE 與 HOLDING，供背景排程使用)。

    ⚠️ 同 `get_user_portfolio()`：不再觸發歸檔寫入，詳見該函式的說明。
    """
    conn = get_read_connection()
    cursor = conn.cursor()
    try:
        # 1. 抓取全站所有現貨持倉數據 (HOLDING)
        cursor.execute(
            "SELECT id, user_id, symbol, metadata FROM assets WHERE context_type = 'HOLDING'"
        )
        holding_map = {}
        holding_rows = []
        for h_row in cursor.fetchall():
            asset_id, uid, sym, meta_json = h_row
            m_hold = json.loads(meta_json) if meta_json else {}
            avg_cost = float(m_hold.get("avg_cost", 0.0))
            qty = float(m_hold.get("quantity", 0.0))
            holding_map[(uid, sym.upper())] = avg_cost
            # qty != 0：空頭現貨持倉 (qty < 0) 同樣必須納入全站持倉饋送。
            # 早期版本是 `if qty > 0`，會讓做空現貨部位對 audit_real_portfolio_risk()
            # 與盤後 check_portfolio_status_logic() **完全隱形**——組合層的
            # Beta 加權 Delta、曝險百分比、保證金熱度全部看不到它。這是
            # 「risk_engine 假設全多頭」缺口中影響面最大的一行。
            # 下游的 Greeks 加總 (market_analysis/portfolio.py) 本來就吃帶號
            # quantity，不需要另外處理。
            if qty != 0:
                holding_rows.append(
                    (
                        uid,
                        asset_id,
                        sym,
                        "stock",
                        avg_cost,
                        "PERPETUAL",
                        avg_cost,
                        qty,
                        avg_cost,
                        m_hold.get("weighted_delta", 0.0),
                        0.0,
                        0.0,
                        "HOLDING",
                    )
                )

        # 2. 抓取全站所有期權持倉 (TRADE)
        cursor.execute(
            "SELECT user_id, id, symbol, metadata FROM assets WHERE context_type = 'TRADE'"
        )
        rows = []
        for row in cursor.fetchall():
            uid, asset_id, sym, meta_json = row
            m = json.loads(meta_json) if meta_json else {}
            sym_upper = sym.upper()
            # 🚀 優先從 HOLDING 抓取目前持倉成本，若無則 fallback
            stock_cost = holding_map.get((uid, sym_upper), m.get("stock_cost", 0.0))
            rows.append(
                (
                    uid,
                    asset_id,
                    sym,
                    m.get("opt_type"),
                    m.get("strike"),
                    m.get("expiry"),
                    m.get("entry_price"),
                    m.get("quantity"),
                    stock_cost,
                    m.get("weighted_delta", 0.0),
                    m.get("theta", 0.0),
                    m.get("gamma", 0.0),
                    m.get("category", "SPECULATIVE"),
                )
            )
        rows.extend(holding_rows)
        return rows
    finally:
        conn.close()


def get_all_trade_positions() -> Any:
    """取得全站所有期權持倉 (TRADE only，不含 HOLDING)。

    刻意不呼叫 archive_expired_portfolio_records()：呼叫端 (目前僅
    cogs/trading/portfolio_monitor.py) 在同一輪 15 分鐘排程內，已先透過
    audit_real_portfolio_risk() -> get_all_portfolio() 觸發過一次歸檔，
    此函式僅供同一輪次內二次取用 TRADE 資料，避免重複全表歸檔掃描。若未來
    有新呼叫端要在沒有先呼叫 get_all_portfolio() 的情境下使用本函式，需自行
    確保過期合約已被歸檔，否則可能把已下市/到期的合約一併抓進報價查詢。
    """
    conn = get_read_connection()
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    try:
        cursor.execute(
            "SELECT id, user_id, symbol, metadata FROM assets WHERE context_type = 'TRADE'"
        )
        rows = []
        for row in cursor.fetchall():
            d = dict(row)
            meta = json.loads(d["metadata"]) if d["metadata"] else {}
            d["opt_type"] = meta.get("opt_type")
            d["strike"] = meta.get("strike")
            d["expiry"] = meta.get("expiry")
            d["entry_price"] = meta.get("entry_price")
            d["quantity"] = meta.get("quantity", 0)
            d["category"] = meta.get("category", "SPECULATIVE")
            d["dynamic_strategy_state"] = meta.get("dynamic_strategy_state")
            # 部位層級每日 Theta 美元值 (單口 Theta × 口數 × 100)；未刷新過為 None
            d["theta"] = meta.get("theta")
            rows.append(d)
        return rows
    finally:
        conn.close()


def get_trade_positions_strict() -> list[dict[str, Any]]:
    """全站 TRADE 部位的原始 metadata（唯讀）；缺鍵一律為 None，不補預設值。

    讀取失敗直接拋出（不得當成「沒有部位」）。metadata 無法解析的列仍回傳，
    欄位全為 None，由呼叫端依缺值處理。
    """
    conn = get_read_connection()
    try:
        records = conn.execute(
            "SELECT id, user_id, symbol, metadata FROM assets "
            "WHERE context_type = 'TRADE' ORDER BY id"
        ).fetchall()
    finally:
        conn.close()

    rows: list[dict[str, Any]] = []
    for record_id, user_id, symbol, meta_json in records:
        try:
            meta = json.loads(meta_json) if meta_json else {}
        except ValueError:
            meta = {}
        if not isinstance(meta, dict):
            meta = {}
        row: dict[str, Any] = {"id": record_id, "user_id": user_id, "symbol": symbol}
        for key in (
            "opt_type",
            "strike",
            "expiry",
            "entry_price",
            "quantity",
            "category",
        ):
            row[key] = meta.get(key)
        rows.append(row)
    return rows


def get_user_portfolio_stats(user_id: Any):  # type: ignore
    """
    [Database Layer] 結算使用者當前投資組合的總體風險數據 (暫行簡化版)。
    """
    rows = get_user_portfolio(user_id)

    if not rows:
        return {"total_weighted_delta": 0.0, "total_gamma": 0.0, "active_count": 0}

    # 目前僅回傳基礎結構，實際 Greeks 計算建議在 market_analysis 層次處理
    # 這裡預設回傳 0.0 以避免 trading.py 在整合時崩潰
    return {"total_weighted_delta": 0.0, "total_gamma": 0.0, "active_count": len(rows)}


def delete_portfolio_record(user_id: Any, trade_id: Any):  # type: ignore
    """確保使用者只能刪除自己的紀錄"""
    conn = get_read_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT symbol, metadata FROM assets WHERE id = ? AND user_id = ? AND context_type = 'TRADE'",
            (trade_id, user_id),
        )
        row = cursor.fetchone()
    finally:
        conn.close()

    if not row:
        return None

    sym, meta_json = row
    m = json.loads(meta_json) if meta_json else {}
    execute_write("DELETE FROM assets WHERE id = ?", (trade_id,))
    return (sym, m.get("strike"), m.get("opt_type"))


def update_portfolio_greeks(
    trade_id: int, weighted_delta: float, theta: float, gamma: float
) -> Any:
    """更新持倉紀錄的希臘字母數據"""
    conn = get_read_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT metadata FROM assets WHERE id = ?", (trade_id,))
        row = cursor.fetchone()
    finally:
        conn.close()

    if row:
        meta = json.loads(row[0]) if row[0] else {}
        meta["weighted_delta"] = weighted_delta
        meta["theta"] = theta
        meta["gamma"] = gamma
        execute_write(
            "UPDATE assets SET metadata = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (json.dumps(meta), trade_id),
        )
    return True


def is_symbol_in_portfolio(user_id: int, symbol: str) -> bool:
    """檢查標的是否存在於使用者的活躍持倉 (TRADE) 或現貨 (HOLDING) 中"""
    conn = get_read_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            SELECT 1 FROM assets
            WHERE user_id = ? AND symbol = ? AND context_type IN ('TRADE', 'HOLDING')
            LIMIT 1
        """,
            (user_id, symbol.upper()),
        )
        res = cursor.fetchone()
        return res is not None
    finally:
        conn.close()


def get_all_portfolio_symbol_pairs() -> set[tuple[int, str]]:
    """一次取回全站所有 (user_id, SYMBOL) 持倉組合（TRADE + HOLDING）。

    `is_symbol_in_portfolio()` 每次呼叫都要開一條連線做一次查詢；心跳的
    Pass 1 是 O(使用者 × 標的) 的巢狀迴圈，等於每輪開數百條連線問同一張表。
    呼叫端改為一次取回集合後在記憶體比對。
    """
    conn = get_read_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT user_id, symbol FROM assets WHERE context_type IN ('TRADE', 'HOLDING')"
        )
        return {(int(uid), str(sym).upper()) for uid, sym in cursor.fetchall()}
    finally:
        conn.close()


# ==========================================
# 對沖歷史紀錄 (Hedge History)
# ==========================================
def add_hedge_history(
    user_id: Any,
    date: Any,
    alpha_pnl: Any,
    hedge_pnl: Any,
    effectiveness: Any,
    tau_applied: Any,
) -> None:
    """紀錄每日對沖績效與使用的 Tau 係數"""
    execute_write(
        """
        INSERT INTO hedge_history (user_id, date, alpha_pnl, hedge_pnl, effectiveness, tau_applied)
        VALUES (?, ?, ?, ?, ?, ?)
    """,
        (user_id, date, alpha_pnl, hedge_pnl, effectiveness, tau_applied),
    )


def get_hedge_history(user_id: Any, limit: Any = 7):  # type: ignore
    """獲取過去 N 天的對沖績效紀錄"""
    conn = get_read_connection()
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            SELECT date, alpha_pnl, hedge_pnl, effectiveness, tau_applied
            FROM hedge_history
            WHERE user_id = ?
            ORDER BY date DESC
            LIMIT ?
        """,
            (user_id, limit),
        )
        rows = cursor.fetchall()
        # 返回時按日期升序 (從舊到新)，利於後續移動平均計算
        return [dict(row) for row in rows][::-1]
    finally:
        conn.close()
