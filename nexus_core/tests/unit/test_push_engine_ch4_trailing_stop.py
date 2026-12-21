"""情境 (d) 通道 4 保本後移動止盈與盤後更新卡單元測試。"""

from __future__ import annotations

import dataclasses
import math
from datetime import datetime, timezone
from typing import Optional

import pytest

from cogs.embed_builders.push_engine_embeds import build_push_schedule_embed
from market_analysis.push_engine.card_payload import (
    CardRefused,
    ScheduleCardPayload,
    build_ch4_trailing_stop_card,
)
from market_analysis.push_engine.common import CH4_ACTION_TIME_STOP, ExitDecision
from market_analysis.push_engine.exits_positions import (
    CH4_ACTION_TRAILING_STOP,
    Ch4TrailingStopResult,
    compute_sma_10,
    evaluate_ch4_time_stop,
    evaluate_ch4_trailing_stop,
    is_ch4_profit_protected,
)
from market_analysis.regime_profile import (
    REGIME_PROFILE_AGGRESSIVE,
    REGIME_PROFILE_CONSERVATIVE,
)

POST_CLOSE_WINTER = datetime(2026, 12, 1, 21, 15, tzinfo=timezone.utc)  # 16:15 ET


def test_scenario_d_t4_aggressive_sideways_non_breakeven_triggers_time_stop() -> None:
    """擴張組 T+4 橫盤且未鎖保本（停損仍低於 +0.2%）→ 觸發 P0 時間停損清倉。"""
    decision = evaluate_ch4_time_stop(
        "NVDA",
        holding_trading_days=4,
        broke_resistance=False,
        breakeven_locked=False,
        profile=REGIME_PROFILE_AGGRESSIVE,
        entry_price=100.0,
        current_price=100.8,
        current_stop_price=95.0,
    )
    assert decision.should_act is True
    assert decision.priority == "P0"
    assert decision.action == CH4_ACTION_TIME_STOP
    assert decision.schedule_next_day is True
    assert "T+4" in decision.reasons[0]


@pytest.mark.parametrize("ch4_path", [None, "A", "B", "C"])
def test_scenario_d_t4_breakeven_locked_cancels_time_stop_and_trails_10ma(
    ch4_path: Optional[str],
) -> None:
    """擴張組 T+4 已鎖保本（含路徑 C PEAD）→ 取消時間停損並上移至 10MA 移動止盈。"""
    # 停損已設於 100.20（>= 100.0 * 1.002），即使未傳 breakeven_locked=True 亦應認定受保護
    time_stop = evaluate_ch4_time_stop(
        "AVGO",
        holding_trading_days=4,
        broke_resistance=False,
        breakeven_locked=False,
        profile=REGIME_PROFILE_AGGRESSIVE,
        entry_price=100.0,
        current_price=109.0,
        current_stop_price=100.20,
        ch4_path=ch4_path,
    )
    assert time_stop.should_act is False
    assert time_stop.schedule_next_day is False
    assert "取消 T+4 時間停損" in time_stop.reasons[0]
    assert "Session VWAP" in time_stop.reasons[0]
    assert "10MA" in time_stop.reasons[0]
    if ch4_path == "C":
        assert "路徑 C PEAD" in time_stop.reasons[0]

    closes = [101.0, 102.0, 103.0, 104.0, 105.0, 106.0, 107.0, 108.0, 109.0, 110.0]
    sma_10 = compute_sma_10(closes)
    assert sma_10 == 105.50

    trailing = evaluate_ch4_trailing_stop(
        "AVGO",
        entry_price=100.0,
        current_price=109.0,
        current_stop_price=100.20,
        breakeven_locked=False,
        sma_10=sma_10,
        session_vwap=108.25,
        near_support=104.00,
        ch4_path=ch4_path,
        profile=REGIME_PROFILE_AGGRESSIVE,
    )
    assert trailing.raised is True
    assert trailing.suggested_stop_price == 105.50
    assert trailing.sma_10 == 105.50
    assert trailing.session_vwap == 108.25
    assert trailing.near_support == 104.00
    assert trailing.decision.should_act is True
    assert trailing.decision.priority == "P2"
    assert trailing.decision.action == CH4_ACTION_TRAILING_STOP
    assert trailing.decision.red_line == "STOP MARKET 105.50"
    assert any("取消 T+4 時間停損" in r for r in trailing.decision.reasons)
    if ch4_path == "C":
        assert any("路徑 C PEAD" in r for r in trailing.decision.reasons)

    card = build_ch4_trailing_stop_card(
        trailing,
        POST_CLOSE_WINTER,
        current_stop_price=100.20,
        profile=REGIME_PROFILE_AGGRESSIVE,
    )
    assert isinstance(card, ScheduleCardPayload)
    assert card.title == "📈 [盤後掃描] 移動止盈線更新｜通道 4 AVGO"
    text = "\n".join(card.lines)
    assert "STOP MARKET 105.50" in text
    assert "$100.20 → $105.50" in text
    assert "10MA：$105.50" in text
    assert "Session VWAP：$108.25" in text
    assert "取消 T+4 時間停損" in text
    assert card.footer.endswith("UTC+8")

    embed = build_push_schedule_embed(card)
    assert embed.title == card.title
    assert embed.description is not None and "STOP MARKET 105.50" in embed.description


