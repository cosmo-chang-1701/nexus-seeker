"""單元測試：services/wall_break_entry_service.py（T+1 市場輸入接線）。

先建立一組「全部閘門通過」的來源 mock，每個測試只破壞一個來源。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from market_analysis.push_engine.clock import ET_TZ
from market_analysis.push_engine.position_tiers import GateDecision
from market_analysis.push_engine.router import route_regime
from market_analysis.regime_profile import (
    PROFILE_MODE_AUTO,
    REGIME_PROFILE_AGGRESSIVE,
    REGIME_PROFILE_CONSERVATIVE,
    ProfileSelectorState,
)
from market_analysis.wall_break import T1StructureMetrics
from market_analysis.wall_break_entry import T1EntryDecision
from tests.unit.test_wall_break_entry import funding_sources, t1_snapshot
from services.dte5_wall_service import EntryWall
from services.wall_break_entry_service import (
    _load_entry_profile,
    build_t1_user_card,
    build_t1_user_card_with_account,
    evaluate_t1_market,
)

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=ET_TZ)  # 週二
_M = "services.wall_break_entry_service"
_LOOKUP = f"{_M}.calendar_service.lookup_next_earnings_date_strict"
_MDD = "services.mdd_guard_service.get_effective_mdd_view"


def _tf(value: float) -> Any:
    return SimpleNamespace(momentum_value=value, momentum_color="LightBlue")


def _snap(**over: Any) -> Any:
    values: dict[str, Any] = {
        "max_pain": 98.0,
        "max_pain_degraded": False,
        "gex_age_minutes": 5.0,
        "gex_is_stale": False,
        "pin_payload_present": False,
        "pin": None,
        "monthly_target": None,
    }
    values.update(over)
    return SimpleNamespace(**values)


@contextmanager
def sources(**over: Any) -> Iterator[None]:
    mocks: dict[str, Any] = {
        f"{_M}.index_microstructure.get_market_regime_inputs": AsyncMock(
            return_value=SimpleNamespace(
                spy_spot=600.0, gamma_flip=590.0, vix=15.0, vts_ratio=0.9
            )
        ),
        f"{_M}.timeframes.fetch_psq_matrix": AsyncMock(
            return_value=({"W": _tf(1.5), "3D": _tf(2.5)}, None)
        ),
        "market_time.get_session_bounds_utc": lambda a, b: {
            a.isoformat(): (f"{a} 14:30:00", f"{a} 21:00:00")
        },
        f"{_M}.get_macro_month_status": lambda key: {"month_key": key},
        f"{_M}.read_macro_events_between": lambda a, b: [],
        f"{_M}.load_ch1_market_snapshot": AsyncMock(return_value=_snap()),
        _LOOKUP: AsyncMock(return_value=date(2027, 2, 1)),
        _MDD: AsyncMock(return_value=SimpleNamespace(state="NORMAL")),
        f"{_M}._read_p1_symbols": lambda user_id: [],
        # DTE>=5 牆位預設與 `_decide` 的 edge 牆相同
        f"{_M}.load_entry_call_wall": AsyncMock(return_value=EntryWall("OK", 106.0)),
    }
    mocks.update(over)
    with ExitStack() as stack:
        for target, new in mocks.items():
            stack.enter_context(patch(target, new=new))
        yield


@pytest.fixture(autouse=True)
def _funding_sources() -> Iterator[None]:
    with funding_sources():
        yield


@pytest.fixture
def card_sources() -> Iterator[None]:
    """建卡階段的 MDD／槽位來源。"""
    with sources():
        yield


def _eval(earnings: str | None = "2027-02-01") -> Any:
    return SimpleNamespace(
        metrics=SimpleNamespace(current_price=100.0, atr_15m=0.8, atr_14=3.0),
        event_context=SimpleNamespace(earnings_date=earnings),
    )


async def _decide(now: datetime = NOW, evaluation: Any = None) -> T1EntryDecision:
    gex = {"call_wall": 106.0, "gex_profile": {"95": -10.0, "100": 20.0}}
    return await evaluate_t1_market("ABC", evaluation or _eval(), gex, now, 99.0)


def _gate(decision: T1EntryDecision, key: str) -> Any:
    return next(g for g in decision.gates if g.key == key)


def _fail(*_: Any) -> Any:
    raise RuntimeError("boom")


async def test_baseline_all_gates_pass() -> None:
    with sources():
        decision = await _decide()
    assert decision.all_passed and decision.structure_ok


async def test_calendar_read_failure_calendar_unknown() -> None:
    with sources(**{f"{_M}.read_macro_events_between": _fail}):
        decision = await _decide()
    assert not _gate(decision, "firewall").passed


async def test_month_status_missing_calendar_unknown() -> None:
    with sources(**{f"{_M}.get_macro_month_status": lambda key: None}):
        decision = await _decide()
    assert not _gate(decision, "firewall").passed


async def test_unparsable_event_time_calendar_unknown() -> None:
    rows = [{"event": "x", "event_time": "??", "country": "US"}]
    with sources(**{f"{_M}.read_macro_events_between": lambda a, b: rows}):
        decision = await _decide()
    assert not _gate(decision, "firewall").passed


async def test_session_read_failure_blocks() -> None:
    with sources(**{"market_time.get_session_bounds_utc": _fail}):
        decision = await _decide()
    assert "非交易日" in _gate(decision, "firewall").lines


async def test_regime_inputs_none_unknown_blocks() -> None:
    target = f"{_M}.index_microstructure.get_market_regime_inputs"
    with sources(**{target: AsyncMock(return_value=None)}):
        decision = await _decide()
    assert not _gate(decision, "regime").passed
    assert "宏觀體制未知" in _gate(decision, "regime").lines[0]


async def test_momentum_real_tuple_return_used() -> None:
    matrix = {"W": _tf(-40.39), "3D": _tf(-69.27)}
    target = f"{_M}.timeframes.fetch_psq_matrix"
    with sources(**{target: AsyncMock(return_value=(matrix, None))}):
        decision = await _decide()
    assert "W (-40.39) 與 3D (-69.27)" in _gate(decision, "momentum").lines[0]


async def test_negative_gex_age_is_unknown() -> None:
    snap = AsyncMock(return_value=_snap(gex_age_minutes=-1.0))
    with sources(**{f"{_M}.load_ch1_market_snapshot": snap}):
        decision = await _decide()
    assert "資料否決：GEX 資料年齡未知" in _gate(decision, "firewall").lines


async def test_thursday_pin_noise_inline() -> None:
    thursday = datetime(2026, 12, 3, 12, 0, tzinfo=ET_TZ)
    pin = SimpleNamespace(
        as_of_utc=thursday,
        as_of_et_date=thursday.date(),
        complete=True,
        call_wall=106.0,
        weekly_expiries=(datetime(2026, 12, 4).date(),),
        monthly_expiry=datetime(2026, 12, 18).date(),
        weekly_oi_share=0.8,
        weekly_gex_share=0.8,
        ex_weekly_call_wall=110.0,
    )
    snap = AsyncMock(
        return_value=_snap(
            pin_payload_present=True,
            pin=pin,
            monthly_target=datetime(2026, 12, 18).date(),
        )
    )
    with sources(**{f"{_M}.load_ch1_market_snapshot": snap}):
        decision = await _decide(thursday)
    assert decision.pin_status == "NOISE"
    assert decision.ex_weekly_call_wall == 110.0


async def test_micro_failure_blocks_and_marks_pin_unknown_on_thursday() -> None:
    thursday = datetime(2026, 12, 3, 12, 0, tzinfo=ET_TZ)
    failing = AsyncMock(side_effect=RuntimeError("boom"))
    with sources(**{f"{_M}.load_ch1_market_snapshot": failing}):
        decision = await _decide(thursday)
    assert decision.pin_status == "UNKNOWN"
    assert not _gate(decision, "firewall").passed


async def test_market_eval_earnings_lookup_error_sets_read_failed() -> None:
    with sources(**{_LOOKUP: AsyncMock(side_effect=RuntimeError("429"))}):
        decision = await _decide()
    assert (
        "財報日查詢失敗，無法確認財報隔離（fail-closed）"
        in _gate(decision, "firewall").lines
    )


async def test_market_eval_strict_date_triggers_lock_when_context_missing() -> None:
    evaluation = SimpleNamespace(metrics=_eval().metrics, event_context=None)
    with sources(**{_LOOKUP: AsyncMock(return_value=date(2026, 12, 2))}):
        decision = await _decide(evaluation=evaluation)
    assert any("距財報 1 天" in x for x in _gate(decision, "firewall").lines)


async def test_market_eval_past_earnings_date_ignored() -> None:
    with sources(**{_LOOKUP: AsyncMock(return_value=None)}):
        decision = await _decide(evaluation=_eval("2026-11-30"))
    assert not decision.earnings_known


async def test_build_t1_user_card_post_1520_uses_window_reason_not_funding() -> None:
    after = datetime(2026, 12, 1, 15, 40, tzinfo=ET_TZ)
    with sources():
        decision = await _decide(now=after)
    metrics = T1StructureMetrics(1604.0, 1413.0, 106.0, 92.9, 10.0, 9.29, 100.0)
    row = {"trade_date": "2026-11-30", "old_wall": 99.0}
    load = AsyncMock()
    with patch(f"{_M}.load_account_snapshot", new=load):
        card = await build_t1_user_card(
            None, 7, "ABC", row, metrics, decision, after, 0
        )
    load.assert_not_called()
    assert card.tier == "P2"
    body = "\n".join(card.body_lines)
    assert "進場時窗：非 T+1 當日確認期" in body
    assert "資金閘門：" not in body
    assert "資金條件滿足" not in card.unlock_lines[0]
    assert "已結束" in card.unlock_lines[0] and "內自動重估" not in card.unlock_lines[0]


async def test_build_t1_user_card_with_account_reuses_snapshot(
    card_sources: None,
) -> None:
    with sources():
        decision = await _decide(now=NOW)
    metrics = T1StructureMetrics(1604.0, 1413.0, 106.0, 92.9, 10.0, 9.29, 100.0)
    row = {"trade_date": "2026-11-30", "old_wall": 99.0}
    snap = t1_snapshot({"ABC": 0.0})
    load = AsyncMock(return_value=snap)
    with patch(f"{_M}.load_account_snapshot", new=load):
        p1_card, loaded, _profile = await build_t1_user_card_with_account(
            None,
            7,
            "ABC",
            row,
            metrics,
            decision,
            NOW,
            0,
            has_long_stopout_today=False,
            shared_trades_today=0,
        )
        p2_card = await build_t1_user_card(
            None,
            7,
            "ABC",
            row,
            metrics,
            decision,
            NOW,
            3,
            has_long_stopout_today=False,
            account=loaded,
            shared_trades_today=0,
        )
    load.assert_awaited_once()
    assert p1_card.tier == "P1" and p2_card.tier == "P2"


async def test_build_t1_user_card_stopout_blocks_p1(card_sources: None) -> None:
    with sources():
        decision = await _decide(now=NOW)
    metrics = T1StructureMetrics(1604.0, 1413.0, 106.0, 92.9, 10.0, 9.29, 100.0)
    row = {"trade_date": "2026-11-30", "old_wall": 99.0}
    snap = t1_snapshot({"ABC": 0.0})
    with patch(f"{_M}.load_account_snapshot", new=AsyncMock(return_value=snap)):
        card_true = await build_t1_user_card(
            None, 7, "ABC", row, metrics, decision, NOW, 0, has_long_stopout_today=True
        )
        card_none = await build_t1_user_card(
            None, 7, "ABC", row, metrics, decision, NOW, 0, has_long_stopout_today=None
        )
    assert card_true.tier == "P2"
    assert any("同日停損鎖" in line for line in card_true.body_lines)
    assert card_none.tier == "P2"
    assert any("同日停損鎖狀態讀取失敗" in line for line in card_none.body_lines)


async def test_entry_profile_outside_regime_a_never_queries_unlock() -> None:
    state = ProfileSelectorState(
        "AGGRESSIVE", "AGGRESSIVE", 3, date(2026, 11, 30), "ACTIVE", "A"
    )
    inputs = AsyncMock(return_value=(PROFILE_MODE_AUTO, state, True))
    with patch(f"{_M}.regime_profile_service.load_effective_inputs", new=inputs):
        regime_b = route_regime(598.0, 600.0, 15.0, 0.9, False)
        assert regime_b.regime == "B"
        assert await _load_entry_profile(1, regime_b) == REGIME_PROFILE_CONSERVATIVE

        # 體制 A、緩衝 +1.2%、VTS 0.95、CC 封鎖 → 積極權益仍解鎖（不依賴 CC 開關）
        regime_a = route_regime(607.2, 600.0, 21.0, 0.95, True)
        assert regime_a.unlock_aggressive_equity is True
        assert regime_a.unlock_full_cc is False
        assert await _load_entry_profile(1, regime_a) == REGIME_PROFILE_AGGRESSIVE


async def test_entry_profile_reads_regime_state_once() -> None:
    state = ProfileSelectorState(
        "AGGRESSIVE", "AGGRESSIVE", 3, date(2026, 11, 30), "ACTIVE", "A"
    )
    regime_a = route_regime(607.2, 600.0, 21.0, 0.95, True)
    with (
        patch(
            "services.regime_profile_service.get_regime_profile_mode_strict",
            return_value=PROFILE_MODE_AUTO,
        ),
        patch(
            "services.regime_profile_service.load_profile_state", return_value=state
        ) as reader,
    ):
        assert await _load_entry_profile(1, regime_a) == REGIME_PROFILE_AGGRESSIVE
    assert reader.call_count == 1


@pytest.mark.parametrize("hour,minute,calls", [(12, 0, 1), (15, 40, 0)])
async def test_stock_slot_checked_only_inside_confirmation_window(
    card_sources: None, hour: int, minute: int, calls: int
) -> None:
    now = datetime(2026, 12, 1, hour, minute, tzinfo=ET_TZ)
    decision = await _decide(now=now)
    metrics = T1StructureMetrics(1604.0, 1413.0, 106.0, 92.9, 10.0, 9.29, 100.0)
    row = {"trade_date": "2026-11-30", "old_wall": 99.0}
    check = AsyncMock(return_value=GateDecision(True, "OK", "槽位可用"))
    snap = t1_snapshot({"ABC": 0.0})
    with patch(f"{_M}.check_stock_slot", new=check), patch(
        f"{_M}.load_account_snapshot", new=AsyncMock(return_value=snap)
    ):
        await build_t1_user_card(None, 7, "ABC", row, metrics, decision, now, 0)
    assert check.await_count == calls
    if calls:
        check.assert_awaited_once_with(7, "ABC")
