"""收盤體制紀錄：DAO 覆寫規則，以及 16:15 收盤任務的寫入時機與失敗隔離。"""

from __future__ import annotations

import asyncio
import math
import sqlite3
from dataclasses import replace
from datetime import date, datetime
from typing import Any, Iterator, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import database
import market_time
from database.mdd_guard_state import load_mdd_state
from database.regime_close_daily import load_regime_closes, save_regime_close
from database.regime_profile_state import load_profile_state
from market_analysis import index_microstructure
from market_analysis.hy_oas_throttle import (
    HY_OAS_UNAVAILABLE_STATE,
    INITIAL_HY_OAS_STATE,
    TIER_CAUTION,
)
from market_analysis.index_microstructure import MarketRegimeInputs
from market_analysis.mdd_guard import DrawdownReading
from market_analysis.push_engine.router import RegimeDecision
from market_analysis.spx_flip_buffer import snapshot_from_prices
from market_analysis.regime_allocation import RegimeClose, RegimeName
from market_analysis.regime_hysteresis import replay_regime_state
from services import downside_risk_service as dsvc
from services import escape_valve_service
from services import mdd_guard_service as svc
from services.single_flight import SingleFlightManager

UID = 7301
# D0 為週一
D0, D1 = date(2026, 11, 30), date(2026, 12, 1)
D2, D3 = date(2026, 12, 2), date(2026, 12, 3)
# 已取得過 FRED 觀測值的綠燈狀態
_HY_NORMAL = replace(INITIAL_HY_OAS_STATE, last_fred_date=D0)
_REAL_INPUTS = index_microstructure.get_market_regime_inputs
SATURDAY = date(2026, 12, 5)

_INPUTS = "market_analysis.index_microstructure.get_market_regime_inputs"
_UNLOCK = "market_analysis.trading_orchestration.is_covered_call_unlock_allowed"


def _inputs(spot: float = 612.0, vix: float = 15.0) -> MarketRegimeInputs:
    return MarketRegimeInputs(
        regime="N",
        vix=vix,
        vts_ratio=0.9,
        spy_spot=spot,
        gamma_flip=600.0,
        computed_at=0.0,
    )


@pytest.fixture(autouse=True)
def clean_table(db_conn: Any) -> Any:
    db_conn.execute("DELETE FROM regime_close_daily")
    db_conn.commit()
    yield


def _close(
    day: date,
    regime: RegimeName,
    buffer: Optional[float] = 2.0,
    vix: Optional[float] = 15.0,
    vts: Optional[float] = 0.9,
    hy: Optional[str] = None,
) -> RegimeClose:
    return RegimeClose(day, regime, buffer, vix, vts, hy)


def _rows(until: date = SATURDAY) -> list[RegimeClose]:
    return load_regime_closes(until=until, limit=10)


# ---------------------------------------------------------------------------
# DAO
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rerun_upgrades_unknown_but_never_replaces_known() -> None:
    await save_regime_close(_close(D0, "UNKNOWN", None, None, None))
    await save_regime_close(_close(D0, "A"))
    assert _rows() == [_close(D0, "A")]
    await save_regime_close(_close(D0, "B", -1.0))
    await save_regime_close(_close(D0, "UNKNOWN", None, None, None))
    assert _rows() == [_close(D0, "A")]


@pytest.mark.asyncio
async def test_non_finite_numbers_are_stored_as_null() -> None:
    await save_regime_close(_close(D0, "A", math.nan, math.inf, True))
    assert _rows() == [_close(D0, "A", None, None, None)]


@pytest.mark.asyncio
async def test_load_newest_rows_ascending_up_to_until() -> None:
    for day in (D2, D0, D3, D1):
        await save_regime_close(_close(day, "A"))
    assert [r.trade_date for r in load_regime_closes(until=D2, limit=2)] == [D1, D2]
    assert load_regime_closes(until=D2, limit=0) == []
    assert load_regime_closes(until=D2, limit=-1) == []


@pytest.mark.parametrize(
    "trade_date,regime,vix",
    [("2026-11-3x", "A", None), ("2026-11-30", "D", None), ("2026-11-30", "A", "x")],
)
def test_corrupt_row_raises_value_error(
    db_conn: Any, trade_date: str, regime: str, vix: object
) -> None:
    db_conn.execute("PRAGMA ignore_check_constraints = ON")
    try:
        db_conn.execute(
            "INSERT INTO regime_close_daily (trade_date, regime, vix) VALUES (?, ?, ?)",
            (trade_date, regime, vix),
        )
        db_conn.commit()
    finally:
        db_conn.execute("PRAGMA ignore_check_constraints = OFF")
    with pytest.raises(ValueError):
        _rows()


