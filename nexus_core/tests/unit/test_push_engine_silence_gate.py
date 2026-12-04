"""push_engine.silence_gate 單元測試。"""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from typing import Optional

import pytest

from market_analysis.push_engine.clock import ET_TZ
from market_analysis.push_engine.silence_gate import (
    CooldownRecord,
    DailyCounters,
    GateDecision,
    MacroEvent,
    Priority,
    SessionContext,
    SignalKind,
    SignalRequest,
    active_macro_blackout,
    classify_macro_tier,
    cooldown_key,
    evaluate_silence_gate,
    signal_rank,
)

SESSION = SessionContext(True, time(9, 30), time(16, 0))
HALF = SessionContext(True, time(9, 30), time(13, 0))
CLOSED = SessionContext(False, time(9, 30), time(16, 0))
CALM = DailyCounters(0, False)


def _et(hh: int, mm: int, day: int = 1) -> datetime:
    return datetime(2026, 12, day, hh, mm, tzinfo=ET_TZ)


def _utc(dt: datetime) -> datetime:
    return dt.astimezone(timezone.utc)


def _req(
    priority: Priority = "P1",
    kind: SignalKind = "NEW_POSITION",
    symbol: Optional[str] = "NVDA",
    channel: Optional[str] = "x",
    stage: Optional[int] = None,
) -> SignalRequest:
    return SignalRequest(priority, kind, symbol, channel, stage)


def _gate(
    request: SignalRequest,
    now: datetime,
    session: SessionContext = SESSION,
    events: tuple[MacroEvent, ...] = (),
    known: bool = True,
    daily: DailyCounters = CALM,
    cooldown: Optional[CooldownRecord] = None,
) -> GateDecision:
    return evaluate_silence_gate(request, now, session, events, known, daily, cooldown)


@pytest.mark.parametrize(
    ("name", "tier"),
    [
        ("美國CPI年率", 1),
        ("Fed Interest Rate Decision", 1),
        ("聯準會利率決策", 1),
        ("非農就業人數", 1),
        ("Nonfarm Payrolls", 1),
        ("Non Farm Payrolls", 1),
        ("Core PCE Price Index", 2),
        ("ISM Manufacturing PMI", 2),
        ("JOLTs Job Openings", 2),
        ("FOMC Meeting Minutes", None),
        ("ADP 小非農", None),
        ("FOMC 經濟預測", None),
    ],
)
def test_classify_macro_tier(name: str, tier: Optional[int]) -> None:
    assert classify_macro_tier(name) == tier


def test_blackout_cpi_window() -> None:
    ev = (MacroEvent("CPI", _utc(_et(8, 30)), "US"),)
    assert active_macro_blackout(ev, _utc(_et(0, 30)), True) is not None
    assert active_macro_blackout(ev, _utc(_et(0, 29)), True) is None
    assert active_macro_blackout(ev, _utc(_et(8, 59)), True) is not None
    assert active_macro_blackout(ev, _utc(_et(9, 0)), True) is None


def test_blackout_ism_window() -> None:
    ev = (MacroEvent("ISM 製造業", _utc(_et(10, 0)), None),)
    assert active_macro_blackout(ev, _utc(_et(6, 0)), True) is not None
    assert active_macro_blackout(ev, _utc(_et(5, 59)), True) is None
    assert active_macro_blackout(ev, _utc(_et(10, 29)), True) is not None
    assert active_macro_blackout(ev, _utc(_et(10, 30)), True) is None


def test_blackout_non_us_ignored_and_unknown_fail_closed() -> None:
    ev = (MacroEvent("CPI", _utc(_et(8, 30)), "CN"),)
    assert active_macro_blackout(ev, _utc(_et(8, 0)), True) is None
    assert active_macro_blackout((), _utc(_et(8, 0)), False) is not None


def test_blackout_excludes_minutes() -> None:
    ev = (MacroEvent("FOMC Minutes", _utc(_et(14, 0)), "US"),)
    assert active_macro_blackout(ev, _utc(_et(13, 0)), True) is None


def test_rank_and_key() -> None:
    assert signal_rank("P2", None) == 10
    assert signal_rank("P1", 2) == 22
    assert signal_rank("P0", None) == 30
    assert cooldown_key("nvda", "x") == "NVDA|x"
    assert cooldown_key(None, "x") is None


def test_open_window_edges() -> None:
    assert not _gate(_req(), _et(9, 59)).allowed
    assert not _gate(_req(), _et(10, 0)).allowed
    assert not _gate(_req(), _et(11, 29)).allowed
    assert _gate(_req(), _et(11, 30)).allowed
    assert _gate(_req(), _et(15, 39)).allowed
    assert _gate(_req(), _et(15, 40)).allowed
    assert _gate(_req(), _et(15, 59)).allowed
    d = _gate(_req(), _et(16, 0))
    assert not d.allowed
    assert "非正規交易時段" in d.reasons


def test_p2_blocked_like_p1_and_non_trading_day() -> None:
    assert not _gate(_req("P2"), _et(10, 0)).allowed
    assert not _gate(_req(), _et(12, 0), session=CLOSED).allowed


