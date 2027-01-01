"""多頭停損 P0 卡：卡片內容、停損觸價階段推播與 `on_sent` 回呼。"""

from __future__ import annotations

import math
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import pytest
from cogs.embed_builders.push_engine_embeds import build_push_p0_embed
from cogs.trading.push_engine_dry_run import EVENT_EXIT
from market_analysis.push_engine.card_payload import (
    CardRefused,
    build_long_stopout_card,
    build_long_stopout_lock_card,
)
from market_analysis.push_engine.silence_gate import SignalRequest

from tests.unit.test_push_engine_dry_run import (
    WED,
    Harness,
    M,
    _tick_at,
    at,
    h,
    stock_row,
    stop_order,
)

__all__ = ["h"]

_RED = (
    "今日已暫停所有新倉、加碼與 −3x 反向 ETF 買進"
    "（次一交易日 09:30 ET（冬令 22:30／夏令 21:30 UTC+8）開盤重置）"
)
_LOCK = "同日停損鎖已啟用：Tier 1／第 0 段探針／RS 龍頭零股／通道 4 新倉與加碼推播暫停，−3x 反向 ETF 買進鎖定"
_EXIT = "出場、停損預警與排程執行卡照常推送"
_GONE = (
    "帳上已無此持股：若為已成交的舊委託，請以 /remove_order 刪除，"
    "否則每個交易日都會再次鎖定新倉"
)


def _stop_calls(h: Harness) -> list[Any]:
    return [
        c
        for c in h.mocks["notify"].await_args_list
        if str(c.kwargs.get("dedup_key")).startswith("push_live_stopout_")
    ]


def test_builder_exact_content() -> None:
    card = build_long_stopout_card(" aapl ", 99.5, 100.0, at(WED, 10, 0))
    assert card.title == "[P0 緊急風控] AAPL｜多頭停損觸價（防雙巴鎖）"
    assert card.red_line == _RED
    assert card.lines == (
        "現價 $99.50 已觸及停損 $100.00（STOP 委託）",
        "請至券商確認停損成交，並以 /edit_holding 或 /remove_holding 更新持倉",
        _LOCK,
        _EXIT,
    )
    assert card.footer.endswith("UTC+8")


def test_lock_card_exact_content() -> None:
    card = build_long_stopout_lock_card(at(WED, 10, 0))
    assert card.title == "[P0 緊急風控] 多頭停損鎖已啟用（防雙巴鎖）"
    assert card.red_line == _RED
    assert card.lines == ("今日已偵測到多單停損觸價", _LOCK, _EXIT)


@pytest.mark.parametrize("price", [None, math.nan, math.inf])
def test_builder_missing_prices_render_as_missing(price: Optional[float]) -> None:
    card = build_long_stopout_card("AAPL", price, price, at(WED, 10, 0))
    assert card.lines[0] == "現價 缺值 已觸及停損 缺值（STOP 委託）"


def test_builder_refuses_empty_symbol() -> None:
    with pytest.raises(CardRefused):
        build_long_stopout_card("  ", 99.0, 100.0, at(WED, 10, 0))


async def test_stop_touch_sends_one_p0_card_per_day(h: Harness) -> None:
    h.orders = [
        {**stop_order(), "validity": "GTC_90", "created_at": "2026-11-20 15:00:00"}
    ]
    h.holdings[1] = [stock_row("AAPL", 10.0)]
    h.prices["AAPL"] = 99.5
    cog = h.new_cog()
    await cog.run_tick(at(WED, 10, 0))
    await cog.run_tick(at(WED, 10, 5))
    h.mocks["mark_stopout"].assert_awaited_once_with(1, "DRY_RUN", WED.isoformat())
    h.mocks["notify"].assert_awaited_once()
    call = h.mocks["notify"].await_args
    assert call.args[1:] == (1, "push_engine_p0_risk")
    assert call.kwargs["dedup_key"] == f"push_live_stopout_1_AAPL_{WED.isoformat()}"
    title = call.kwargs["embed"].title
    assert title.startswith("[保守模式 10.0%] [P0 緊急風控]")


async def test_mark_failure_sends_nothing(h: Harness) -> None:
    h.orders = [
        {**stop_order(), "validity": "GTC_90", "created_at": "2026-11-20 15:00:00"}
    ]
    h.holdings[1] = [stock_row("AAPL", 10.0)]
    h.prices["AAPL"] = 99.5
    h.mocks["mark_stopout"].side_effect = RuntimeError("write failed")
    await h.new_cog().run_tick(at(WED, 10, 0))
    h.mocks["notify"].assert_not_called()


async def test_buy_side_stop_is_ignored(h: Harness) -> None:
    h.orders = [stop_order(side="BUY")]
    h.prices["AAPL"] = 99.5
    await h.new_cog().run_tick(at(WED, 10, 0))
    h.mocks["mark_stopout"].assert_not_called()
    h.mocks["notify"].assert_not_called()


