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
    anomaly_kind,
    audit_overnight_stop,
    build_gap_data_missing_notice,
    build_gap_withdraw_notice,
    build_manual_exit_notice,
    build_overnight_audit_alert,
    build_pending_rehang_notice,
    confirm_first_15m_body,
    detect_gap_washout,
    merge_overnight_audit_alerts,
    rehang_price_floor,
    stop_anomaly_line,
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


def _core(result: StopAuditResult) -> tuple[StopAuditKind, Optional[float], float]:
    return result.kind, result.required_shares, result.unprotected_fraction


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
    assert _core(_audit([_order()])) == (StopAuditKind.PROTECTED, 100.0, 0.0)


def test_quantity_tolerance() -> None:
    assert _audit([_order(quantity=100.0 + 1e-9)]).kind is StopAuditKind.PROTECTED
    assert _audit([_order(quantity=100.01)]).kind is StopAuditKind.OVER_QUANTITY
    assert _audit([_order(quantity=99.99)]).kind is StopAuditKind.UNDER_QUANTITY


def test_rehang_after_share_reduction() -> None:
    old = _audit([_order(quantity=100.0)], shares=60.0)
    assert _core(old) == (StopAuditKind.OVER_QUANTITY, 60.0, 0.0)
    assert (old.held_shares, old.ordered_shares) == (60.0, 100.0)
    new = _audit([_order(quantity=60.0)], shares=60.0)
    assert _core(new) == (StopAuditKind.PROTECTED, 60.0, 0.0)


def test_covered_call_lots_are_excluded() -> None:
    partial = _audit([_order(quantity=50.0)], shares=250.0, contracts=2)
    assert _core(partial) == (StopAuditKind.PROTECTED, 50.0, 0.0)
    covered = _audit([], shares=200.0, contracts=2)
    assert _core(covered) == (StopAuditKind.NOT_REQUIRED, 0.0, 0.0)


def test_no_shares_not_required() -> None:
    assert _audit([], shares=0.0, contracts=None).kind is StopAuditKind.NOT_REQUIRED
    # 委託讀不到時不得斷定沒有殘留單
    assert _audit(None, shares=0.0, contracts=None).kind is StopAuditKind.UNKNOWN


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
    assert _core(result) == (StopAuditKind.MISSING, 50.0, 0.0)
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
    assert _core(result) == (StopAuditKind.PROTECTED, 10.0, 0.5)
    tiny = _audit([], shares=0.5)
    assert _core(tiny) == (StopAuditKind.NOT_REQUIRED, 0.0, 0.5)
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


@pytest.mark.parametrize(
    ("shares", "contracts", "quantities", "kind"),
    [
        (60.0, 0, [60.0], StopAuditKind.PROTECTED),
        (60.0, 0, [100.0], StopAuditKind.OVER_QUANTITY),
        (60.0, 0, [40.0], StopAuditKind.UNDER_QUANTITY),
        (60.0, 0, [], StopAuditKind.MISSING),
        (60.0, 0, [30.0, 30.0], StopAuditKind.MULTIPLE_ORDERS),
        (0.0, 0, [100.0], StopAuditKind.ORPHAN),
        (0.0, 0, [50.0, 50.0], StopAuditKind.MULTIPLE_ORDERS),
        (200.0, 1, [100.0], StopAuditKind.PROTECTED),
        (200.0, 1, [200.0], StopAuditKind.OVER_QUANTITY),
        (200.0, 2, [100.0], StopAuditKind.OVER_QUANTITY),
        (-100.0, 0, [100.0], StopAuditKind.NOT_REQUIRED),
    ],
)
def test_quantity_anomaly_classification(
    shares: float, contracts: int, quantities: list[float], kind: StopAuditKind
) -> None:
    orders = [_order(quantity=q) for q in quantities]
    assert _audit(orders, shares=shares, contracts=contracts).kind is kind


@pytest.mark.parametrize(
    "overrides",
    [{"order_type": "LIMIT"}, {"created_at": "2026-01-01 00:00:00"}],
)
def test_expired_or_limit_order_is_not_a_stop(overrides: dict[str, Any]) -> None:
    order = _order(**overrides)
    missing = _audit([order])
    assert anomaly_kind(missing) is StopAuditKind.MISSING
    assert missing.ordered_shares == 0.0
    assert _audit([order], shares=0.0).kind is StopAuditKind.NOT_REQUIRED


