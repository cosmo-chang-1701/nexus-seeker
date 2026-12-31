"""push_engine.silence_gate 單元測試。"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Optional

import pytest

from market_analysis.push_engine.clock import (
    ET_TZ,
    LONG_CALL_ENTRY_ET_WINDOW,
    MOMENTUM_GAP_WINDOW_ET,
    TW_TZ,
)
from market_analysis.push_engine.common import (
    CH4_ACTION_MACRO_FLATTEN,
    CH4_ACTION_MACRO_KEEP,
    ExitDecision,
)
from market_analysis.push_engine.position_tiers import (
    Tier2GateInputs,
    evaluate_tier2_gate,
)
from market_analysis.push_engine.silence_gate import (
    CH4_EXEMPT_MIN_ADV_DOLLAR,
    CH4_EXEMPT_MIN_EARNINGS_HOURS,
    CH4_EXEMPT_MIN_ROLLING_30D_MDD,
    CH4_EXEMPT_MIN_RVOL_15M,
    CH4_MACRO_KEEP_MAX_GAP_LOSS_PCT_NAV,
    CH4_MACRO_KEEP_MIN_ROLLING_30D_MDD,
    CH4_MACRO_NEXT_OPEN_WINDOW_HOURS,
    LONG_CALL_CHANNEL,
    MACRO_TIER1_EXTENDED_PRE_HOURS,
    Ch4MacroExemptionInputs,
    CooldownRecord,
    DailyCounters,
    GateDecision,
    MacroEvent,
    Priority,
    SessionContext,
    SignalKind,
    SignalRequest,
    active_macro_blackout,
    active_macro_event_names,
    classify_cash_scenario,
    classify_macro_tier,
    cooldown_key,
    evaluate_ch4_macro_blackout,
    evaluate_ch4_macro_overnight_flatten,
    evaluate_silence_gate,
    signal_rank,
    tier2_blackout,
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


def test_cooldown_key_with_scope() -> None:
    assert cooldown_key("nvda", "STO_CAP") == "NVDA|STO_CAP"
    assert cooldown_key("nvda", "STO_CAP", None) == "NVDA|STO_CAP"
    assert cooldown_key("nvda", "STO_CAP", "") == "NVDA|STO_CAP"
    assert cooldown_key("nvda", "STO_CAP", "2026-12-18|112") == (
        "NVDA|STO_CAP|2026-12-18|112"
    )
    assert cooldown_key(None, "STO_CAP", "2026-12-18|112") is None
    assert SignalRequest("P2", "NEW_POSITION").scope is None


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


_FIRST_ROUND_TW = [
    (
        datetime(2026, 12, 2, 23, 10, tzinfo=TW_TZ),
        datetime(2026, 12, 2, 23, 15, tzinfo=TW_TZ),
    ),
    (
        datetime(2026, 7, 8, 22, 10, tzinfo=TW_TZ),
        datetime(2026, 7, 8, 22, 15, tzinfo=TW_TZ),
    ),
]


@pytest.mark.parametrize(("inside", "boundary"), _FIRST_ROUND_TW)
def test_first_round_window_blocks_new_entry_only(
    inside: datetime, boundary: datetime
) -> None:
    d = _gate(_req(), inside)
    assert not d.allowed
    assert any("首輪例行限價執行期" in r for r in d.reasons)
    assert not any("動能斷層期" in r for r in d.reasons)
    cases: tuple[tuple[Priority, SignalKind], ...] = (
        ("P0", "SCHEDULED_EXECUTION"),
        ("P1", "CC_CLOSE"),
        ("P2", "BOXX_SWEEP"),
        ("P1", "EXIT"),
    )
    for priority, kind in cases:
        w = _gate(_req(priority, kind), inside)
        assert w.allowed and not w.reasons, kind
    # 10:14:59 仍為首輪；10:15 進入動能斷層期
    last = _gate(_req(), boundary - timedelta(seconds=1))
    assert any("首輪例行限價執行期" in r for r in last.reasons)
    gap = _gate(_req(), boundary)
    assert not gap.allowed
    assert any("動能斷層期" in r for r in gap.reasons)
    assert not any("首輪例行限價執行期" in r for r in gap.reasons)


def test_first_round_no_gap_in_blocking_09_30_to_11_30() -> None:
    minute = _et(9, 30)
    while minute < _et(11, 30):
        assert not _gate(_req(), minute).allowed, minute
        minute += timedelta(minutes=1)


def test_p2_blocked_like_p1_and_non_trading_day() -> None:
    assert not _gate(_req("P2"), _et(10, 0)).allowed
    assert not _gate(_req(), _et(12, 0), session=CLOSED).allowed


def test_half_day_blocks_all_session() -> None:
    d = _gate(_req(), _et(12, 0), session=HALF)
    assert not d.allowed
    assert any("半日" in r for r in d.reasons)


def test_circuit_breaker() -> None:
    assert _gate(_req(), _et(12, 0), daily=DailyCounters(0, False)).allowed
    assert not _gate(_req(), _et(12, 0), daily=DailyCounters(3, False)).allowed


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
    breaker = DailyCounters(3, False)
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
    d = _gate(_req(), _et(9, 40), daily=DailyCounters(3, False), known=False)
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


def _weekday(d: date) -> bool:
    return d.weekday() < 5


def _et_date(y: int, m: int, d: int, hh: int, mm: int) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=ET_TZ)


def test_ch4_macro_constants() -> None:
    assert MACRO_TIER1_EXTENDED_PRE_HOURS == 48.0
    assert CH4_EXEMPT_MIN_EARNINGS_HOURS == 72.0
    assert CH4_EXEMPT_MIN_RVOL_15M == 1.2
    assert CH4_EXEMPT_MIN_ADV_DOLLAR == 500_000_000.0
    assert CH4_EXEMPT_MIN_ROLLING_30D_MDD == -0.025
    assert CH4_MACRO_NEXT_OPEN_WINDOW_HOURS == 8.0


def test_ch4_macro_blackout_exemption_and_boundaries() -> None:
    nfp = (MacroEvent("Nonfarm Payrolls", _utc(_et_date(2026, 12, 4, 8, 30)), "US"),)
    ok_ex = Ch4MacroExemptionInputs(
        hours_to_earnings=72.01,
        rvol_15m=1.2,
        avg_daily_dollar_volume=500_000_001.0,
        rolling_30d_mdd=-0.0249,
    )

    # T-8h 內永遠封鎖（即使符合四項豁免）
    in_8h = evaluate_ch4_macro_blackout(
        nfp, _utc(_et_date(2026, 12, 4, 0, 30)), True, ok_ex
    )
    assert not in_8h.allowed and not in_8h.exempted

    # T-48h～T-8h 且四項全部符合 → 放行並帶出冬令 UTC+8 尾盤強平截止時間
    in_48h = evaluate_ch4_macro_blackout(
        nfp, _utc(_et_date(2026, 12, 3, 12, 0)), True, ok_ex, is_trading_day=_weekday
    )
    assert in_48h.allowed is True
    assert in_48h.exempted is True
    assert in_48h.tail_flatten_deadline_utc8 == "2026-12-04 04:20–04:40 UTC+8（冬令）"

    # T-48h 邊界：缺豁免資料或任一門檻未達即阻擋
    assert not evaluate_ch4_macro_blackout(
        nfp, _utc(_et_date(2026, 12, 2, 8, 30)), True, None
    ).allowed
    for bad_ex in (
        Ch4MacroExemptionInputs(72.0, 1.2, 500_000_001.0, -0.0249),
        Ch4MacroExemptionInputs(72.01, 1.19, 500_000_001.0, -0.0249),
        Ch4MacroExemptionInputs(72.01, 1.2, 500_000_000.0, -0.0249),
        Ch4MacroExemptionInputs(72.01, 1.2, 500_000_001.0, -0.025),
        Ch4MacroExemptionInputs(None, 1.5, 600_000_000.0, -0.01),
    ):
        res = evaluate_ch4_macro_blackout(
            nfp, _utc(_et_date(2026, 12, 3, 12, 0)), True, bad_ex
        )
        assert not res.allowed and not res.exempted

    # T-48h 之外放行且不帶豁免旗標
    outside = evaluate_ch4_macro_blackout(
        nfp, _utc(_et_date(2026, 12, 2, 8, 29)), True, None
    )
    assert outside.allowed and not outside.exempted
    assert outside.tail_flatten_deadline_utc8 is None

    # 日曆未知 fail-closed；naive 時間拒絕
    assert not evaluate_ch4_macro_blackout(
        (), _utc(_et_date(2026, 12, 3, 12, 0)), False
    ).allowed
    with pytest.raises(ValueError):
        evaluate_ch4_macro_blackout(nfp, datetime(2026, 12, 3, 12, 0), True, ok_ex)


def test_ch4_macro_overnight_flatten_nfp_fomc_dst_and_closed_hours() -> None:
    # 1. 冬令週五 08:30 ET 非農（21:30 UTC+8）→ 週四 15:20–15:40 ET（04:20–04:40 UTC+8）觸發 P0
    nfp_winter = (
        MacroEvent("Nonfarm Payrolls", _utc(_et_date(2026, 12, 4, 8, 30)), "US"),
    )
    thu_tail = _utc(_et_date(2026, 12, 3, 15, 30))
    d_nfp = evaluate_ch4_macro_overnight_flatten(
        "NVDA",
        now_utc=thu_tail,
        entry_price=100.0,
        stop_price=100.19,  # < 100.20（未鎖保本）
        events=nfp_winter,
        calendar_known=True,
        is_trading_day=_weekday,
    )
    assert d_nfp.should_act is True
    assert d_nfp.priority == "P0"
    assert d_nfp.action == CH4_ACTION_MACRO_FLATTEN
    assert "04:20–04:40 UTC+8（冬令）" in d_nfp.reasons[0]

    # 2. 已鎖定保本停損（>= entry * 1.002）→ 續抱不平倉
    d_locked = evaluate_ch4_macro_overnight_flatten(
        "NVDA",
        now_utc=thu_tail,
        entry_price=100.0,
        stop_price=100.2,
        events=nfp_winter,
        calendar_known=True,
        is_trading_day=_weekday,
    )
    assert d_locked.should_act is False

    # 3. 次日 14:00 ET FOMC 利率決策（冬令次日 03:00 UTC+8）→ 週二 15:20 ET 觸發 P0
    fomc_wed = (
        MacroEvent(
            "Fed Interest Rate Decision", _utc(_et_date(2026, 12, 9, 14, 0)), "US"
        ),
    )
    tue_tail_start = _utc(_et_date(2026, 12, 8, 15, 20))
    d_fomc = evaluate_ch4_macro_overnight_flatten(
        "NVDA",
        now_utc=tue_tail_start,
        entry_price=100.0,
        stop_price=None,
        events=fomc_wed,
        calendar_known=True,
        is_trading_day=_weekday,
    )
    assert d_fomc.should_act is True and d_fomc.priority == "P0"

    # 4. 夏令週五 08:30 EDT 非農 → 週四 15:25 EDT（03:25 UTC+8 夏令）觸發 P0
    nfp_summer = (
        MacroEvent("Nonfarm Payrolls", _utc(_et_date(2026, 7, 3, 8, 30)), "US"),
    )
    d_summer = evaluate_ch4_macro_overnight_flatten(
        "NVDA",
        now_utc=_utc(_et_date(2026, 7, 2, 15, 25)),
        entry_price=100.0,
        stop_price=98.0,
        events=nfp_summer,
        calendar_known=True,
        is_trading_day=_weekday,
    )
    assert d_summer.should_act is True
    assert "03:20–03:40 UTC+8（夏令）" in d_summer.reasons[0]

    # 5. 嚴禁盤外觸發：13:30 UTC+8（冬／夏令皆為美股休市）、15:19 ET、15:40 ET、03:30 ET 維護窗
    closed_1330_tw_winter = datetime(2026, 12, 4, 13, 30, tzinfo=TW_TZ).astimezone(
        timezone.utc
    )
    closed_1330_tw_summer = datetime(2026, 7, 3, 13, 30, tzinfo=TW_TZ).astimezone(
        timezone.utc
    )
    for bad_now in (
        closed_1330_tw_winter,
        closed_1330_tw_summer,
        _utc(_et_date(2026, 12, 3, 15, 19)),
        _utc(_et_date(2026, 12, 3, 15, 40)),
        _utc(_et_date(2026, 12, 4, 3, 30)),  # 03:00–04:00 ET maintenance
        _utc(_et_date(2026, 12, 5, 15, 30)),  # 週末
    ):
        res = evaluate_ch4_macro_overnight_flatten(
            "NVDA",
            now_utc=bad_now,
            entry_price=100.0,
            stop_price=95.0,
            events=nfp_winter,
            calendar_known=True,
            is_trading_day=_weekday,
        )
        assert res.should_act is False

    # 6. 非 Tier-1（如 FOMC Minutes / ADP）或超過次日 O+8h 視窗不觸發
    non_t1 = (
        MacroEvent("FOMC Meeting Minutes", _utc(_et_date(2026, 12, 4, 14, 0)), "US"),
    )
    assert (
        evaluate_ch4_macro_overnight_flatten(
            "NVDA",
            now_utc=thu_tail,
            entry_price=100.0,
            stop_price=95.0,
            events=non_t1,
            calendar_known=True,
            is_trading_day=_weekday,
        ).should_act
        is False
    )
    two_days_later = (MacroEvent("CPI", _utc(_et_date(2026, 12, 7, 8, 30)), "US"),)
    assert (
        evaluate_ch4_macro_overnight_flatten(
            "NVDA",
            now_utc=thu_tail,
            entry_price=100.0,
            stop_price=95.0,
            events=two_days_later,
            calendar_known=True,
            is_trading_day=_weekday,
        ).should_act
        is False
    )


_KEEP_NFP = (MacroEvent("Nonfarm Payrolls", _utc(_et_date(2026, 12, 4, 8, 30)), "US"),)


def _keep_eval(
    *,
    mdd: Optional[float],
    notional: Optional[float],
    nav: Optional[float],
    stop: Optional[float] = 100.19,
    now: Optional[datetime] = None,
    events: tuple[MacroEvent, ...] = _KEEP_NFP,
) -> ExitDecision:
    return evaluate_ch4_macro_overnight_flatten(
        "NVDA",
        now_utc=now or _utc(_et_date(2026, 12, 3, 15, 30)),
        entry_price=100.0,
        stop_price=stop,
        events=events,
        calendar_known=True,
        is_trading_day=_weekday,
        rolling_30d_mdd=mdd,
        position_notional=notional,
        account_nav=nav,
    )


def test_ch4_macro_keep_constants() -> None:
    assert CH4_MACRO_KEEP_MIN_ROLLING_30D_MDD == -0.02
    assert CH4_MACRO_KEEP_MAX_GAP_LOSS_PCT_NAV == 0.5


def test_ch4_macro_keep_low_risk_exception_keeps_stop() -> None:
    d = _keep_eval(mdd=-0.019, notional=3000.0, nav=100_000.0)
    assert d.should_act is False
    assert d.action == CH4_ACTION_MACRO_KEEP
    assert d.priority == "NONE"
    text = d.reasons[0]
    for token in ("低風險例外", "−1.90%", "0.45%", "STOP MARKET", "$100.19"):
        assert token in text


def test_ch4_macro_keep_p0_when_mdd_or_gap_fail() -> None:
    for d, note in (
        (_keep_eval(mdd=-0.021, notional=3000.0, nav=100_000.0), "−2.10% ≤ −2.00%"),
        (
            _keep_eval(mdd=-0.019, notional=3666.67, nav=100_000.0),
            "0.55% NAV ≥ 0.50%",
        ),
    ):
        assert d.should_act is True and d.priority == "P0"
        assert d.action == CH4_ACTION_MACRO_FLATTEN
        assert d.reasons[-1].startswith("低風險例外未成立：")
        assert note in d.reasons[-1]


def test_ch4_macro_keep_boundaries_are_p0() -> None:
    at_mdd = _keep_eval(mdd=-0.02, notional=3000.0, nav=100_000.0)
    at_gap = _keep_eval(mdd=-0.01, notional=5000.0, nav=150_000.0)
    for d in (at_mdd, at_gap):
        assert d.should_act is True and d.action == CH4_ACTION_MACRO_FLATTEN
        assert "低風險例外未成立" in d.reasons[-1]


@pytest.mark.parametrize(
    "mdd,notional,nav,stop",
    [
        (None, 3000.0, 100_000.0, 100.19),
        (float("nan"), 3000.0, 100_000.0, 100.19),
        (True, 3000.0, 100_000.0, 100.19),
        (-0.01, None, 100_000.0, 100.19),
        (-0.01, float("nan"), 100_000.0, 100.19),
        (-0.01, -1.0, 100_000.0, 100.19),
        (-0.01, 0.0, 100_000.0, 100.19),
        (0.01, 3000.0, 100_000.0, 100.19),
        (-0.01, 3000.0, None, 100.19),
        (-0.01, 3000.0, 0.0, 100.19),
        (-0.01, 3000.0, float("nan"), 100.19),
        (-0.01, 3000.0, 100_000.0, None),
    ],
)
def test_ch4_macro_keep_missing_or_invalid_inputs_fail_closed(
    mdd: Optional[float],
    notional: Optional[float],
    nav: Optional[float],
    stop: Optional[float],
) -> None:
    d = _keep_eval(mdd=mdd, notional=notional, nav=nav, stop=stop)
    assert d.should_act is True and d.priority == "P0"
    assert d.action == CH4_ACTION_MACRO_FLATTEN
    assert "低風險例外未成立" in d.reasons[-1]
    assert "fail-closed）" in d.reasons[-1]


def test_ch4_macro_keep_zero_mdd_is_valid_and_keeps() -> None:
    d = _keep_eval(mdd=0.0, notional=3000.0, nav=100_000.0)
    assert d.should_act is False
    assert d.action == CH4_ACTION_MACRO_KEEP


def test_ch4_macro_keep_positive_mdd_reported_invalid_not_missing() -> None:
    d = _keep_eval(mdd=0.01, notional=3000.0, nav=100_000.0)
    assert d.should_act is True and d.priority == "P0"
    assert "30 日 MDD 為正值（無效，fail-closed）" in d.reasons[-1]
    assert "30 日 MDD 缺值" not in d.reasons[-1]


@pytest.mark.parametrize("mdd", [None, float("nan"), float("inf"), True])
def test_ch4_macro_keep_unusable_mdd_reported_missing(mdd: Optional[float]) -> None:
    d = _keep_eval(mdd=mdd, notional=3000.0, nav=100_000.0)
    assert "30 日 MDD 缺值（fail-closed）" in d.reasons[-1]
    assert "為正值" not in d.reasons[-1]


def test_ch4_macro_keep_existing_holds_never_keep() -> None:
    locked = _keep_eval(mdd=-0.01, notional=1000.0, nav=100_000.0, stop=100.2)
    outside = _keep_eval(
        mdd=-0.01,
        notional=1000.0,
        nav=100_000.0,
        now=_utc(_et_date(2026, 12, 3, 11, 0)),
    )
    no_event = _keep_eval(mdd=-0.01, notional=1000.0, nav=100_000.0, events=())
    for d in (locked, outside, no_event):
        assert d.should_act is False
        assert d.action == CH4_ACTION_MACRO_FLATTEN
        assert d.action != CH4_ACTION_MACRO_KEEP


def _tier2_req(
    exempt: frozenset[str] = frozenset({"CPI"}),
    channel: str = "TIER2",
    priority: Priority = "P1",
    kind: SignalKind = "NEW_POSITION",
) -> SignalRequest:
    return SignalRequest(priority, kind, "NVDA", channel, exempt_events=exempt)


def _event(name: str, hh: int = 14, mm: int = 0) -> MacroEvent:
    return MacroEvent(name, _utc(_et(hh, mm)))


def test_tier2_exemption_only_for_listed_event() -> None:
    now = _et(12, 0)
    cpi, rate = _event("美國CPI年率"), _event("Fed Interest Rate Decision")
    assert _gate(_tier2_req(), now, events=(cpi,)).allowed
    both = _gate(_tier2_req(), now, events=(cpi, rate))
    assert both.reasons == ("總經 Tier-1 黑窗：Fed Interest Rate Decision",)
    for request in (
        _tier2_req(frozenset()),
        _tier2_req(channel="CH1"),
        _tier2_req(kind="ADD_POSITION"),
        _tier2_req(priority="P2"),
    ):
        assert not _gate(request, now, events=(cpi,)).allowed
    assert not _gate(_tier2_req(), now, events=(cpi,), known=False).allowed
    assert not _gate(_tier2_req(), now, known=False).allowed


@pytest.mark.parametrize(
    "name",
    [
        "FOMC 會議 CPI",
        "聯準會利率決策",
        "Fed Interest Rate Decision",
        "Nonfarm Payrolls",
    ],
)
def test_tier2_exemption_never_covers_other_events(name: str) -> None:
    exempt = frozenset({"CPI", "FOMC", "利率決策", "FED DECISION", "NONFARM", ""})
    exempt |= frozenset({"INTEREST RATE DECISION"})
    decision = _gate(_tier2_req(exempt), _et(12, 0), events=(_event(name),))
    assert not decision.allowed


def test_tier2_exemption_starts_at_t_minus_4h() -> None:
    cpi = (_event("CPI", 16, 0),)
    assert not _gate(_tier2_req(), _et(11, 59), events=cpi).allowed
    assert _gate(_tier2_req(), _et(12, 0), events=cpi).allowed


def test_active_macro_event_names() -> None:
    now = _utc(_et(12, 0))
    events = (_event("CPI"), _event("ISM PMI"), _event("GDP"))
    assert active_macro_event_names(events, now, True) == ("CPI", "ISM PMI")
    assert active_macro_event_names((), now, True) == ()
    assert active_macro_event_names(events, now, False) is None


def test_cash_scenario_boundary_is_6_pct() -> None:
    assert classify_cash_scenario(6_000.0, 0.0, 100_000.0) == "B"
    assert classify_cash_scenario(5_999.0, 0.0, 100_000.0) == "A"


@pytest.mark.parametrize(
    "name",
    [
        "CPI / Nonfarm Payrolls",
        "CPI 與非農就業",
        "CPI, Non Farm Payrolls",
        "CPI and ISM PMI",
        "CPI and JOLTs",
        "CPI and PCE",
    ],
)
def test_tier2_exemption_rejects_combined_event_row(name: str) -> None:
    decision = _gate(_tier2_req(), _et(12, 0), events=(_event(name),))
    assert not decision.allowed


def test_tier2_exemption_pce() -> None:
    pce = (_event("Core PCE Price Index"),)
    assert _gate(_tier2_req(frozenset({"PCE"})), _et(12, 0), events=pce).allowed
    assert not _gate(_tier2_req(frozenset({"CPI"})), _et(12, 0), events=pce).allowed


def test_tier2_exemption_ends_at_t_plus_30m() -> None:
    cpi = (_event("CPI", 12, 0),)
    plain = _tier2_req(frozenset())
    assert _gate(_tier2_req(), _et(12, 29), events=cpi).allowed
    assert not _gate(plain, _et(12, 29), events=cpi).allowed
    assert _gate(plain, _et(12, 30), events=cpi).allowed
    assert active_macro_event_names(cpi, _utc(_et(12, 30)), True) == ()


def _tier2_gate_allows(
    events: tuple[MacroEvent, ...], now: datetime, known: bool
) -> bool:
    inputs = Tier2GateInputs(
        symbol="NVDA",
        holdings=(),
        nav=100_000.0,
        regime="A",
        hy_tier="NORMAL",
        hy_oas_locked=False,
        mdd_level="NORMAL",
        escape_valve_status="INACTIVE",
        has_long_stopout_today=False,
        daily_active_trades=0,
        w_positive=True,
        d3_positive=True,
        d_positive=True,
        daily_close=101.0,
        ema_21=100.0,
        blackout=tier2_blackout(events, _utc(now), known),
        today_et=now.date(),
        earnings_date=None,
        near_dte_share=0.1,
    )
    return evaluate_tier2_gate(inputs).allowed


# 事件時間固定 16:00 ET
_AGREEMENT_TIMES = {
    "T-5h": _et(11, 0),
    "T-4h": _et(12, 0),
    "T": _et(16, 0),
    "T+29m": _et(16, 29),
    "T+30m": _et(16, 30),
}


@pytest.mark.parametrize("when", sorted(_AGREEMENT_TIMES))
@pytest.mark.parametrize(
    "name,known",
    [
        ("CPI", True),
        ("Core PCE Price Index", True),
        ("CPI and PCE", True),
        ("FOMC 利率決策", True),
        ("FOMC Minutes CPI", True),
        ("CPI / Nonfarm Payrolls", True),
        ("CPI", False),
    ],
)
def test_tier2_gate_and_silence_gate_agree(name: str, known: bool, when: str) -> None:
    now = _AGREEMENT_TIMES[when]
    events = (_event(name, 16, 0),)
    blackout = tier2_blackout(events, _utc(now), known)
    terms = frozenset() if blackout is None else blackout.exempt_terms
    blackout_reasons = [
        r
        for r in _gate(_tier2_req(terms), now, events=events, known=known).reasons
        if "總經" in r
    ]
    assert _tier2_gate_allows(events, now, known) is (not blackout_reasons)


def test_tier2_blackout_classifies_events() -> None:
    events = (
        _event("美國CPI年率", 14, 0),
        _event("Core PCE Price Index", 14, 0),
        _event("Nonfarm Payrolls", 14, 0),
        _event("GDP", 14, 0),
    )
    blackout = tier2_blackout(events, _utc(_et(12, 0)), True)
    assert blackout is not None
    assert blackout.blocking == ("Nonfarm Payrolls",)
    assert blackout.exempted == ("美國CPI年率", "Core PCE Price Index")
    assert blackout.exempt_terms == frozenset({"CPI", "PCE"})
    assert not blackout.exempt_terms & {ev.name for ev in events}
    assert tier2_blackout(events, _utc(_et(12, 0)), False) is None


# ── Long Call 進場窗例外 ─────────────────────────────────────────────────
_GAP_REASON = "動能斷層期（10:15–11:30 ET）禁止新倉"
_LC_OUTSIDE_REASON = "Long Call 新倉僅限進場窗（10:45–11:15 ET）"


def _lc_req(
    priority: Priority = "P1", kind: SignalKind = "NEW_POSITION"
) -> SignalRequest:
    return _req(priority, kind, channel=LONG_CALL_CHANNEL)


def test_long_call_window_constants_pinned() -> None:
    assert (MOMENTUM_GAP_WINDOW_ET.start, MOMENTUM_GAP_WINDOW_ET.end) == (
        time(10, 15),
        time(11, 30),
    )
    assert (LONG_CALL_ENTRY_ET_WINDOW.start, LONG_CALL_ENTRY_ET_WINDOW.end) == (
        time(10, 45),
        time(11, 15),
    )


@pytest.mark.parametrize(
    ("hms", "allowed"),
    [
        ((10, 44, 59), False),
        ((10, 45, 0), True),
        ((11, 14, 59), True),
        ((11, 15, 0), False),
    ],
)
def test_long_call_window_edges(hms: tuple[int, int, int], allowed: bool) -> None:
    hh, mm, ss = hms
    d = _gate(_lc_req(), datetime(2026, 12, 1, hh, mm, ss, tzinfo=ET_TZ))
    assert d.allowed is allowed
    assert d.reasons == (() if allowed else (_LC_OUTSIDE_REASON, _GAP_REASON))


@pytest.mark.parametrize(
    "now",
    [
        datetime(2026, 12, 2, 23, 45, tzinfo=TW_TZ),  # 冬令
        datetime(2026, 7, 8, 22, 45, tzinfo=TW_TZ),  # 夏令
    ],
)
def test_long_call_window_winter_and_summer(now: datetime) -> None:
    assert _gate(_lc_req(), now).allowed
    before = _gate(_lc_req(), now - timedelta(seconds=1))
    assert not before.allowed
    assert _GAP_REASON in before.reasons


@pytest.mark.parametrize(
    "request_",
    [
        _req(channel="CH1"),
        _req(channel="TIER2"),
        _lc_req(kind="ADD_POSITION"),
        _lc_req(priority="P2"),
    ],
)
def test_long_call_exemption_is_narrow(request_: SignalRequest) -> None:
    d = _gate(request_, _et(11, 0))
    assert not d.allowed
    assert d.reasons == (_GAP_REASON,)


@pytest.mark.parametrize("priority", ["P0", "P1", "P2"])
def test_long_call_new_position_blocked_outside_window(priority: Priority) -> None:
    d = _gate(_lc_req(priority), _et(13, 0))
    assert not d.allowed
    assert d.reasons == (_LC_OUTSIDE_REASON,)


@pytest.mark.parametrize(
    ("daily", "expected"),
    [
        (DailyCounters(0, True), "今日多單已停損"),
        (DailyCounters(0, False, mdd_red_lockout=True), "MDD 紅燈鎖定"),
        (DailyCounters(0, False, escape_valve_block="逃生閥封鎖"), "逃生閥封鎖"),
        (DailyCounters(3, False, cash_scenario="B"), "筆熔斷"),
        (DailyCounters(1, False, cash_scenario="A"), "額度保留給通道 4"),
    ],
)
def test_long_call_window_keeps_daily_locks(
    daily: DailyCounters, expected: str
) -> None:
    d = _gate(_lc_req(), _et(11, 0), daily=daily)
    assert not d.allowed
    assert any(expected in r for r in d.reasons)


def test_long_call_window_keeps_macro_half_day_and_cooldown() -> None:
    now = _et(11, 0)
    events = (MacroEvent("ISM 製造業", _utc(_et(11, 0)), "US"),)
    macro = _gate(_lc_req(), now, events=events)
    assert not macro.allowed
    assert any("黑窗" in r for r in macro.reasons)

    half = _gate(_lc_req(), now, session=HALF)
    assert not half.allowed
    assert any("半日市" in r for r in half.reasons)

    cd = CooldownRecord(rank=signal_rank("P1", None), until_utc=now + timedelta(1))
    cooled = _gate(_lc_req(), now, cooldown=cd)
    assert not cooled.allowed
    assert any("冷卻期內" in r for r in cooled.reasons)
