"""HY OAS 三段式曝險節流閥於執行期服務與分析師簡報之接線單元測試。"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any, Iterator, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import database
import market_time
from cogs.analyst_agent import AnalystAgent
from cogs.trading.after_market import AfterMarketCog
from database.hy_oas_state import save_hy_oas_state
from database.mdd_guard_state import load_mdd_state
from database.regime_profile_state import load_profile_state, save_profile_state
from market_analysis import x_guards as xg
from market_analysis.hy_oas_throttle import (
    HY_OAS_UNAVAILABLE_STATE,
    TIER_CAUTION,
    TIER_NORMAL,
    TIER_REDUCE,
    TIER_SYSTEMIC,
    HyOasState,
    HyOasTier,
)
from market_analysis.index_microstructure import MarketRegimeInputs
from market_analysis.mdd_guard import STATE_YELLOW, MddView
from market_analysis.regime_profile import (
    PROFILE_MODE_AUTO,
    REASON_HY_OAS_LOCKED,
    REGIME_PROFILE_AGGRESSIVE,
    REGIME_PROFILE_CONSERVATIVE,
    ProfileSelectorState,
)
from market_time import ny_tz
from services import (
    downside_risk_service,
    macro_state_service,
    mdd_guard_service,
    regime_profile_service,
    wall_break_entry_service,
)
from services.core_rotation_service import RotationMarketContext, UserAllocation

_UID = 905101
_D0 = date(2026, 12, 10)
_D1 = date(2026, 12, 11)


def _hy_state(
    tier: HyOasTier = TIER_NORMAL,
    *,
    locked: bool = False,
    pending: Optional[HyOasTier] = None,
    breach_days: int = 0,
    recovery_days: int = 0,
    hy_oas: float = 350.0,
    hy_oas_1m: float = 10.0,
) -> HyOasState:
    return HyOasState(
        effective_tier=tier,
        raw_tier=tier,
        pending_tier=pending,
        consecutive_breach_days=breach_days,
        hysteresis_locked=locked,
        recovery_streak_days=recovery_days,
        last_fred_date=_D1,
        hy_oas=hy_oas,
        hy_oas_1m=hy_oas_1m,
        ig_oas=110.0,
        ig_oas_1m=12.0,
        hy_ig_spread=hy_oas - 110.0,
        hy_ig_spread_1m=hy_oas_1m - 12.0,
        vts_ratio=0.92,
        reason="測試狀態",
    )


def _agg_selector(last_regime: str = "A") -> ProfileSelectorState:
    return ProfileSelectorState(
        entry_profile="AGGRESSIVE",
        guard_profile="AGGRESSIVE",
        upgrade_streak=3,
        last_observed_trade_date=_D0,
        reason_code="ACTIVE",
        last_regime=last_regime,
    )


# ---------------------------------------------------------------------------
# 1. regime_profile_service.py
# ---------------------------------------------------------------------------


@pytest.fixture
def _clean_profile_tables(db_conn: Any) -> Iterator[None]:
    db_conn.execute("DELETE FROM hy_oas_state")
    db_conn.execute("DELETE FROM regime_profile_state")
    db_conn.execute("DELETE FROM user_settings WHERE user_id = ?", (_UID,))
    db_conn.commit()
    yield
    db_conn.execute("DELETE FROM hy_oas_state")
    db_conn.execute("DELETE FROM regime_profile_state")
    db_conn.execute("DELETE FROM user_settings WHERE user_id = ?", (_UID,))
    db_conn.commit()


@pytest.mark.asyncio
async def test_regime_profile_service_normal_allows_aggressive(
    _clean_profile_tables: None,
) -> None:
    database.upsert_user_config(_UID, regime_profile_mode=PROFILE_MODE_AUTO)
    await save_profile_state(_UID, _agg_selector())
    await save_hy_oas_state(_hy_state(TIER_NORMAL))

    entry = await regime_profile_service.get_entry_profile(
        _UID, live_regime="A", live_unlock_aggressive_equity=True
    )
    guard = await regime_profile_service.get_guard_profile(_UID)
    desc = regime_profile_service.describe_for_settings(_UID)

    assert entry == REGIME_PROFILE_AGGRESSIVE
    assert guard == REGIME_PROFILE_AGGRESSIVE
    assert "HY OAS" not in desc


@pytest.mark.asyncio
async def test_regime_profile_service_caution_clamps_guard_to_conservative(
    _clean_profile_tables: None,
) -> None:
    database.upsert_user_config(_UID, regime_profile_mode=PROFILE_MODE_AUTO)
    await save_profile_state(_UID, _agg_selector())
    await save_hy_oas_state(_hy_state(TIER_CAUTION, hy_oas=430.0, hy_oas_1m=65.0))

    guard = await regime_profile_service.get_guard_profile(_UID)
    desc = regime_profile_service.describe_for_settings(_UID)

    assert guard == REGIME_PROFILE_CONSERVATIVE
    assert guard is not None
    assert guard.mdd_yellow_dd == pytest.approx(-0.065)
    assert guard.mdd_red_dd == pytest.approx(-0.090)
    assert "HY OAS 節流：🟡 警戒降速" in desc
    assert "進場：基準（原因：HY OAS 節流鎖定基準模式" in desc
    # MDD 燈號與清倉仍用持久化的擴張版 guard，須如實顯示
    assert "MDD 門檻：擴張（降檔遲滯" in desc


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hy_state", "expected_badge", "expect_countdown"),
    [
        (
            _hy_state(TIER_REDUCE, locked=False, hy_oas=460.0, hy_oas_1m=80.0),
            "🟠 實質減碼",
            False,
        ),
        (
            _hy_state(
                TIER_REDUCE, locked=True, recovery_days=3, hy_oas=410.0, hy_oas_1m=20.0
            ),
            "🟠 實質減碼",
            True,
        ),
        (
            _hy_state(
                TIER_NORMAL, locked=True, recovery_days=2, hy_oas=405.0, hy_oas_1m=15.0
            ),
            "🟠 實質減碼",
            True,
        ),
        (
            _hy_state(
                TIER_SYSTEMIC,
                locked=True,
                recovery_days=0,
                hy_oas=575.0,
                hy_oas_1m=130.0,
            ),
            "🔴 系統性壓力",
            True,
        ),
    ],
)
async def test_regime_profile_service_locked_tiers_force_conservative(
    _clean_profile_tables: None,
    hy_state: HyOasState,
    expected_badge: str,
    expect_countdown: bool,
) -> None:
    database.upsert_user_config(_UID, regime_profile_mode=PROFILE_MODE_AUTO)
    await save_profile_state(_UID, _agg_selector())
    await save_hy_oas_state(hy_state)

    entry = await regime_profile_service.get_entry_profile(
        _UID, live_regime="A", live_unlock_aggressive_equity=True
    )
    guard = await regime_profile_service.get_guard_profile(_UID)
    desc = regime_profile_service.describe_for_settings(_UID)

    assert entry == REGIME_PROFILE_CONSERVATIVE
    assert guard == REGIME_PROFILE_CONSERVATIVE
    assert f"HY OAS 節流：{expected_badge}" in desc
    if expect_countdown:
        assert f"非對稱恢復倒數 {hy_state.recovery_streak_days}/5 日" in desc
    else:
        assert "非對稱恢復倒數" not in desc


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "err",
    [sqlite3.OperationalError("db locked"), ValueError("corrupted hy_oas_state")],
)
async def test_regime_profile_service_hy_oas_db_error_fails_closed(
    _clean_profile_tables: None,
    err: Exception,
) -> None:
    database.upsert_user_config(_UID, regime_profile_mode=PROFILE_MODE_AUTO)
    await save_profile_state(_UID, _agg_selector())

    with (
        patch("services.hy_oas_service.load_hy_oas_state", side_effect=err),
        patch("services.regime_profile_service.load_hy_oas_state", side_effect=err),
    ):
        entry = await regime_profile_service.get_entry_profile(
            _UID, live_regime="A", live_unlock_aggressive_equity=True
        )
        guard = await regime_profile_service.get_guard_profile(_UID)
        desc = regime_profile_service.describe_for_settings(_UID)

    assert entry == REGIME_PROFILE_CONSERVATIVE
    # 讀取失敗不得收緊清倉線：守門沿用持久化參數組
    assert guard == REGIME_PROFILE_AGGRESSIVE
    assert "HY OAS 節流狀態讀取失敗" in desc
    assert "黃燈以上或遲滯鎖定" not in desc


# ---------------------------------------------------------------------------
# 2. mdd_guard_service.py
# ---------------------------------------------------------------------------


def _seed_nav(db_conn: Any, drawdowns: dict[date, float], uid: int = _UID) -> None:
    prev_day: Optional[date] = None
    prev_close = 0.0
    for day, dd in drawdowns.items():
        close = 100.0 * (1.0 + dd)
        payload = {
            "shares": {"AAA": 10.0},
            "closes": {"AAA": close},
            "mdd": {
                "v": 1,
                "ok": True,
                "base_date": None if prev_day is None else prev_day.isoformat(),
                "returns": (
                    {} if prev_day is None else {"AAA": close / prev_close - 1.0}
                ),
            },
        }
        db_conn.execute(
            "INSERT OR REPLACE INTO portfolio_nav_daily "
            "(user_id, date, nav, positions_json) VALUES (?, ?, ?, ?)",
            (uid, day.isoformat(), 10.0 * close, json.dumps(payload)),
        )
        prev_day, prev_close = day, close
    db_conn.commit()


def _bot() -> MagicMock:
    bot = MagicMock()
    bot._is_leader_instance = True
    return bot


@pytest.mark.asyncio
async def test_mdd_eod_job_refreshes_hy_oas_and_forces_conservative_selector(
    db_conn: Any, _clean_profile_tables: None
) -> None:
    database.upsert_user_config(_UID, regime_profile_mode=PROFILE_MODE_AUTO)
    await save_profile_state(_UID, _agg_selector())
    # -9.5% 回撤在一般情況會保留 GUARD_HOLD=AGGRESSIVE，但 HY OAS REDUCE 須強制壓回雙基準
    _seed_nav(db_conn, {_D0: 0.0, _D1: -0.095})

    hy_reduce = _hy_state(TIER_REDUCE, locked=True, recovery_days=1, hy_oas=465.0)
    inputs = MarketRegimeInputs(
        regime="A",
        vix=15.0,
        vts_ratio=0.90,
        spy_spot=612.0,
        gamma_flip=600.0,
        computed_at=0.0,
    )
    refresh_mock = AsyncMock(return_value=hy_reduce)

    with (
        patch.object(mdd_guard_service, "refresh_and_evaluate_hy_oas", refresh_mock),
        patch.object(mdd_guard_service, "notify", AsyncMock(return_value=True)),
        patch.object(
            downside_risk_service, "get_users_with_positions", return_value=[_UID]
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch.object(market_time, "is_nyse_trading_day", lambda d: d.weekday() < 5),
        patch(
            "market_analysis.index_microstructure.get_market_regime_inputs",
            AsyncMock(return_value=inputs),
        ),
        patch(
            "market_analysis.trading_orchestration.is_covered_call_unlock_allowed",
            AsyncMock(return_value=True),
        ),
    ):
        await mdd_guard_service.run_mdd_eod_job(_bot(), _D1)

    refresh_mock.assert_awaited_once()
    sel = load_profile_state(_UID)
    assert sel is not None
    assert sel.entry_profile == "CONSERVATIVE"
    assert sel.guard_profile == "CONSERVATIVE"
    assert sel.reason_code == REASON_HY_OAS_LOCKED
    # 當次 MDD 判定仍使用先前已持久化的 AGGRESSIVE guard，未削弱或突變既有守門語意
    mdd = load_mdd_state(_UID)
    assert mdd is not None
    assert mdd.state == "NORMAL"


@pytest.mark.asyncio
async def test_mdd_eod_job_hy_oas_failure_never_blocks_mdd_judgement(
    db_conn: Any, _clean_profile_tables: None
) -> None:
    database.upsert_user_config(_UID, regime_profile_mode=PROFILE_MODE_AUTO)
    await save_profile_state(
        _UID,
        ProfileSelectorState(
            "CONSERVATIVE", "CONSERVATIVE", 0, _D0, "MODE_LOCKED", "A"
        ),
    )
    _seed_nav(db_conn, {_D0: 0.0, _D1: -0.07})

    notify_mock = AsyncMock(return_value=True)
    with (
        patch.object(
            mdd_guard_service,
            "refresh_and_evaluate_hy_oas",
            AsyncMock(side_effect=RuntimeError("fred down")),
        ),
        patch.object(
            mdd_guard_service,
            "get_hy_oas_state",
            AsyncMock(side_effect=RuntimeError("db down")),
        ),
        patch.object(mdd_guard_service, "notify", notify_mock),
        patch.object(
            downside_risk_service, "get_users_with_positions", return_value=[_UID]
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch.object(market_time, "is_nyse_trading_day", lambda d: d.weekday() < 5),
        patch(
            "market_analysis.index_microstructure.get_market_regime_inputs",
            AsyncMock(return_value=None),
        ),
        patch(
            "market_analysis.trading_orchestration.is_covered_call_unlock_allowed",
            AsyncMock(return_value=False),
        ),
    ):
        await mdd_guard_service.run_mdd_eod_job(_bot(), _D1)

    mdd = load_mdd_state(_UID)
    assert mdd is not None and mdd.state == STATE_YELLOW
    notify_mock.assert_awaited_once()


# ---------------------------------------------------------------------------
# 3. macro_state_service.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_macro_state_service_hy_oas_tiers_clamping_and_fallback() -> None:
    macro_state_service.reset_last_good()
    inputs = MarketRegimeInputs(
        regime="A",
        vix=15.0,
        vts_ratio=0.92,
        spy_spot=102.0,
        gamma_flip=100.0,
        computed_at=0.0,
    )
    mdd_ok = MddView("NORMAL", "NORMAL", True, None, 0, -0.01)

    with (
        patch(
            "market_analysis.index_microstructure.get_market_regime_inputs",
            AsyncMock(return_value=inputs),
        ),
        patch(
            "services.mdd_guard_service.get_effective_mdd_view",
            AsyncMock(return_value=mdd_ok),
        ),
        patch(
            "services.regime_profile_service.get_guard_profile",
            AsyncMock(return_value=REGIME_PROFILE_AGGRESSIVE),
        ),
    ):
        # NORMAL（已評估）：保留 AGGRESSIVE 並附加常態徽章
        with patch.object(
            macro_state_service,
            "get_hy_oas_state",
            AsyncMock(return_value=_hy_state(TIER_NORMAL)),
        ):
            st_norm = await macro_state_service.get_shared_macro_state(_UID)
        assert st_norm.risk_mode == "AGGRESSIVE"
        assert st_norm.allow_channel1 is True
        assert "HY OAS 🟢 常態區" in st_norm.detail_label

        # CAUTION：夾為 CONSERVATIVE (10.0%)
        with patch.object(
            macro_state_service,
            "get_hy_oas_state",
            AsyncMock(return_value=_hy_state(TIER_CAUTION, hy_oas=430.0)),
        ):
            st_caut = await macro_state_service.get_shared_macro_state(_UID)
        assert st_caut.risk_mode == "CONSERVATIVE"
        assert st_caut.mdd_design_target_pct == pytest.approx(10.0)
        assert "HY OAS 🟡 警戒降速" in st_caut.detail_label

        # REDUCE + 遲滯鎖定：夾為 CONSERVATIVE，關閉積極權益，顯示恢復倒數
        with patch.object(
            macro_state_service,
            "get_hy_oas_state",
            AsyncMock(
                return_value=_hy_state(
                    TIER_REDUCE, locked=True, recovery_days=3, hy_oas=465.0
                )
            ),
        ):
            st_red = await macro_state_service.get_shared_macro_state(_UID)
        assert st_red.risk_mode == "CONSERVATIVE"
        assert st_red.unlock_aggressive_equity is False
        assert "HY OAS 🟠 實質減碼（恢復 3/5 日）" in st_red.detail_label
        assert xg.macro_override_active(st_red) is False

        # SYSTEMIC：全面封鎖 Tier 1／通道 4 並觸發 macro_override_active
        with patch.object(
            macro_state_service,
            "get_hy_oas_state",
            AsyncMock(return_value=_hy_state(TIER_SYSTEMIC, hy_oas=580.0)),
        ):
            st_sys = await macro_state_service.get_shared_macro_state(_UID)
        assert st_sys.risk_mode == "CONSERVATIVE"
        assert st_sys.allow_channel1 is False
        assert st_sys.allow_channel4 is False
        assert xg.macro_override_active(st_sys) is True
        assert "HY OAS 🔴 系統性壓力" in st_sys.detail_label

        # get_hy_oas_state 拋例外時仍安全回傳（不回 UNKNOWN）
        with patch.object(
            macro_state_service,
            "get_hy_oas_state",
            AsyncMock(side_effect=RuntimeError("boom")),
        ):
            st_err = await macro_state_service.get_shared_macro_state(_UID)
        assert st_err.regime == "A"
        assert st_err.hy_oas_state is None


# ---------------------------------------------------------------------------
# 4. wall_break_entry_service.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wall_break_entry_service_hy_oas_reduce_and_systemic() -> None:
    inputs = MarketRegimeInputs(
        regime="A",
        vix=15.0,
        vts_ratio=0.92,
        spy_spot=612.0,
        gamma_flip=600.0,
        computed_at=0.0,
    )

    with patch(
        "services.wall_break_entry_service.index_microstructure.get_market_regime_inputs",
        AsyncMock(return_value=inputs),
    ):
        with patch.object(
            wall_break_entry_service,
            "get_hy_oas_state",
            AsyncMock(return_value=_hy_state(TIER_SYSTEMIC, hy_oas=580.0)),
        ):
            dec_sys = await wall_break_entry_service._load_regime("NVDA")
        assert dec_sys.allow_channel1 is False
        assert dec_sys.suspected_regime_c is True
        assert dec_sys.hy_oas_tier == TIER_SYSTEMIC

        with patch.object(
            wall_break_entry_service,
            "get_hy_oas_state",
            AsyncMock(
                return_value=_hy_state(TIER_REDUCE, locked=True, recovery_days=2)
            ),
        ):
            dec_red = await wall_break_entry_service._load_regime("NVDA")
        assert dec_red.regime == "A"
        assert dec_red.allow_channel1 is True
        assert dec_red.unlock_aggressive_equity is False
        assert dec_red.hy_oas_tier == TIER_REDUCE

        # fail-safe
        with patch.object(
            wall_break_entry_service,
            "get_hy_oas_state",
            AsyncMock(side_effect=RuntimeError("boom")),
        ):
            dec_err = await wall_break_entry_service._load_regime("NVDA")
        assert dec_err.regime == "A"
        assert dec_err.allow_channel1 is True
        assert dec_err.unlock_aggressive_equity is False


# ---------------------------------------------------------------------------
# 5. analyst_agent.py
# ---------------------------------------------------------------------------


_NO_MARKET = RotationMarketContext(
    False,
    ("測試",),
    None,
    None,
    None,
    None,
    None,
    datetime(2026, 12, 23, 9, 0, tzinfo=ny_tz),
)
_NO_ALLOCATION = UserAllocation(
    "INSUFFICIENT_DATA", None, None, None, False, None, ("測試",)
)


def _make_agent() -> AnalystAgent:
    with patch("discord.ext.tasks.Loop.start"):
        return AnalystAgent(MagicMock())


@pytest.fixture
def tier2_reads() -> Iterator[None]:
    """Tier 2 狀態行的帳戶讀取替身：全部健康、空手。"""
    with (
        patch(
            "services.mdd_guard_service.get_effective_mdd_view",
            AsyncMock(
                return_value=MddView("NORMAL", "NORMAL", True, None, 0, 0.0, _D1)
            ),
        ),
        patch(
            "services.escape_valve_service.get_escape_valve_entry_block",
            AsyncMock(return_value=None),
        ),
        patch(
            "services.stock_slot_service.load_valued_lots",
            AsyncMock(return_value=()),
        ),
        patch(
            "services.stock_slot_service.load_slot_counts",
            AsyncMock(return_value=None),
        ),
        patch(
            "services.account_snapshot.load_account_snapshot",
            AsyncMock(return_value=SimpleNamespace(nav=100_000.0)),
        ),
    ):
        yield


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hy_state", "expected_snippets"),
    [
        (
            _hy_state(TIER_NORMAL),
            ["HY OAS 降速器：🟢 常態區", "Tier 2：開放"],
        ),
        (
            _hy_state(TIER_CAUTION, hy_oas=430.0, hy_oas_1m=65.0),
            [
                "HY OAS 降速器：🟡 警戒降速",
                "HY OAS 動作旗標：退出 +2x ETF（QLD／SSO）",
                "Tier 2：關閉（0%）",
            ],
        ),
        (
            _hy_state(
                TIER_REDUCE, locked=True, recovery_days=2, hy_oas=465.0, hy_oas_1m=82.0
            ),
            [
                "HY OAS 降速器：🟠 實質減碼",
                "非對稱恢復倒數 2/5 日",
                "退出 +2x ETF（QLD／SSO）／維持 BOXX ≥ 20%",
                "Tier 2：關閉（0%）",
            ],
        ),
        (
            _hy_state(TIER_SYSTEMIC, hy_oas=570.0, hy_oas_1m=125.0),
            [
                "HY OAS 降速器：🔴 系統性壓力",
                "禁止任何多頭加碼與新倉（高度疑似體制 C 風險）",
                "Tier 2：關閉（0%）",
            ],
        ),
    ],
)
async def test_analyst_build_regime_status_field_hy_oas_tiers(
    tier2_reads: None,
    hy_state: HyOasState,
    expected_snippets: list[str],
) -> None:
    agent = _make_agent()
    inputs = MarketRegimeInputs(
        regime="A",
        vix=16.0,
        vts_ratio=0.90,
        spy_spot=612.0,
        gamma_flip=600.0,
        computed_at=0.0,
    )
    sel = _agg_selector(last_regime="A")

    with (
        patch(
            "market_analysis.index_microstructure.get_market_regime_inputs",
            AsyncMock(return_value=inputs),
        ),
        patch(
            "market_analysis.trading_orchestration.is_covered_call_unlock_allowed",
            AsyncMock(return_value=True),
        ),
        patch(
            "services.regime_profile_service.load_effective_inputs",
            AsyncMock(return_value=(PROFILE_MODE_AUTO, sel, True)),
        ),
        patch(
            "services.regime_profile_service.get_guard_profile",
            AsyncMock(return_value=REGIME_PROFILE_CONSERVATIVE),
        ),
        patch(
            "services.regime_profile_service.get_entry_profile",
            AsyncMock(return_value=REGIME_PROFILE_CONSERVATIVE),
        ),
        patch(
            "services.core_rotation_service.load_live_market_context",
            AsyncMock(return_value=_NO_MARKET),
        ),
        patch(
            "services.core_rotation_service.resolve_user_allocation",
            AsyncMock(return_value=_NO_ALLOCATION),
        ),
        patch(
            "cogs.analyst_agent.get_hy_oas_state",
            AsyncMock(return_value=hy_state),
        ),
    ):
        field = await agent._build_regime_status_field(_UID)

    assert field is not None
    _, value, _ = field
    for snippet in expected_snippets:
        assert snippet in value
    assert len(value) <= 1024


@pytest.mark.asyncio
async def test_analyst_dispatches_pass_hy_oas_state_and_fail_safe() -> None:
    agent = _make_agent()
    hy_state = _hy_state(TIER_REDUCE, locked=True, recovery_days=4, hy_oas=460.0)
    agent._fetch_macro_data = AsyncMock(return_value={})  # type: ignore[method-assign]
    agent.run_fomc_escape_window_analysis = AsyncMock(return_value=None)  # type: ignore[method-assign]
    agent._build_regime_status_field = AsyncMock(  # type: ignore[method-assign]
        return_value=("🧭 雙模態體制與核心輪動", "status", False)
    )
    agent.gather_sector_rotation_data = AsyncMock(  # type: ignore[method-assign]
        return_value={
            "vix": 18.0,
            "vix_tier_name": "Normal",
            "spy_price": 600.0,
            "sectors": [],
            "poly_events": [],
            "spy_max_pain": {},
        }
    )

    with (
        patch(
            "services.calendar_service.calendar_service.update_fedwatch_probability",
            AsyncMock(),
        ),
        patch("cogs.analyst_agent.macro_runner.build_macro_alerts", return_value=[]),
        patch(
            "services.trading_service.TradingService.get_pre_market_alerts_data",
            AsyncMock(return_value={}),
        ),
        patch("database.get_latest_watch_candidates", return_value=[]),
        patch(
            "cogs.analyst_agent.get_last_completed_trading_date",
            return_value="2026-12-10",
        ),
        patch("database.get_all_user_ids", return_value=[_UID]),
        patch("database.is_notification_enabled", return_value=True),
        patch(
            "services.mdd_guard_service.build_mdd_report_field",
            AsyncMock(return_value=("🛡️ 30D 滾動回撤守門", "正常", False)),
        ),
        patch(
            "cogs.analyst_agent.get_hy_oas_state",
            AsyncMock(return_value=hy_state),
        ),
        patch("cogs.embed_builder.build_pre_market_briefing_embed") as mock_pre,
        patch("cogs.analyst_agent.notify", AsyncMock()),
    ):
        await agent.dispatch_pre_market_briefing()

    assert mock_pre.call_args.kwargs["hy_oas_state"] == hy_state

    ctx = SimpleNamespace(enable_analyst_agent=False)
    with (
        patch("database.purge_old_cache", return_value=0),
        patch(
            "services.trading_service.TradingService.get_after_market_report_data",
            AsyncMock(return_value={}),
        ),
        patch("database.get_all_user_ids", return_value=[_UID]),
        patch("database.is_notification_enabled", return_value=True),
        patch("database.get_full_user_context", return_value=ctx),
        patch(
            "services.withdrawal_runway_service.get_runway_display",
            AsyncMock(return_value=(None, False)),
        ),
        patch(
            "services.downside_risk_service.get_downside_snapshots",
            AsyncMock(return_value=([], [])),
        ),
        patch(
            "services.mdd_guard_service.build_mdd_report_field",
            AsyncMock(return_value=("🛡️ 30D 滾動回撤守門", "正常", False)),
        ),
        patch(
            "cogs.analyst_agent.get_hy_oas_state",
            AsyncMock(side_effect=RuntimeError("db error")),
        ),
        patch(
            "cogs.embed_builder.build_post_market_intelligence_embed",
            return_value=[],
        ) as mock_post,
        patch("cogs.analyst_agent.notify_many", AsyncMock()),
    ):
        await agent.dispatch_post_market_intelligence()

    assert mock_post.call_args.kwargs["hy_oas_state"] == HY_OAS_UNAVAILABLE_STATE


@pytest.mark.asyncio
async def test_analyst_dispatches_reuse_loaded_hy_oas_state_across_users() -> None:
    agent = _make_agent()
    uids = [_UID, _UID + 1]
    hy_pre = _hy_state(TIER_CAUTION, hy_oas=430.0, hy_oas_1m=65.0)
    hy_post = _hy_state(TIER_REDUCE, locked=True, recovery_days=2, hy_oas=465.0)

    agent._fetch_macro_data = AsyncMock(return_value={})  # type: ignore[method-assign]
    agent.run_fomc_escape_window_analysis = AsyncMock(return_value=None)  # type: ignore[method-assign]
    agent._build_regime_status_field = AsyncMock(  # type: ignore[method-assign]
        return_value=("🧭 雙模態體制與核心輪動", "status", False)
    )
    agent.gather_sector_rotation_data = AsyncMock(  # type: ignore[method-assign]
        return_value={
            "vix": 18.0,
            "vix_tier_name": "Normal",
            "spy_price": 600.0,
            "sectors": [],
            "poly_events": [],
            "spy_max_pain": {},
        }
    )

    load_pre = AsyncMock(return_value=hy_pre)
    agent._load_hy_oas_safe = load_pre  # type: ignore[method-assign]
    with (
        patch(
            "services.calendar_service.calendar_service.update_fedwatch_probability",
            AsyncMock(),
        ),
        patch("cogs.analyst_agent.macro_runner.build_macro_alerts", return_value=[]),
        patch(
            "services.trading_service.TradingService.get_pre_market_alerts_data",
            AsyncMock(return_value={}),
        ),
        patch("database.get_latest_watch_candidates", return_value=[]),
        patch(
            "cogs.analyst_agent.get_last_completed_trading_date",
            return_value="2026-12-10",
        ),
        patch("database.get_all_user_ids", return_value=uids),
        patch("database.is_notification_enabled", return_value=True),
        patch(
            "services.mdd_guard_service.build_mdd_report_field",
            AsyncMock(return_value=("🛡️ 30D 滾動回撤守門", "正常", False)),
        ),
        patch("cogs.embed_builder.build_pre_market_briefing_embed") as mock_pre,
        patch("cogs.analyst_agent.notify", AsyncMock()),
    ):
        await agent.dispatch_pre_market_briefing()

    assert load_pre.await_count == 1
    assert agent._build_regime_status_field.await_count == 2
    for call, uid in zip(agent._build_regime_status_field.await_args_list, uids):
        assert call.args == (uid,)
        assert call.kwargs["hy_state"] is hy_pre
    assert mock_pre.call_count == 2
    for call in mock_pre.call_args_list:
        assert call.kwargs["hy_oas_state"] is hy_pre

    agent._build_regime_status_field.reset_mock()
    load_post = AsyncMock(return_value=hy_post)
    agent._load_hy_oas_safe = load_post  # type: ignore[method-assign]
    ctx = SimpleNamespace(enable_analyst_agent=False)
    with (
        patch("database.purge_old_cache", return_value=0),
        patch(
            "services.trading_service.TradingService.get_after_market_report_data",
            AsyncMock(return_value={}),
        ),
        patch("database.get_all_user_ids", return_value=uids),
        patch("database.is_notification_enabled", return_value=True),
        patch("database.get_full_user_context", return_value=ctx),
        patch(
            "services.withdrawal_runway_service.get_runway_display",
            AsyncMock(return_value=(None, False)),
        ),
        patch(
            "services.downside_risk_service.get_downside_snapshots",
            AsyncMock(return_value=([], [])),
        ),
        patch(
            "services.mdd_guard_service.build_mdd_report_field",
            AsyncMock(return_value=("🛡️ 30D 滾動回撤守門", "正常", False)),
        ),
        patch(
            "cogs.embed_builder.build_post_market_intelligence_embed",
            return_value=[],
        ) as mock_post,
        patch("cogs.analyst_agent.notify_many", AsyncMock()),
    ):
        await agent.dispatch_post_market_intelligence()

    assert load_post.await_count == 1
    assert agent._build_regime_status_field.await_count == 2
    for call, uid in zip(agent._build_regime_status_field.await_args_list, uids):
        assert call.args == (uid,)
        assert call.kwargs["hy_state"] is hy_post
    assert mock_post.call_count == 2
    for call in mock_post.call_args_list:
        assert call.kwargs["hy_oas_state"] is hy_post


# ---------------------------------------------------------------------------
# 6. after_market.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_after_market_pipeline_passes_hy_oas_state_and_fails_safe() -> None:
    bot = MagicMock()
    bot.get_cog.return_value = None
    with patch("discord.ext.tasks.Loop.start"):
        cog = AfterMarketCog(bot)
    cog.trading_service = MagicMock()
    cog.trading_service.get_after_market_report_data = AsyncMock(
        return_value={
            _UID: {
                "report_lines": [],
                "hedge_analysis": {},
                "runway": None,
                "runway_stale": False,
            }
        }
    )

    hy_state = _hy_state(TIER_SYSTEMIC, hy_oas=580.0)
    with (
        patch(
            "cogs.trading.after_market.get_hy_oas_state",
            AsyncMock(return_value=hy_state),
        ),
        patch("cogs.trading.after_market.create_portfolio_report_embed") as mk_embed,
        patch("cogs.trading.after_market.database"),
    ):
        mk_embed.return_value = MagicMock(fields=[])
        await cog._run_after_market_report_pipeline(dry_run=True)
    assert mk_embed.call_args.kwargs["hy_oas_state"] == hy_state

    with (
        patch(
            "cogs.trading.after_market.get_hy_oas_state",
            AsyncMock(side_effect=RuntimeError("boom")),
        ),
        patch(
            "cogs.trading.after_market.create_portfolio_report_embed"
        ) as mk_embed_err,
        patch("cogs.trading.after_market.database"),
    ):
        mk_embed_err.return_value = MagicMock(fields=[])
        await cog._run_after_market_report_pipeline(dry_run=True)
    assert mk_embed_err.call_args.kwargs["hy_oas_state"] == HY_OAS_UNAVAILABLE_STATE