async def test_price_just_above_stop_sends_nothing(h: Harness) -> None:
    h.orders = [
        {**stop_order(), "validity": "GTC_90", "created_at": "2026-11-20 15:00:00"}
    ]
    h.holdings[1] = [stock_row("AAPL", 10.0)]
    h.prices["AAPL"] = 100.01
    await h.new_cog().run_tick(at(WED, 10, 0))
    h.mocks["mark_stopout"].assert_not_called()
    h.mocks["notify"].assert_not_called()


@pytest.mark.parametrize(
    "holdings,expected",
    [
        ([], True),
        ([stock_row("AAPL", 0.0)], True),
        ([stock_row("AAPL", 10.0)], False),
        ([stock_row("AAPL", -10.0)], True),
        ([stock_row("AAPL", None)], False),
        (RuntimeError("db down"), False),
    ],
)
async def test_holding_gone_line(h: Harness, holdings: Any, expected: bool) -> None:
    h.orders = [stop_order()]
    h.prices["AAPL"] = 99.5
    h.holdings[1] = holdings
    await h.new_cog().run_tick(at(WED, 10, 0))
    (call,) = _stop_calls(h)
    assert (_GONE in call.kwargs["embed"].description) is expected


@pytest.mark.parametrize("locked,count", [(True, 2), (False, 0)])
async def test_generic_lock_card_once_per_user_per_day(
    h: Harness, locked: bool, count: int
) -> None:
    h.user_ids = [1, 2]
    h.stopout = locked
    cog = h.new_cog()
    await cog.run_tick(at(WED, 10, 0))
    await cog.run_tick(at(WED, 10, 5))
    calls = _stop_calls(h)
    assert len(calls) == count
    assert [c.kwargs["dedup_key"] for c in calls] == [
        f"push_live_stopout_any_{uid}_{WED.isoformat()}" for uid in (1, 2)
    ][:count]


async def test_generic_lock_card_read_failure_is_retried(h: Harness) -> None:
    h.stopout = RuntimeError("db down")
    cog = h.new_cog()
    await cog.run_tick(at(WED, 10, 0))
    assert _stop_calls(h) == []
    h.stopout = True
    await cog.run_tick(at(WED, 10, 5))
    assert len(_stop_calls(h)) == 1


async def test_per_symbol_card_suppresses_generic_card(h: Harness) -> None:
    h.orders = [stop_order()]
    h.prices["AAPL"] = 99.5
    h.stopout = True
    cog = h.new_cog()
    await cog.run_tick(at(WED, 10, 0))
    await cog.run_tick(at(WED, 10, 5))
    assert [c.kwargs["dedup_key"] for c in _stop_calls(h)] == [
        f"push_live_stopout_1_AAPL_{WED.isoformat()}"
    ]


async def _send(h: Harness, on_sent: AsyncMock, *, silenced: bool = False) -> None:
    cog = h.new_cog()
    tick = await _tick_at(cog, at(WED, 8 if silenced else 12, 0))
    card = build_long_stopout_lock_card(tick.now_et)
    await cog._gate_and_record(
        tick,
        1,
        SignalRequest(
            "P1" if silenced else "P0", "NEW_POSITION" if silenced else "EXIT"
        ),
        event_kind=EVENT_EXIT,
        reasons=("測試",),
        payload=card.to_dict(),
        embed=build_push_p0_embed(card),
        notif_channel="push_engine_p0_risk",
        on_sent=on_sent,
    )


@pytest.mark.parametrize(
    "notify,expected",
    [
        (AsyncMock(return_value=True), 1),
        (AsyncMock(side_effect=RuntimeError("queued?")), 1),
        (AsyncMock(return_value=False), 0),
    ],
)
async def test_on_sent_follows_notify_outcome(
    h: Harness, notify: AsyncMock, expected: int
) -> None:
    on_sent = AsyncMock()
    with patch(f"{M}.notify", notify):
        await _send(h, on_sent)
    assert on_sent.await_count == expected


async def test_on_sent_not_awaited_when_silenced(h: Harness) -> None:
    on_sent = AsyncMock()
    await _send(h, on_sent, silenced=True)
    h.mocks["notify"].assert_not_called()
    on_sent.assert_not_awaited()


async def test_on_sent_exception_does_not_propagate(h: Harness) -> None:
    on_sent = AsyncMock(side_effect=RuntimeError("boom"))
    await _send(h, on_sent)
    on_sent.assert_awaited_once()