def test_ch4_trailing_stop_never_lowers_existing_stop_or_adopts_above_spot() -> None:
    """現有停損高於 10MA／近端支撐時不可下調；若 current_stop_price 為 None 仍能啟用並給出目標價。"""
    # 現有停損 107.00 高於 10MA 105.50 -> 不動作且維持 107.00
    no_lower = evaluate_ch4_trailing_stop(
        "MU",
        entry_price=100.0,
        current_price=109.0,
        current_stop_price=107.00,
        breakeven_locked=True,
        sma_10=105.50,
        session_vwap=108.00,
        profile=REGIME_PROFILE_CONSERVATIVE,
    )
    assert no_lower.raised is False
    assert no_lower.suggested_stop_price == 107.00
    assert no_lower.decision.should_act is False
    with pytest.raises(CardRefused):
        build_ch4_trailing_stop_card(
            no_lower, POST_CLOSE_WINTER, current_stop_price=107.00
        )

    # current_stop_price=None 但 breakeven_locked=True -> 上移至 10MA 105.50
    no_prev_stop = evaluate_ch4_trailing_stop(
        "MU",
        entry_price=100.0,
        current_price=109.0,
        current_stop_price=None,
        breakeven_locked=True,
        sma_10=105.50,
        session_vwap=108.00,
        profile=REGIME_PROFILE_CONSERVATIVE,
    )
    assert no_prev_stop.raised is True
    assert no_prev_stop.suggested_stop_price == 105.50
    card = build_ch4_trailing_stop_card(
        no_prev_stop, POST_CLOSE_WINTER, profile=REGIME_PROFILE_CONSERVATIVE
    )
    body = "\n".join(card.lines)
    assert "未設定 → $105.50" in body
    assert "取消 T+3 時間停損" in body


def test_ch4_trailing_stop_and_card_fail_closed_on_invalid_or_nan_inputs() -> None:
    """NaN／inf／負值／缺值與 naive datetime 一律 fail-closed。"""
    assert compute_sma_10([100.0] * 9 + [math.nan]) is None
    assert not is_ch4_profit_protected(
        False, entry_price=100.0, current_stop_price=math.nan
    )

    bad_eval = evaluate_ch4_trailing_stop(
        "MU",
        entry_price=math.nan,
        current_price=109.0,
        current_stop_price=100.20,
        breakeven_locked=True,
        sma_10=105.50,
    )
    assert bad_eval.raised is False
    assert bad_eval.suggested_stop_price is None
    assert bad_eval.decision.should_act is False

    bad_stop_eval = evaluate_ch4_trailing_stop(
        "MU",
        entry_price=100.0,
        current_price=109.0,
        current_stop_price=-1.0,
        breakeven_locked=True,
        sma_10=105.50,
    )
    assert bad_stop_eval.raised is False
    assert bad_stop_eval.suggested_stop_price is None

    valid_res = evaluate_ch4_trailing_stop(
        "MU",
        entry_price=100.0,
        current_price=109.0,
        current_stop_price=100.20,
        breakeven_locked=True,
        sma_10=105.50,
        session_vwap=108.00,
    )
    assert valid_res.raised is True

    # naive datetime 拋出一般 ValueError（非 CardRefused），符合卡片共通規範
    with pytest.raises(ValueError) as exc_info:
        build_ch4_trailing_stop_card(valid_res, datetime(2026, 12, 1, 16, 15))
    assert not isinstance(exc_info.value, CardRefused)

    # 非法數值欄位拋出 CardRefused
    for bad_val in (math.nan, math.inf, 0.0, -5.0):
        with pytest.raises(CardRefused):
            build_ch4_trailing_stop_card(
                dataclasses.replace(valid_res, suggested_stop_price=bad_val),
                POST_CLOSE_WINTER,
            )
        with pytest.raises(CardRefused):
            build_ch4_trailing_stop_card(
                dataclasses.replace(valid_res, sma_10=bad_val),
                POST_CLOSE_WINTER,
            )
        with pytest.raises(CardRefused):
            build_ch4_trailing_stop_card(
                dataclasses.replace(valid_res, session_vwap=bad_val),
                POST_CLOSE_WINTER,
            )
        with pytest.raises(CardRefused):
            build_ch4_trailing_stop_card(
                valid_res,
                POST_CLOSE_WINTER,
                current_stop_price=bad_val,
            )

    # 空標的代號拋出 CardRefused
    blank_decision = ExitDecision(
        symbol=" ",
        action=CH4_ACTION_TRAILING_STOP,
        priority="P2",
        should_act=True,
        reasons=("test",),
    )
    with pytest.raises(CardRefused):
        build_ch4_trailing_stop_card(
            Ch4TrailingStopResult(
                decision=blank_decision,
                suggested_stop_price=105.50,
                raised=True,
                sma_10=105.50,
                session_vwap=108.00,
                near_support=None,
            ),
            POST_CLOSE_WINTER,
        )
