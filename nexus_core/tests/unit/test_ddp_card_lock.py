"""DDP v2.0 卡片、SSOT 狀態鎖與分級推播接線。

模擬數據皆為假設值。
"""

from __future__ import annotations

import re
from contextlib import AbstractContextManager, contextmanager
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cogs.embed_builders.report_embeds import create_ddp_embed
from market_analysis import ddp_rules as rules
from services import ddp_lock_service
from services.escape_valve_service import EscapeValveBlock

_RED = "services.mdd_guard_service.is_red_lockout_active"
_VIEW = "services.mdd_guard_service.get_effective_mdd_view"
_VALVE = "services.escape_valve_service.get_escape_valve_entry_block"
_MACRO = "services.macro_state_service.get_shared_macro_state"
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

_LAUNCH = "🚀 警報：Nexus 戴維斯雙擊啟動 (DDP) | {}"
_LOCKED = "🔒 [系統封鎖中・僅供紀錄] 戴維斯雙擊啟動 (DDP) | {}"
_WATCH = "👀 觀察：Nexus 戴維斯雙擊觀察池 (DDP) | {}"
_GUIDE_1 = "後續路由：交估值框架做 Reverse DCF 錯殺檢驗（對應第 0 段 A），禁直接追價。"
_GUIDE_2 = "後續路由：下單前須通過微觀硬鎖（DTE >= 5 牆體／遠期 Max Pain／財報鎖）。"


def _report(symbol: str = "AAA", tier: str = rules.ACTIONABLE, **extra: Any) -> Dict:
    report: Dict[str, Any] = {
        "symbol": symbol,
        "is_ddp": True,
        "tier": tier,
        "current_pe": 18.0,
        "pe_mean_3y": 24.0,
        "eps_growth": 0.25,
        "rev_accel": True,
        "confidence_score": 82.5,
        "forward_pe": 15.0,
        "fiscal_period": "2026-10-31",
        "pe_basis": "TTM",
        "pe_percentile_rank": 12.0,
        "forward_eps_growth": 0.3,
        "peg": 0.5,
        "rvol": 1.5,
        "technicals_ok": True,
        "warnings": [],
        "penalties": {},
        "degraded_fields": [],
        "score_components": {"估值": 22.5, "前瞻": 15.0, "品質": 10.0, "趨勢": 20.0},
    }
    report.update(extra)
    return report


def _text(embed: Any) -> str:
    parts = [embed.title or "", embed.description or ""]
    parts += [f"{f.name}\n{f.value}" for f in embed.fields]
    return _ANSI_RE.sub("", "\n".join(parts))


@contextmanager
def _state(
    *,
    red: bool = False,
    block: Optional[EscapeValveBlock] = None,
    regime: str = "A",
) -> Iterator[AsyncMock]:
    macro = AsyncMock(return_value=SimpleNamespace(regime=regime))
    with (
        patch(_RED, new=AsyncMock(return_value=red)),
        patch(_VALVE, new=AsyncMock(return_value=block)),
        patch(_MACRO, new=macro),
    ):
        yield macro


def _valve_blocked() -> AbstractContextManager[Any]:
    return _state(block=EscapeValveBlock("逃生閥測試封鎖", False))


# ── 狀態鎖與卡片標題 ────────────────────────────────────────


@pytest.mark.parametrize(
    ("kwargs", "reason", "unknown"),
    [
        (
            {"block": EscapeValveBlock("逃生閥測試封鎖", False)},
            "逃生閥測試封鎖",
            False,
        ),
        ({"block": EscapeValveBlock("讀取失敗測試", True)}, "讀取失敗測試", True),
        ({"red": True}, "MDD 紅燈清倉靜默期", False),
        ({"regime": "C"}, "大盤體制 C", False),
        ({"regime": "UNKNOWN"}, "大盤體制未知", True),
    ],
)
async def test_locked_states_render_lock_card(
    kwargs: Dict[str, Any], reason: str, unknown: bool
) -> None:
    with _state(**kwargs), patch(_VIEW, new=AsyncMock()):
        lock = await ddp_lock_service.get_ddp_entry_lock(1)
    assert lock.locked and lock.unknown is unknown
    embed = create_ddp_embed(_report(), lock)
    assert embed.title == _LOCKED.format("AAA")
    text = _text(embed)
    assert reason in text
    assert ("風控狀態未知" in text) is unknown
    assert "🚀" not in text
    assert f"封鎖期間不得進場。\n{_GUIDE_2}" in text


async def test_normal_state_renders_launch_card() -> None:
    with _state():
        lock = await ddp_lock_service.get_ddp_entry_lock(1)
    assert not lock.locked
    embed = create_ddp_embed(_report(), lock)
    assert embed.title == _LAUNCH.format("AAA")
    text = _text(embed)
    assert _GUIDE_2 in text and "封鎖期間不得進場" not in text
    assert "戴維斯雙擊引擎 v2.0" in (embed.footer.text or "")


