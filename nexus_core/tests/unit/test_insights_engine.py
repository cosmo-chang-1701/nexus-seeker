import pytest
from market_analysis.insights_engine import InsightsEngine, RiskInsightsContext


class RadarRenderer:
    @staticmethod
    def format_row(context: RiskInsightsContext) -> str:
        dmp_label, status_label, suggestion = InsightsEngine.generate_cro_insight(
            context
        )
        # Mocking the radar row output formatting
        return f"{context.symbol} {context.current_price} {context.iv_rank} {context.put_wall} {dmp_label} {status_label}"


@pytest.mark.asyncio
async def test_narrative_trap_override() -> None:
    context = RiskInsightsContext(
        symbol="SPY",
        current_price=254.30,
        put_wall=250.00,
        net_gex_status="NEGATIVE_GAMMA_ZONE",
        term_structure=1.0,
        uoa_institutional_short_call=False,
        iv_rank=0.5,
        max_pain_deviation_pct=0.0912,
        can_trade_spreads=True,
        cash_reserve_protection=True,
        expected_move_lower=240.0,
        has_positive_gamma_support=False,
        cb_triggered=False,
    )
    dmp_label, status_label, suggestion = InsightsEngine.generate_cro_insight(context)
    assert "磁吸回升" not in (status_label or "")
    assert "底牆保衛" in (status_label or "") or "嚴防破位" in (status_label or "")


def test_d_mp_logic_blocking_on_put_wall_breach() -> None:
    # 測試當現價跌破 PutWall 時，D-MP 是否成功阻斷，且防守狀態正確觸發
    context = RiskInsightsContext(
        symbol="RKLB",
        current_price=83.41,
        put_wall=85.00,  # 實質破位
        net_gex_status="UNKNOWN",
        term_structure=1.02,
        uoa_institutional_short_call=True,
        can_trade_spreads=False,
        cash_reserve_protection=True,
        iv_rank=0.588,
        max_pain_deviation_pct=0.1749,
    )

    # 呼叫 UI/雷達渲染格式化邏輯
    radar_row = RadarRenderer.format_row(context)

    # 斷言：原本的超跌磁吸標籤與火箭圖示必須被徹底抹殺阻斷
    assert "超跌磁吸" not in radar_row
    assert "🚀" not in radar_row

    # 斷言：強制替換為底牆破位標籤與鐵律一狀態
    assert "[底牆破位]" in radar_row
    assert "🛑 觸發鐵律一：左側禁區 0%" in radar_row


def test_compute_realtime_insights_with_all_none_values() -> None:
    """測試 compute_realtime_insights 在所有數值欄位為 None 時不拋出異常。"""
    from market_analysis.insight_generator import compute_realtime_insights

    none_data = {
        "symbol": "NONE_SYM",
        "spot": None,
        "max_pain": None,
        "put_wall": None,
        "gex_status": None,
        "uoa_calls_vol": None,
        "uoa_puts_vol": None,
        "skew_percentile": None,
        "iv_rank": None,
    }
    result = compute_realtime_insights(none_data)
    assert isinstance(result, str)
    assert "NONE_SYM" in result


def test_compute_realtime_insights_preserves_zero_values_without_truthiness_fallback() -> (
    None
):
    """測試 0.0 合法值不會被 or 50.0 預設值錯誤覆蓋。"""
    from market_analysis.insight_generator import compute_realtime_insights

    zero_data = {
        "symbol": "ZERO_SYM",
        "spot": 100.0,
        "max_pain": 80.0,  # dist_pct = +25%
        "put_wall": 0.0,
        "gex_status": "POSITIVE",
        "uoa_calls_vol": 0.0,
        "uoa_puts_vol": 0.0,
        "skew_percentile": 0.0,  # 合法 0 分位（<= 30.0，看漲亢奮）
        "iv_rank": 0.0,  # 合法 0 分位（< 15.0，絕對低位）
    }
    result = compute_realtime_insights(zero_data)
    # 若 skew_percentile 被 0.0 or 50.0 篡改為 50.0，將不會觸發 🚀 情緒面呈現 Call 偏斜亢奮
    assert "🚀" in result or "Call 偏斜亢奮" in result
    # 若 iv_rank 被 0.0 or 50.0 篡改為 50.0，將不會觸發 IVR 處於絕對低位
    assert "IVR 處於絕對低位" in result


def test_clean_float_rejects_booleans_and_non_finite_values() -> None:
    """測試 _clean_float 嚴格過濾 boolean 及 non-finite (NaN, Inf, -Inf) 數值。"""
    from market_analysis.insight_generator import _clean_float

    assert _clean_float(None, 50.0) == 50.0
    assert _clean_float(False, 50.0) == 50.0
    assert _clean_float(True, 50.0) == 50.0
    assert _clean_float(float("nan"), 50.0) == 50.0
    assert _clean_float(float("inf"), 50.0) == 50.0
    assert _clean_float(float("-inf"), 50.0) == 50.0
    assert _clean_float("nan", 50.0) == 50.0
    assert _clean_float("inf", 50.0) == 50.0
    assert _clean_float("invalid", 50.0) == 50.0
    assert _clean_float(0.0, 50.0) == 0.0
    assert _clean_float(0, 50.0) == 0.0
    assert _clean_float(75.5, 50.0) == 75.5


