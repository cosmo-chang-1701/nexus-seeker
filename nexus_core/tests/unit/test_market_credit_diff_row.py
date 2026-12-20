"""/market「流動性與總經指標」的 HY−IG 利差差值列（僅呈現、不著色、不接閘門）。"""

from typing import Any

import pytest

from cogs.embed_builders.market_embeds import (
    _format_credit_spread_diff,
    build_market_macro_overview_embed,
)

_LABEL = "HY−IG 利差差值"
_DAY = 86400.0
_MISSING_MSG = "--（需 HY 與 IG 同日資料）"
_DATE_MISMATCH_MSG = "--（HY／IG 觀測日不同）"


def _side(
    bps: Any = 380,
    change: Any = 50,
    obs_date: Any = "2026-12-11",
) -> dict[str, Any]:
    return {"bps": bps, "change_1m_bps": change, "obs_date": obs_date}


def _field(**macro: Any) -> str:
    embed = build_market_macro_overview_embed(macro)
    return str(
        next(f for f in embed.fields if "流動性與總經" in str(f.name)).value or ""
    )


def _diff_line(**macro: Any) -> str:
    return next(ln for ln in _field(**macro).splitlines() if _LABEL in ln)


def test_credit_diff_user_example_and_position() -> None:
    lines = _field(
        credit_spreads={
            "hy": _side(380, 50, "2026-12-11"),
            "ig": _side(99, 9, "2026-12-11"),
        }
    ).splitlines()
    idx = next(i for i, ln in enumerate(lines) if _LABEL in ln)
    assert lines[idx] == f" ├─ {_LABEL}: 281 bps (1M +41)"
    assert "\u001b[" not in lines[idx]
    assert "逾" not in lines[idx]
    assert "IG OAS" in lines[idx - 1]
    assert "CP−T-Bill" in lines[idx + 1]


@pytest.mark.parametrize(
    "credit_spreads",
    [
        {"hy": None, "ig": _side(99, 9)},
        {"hy": _side(380, 50), "ig": None},
    ],
)
def test_credit_diff_single_side_none(credit_spreads: dict[str, Any]) -> None:
    assert _diff_line(credit_spreads=credit_spreads) == f" ├─ {_LABEL}: {_MISSING_MSG}"


@pytest.mark.parametrize(
    "bad_bps",
    [True, False, float("nan"), "380", "x", None],
)
def test_credit_diff_invalid_hy_bps(bad_bps: Any) -> None:
    line = _diff_line(credit_spreads={"hy": _side(bad_bps, 50), "ig": _side(99, 9)})
    assert line == f" ├─ {_LABEL}: {_MISSING_MSG}"


@pytest.mark.parametrize(
    "bad_bps",
    [True, False, float("nan"), "99", "x", None],
)
def test_credit_diff_invalid_ig_bps(bad_bps: Any) -> None:
    line = _diff_line(credit_spreads={"hy": _side(380, 50), "ig": _side(bad_bps, 9)})
    assert line == f" ├─ {_LABEL}: {_MISSING_MSG}"


@pytest.mark.parametrize("bad_bps", [float("inf"), float("-inf")])
def test_credit_diff_formatter_rejects_inf_hy_bps(bad_bps: float) -> None:
    assert (
        _format_credit_spread_diff(_side(bad_bps, 50), _side(99, 9))
        == f" ├─ {_LABEL}: {_MISSING_MSG}"
    )


@pytest.mark.parametrize("bad_bps", [float("inf"), float("-inf")])
def test_credit_diff_formatter_rejects_inf_ig_bps(bad_bps: float) -> None:
    assert (
        _format_credit_spread_diff(_side(380, 50), _side(bad_bps, 9))
        == f" ├─ {_LABEL}: {_MISSING_MSG}"
    )


def test_credit_diff_obs_date_mismatch() -> None:
    line = _diff_line(
        credit_spreads={
            "hy": _side(380, 50, "2026-12-11"),
            "ig": _side(99, 9, "2026-12-10"),
        }
    )
    assert line == f" ├─ {_LABEL}: {_DATE_MISMATCH_MSG}"


@pytest.mark.parametrize("bad_date", [None, "bad-date", "20261211", 20261211])
def test_credit_diff_invalid_obs_date(bad_date: Any) -> None:
    line = _diff_line(
        credit_spreads={
            "hy": _side(380, 50, bad_date),
            "ig": _side(99, 9, "2026-12-11"),
        }
    )
    assert line == f" ├─ {_LABEL}: {_MISSING_MSG}"


@pytest.mark.parametrize("bad_change", [None, True, False, "9"])
def test_credit_diff_omits_1m_when_either_side_invalid(bad_change: Any) -> None:
    line = _diff_line(
        credit_spreads={
            "hy": _side(380, 50),
            "ig": _side(99, bad_change),
        }
    )
    assert line == f" ├─ {_LABEL}: 281 bps"


@pytest.mark.parametrize("bad_change", [float("nan"), float("inf"), float("-inf")])
def test_credit_diff_formatter_omits_1m_when_non_finite(bad_change: float) -> None:
    assert (
        _format_credit_spread_diff(_side(380, 50), _side(99, bad_change))
        == f" ├─ {_LABEL}: 281 bps"
    )


@pytest.mark.parametrize("payload", [{}, None, "bad"])
def test_credit_diff_legacy_malformed_payload_no_crash(payload: Any) -> None:
    assert _diff_line(credit_spreads=payload) == f" ├─ {_LABEL}: {_MISSING_MSG}"


def test_credit_diff_missing_credit_spreads_key_no_crash() -> None:
    assert _diff_line() == f" ├─ {_LABEL}: {_MISSING_MSG}"


def test_credit_diff_field_length_true_worst_case() -> None:
    # 沿用 test_market_ted_row worst-case 全極值，並讓 HY、IG 與差值皆為 4 位數＋4 位數 1M 變動
    value = _field(
        wti=199.99,
        rrp=2500.0,
        rrp_change_30d=12345.6,
        fed_balance=99.99,
        fear_greed=100.0,
        uer=14.7,
        sahm_rule=-10.55,
        sahm_rule_date="2026-09-01",
        credit_spreads={
            "hy": _side(3998, -1999, "2020-01-01"),
            "ig": _side(1999, 1999, "2020-01-01"),
        },
        core_is_expired=True,
        core_cache_age_seconds=999 * _DAY,
        fedwatch_probability=1.0,
        fedwatch_is_fallback=True,
        fedwatch_details={
            "meeting_date": "2026-12-09",
            "prob_maintain": 100.0,
            "prob_hike": 100.0,
            "prob_cut": 100.0,
            "prob_hike_25": 100.0,
            "prob_hike_50": 100.0,
            "ladder_saturated": True,
            "source": "CBOT ZQ",
        },
        cpi_actual=-10.1,
        cpi_expected=10.1,
        cpi_is_fallback=True,
        ted_spread=99.99,
        ted_is_fallback=True,
    )
    assert len(value) <= 1024
    assert "1999 bps (1M -3998)" in value
    assert value.endswith("可能有落差。\n```")