def _kv_patches(store: dict[str, Any]) -> Any:
    """以記憶體字典取代 kv_cache 讀寫，並可跨 Cog 實例（模擬重啟）共用。"""

    async def _save(key: str, value: Any) -> bool:
        store[key] = value
        return True

    return (
        patch(f"{M}.get_kv_cache", side_effect=lambda key: store.get(key)),
        patch(f"{M}.save_kv_cache", side_effect=_save),
    )


async def test_restart_after_symbol_card_skips_generic_card(h: Harness) -> None:
    h.orders = [stop_order()]
    h.prices["AAPL"] = 99.5
    h.stopout = True
    store: dict[str, Any] = {}
    get_p, save_p = _kv_patches(store)
    with get_p, save_p:
        await h.new_cog().run_tick(at(WED, 10, 0))
        assert store == {f"push_live_stopout_any_1_{WED.isoformat()}": True}
        # 重啟後價格已回到停損價之上：不再偵測觸價，通用鎖卡也不得補送
        h.prices["AAPL"] = 101.0
        await h.new_cog().run_tick(at(WED, 10, 5))
    assert [c.kwargs["dedup_key"] for c in _stop_calls(h)] == [
        f"push_live_stopout_1_AAPL_{WED.isoformat()}"
    ]
    assert len(h.log_entries(EVENT_EXIT)) == 1


async def test_symbol_card_failure_sends_single_generic_card(h: Harness) -> None:
    h.orders = [stop_order()]
    h.prices["AAPL"] = 99.5
    h.stopout = True
    store: dict[str, Any] = {}
    get_p, save_p = _kv_patches(store)
    cog = h.new_cog()
    with get_p, save_p, patch.object(
        cog, "_emit_stopout_card", side_effect=RuntimeError("card boom")
    ) as emit:
        await cog.run_tick(at(WED, 10, 0))
        await cog.run_tick(at(WED, 10, 5))
    emit.assert_awaited_once()
    assert [c.kwargs["dedup_key"] for c in _stop_calls(h)] == [
        f"push_live_stopout_any_1_{WED.isoformat()}"
    ]


async def test_restart_does_not_rewrite_stopout_exit_log(h: Harness) -> None:
    h.orders = [stop_order()]
    h.prices["AAPL"] = 99.5
    store: dict[str, Any] = {}
    get_p, save_p = _kv_patches(store)
    with get_p, save_p:
        await h.new_cog().run_tick(at(WED, 10, 0))
        assert len(h.log_entries(EVENT_EXIT)) == 1
        # notify 已被 mock：手動寫入它在真實環境會寫下的單檔卡去重鍵
        store[f"push_live_stopout_1_AAPL_{WED.isoformat()}"] = True
        # 重啟後停損仍觸價：持久去重鍵已存在，不得再寫 EXIT 日誌或再推播
        await h.new_cog().run_tick(at(WED, 10, 5))
    assert len(h.log_entries(EVENT_EXIT)) == 1
    assert len(_stop_calls(h)) == 1


async def test_two_stop_symbols_emit_two_cards_and_no_generic(h: Harness) -> None:
    h.orders = [stop_order(), stop_order(symbol="NVDA")]
    h.prices.update({"AAPL": 99.5, "NVDA": 99.0})
    h.stopout = True
    store: dict[str, Any] = {}
    get_p, save_p = _kv_patches(store)
    cog = h.new_cog()
    with get_p, save_p:
        await cog.run_tick(at(WED, 10, 0))
        await cog.run_tick(at(WED, 10, 5))
    assert sorted(c.kwargs["dedup_key"] for c in _stop_calls(h)) == [
        f"push_live_stopout_1_{sym}_{WED.isoformat()}" for sym in ("AAPL", "NVDA")
    ]


async def test_mark_stopout_called_after_restart(h: Harness) -> None:
    h.orders = [stop_order()]
    h.prices["AAPL"] = 99.5
    store: dict[str, Any] = {}
    get_p, save_p = _kv_patches(store)
    with get_p, save_p:
        await h.new_cog().run_tick(at(WED, 10, 0))
        store[f"push_live_stopout_1_AAPL_{WED.isoformat()}"] = True
        h.mocks["mark_stopout"].reset_mock()
        # 重啟後價格仍在停損之下：卡片去重，但停損鎖仍須重新寫入
        await h.new_cog().run_tick(at(WED, 10, 5))
    h.mocks["mark_stopout"].assert_awaited_once_with(1, "DRY_RUN", WED.isoformat())
    assert len(_stop_calls(h)) == 1


async def test_generic_key_write_failure_logs_warning(
    h: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    h.orders = [stop_order()]
    h.prices["AAPL"] = 99.5
    with patch(f"{M}.save_kv_cache", new=AsyncMock(return_value=False)):
        await h.new_cog().run_tick(at(WED, 10, 0))
    assert any(
        r.levelname == "WARNING" and "push_live_stopout_any_1_" in r.getMessage()
        for r in caplog.records
    )