def test_load_propagates_db_error() -> None:
    with patch(
        "database.regime_close_daily.get_read_connection",
        side_effect=sqlite3.OperationalError("boom"),
    ):
        with pytest.raises(sqlite3.OperationalError):
            _rows()


@pytest.mark.asyncio
async def test_loaded_rows_work_with_replay_regime_state() -> None:
    for day, regime in ((D0, "A"), (D1, "A"), (D2, "B"), (D3, "B")):
        buffer = 0.8 if regime == "A" else -0.8
        await save_regime_close(_close(day, regime, buffer=buffer))  # type: ignore[arg-type]
    state = replay_regime_state(
        _rows(), latest_expected=D3, is_trading_day=lambda d: d.weekday() < 5
    )
    assert (state.regime, state.since, state.status) == ("B", D2, "FRESH")


# ---------------------------------------------------------------------------
# 收盤任務
# ---------------------------------------------------------------------------


class Env:
    def __init__(self) -> None:
        self.notify = AsyncMock(return_value=True)
        self.inputs = AsyncMock(return_value=_inputs())  # 體制 A，+2%
        self.valve = AsyncMock()
        self.users = [UID]

    def valve_observation(self) -> Any:
        assert self.valve.await_args is not None
        return self.valve.await_args.kwargs["observation"]


@pytest.fixture
def env(db_conn: Any) -> Iterator[Env]:
    e = Env()
    with (
        patch.object(svc, "notify", e.notify),
        patch.object(escape_valve_service, "run_escape_valve_eod", e.valve),
        patch.object(
            dsvc, "get_users_with_positions", side_effect=lambda: list(e.users)
        ),
        patch("services.llm_service.is_memory_safe", return_value=True),
        patch.object(
            svc,
            "refresh_and_evaluate_hy_oas",
            AsyncMock(return_value=_HY_NORMAL),
        ),
        patch.object(market_time, "is_nyse_trading_day", lambda d: d.weekday() < 5),
        patch(_INPUTS, e.inputs),
        patch(_UNLOCK, AsyncMock(return_value=True)),
    ):
        database.upsert_user_config(UID, regime_profile_mode="AUTO_SWITCH")
        yield e


def _bot(leader: bool = True) -> MagicMock:
    bot = MagicMock()
    bot._is_leader_instance = leader
    return bot


def _count(db_conn: Any) -> int:
    return int(db_conn.execute("SELECT COUNT(*) FROM regime_close_daily").fetchone()[0])


def _assert_one_row_one_observation(env: Env, db_conn: Any) -> None:
    assert _count(db_conn) == 1
    assert _rows() == [_close(D1, "A", 2.0, 15.0, 0.9, "NORMAL")]
    assert env.inputs.await_count == 1
    assert env.valve.await_count == 1
    assert env.valve_observation().regime == "A"


@pytest.mark.asyncio
@pytest.mark.parametrize("users", [[UID], []])
async def test_one_row_one_observation(
    env: Env, db_conn: Any, users: list[int]
) -> None:
    env.users = users
    await svc.run_mdd_eod_job(_bot(), D1)
    _assert_one_row_one_observation(env, db_conn)


@pytest.mark.asyncio
async def test_hy_unavailable_still_records(env: Env, db_conn: Any) -> None:
    with patch.object(
        svc,
        "refresh_and_evaluate_hy_oas",
        AsyncMock(return_value=HY_OAS_UNAVAILABLE_STATE),
    ):
        await svc.run_mdd_eod_job(_bot(), D1)
    assert _count(db_conn) == 1
    assert _rows()[0].hy_oas_tier is None
    assert env.inputs.await_count == 1
    assert env.valve.await_count == 1


@pytest.mark.asyncio
async def test_user_list_failure_still_records(env: Env, db_conn: Any) -> None:
    with patch.object(svc, "list_mdd_user_ids", side_effect=RuntimeError("db")):
        await svc.run_mdd_eod_job(_bot(), D1)
    _assert_one_row_one_observation(env, db_conn)


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", ["weekend", "follower", "memory"])
async def test_no_row_when_job_does_not_run(
    env: Env, db_conn: Any, blocked: str
) -> None:
    with patch("services.llm_service.is_memory_safe", return_value=blocked != "memory"):
        await svc.run_mdd_eod_job(
            _bot(leader=blocked != "follower"),
            SATURDAY if blocked == "weekend" else D1,
        )
    assert _count(db_conn) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["error", "timeout"])
async def test_failed_observation_is_unknown(env: Env, failure: str) -> None:
    async def _hang(**_: Any) -> None:
        await asyncio.sleep(5)

    if failure == "error":
        with patch.object(
            svc, "_fetch_regime_observation", AsyncMock(side_effect=RuntimeError("x"))
        ):
            await svc.run_mdd_eod_job(_bot(), D1)
    else:
        with (
            patch.object(svc, "_fetch_regime_observation", _hang),
            patch.object(svc, "_REGIME_OBSERVATION_TIMEOUT_SECONDS", 0.01),
        ):
            await svc.run_mdd_eod_job(_bot(), D1)
    assert _rows() == [_close(D1, "UNKNOWN", None, None, None, "NORMAL")]


