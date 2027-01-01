"""/x 單標的深度分析：範圍共用、分段啟動、缺欄標示、自動補抓與遠月快照 Max Pain。"""

import asyncio
import time
from datetime import datetime, timedelta
from typing import Any, Iterator
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from cogs.unified_terminal.symbol_deep_dive import SymbolDeepDiveMixin
from services.market_data_service.options import current_x_scope_id
from models.quant import IVMetrics
from services.rate_gate import GateFailureKind, note_gate_failure
from tests.unit.network_guard import NetworkGuard
from tests.unit.test_symbol_deep_dive_sibling_cancel import (
    _DD,
    _MARKET,
    _MODULE,
    _Blocker,
    _defaults,
    _drain,
    _leftover,
    _patched,
)

_ET = ZoneInfo("America/New_York")
# 被測程式有缺陷（卡住）時的保險上限；正常情況全程在記憶體內瞬間完成。
_TIMEOUT_S = 0.8


@pytest.fixture(autouse=True)
def _no_network_and_fast_waits(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[NetworkGuard]:
    guard = NetworkGuard()
    guard.install(monkeypatch)
    # 等待類常數一律縮到極小，測試全程在記憶體內瞬間完成。
    monkeypatch.setattr(f"{_MODULE}._GAP_RETRY_POLL_S", 0.001)
    monkeypatch.setattr(f"{_MODULE}._GAP_RETRY_DRAIN_MAX_WAIT_S", 0.02)
    monkeypatch.setattr(
        f"{_MODULE}.get_gate", MagicMock(return_value=_gate(depth=0)), raising=True
    )
    monkeypatch.setattr(
        f"{_MARKET}.is_yahoo_rate_limited", MagicMock(return_value=False)
    )
    yield guard
    guard.assert_clean()


def _gate(depth: int) -> MagicMock:
    gate = MagicMock()
    gate.queue_depth.return_value = depth
    return gate


async def _fetch(dd: _DD | None = None) -> dict[str, Any]:
    async with asyncio.timeout(_TIMEOUT_S):
        return await (dd or _DD())._fetch_single_symbol_data_raw("NVDA")


def _mocks(**overrides: Any) -> dict[str, Any]:
    """每個依賴一個 AsyncMock（可由 overrides 覆寫），供斷言呼叫次數。"""
    mocks: dict[str, Any] = {
        name: AsyncMock(return_value=value) for name, (_, value) in _defaults().items()
    }
    mocks["squeeze"] = AsyncMock(return_value=None)
    # 真實 IV 抓取回 IVMetrics（失敗時 iv_source == "UNAVAILABLE"），不是 dict。
    mocks["iv"] = AsyncMock(return_value=IVMetrics(symbol="NVDA", current_iv=0.5))
    mocks.update(overrides)
    return mocks


def _gap_once(kind: GateFailureKind, value: Any, calls: list[int] | None = None) -> Any:
    """第一次呼叫記錄閘門失敗並回 None，之後回 value。"""
    count = [0]

    async def _fake(*args: Any, **kwargs: Any) -> Any:
        count[0] += 1
        if calls is not None:
            calls.append(count[0])
        if count[0] == 1:
            note_gate_failure("yahoo", kind)
            return None
        return value

    return _fake


# --------------------------------------------------------------------------- 範圍


@pytest.mark.asyncio
async def test_scope_id_shared_within_one_call_and_distinct_across_calls() -> None:
    seen: list[int | None] = []

    def _probe(value: Any) -> Any:
        async def _fake(*args: Any, **kwargs: Any) -> Any:
            seen.append(current_x_scope_id())
            return value

        return _fake

    d = _defaults()
    probes = {n: _probe(d[n][1]) for n in ("quote", "gex", "iv", "skew", "uoa")}
    assert current_x_scope_id() is None
    with _patched(**probes, squeeze=AsyncMock(return_value=None)):
        await _fetch()
        first = list(seen)
        seen.clear()
        await _fetch()
        second = list(seen)

    assert len(first) == 5 and None not in first and len(set(first)) == 1
    assert len(second) == 5 and None not in second and len(set(second)) == 1
    assert first[0] != second[0]
    assert current_x_scope_id() is None


# ------------------------------------------------------------------------ 分段啟動


@pytest.mark.asyncio
async def test_second_batch_waits_for_critical_tasks() -> None:
    release = asyncio.Event()
    order: list[str] = []

    async def _quote(*args: Any, **kwargs: Any) -> Any:
        await release.wait()
        order.append("quote_done")
        return {"c": 120.0}

    async def _iv(*args: Any, **kwargs: Any) -> Any:
        order.append("iv_start")
        return {"iv_rank": 35.0}

    with _patched(quote=_quote, iv=_iv, squeeze=AsyncMock(return_value=None)):
        task = asyncio.create_task(_fetch())
        for _ in range(10):
            await asyncio.sleep(0)
        assert order == [], "關鍵任務未完成前第二批不得開始"
        release.set()
        raw = await task

    assert order == ["quote_done", "iv_start"]
    assert raw["fetch_gaps"] == {}


@pytest.mark.asyncio
async def test_second_batch_starts_after_max_delay_when_critical_stuck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(f"{_MODULE}._X_STAGE2_MAX_DELAY_S", 0.02)
    quote = _Blocker()
    iv_started = asyncio.Event()

    async def _iv(*args: Any, **kwargs: Any) -> Any:
        iv_started.set()
        return {"iv_rank": 35.0}

    before = asyncio.all_tasks()
    try:
        with _patched(quote=quote, iv=_iv, squeeze=AsyncMock(return_value=None)):
            outer = asyncio.create_task(_DD()._fetch_single_symbol_data_raw("NVDA"))
            async with asyncio.timeout(_TIMEOUT_S):
                await iv_started.wait()
            outer.cancel()
            await asyncio.wait({outer}, timeout=_TIMEOUT_S)
            assert outer.cancelled() and quote.cancelled
            assert not _leftover(before)
    finally:
        await _drain(before)


_SECOND_BATCH = ("skew", "pcr", "uoa", "max_pain", "iv", "volume_profile")


@pytest.mark.asyncio
async def test_noncritical_first_batch_failure_aborts_before_second_batch() -> None:
    boom = RuntimeError("SPY 歷史抓取失敗")
    quote = _Blocker()
    mocks = _mocks(spy=AsyncMock(side_effect=boom), quote=quote)
    before = asyncio.all_tasks()
    try:
        with _patched(**mocks):
            with pytest.raises(RuntimeError) as excinfo:
                await _fetch()
            assert excinfo.value is boom
            assert quote.cancelled
            for name in (*_SECOND_BATCH, "unified_max_pain"):
                assert mocks[name].call_count == 0, name
            assert not _leftover(before)
    finally:
        await _drain(before)


@pytest.mark.asyncio
async def test_expiries_failure_is_swallowed() -> None:
    with _patched(**_mocks(expiries=AsyncMock(side_effect=RuntimeError("到期日失敗")))):
        raw = await _fetch()

    assert raw["month_max_pains"] == []
    assert raw["option_expiries"] == []


# ------------------------------------------------------------------------ 缺欄標示


@pytest.mark.asyncio
async def test_gate_failure_in_field_marks_fetch_gap() -> None:
    calls: list[int] = []

    async def _skew(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        note_gate_failure("yahoo", "queue_full")
        return None

    with _patched(**_mocks(skew=_skew)):
        raw = await _fetch()

    assert raw["fetch_gaps"] == {"Skew": "queue_full"}
    assert len(calls) == 2  # 可補抓：補抓一次仍失敗，保留標示


@pytest.mark.asyncio
async def test_rider_attribution_only_for_yahoo_fields() -> None:
    """失敗只記在 symbol 範圍（共乘者）時，空的 Yahoo 欄位仍被歸因；非 Yahoo 欄位不歸因。"""

    async def _catalysts(*args: Any, **kwargs: Any) -> Any:
        note_gate_failure("yahoo", "timeout")  # 只落在 symbol 範圍，不在 Skew 的記錄器
        return None

    mocks = _mocks(
        catalysts=_catalysts,
        skew=AsyncMock(return_value=None),
        ddp=AsyncMock(return_value=None),
        macro=AsyncMock(return_value=None),
    )
    with _patched(**mocks):
        raw = await _fetch()

    assert raw["fetch_gaps"] == {"Skew": "timeout"}


@pytest.mark.asyncio
async def test_non_yahoo_failure_produces_no_gap() -> None:
    async def _skew(*args: Any, **kwargs: Any) -> Any:
        note_gate_failure("finnhub", "queue_full")
        return None

    with _patched(**_mocks(skew=_skew)):
        raw = await _fetch()

    assert raw["fetch_gaps"] == {}


@pytest.mark.asyncio
async def test_empty_uoa_without_fetch_failure_is_not_a_gap() -> None:
    """symbol 範圍有 yahoo 失敗（後備歸因生效）時，空 UOA 清單仍不算缺欄。"""

    async def _catalysts(*args: Any, **kwargs: Any) -> Any:
        note_gate_failure("yahoo", "timeout")
        return ["財報"]

    uoa = AsyncMock(return_value=([], []))
    with _patched(**_mocks(uoa=uoa, catalysts=_catalysts)):
        raw = await _fetch()

    assert "UOA" not in raw["fetch_gaps"]
    assert raw["fetch_gaps"] == {}
    assert raw["uoa_fetch_failed"] is False
    assert uoa.call_count == 1


@pytest.mark.asyncio
async def test_uoa_fetch_failed_reports_gap() -> None:
    async def _detector(*args: Any, **kwargs: Any) -> Any:
        note_gate_failure("yahoo", "cooldown")  # 冷卻類不補抓
        raise RuntimeError("鏈暫時不可用")

    with _patched(**_mocks(uoa=_detector)):
        raw = await _fetch()

    assert raw["uoa_fetch_failed"] is True
    assert raw["fetch_gaps"] == {"UOA": "cooldown"}


@pytest.mark.asyncio
async def test_uoa_fetch_ok_reports_no_gap() -> None:
    """抓取成功的空清單：即使期間有閘門失敗紀錄，也不算 UOA 缺欄。"""

    async def _detector(*args: Any, **kwargs: Any) -> Any:
        note_gate_failure("yahoo", "cooldown")
        return [], []

    with _patched(**_mocks(uoa=_detector)):
        raw = await _fetch()

    assert raw["uoa_fetch_failed"] is False
    assert "UOA" not in raw["fetch_gaps"]


def _unavailable_iv() -> IVMetrics:
    return IVMetrics(
        symbol="NVDA",
        current_iv=None,
        iv_rank=None,
        iv_percentile=None,
        expected_move_weekly=None,
        iv_status="Normal",
        is_premarket=False,
        iv_source="UNAVAILABLE",
    )


@pytest.mark.asyncio
async def test_unavailable_iv_metrics_is_gap_and_retried() -> None:
    good = IVMetrics(symbol="NVDA", current_iv=0.5)
    count = [0]

    async def _iv(*args: Any, **kwargs: Any) -> Any:
        count[0] += 1
        if count[0] == 1:
            note_gate_failure("yahoo", "timeout")
            return _unavailable_iv()
        return good

    with _patched(**_mocks(iv=_iv)):
        raw = await _fetch()
    assert count[0] == 2
    assert raw["iv_metrics"] is good
    assert raw["fetch_gaps"] == {}

    async def _iv_always(*args: Any, **kwargs: Any) -> Any:
        note_gate_failure("yahoo", "timeout")
        return _unavailable_iv()

    with _patched(**_mocks(iv=_iv_always)):
        raw = await _fetch()
    assert raw["fetch_gaps"] == {"IV": "timeout"}


@pytest.mark.asyncio
async def test_zero_atr_15m_is_gap_and_retried() -> None:
    count = [0]

    async def _atr(*args: Any, **kwargs: Any) -> Any:
        count[0] += 1
        if count[0] == 1:
            note_gate_failure("yahoo", "queue_full")
            return 0.0  # fetch_atr_15m 的失敗值
        return 1.7

    with _patched(**_mocks(atr_15m=_atr)):
        raw = await _fetch()
    assert count[0] == 2
    assert raw["atr_15m"] == 1.7
    assert raw["fetch_gaps"] == {}

    async def _atr_bad(*args: Any, **kwargs: Any) -> Any:
        note_gate_failure("yahoo", "queue_full")
        return float("nan")

    with _patched(**_mocks(atr_15m=_atr_bad)):
        raw = await _fetch()
    assert raw["fetch_gaps"] == {"ATR15m": "queue_full"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "gap", "failure"),
    [
        ("skew", "Skew", {"symbol": "NVDA", "skew": None, "error": "No chain"}),
        ("pcr", "PCR", {"symbol": "NVDA", "pcr": None, "error": "No chain"}),
        ("max_pain", "MP", {"error": "Data_Missing"}),
        ("max_pain", "MP", {"max_pain": None, "symbol": "NVDA"}),
        ("session_stats", "VWAP", None),
        ("bar_15m", "15m K", None),
        ("volume_profile", "VP", None),
        ("history", "日線", pd.DataFrame()),
        ("history", "日線", None),
        ("expiries", "到期日", []),
    ],
)
async def test_real_failure_values_are_gaps(name: str, gap: str, failure: Any) -> None:
    """各 fetch 函式失敗時真實回傳的值，都要被判為缺欄。"""

    async def _fake(*args: Any, **kwargs: Any) -> Any:
        note_gate_failure("yahoo", "busy")
        return failure

    with _patched(**_mocks(**{name: _fake})):
        raw = await _fetch()

    assert raw["fetch_gaps"].get(gap) == "busy"


@pytest.mark.asyncio
async def test_happy_path_has_no_gaps_and_never_touches_gate() -> None:
    gate_getter = MagicMock(side_effect=AssertionError("快樂路徑不得呼叫 get_gate"))
    with patch(f"{_MODULE}.get_gate", gate_getter), _patched(**_mocks()):
        raw = await _fetch()

    assert raw["fetch_gaps"] == {}
    gate_getter.assert_not_called()


# -------------------------------------------------------------------------- 補抓


@pytest.mark.asyncio
async def test_gap_retried_once_after_queue_drains() -> None:
    calls: list[int] = []
    skew = _gap_once("timeout", {"skew": 2.0}, calls)
    with _patched(**_mocks(skew=skew)):
        raw = await _fetch()

    assert calls == [1, 2]
    assert raw["skew_data"] == {"skew": 2.0}
    assert raw["fetch_gaps"] == {}


@pytest.mark.asyncio
async def test_retry_updates_daily_history_fetched_at_and_uoa_state() -> None:
    first = [True]
    first_attempt_at: list[datetime] = []

    async def _history(*args: Any, **kwargs: Any) -> Any:
        if first[0]:
            first[0] = False
            first_attempt_at.append(datetime.now(_ET))
            note_gate_failure("yahoo", "timeout")
            return None
        await asyncio.sleep(0.002)
        return pd.DataFrame({"Close": [101.0]})

    uoa_calls = [0]

    async def _detector(*args: Any, strict: bool = False, **kwargs: Any) -> Any:
        uoa_calls[0] += 1
        if uoa_calls[0] == 1:
            note_gate_failure("yahoo", "busy")
            raise RuntimeError("鏈暫時不可用")
        return ["uoa"], [130.0]

    with _patched(**_mocks(history=_history, uoa=_detector)):
        raw = await _fetch()

    assert raw["fetch_gaps"] == {}
    assert raw["uoa_fetch_failed"] is False
    assert raw["uoa_data"] == ["uoa"]
    assert raw["sto_physical_cap_strikes"] == [130.0]
    assert float(raw["df_hist_1d"]["Close"].iloc[-1]) == 101.0
    assert raw["df_hist_fetched_at"] > first_attempt_at[0]


@pytest.mark.asyncio
async def test_no_retry_during_cooldown() -> None:
    calls: list[int] = []
    # 失敗類型本身為 cooldown。
    skew = _gap_once("cooldown", {"skew": 2.0}, calls)
    with _patched(**_mocks(skew=skew)):
        raw = await _fetch()
    assert calls == [1]
    assert raw["fetch_gaps"] == {"Skew": "cooldown"}


@pytest.mark.asyncio
async def test_cooldown_flag_marks_unattributed_empty_fields_and_skips_retry() -> None:
    """冷卻快速路徑不經記錄點：空欄位標為 cooldown，且不補抓、不碰 get_gate。"""
    skew = AsyncMock(return_value=None)
    gate_getter = MagicMock(side_effect=AssertionError("冷卻中不得呼叫 get_gate"))
    with (
        patch(f"{_MARKET}.is_yahoo_rate_limited", MagicMock(return_value=True)),
        patch(f"{_MODULE}.get_gate", gate_getter),
        _patched(**_mocks(skew=skew)),
    ):
        raw = await _fetch()

    assert raw["fetch_gaps"] == {"Skew": "cooldown"}
    assert skew.call_count == 1


@pytest.mark.asyncio
async def test_no_retry_for_retryable_gap_when_cooldown_at_retry_time() -> None:
    """缺欄類型可補抓，但補抓判斷時 Yahoo 在冷卻中：不補抓、不碰 get_gate。"""
    calls: list[int] = []
    skew = _gap_once("timeout", {"skew": 2.0}, calls)
    gate_getter = MagicMock(side_effect=AssertionError("冷卻中不得呼叫 get_gate"))
    with (
        patch(f"{_MARKET}.is_yahoo_rate_limited", MagicMock(return_value=True)),
        patch(f"{_MODULE}.get_gate", gate_getter),
        _patched(**_mocks(skew=skew)),
    ):
        raw = await _fetch()

    assert calls == [1]
    assert raw["fetch_gaps"] == {"Skew": "timeout"}
    gate_getter.assert_not_called()


@pytest.mark.asyncio
async def test_no_retry_when_queue_not_drained() -> None:
    calls: list[int] = []
    skew = _gap_once("timeout", {"skew": 2.0}, calls)
    with (
        patch(f"{_MODULE}.get_gate", MagicMock(return_value=_gate(depth=3))),
        _patched(**_mocks(skew=skew)),
    ):
        raw = await _fetch()

    assert calls == [1]
    assert raw["fetch_gaps"] == {"Skew": "timeout"}


@pytest.mark.asyncio
async def test_retry_failure_does_not_raise() -> None:
    count = [0]

    async def _skew(*args: Any, **kwargs: Any) -> Any:
        count[0] += 1
        if count[0] == 1:
            note_gate_failure("yahoo", "timeout")
            return None
        raise RuntimeError("補抓炸了")

    with _patched(**_mocks(skew=_skew)):
        raw = await _fetch()

    assert count[0] == 2
    assert raw["fetch_gaps"] == {"Skew": "timeout"}
    assert raw["skew_data"] is None


@pytest.mark.asyncio
async def test_cancel_while_waiting_for_queue_drain_reaps_everything(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(f"{_MODULE}._GAP_RETRY_DRAIN_MAX_WAIT_S", 30.0)
    polled = asyncio.Event()
    gate = _gate(depth=3)

    def _depth(*args: Any, **kwargs: Any) -> int:
        polled.set()
        return 3

    gate.queue_depth.side_effect = _depth
    skew = _gap_once("timeout", {"skew": 2.0})
    before = asyncio.all_tasks()
    try:
        with (
            patch(f"{_MODULE}.get_gate", MagicMock(return_value=gate)),
            _patched(**_mocks(skew=skew)),
        ):
            outer = asyncio.create_task(_DD()._fetch_single_symbol_data_raw("NVDA"))
            async with asyncio.timeout(_TIMEOUT_S):
                await polled.wait()
            outer.cancel()
            await asyncio.wait({outer}, timeout=_TIMEOUT_S)
            assert outer.cancelled()
            assert not _leftover(before), f"仍有殘留任務: {_leftover(before)}"
    finally:
        await _drain(before)


@pytest.mark.asyncio
async def test_cancel_during_retry_gather_reaps_everything() -> None:
    count = [0]
    blocker = _Blocker()

    async def _skew(*args: Any, **kwargs: Any) -> Any:
        count[0] += 1
        if count[0] == 1:
            note_gate_failure("yahoo", "timeout")
            return None
        return await blocker()

    before = asyncio.all_tasks()
    try:
        with _patched(**_mocks(skew=_skew)):
            outer = asyncio.create_task(_DD()._fetch_single_symbol_data_raw("NVDA"))
            async with asyncio.timeout(_TIMEOUT_S):
                await blocker.started.wait()
            outer.cancel()
            await asyncio.wait({outer}, timeout=_TIMEOUT_S)
            assert outer.cancelled() and blocker.cancelled
            assert not _leftover(before), f"仍有殘留任務: {_leftover(before)}"
    finally:
        await _drain(before)


# -------------------------------------------------------------------- 遠月 Max Pain


def _expiry_rows(now: datetime, offsets: list[int]) -> list[str]:
    return [(now.date() + timedelta(days=d)).strftime("%Y-%m-%d") for d in offsets]


async def _month_rows(
    now: datetime, offsets: list[int], results: dict[str, dict[str, Any]]
) -> tuple[list[dict[str, Any]], AsyncMock]:
    expiries = _expiry_rows(now, offsets)

    async def _unified(symbol: str, expiry: str | None = None, **kw: Any) -> Any:
        assert expiry is not None
        return results.get(expiry, {"max_pain": 100.0, "distance_pct": 1.0})

    unified = AsyncMock(side_effect=_unified)
    with (
        patch(f"{_MODULE}._now_ny", return_value=now),
        _patched(
            **_mocks(
                expiries=AsyncMock(return_value=expiries), unified_max_pain=unified
            )
        ),
    ):
        raw = await _fetch()
    return raw["month_max_pains"], unified


@pytest.mark.asyncio
async def test_far_expiries_use_snapshot_with_age() -> None:
    now = datetime(2026, 6, 10, 12, 0, tzinfo=_ET)
    exps = _expiry_rows(now, [3, 10, 20])
    clock = time.time()
    with patch(f"{_MODULE}.time.time", return_value=clock):
        rows, unified = await _month_rows(
            now,
            [3, 10, 20],
            {
                exps[1]: {"max_pain": 101.0, "data_as_of": clock - 300.0},
                exps[2]: {"max_pain": 102.0, "data_as_of": clock - 5.0},
            },
        )

    by_call = {c.kwargs["expiry"]: c.kwargs for c in unified.call_args_list}
    assert by_call[exps[0]] == {"expiry": exps[0], "force_refresh": True}
    for exp in exps[1:]:
        assert by_call[exp] == {
            "expiry": exp,
            "force_refresh": False,
            "max_cache_age_s": 1800,
        }
    assert [r["expiry"] for r in rows] == exps
    assert "snapshot_age_s" not in rows[0]
    assert rows[1]["snapshot_age_s"] == pytest.approx(300.0, abs=0.5)
    assert "snapshot_age_s" not in rows[2]  # < 60 秒視同即時


@pytest.mark.asyncio
async def test_snapshot_without_data_as_of_has_unknown_age() -> None:
    now = datetime(2026, 6, 10, 12, 0, tzinfo=_ET)
    rows, _ = await _month_rows(now, [3, 10], {})

    assert "snapshot_age_s" not in rows[0]
    assert "snapshot_age_s" in rows[1] and rows[1]["snapshot_age_s"] is None


@pytest.mark.asyncio
async def test_settled_same_day_expiry_goes_snapshot_and_next_is_live() -> None:
    now = datetime(2026, 6, 10, 16, 30, tzinfo=_ET)
    exps = _expiry_rows(now, [0, 2, 9])
    rows, unified = await _month_rows(now, [0, 2, 9], {})

    by_call = {c.kwargs["expiry"]: c.kwargs for c in unified.call_args_list}
    assert by_call[exps[0]]["force_refresh"] is False
    assert by_call[exps[1]]["force_refresh"] is True
    assert by_call[exps[2]]["force_refresh"] is False
    assert "snapshot_age_s" in rows[0] and "snapshot_age_s" not in rows[1]


# ------------------------------------------------------------------ 資料模型傳遞


@pytest.mark.asyncio
async def test_process_symbol_hub_data_passes_fetch_gaps(
    _no_network_and_fast_waits: NetworkGuard,
) -> None:
    raw: dict[str, Any] = {
        "df_spy": pd.DataFrame(),
        "macro_raw": {"vix": 15.0},
        "quote": {"c": 120.0, "pc": 119.0},
        "skew_data": {},
        "pcr_data": {},
        "uoa_data": [],
        "sto_physical_cap_strikes": [],
        "max_pain_data": {},
        "iv_metrics": None,
        "poly_markets": [],
        "ddp_report": {},
        "df_hist_1d": pd.DataFrame(),
        "month_max_pains": [],
        "gex_profile_data": None,
        "volume_profile": None,
        "atr_15m": 0.0,
        "session_vwap": 0.0,
        "bar_15m": None,
        "catalysts": [],
        "fetch_gaps": {"Skew": "timeout"},
    }

    async def _run(data: dict[str, Any]) -> dict[str, Any]:
        with (
            patch("services.asset_manager.AssetManager.get_assets", return_value=[]),
            patch("market_math.analyze_symbol", new_callable=AsyncMock) as m,
            patch(
                "cogs.unified_terminal.utils.find_matching_polymarket_odds",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch(
                "cogs.unified_terminal.utils.calculate_polymarket_weighted_odds",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch("database.get_full_user_context", return_value=MagicMock()),
        ):
            m.return_value = {"symbol": "NVDA", "price": 120.0}
            dd: SymbolDeepDiveMixin = _DD()
            return await dd._process_symbol_hub_data("NVDA", 1, data)

    assert (await _run(raw))["fetch_gaps"] == {"Skew": "timeout"}
    del raw["fetch_gaps"]
    assert (await _run(raw))["fetch_gaps"] == {}
    # 既有的資料轉換流程並未整體離線 fake（連線被攔截後走降級路徑，與本測試無關）。
    _no_network_and_fast_waits.reset()
