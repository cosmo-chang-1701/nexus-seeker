"""`/market` 與 `/dash` 移除提領紅線後的呈現；提領跑道保留。"""

import re
from types import SimpleNamespace
from typing import Any

from cogs.embed_builders.market_embeds import build_market_macro_overview_embed
from cogs.embed_builders.portfolio_embeds import (
    create_strategic_dash_embed,
    format_runway_lines,
)

_RUNWAY = "🏁 提領跑道 (Withdrawal Runway)"


def _plain(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def _risk_lines(**over: Any) -> list[str]:
    data: dict[str, Any] = {"vix": 18.0, "us10y": 4.0, "wti": 70.0}
    data.update(over)
    embed = build_market_macro_overview_embed(data)
    risk = next(str(f.value) for f in embed.fields if "風控引擎" in str(f.name))
    return _plain(risk).removeprefix("```ansi\n").removesuffix("\n```").split("\n")


def test_market_panel_has_no_red_line() -> None:
    embed = build_market_macro_overview_embed({"vix": 18.0})
    text = _plain("\n".join(f"{f.name}\n{f.value}" for f in embed.fields))
    assert "提領紅線" not in text


def test_market_panel_tree_ends_correctly() -> None:
    lines = _risk_lines()
    assert lines[-1].startswith(" └─ 曝險降速器")
    assert sum(line.startswith(" └─ ") for line in lines) == 1

    # 低波自滿提示接在最後時，由提示列收尾
    noted = _risk_lines(vix=15.0, us10y=5.2)
    assert noted[-1].startswith(" └─ ") and "低波自滿" in noted[-1]
    assert any(line.startswith(" ├─ 曝險降速器") for line in noted)
    assert sum(line.startswith(" └─ ") for line in noted) == 1


def _dash(cash: float, trades: list[dict[str, Any]], runway: Any = None) -> str:
    ctx = SimpleNamespace(
        total_theta=10.0,
        monthly_expense=4000.0,
        cash_reserve=cash,
        total_vanna=0.0,
        total_weighted_delta=0.0,
        capital=100000.0,
    )
    embed = create_strategic_dash_embed(
        ctx, {"trades": trades}, vix_spot=18.0, runway=runway
    )
    return _plain(next(str(f.value) for f in embed.fields if f.name == _RUNWAY))


def _short_put(strike: float) -> dict[str, Any]:
    return {
        "symbol": "A",
        "opt_type": "Put",
        "strike": strike,
        "expiry": "2027-01-15",
        "quantity": -1,
    }


def test_dash_shows_usable_cash_without_threshold() -> None:
    text = _dash(50000.0, [_short_put(100.0)])
    assert "可動用現金 $40,000（現金儲備 $50,000 − Short Put 擔保金 $10,000）" in text
    assert "紅線" not in text
    assert "CSP" not in text


def test_dash_unset_cash_is_not_zero() -> None:
    text = _dash(0.0, [_short_put(100.0)])
    assert "可動用現金 --（未設定現金儲備）" in text
    assert "可動用現金 $" not in text
    assert "擔保金超過現金" not in text


def test_dash_negative_usable_cash_warns() -> None:
    text = _dash(4000.0, [_short_put(100.0)])
    assert "可動用現金 −$6,000" in text
    assert "⚠️ 擔保金超過現金" in text
    assert "CSP" not in text


def test_runway_rows_unchanged() -> None:
    expected = [_plain(line) for line in format_runway_lines(None, stale=False)]
    assert expected
    text = _dash(50000.0, [])
    for line in expected:
        assert line in text
