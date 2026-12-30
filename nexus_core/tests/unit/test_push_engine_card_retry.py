"""+2x ETF 退出卡、體制 C 分派卡、通道 4 移動止盈卡的送達確認與重試。

沿用 `test_push_engine_exit_delivery` 的 `notify` 腳本替身；每張卡以一個 `Card` 描述
三個 tick 時刻、DM 去重鍵、建置方式與「尚未結案」判定。
"""

from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import pytest
from cogs.trading import push_engine_dry_run as mod
from cogs.trading.push_engine_dry_run import PushEngineDryRunCog
from database import push_engine_state as push_state
from market_analysis.hy_oas_throttle import TIER_CAUTION
from tests.unit.test_hy_oas_push_engine_wiring import _hy_state
from tests.unit.test_push_engine_beat_the_market_wiring import (
    _seed_trailing,
    _trailing_patches,
)
from tests.unit.test_push_engine_dry_run import (
    INPUTS_A,
    INPUTS_C,
    WED,
    Harness,
    M,
    _tick_at,
    at,
    h,
    stock_row,
)
from tests.unit.test_push_engine_exit_delivery import (
    CC_ACTIVE,
    CC_UNKNOWN,
    Script,
    _assert_cc,
    _calls,
    _engine_position,
    _key_store,
    _unreadable,
)

__all__ = ["h"]

D = WED.isoformat()
PLUS2X_KEY = f"push_live_plus2x_exit_1_QLD_{D}"
REGIME_C_KEY = f"push_live_regime_c_1_{D}"
TRAILING_KEY = f"push_live_ch4_trailing_1_AVGO_{D}"

_INTRADAY = (at(WED, 11, 0), at(WED, 11, 5), at(WED, 11, 10))
_POST = (at(WED, 16, 16), at(WED, 16, 21), at(WED, 16, 26))


@contextmanager
def _hy_caution() -> Generator[None, None, None]:
    state = _hy_state(TIER_CAUTION, hy_oas=430.0)
    with patch(f"{M}.get_hy_oas_state", new=AsyncMock(return_value=state)):
        yield


async def _setup_plus2x(h: Harness) -> None:
    h.holdings[1] = [stock_row("QLD", 10.0)]


async def _setup_regime_c(h: Harness) -> None:
    h.inputs = INPUTS_C
    h.holdings[1] = [stock_row("NVDA", 10.0)]


async def _plus2x_open(cog: PushEngineDryRunCog, now: datetime) -> bool:
    return f"{D}:1:QLD" not in cog._plus2x_exit_seen


async def _regime_c_open(cog: PushEngineDryRunCog, now: datetime) -> bool:
    return cog._regime_c_dispatched_date != D


async def _trailing_open(cog: PushEngineDryRunCog, now: datetime) -> bool:
    return not cog._node_done(mod.NODE_CH4_VERIFY, await _tick_at(cog, now))


@dataclass(frozen=True)
class Card:
    name: str
    key: str
    ticks: tuple[datetime, datetime, datetime]
    setup: Callable[[Harness], Any]
    env: Callable[[], AbstractContextManager[None]]
    is_open: Callable[[PushEngineDryRunCog, datetime], Any]


CARDS = (
    Card("plus2x", PLUS2X_KEY, _INTRADAY, _setup_plus2x, _hy_caution, _plus2x_open),
    Card(
        "regime_c",
        REGIME_C_KEY,
        _INTRADAY,
        _setup_regime_c,
        nullcontext,
        _regime_c_open,
    ),
    Card(
        "trailing",
        TRAILING_KEY,
        _POST,
        _seed_trailing,
        _trailing_patches,
        _trailing_open,
    ),
)
EVERY_CARD = pytest.mark.parametrize("card", CARDS, ids=[c.name for c in CARDS])


@EVERY_CARD
async def test_undelivered_is_retried_then_sent_once(h: Harness, card: Card) -> None:
    await card.setup(h)
    script = Script(h, card.key, "fail")
    cog = h.new_cog()
    first, second, third = card.ticks
    with card.env():
        await cog.run_tick(first)
        assert len(_calls(h, card.key)) == 1
        assert await card.is_open(cog, first)

        script.mode = "ok"
        await cog.run_tick(second)
        assert len(_calls(h, card.key)) == 2
        assert card.key in h.delivered
        assert not await card.is_open(cog, second)
        await cog.run_tick(third)
        await h.new_cog().run_tick(third)
    assert len(_calls(h, card.key)) == 2


