"""P2 觀察卡：盤中 STO 暫定封頂警示與 Gamma Flip 前哨卡（僅觀察、不計額度）。"""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cogs.trading import push_engine_dry_run as mod
from database.push_engine_state import CooldownEntry
from market_analysis.push_engine.card_payload import (
    CardRefused,
    build_preflip_watch_card,
)
from market_analysis.push_engine.common import MomentumSnapshot
from market_analysis.push_engine.entry_geometry import PreFlipHit
from market_analysis.push_engine.router import RegimeDecision
from market_analysis.push_engine.sto_cap import (
    StoCapRecord,
    StoCapStatus,
    create_intraday_sto_cap,
)
from services.push_engine_ch1_inputs import Ch1MarketSnapshot
from tests.unit.test_push_engine_dry_run import Harness, at, h
from tests.unit.test_push_engine_dry_run_ch1 import N, WED, Ch1Harness, c, snapshot

__all__ = ["Harness", "c", "h"]

TODAY = WED.isoformat()
YESTERDAY = "2026-12-01"


def _regime(allow_ch4: bool = True) -> RegimeDecision:
    return RegimeDecision(
        regime="A",
        spx_buffer_pct=1.0,
        unlock_full_cc=False,
        allow_channel1=True,
        allow_channel2=False,
        allow_channel3=False,
        allow_minus3x=False,
        allow_inverse_etf=False,
        minus1x_band_pct=None,
        reasons=(),
        allow_channel4=allow_ch4,
    )


def _cap(detected: str = TODAY, dte: int = 16) -> StoCapRecord:
    return create_intraday_sto_cap("NVDA", "2026-12-18", 112.0, dte, 900, 800, detected)


def _snap(now: datetime, **kw: Any) -> Ch1MarketSnapshot:
    return snapshot("NVDA", now, **kw)


def _flip_snap(now: datetime, *, spot: float, flip: float, d: float) -> Any:
    return _snap(now, spot=spot, stock_gamma_flip=flip, momentum=MomentumSnapshot(d=d))


async def _tick(c: Ch1Harness, now: datetime) -> Any:
    cog = c.base.new_cog()
    session = await cog._load_session(now.date())
    assert session is not None
    tick = mod._Tick(now_et=now, trade_date=now.date(), session=session)
    return cog, tick


def _notify_keys(c: Ch1Harness) -> list[str]:
    return [x.kwargs["dedup_key"] for x in c.base.mocks["notify"].await_args_list]


# ── 建構器 ───────────────────────────────────────────────────────────
def test_preflip_builder_exact_title_and_lines() -> None:
    now = at(WED, 11, 45)
    card = build_preflip_watch_card(
        "nvda", PreFlipHit(dist_pct=1.0, d_momentum=25.0), 100.0, 101.0, now
    )
    assert card.title == "[P2 蓄力強勢股觀察] NVDA"
    assert card.lines == (
        "現價 $100.00 位於有效 Gamma Flip $101.00 下方 1.00%（< 1.5%）",
        "日線動能 D = +25.0（> +20）",
        "供通道 4 路徑 B 追蹤：站上 Flip 且 65m > 0、15m > 0、"
        "現價 ≥ Session VWAP 後，依通道 4 既有閘門評估",
        "僅觀察排序，不放寬任何進場或停損門檻，不下單",
    )


@pytest.mark.parametrize(
    ("spot", "flip"),
    [(100.0, math.nan), (math.nan, 101.0), (100.0, math.inf)],
)
def test_preflip_builder_refuses_non_finite(spot: float, flip: float) -> None:
    with pytest.raises(CardRefused):
        build_preflip_watch_card(
            "NVDA", PreFlipHit(1.0, 25.0), spot, flip, at(WED, 11, 45)
        )


# ── STO ──────────────────────────────────────────────────────────────
async def _emit_sto(c: Ch1Harness, rec: StoCapRecord) -> None:
    now = at(WED, 11, 45)
    cog, tick = await _tick(c, now)
    await cog._ch1._emit_sto_cap_cards(
        tick, "NVDA", [1, 2], _regime(), _snap(now, sto_cap_records=(rec,))
    )


async def test_sto_provisional_today_emits_one_p2_per_user(c: Ch1Harness) -> None:
    rec = _cap()
    await _emit_sto(c, rec)
    calls = c.base.mocks["notify"].await_args_list
    assert len(calls) == 2
    assert [x.args[1] for x in calls] == [1, 2]
    assert all(x.args[2] == "push_engine_p2_watch" for x in calls)
    assert _notify_keys(c) == [
        f"push_live_sto_p2_{uid}_NVDA_2026-12-18_112_{TODAY}" for uid in (1, 2)
    ]


