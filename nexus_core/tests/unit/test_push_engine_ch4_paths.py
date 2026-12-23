"""通道 4 准入路徑（A／B）、催化劑標註、財報 72 小時隔離與保本鎖文字。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from cogs.trading.push_engine_ch1 import _diagnostics
from market_analysis.push_engine.ch1_mechanisms import empty_pin_result
from market_analysis.push_engine.channel4_catalyst_rebound import (
    CatalystEvidence,
    Ch4Evaluation,
    evaluate_channel4,
)
from market_analysis.push_engine.common import MomentumSnapshot
from market_analysis.regime_profile import (
    REGIME_PROFILE_AGGRESSIVE,
    REGIME_PROFILE_CONSERVATIVE,
    RegimeRiskProfile,
)
from tests.unit.test_push_engine_channel4 import (
    NOW_ET,
    REGIME_A,
    REGIME_C,
    VALID_CATALYST,
    _base_inputs,
)
from tests.unit.test_push_engine_dry_run_ch1 import snapshot

_PATH_B = MomentumSnapshot(d=1.2, m65=0.5, m15=0.4)
_PATH_A = MomentumSnapshot(d=-3.0, d_color="Golden", m65=-0.5, m15=0.4)
_NEITHER = MomentumSnapshot(d=-3.0, d_color="LightBlue", m65=-0.5, m15=0.4)
_ANNOTATION = "催化劑標註：Tier-1 投行升評（僅標註，不作准入條件）"


def _eval(
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE, **over: Any
) -> Ch4Evaluation:
    fields: dict[str, Any] = {"momentum": _PATH_B, "catalyst": CatalystEvidence()}
    fields.update(over)
    result = evaluate_channel4(
        _base_inputs(**fields), REGIME_A, NOW_ET, profile=profile
    )
    assert isinstance(result, Ch4Evaluation)
    return result


def test_path_b_takes_precedence_over_path_a() -> None:
    r = _eval()
    assert r.status == "ENTRY"
    assert r.ch4_path == "B"
    assert r.momentum_path_a is False
    assert not any("催化劑標註" in n for n in r.notes)


def test_path_a_from_golden_negative_daily_momentum() -> None:
    r = _eval(momentum=_PATH_A)
    assert r.status == "ENTRY", r.reasons
    assert r.ch4_path == "A"
    assert r.momentum_path_a is True
    assert r.entry_kind == "CH4_DUAL_RESONANCE"


def test_valid_catalyst_does_not_open_entry() -> None:
    r = _eval(momentum=_NEITHER, catalyst=VALID_CATALYST)
    assert r.status == "VETOED"
    assert r.ch4_path is None
    assert r.entry_kind is None
    assert r.reasons == (
        "鎖 1 未過：路徑 A（日線 D > 0、綠點或由負收斂轉強）與路徑 B（65m > 0 且 15m > 0）皆未成立",
    )
    assert _ANNOTATION in r.notes


def test_valid_catalyst_annotates_path_b_entry() -> None:
    r = _eval(catalyst=VALID_CATALYST)
    assert r.status == "ENTRY"
    assert r.ch4_path == "B"
    assert _ANNOTATION in r.notes


def test_earnings_in_three_days_is_vetoed_with_path_kept() -> None:
    r = _eval(earnings_date=NOW_ET.date() + timedelta(days=3))
    assert r.status == "VETOED"
    assert r.ch4_path == "B"
    assert r.reasons == ("財報隔離：距財報 3 天（≤ 3 天，通道 4 ≈ 72 小時內）",)


@pytest.mark.parametrize(
    ("momentum", "profile", "trigger"),
    [
        (_PATH_A, REGIME_PROFILE_CONSERVATIVE, "+3.0%"),
        (_PATH_A, REGIME_PROFILE_AGGRESSIVE, "+2.5%"),
        (_PATH_B, REGIME_PROFILE_CONSERVATIVE, "+2.5%"),
        (_PATH_B, REGIME_PROFILE_AGGRESSIVE, "+2.5%"),
    ],
)
def test_breakeven_note_follows_path_and_profile(
    momentum: MomentumSnapshot, profile: RegimeRiskProfile, trigger: str
) -> None:
    r = _eval(profile, momentum=momentum)
    notes = [n for n in r.notes if "保本鎖" in n]
    assert len(notes) == 1
    assert f"浮盈 {trigger} 且達 +1R 或 1.0×ATR(1D) 後才上移保本鎖" in notes[0]


def test_blocked_result_has_no_path() -> None:
    r = evaluate_channel4(_base_inputs(), REGIME_C, NOW_ET)
    assert isinstance(r, Ch4Evaluation)
    assert r.status == "BLOCKED"
    assert r.ch4_path is None


@pytest.mark.parametrize(
    ("momentum", "path", "path_a"), [(_PATH_A, "A", True), (_PATH_B, "B", False)]
)
def test_diagnostics_record_ch4_path(
    momentum: MomentumSnapshot, path: str, path_a: bool
) -> None:
    diag = _diagnostics(
        snapshot("NVDA", NOW_ET),
        empty_pin_result("NOT_APPLICABLE", "測試"),
        earnings=None,
        evaluation=_eval(momentum=momentum),
    )
    assert diag["ch4_path"] == path
    assert diag["momentum_path_a"] is path_a
