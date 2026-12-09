"""盤中掃描的 IV 推播：只推高 IV 事件風險警告，廉價期權報告不推。"""

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tests.unit.test_user_context_load_failed import _ctx

_CHEAP: dict[str, Any] = {"symbol": "AAA", "strategy": "CHEAP"}
_CRUSH: dict[str, Any] = {
    "symbol": "AAA",
    "strategy": "CRUSH",
    "is_high_risk_vol": True,
}


async def _run(
    reports: list[dict[str, Any]],
    channel_on: bool = True,
    admin: Any = None,
) -> tuple[AsyncMock, AsyncMock]:
    from cogs.trading.scan import MarketScanCog

    cog = MarketScanCog(MagicMock())
    cog.trading_service.run_ddp_scan = AsyncMock(return_value=[])  # type: ignore[method-assign]
    iv_scan = AsyncMock(return_value=reports)
    cog.trading_service.run_iv_opportunity_scan = iv_scan  # type: ignore[method-assign]
    notify = AsyncMock(return_value=True)
    with (
        patch(
            "cogs.trading.scan.database.get_all_watchlist", return_value=[(7, "AAA", 1)]
        ),
        patch(
            "cogs.trading.scan.database.get_full_user_context",
            return_value=_ctx(False, option_alert_mode=1),
        ),
        patch(
            "cogs.trading.scan.is_channel_enabled",
            new=AsyncMock(return_value=channel_on),
        ),
        patch("cogs.embed_builder.create_volatility_embed", return_value=MagicMock()),
        patch("cogs.trading.scan.notify", notify),
    ):
        await cog._run_market_scan_logic(is_auto=admin is None, triggered_by=admin)
    return notify, iv_scan


@pytest.mark.asyncio
async def test_opportunity_report_is_not_pushed() -> None:
    notify, iv_scan = await _run([_CHEAP])
    iv_scan.assert_awaited_once()
    notify.assert_not_awaited()


@pytest.mark.asyncio
async def test_high_risk_report_pushed_once_with_dedup_key() -> None:
    notify, _ = await _run([_CHEAP, _CRUSH])
    notify.assert_awaited_once()
    call = notify.await_args_list[0]
    assert call.args[1:3] == (7, "defense_gamma_fragility")
    assert call.kwargs["dedup_key"].startswith("iv_alert_7_AAA_CRUSH_")


@pytest.mark.asyncio
async def test_channel_off_skips_iv_scan() -> None:
    notify, iv_scan = await _run([_CRUSH], channel_on=False)
    iv_scan.assert_not_awaited()
    notify.assert_not_awaited()


@pytest.mark.asyncio
async def test_forced_scan_replies_to_admin_without_notify() -> None:
    admin = MagicMock()
    admin.id = 7
    admin.send = AsyncMock()
    notify, _ = await _run([_CHEAP, _CRUSH], admin=admin)
    notify.assert_not_awaited()
    replies = [c for c in admin.send.await_args_list if "embed" in c.kwargs]
    assert len(replies) == 2
