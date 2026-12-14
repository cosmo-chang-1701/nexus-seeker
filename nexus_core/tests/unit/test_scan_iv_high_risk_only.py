"""盤中掃描停用自選高 IV 掃描：僅執行 DDP，絕不呼叫 run_iv_opportunity_scan 或推播 iv_alert_。"""

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tests.unit.test_user_context_load_failed import _ctx

_CRUSH: dict[str, Any] = {
    "symbol": "AAA",
    "strategy": "CRUSH",
    "is_high_risk_vol": True,
}


async def _run(
    admin: Any = None,
) -> tuple[AsyncMock, AsyncMock]:
    from cogs.trading.scan import MarketScanCog

    cog = MarketScanCog(MagicMock())
    cog.trading_service.run_ddp_scan = AsyncMock(return_value=[])  # type: ignore[method-assign]
    iv_scan = AsyncMock(return_value=[_CRUSH])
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
            new=AsyncMock(return_value=True),
        ),
        patch("cogs.trading.scan.notify", notify),
    ):
        await cog._run_market_scan_logic(is_auto=admin is None, triggered_by=admin)
    return notify, iv_scan


@pytest.mark.asyncio
async def test_auto_scan_never_runs_iv_scan_or_pushes_iv_alert() -> None:
    notify, iv_scan = await _run()
    iv_scan.assert_not_awaited()
    notify.assert_not_awaited()


@pytest.mark.asyncio
async def test_forced_scan_never_runs_iv_scan_or_pushes_iv_alert() -> None:
    admin = MagicMock()
    admin.id = 7
    admin.send = AsyncMock()
    notify, iv_scan = await _run(admin=admin)
    iv_scan.assert_not_awaited()
    notify.assert_not_awaited()
    replies = [c for c in admin.send.await_args_list if "embed" in c.kwargs]
    assert len(replies) == 0
