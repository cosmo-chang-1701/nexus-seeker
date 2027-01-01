"""雷達與 /x 易誤讀文字：逾時年齡、OI PCR 快取年齡、Skew 樣本與背離未判定原因。"""

import re
from typing import Any

import pytest

from cogs.embed_builders._core import format_cache_age_suffix
from cogs.embed_builders._radar_freshness import assess_radar_row
from cogs.embed_builders.portfolio_embeds import create_tactical_symbol_embed
from tests.unit.test_radar_stale_note_sources import _scan_row


def _text(data: dict[str, Any]) -> str:
    embed = create_tactical_symbol_embed({"symbol": "TEST", "price": 100.0, **data})
    raw = "\n".join(f"{f.name}\n{f.value}" for f in embed.fields)
    return re.sub(r"\x1b\[[0-9;]*m", "", raw)


@pytest.mark.parametrize(
    ("age", "expected"),
    [
        (1800.0, " (更新於30分鐘前)"),
        (1800.1, " [快取逾時，更新於31分鐘前]"),
        (2400.0, " [快取逾時，更新於40分鐘前]"),
        (3540.1, " [快取逾時，更新於1小時前]"),
    ],
)
def test_cache_age_suffix_rounds_up_only_when_stale(age: float, expected: str) -> None:
    assert format_cache_age_suffix(age, 1800.0) == expected


@pytest.mark.parametrize(
    ("age", "expected"),
    [(1801.0, "31分鐘前"), (2400.0, "40分鐘前"), (7200.0, "2小時前")],
)
def test_radar_note_rounds_up_stale_age(age: float, expected: str) -> None:
    row = _scan_row(premarket=False, gex_stale=True, gex_age=age)
    assert assess_radar_row(row).compact_note() == f"GEX {expected}"


@pytest.mark.parametrize(
    ("age", "note"),
    [
        (7300.0, "快取 2h"),
        (60.0, "快取 1h"),
        (None, "快取"),
        (float("nan"), "快取"),
        (-1.0, "快取"),
    ],
)
def test_oi_pcr_cache_age(age: float | None, note: str) -> None:
    pcr: dict[str, Any] = {"oi_pcr": None, "oi_pcr_cached": 0.85}
    if age is not None:
        pcr["oi_pcr_cached_age_seconds"] = age
    assert f"OI PCR 0.85 (偏多，{note})" in _text({"pcr": pcr})


@pytest.mark.parametrize(
    ("samples", "expected"),
    [
        (1, "(樣本 1/20)"),
        (19, "(樣本 19/20)"),
        (20, "(樣本累積中)"),
        (25, "(樣本累積中)"),
        (0, "(--%)"),
        (None, "(--%)"),
    ],
)
def test_skew_percentile_missing_reason(samples: int | None, expected: str) -> None:
    text = _text({"skew": -1.17, "skew_percentile": None, "skew_sample_size": samples})
    assert f"Skew -1.17% {expected}" in text


@pytest.mark.parametrize(
    ("percentile", "volume_pcr", "reason"),
    [
        (None, 0.8, "缺 Skew 分位"),
        (50.0, None, "缺 Vol PCR"),
        (None, None, "缺 Skew 分位、Vol PCR"),
    ],
)
def test_divergence_undetermined_reason(
    percentile: float | None, volume_pcr: float | None, reason: str
) -> None:
    text = _text(
        {
            "skew": -1.17,
            "skew_percentile": percentile,
            "pcr": {"volume_pcr": volume_pcr},
        }
    )
    assert f"背離未判定（{reason}）" in text