def test_compute_realtime_insights_with_non_dict_data() -> None:
    """測試 compute_realtime_insights 遇到非 dict 輸入時安全回傳空字串。"""
    from market_analysis.insight_generator import compute_realtime_insights

    assert compute_realtime_insights(None) == ""  # type: ignore[arg-type]
    assert compute_realtime_insights([]) == ""  # type: ignore[arg-type]
    assert compute_realtime_insights("string") == ""  # type: ignore[arg-type]


def test_cro_insight_blocks_bullish_breakout_in_negative_gamma_zone() -> None:
    """F-14 回歸：NEGATIVE_GAMMA_ZONE 優先檢查底牆保衛，且絕不回傳多頭推進 / 蓄力突破。"""
    # 即使現價 >= EM 中點且 sqz_mom > 0，逼近 PutWall (<=2%) 仍須觸發底牆保衛
    near_pw_ctx = RiskInsightsContext(
        symbol="NET",
        current_price=367.73,
        put_wall=365.0,
        net_gex_status="NEGATIVE_GAMMA_ZONE",
        term_structure=1.0,
        uoa_institutional_short_call=False,
        iv_rank=0.4,
        max_pain_deviation_pct=-0.03,
        can_trade_spreads=True,
        cash_reserve_protection=True,
        expected_move_lower=355.0,
        expected_move_upper=375.0,
        sqz_mom=43.53,
    )
    dmp, status, sugg = InsightsEngine.generate_cro_insight(near_pw_ctx)
    assert status == "🛑 底牆保衛 / 嚴防破位踩踏"
    assert dmp == "[底牆保衛 / 嚴防破位踩踏]"
    assert sugg == "STOP_ALL_BUY"

    # 即使遠離 PutWall (>2%)，在 NEGATIVE_GAMMA_ZONE 也絕不可亮「🟢 多頭推進 / 蓄力突破」
    far_pw_ctx = RiskInsightsContext(
        symbol="AVGO",
        current_price=388.69,
        put_wall=360.0,
        net_gex_status="NEGATIVE_GAMMA_ZONE",
        term_structure=1.0,
        uoa_institutional_short_call=False,
        iv_rank=0.5,
        max_pain_deviation_pct=0.029,
        can_trade_spreads=True,
        cash_reserve_protection=True,
        expected_move_lower=377.29,
        expected_move_upper=400.09,
        sqz_mom=9.2,
    )
    _, far_status, _ = InsightsEngine.generate_cro_insight(far_pw_ctx)
    assert far_status != "🟢 多頭推進 / 蓄力突破"

    # 對照組：POSITIVE_GAMMA 仍允許亮出多頭推進
    pos_ctx = RiskInsightsContext(
        symbol="AVGO",
        current_price=388.69,
        put_wall=360.0,
        net_gex_status="POSITIVE_GAMMA",
        term_structure=1.0,
        uoa_institutional_short_call=False,
        iv_rank=0.5,
        max_pain_deviation_pct=0.029,
        can_trade_spreads=True,
        cash_reserve_protection=True,
        expected_move_lower=377.29,
        expected_move_upper=400.09,
        sqz_mom=9.2,
    )
    _, pos_status, _ = InsightsEngine.generate_cro_insight(pos_ctx)
    assert pos_status == "🟢 多頭推進 / 蓄力突破"


