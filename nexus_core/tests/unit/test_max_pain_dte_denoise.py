"""Max Pain 磁吸、收斂與重心轉移文字只採 DTE>=5。"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest

from cogs.embed_builders.market_embeds import create_max_pain_embed
from cogs.embed_builders.portfolio_embeds import _pain_items, _settlement_shift_overlay
from cogs.embed_builders.scan_embeds.sentiment_scan import create_sentiment_scan_embed
from cogs.embed_builders.watchlist_embeds import _format_watchlist_price_info
from market_time import ny_tz
from tests.unit.test_batch_quant_radar_upgrade import _all_text, _base_row, _build

BANNED = ("磁吸", "收斂", "重心轉移")


def _today() -> date:
    return datetime.now(ny_tz).date()


def _exp(dte: int) -> str:
    return (_today() + timedelta(days=dte)).isoformat()


def _mp(dte: int, strike: float = 150.0) -> dict[str, Any]:
    return {"expiry": _exp(dte), "max_pain": strike}


def _radar(months: list[dict[str, Any]]) -> str:
    row = _base_row(
        "NVDA",
        quote={"c": 100.0, "dp": 0.0},
        max_pain=months[0],
        month_max_pains=months,
    )
    return _all_text(_build([row]))


def test_radar_only_dte1_pain_is_silent() -> None:
    text = _radar([_mp(1)])
    assert "MP:--" in text
    for word in (*BANNED, "Max Pain 有"):
        assert word not in text, word


@pytest.mark.parametrize("dte", [5, 8])
def test_radar_uses_eligible_pain(dte: int) -> None:
    text = _radar([_mp(1, 90.0), _mp(dte)])
    assert "MP-33.3%" in text
    assert "Max Pain 有 -33.3%" in text


def test_radar_far_headline_near_magnet_keeps_defensive_guidance() -> None:
    """頭條 (DTE 1) 偏離 >10%、合格痛點偏離 <10%：維持防禦指引且不引用頭條痛點。"""
    text = _radar([_mp(1), _mp(8, 102.0)])
    assert "MP-2.0%" in text
    assert "嚴禁單腿操作" in text
    for word in ("逢低吸納", "Max Pain 有", "-33.3%", "磁吸"):
        assert word not in text, word


def test_pain_items_and_shift_overlay_need_dte5() -> None:
    now = datetime.now(ny_tz)
    only_near = {"month_max_pains": [_mp(1)], **_mp(1)}
    only_near["max_pain_expiry"] = only_near["expiry"]
    assert _pain_items(only_near, now) == []
    assert _pain_items({"max_pain": 150.0, "max_pain_expiry": _exp(5)}, now)
    items = _pain_items({"month_max_pains": [_mp(1, 90.0), _mp(8)]}, now)
    assert [price for _, price in items] == [150.0]

    assert _settlement_shift_overlay([_mp(1, 90.0), _mp(8)], 100.0) is None
    assert _settlement_shift_overlay([_mp(4, 90.0), _mp(8)], 100.0) is None
    assert _settlement_shift_overlay([_mp(5, 90.0), _mp(12)], 100.0) is not None


def _single(dte: int) -> Any:
    return create_max_pain_embed(
        "TSLA",
        {**_mp(dte, 200.0), "current_price": 201.0, "is_converging": True},
    )


def test_single_embed_convergence_needs_dte5() -> None:
    near = _single(1)
    assert near.description is None
    assert all(f.name != "🚀 執行建議" for f in near.fields)
    assert "收斂" in (_single(5).description or "")


def _scan(max_pain: dict[str, Any]) -> str:
    embed = create_sentiment_scan_embed(
        "TSLA", {}, {}, [], {**max_pain, "is_converging": True}
    )
    return "\n".join(f.value or "" for f in embed.fields)


def test_sentiment_scan_convergence_needs_dte5() -> None:
    assert "收斂" not in _scan(_mp(1))
    assert "收斂" not in _scan({"max_pain": 150.0})
    assert "趨於收斂" in _scan(_mp(5))


def test_watchlist_cache_pain_needs_dte5() -> None:
    def _info(expiry: Any) -> str:
        cache = {"reference_spot_price": 100.0, "max_pain": 150.0, "expiry": expiry}
        with patch(
            "cogs.embed_builders.watchlist_embeds.get_market_cache",
            return_value=cache,
        ):
            return _format_watchlist_price_info("TSLA")

    assert _info(_exp(1)) == "$100.00"
    assert _info(None) == "$100.00"
    assert "MP-33.3%" in _info(_exp(5))
