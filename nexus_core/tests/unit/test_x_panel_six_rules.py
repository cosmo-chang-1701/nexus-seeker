"""/x 面板六項共用防護規則的接線（宏觀／VWAP／週選／STO／財報／fail-closed）。"""

from types import SimpleNamespace
from typing import Any

import pytest

from market_analysis import x_guards as g
from market_analysis.push_engine.sto_cap import StoCapRecord

from .test_x_panel_embed_budget import _mrvl_data, _render_at_night, _total_chars
from .test_x_panel_golden_snapshot import _event
from .test_x_panel_occam_layout import (
    AFTER_CLOSE,
    INTRADAY,
    _all,
    _exempt,
    _fold,
    _no_calendar_db,  # noqa: F401  （autouse fixture）
    _render,
)

_DEEP = g.MacroState("B", -1.32, "DEEP")


def _earnings(tte_hours: float) -> SimpleNamespace:
    return SimpleNamespace(type="EARNINGS", tte_hours=tte_hours, is_released=False)


def _intraday(**over: Any) -> Any:
    return _render(_exempt(**over), INTRADAY, True)


def _cap(
    status: str, dte: int = 7, strike: float = 10_000.0, expiry: str = "2026-12-18"
) -> StoCapRecord:
    return StoCapRecord(
        symbol="NET",
        expiry=expiry,
        strike=strike,
        detected_trade_date="2026-12-01",
        dte_at_detection=dte,
        dte_bucket=g.classify_sto_dte_bucket(dte),
        status=status,  # type: ignore[arg-type]
        sto_volume=5000,
        prev_day_oi=1000,
    )


def _head(embed: Any) -> str:
    return str(embed.description).split("（阻擋")[0]


def test_baseline_is_priority() -> None:
    assert _intraday().description.startswith("🚦 判定: 🥇 優先追蹤（Skew 豁免")


def test_label_priority_order() -> None:
    """數據降級 > 宏觀覆寫 > VWAP > 其他阻擋，依序移除上層條件。"""
    vwap = {"session_vwap": 10_000.0, "session_vwap_date": INTRADAY.date()}
    nfp = {"catalysts": [_event("非農就業人數", 40.0)]}
    full = _intraday(max_pain_degraded=True, **vwap, **nfp)
    assert _head(full) == f"🚦 判定: {g.LABEL_DATA_DEGRADED}"
    data = _exempt(max_pain_degraded=True, **vwap)
    data["macro_state"] = _DEEP
    degraded = _render(data, INTRADAY, True)
    assert _head(degraded) == f"🚦 判定: {g.LABEL_DATA_DEGRADED}"
    assert "數據降級（MP 降級）" in degraded.description
    assert "宏觀負 Gamma（B 深負（緩衝 −1.32%））" in degraded.description

    data = _exempt(**vwap)
    data["macro_state"] = _DEEP
    assert _head(_render(data, INTRADAY, True)) == (
        f"🚦 判定: {g.LABEL_MACRO_OVERRIDE}"
    )
    assert _head(_intraday(**vwap)) == f"🚦 判定: {g.LABEL_BELOW_VWAP}"
    assert _head(_intraday(**nfp)) == "🚦 判定: ⏸ 觀察名單"


@pytest.mark.parametrize("state", [g.UNKNOWN_MACRO, g.MacroState("B", -0.4, "SHALLOW")])
def test_priority_requires_regime_a(state: g.MacroState) -> None:
    data = _exempt()
    data["macro_state"] = state
    assert _render(data, INTRADAY, True).description == "🚦 判定: ✅ 追蹤名單"


def _split_gex(le2: float, gt2: float) -> dict[str, Any]:
    data = _exempt()
    data["gex_profile_data"].update(net_gex_dte_le2=le2, net_gex_dte_gt2=gt2)
    return data


def test_weekly_dominated_removes_priority() -> None:
    embed = _render(_split_gex(6.0e6, 4.0e6), INTRADAY, True)
    assert "🥇" not in embed.description
    assert f"{g.BADGE_WEEKLY_DOMINATED} 佔比 60%" in _all(embed)


@pytest.mark.parametrize("now, intraday", [(INTRADAY, True), (AFTER_CLOSE, False)])
def test_weekly_badge_absent(now: Any, intraday: bool) -> None:
    # 盤中但佔比不足；盤後即使佔比高也不判定
    data = _split_gex(4.0e6, 6.0e6) if intraday else _split_gex(9.0e6, 1.0e6)
    assert g.BADGE_WEEKLY_DOMINATED not in _all(_render(data, now, intraday))