async def test_regime_argument_skips_lookup() -> None:
    with _state(regime="A") as macro:
        lock = await ddp_lock_service.get_ddp_entry_lock(1, regime="C")
    assert lock.regime_c and not lock.account_blocked
    macro.assert_not_awaited()


async def test_lock_never_raises_on_failures() -> None:
    boom = AsyncMock(side_effect=RuntimeError("db"))
    with patch(_RED, new=boom), patch(_VALVE, new=boom), patch(_MACRO, new=boom):
        lock = await ddp_lock_service.get_ddp_entry_lock(1)
    assert lock.account_blocked and lock.unknown and lock.locked


async def test_mdd_view_read_failure_marks_unknown() -> None:
    with (
        patch(_VIEW, new=AsyncMock(side_effect=RuntimeError("db"))),
        patch(_VALVE, new=AsyncMock(return_value=None)),
    ):
        lock = await ddp_lock_service.get_account_entry_lock(1)
    assert lock.account_blocked and lock.unknown
    assert lock.reasons == ("MDD 狀態讀取失敗",)


def test_actionable_without_lock_is_locked_card() -> None:
    embed = create_ddp_embed(_report())
    assert embed.title == _LOCKED.format("AAA")
    assert "風控狀態未知" in _text(embed)


def test_missing_tier_is_watch_card() -> None:
    report = _report()
    del report["tier"]
    embed = create_ddp_embed(report, rules.DdpEntryLock())
    assert embed.title == _WATCH.format("AAA")
    assert _GUIDE_1 in _text(embed)


def test_tier_is_read_not_rederived_from_score() -> None:
    embed = create_ddp_embed(
        _report(tier=rules.WATCHLIST, confidence_score=99.0), rules.DdpEntryLock()
    )
    assert embed.title == _WATCH.format("AAA")


# ── 卡片內容 ────────────────────────────────────────────────


def test_metric_table_and_bar() -> None:
    embed = create_ddp_embed(_report(), rules.DdpEntryLock())
    text = _text(embed)
    for token in (
        "TTM",
        "18.00",
        "24.00",
        "P12",
        "Low [=o----------] High",
        "0.50（合理）",
        "+25.0%",
        "+30.0%",
        "82.5/100",
        "溫和放量",
    ):
        assert token in text, token
    assert "或 OCF>0" not in text
    assert "風險提示" not in text
    # 指標欄標籤視覺寬度不超過 24
    for line in _ANSI_RE.sub("", embed.fields[0].value or "").split("\n"):
        if " | " in line:
            label = line.split(" | ")[0].rstrip()
            assert sum(2 if ord(c) > 127 else 1 for c in label) <= 24, label


def test_missing_values_show_placeholder() -> None:
    embed = create_ddp_embed({"symbol": "AAA", "tier": rules.WATCHLIST, "warnings": []})
    text = _text(embed)
    assert text.count("資料不足") >= 9
    assert "Low [" not in text and "nan" not in text


def test_risk_block_and_cyclical_valuation() -> None:
    report = _report(
        "MU",
        rules.WATCHLIST,
        is_cyclical=True,
        price_to_book=2.1,
        price_to_book_rank=40.0,
        ev_to_sales=None,
        warnings=[rules.WARNING_CYCLE_PEAK],
        penalties={"週期見頂風險": -25.0},
        degraded_fields=["30 日 EPS 上修"],
    )
    text = _text(create_ddp_embed(report))
    for token in (
        "⚠️ 風險提示",
        rules.WARNING_CYCLE_PEAK,
        "週期見頂風險 -25",
        "資料降級: 30 日 EPS 上修",
        "2.10（P40）",
        "EV/Sales（現值）",
        "扣分合計: -25",
    ):
        assert token in text, token


# ── 自動掃描分流 ────────────────────────────────────────────


async def _scan(
    reports: List[Dict[str, Any]], uids: tuple[int, ...] = (7,)
) -> List[tuple[int, str, str]]:
    """跑一輪自動掃描，回傳 (uid, 卡片標題, 去重鍵)。record_signal 用真實資料庫。"""
    from cogs.trading.scan import MarketScanCog

    cog = MarketScanCog(MagicMock())
    cog.trading_service.run_ddp_scan = AsyncMock(  # type: ignore[method-assign]
        return_value=reports
    )
    notify = AsyncMock(return_value=True)
    watchlist = [(uid, r["symbol"], 1) for uid in uids for r in reports]
    ctx = SimpleNamespace(load_failed=False, option_alert_mode=1)
    with (
        patch("cogs.trading.scan.database.get_all_watchlist", return_value=watchlist),
        patch("cogs.trading.scan.database.get_full_user_context", return_value=ctx),
        patch("cogs.trading.scan.is_scanner_enabled", new=AsyncMock(return_value=True)),
        patch("cogs.trading.scan.is_channel_enabled", new=AsyncMock(return_value=True)),
        patch("cogs.trading.scan.notify", notify),
    ):
        await cog._run_market_scan_logic(is_auto=True)
    return [
        (c.args[1], c.kwargs["embed"].title, c.kwargs["dedup_key"])
        for c in notify.await_args_list
    ]


