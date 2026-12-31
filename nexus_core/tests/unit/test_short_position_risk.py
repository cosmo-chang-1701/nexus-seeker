"""組合層風控的方向感知化測試（做空缺口補強）。

背景：做空進場系統 (SHORT_SIDE / Regime V) 上線前，整個 risk_engine /
portfolio / hedging 管線都建立在「所有部位皆為多頭」的假設上。空頭**選擇權**
(Covered Call / CSP) 早已存在且多數路徑處理正確，但空頭**現貨**是全新輸入，
會觸發一整組從未被負 quantity 走過的分支。

本檔案逐條鎖定那些缺口的修復，避免日後回歸。
"""

import pytest

from market_analysis.margin import (
    _REG_T_SHORT_STOCK_INITIAL_MARGIN_RATE,
    calculate_option_margin,
)
from market_analysis.risk_engine import (
    classify_trade_intent,
    is_short_exposure_strategy,
    position_delta_sign,
    simulate_exposure_impact,
)


# ---------------------------------------------------------------- 保證金
class TestShortStockMargin:
    def test_short_stock_consumes_reg_t_initial_margin(self) -> None:
        """空頭現貨必須回報 Reg-T 初始保證金 (市值 × 50%)。

        修復前 opt_type="stock" 會落到函式尾端的 `return 0.0`，使純空頭帳戶的
        portfolio_heat 顯示 0%——而 heat 的 30%/50% 警戒線正是系統阻止繼續
        開倉的主要防線。
        """
        margin = calculate_option_margin("stock", 0.0, 100.0, 0.0, -200, 0.0)
        assert margin == pytest.approx(
            100.0 * 200 * _REG_T_SHORT_STOCK_INITIAL_MARGIN_RATE
        )
        assert margin == pytest.approx(10_000.0)

    def test_long_stock_consumes_no_margin(self) -> None:
        assert calculate_option_margin("stock", 0.0, 100.0, 0.0, 200, 0.0) == 0.0

    def test_stock_margin_uses_share_multiplier_not_contract(self) -> None:
        """現貨以「股」計價，乘數是 1 不是 100。"""
        margin = calculate_option_margin("stock", 0.0, 50.0, 0.0, -100, 0.0)
        assert margin == pytest.approx(2_500.0)  # 50 × 100 × 0.5

    def test_existing_option_margin_paths_unchanged(self) -> None:
        """既有的空頭選擇權保證金行為必須在位元層級不變。"""
        # Covered Call → 0
        assert calculate_option_margin("call", 110.0, 100.0, 2.0, -1, 95.0) == 0.0
        # CSP → strike × 100 × |qty|
        assert calculate_option_margin(
            "put", 90.0, 100.0, 2.0, -2, 0.0
        ) == pytest.approx(18_000.0)
        # Naked Call → 既有公式
        naked = calculate_option_margin("call", 110.0, 100.0, 2.0, -1, 0.0)
        assert naked == pytest.approx(max((0.20 * 100) - 10, 0.10 * 100 + 2) * 100)


