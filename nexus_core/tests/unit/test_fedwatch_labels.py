"""FedWatch 沿用定價、降息標籤與合理性閘門的單元測試。"""

from __future__ import annotations

import json
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cogs.embed_builders.market_embeds import build_market_macro_overview_embed
from market_analysis.analyst_runners.strategy_runner import (
    run_fomc_escape_window_analysis,
)
from market_analysis.fedwatch_labels import cut_label
from services.calendar_service import calendar_service

_ZQ_SOURCE = "CBOT 30-Day Fed Funds Futures (ZQ)"


def _real_details(**extra: Any) -> dict[str, Any]:
    return {
        "probability": 0.35,
        "meeting_date": "01/27",
        "prob_maintain": 70.0,
        "prob_hike": 0.0,
        "prob_cut": 30.0,
        "decision": "maintain",
        "source": _ZQ_SOURCE,
        **extra,
    }


def _info(
    details: dict[str, Any],
    *,
    flag: int = 1,
    prob: float = 0.35,
    stale: bool = False,
) -> tuple[Optional[float], bool, dict[str, Any], bool]:
    kv: dict[str, Any] = {
        "macro_fedwatch_is_fallback": flag,
        "macro_fedwatch_details": json.dumps(details),
    }
    with (
        patch("database.cache.get_kv_cache", side_effect=kv.get),
        patch(
            "database.cache.get_fedwatch_probability_fresh",
            return_value=(None if stale else prob, stale),
        ),
    ):
        return calendar_service.get_latest_fedwatch_info()


def _market_text(
    details: dict[str, Any], *, is_fallback: bool = False, prob: float = 0.35
) -> str:
    embed = build_market_macro_overview_embed(
        {
            "fedwatch_probability": prob,
            "fedwatch_is_fallback": is_fallback,
            "fedwatch_details": details,
        }
    )
    return "\n".join(str(field.value) for field in embed.fields)


async def _briefing_text(
    details: dict[str, Any], *, is_fallback: bool = False, prob: float = 0.35
) -> str:
    with (
        patch.object(
            calendar_service,
            "get_latest_fedwatch_info",
            return_value=(prob, is_fallback, details, False),
        ),
        patch(
            "cogs.embed_builder.create_fomc_escape_window_embed",
            return_value=MagicMock(),
        ) as mock_embed,
        patch(
            "market_analysis.index_microstructure.get_market_regime",
            new_callable=AsyncMock,
            return_value="NORMAL",
        ),
        patch(
            "services.market_data_service.get_vix_term_structure",
            new_callable=AsyncMock,
            return_value={},
        ),
    ):
        await run_fomc_escape_window_analysis(1)
    factors = mock_embed.call_args.kwargs["factors_summary"]
    return str(factors[0][1])


def test_carried_over_real_details_are_returned_unchanged() -> None:
    details = _real_details()
    prob, is_fallback, result, is_stale = _info(details)
    assert (prob, is_fallback, is_stale) == (0.35, False, False)
    assert result == {**details, "carried_over": True}

    text = _market_text(result, is_fallback=is_fallback)
    assert "(01/27) 維持利率 (維持 70.0% / 降息 30.0%)" in text
    assert "[沿用]" in text
    assert "[備援]" not in text


def test_successful_update_has_no_carried_mark() -> None:
    _, is_fallback, result, _ = _info(_real_details(), flag=0)
    assert is_fallback is False
    assert "carried_over" not in result


def test_mismatched_probability_still_uses_estimate() -> None:
    _, is_fallback, result, _ = _info(_real_details(probability=0.40))
    assert is_fallback is True
    assert result["source"] == "fallback"
    assert "carried_over" not in result


def test_stale_and_static_fallback_unchanged() -> None:
    assert _info(_real_details(), stale=True) == (None, True, {}, True)
    assert _info(_real_details(source="fallback")) == (None, True, {}, False)


@pytest.mark.parametrize(
    ("prob_cut", "prob_maintain", "expected"),
    [
        (70.0, 30.0, "降息確立"),
        (69.9, 30.1, "降息傾向"),
        (50.0, 50.0, "均衡定價"),
        (30.0, 40.0, "均衡定價"),
        (30.0, None, "降息傾向"),
        (None, 50.0, "降息傾向"),
        (None, None, "降息傾向"),
    ],
)
def test_cut_label(
    prob_cut: Optional[float], prob_maintain: Optional[float], expected: str
) -> None:
    assert cut_label(prob_cut, prob_maintain) == expected