def test_anomaly_line_wording() -> None:
    line = stop_anomaly_line("NVDA", StopAuditKind.OVER_QUANTITY, 60.0, 60.0, 100.0)
    assert line == (
        "[P0] NVDA｜超掛：持倉 60 股／應掛 60 股／委託 100 股（差 +40）"
        "｜賣出超過持股，有開裸空或拒單風險"
    )
    covered = stop_anomaly_line(
        "NVDA",
        StopAuditKind.UNDER_QUANTITY,
        200.0,
        100.0,
        40.0,
        covered_shares=100.0,
    )
    assert "（已扣除備兌 100 股）" in covered and "（差 -60）" in covered
    dup = stop_anomaly_line(
        "NVDA", StopAuditKind.MULTIPLE_ORDERS, 60.0, 60.0, 60.0, order_count=2
    )
    assert "重複單：2 張" in dup and "違反單券一用" in dup
    assert stop_anomaly_line(
        "NVDA", StopAuditKind.MISSING, 60.0, 60.0, 0.0, long_term=True
    ).startswith("[P2]")
    assert stop_anomaly_line(
        "NVDA", StopAuditKind.UNDER_QUANTITY, 60.0, 60.0, 10.0, long_term=True
    ).startswith("[P0]")


def test_orphan_alert_asks_to_cancel_only() -> None:
    text = "\n".join(
        build_overnight_audit_alert("NVDA", _audit([_order()], shares=0.0), None)
    )
    assert "請立即撤單" in text
    assert "掛回" not in text


@pytest.mark.parametrize(
    ("shares", "contracts", "reason"),
    [
        (0.0, 0, "持倉 0 股，"),
        (200.0, 2, "持股已全數由 Covered Call 備兌或不足一股，"),
    ],
)
def test_multiple_orders_with_nothing_to_protect_cancels_all(
    shares: float, contracts: int, reason: str
) -> None:
    orders = [_order(quantity=50.0), _order(quantity=50.0)]
    result = _audit(orders, shares=shares, contracts=contracts)
    assert result.kind is StopAuditKind.MULTIPLE_ORDERS
    assert result.required_shares == 0.0
    instruction = f"{reason}請撤銷該標的全部停損單（一張都不保留）"
    alert = "\n".join(build_overnight_audit_alert("NVDA", result, None))
    assert instruction in alert
    assert "僅保留" not in alert and "掛回" not in alert
    line = stop_anomaly_line(
        "NVDA", result.kind, shares, 0.0, result.ordered_shares, order_count=2
    )
    assert "重複單：2 張" in line and instruction in line


def test_multiple_orders_with_shares_to_protect_still_keeps_one() -> None:
    orders = [_order(quantity=30.0), _order(quantity=30.0)]
    result = _audit(orders, shares=60.0)
    assert result.kind is StopAuditKind.MULTIPLE_ORDERS
    alert = "\n".join(build_overnight_audit_alert("NVDA", result, None))
    assert "請僅保留一張停損單" in alert and "全部停損單" not in alert
    line = stop_anomaly_line(
        "NVDA", result.kind, 60.0, 60.0, result.ordered_shares, order_count=2
    )
    assert "全部停損單" not in line


@pytest.mark.parametrize(
    ("shares", "contracts", "quantities"),
    [
        (0.0, 0, [100.0]),
        (0.0, 0, [50.0, 50.0]),
        (200.0, 2, [100.0]),
        (200.0, 2, [50.0, 50.0]),
    ],
)
def test_shared_keep_one_note_excludes_cancel_all_symbols(
    shares: float, contracts: int, quantities: list[float]
) -> None:
    under = _audit([_order(quantity=40.0)])
    keep = ("NVDA", build_overnight_audit_alert("NVDA", under, None))
    orders = [_order(quantity=q) for q in quantities]
    cancel = _audit(orders, shares=shares, contracts=contracts)
    other = ("AMD", build_overnight_audit_alert("AMD", cancel, None))
    footer = merge_overnight_audit_alerts([keep, other], 3200)[-1]
    assert footer.startswith("請僅保留一張停損單")
    assert footer.endswith("（AMD 除外：停損單須全部撤銷）")
    alone = merge_overnight_audit_alerts([keep], 3200)[-1]
    assert alone.startswith("請僅保留一張停損單") and "除外" not in alone