@EVERY_CARD
async def test_undelivered_is_retried_after_restart(h: Harness, card: Card) -> None:
    await card.setup(h)
    script = Script(h, card.key, "fail")
    first, second, third = card.ticks
    with card.env():
        await h.new_cog().run_tick(first)
        script.mode = "ok"
        await h.new_cog().run_tick(second)
        await h.new_cog().run_tick(third)
    assert len(_calls(h, card.key)) == 2


@EVERY_CARD
async def test_delivered_is_sent_once(h: Harness, card: Card) -> None:
    await card.setup(h)
    Script(h, card.key)
    cog = h.new_cog()
    with card.env():
        for now in card.ticks:
            await cog.run_tick(now)
        await h.new_cog().run_tick(card.ticks[2])
    assert len(_calls(h, card.key)) == 1


@EVERY_CARD
@pytest.mark.parametrize("mode", ["key_lost", "timeout"])
async def test_handed_off_card_is_never_sent_twice(
    h: Harness, card: Card, mode: str
) -> None:
    """已入列但持久鍵沒寫進去，或 notify 拋 TimeoutError：只有一則 DM。"""
    await card.setup(h)
    Script(h, card.key, mode)
    cog = h.new_cog()
    first, second, third = card.ticks
    with card.env():
        with _key_store(h, works=False):
            await cog.run_tick(first)
            await cog.run_tick(second)
        assert card.key not in h.delivered
        assert not await card.is_open(cog, second)
        # 寫入恢復後只補寫鍵；之後重啟也不重送
        with _key_store(h, works=True):
            await cog.run_tick(third)
            assert card.key in h.delivered
            await h.new_cog().run_tick(third)
    assert len(_calls(h, card.key)) == 1


@EVERY_CARD
async def test_disabled_channel_settles_without_looping(h: Harness, card: Card) -> None:
    await card.setup(h)
    Script(h, card.key, "fail")
    cog = h.new_cog()
    with card.env(), patch(f"{M}.is_channel_enabled", AsyncMock(return_value=False)):
        for now in card.ticks:
            await cog.run_tick(now)
            assert not await card.is_open(cog, now)
    assert len(_calls(h, card.key)) == 1


@EVERY_CARD
async def test_unreadable_dedup_key_keeps_the_card_open(h: Harness, card: Card) -> None:
    await card.setup(h)
    script = Script(h, card.key, "fail")
    cog = h.new_cog()
    first, second, third = card.ticks
    with card.env():
        await cog.run_tick(first)
        script.mode = "ok"
        with _unreadable(h, card.key):
            await cog.run_tick(second)
        assert len(_calls(h, card.key)) == 1
        assert await card.is_open(cog, second)
        await cog.run_tick(third)
    assert len(_calls(h, card.key)) == 2


# ── 體制 C ───────────────────────────────────────────────────────────
async def test_undelivered_regime_c_does_not_block_other_work(h: Harness) -> None:
    """未送達只延後本卡：REGIME 列與同輪的 +2x 退出卡照常。"""
    h.inputs = INPUTS_C
    h.holdings[1] = [stock_row("QLD", 10.0)]
    Script(h, REGIME_C_KEY, "fail")
    cog = h.new_cog()
    with _hy_caution():
        await cog.run_tick(at(WED, 11, 0))
    assert [r["regime"] for r in h.log_entries("REGIME")] == ["C"]
    assert len(_calls(h, PLUS2X_KEY)) == 1


async def test_regime_c_retry_skips_delivered_users(h: Harness) -> None:
    h.user_ids = [1, 2]
    h.inputs = INPUTS_C
    script = Script(h, REGIME_C_KEY, "fail")
    cog = h.new_cog()
    await cog.run_tick(at(WED, 11, 0))
    script.mode = "ok"
    await cog.run_tick(at(WED, 11, 5))
    await cog.run_tick(at(WED, 11, 10))
    assert len(_calls(h, REGIME_C_KEY)) == 2
    assert len(_calls(h, f"push_live_regime_c_2_{D}")) == 1