# ---------------------------------------------------------------- 方向判定
class TestShortExposureStrategyDetection:
    @pytest.mark.parametrize(
        "strategy",
        [
            "STO_CALL",
            "SHORT_SIDE",
            "SHORT_STOCK",
            "Bear Call Spread",
            "BEAR_PUT_SPREAD",
            "Long Put (輕度 OTM)",
            "BTO_PUT",
        ],
    )
    def test_short_strategies_detected(self, strategy: str) -> None:
        assert is_short_exposure_strategy(strategy) is True

    @pytest.mark.parametrize(
        "strategy",
        [
            "BTO_CALL",
            "Long Call (ATM/輕度 OTM)",
            "Bull Call Spread",
            "Buy Shares",
            # 賣出 Put 是**看多**的賣方收權利金：合約 Delta 為負、乘 -1 後部位
            # Delta 為正。早期版本以字串含 STO／SHORT 判為空頭。
            "STO_PUT",
            "Short Put (賣出價外 Put)",
            "CSP",
            "LONG_STOCK",  # STO 字元不得命中 STOCK
        ],
    )
    def test_long_strategies_not_detected(self, strategy: str) -> None:
        assert is_short_exposure_strategy(strategy) is False

    def test_short_side_entry_projects_negative_delta(self) -> None:
        """做空策略必須被投影為**減少**組合 Delta。

        修復前方向判定只看 "STO"，`SHORT_SIDE` 這類標籤會被誤判為 +1，
        使 NRO 倉位模型把一筆空單當成「增加多頭曝險」來編列預算。
        """
        projected, _pct = simulate_exposure_impact(
            current_total_delta=1000.0,
            new_trade_data={"strategy": "SHORT_SIDE", "weighted_delta": 100.0},
            user_capital=100_000.0,
            spy_price=500.0,
            suggested_contracts=2,
        )
        assert projected == pytest.approx(800.0)  # 1000 − 100×2

    def test_bought_put_projects_negative_delta(self) -> None:
        """買進 Put 的合約 Delta 本身已為負 (bs_delta, flag="p")，乘數必須是 +1。

        `a801d5e` 曾以 `-1 if is_short_exposure_strategy(...)` 投影：
        `-50 × -1 = +50`，NRO 把一筆買進的 Put 當成增加多頭 Delta 編列預算。
        """
        projected, _pct = simulate_exposure_impact(
            current_total_delta=1000.0,
            new_trade_data={"strategy": "BTO_PUT", "weighted_delta": -50.0},
            user_capital=100_000.0,
            spy_price=500.0,
            suggested_contracts=2,
        )
        assert projected == pytest.approx(900.0)  # 1000 + (−50 × 2)

    def test_sold_put_projects_positive_delta(self) -> None:
        """賣出 Put：合約 Delta 為負，乘 -1 後為正——看多，正確。"""
        projected, _pct = simulate_exposure_impact(
            current_total_delta=1000.0,
            new_trade_data={"strategy": "STO_PUT", "weighted_delta": -20.0},
            user_capital=100_000.0,
            spy_price=500.0,
            suggested_contracts=2,
        )
        assert projected == pytest.approx(1040.0)

    @pytest.mark.parametrize(
        ("strategy", "sign"),
        [
            ("BTO_PUT", 1),
            ("Long Put (輕度 OTM)", 1),
            ("BTO_CALL", 1),
            ("Buy Shares", 1),
            ("LONG_STOCK", 1),
            ("STO_PUT", -1),
            ("STO_CALL", -1),
            ("SHORT_SIDE", -1),
            ("Bear Call Spread (IVR 過高)", -1),
            ("Short Put (賣出價外 Put)", -1),
        ],
    )
    def test_position_delta_sign(self, strategy: str, sign: int) -> None:
        assert position_delta_sign(strategy) == sign

    def test_long_side_entry_unchanged(self) -> None:
        projected, _pct = simulate_exposure_impact(
            current_total_delta=1000.0,
            new_trade_data={"strategy": "BTO_CALL", "weighted_delta": 100.0},
            user_capital=100_000.0,
            spy_price=500.0,
            suggested_contracts=2,
        )
        assert projected == pytest.approx(1200.0)


# ---------------------------------------------------------------- 資本規模
class TestCapitalIsGrossNotNet:
    def test_short_position_does_not_shrink_capital(self) -> None:
        """空頭部位不得從總資本中扣除自身名目價值。

        capital 是曝險百分比、portfolio_heat、凱利預算與財務跑道的**共同分母**。
        修復前用帶號 quantity，一個夠大的空頭會把分母壓向 max(..., 1.0) 的
        地板，讓所有百分比同時爆表。
        """
        import json
        from unittest.mock import MagicMock

        from database.user_settings import calculate_auto_capital

        rows = [
            ("HOLDING", json.dumps({"quantity": -100.0, "avg_cost": 50.0})),
            ("HOLDING", json.dumps({"quantity": 200.0, "avg_cost": 50.0})),
        ]
        conn = MagicMock()
        conn.cursor.return_value.fetchall.return_value = rows
        conn.cursor.return_value.fetchone.return_value = None

        capital = calculate_auto_capital(0, conn=conn)
        # 兩筆皆計入量值：100×50 + 200×50 = 15,000（而非淨額 5,000）
        assert capital == pytest.approx(15_000.0)


