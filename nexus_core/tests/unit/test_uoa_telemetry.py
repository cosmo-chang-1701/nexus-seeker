import pytest

from market_analysis.uoa_telemetry import (
    UOATradeInput,
    classify_uoa_trade,
    generate_uoa_ascii_table,
)


def test_classify_uoa_trade_bto_mu() -> None:
    """測試案例 1：激進買入 (MU $1050 Call)"""
    trade = UOATradeInput(
        strike_price=1050.0,
        option_type="CALL",
        trade_price=12.50,
        bid_price=12.00,
        ask_price=12.45,
        volume=22348,
        open_interest=4331,
        expiry="2026-06-05",
        symbol="MU",
    )
    # reference_date 為 2026-06-05，DTE = 0 <= 3
    result = classify_uoa_trade(trade, reference_date="2026-06-05")

    assert result.action == "🟢 買入開倉 (BTO - Ask)"
    assert result.ratio_str == "5.16x"
    # Dynamic intent now includes ticker, strike, volume, OI, DTE
    assert "🔥" in result.intent
    assert "[MU]" in result.intent
    assert "$1050.00" in result.intent
    assert "22,348" in result.intent
    assert "Gamma" in result.intent


def test_classify_uoa_trade_sto_nvda() -> None:
    """測試案例 2：波動率賣出/壓制 (NVDA $220 Call)"""
    trade = UOATradeInput(
        strike_price=220.0,
        option_type="CALL",
        trade_price=1.15,
        bid_price=1.15,
        ask_price=1.30,
        volume=15000,
        open_interest=2419,
        expiry="2026-06-12",
        symbol="NVDA",
    )
    # reference_date 為 2026-06-05，DTE = 7 > 3
    result = classify_uoa_trade(trade, reference_date="2026-06-05")

    assert result.action == "🔴 賣出開倉 (STO - Bid)"
    assert result.ratio_str == "6.20x"
    # Dynamic intent now includes ticker, strike, volume, OI
    assert "🛡️" in result.intent
    assert "[NVDA]" in result.intent
    assert "$220.00" in result.intent
    assert "15,000" in result.intent
    assert "天花板" in result.intent


def test_spacex_intent_and_ascii_table() -> None:
    """測試 2026-06-12 $790 Call BTO (SpaceX 週大吸籌) 及 ASCII 表格生成與對齊"""
    trade1 = UOATradeInput(
        strike_price=1050.0,
        option_type="CALL",
        trade_price=12.50,
        bid_price=12.00,
        ask_price=12.45,
        volume=22348,
        open_interest=4331,
        expiry="2026-06-05",
        symbol="MU",
    )
    trade2 = UOATradeInput(
        strike_price=790.0,
        option_type="CALL",
        trade_price=12.50,
        bid_price=12.00,
        ask_price=12.45,
        volume=13741,
        open_interest=693,
        expiry="2026-06-12",
        symbol="SPACEX",
    )
    trade3 = UOATradeInput(
        strike_price=1100.0,
        option_type="CALL",
        trade_price=1.15,
        bid_price=1.15,
        ask_price=1.30,
        volume=15000,
        open_interest=2419,
        expiry="2026-06-12",
        symbol="NVDA",
    )

    r1 = classify_uoa_trade(trade1, reference_date="2026-06-05")
    r2 = classify_uoa_trade(trade2, reference_date="2026-06-05")
    r3 = classify_uoa_trade(trade3, reference_date="2026-06-05")

    assert r2.action == "🟢 買入開倉 (BTO - Ask)"
    assert r2.ratio_str == "19.83x"  # 13741/693 = 19.828，四捨五入
    # Dynamic intent: no more hardcoded SpaceX string, now uses data binding
    assert "🚀" in r2.intent
    assert "[SPACEX]" in r2.intent
    assert "$790.00" in r2.intent
    assert "13,741" in r2.intent

    assert r3.action == "🔴 賣出開倉 (STO - Bid)"
    assert "🛡️" in r3.intent
    assert "[NVDA]" in r3.intent
    assert "$1100.00" in r3.intent

    table = generate_uoa_ascii_table([r1, r2, r3])
    print("\n" + table)

    # 驗證輸出的表格列結構
    lines = table.split("\n")
    assert len(lines) == 5  # header, sep, 3 data rows
    # Verify structural presence of key data in each row
    assert "2026-06-05" in lines[2] and "$1050.0" in lines[2] and "🟢" in lines[2]
    assert "2026-06-12" in lines[3] and "$790.0" in lines[3] and "🟢" in lines[3]
    assert "2026-06-12" in lines[4] and "$1100.0" in lines[4] and "🔴" in lines[4]