@pytest.mark.asyncio
async def test_job_rerun_upgrades_unknown_only(env: Env) -> None:
    env.inputs.side_effect = RuntimeError("edge down")
    await svc.run_mdd_eod_job(_bot(), D1)
    assert [r.regime for r in _rows()] == ["UNKNOWN"]
    env.inputs.side_effect = None
    await svc.run_mdd_eod_job(_bot(), D1)
    assert [r.regime for r in _rows()] == ["A"]
    env.inputs.return_value = _inputs(598.0)
    await svc.run_mdd_eod_job(_bot(), D1)
    assert [r.regime for r in _rows()] == ["A"]


def _yellow_reading() -> DrawdownReading:
    return DrawdownReading(
        as_of=D1.isoformat(),
        dd=-0.07,
        peak_index=1.0,
        current_index=0.93,
        current_nav=930.0,
        window_values=2,
        intraday=False,
    )


async def _job_outcome(env: Env, db_conn: Any) -> tuple[Any, ...]:
    """重置狀態後跑一次黃燈收盤，回傳 MDD、卡片、選擇器與逃生閥的結果。"""
    for statement in (
        "DELETE FROM mdd_guard_state",
        "DELETE FROM regime_profile_state",
        "DELETE FROM portfolio_nav_daily",
        "DELETE FROM kv_cache",
    ):
        db_conn.execute(statement)
    db_conn.commit()
    env.notify.reset_mock()
    env.valve.reset_mock()
    with patch.object(
        svc,
        "_eod_reading_sync",
        return_value=_yellow_reading(),
    ):
        await svc.run_mdd_eod_job(_bot(), D1)
    assert env.notify.await_args is not None
    kwargs = env.valve.await_args_list[0].kwargs
    card = env.notify.await_args.kwargs["embed"].to_dict()
    card.pop("timestamp", None)  # 兩次執行的建卡時刻必然不同
    return (
        load_mdd_state(UID),
        env.notify.await_count,
        card,
        load_profile_state(UID),
        kwargs["contexts"],
        kwargs["observation"],
    )


@pytest.mark.asyncio
async def test_save_failure_changes_nothing_else(env: Env, db_conn: Any) -> None:
    healthy = await _job_outcome(env, db_conn)
    assert _count(db_conn) == 1
    db_conn.execute("DELETE FROM regime_close_daily")
    db_conn.commit()
    failing = AsyncMock(side_effect=sqlite3.OperationalError("disk full"))
    with patch.object(svc, "save_regime_close", failing):
        broken = await _job_outcome(env, db_conn)
    assert failing.await_count == 1
    assert _count(db_conn) == 0
    assert broken == healthy


@pytest.mark.asyncio
async def test_observation_does_not_delay_mdd_card(env: Env) -> None:
    """無人需要體制時，觀測在 MDD 卡片送出之後。"""
    database.upsert_user_config(UID, regime_profile_mode="LOCKED_CONSERVATIVE")
    order: list[str] = []

    async def _notify(*_: Any, **__: Any) -> bool:
        order.append("card")
        return True

    async def _observe() -> MarketRegimeInputs:
        order.append("observe")
        return _inputs()

    env.notify.side_effect = _notify
    env.inputs.side_effect = _observe
    with patch.object(svc, "_eod_reading_sync", return_value=_yellow_reading()):
        await svc.run_mdd_eod_job(_bot(), D1)
    assert order == ["card", "observe"]


def _et_ts(hour: int, minute: int, second: int = 0) -> float:
    return datetime(
        D1.year, D1.month, D1.day, hour, minute, second, tzinfo=market_time.ny_tz
    ).timestamp()