async def test_regime_c_second_entry_undelivered_is_retried(h: Harness) -> None:
    """首次進入時頻道關閉而結案；同日再次進入未送達仍須重試。"""
    await _setup_regime_c(h)
    script = Script(h, REGIME_C_KEY, "fail")
    cog = h.new_cog()
    with patch(f"{M}.is_channel_enabled", AsyncMock(return_value=False)):
        await cog.run_tick(at(WED, 11, 0))
    h.inputs = INPUTS_A
    await cog.run_tick(at(WED, 11, 5))
    h.inputs = INPUTS_C
    await cog.run_tick(at(WED, 11, 10))
    assert len(_calls(h, REGIME_C_KEY)) == 2
    script.mode = "ok"
    await cog.run_tick(at(WED, 11, 15))
    await cog.run_tick(at(WED, 11, 20))
    assert len(_calls(h, REGIME_C_KEY)) == 3
    assert REGIME_C_KEY in h.delivered


# ── 移動止盈 ─────────────────────────────────────────────────────────
async def test_trailing_retry_survives_missing_data(h: Harness) -> None:
    await _seed_trailing(h)
    script = Script(h, TRAILING_KEY, "fail")
    cog = h.new_cog()
    first, second, third = _POST
    with _trailing_patches():
        await cog.run_tick(first)
        script.mode = "ok"
        with patch(
            f"{M}.market_data_service.get_history_df",
            new=AsyncMock(side_effect=RuntimeError("down")),
        ):
            await cog.run_tick(second)
        assert await _trailing_open(cog, second)
        await cog.run_tick(third)
    assert len(_calls(h, TRAILING_KEY)) == 2
    assert not await _trailing_open(cog, third)


# ── Covered Call 提醒 ────────────────────────────────────────────────
def _short_call(h: Harness, symbol: str, flag: Optional[bool]) -> None:
    if flag is None:
        h.portfolio[1] = RuntimeError("db")
    elif flag:
        h.portfolio[1] = [(1, symbol, "call", "2026-12-31", 120.0, 0.0, -1.0)]
    else:
        h.portfolio[1] = [(1, "AAPL", "call", "2026-12-31", 120.0, 0.0, -1.0)]


FLAGS = pytest.mark.parametrize("flag", [True, False, None])


@FLAGS
async def test_plus2x_card_carries_the_live_cc_line(
    h: Harness, flag: Optional[bool]
) -> None:
    await _setup_plus2x(h)
    _short_call(h, "QLD", flag)
    Script(h, PLUS2X_KEY)
    with _hy_caution():
        await h.new_cog().run_tick(at(WED, 11, 0))
    _assert_cc(h, PLUS2X_KEY, flag)


def _regime_c_text(h: Harness) -> str:
    (call,) = _calls(h, REGIME_C_KEY)
    return str(call.kwargs["embed"].description)


@FLAGS
async def test_regime_c_ch4_liquidation_line_carries_the_cc_line(
    h: Harness, flag: Optional[bool]
) -> None:
    await _setup_regime_c(h)
    await _engine_position(push_state.CHANNEL_CH4, wall=120.0)
    _short_call(h, "NVDA", flag)
    Script(h, REGIME_C_KEY)
    await h.new_cog().run_tick(at(WED, 11, 0))
    text = _regime_c_text(h)
    assert "通道 4 零股（NVDA）" in text
    assert (f"NVDA：{CC_ACTIVE}" in text) is (flag is True)
    assert (f"NVDA：{CC_UNKNOWN}" in text) is (flag is None)


async def test_regime_c_without_a_sell_line_has_no_cc_line(h: Harness) -> None:
    """非通道 4 持股：卡片不要求賣股，不加備兌提醒（紅字沿用既有規則）。"""
    await _setup_regime_c(h)
    _short_call(h, "NVDA", True)
    Script(h, REGIME_C_KEY)
    await h.new_cog().run_tick(at(WED, 11, 0))
    assert CC_ACTIVE not in _regime_c_text(h)