@pytest.mark.asyncio
async def test_even_split_is_balanced_on_both_surfaces() -> None:
    details = _real_details(
        probability=0.25, prob_maintain=50.0, prob_cut=50.0, decision="cut"
    )
    for text in (
        _market_text(details, prob=0.25),
        await _briefing_text(details, prob=0.25),
    ):
        assert "均衡定價" in text
        assert "降息確立" not in text


@pytest.mark.asyncio
async def test_no_detail_low_branch_says_leaning() -> None:
    for text in (_market_text({}), await _briefing_text({})):
        assert "降息傾向 (35.0%)" in text
        assert "降息確立" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("prob_cut", "prob_maintain", "prob_hike"),
    [(80.0, 20.0, 0.0), (0.0, 40.0, 60.0), (10.0, 90.0, 0.0), (40.0, 45.0, 15.0)],
)
async def test_briefing_marks_carried_over(
    prob_cut: float, prob_maintain: float, prob_hike: float
) -> None:
    details = _real_details(
        prob_cut=prob_cut,
        prob_maintain=prob_maintain,
        prob_hike=prob_hike,
        decision="",
        carried_over=True,
    )
    assert "[沿用]\u001b[0m" in await _briefing_text(details)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("prob", "carried", "expected"),
    [
        (0.35, True, "沿用上次定價（12 小時內）"),
        (0.35, False, "沿用備援快取"),
        (None, False, "目前無可用定價"),
    ],
)
async def test_refresh_message_reflects_carry_over(
    prob: Optional[float], carried: bool, expected: str
) -> None:
    from services import macro_refresh_service

    with (
        patch.object(
            macro_refresh_service, "_refresh_gex_and_liquidity", new_callable=AsyncMock
        ),
        patch.object(
            calendar_service,
            "prefetch_monthly_macro_cache",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch.object(
            calendar_service,
            "update_fedwatch_probability",
            new_callable=AsyncMock,
            return_value=False,
        ),
        patch.object(
            calendar_service,
            "get_latest_fedwatch_info",
            return_value=(prob, False, {"carried_over": carried}, False),
        ),
        patch.object(
            calendar_service,
            "update_cpi_deviation",
            new_callable=AsyncMock,
            return_value=True,
        ),
    ):
        result = await macro_refresh_service.refresh_macro_data()

    step = result.step(macro_refresh_service.STEP_FEDWATCH)
    assert step is not None and not step.ok
    assert step.message.endswith(expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["cut", "hike"])
@pytest.mark.parametrize(
    ("source", "side_pct", "breakdown", "accepted"),
    [
        (_ZQ_SOURCE, 99.5, 99.5, True),
        (_ZQ_SOURCE, 100.0, 100.0, True),
        (_ZQ_SOURCE, 100.5, 100.5, False),
        (_ZQ_SOURCE, 99.5, 50.0, False),
        (_ZQ_SOURCE, 99.5, None, False),
        ("other-source", 99.5, 99.5, False),
    ],
)
async def test_unsaturated_zq_near_certainty(
    side: str,
    source: str,
    side_pct: float,
    breakdown: Optional[float],
    accepted: bool,
) -> None:
    data: dict[str, Any] = {
        "probability": 0.05 if side == "cut" else 0.95,
        "prob_cut": 0.0,
        "prob_hike": 0.0,
        "prob_maintain": 0.5,
        f"prob_{side}": side_pct,
        "ladder_saturated": False,
        "source": source,
    }
    if breakdown is not None:
        data[f"prob_{side}_25"] = breakdown
    response = MagicMock(status_code=200)
    response.json.return_value = {"status": "success", "data": data}

    with (
        patch("config.TUNNEL_URL", "http://mock-tunnel"),
        patch("httpx.AsyncClient.get", return_value=response),
        patch("database.connection.execute_write_async", new_callable=AsyncMock),
        patch("database.cache.save_kv_cache", new_callable=AsyncMock) as mock_save,
    ):
        assert await calendar_service.update_fedwatch_probability() is accepted

    saved = [call.args[0] for call in mock_save.call_args_list]
    assert ("macro_fedwatch_probability" in saved) is accepted