def _panel_inputs(*panels: tuple[str, float, float]) -> MarketRegimeInputs:
    """各面板為 (名稱, 現價, 現價時間戳)，Flip 固定 600。"""
    return replace(
        _inputs(612.0),
        panels=tuple(
            (name, snapshot_from_prices(spot, 600.0, ts, _et_ts(9, 30)))
            for name, spot, ts in panels
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "spot_ts,regime,buffer",
    [
        ((15, 59, 59), "B", -1.0),
        ((15, 55, 0), "B", -1.0),
        ((15, 54, 59), "UNKNOWN", None),
        ((15, 50, 0), "UNKNOWN", None),
    ],
)
async def test_recorder_requires_quote_near_close(
    env: Env,
    spot_ts: tuple[int, int, int],
    regime: str,
    buffer: Optional[float],
) -> None:
    env.inputs.return_value = _panel_inputs(("即時報價", 594.0, _et_ts(*spot_ts)))
    await svc.run_mdd_eod_job(_bot(), D1)
    (row,) = _rows()
    assert row.regime == regime
    assert row.spx_buffer_pct == (None if buffer is None else pytest.approx(buffer))


@pytest.mark.asyncio
async def test_recorder_ignores_stale_intraday_snapshot(env: Env) -> None:
    env.inputs.return_value = _panel_inputs(
        ("即時報價", 606.0, _et_ts(15, 59, 59)),
        ("GEX 快照", 590.0, _et_ts(15, 50)),
    )
    await svc.run_mdd_eod_job(_bot(), D1)
    (row,) = _rows()
    assert (row.regime, row.spx_buffer_pct) == ("A", pytest.approx(1.0))


@pytest.mark.asyncio
async def test_recorder_stores_effective_caution_tier(env: Env) -> None:
    locked = replace(_HY_NORMAL, effective_tier=TIER_CAUTION, hysteresis_locked=True)
    with patch.object(
        svc, "refresh_and_evaluate_hy_oas", AsyncMock(return_value=locked)
    ):
        await svc.run_mdd_eod_job(_bot(), D1)
    assert [r.hy_oas_tier for r in _rows()] == ["CAUTION"]


@pytest.mark.asyncio
async def test_recorder_never_observed_hy_is_not_green(env: Env) -> None:
    with patch.object(
        svc,
        "refresh_and_evaluate_hy_oas",
        AsyncMock(return_value=INITIAL_HY_OAS_STATE),
    ):
        await svc.run_mdd_eod_job(_bot(), D1)
    assert [(r.regime, r.hy_oas_tier) for r in _rows()] == [("A", None)]


@pytest.mark.asyncio
async def test_official_quote_still_takes_part_in_min_after_close(env: Env) -> None:
    """16:15 的 GEX 快照不得讓 16:00 收盤報價落後出局。"""
    gex_ts = _et_ts(16, 15, 3)
    env.inputs.return_value = replace(
        _inputs(612.0),
        panels=(
            ("即時報價", snapshot_from_prices(603.0, 600.0, _et_ts(16, 0), gex_ts)),
            ("GEX 快照", snapshot_from_prices(612.0, 600.0, gex_ts, gex_ts)),
        ),
    )
    decisions: list[RegimeDecision] = []
    real_route = svc.route_regime

    def _route(*args: Any, **kwargs: Any) -> RegimeDecision:
        decisions.append(real_route(*args, **kwargs))
        return decisions[-1]

    with patch.object(svc, "route_regime", _route):
        await svc.run_mdd_eod_job(_bot(), D1)
    (row,) = _rows()
    assert row.spx_buffer_pct == pytest.approx(0.5)
    (decision,) = decisions
    assert decision.buffer_fail_safe_applied is True
    assert [name for name, _ in decision.panel_buffers] == ["即時報價", "GEX 快照"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "chain_at,regime",
    [((15, 30), "UNKNOWN"), ((15, 58), "B"), (None, "UNKNOWN")],
)
async def test_recorder_chain_estimate_needs_data_time(
    env: Env, chain_at: Optional[tuple[int, int]], regime: str
) -> None:
    """報價失敗且無大盤 Flip：期權鏈現價須帶收盤附近的資料時間。"""
    chain: dict[str, Any] = {"spot": 594.0, "gex_profile": {}}
    if chain_at is not None:
        chain["_data_ts"] = _et_ts(*chain_at)
    env.inputs.side_effect = _REAL_INPUTS
    index_microstructure.invalidate_market_regime_cache()
    SingleFlightManager._active_tasks.clear()
    market = "services.market_data_service"
    micro = "market_analysis.index_microstructure"
    with (
        patch(f"{market}.get_vix_spot_strict", AsyncMock(return_value=15.0)),
        patch(
            f"{market}.get_vix_term_structure",
            AsyncMock(return_value={"vts_ratio": 0.9, "is_valid": True}),
        ),
        patch(f"{market}.get_quote", AsyncMock(return_value={})),
        patch(f"{micro}.fetch_gex_metrics", AsyncMock(return_value={})),
        patch(f"{micro}.fetch_symbol_gex_metrics", AsyncMock(return_value=chain)),
        patch(f"{micro}.estimate_macro_spy_gamma_flip", return_value=600.0),
        patch(
            f"{micro}.fetch_liquidity_metrics",
            AsyncMock(return_value={"_is_fallback": True}),
        ),
        patch(f"{micro}._load_macro_panel_snapshot", return_value=None),
    ):
        await svc.run_mdd_eod_job(_bot(), D1)
    index_microstructure.invalidate_market_regime_cache()
    (row,) = _rows()
    assert row.regime == regime
    assert row.spx_buffer_pct == (None if regime == "UNKNOWN" else pytest.approx(-1.0))
