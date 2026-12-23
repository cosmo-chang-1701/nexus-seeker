"""/x 面板缺欄標示（fetch_gaps）與遠月痛點快照年齡後綴：僅呈現，不影響閘門。"""

import copy
from datetime import datetime
from typing import Any, Iterator
from unittest.mock import patch

import pytest

from cogs.embed_builders.portfolio_embeds import (
    _fetch_gap_fold_items,
    create_tactical_symbol_embed,
)
from market_time import ny_tz
from tests.unit.test_x_panel_embed_budget import _mrvl_data

_NOW = datetime(2026, 10, 7, 21, 14, tzinfo=ny_tz)


class _FakeDT(datetime):
    @classmethod
    def now(cls, tz: Any = None) -> "_FakeDT":
        return _NOW  # type: ignore[return-value]


@pytest.fixture(autouse=True)
def _post_market_phase() -> Iterator[None]:
    with patch(
        "cogs.embed_builders.portfolio_embeds._session_phase", return_value="盤後"
    ):
        yield


def _render(data: dict[str, Any]) -> Any:
    with patch("cogs.embed_builders.portfolio_embeds.datetime", _FakeDT):
        return create_tactical_symbol_embed(data)


def _fold_value(embed: Any) -> str:
    return str(embed.fields[-1].value)


def _description(embed: Any) -> str:
    return "\n".join([embed.description or ""] + [str(f.value) for f in embed.fields])


def test_no_keys_output_identical() -> None:
    base = _render(_mrvl_data()).to_dict()
    empty = _mrvl_data()
    empty["fetch_gaps"] = {}
    assert _render(empty).to_dict() == base


def test_grouping_and_order_in_fold() -> None:
    data = _mrvl_data()
    data["fetch_gaps"] = {"IV": "timeout", "MP": "cooldown", "UOA": "timeout"}
    fold = _fold_value(_render(data))
    assert fold.startswith("限流冷卻：MP、排隊逾時：IV·UOA")


def test_fold_row_does_not_repeat_fetch_gaps() -> None:
    data = _mrvl_data()
    data["iv_data"] = None
    data["pcr"] = {}
    data["uoa"] = []
    data["squeeze_eval"] = None
    baseline = _fold_value(_render(copy.deepcopy(data))).split("、")
    for name in ("15m 量比", "期限結構", "市場 IV", "Vol PCR", "UOA", "動能矩陣"):
        assert name in baseline

    for token in ("VWAP", "15m K"):
        gapped = copy.deepcopy(data)
        gapped["fetch_gaps"] = {token: "timeout"}
        items = _fold_value(_render(gapped)).split("、")
        assert items[0] == f"排隊逾時：{token}"
        assert "15m 量比" not in items[1:]

    data["fetch_gaps"] = {
        "IV": "timeout",
        "PCR": "timeout",
        "UOA": "timeout",
        "日線": "timeout",
    }
    items = _fold_value(_render(data)).split("、")
    assert items[0] == "排隊逾時：IV·PCR·UOA·日線"
    for name in ("期限結構", "市場 IV", "Vol PCR", "UOA", "動能矩陣"):
        assert name not in items[1:]


def test_unknown_kind_ignored() -> None:
    assert _fetch_gap_fold_items({"IV": "weird", "UOA": 3}) == []
    assert _fetch_gap_fold_items(None) == []
    assert _fetch_gap_fold_items("x") == []
    assert _fetch_gap_fold_items({"IV": "weird", "VP": "busy"}) == ["節點忙碌：VP"]


@pytest.mark.parametrize(
    "age,suffix",
    [(754.0, "(快照13m)"), (7200.0, "(快照2h)"), (None, "(快照)")],
)
def test_snapshot_age_suffix(age: Any, suffix: str) -> None:
    data = _mrvl_data()
    data["month_max_pains"][1]["snapshot_age_s"] = age
    assert f"月線 OpEx 10-16{suffix}" in _description(_render(data))


def test_live_row_has_no_suffix() -> None:
    text = _description(_render(_mrvl_data()))
    assert "月線 OpEx 10-16" in text
    assert "快照" not in text.split("月線 OpEx 10-16", 1)[1][:6]


def test_gaps_do_not_change_gate_verdict() -> None:
    plain = _mrvl_data()
    gapped = copy.deepcopy(plain)
    gapped["fetch_gaps"] = {"IV": "timeout", "UOA": "queue_full"}
    _render(plain)
    _render(gapped)
    assert plain["track_gate_verdict"] == gapped["track_gate_verdict"]
