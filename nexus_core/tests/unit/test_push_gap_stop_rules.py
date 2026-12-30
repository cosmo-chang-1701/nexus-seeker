"""盤前跳空洗盤與隔夜停損稽核規則。"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import pytest

from market_analysis.push_engine.gap_stop import (
    FirstBodyKind,
    GapWashoutKind,
    StopAuditKind,
    StopAuditResult,
    audit_overnight_stop,
    build_gap_data_missing_notice,
    build_gap_withdraw_notice,
    build_manual_exit_notice,
    build_overnight_audit_alert,
    build_pending_rehang_notice,
    confirm_first_15m_body,
    detect_gap_washout,
    rehang_price_floor,
)

NOW = datetime(2026, 12, 30, 15, 0, 0, tzinfo=timezone.utc)
BAD_PRICES: list[Optional[float]] = [None, 0.0, -1.0, math.nan, math.inf]


def _order(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "symbol": "NVDA",
        "side": "SELL",
        "order_type": "STOP",
        "validity": "GTC_90",
        "quantity": 100.0,
        "stop_price": 90.0,
        "created_at": "2026-12-01 00:00:00",
    }
    row.update(overrides)
    return row


def _audit(
    orders: Optional[list[dict[str, Any]]],
    shares: Optional[float] = 100.0,
    contracts: Optional[int] = 0,
    price_floor: Optional[float] = None,
) -> StopAuditResult:
    return audit_overnight_stop(
        "NVDA", shares, contracts, orders, NOW, price_floor=price_floor
    )


def test_gap_below_trigger_allows_withdraw() -> None:
    assert detect_gap_washout(89.99, 90.0) is GapWashoutKind.WITHDRAW_ALLOWED


@pytest.mark.parametrize("price", [90.0, 95.0])
def test_gap_at_or_above_trigger_not_triggered(price: float) -> None:
    assert detect_gap_washout(price, 90.0) is GapWashoutKind.NOT_TRIGGERED


@pytest.mark.parametrize("bad", BAD_PRICES)
def test_gap_missing_data(bad: Optional[float]) -> None:
    assert detect_gap_washout(bad, 90.0) is GapWashoutKind.DATA_MISSING
    assert detect_gap_washout(89.0, bad) is GapWashoutKind.DATA_MISSING


def test_body_close_below_defense_exits() -> None:
    assert confirm_first_15m_body(89.99, 90.0) is FirstBodyKind.EXIT_MANUAL


@pytest.mark.parametrize("close", [90.0, 91.0])
def test_body_close_holding_defense_pends_rehang(close: float) -> None:
    assert confirm_first_15m_body(close, 90.0) is FirstBodyKind.HOLD_PENDING_REHANG


@pytest.mark.parametrize("bad", BAD_PRICES)
def test_body_missing_data(bad: Optional[float]) -> None:
    assert confirm_first_15m_body(bad, 90.0) is FirstBodyKind.DATA_MISSING
    assert confirm_first_15m_body(89.0, bad) is FirstBodyKind.DATA_MISSING


def test_single_matching_stop_is_protected() -> None:
    assert _audit([_order()]) == StopAuditResult(StopAuditKind.PROTECTED, 100.0)


def test_quantity_tolerance() -> None:
    assert _audit([_order(quantity=100.0 + 1e-9)]).kind is StopAuditKind.PROTECTED
    assert _audit([_order(quantity=100.01)]).kind is StopAuditKind.WRONG_QUANTITY


def test_rehang_after_share_reduction() -> None:
    old = _audit([_order(quantity=100.0)], shares=60.0)
    assert old == StopAuditResult(StopAuditKind.WRONG_QUANTITY, 60.0)
    new = _audit([_order(quantity=60.0)], shares=60.0)
    assert new == StopAuditResult(StopAuditKind.PROTECTED, 60.0)


def test_covered_call_lots_are_excluded() -> None:
    partial = _audit([_order(quantity=50.0)], shares=250.0, contracts=2)
    assert partial == StopAuditResult(StopAuditKind.PROTECTED, 50.0)
    covered = _audit([], shares=200.0, contracts=2)
    assert covered == StopAuditResult(StopAuditKind.NOT_REQUIRED, 0.0)


def test_no_shares_not_required() -> None:
    assert _audit(None, shares=0.0, contracts=None).kind is StopAuditKind.NOT_REQUIRED


@pytest.mark.parametrize(
    ("shares", "contracts", "orders"),
    [
        (None, 0, [_order()]),
        (math.nan, 0, [_order()]),
        (100.0, None, [_order()]),
        (100.0, -1, [_order()]),
        (100.0, 0, None),
        (100.0, 0, [_order(symbol=None)]),
        (100.0, 0, [_order(quantity=None)]),
    ],
)
def test_unreadable_inputs_are_unknown(
    shares: Optional[float],
    contracts: Optional[int],
    orders: Optional[list[dict[str, Any]]],
) -> None:
    result = _audit(orders, shares=shares, contracts=contracts)
    assert result.kind is StopAuditKind.UNKNOWN


@pytest.mark.parametrize("bad", BAD_PRICES)
def test_invalid_stop_price_never_protected(bad: Optional[float]) -> None:
    assert _audit([_order(stop_price=bad)]).kind is StopAuditKind.UNKNOWN


def test_price_floor() -> None:
    low = _audit([_order(stop_price=89.0)], price_floor=90.0)
    assert low.kind is StopAuditKind.BELOW_FLOOR
    equal = _audit([_order(stop_price=90.0)], price_floor=90.0)
    assert equal.kind is StopAuditKind.PROTECTED
    bad = _audit([_order()], price_floor=math.nan)
    assert bad.kind is StopAuditKind.UNKNOWN


def test_missing_and_multiple() -> None:
    assert _audit([]).kind is StopAuditKind.MISSING
    limit_only = _audit([_order(order_type="LIMIT")])
    assert limit_only.kind is StopAuditKind.MISSING
    buy_only = _audit([_order(side="BUY")])
    assert buy_only.kind is StopAuditKind.MISSING
    two = _audit([_order(quantity=50.0), _order(quantity=50.0)])
    assert two.kind is StopAuditKind.MULTIPLE_ORDERS


@pytest.mark.parametrize(
    "overrides",
    [
        {"validity": "DAY"},
        {"order_type": "STOP_LIMIT"},
        {"order_type": "TRAILING_STOP_USD"},
        {"created_at": None},
    ],
)
def test_wrong_type(overrides: dict[str, Any]) -> None:
    assert _audit([_order(**overrides)]).kind is StopAuditKind.WRONG_TYPE


@pytest.mark.parametrize(
    "overrides",
    [
        {"order_type": "STOP_LIMIT"},
        {"order_type": "TRAILING_STOP_USD"},
        {"order_type": "TRAILING_STOP_PCT"},
        {"validity": "DAY"},
        {"validity": "DAY", "created_at": None},
        {"created_at": None},
    ],
)
def test_extra_active_stop_is_multiple(overrides: dict[str, Any]) -> None:
    result = _audit([_order(), _order(**overrides)])
    assert result.kind is StopAuditKind.MULTIPLE_ORDERS


@pytest.mark.parametrize(
    "overrides",
    [
        {"created_at": "2026-01-01 00:00:00"},
        {"validity": "DAY", "created_at": "2026-01-01 00:00:00"},
        {"order_type": "STOP_LIMIT", "created_at": "2026-01-01 00:00:00"},
        {"order_type": "LIMIT"},
        {"side": "BUY"},
        {"symbol": "AAPL", "order_type": "STOP_LIMIT"},
    ],
)
def test_extra_dead_or_irrelevant_order_is_ignored(
    overrides: dict[str, Any],
) -> None:
    result = _audit([_order(), _order(**overrides)])
    assert result.kind is StopAuditKind.PROTECTED


def test_order_age_boundary() -> None:
    fmt = "%Y-%m-%d %H:%M:%S"
    exact = (NOW - timedelta(days=90)).strftime(fmt)
    older = (NOW - timedelta(days=90, seconds=1)).strftime(fmt)
    assert _audit([_order(created_at=exact)]).kind is StopAuditKind.PROTECTED
    assert _audit([_order(created_at=older)]).kind is StopAuditKind.WRONG_TYPE


def test_mixed_symbols_are_filtered() -> None:
    orders = [
        _order(symbol="AAPL", quantity=10.0),
        _order(symbol="nvda"),
        _order(symbol="TSLA"),
    ]
    assert _audit(orders).kind is StopAuditKind.PROTECTED
    assert _audit([_order(symbol="AAPL")]).kind is StopAuditKind.MISSING


def test_rehang_price_floor_takes_highest_valid() -> None:
    assert rehang_price_floor(90.0, 95.0) == 95.0
    assert rehang_price_floor(95.0, 90.0) == 95.0
    assert rehang_price_floor(90.0, math.nan) == 90.0
    assert rehang_price_floor(None, 0.0) is None


def test_withdraw_notice_wording() -> None:
    text = "\n".join(build_gap_withdraw_notice("NVDA", 88.0, 90.0))
    for required in (
        "在線",
        "暫撤",
        "15 分鐘實體 K",
        "00:30",
        "最新總股數",
        "STOP MARKET (GTC_90)",
        "冬令 22:20／夏令 21:20",
        "冬令 22:45／夏令 21:45",
        "/remove_order",
        "停損已觸發",
        "新建倉、加碼與 BOXX",
    ):
        assert required in text


def test_manual_exit_notice_wording() -> None:
    lines = build_manual_exit_notice("NVDA", 89.0, 90.0, True)
    text = "\n".join(lines)
    assert "限價單" in text
    assert "先平倉 Covered Call" in text
    assert "Covered Call" not in "\n".join(
        build_manual_exit_notice("NVDA", 89.0, 90.0, False)
    )
    assert "Covered Call" in "\n".join(
        build_manual_exit_notice("NVDA", 89.0, 90.0, None)
    )


def test_pending_rehang_and_data_missing_wording() -> None:
    text = "\n".join(build_pending_rehang_notice("NVDA", 91.0, 90.0, 60.0, 90.0))
    for required in (
        "00:30",
        "應保護股數 60 股",
        "不得低於 90.00",
        "單一張 STOP MARKET",
    ):
        assert required in text
    missing = "\n".join(build_gap_data_missing_notice("NVDA"))
    assert "保留原停損單" in missing
    assert "若已暫撤" in missing
    assert "首根 15 分鐘實體 K" in missing
    assert "00:30" in missing
    assert "STOP MARKET (GTC_90)" in missing
    assert "人工核對" in missing


def test_audit_alert_wording() -> None:
    alert = build_overnight_audit_alert(
        "NVDA", StopAuditResult(StopAuditKind.MISSING, 100.0), 90.0
    )
    text = "\n".join(alert)
    for required in (
        "應保護股數 100 股",
        "不得低於 90.00",
        "單一張",
        "STOP MARKET (GTC_90)",
    ):
        assert required in text
    unknown = "\n".join(
        build_overnight_audit_alert(
            "NVDA", StopAuditResult(StopAuditKind.UNKNOWN, None), None
        )
    )
    assert "狀態未知" in unknown
    assert "系統無法確認" in unknown


@pytest.mark.parametrize("kind", [StopAuditKind.PROTECTED, StopAuditKind.NOT_REQUIRED])
def test_audit_alert_silent_when_fine(kind: StopAuditKind) -> None:
    assert build_overnight_audit_alert("NVDA", StopAuditResult(kind, 0.0), None) == ()


def test_covered_call_shares_are_labelled() -> None:
    result = _audit([], shares=250.0, contracts=2)
    assert result == StopAuditResult(StopAuditKind.MISSING, 50.0)
    text = "\n".join(build_overnight_audit_alert("NVDA", result, 90.0))
    assert "應保護股數 50 股（最新總股數扣除 Covered Call 備兌股數）" in text
    assert "最新總股數 50 股" not in text


def test_cc_deduct_note_and_unfilled_wording() -> None:
    note = "若有賣出中的 Covered Call，須扣除備兌股數"
    withdraw = "\n".join(build_gap_withdraw_notice("NVDA", 88.0, 90.0))
    assert note in withdraw
    assert "若未出場（含限價單未成交）" in withdraw
    assert "若續抱" not in withdraw
    unknown = StopAuditResult(StopAuditKind.UNKNOWN, None)
    assert note in "\n".join(build_overnight_audit_alert("NVDA", unknown, None))
    exit_text = "\n".join(build_manual_exit_notice("NVDA", 89.0, 90.0, False))
    for required in ("未全數成交", "00:30", "STOP MARKET (GTC_90)", "嚴禁無保護單過夜"):
        assert required in exit_text


def test_fractional_shares_are_floored() -> None:
    result = _audit([_order(quantity=10.0)], shares=10.5)
    assert result == StopAuditResult(StopAuditKind.PROTECTED, 10.0, 0.5)
    tiny = _audit([], shares=0.5)
    assert tiny == StopAuditResult(StopAuditKind.NOT_REQUIRED, 0.0, 0.5)
    missing = _audit([], shares=10.5)
    alert = "\n".join(build_overnight_audit_alert("NVDA", missing, None))
    assert "應保護股數 10 股" in alert
    assert "零股 0.5 股" in alert
    pending = "\n".join(build_pending_rehang_notice("NVDA", 91.0, 90.0, 10.25, 90.0))
    assert "零股 0.25 股" in pending


@pytest.mark.parametrize(
    ("floor", "shown"), [(90.0, "90.00"), (90.001, "90.01"), (90.114, "90.12")]
)
def test_price_floor_rounds_up_and_warns(floor: float, shown: str) -> None:
    text = "\n".join(build_pending_rehang_notice("NVDA", 91.0, 90.0, 60.0, floor))
    assert f"不得低於 {shown}" in text
    assert "若現價已低於此價，掛單會立即觸發或遭拒，請改以限價單手動出場" in text


@pytest.mark.parametrize("side", ["", None, "???"])
def test_unknown_side_stop_counts_as_possibly_live(side: Optional[str]) -> None:
    extra = _audit([_order(), _order(side=side)])
    assert extra.kind is StopAuditKind.MULTIPLE_ORDERS
    assert _audit([_order(side=side)]).kind is StopAuditKind.WRONG_TYPE
    assert _audit([_order(), _order(side="BUY")]).kind is StopAuditKind.PROTECTED