def test_realtime_insights_suppresses_magnet_on_flip_plunge_mtf_swamp_and_neg_pw() -> (
    None
):
    """F-14 回歸：低於 Flip、單日暴跌、W/3D 或 15m 轉弱、負泥淖與負 PutWall 危機均抑制向上磁吸。"""
    from market_analysis.insight_generator import compute_realtime_insights

    # 1. NET：spot ($367.73) < gamma_flip ($370)，即使 gex_status 標示 POSITIVE 仍視為負 Gamma
    net_below_flip = compute_realtime_insights(
        {
            "symbol": "NET",
            "spot": 367.73,
            "max_pain": 420.0,
            "put_wall": 330.0,
            "gex_status": "POSITIVE",
            "gamma_flip": 370.0,
            "iv_rank": 10.0,
            "skew_percentile": 90.0,
            "net_gex": 500_000.0,
            "sqz_momentum": 43.53,
            "call_wall": 410.0,
            "previous_call_wall": 390.0,
        }
    )
    assert "磁吸效應不成立" in net_below_flip
    assert "存在顯著的向上磁吸效應" not in net_below_flip
    assert "Long Call" not in net_below_flip
    assert "現貨續抱追蹤" not in net_below_flip

    # 2. NET：15m DarkBlue + 上方負 GEX 泥淖（經由 gex_profile_data / radar_cache 傳入）
    net_swamp_decel = compute_realtime_insights(
        {
            "symbol": "NET",
            "spot": 371.0,
            "max_pain": 430.0,
            "put_wall": 340.0,
            "gex_status": "POSITIVE",
            "skew_percentile": 90.0,
            "net_gex": 500_000.0,
            "sqz_momentum": 43.53,
            "call_wall": 410.0,
            "previous_call_wall": 390.0,
            "gex_profile_data": {
                "gamma_flip": 365.0,
                "overhead_neg_gex_swamp": (375.0, -84_300_000.0),
            },
            "radar_cache": {
                "psq_matrix": {
                    "15m": {"momentum_value": 1.2, "momentum_color": "DarkBlue"}
                }
            },
        }
    )
    assert "磁吸效應不成立" in net_swamp_decel
    assert "短線未止跌，勿盲目抄底" in net_swamp_decel
    assert "存在顯著的向上磁吸效應" not in net_swamp_decel
    assert "賣出 CSP" not in net_swamp_decel
    assert "現貨續抱追蹤" not in net_swamp_decel

    # 3. INTC：現價 $55.60 逼近 $55 負 GEX PutWall -> 即使 gex_status=POSITIVE 也觸發底牆危機
    intc_neg_pw = compute_realtime_insights(
        {
            "symbol": "INTC",
            "spot": 55.60,
            "max_pain": 65.0,
            "put_wall": 55.0,
            "gex_status": "POSITIVE",
            "put_wall_gex": -12_000_000.0,
        }
    )
    assert "嚴禁任何左側接刀行為" in intc_neg_pw
    assert "向上磁吸" not in intc_neg_pw

    # 4. SNDK：單日暴跌 -10.73% 且 W/3D 皆負（由 radar_cache 傳入）
    sndk_plunge = compute_realtime_insights(
        {
            "symbol": "SNDK",
            "spot": 80.0,
            "max_pain": 100.0,
            "put_wall": 65.0,
            "gex_status": "POSITIVE",
            "iv_rank": 10.0,
            "radar_cache": {
                "dp": -10.73,
                "psq_matrix": {
                    "W": {"momentum_value": -3.2},
                    "3D": {"momentum_value": -1.8},
                },
            },
        }
    )
    assert "磁吸效應不成立" in sndk_plunge
    assert "短線未止跌，勿盲目抄底" in sndk_plunge
    assert "Long Call" not in sndk_plunge
    assert "Debit Spread" not in sndk_plunge

    # 5. SKHY：15m 動能轉負抑制低位磁吸與逢低吸納
    skhy_15m_neg = compute_realtime_insights(
        {
            "symbol": "SKHY",
            "spot": 92.0,
            "max_pain": 110.0,
            "put_wall": 80.0,
            "gex_status": "POSITIVE",
            "psq_matrix": {"15m": {"momentum_value": -0.6}},
        }
    )
    assert "磁吸效應不成立" in skhy_15m_neg
    assert "短線未止跌，勿盲目抄底" in skhy_15m_neg
    assert "存在顯著的向上磁吸效應" not in skhy_15m_neg


def test_realtime_insights_round2_edge_guards() -> None:
    """Round 2 回歸：暴跌不與高 Skew 豁免續抱矛盾、swamp strike=None 為 False、低於 Flip 逼近 PutWall 觸發底牆危機。"""
    from market_analysis.insight_generator import (
        _parse_overhead_neg_swamp,
        compute_realtime_insights,
    )

    assert _parse_overhead_neg_swamp({"strike": None}) is False
    assert _parse_overhead_neg_swamp({"strike": 0.0}) is False
    assert _parse_overhead_neg_swamp({"strike": 375.0}) is True

    # 單日暴跌 <= -5% 即使符合長 Gamma + SQZ + CallWall 上移且高 Skew，亦不得輸出續抱追蹤
    plunge_exempt = compute_realtime_insights(
        {
            "symbol": "SNDK",
            "spot": 100.0,
            "max_pain": 120.0,
            "put_wall": 80.0,
            "gex_status": "POSITIVE",
            "gamma_flip": 90.0,
            "skew_percentile": 90.0,
            "net_gex": 500_000.0,
            "sqz_momentum": 15.0,
            "call_wall": 120.0,
            "previous_call_wall": 110.0,
            "dp": -5.5,
        }
    )
    assert "磁吸效應不成立" in plunge_exempt
    assert "短線未止跌，勿盲目抄底" in plunge_exempt
    assert "現貨續抱追蹤" not in plunge_exempt
    assert "高 Skew 豁免" not in plunge_exempt

    # 低於 Gamma Flip 且距 PutWall <= 2%，即使 gex_status=POSITIVE 且無 put_wall_gex，亦觸發底牆危機
    below_flip_near_pw = compute_realtime_insights(
        {
            "symbol": "NET",
            "spot": 367.0,
            "max_pain": 410.0,
            "put_wall": 365.0,
            "gex_status": "POSITIVE",
            "gamma_flip": 370.0,
        }
    )
    assert "嚴禁任何左側接刀行為" in below_flip_near_pw
    assert "向上磁吸" not in below_flip_near_pw