def test_classify_uoa_trade_moneyness() -> None:
    """測試 UOA ITM/OTM 精確意圖分類"""
    from market_analysis.uoa_telemetry import check_uoa_moneyness

    # 1. CALL & Strike > Current Price => OTM
    assert check_uoa_moneyness(True, 350.0, 136.85) == "OTM_Speculation"
    trade1 = UOATradeInput(
        strike_price=350.0,
        option_type="CALL",
        trade_price=0.55,
        bid_price=0.45,
        ask_price=0.55,
        volume=1000,
        open_interest=100,
        expiry="2026-06-12",
        symbol="PLTR",
    )
    res1 = classify_uoa_trade(trade1, reference_date="2026-06-05", current_price=136.85)
    assert "OTM_Speculation" in res1.intent

    # 2. CALL & Strike < Current Price => ITM
    assert check_uoa_moneyness(True, 100.0, 136.85) == "ITM_Whale_Accumulation"
    trade2 = UOATradeInput(
        strike_price=100.0,
        option_type="CALL",
        trade_price=38.5,
        bid_price=37.5,
        ask_price=38.5,
        volume=1000,
        open_interest=100,
        expiry="2026-06-12",
        symbol="PLTR",
    )
    res2 = classify_uoa_trade(trade2, reference_date="2026-06-05", current_price=136.85)
    assert "ITM_Whale_Accumulation" in res2.intent

    # 3. PUT & Strike < Current Price => OTM
    assert check_uoa_moneyness(False, 100.0, 136.85) == "OTM_Speculation"
    trade3 = UOATradeInput(
        strike_price=100.0,
        option_type="PUT",
        trade_price=0.85,
        bid_price=0.75,
        ask_price=0.85,
        volume=1000,
        open_interest=100,
        expiry="2026-06-12",
        symbol="PLTR",
    )
    res3 = classify_uoa_trade(trade3, reference_date="2026-06-05", current_price=136.85)
    assert "OTM_Speculation" in res3.intent

    # 4. PUT & Strike > Current Price => ITM
    assert check_uoa_moneyness(False, 200.0, 136.85) == "ITM_Whale_Accumulation"
    trade4 = UOATradeInput(
        strike_price=200.0,
        option_type="PUT",
        trade_price=64.5,
        bid_price=63.5,
        ask_price=64.5,
        volume=1000,
        open_interest=100,
        expiry="2026-06-12",
        symbol="PLTR",
    )
    res4 = classify_uoa_trade(trade4, reference_date="2026-06-05", current_price=136.85)
    assert "ITM_Whale_Accumulation" in res4.intent


def test_classify_uoa_trade_delta_dte_fields_populated() -> None:
    """驗證 delta/dte 欄位正確寫入 UOATradeResult（Item 3：UOA 意圖映射重構）"""
    trade = UOATradeInput(
        strike_price=100.0,
        option_type="PUT",
        trade_price=0.85,
        bid_price=0.75,
        ask_price=0.85,
        volume=1000,
        open_interest=100,
        expiry="2026-06-12",
        symbol="PLTR",
    )
    result = classify_uoa_trade(
        trade, reference_date="2026-06-05", current_price=136.85, delta=-0.30
    )
    assert result.delta == -0.30
    assert result.dte == 7

    # delta 未提供時預設為 0.0，不影響既有行為
    result_no_delta = classify_uoa_trade(
        trade, reference_date="2026-06-05", current_price=136.85
    )
    assert result_no_delta.delta == 0.0