async def test_sto_card_title_in_logged_payload(c: Ch1Harness) -> None:
    await _emit_sto(c, _cap())
    rows = c.ch1_rows()
    titles = {r["payload"]["card"]["title"] for r in rows if r["channel"] == "STO_CAP"}
    assert titles == {"[P2 盤中 STO 暫時壓制警示] NVDA"}


async def test_sto_record_detected_yesterday_emits_nothing(c: Ch1Harness) -> None:
    await _emit_sto(c, _cap(detected=YESTERDAY))
    c.base.mocks["notify"].assert_not_awaited()


@pytest.mark.parametrize("status", ["PENDING_NEXT_DAY_OI", "CONFIRMED_HARD_CAP"])
async def test_sto_other_statuses_emit_nothing(
    c: Ch1Harness, status: StoCapStatus
) -> None:
    await _emit_sto(c, replace(_cap(), status=status))
    c.base.mocks["notify"].assert_not_awaited()


async def test_sto_weekly_pin_noise_emits_nothing(c: Ch1Harness) -> None:
    rec = _cap(dte=2)
    assert rec.status == "WEEKLY_PIN_NOISE"
    await _emit_sto(c, rec)
    c.base.mocks["notify"].assert_not_awaited()


@pytest.mark.parametrize("dte", [3, 4])
async def test_sto_intraweek_pressure_emits_nothing(c: Ch1Harness, dte: int) -> None:
    rec = _cap(dte=dte)
    assert rec.status == "INTRAWEEK_PRESSURE"
    await _emit_sto(c, rec)
    c.base.mocks["notify"].assert_not_awaited()


async def test_sto_card_not_regated_after_cooldown_same_day(c: Ch1Harness) -> None:
    rec = _cap()
    first = await _tick(c, at(WED, 11, 45))
    cog, tick = first
    snap = _snap(at(WED, 11, 45), sto_cap_records=(rec,))
    await cog._ch1._emit_sto_cap_cards(tick, "NVDA", [1], _regime(), snap)
    assert len(_notify_keys(c)) == 1
    rows_before = len(c.ch1_rows())
    later = at(WED, 13, 5)  # 逾 60 分鐘冷卻
    _, tick2 = await _tick(c, later)
    await cog._ch1._emit_sto_cap_cards(
        tick2, "NVDA", [1], _regime(), _snap(later, sto_cap_records=(rec,))
    )
    assert len(_notify_keys(c)) == 1
    assert len(c.ch1_rows()) == rows_before


async def test_sto_cap_cooldown_is_per_strike(c: Ch1Harness) -> None:
    rec_a = _cap()
    rec_b = create_intraday_sto_cap("NVDA", "2026-12-18", 115.0, 16, 900, 800, TODAY)
    now = at(WED, 11, 45)
    cog, tick = await _tick(c, now)
    snap = _snap(now, sto_cap_records=(rec_a, rec_b))
    await cog._ch1._emit_sto_cap_cards(tick, "NVDA", [1], _regime(), snap)
    # 同標的不同履約價各自出一張 P2 卡（冷卻鍵含到期日與履約價）
    assert len(_notify_keys(c)) == 2
    keys = [x.args[2] for x in c.base.mocks["set_cooldown"].await_args_list]
    assert keys == ["NVDA|STO_CAP|2026-12-18|112", "NVDA|STO_CAP|2026-12-18|115"]
    # 同一履約價仍被自己的冷卻擋下；另一履約價不受影響
    c.base.cooldowns[keys[0]] = CooldownEntry(
        keys[0], 10, now.astimezone(timezone.utc) + timedelta(minutes=30)
    )
    cog._ch1._sto_cap_card_sent.clear()
    await cog._ch1._emit_sto_cap_cards(tick, "NVDA", [1], _regime(), snap)
    assert len(_notify_keys(c)) == 3
    assert _notify_keys(c)[-1].endswith("_115_" + TODAY)


