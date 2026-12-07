version = 103
description = (
    "新增 STO 物理封頂兩階段驗證狀態表 (push_engine_sto_caps) "
    "與通道 4 持倉中繼資料表 (push_engine_ch4_meta)"
)

sql = """
CREATE TABLE IF NOT EXISTS push_engine_sto_caps (
    mode TEXT NOT NULL,
    symbol TEXT NOT NULL,
    expiry TEXT NOT NULL,
    strike REAL NOT NULL,
    opt_type TEXT NOT NULL DEFAULT 'CALL',
    detected_trade_date TEXT NOT NULL,
    dte_at_detection INTEGER NOT NULL CHECK (dte_at_detection >= 0),
    dte_bucket TEXT NOT NULL CHECK (
        dte_bucket IN ('WEEKLY_PIN_NOISE', 'INTRAWEEK_PRESSURE', 'MIDTERM_TWO_STAGE')
    ),
    status TEXT NOT NULL CHECK (
        status IN (
            'WEEKLY_PIN_NOISE',
            'INTRAWEEK_PRESSURE',
            'PROVISIONAL_CAP_WARNING',
            'PENDING_NEXT_DAY_OI',
            'CONFIRMED_HARD_CAP',
            'CLEARED'
        )
    ),
    sto_volume INTEGER NOT NULL,
    prev_day_oi INTEGER NOT NULL,
    post_market_is_sto INTEGER CHECK (post_market_is_sto IN (0, 1)),
    next_day_oi INTEGER,
    oi_delta INTEGER,
    confirmed_trade_date TEXT,
    unlocked_at TEXT,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (mode, symbol, expiry, strike, opt_type)
);
CREATE INDEX IF NOT EXISTS idx_push_engine_sto_caps_mode_status
    ON push_engine_sto_caps (mode, status);
CREATE INDEX IF NOT EXISTS idx_push_engine_sto_caps_mode_symbol_status
    ON push_engine_sto_caps (mode, symbol, status);

CREATE TABLE IF NOT EXISTS push_engine_ch4_meta (
    user_id INTEGER NOT NULL,
    mode TEXT NOT NULL,
    symbol TEXT NOT NULL,
    stop_price REAL,
    breakeven_locked INTEGER NOT NULL DEFAULT 0 CHECK (breakeven_locked IN (0, 1)),
    high_price_bridge REAL,
    catalyst_summary TEXT,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, mode, symbol)
);
"""