def test_generate_uoa_ascii_table_includes_notional_premium_column() -> None:
    """驗證 UOA 表格新增的「權利金」欄位：>=$1M 顯示 M，< $1M 顯示 k。"""
    trade_million = UOATradeInput(
        strike_price=50.0,
        option_type="CALL",
        trade_price=100.0,
        bid_price=99.0,
        ask_price=100.0,
        volume=100,
        open_interest=50,
        expiry="2026-06-12",
        symbol="TEST",
    )
    trade_small = UOATradeInput(
        strike_price=10.0,
        option_type="PUT",
        trade_price=1.0,
        bid_price=0.9,
        ask_price=1.0,
        volume=100,
        open_interest=50,
        expiry="2026-06-12",
        symbol="TEST",
    )
    r1 = classify_uoa_trade(trade_million, reference_date="2026-06-05")
    r2 = classify_uoa_trade(trade_small, reference_date="2026-06-05")

    table = generate_uoa_ascii_table([r1, r2])
    lines = table.split("\n")

    assert "權利金" in lines[0]
    # notional = $100.0 * 100 * 100 = $1,000,000 -> $1.00M
    assert "$1.00M" in lines[2]
    # notional = $1.0 * 100 * 100 = $10,000 -> $10.0k
    assert "$10.0k" in lines[3]


def test_classify_uoa_trade_whale_hedge_deep_itm_put() -> None:
    """驗證買入深價內 Put (Delta < -0.65) 強制標註為 Whale_Hedge (巨鯨避險)"""
    trade = UOATradeInput(
        strike_price=200.0,
        option_type="PUT",
        trade_price=64.5,
        bid_price=63.5,
        ask_price=64.5,
        volume=1000,
        open_interest=100,
        expiry="2026-06-12",
        symbol="PLTR",
    )
    result = classify_uoa_trade(
        trade, reference_date="2026-06-05", current_price=136.85, delta=-0.72
    )
    assert result.action == "🟢 買入開倉 (BTO - Ask)"
    assert "Whale_Hedge" in result.intent

    # Delta 未達 -0.65 門檻不應被標記
    result_shallow = classify_uoa_trade(
        trade, reference_date="2026-06-05", current_price=136.85, delta=-0.40
    )
    assert "Whale_Hedge" not in result_shallow.intent

    # 買入 CALL 即使 Delta 深，也不應被標記為 Whale_Hedge (僅適用 PUT 買入避險)
    call_trade = UOATradeInput(
        strike_price=100.0,
        option_type="CALL",
        trade_price=38.5,
        bid_price=37.5,
        ask_price=38.5,
        volume=1000,
        open_interest=100,
        expiry="2026-06-12",
        symbol="PLTR",
    )
    result_call = classify_uoa_trade(
        call_trade, reference_date="2026-06-05", current_price=136.85, delta=0.90
    )
    assert "Whale_Hedge" not in result_call.intent


@pytest.mark.parametrize(
    ("volume", "open_interest", "expected"),
    [
        # /x 實測回報的四組 (Volume, OI)：舊實作截斷為 4.83x / 0.44x / 6.16x / 13.04x
        (256_096, 52_943, "4.84x"),
        (34_959, 78_065, "0.45x"),
        (82_676, 13_408, "6.17x"),
        (10_505, 805, "13.05x"),
    ],
)
def test_ratio_str_rounds_instead_of_truncating(
    volume: int, open_interest: int, expected: str
) -> None:
    """Vol/OI 比例字串須四捨五入至兩位小數，不得截斷。"""
    trade = UOATradeInput(
        strike_price=232.5,
        option_type="CALL",
        trade_price=5.00,
        bid_price=4.90,
        ask_price=5.00,
        volume=volume,
        open_interest=open_interest,
        expiry="2026-10-02",
        symbol="NVDA",
    )
    result = classify_uoa_trade(trade, reference_date="2026-10-02")
    assert result.ratio_str == expected