# ---------------------------------------------------------------- 對沖語意
class TestHedgingDoesNotMistakeAlphaShortForHedge:
    def test_regime_target_delta_never_negative(self) -> None:
        """對沖引擎的目標 Delta 不得為負——它的職責是消除非預期的方向性
        曝險，不是代替使用者建立做空觀點。"""
        import inspect

        from market_analysis import hedging

        src = inspect.getsource(hedging.get_market_regime_target)
        assert "target_delta = 0.0" in src
        assert "user_capital * -" not in src


# ---------------------------------------------------------------- 交易意圖分類
class TestTradeIntentClassification:
    @pytest.mark.parametrize(
        ("strategy", "intent"),
        [
            # 掃描器四種訊號
            ("STO_PUT", "PREMIUM_SELL"),
            ("STO_CALL", "PREMIUM_SELL"),
            ("BTO_PUT", "DIRECTIONAL_SHORT"),
            ("BTO_CALL", "DIRECTIONAL_LONG"),
            # 明確的看多賣方必須最先比對 (Short Put 含 "SHORT" 字元)
            ("Short Put (賣出價外 Put)", "PREMIUM_SELL"),
            ("Covered Call", "PREMIUM_SELL"),
            ("CSP", "PREMIUM_SELL"),
            ("Bull Put Spread", "PREMIUM_SELL"),
            # 做空進場系統的條件六結構
            ("Long Put (輕度 OTM)", "DIRECTIONAL_SHORT"),
            ("Bear Call Spread (IVR 過高，改當賣方收取恐慌溢價)", "DIRECTIONAL_SHORT"),
            ("SHORT_SIDE", "DIRECTIONAL_SHORT"),
            ("OPEN_SHORT", "DIRECTIONAL_SHORT"),
            ("REGIME_V_BREAKDOWN_CHASE", "DIRECTIONAL_SHORT"),
            # 其餘
            ("Short Call", "PREMIUM_SELL"),
            ("Buy Shares", "DIRECTIONAL_LONG"),
            ("LONG_STOCK", "DIRECTIONAL_LONG"),
            ("Bull Call Spread", "DIRECTIONAL_LONG"),
        ],
    )
    def test_intent_table(self, strategy: str, intent: str) -> None:
        assert classify_trade_intent(strategy) == intent


class TestSingleLegDirectiveDirection:
    """進場鐵律條件六的單腿／觀望字串，方向判定須與改寫前一致。"""

    @pytest.mark.parametrize(
        "directive",
        [
            "Long Put (輕度 OTM)",
            "期權觀望 (IVR 資料不足，不買 Long Put；嚴禁裸賣 Call)",
            "期權觀望 (IVR 過高，不買 Long Put；嚴禁裸賣 Call)",
        ],
    )
    def test_short_side_directives_stay_short(self, directive: str) -> None:
        assert classify_trade_intent(directive) == "DIRECTIONAL_SHORT"
        assert is_short_exposure_strategy(directive) is True
        # Put 合約 Delta 本身為負，投影乘數為 +1
        assert position_delta_sign(directive) == 1

    @pytest.mark.parametrize(
        "directive,intent,sign",
        [
            ("輕度 ITM/ATM Call 買進", "DIRECTIONAL_LONG", 1),
            ("期權觀望 (IVR 資料不足，不買單腿 Call)", "DIRECTIONAL_LONG", 1),
            ("期權觀望 (IVR 過高，不買單腿 Call)", "DIRECTIONAL_LONG", 1),
        ],
    )
    def test_left_side_directives_stay_long(
        self, directive: str, intent: str, sign: int
    ) -> None:
        assert classify_trade_intent(directive) == intent
        assert is_short_exposure_strategy(directive) is False
        assert position_delta_sign(directive) == sign