def _tiers(db_conn: Any, symbol: str) -> List[str]:
    rows = db_conn.execute(
        "SELECT tier FROM ddp_signals WHERE symbol=? ORDER BY id", (symbol,)
    )
    return [str(row[0]) for row in rows.fetchall()]


async def test_locked_then_unlocked_sends_launch_once(db_conn: Any) -> None:
    report = _report("LCK")
    with _valve_blocked():
        first = await _scan([report])
        again = await _scan([report])
    assert [title for _, title, _ in first] == [_LOCKED.format("LCK")]
    assert first[0][2].startswith("ddp_alert_7_LCK_ACTIONABLE_LOCKED_")
    assert again == []
    with _state():
        unlocked = await _scan([report])
        repeated = await _scan([report])
    assert [title for _, title, _ in unlocked] == [_LAUNCH.format("LCK")]
    assert unlocked[0][2].startswith("ddp_alert_7_LCK_ACTIONABLE_2")
    assert repeated == []
    assert _tiers(db_conn, "LCK") == [rules.ACTIONABLE_LOCKED, rules.ACTIONABLE]


@pytest.mark.parametrize("regime", ["C", "UNKNOWN"])
async def test_regime_lock_queried_once_per_scan(regime: str, db_conn: Any) -> None:
    symbols = (f"R1{regime}", f"R2{regime}")
    with _state(regime=regime) as macro:
        sent = await _scan([_report(s) for s in symbols], uids=(7, 8))
    assert macro.await_count == 1
    assert [(uid, title) for uid, title, _ in sent] == [
        (uid, _LOCKED.format(symbol)) for symbol in symbols for uid in (7, 8)
    ]


async def test_locked_and_unlocked_recipients_split(db_conn: Any) -> None:
    async def _red(uid: int) -> bool:
        return uid == 8

    with (
        _state(),
        patch(_RED, new=AsyncMock(side_effect=_red)),
        patch(_VIEW, new=AsyncMock()),
    ):
        sent = await _scan([_report("SPL")], uids=(7, 8))
    assert [(uid, title) for uid, title, _ in sent] == [
        (8, _LOCKED.format("SPL")),
        (7, _LAUNCH.format("SPL")),
    ]


async def test_watchlist_upgrade_pushed_once(db_conn: Any) -> None:
    watch, action = _report("UPG", rules.WATCHLIST), _report("UPG")
    with _state() as macro:
        first = await _scan([watch])
        assert macro.await_count == 0
        assert await _scan([watch]) == []
        upgraded = await _scan([action])
        assert await _scan([action]) == []
        assert await _scan([watch]) == []
    assert [title for _, title, _ in first] == [_WATCH.format("UPG")]
    assert first[0][2].startswith("ddp_alert_7_UPG_WATCHLIST_")
    assert [title for _, title, _ in upgraded] == [_LAUNCH.format("UPG")]
    assert _tiers(db_conn, "UPG") == [rules.WATCHLIST, rules.ACTIONABLE]


async def test_watchlist_blocked_account_keeps_quota(db_conn: Any) -> None:
    report = _report("BLK", rules.WATCHLIST)
    with _valve_blocked():
        assert await _scan([report]) == []
    assert _tiers(db_conn, "BLK") == []
    with _state():
        assert len(await _scan([report])) == 1


async def test_watchlist_ignores_regime_c(db_conn: Any) -> None:
    with _state(regime="C"):
        sent = await _scan([_report("RGC", rules.WATCHLIST)])
    assert [title for _, title, _ in sent] == [_WATCH.format("RGC")]


async def test_degraded_technicals_not_recorded(db_conn: Any) -> None:
    report = _report("DEG", rules.WATCHLIST, technicals_ok=False)
    with _state():
        assert await _scan([report]) == []
    assert _tiers(db_conn, "DEG") == []


# ── 強制掃描 ────────────────────────────────────────────────


async def test_forced_scan_uses_caller_lock_without_record(db_conn: Any) -> None:
    from cogs.trading.scan import MarketScanCog

    cog = MarketScanCog(MagicMock())
    cog.trading_service.run_ddp_scan = AsyncMock(  # type: ignore[method-assign]
        return_value=[_report("FRC")]
    )
    caller = MagicMock()
    caller.id = 42
    caller.send = AsyncMock()
    valve = AsyncMock(return_value=EscapeValveBlock("逃生閥測試封鎖", False))
    with (
        _state(),
        patch(_VALVE, new=valve),
        patch(
            "cogs.trading.scan.database.get_all_watchlist",
            return_value=[(7, "FRC", 1)],
        ),
    ):
        await cog._run_market_scan_logic(is_auto=False, triggered_by=caller)
    valve.assert_awaited_once_with(42)
    embeds = [c.kwargs["embed"] for c in caller.send.await_args_list if c.kwargs]
    assert [e.title for e in embeds] == [_LOCKED.format("FRC")]
    assert _tiers(db_conn, "FRC") == []
