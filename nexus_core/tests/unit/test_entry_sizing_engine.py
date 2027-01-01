"""單元測試：四個通道 P1 進場卡套用三取小股數與日線停損的接線。"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import patch

import pytest

from cogs.trading import push_engine_ch1 as ch1
from cogs.trading import push_engine_dry_run as mod
from database import push_engine_state as push_state
from market_analysis.index_microstructure import MarketRegimeInputs
from market_analysis.push_engine.channel1_right_side import (
    evaluate_channel1 as real_evaluate_channel1,
)
from market_analysis.push_engine.channel2_stage0 import (
    evaluate_channel2 as real_evaluate_channel2,
)
from market_analysis.push_engine.channel3_rs_leader import (
    evaluate_channel3 as real_evaluate_channel3,
)
from market_analysis.push_engine.channel4_catalyst_rebound import (
    evaluate_channel4 as real_evaluate_channel4,
)
from market_analysis.push_engine.common import EntryEvaluation
from market_analysis.push_engine.entry_sizing import EntrySizingInputs
from market_analysis.regime_profile import (
    REGIME_PROFILE_AGGRESSIVE,
    REGIME_PROFILE_CONSERVATIVE,
    RegimeRiskProfile,
)
from tests.unit.test_push_engine_ch2_ch3_wiring import (
    _ch2_snapshot,
    _ch3_entry_snapshot,
)
from tests.unit.test_push_engine_dry_run import (
    INPUTS_B,
    INPUTS_C,
    at,
    h,
    stock_row,
)
from tests.unit.test_push_engine_dry_run_ch1 import (
    RETEST_PLAN,
    WED,
    Ch1Harness,
    N,
    c,
    evaluation,
    run,
    snapshot,
)
from tests.unit.test_push_engine_ch4_pathc_wiring import _fields as _path_c_fields
from tests.unit.test_push_engine_ch4_pathc_wiring import _path_c_entry
from tests.unit.test_push_engine_entry_card_ledger import _ch4_snapshot_fields

__all__ = ["c", "h"]

CHANNELS = ("CH1", "STAGE0", "RS_LEADER", "CH4")
_EVENTS = {
    "CH1": ch1.EVENT_CH1,
    "STAGE0": ch1.EVENT_CH2,
    "RS_LEADER": ch1.EVENT_CH3,
    "CH4": ch1.EVENT_CH4,
}


@pytest.fixture(autouse=True)
def ch3_enabled() -> Any:
    """RS 龍頭零股新倉預設停用；本模組驗證出卡接線，一律開啟。"""
    with patch.object(ch1, "CH3_NEW_ENTRIES_ENABLED", True):
        yield


@dataclass
class Sent:
    """一次執行的結果：評估器原始值、日誌列與同輪 tick。"""

    evaluator: EntryEvaluation
    rows: list[dict[str, Any]]
    tick: Any


async def _send(
    c: Ch1Harness, channel: str, *, mdd: Optional[str] = None, **fields: Any
) -> Sent:
    """以指定通道跑一輪，回傳評估器結果與該通道的日誌列。"""
    captured: list[EntryEvaluation] = []
    ticks: list[Any] = []

    def _spy(real: Callable[..., EntryEvaluation]) -> Callable[..., EntryEvaluation]:
        def _inner(*args: Any, **kwargs: Any) -> EntryEvaluation:
            result = real(*args, **kwargs)
            captured.append(result)
            return result

        return _inner

    builders: dict[str, Callable[[str, datetime], Any]] = {
        "CH1": lambda s, now: snapshot(s, now, intraday_low=97.5),
        "STAGE0": _ch2_snapshot,
        "RS_LEADER": _ch3_entry_snapshot,
        "CH4": lambda s, now: snapshot(s, now, **_ch4_snapshot_fields()),
    }

    async def _load(sym: str, now: datetime, **kw: Any) -> Any:
        return replace(builders[channel](sym, now), **fields)

    when = (15, 25) if channel == "STAGE0" else (11, 45)
    if channel in ("STAGE0", "RS_LEADER"):
        c.base.inputs = INPUTS_B
    if channel == "CH4":
        c.non_boxx_equity = 0.0
    if channel == "CH1":
        c.result = evaluation("ENTRY", entry_kind="STANDARD")

    original_send = ch1.Ch1DryRunPhases._send_entry_card

    async def _capture_tick(self: Any, tick: Any, *args: Any, **kwargs: Any) -> Any:
        ticks.append(tick)
        return await original_send(self, tick, *args, **kwargs)

    patches: list[Any] = [
        patch(f"{N}.load_ch1_market_snapshot", side_effect=_load),
        patch.object(ch1.Ch1DryRunPhases, "_send_entry_card", _capture_tick),
    ]
    if channel == "STAGE0":
        patches.append(
            patch(f"{N}.evaluate_channel2", side_effect=_spy(real_evaluate_channel2))
        )
    if channel == "RS_LEADER":
        patches.append(
            patch(f"{N}.evaluate_channel3", side_effect=_spy(real_evaluate_channel3))
        )
    if channel == "CH4":
        patches.append(
            patch(f"{N}.evaluate_channel1", side_effect=real_evaluate_channel1)
        )
        patches.append(
            patch(f"{N}.evaluate_channel4", side_effect=_spy(real_evaluate_channel4))
        )
    if mdd is not None:
        patches.append(
            patch(
                "services.mdd_guard_service.get_effective_mdd_view",
                return_value=type("V", (), {"state": mdd})(),
            )
        )
    for p in patches:
        p.start()
    try:
        await run(c, WED, *when)
    finally:
        for p in reversed(patches):
            p.stop()
    ev = c.result if channel == "CH1" else captured[-1]
    return Sent(ev, c.base.log_entries(_EVENTS[channel]), ticks[-1] if ticks else None)


def _card(c: Ch1Harness) -> push_state.EntryCard:
    c.record_entry_card.assert_awaited_once()
    call = c.record_entry_card.await_args
    assert call is not None
    card: push_state.EntryCard = call.args[2]
    return card


def _assert_no_count_above(card: dict[str, Any], shares: int) -> None:
    """卡片任何一項提及的股數不得高於建議股數（籌資賣單與 CC 鎖定股除外）。"""
    for item in card["items"]:
        text = re.sub(r"賣出 \w+ \d+ 股", "", item)
        text = re.sub(r"（CC 鎖定或鎖定狀態未知：[^）]*）", "", text)
        counts = re.findall(r"(\d+)\s*股(?!數)|股數\s*(\d+)", text)
        for count in (int(a or b) for a, b in counts):
            assert count <= shares, item


def _assert_refused(c: Ch1Harness, sent: Sent, reason: str) -> None:
    c.base.mocks["notify"].assert_not_awaited()
    c.record_funding.assert_not_awaited()
    c.record_entry_card.assert_not_awaited()
    assert sent.tick is None
    reasons = [r for row in sent.rows for r in row["reasons"]]
    assert any(reason in r for r in reasons), reasons
    assert all("card" not in row["payload"] for row in sent.rows)


# ── 各落點帶同一組數值 ──────────────────────────────────────────────
@pytest.mark.parametrize("channel", CHANNELS)
async def test_sized_values_shared_by_every_consumer(
    c: Ch1Harness, channel: str
) -> None:
    sent = await _send(c, channel)
    assert sent.rows[-1]["verdict"] == "WOULD_PUSH"
    card = sent.rows[-1]["payload"]["card"]
    ledger = _card(c)
    shares = ledger.target_shares
    assert shares is not None
    assert ledger.stop_price is not None and ledger.entry_price is not None
    assert f"買入 {shares} 股" in card["items"][0]
    assert f" {shares} 股 @ " in card["items"][1]
    assert f"${ledger.stop_price:,.2f}" in card["items"][2]
    assert f"建議股數 {shares}（瓶頸：" in card["items"][3]
    bottleneck = card["items"][3].split("瓶頸：")[1]
    assert bottleneck.startswith("原通道股數") or "% NAV" in bottleneck
    _assert_no_count_above(card, shares)
    candidates = sent.rows[-1]["payload"]["diagnostics"]["sizing_candidates"]
    assert min(candidates.values()) == shares

    c.record_funding.assert_awaited_once()
    assert c.record_funding.await_args is not None
    orders = c.record_funding.await_args.args[3]
    assert [o.shares for o in orders if o.symbol == "NVDA"] == [shares]

    nav_pct = shares * ledger.entry_price / c.nav * 100.0
    if channel == "CH1":
        assert sent.tick.ch1_slots_reserved == {1: 1}
    if channel == "STAGE0":
        assert sent.tick.stage0_reserved[1] == [("NVDA", pytest.approx(nav_pct))]
    if channel == "RS_LEADER":
        assert sent.tick.rs_leader_reserved[1] == ("NVDA", pytest.approx(nav_pct))
    if channel in ("STAGE0", "RS_LEADER"):
        loss = (ledger.entry_price - ledger.stop_price) * shares / c.nav * 100.0
        assert sent.tick.regime_b_stop_loss_reserved[1] == [pytest.approx(loss)]

    rr = sent.rows[-1]["payload"]["diagnostics"]["rr"]
    if rr is not None:
        assert f"R/R = {rr:.2f} : 1" in card["items"][3]


@pytest.mark.parametrize("atr", [0.2, 1000.0], ids=["tight", "wide"])
@pytest.mark.parametrize(
    ("channel", "mdd"),
    [(ch, None) for ch in CHANNELS] + [("CH1", "YELLOW_COOLDOWN")],
)
async def test_never_more_shares_nor_looser_stop(
    c: Ch1Harness, channel: str, mdd: Optional[str], atr: float
) -> None:
    c.sizing_inputs = EntrySizingInputs(atr, 0.01, False)
    sent = await _send(c, channel, mdd=mdd)
    ledger = _card(c)
    ev = sent.evaluator
    assert ledger.target_shares is not None and ledger.stop_price is not None
    assert ev.stop_price is not None
    assert 0 < ledger.target_shares <= ev.target_shares
    _assert_no_count_above(sent.rows[-1]["payload"]["card"], ledger.target_shares)
    if mdd is not None:
        assert ledger.target_shares <= 15
    assert ledger.stop_price >= ev.stop_price
    assert ledger.stop_price < (ledger.entry_price or 0.0)


async def test_tight_daily_stop_labels_basis_and_rewrites_ch4_texts(
    c: Ch1Harness,
) -> None:
    c.sizing_inputs = EntrySizingInputs(0.2, 0.01, False)
    sent = await _send(c, "CH4")
    ledger = _card(c)
    assert ledger.stop_price == 97.5  # 最小寬度 2.5%
    assert sent.evaluator.stop_price is not None
    assert sent.evaluator.stop_price < 97.5
    row = sent.rows[-1]
    assert "日線停損" in row["payload"]["card"]["items"][2]
    shares = ledger.target_shares
    assert shares is not None and shares < sent.evaluator.target_shares
    for text in row["reasons"]:
        assert f"{sent.evaluator.target_shares} 股" not in text


async def test_ch4_card_shows_one_consistent_nominal_limit(c: Ch1Harness) -> None:
    sent = await _send(c, "CH4")
    card = sent.rows[-1]["payload"]["card"]
    assert "通道 4（<= 4.0%／T+3）" in card["items"][0]
    assert "6.0%" not in card["items"][0]
    assert "上限 <= 0.30% NAV" in card["items"][3]


@pytest.mark.parametrize(
    ("profile", "old_stage1"),
    [(REGIME_PROFILE_CONSERVATIVE, 15), (REGIME_PROFILE_AGGRESSIVE, 20)],
    ids=["conservative", "aggressive"],
)
async def test_yellow_label_never_above_sized_count(
    c: Ch1Harness, profile: RegimeRiskProfile, old_stage1: int
) -> None:
    assert profile.ch1_yellow_stage1_shares == old_stage1
    c.sizing_inputs = replace(c.sizing_inputs, is_quad_witching=True)
    # 基準組的百股上限使單靠首批上限降不到 15 股以下，改以高於現價的進場價定股
    aggressive = profile.name == "AGGRESSIVE"
    spot, entry = (230.0, 230.0) if aggressive else (150.0, 200.0)
    c.result = evaluation(
        "ENTRY",
        entry_kind="STANDARD",
        entry_price=entry,
        stop_price=entry * 0.9,
        target_shares=30,
    )
    c.snapshot_fields = {"spot": spot, "call_wall": entry * 1.1}

    async def _profile(*args: Any, **kwargs: Any) -> RegimeRiskProfile:
        return profile

    with (
        patch.object(mod.PushEngineDryRunCog, "_entry_profile", _profile),
        patch(f"{N}._evaluate_with_profile", return_value=c.result),
        patch(
            "services.mdd_guard_service.get_effective_mdd_view",
            return_value=SimpleNamespace(state="YELLOW_COOLDOWN"),
        ),
    ):
        await run(c, WED, 11, 45)
    assert "card" in c.ch1_rows()[-1]["payload"], c.ch1_rows()[-1]["reasons"]
    card = c.ch1_rows()[-1]["payload"]["card"]
    shares = _card(c).target_shares
    assert shares is not None and shares < old_stage1
    assert f"首段 {shares} 股" in card["items"][4]
    _assert_no_count_above(card, shares)


async def test_retest_live_rr_follows_sized_stop(c: Ch1Harness) -> None:
    c.sizing_inputs = EntrySizingInputs(0.2, 0.01, False)
    plan = replace(RETEST_PLAN, in_zone=True, live_rr=3.0)
    c.result = evaluation(
        "ENTRY",
        entry_kind="RETEST",
        retest=plan,
        stop_price=96.0,
        risk_per_share=4.0,
        reward_per_share=12.0,
        rr=3.0,
    )
    await run(c, WED, 11, 45)
    diag = c.ch1_rows()[-1]["payload"]["diagnostics"]
    assert diag["rr"] == pytest.approx(6.0)
    assert diag["retest"]["live_rr"] == diag["rr"]
    assert diag["retest"]["evaluator_live_rr"] == 3.0


async def test_ch4_log_labels_channel_level_limits(c: Ch1Harness) -> None:
    c.base.inputs = MarketRegimeInputs("B", 18.0, 0.95, 490.0, 500.0, 0.0)
    sent = await _send(c, "CH4")
    reasons = [r for r in sent.rows[-1]["reasons"] if "名目" in r and "≤" in r]
    assert reasons
    assert all(r.startswith("［通道層級上限］") for r in reasons)


async def test_ch4_path_c_card_is_sized(c: Ch1Harness) -> None:
    c.non_boxx_equity = 0.0
    c.snapshot_fields = _path_c_fields(500.0)
    ev = _path_c_entry("NVDA", 500.0)
    with (
        patch(f"{N}.evaluate_channel1", side_effect=real_evaluate_channel1),
        patch(f"{N}.evaluate_channel4_path_c", return_value=ev),
    ):
        await run(c, WED, 11, 45)
    card = c.base.log_entries(ch1.EVENT_CH4)[-1]["payload"]["card"]
    ledger = _card(c)
    assert ledger.ch4_path == "C"
    assert ledger.target_shares == 8  # 4% × 100000 ÷ 500
    assert ledger.stop_price == 485.0
    assert "買入 8 股" in card["items"][0]
    _assert_no_count_above(card, 8)


async def test_ch3_stop_wider_than_max_is_truncated(c: Ch1Harness) -> None:
    sent = await _send(c, "RS_LEADER", atr_15m=4.9)
    ev = sent.evaluator
    assert ev.stop_price is not None and ev.entry_price is not None
    assert ev.stop_price < ev.entry_price * 0.915
    ledger = _card(c)
    assert ledger.stop_price == 95.16  # 104 × 0.915
    assert "日線停損" in sent.rows[-1]["payload"]["card"]["items"][2]


@pytest.mark.parametrize("channel", ["STAGE0", "RS_LEADER", "CH4"])
async def test_unknown_nav_refuses_other_channels(c: Ch1Harness, channel: str) -> None:
    real = ch1.size_entry

    def _no_nav(**kwargs: Any) -> Any:
        return real(**{**kwargs, "nav": None})

    with patch(f"{N}.size_entry", side_effect=_no_nav):
        sent = await _send(c, channel)
    _assert_refused(c, sent, "NAV")


@pytest.mark.parametrize("channel", ["STAGE0", "RS_LEADER", "CH4"])
async def test_unknown_account_nav_sends_nothing(c: Ch1Harness, channel: str) -> None:
    c.nav = float("nan")
    with contextlib.suppress(IndexError):
        await _send(c, channel)
    c.base.mocks["notify"].assert_not_awaited()
    c.record_funding.assert_not_awaited()
    c.record_entry_card.assert_not_awaited()


async def test_rs_leader_regime_b_limited_to_halved_batch(c: Ch1Harness) -> None:
    await _send(c, "RS_LEADER")
    card = _card(c)
    assert card.target_shares == 24  # 2.5% × 100000 ÷ 104


async def test_quad_witching_halves_batch_in_regime_a(c: Ch1Harness) -> None:
    c.sizing_inputs = replace(c.sizing_inputs, is_quad_witching=True)
    sent = await _send(c, "CH4")
    assert _card(c).target_shares == 25  # 2.5% × 100000 ÷ 100
    assert "半額：四巫日" in sent.rows[-1]["payload"]["card"]["items"][3]


async def test_capital_check_never_suggests_above_sized_count(c: Ch1Harness) -> None:
    c.sizing_inputs = replace(c.sizing_inputs, is_quad_witching=True)
    c.boxx_price = 115.0
    c.result = evaluation("ENTRY", entry_kind="STANDARD", target_shares=30)
    from market_analysis.push_engine import capital_guard

    seen: list[Optional[int]] = []
    real = capital_guard.evaluate_regime_a_capital

    def _spy(**kwargs: Any) -> Any:
        seen.append(kwargs["max_suggested_shares"])
        return real(**kwargs)

    with patch(f"{N}.evaluate_regime_a_capital", side_effect=_spy):
        await run(c, WED, 11, 45)
    assert seen == [_card(c).target_shares]


# ── 拒絕出卡 ────────────────────────────────────────────────────────
@pytest.mark.parametrize("channel", ["CH1", "RS_LEADER", "CH4"])
@pytest.mark.parametrize(
    "inputs",
    [
        EntrySizingInputs(None, 0.01, False),
        EntrySizingInputs(1.0, None, False),
        EntrySizingInputs(1.0, 500.0, False),
    ],
    ids=["no_atr", "no_low", "low_above_entry"],
)
async def test_missing_daily_data_refuses(
    c: Ch1Harness, channel: str, inputs: EntrySizingInputs
) -> None:
    c.sizing_inputs = inputs
    sent = await _send(c, channel)
    _assert_refused(c, sent, "停損價無法計算")


async def test_stage0_sends_without_daily_data(c: Ch1Harness) -> None:
    c.sizing_inputs = EntrySizingInputs(None, None, False)
    sent = await _send(c, "STAGE0")
    assert sent.rows[-1]["verdict"] == "WOULD_PUSH"
    assert c.sizing_calls == [("NVDA", date(2026, 12, 2), False)]
    assert _card(c).stop_price == sent.evaluator.stop_price


@pytest.mark.parametrize("channel", CHANNELS)
async def test_loader_timeout_refuses(c: Ch1Harness, channel: str) -> None:
    c.sizing_error = TimeoutError()
    sent = await _send(c, channel)
    _assert_refused(c, sent, "股數資料讀取逾時")


async def test_unknown_nav_refuses(c: Ch1Harness) -> None:
    c.nav = float("nan")
    sent = await _send(c, "CH1")
    _assert_refused(c, sent, "NAV")


@pytest.mark.parametrize("channel", CHANNELS)
async def test_sized_below_one_share_refuses(c: Ch1Harness, channel: str) -> None:
    real = ch1.size_entry

    def _no_room(**kwargs: Any) -> Any:
        return real(**{**kwargs, "held_qty": 1e9})

    with patch(f"{N}.size_entry", side_effect=_no_room):
        sent = await _send(c, channel)
    _assert_refused(c, sent, "不足 1 股")


@pytest.mark.parametrize("channel", CHANNELS)
async def test_unfundable_legacy_count_stays_refused(
    c: Ch1Harness, channel: str
) -> None:
    real = ch1.fund_entry
    c.sizing_inputs = replace(c.sizing_inputs, is_quad_witching=True)
    amounts: list[float] = []

    def _fund(allocation: Any, account: Any, buy_usd: float, **kwargs: Any) -> Any:
        amounts.append(buy_usd)
        # 僅首次（原通道股數）籌資失敗；較小的股數仍可籌資
        plan = real(allocation, account, buy_usd, **kwargs)
        if buy_usd == amounts[0]:
            return replace(plan, ok=False, reasons=("原股數籌資不足",))
        return plan

    with patch(f"{N}.fund_entry", side_effect=_fund):
        sent = await _send(c, channel)
    _assert_refused(c, sent, "原股數籌資不足")


@pytest.mark.parametrize(
    ("held", "reason"),
    [(5.0, "通道 4 禁止重複建倉"), (None, "實際持倉未知")],
)
async def test_ch4_refuses_held_or_unknown_holding(
    c: Ch1Harness, held: Optional[float], reason: str
) -> None:
    c.base.inputs = INPUTS_B
    c.non_boxx_equity = 0.0
    c.held = held
    c.snapshot_fields = _ch4_snapshot_fields()
    cog = c.base.new_cog()
    tick = ch1_tick()
    tick.regime_decision = await cog._live_regime(tick)
    snap = await c._load("NVDA", tick.now_et)
    pin = ch1._classify_pin(snap, tick, 100.0)
    ev = evaluation("ENTRY", channel="CH4", stage=None, symbol="NVDA")
    with patch(f"{N}.evaluate_channel4", return_value=ev):
        await cog._ch1._ch4_entry_eval(
            tick,
            1,
            "NVDA",
            snap,
            pin,
            None,
            replace(tick.regime_decision, allow_channel4=True),
            100.0,
            [],
            ch1.REGIME_PROFILE_CONSERVATIVE,
        )
    sent = Sent(ev, c.base.log_entries(ch1.EVENT_CH4), None)
    _assert_refused(c, sent, reason)


def ch1_tick() -> Any:
    from datetime import time

    from cogs.trading.push_engine_dry_run import _Tick
    from market_analysis.push_engine.silence_gate import SessionContext

    return _Tick(
        now_et=at(WED, 11, 45),
        trade_date=WED,
        session=SessionContext(True, time(9, 30), time(16, 0)),
    )


async def test_exit_card_still_sent_when_loader_raises(c: Ch1Harness) -> None:
    c.sizing_error = RuntimeError("boom")
    c.result = evaluation("ENTRY", entry_kind="STANDARD")
    c.base.user_ids = [1]
    c.base.holdings[1] = [stock_row("AAPL", 150.0)]
    c.base.portfolio[1] = []
    cog = c.base.new_cog()
    await cog.run_tick(at(WED, 11, 45))
    assert c.ch1_rows()[0]["reasons"] == ["股數資料讀取失敗（fail-closed）"]
    c.base.inputs = INPUTS_C
    await cog.run_tick(at(WED, 11, 50))
    exits = c.base.log_entries("EXIT")
    assert [(r["priority"], r["verdict"]) for r in exits] == [("P0", "WOULD_PUSH")]