async def test_sto_emit_failure_does_not_skip_ch1_evaluation(c: Ch1Harness) -> None:
    now = at(WED, 11, 45)
    cog, tick = await _tick(c, now)
    snap = _snap(now, sto_cap_records=(_cap(),))
    ch1_user = AsyncMock()
    with (
        patch.object(
            cog._ch1, "_emit_sto_cap_cards", AsyncMock(side_effect=RuntimeError("x"))
        ),
        patch.object(cog._ch1, "_ch1_user", ch1_user),
        patch.object(
            cog._ch1,
            "_persist_intraday_sto_caps",
            AsyncMock(return_value=snap.sto_cap_records),
        ),
        patch(f"{N}._load_uoa_cache", AsyncMock(return_value=None)),
        patch(
            "services.calendar_service.calendar_service.lookup_next_earnings_date_strict",
            AsyncMock(return_value=None),
        ),
    ):
        await cog._ch1._ch1_symbol(
            tick, "NVDA", [1], _regime(), snap, cast(Any, MagicMock())
        )
    ch1_user.assert_awaited_once()


# ── 前哨 ─────────────────────────────────────────────────────────────
async def _emit_flip(
    c: Ch1Harness,
    now: datetime,
    *,
    spot: float = 100.0,
    flip: float = 101.0,
    d: float = 25.0,
    allow_ch4: bool = True,
    cog_tick: Any = None,
) -> Any:
    cog, tick = cog_tick or await _tick(c, now)
    await cog._ch1._emit_preflip_cards(
        tick,
        "NVDA",
        [1],
        _regime(allow_ch4),
        _flip_snap(now, spot=spot, flip=flip, d=d),
    )
    return cog, tick


async def test_preflip_hit_emits_one_card(c: Ch1Harness) -> None:
    await _emit_flip(c, at(WED, 11, 45))
    assert _notify_keys(c) == [f"push_live_preflip_p2_1_NVDA_{TODAY}"]
    call = c.base.mocks["notify"].await_args
    assert call.args[2] == "push_engine_p2_watch"
    row = [r for r in c.ch1_rows() if r["channel"] == "PRE_FLIP"][0]
    assert row["payload"]["card"]["title"] == "[P2 蓄力強勢股觀察] NVDA"


async def test_preflip_distance_exactly_1_5_pct_emits_nothing(c: Ch1Harness) -> None:
    await _emit_flip(c, at(WED, 11, 45), spot=100.0, flip=101.5)
    c.base.mocks["notify"].assert_not_awaited()


async def test_preflip_momentum_exactly_20_emits_nothing(c: Ch1Harness) -> None:
    await _emit_flip(c, at(WED, 11, 45), d=20.0)
    c.base.mocks["notify"].assert_not_awaited()


async def test_preflip_requires_allow_channel4(c: Ch1Harness) -> None:
    await _emit_flip(c, at(WED, 11, 45), allow_ch4=False)
    c.base.mocks["notify"].assert_not_awaited()


@pytest.mark.parametrize(
    ("spot", "flip", "d"),
    [
        (math.nan, 101.0, 25.0),
        (None, 101.0, 25.0),
        (100.0, math.nan, 25.0),
        (100.0, None, 25.0),
        (100.0, 101.0, None),
        (100.0, 101.0, math.nan),
    ],
)
async def test_preflip_non_finite_or_missing_inputs_emit_nothing(
    c: Ch1Harness, spot: float | None, flip: float | None, d: float | None
) -> None:
    now = at(WED, 11, 45)
    cog, tick = await _tick(c, now)
    snap = _snap(now, spot=spot, stock_gamma_flip=flip, momentum=MomentumSnapshot(d=d))
    await cog._ch1._emit_preflip_cards(tick, "NVDA", [1], _regime(), snap)
    c.base.mocks["notify"].assert_not_awaited()


async def test_preflip_second_tick_same_day_emits_nothing(c: Ch1Harness) -> None:
    first = await _emit_flip(c, at(WED, 11, 45))
    await _emit_flip(c, at(WED, 12, 0), cog_tick=first)
    assert len(_notify_keys(c)) == 1


async def test_preflip_silenced_not_cached_then_sent_after_window(
    c: Ch1Harness,
) -> None:
    cog_tick = await _emit_flip(c, at(WED, 10, 0))
    c.base.mocks["notify"].assert_not_awaited()
    assert len(cog_tick[0]._ch1._preflip_card_sent) == 0
    cog, _ = cog_tick
    late = at(WED, 11, 35)
    _, tick = await _tick(c, late)
    await cog._ch1._emit_preflip_cards(
        tick, "NVDA", [1], _regime(), _flip_snap(late, spot=100.0, flip=101.0, d=25.0)
    )
    assert _notify_keys(c) == [f"push_live_preflip_p2_1_NVDA_{TODAY}"]