@pytest.mark.parametrize(
    "status, dte",
    [
        ("PROVISIONAL_CAP_WARNING", 7),
        ("INTRAWEEK_PRESSURE", 3),
        ("INTRAWEEK_PRESSURE", 4),
        ("WEEKLY_PIN_NOISE", 2),
    ],
)
def test_unconfirmed_sto_does_not_block(status: str, dte: int) -> None:
    embed = _intraday(sto_cap_records=(_cap(status, dte),))
    assert embed.description.startswith("🚦 判定: 🥇")


def test_confirmed_sto_blocks_only_above_spot() -> None:
    blocked = _intraday(sto_cap_records=(_cap("CONFIRMED_HARD_CAP"),))
    assert f"{g.TEXT_STO_HARD_CAP} $10000" in blocked.description
    assert _head(blocked) == "🚦 判定: ⏸ 觀察名單"
    below = _intraday(sto_cap_records=(_cap("CONFIRMED_HARD_CAP", strike=1.0),))
    assert below.description.startswith("🚦 判定: 🥇")


def test_expired_confirmed_sto_does_not_block() -> None:
    expired = _cap("CONFIRMED_HARD_CAP", expiry="2026-12-01")
    embed = _intraday(sto_cap_records=(expired,))
    assert embed.description.startswith("🚦 判定: 🥇")


def test_missing_gex_fails_closed_intraday() -> None:
    embed = _intraday(gex_profile_data=None)
    assert _head(embed) == f"🚦 判定: {g.LABEL_DATA_DEGRADED}"
    assert "GEX 資料缺失" in embed.description


@pytest.mark.parametrize(
    "enabled, ok, note",
    [
        (False, True, g.TEXT_STO_UNTRACKED),
        (True, False, g.TEXT_STO_UNKNOWN),
        (True, True, None),
    ],
)
def test_sto_tracking_note_in_fold(enabled: bool, ok: bool, note: Any) -> None:
    embed = _intraday(sto_tracking_enabled=enabled, sto_cap_records_ok=ok)
    assert embed.description.startswith("🚦 判定: 🥇")
    if note is None:
        assert "STO 封頂未追蹤" not in _fold(embed)
        assert "STO 狀態未知" not in _fold(embed)
    else:
        assert note in _fold(embed)


def test_earnings_lock_blocks_and_warn_only_annotates() -> None:
    locked = _intraday(catalysts=[_earnings(70.0)])
    assert "🚨 財報地雷鎖 (E:70h)" in locked.description
    warned = _intraday(catalysts=[_earnings(120.0)])
    assert "財報" not in warned.description
    assert "事件警示: ⚠️ 財報前夕避險期 (E:5d｜防範機構 Put 壓盤)" in _all(warned)


@pytest.mark.parametrize(
    "over, label, reason",
    [
        ({"uoa_fetch_failed": True}, g.LABEL_DATA_DEGRADED, "UOA 抓取失敗"),
        ({"uoa_age_seconds": 1801.0}, g.LABEL_CACHE_STALE, "UOA 快取逾時"),
    ],
)
def test_uoa_failure_or_age_fails_closed_intraday(
    over: dict[str, Any], label: str, reason: str
) -> None:
    embed = _intraday(**over)
    assert _head(embed) == f"🚦 判定: {label}"
    assert reason in embed.description


def test_missing_matrix_fails_closed() -> None:
    embed = _intraday(squeeze_eval=None)
    assert "數據降級（MTF D 缺失／MTF 15m 缺失）" in embed.description


def test_rth_locked_title() -> None:
    data = _exempt()
    data["gex_profile_data"].update(
        _rth_locked=True, _data_ts=INTRADAY.replace(hour=16, minute=0).timestamp()
    )
    embed = _render(data, AFTER_CLOSE, False)
    assert "RTH 快照 16:00" in embed.title
    assert "舊快照" not in embed.title


def test_all_new_texts_stay_within_budget() -> None:
    """六項規則的新文字同時出現時，不得觸發 5800 字靜默丟欄。"""
    data = _mrvl_data()
    data.update(
        macro_state=_DEEP,
        max_pain_degraded=True,
        sto_cap_records=(_cap("CONFIRMED_HARD_CAP"),),
        sto_tracking_enabled=False,
        sto_cap_records_ok=False,
        catalysts=[_earnings(120.0)],
    )
    data["gex_profile_data"].update(net_gex_dte_le2=9.0, net_gex_dte_gt2=1.0)
    embed = _render_at_night(data)
    assert len(embed.to_dict()["fields"]) == len(embed.fields)
    assert _total_chars(embed) <= 4400