@pytest.mark.parametrize(
    "price,bid,ask,expected",
    [
        (9.5, 9.75, 10.15, "末筆偏離報價"),
        (3.76, 3.65, 3.70, "末筆偏離報價"),
        (1.91, 1.90, 1.91, "價差過窄"),
        (12.50, 12.00, 12.45, ""),
        (5.0, 0.0, 5.1, ""),
    ],
)
def test_assess_direction_confidence(
    price: float, bid: float, ask: float, expected: str
) -> None:
    from market_analysis.uoa_telemetry import assess_direction_confidence

    assert assess_direction_confidence(price, bid, ask) == expected


def test_classify_uoa_trade_stale_print_is_direction_unknown() -> None:
    trade = UOATradeInput(
        strike_price=160.0,
        option_type="CALL",
        trade_price=9.5,
        bid_price=9.75,
        ask_price=10.15,
        volume=12659,
        open_interest=32964,
        expiry="2026-10-16",
        symbol="SPCX",
    )
    result = classify_uoa_trade(
        trade, reference_date="2026-10-07", current_price=168.19
    )
    assert result.action.startswith("⚖️ MIDPOINT")
    assert result.direction_note == "末筆偏離報價"
    assert "方向未定（末筆偏離報價，無法判別買賣方）" in result.intent


def test_classify_uoa_trade_ratio_below_one_marks_open_close_unknown() -> None:
    trade = UOATradeInput(
        strike_price=150.0,
        option_type="PUT",
        trade_price=1.0,
        bid_price=1.0,
        ask_price=1.5,
        volume=500,
        open_interest=2000,
        expiry="2026-10-30",
        symbol="SPCX",
    )
    result = classify_uoa_trade(trade, reference_date="2026-10-07", current_price=168.0)
    assert "STO" in result.action
    assert "開／平倉未定" in result.intent
    assert "DTE=23" in result.intent


@pytest.mark.parametrize(
    ("expiry", "expected_dte_tag"),
    [
        ("2026-10-07", "0DTE"),
        ("2026-10-08", "DTE=1"),
        ("2026-10-09", "DTE=2"),
    ],
)
@pytest.mark.parametrize("volume", [3000, 1500])
def test_classify_uoa_trade_sto_call_weekly_pin_noise(
    expiry: str, expected_dte_tag: str, volume: int
) -> None:
    """DTE 0–2 的價外 Call STO 須標記為 WEEKLY_PIN_NOISE，且 ratio < 2.0 亦須顯示 DTE。"""
    trade = UOATradeInput(
        strike_price=131.0,
        option_type="CALL",
        trade_price=0.80,
        bid_price=0.80,
        ask_price=1.00,
        volume=volume,
        open_interest=1000,
        expiry=expiry,
        symbol="SPCX",
    )
    result = classify_uoa_trade(trade, reference_date="2026-10-07", current_price=125.0)
    assert result.action == "🔴 賣出開倉 (STO - Bid)"
    assert expected_dte_tag in result.intent
    assert "WEEKLY_PIN_NOISE" in result.intent
    assert "即期釘住雜訊，非中線物理硬封頂，收盤到期歸零後自動解除" in result.intent
    assert "物理封頂鎖死上方天花板" not in result.intent
    assert "機構高位 STO 築頂收租" not in result.intent


def test_classify_uoa_trade_sto_call_dte3_low_ratio_keeps_ceiling_and_dte() -> None:
    """DTE >= 3 且 ratio < 2.0 的價外 Call STO 維持天花板語意並顯示 DTE。"""
    trade = UOATradeInput(
        strike_price=220.0,
        option_type="CALL",
        trade_price=1.15,
        bid_price=1.15,
        ask_price=1.30,
        volume=1500,
        open_interest=1000,
        expiry="2026-10-10",
        symbol="NVDA",
    )
    result = classify_uoa_trade(trade, reference_date="2026-10-07", current_price=200.0)
    assert result.action == "🔴 賣出開倉 (STO - Bid)"
    assert "DTE=3" in result.intent
    assert "物理封頂鎖死上方天花板" in result.intent
    assert "WEEKLY_PIN_NOISE" not in result.intent
