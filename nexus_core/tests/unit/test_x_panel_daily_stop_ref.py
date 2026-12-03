"""/x 日線參考停損（PR-C 審查修正 C-F1）：ATR₁D 取值與輸出條件。"""

from typing import Any

from cogs.embed_builders.portfolio_embeds import create_tactical_symbol_embed
from market_analysis.room_threshold import (
    _DAILY_NOISE_STOP_ATR_1D_MULT,
    is_valid_daily_atr,
)


def _text(data: dict[str, Any]) -> str:
    embed = create_tactical_symbol_embed(data)
    return "\n".join(f"{f.name}\n{f.value}" for f in embed.fields)


def _base(**extra: Any) -> dict[str, Any]:
    d: dict[str, Any] = {
        "symbol": "SPCX",
        "price": 154.0,
        "atr_1d": 2.5,
        "atr_15m": 0.5,
        "gex_profile_data": {
            "spot": 154.0,
            "put_wall": 150.0,
            "call_wall": 160.0,
            "net_gex": 5_000_000.0,
            "gex_profile": {
                "150.0": 2_000_000.0,
                "154.0": 1_000_000.0,
                "160.0": 3_000_000.0,
            },
        },
    }
    d.update(extra)
    return d


def test_constant_and_validity_helper() -> None:
    assert _DAILY_NOISE_STOP_ATR_1D_MULT == 0.25
    assert is_valid_daily_atr(2.5)
    assert not is_valid_daily_atr(0.01)
    assert not is_valid_daily_atr(0.0)
    assert not is_valid_daily_atr(float("nan"))


def test_placeholder_atr_is_not_used() -> None:
    d = _base(atr_1d=0.01)
    assert "日線參考" not in _text(d)
    d2 = _base(atr_1d=0.01, atr_14=0.01)
    assert "日線參考" not in _text(d2)


def test_putwall_above_price_not_output() -> None:
    d = _base(price=148.0)
    d["gex_profile_data"]["spot"] = 148.0
    assert "日線參考" not in _text(d)


def test_paper_wall_without_net_support_hides_daily_ref() -> None:
    """紙牆：PutWall 淨 GEX 為正但低於薄牆門檻，且無其他支撐 → 不輸出日線參考。"""
    d = {
        "symbol": "NVDA",
        "price": 168.89,
        "atr_1d": 5.0,
        "atr_15m": 1.0,
        "gex_profile_data": {
            "spot": 168.89,
            "put_wall": 165.0,
            "gex_profile": {
                "160.0": -1_000_000.0,
                "165.0": 1_000.0,
                "170.0": -500_000.0,
                "180.0": 5_000_000.0,
            },
        },
    }
    text = _text(d)
    assert "紙牆" in text
    assert "日線參考" not in text