def test_half_day_blocks_all_session() -> None:
    d = _gate(_req(), _et(12, 0), session=HALF)
    assert not d.allowed
    assert any("半日" in r for r in d.reasons)


def test_circuit_breaker() -> None:
    assert _gate(_req(), _et(12, 0), daily=DailyCounters(1, False)).allowed
    assert not _gate(_req(), _et(12, 0), daily=DailyCounters(2, False)).allowed


def test_calendar_unknown_blocks() -> None:
    assert not _gate(_req(), _utc(_et(12, 0)), known=False).allowed


def test_cooldown_same_rank_escalation_and_p0() -> None:
    now = _et(12, 0)
    cd = CooldownRecord(signal_rank("P1", 1), now + timedelta(minutes=30))
    assert not _gate(_req("P1", stage=1), now, cooldown=cd).allowed
    assert not _gate(_req("P2"), now, cooldown=cd).allowed
    assert _gate(_req("P1", stage=2), now, cooldown=cd).allowed
    assert _gate(_req("P0", "EXIT"), now, cooldown=cd).allowed
    expired = CooldownRecord(signal_rank("P1", 1), now - timedelta(seconds=1))
    assert _gate(_req("P1", stage=1), now, cooldown=expired).allowed


def test_new_cooldown_issued() -> None:
    now = _et(12, 0)
    d = _gate(_req("P1", stage=1), now)
    assert d.new_cooldown == CooldownRecord(21, now + timedelta(minutes=60))
    assert d.cooldown_key == "NVDA|x"
    assert _gate(_req(symbol=None), now).new_cooldown is None
    assert _gate(_req(), _et(10, 0)).new_cooldown is None


def test_p0_exit_blackout_whitelisted() -> None:
    now = _et(9, 45)
    ev = (MacroEvent("CPI", _utc(_et(10, 0)), "US"),)
    breaker = DailyCounters(2, False)
    assert active_macro_blackout(ev, _utc(now), True) is not None
    d = _gate(_req("P0", "EXIT"), now, events=ev, known=True, daily=breaker)
    assert d.allowed and d.whitelisted
    assert d.reasons == ()
    # 對照組：同條件下 P1 NEW_POSITION 被擋，原因含 Tier-1 與熔斷
    c = _gate(_req("P1", "NEW_POSITION"), now, events=ev, known=True, daily=breaker)
    assert not c.allowed
    assert any("Tier-1" in r for r in c.reasons)
    assert any("熔斷" in r for r in c.reasons)


def test_naive_now_rejected_even_for_whitelist() -> None:
    with pytest.raises(ValueError):
        _gate(_req("P0", "EXIT"), datetime(2026, 12, 1, 12, 0))


def test_whitelist_kinds_pass_blocked_windows() -> None:
    kinds: tuple[SignalKind, ...] = (
        "PRE_EXECUTION_REMINDER",
        "SCHEDULED_EXECUTION",
        "BOXX_SWEEP",
        "EXIT",
        "CC_CLOSE",
    )
    for kind in kinds:
        d = _gate(
            _req("P1", kind), _et(9, 55), session=HALF, daily=DailyCounters(5, False)
        )
        assert d.allowed and d.whitelisted, kind


def test_minus3x_stopout_blocks_even_p0() -> None:
    stopped = DailyCounters(0, True)
    d = _gate(_req("P0", "MINUS3X_BUY"), _et(12, 0), daily=stopped)
    assert not d.allowed
    assert d.whitelisted
    assert not _gate(_req("P1", "MINUS3X_BUY"), _et(12, 0), daily=stopped).allowed
    assert _gate(_req("P0", "MINUS3X_BUY"), _et(12, 0)).allowed


def test_reasons_collected_without_short_circuit() -> None:
    d = _gate(_req(), _et(9, 40), daily=DailyCounters(2, False), known=False)
    assert len(d.reasons) >= 3


@pytest.mark.parametrize(
    ("priority", "kind"),
    [
        ("P0", "NEW_POSITION"),
        ("P0", "ADD_POSITION"),
        ("P0", "MINUS3X_BUY"),
        ("P1", "CC_SELL"),
        ("P0", "HEDGE_SWITCH"),
    ],
)
def test_mdd_red_lockout_blocks(priority: Priority, kind: SignalKind) -> None:
    req = _req(priority, kind)
    now = _et(12, 0)
    assert _gate(req, now).allowed
    d = _gate(req, now, daily=DailyCounters(0, False, True))
    assert not d.allowed
    assert d.reasons == ("MDD 紅燈鎖定：禁止新倉推播",)


@pytest.mark.parametrize(
    "kind",
    [
        "EXIT",
        "CC_CLOSE",
        "PRE_EXECUTION_REMINDER",
        "SCHEDULED_EXECUTION",
        "BOXX_SWEEP",
    ],
)
def test_mdd_red_lockout_allows_exits(kind: SignalKind) -> None:
    d = _gate(_req("P0", kind), _et(12, 0), daily=DailyCounters(0, False, True))
    assert d.allowed, d.reasons
