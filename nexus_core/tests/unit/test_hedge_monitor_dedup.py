"""VIX 急升對沖警報：同一 23/5 交易日同一檔位不重複推播；稽核寫入不受影響。"""

from datetime import date
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from services.hedge_monitor_service import HedgeMonitorService

_MOD = "services.hedge_monitor_service"


def _service() -> HedgeMonitorService:
    bot = MagicMock()
    bot.queue_dm = AsyncMock()
    return HedgeMonitorService(bot)


async def _run(
    service: HedgeMonitorService,
    *,
    channel_on: bool,
    sent_keys: set[str],
    session: date = date(2026, 12, 9),
    vix: float = 30.0,
    kv_raises: bool = False,
) -> dict[str, Any]:
    conn = MagicMock()
    conn.cursor.return_value.fetchall.return_value = []
    narration = AsyncMock(return_value="敘述")
    log_vtr = AsyncMock()
    save_alert = MagicMock(return_value=7)
    notify_mock = AsyncMock(return_value=True)

    with (
        patch("market_analysis.portfolio.refresh_portfolio_greeks", new=AsyncMock()),
        patch(
            f"{_MOD}.get_full_user_context",
            return_value=SimpleNamespace(capital=100000.0),
        ),
        patch(
            f"{_MOD}.market_data_service.get_history_df",
            new=AsyncMock(return_value=pd.DataFrame({"Close": [500.0, 501.0]})),
        ),
        patch("services.asset_manager.AssetManager._get_conn", return_value=conn),
        patch(f"{_MOD}.calculate_hedge_instruction", return_value=50),
        patch(f"{_MOD}.market_time.get_23x5_session_date", return_value=session),
        patch(f"{_MOD}.is_channel_enabled", new=AsyncMock(return_value=channel_on)),
        patch(
            "database.cache.get_read_connection",
            side_effect=RuntimeError("db down") if kv_raises else None,
        )
        if kv_raises
        else patch(
            f"{_MOD}.get_kv_cache_or_raise",
            side_effect=lambda k: True if k in sent_keys else None,
        ),
        patch.object(service, "_generate_narration", new=narration),
        patch.object(service, "_save_alert", new=save_alert),
        patch(f"{_MOD}.notify", new=notify_mock),
        patch(
            "market_analysis.attribution.AttributionEngine.log_vtr_hedge",
            new=log_vtr,
        ),
    ):
        await service._assess_and_alert_user(42, vix, 2)
    return {
        "narration": narration,
        "log_vtr": log_vtr,
        "save_alert": save_alert,
        "notify": notify_mock,
    }


def _key(vix: float = 30.0) -> str:
    from config import VIX_LADDER_CONFIG, get_vix_tier

    tier = get_vix_tier(vix)
    name = str(tier["name"])
    if tier is VIX_LADDER_CONFIG[-1]:
        name = f"{name}_{int(vix // 10)}"
    return f"hedge_spike_alert_42_{name}_20261209"


@pytest.mark.asyncio
async def test_first_spike_notifies_with_dedup_key() -> None:
    r = await _run(_service(), channel_on=True, sent_keys=set())
    r["narration"].assert_awaited_once()
    r["notify"].assert_awaited_once()
    assert r["notify"].await_args.kwargs["dedup_key"] == _key()
    r["log_vtr"].assert_awaited_once()
    r["save_alert"].assert_called_once()


@pytest.mark.asyncio
async def test_second_spike_same_tier_same_day_skips_llm_and_notify_but_audits() -> (
    None
):
    r = await _run(_service(), channel_on=True, sent_keys={_key()})
    r["narration"].assert_not_awaited()
    r["notify"].assert_not_awaited()
    r["log_vtr"].assert_awaited_once()
    r["save_alert"].assert_called_once()


@pytest.mark.asyncio
async def test_channel_off_skips_llm_but_audit_writes_still_happen() -> None:
    r = await _run(_service(), channel_on=False, sent_keys=set())
    r["narration"].assert_not_awaited()
    r["notify"].assert_not_awaited()
    r["log_vtr"].assert_awaited_once()
    r["save_alert"].assert_called_once()


@pytest.mark.asyncio
async def test_next_session_date_is_not_deduped() -> None:
    r = await _run(
        _service(),
        channel_on=True,
        sent_keys={_key()},
        session=date(2026, 12, 10),
    )
    r["notify"].assert_awaited_once()


@pytest.mark.asyncio
async def test_kv_read_failure_still_sends_protective_alert() -> None:
    """讀取失敗 ≠ 已推播：保護性警報寧可重複也不能漏發。"""
    r = await _run(_service(), channel_on=True, sent_keys=set(), kv_raises=True)
    r["narration"].assert_awaited_once()
    r["notify"].assert_awaited_once()


@pytest.mark.asyncio
async def test_higher_tier_same_session_still_notifies() -> None:
    r = await _run(_service(), channel_on=True, sent_keys={_key(22.0)}, vix=30.0)
    r["notify"].assert_awaited_once()
    assert r["notify"].await_args.kwargs["dedup_key"] == _key(30.0)
    assert _key(22.0) != _key(30.0)


@pytest.mark.asyncio
async def test_top_tier_same_bucket_does_not_renotify() -> None:
    assert _key(36.0) == _key(38.0)
    r = await _run(_service(), channel_on=True, sent_keys={_key(36.0)}, vix=38.0)
    r["notify"].assert_not_awaited()
    r["log_vtr"].assert_awaited_once()


@pytest.mark.asyncio
async def test_top_tier_higher_bucket_renotifies() -> None:
    assert _key(36.0) != _key(52.0)
    r = await _run(_service(), channel_on=True, sent_keys={_key(36.0)}, vix=52.0)
    r["notify"].assert_awaited_once()
    assert r["notify"].await_args.kwargs["dedup_key"] == _key(52.0)


@pytest.mark.asyncio
async def test_top_tier_dedup_key_uses_ten_point_bucket() -> None:
    """期望鍵寫死：_key() 重算同一公式，抓不到公式本身的錯誤。"""
    r = await _run(_service(), channel_on=True, sent_keys=set(), vix=52.0)
    assert (
        r["notify"].await_args.kwargs["dedup_key"]
        == "hedge_spike_alert_42_All-in (Extreme)_5_20261209"
    )


@pytest.mark.asyncio
async def test_infinite_vix_still_audits_and_notifies() -> None:
    r = await _run(_service(), channel_on=True, sent_keys=set(), vix=float("inf"))
    r["log_vtr"].assert_awaited_once()
    r["save_alert"].assert_called_once()
    r["notify"].assert_awaited_once()
    assert (
        r["notify"].await_args.kwargs["dedup_key"]
        == "hedge_spike_alert_42_All-in (Extreme)_INF_20261209"
    )
