"""特殊結算／指數調整日覆盤標記與前向統計分離測試。"""

from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from calibration.config import CalibrationConfig
from calibration.forward_log import build_forward_report
from calibration.report import render_markdown
from cogs.analyst_agent import AnalystAgent
from cogs.embed_builders.order_embeds.post_market_intelligence import (
    build_post_market_intelligence_embed,
)
from cogs.embed_builders.report_embeds import create_portfolio_report_embed
from cogs.trading.after_market import AfterMarketCog
from market_analysis.option_expiry_calendar import (
    SPECIAL_SETTLEMENT_DATES,
    SPECIAL_SETTLEMENT_TAG,
    SpecialSettlementInfo,
    get_special_settlement_info,
    is_quad_witching_date,
)

NY_TZ = ZoneInfo("America/New_York")

TOP_KEYS = {
    "report_status",
    "macro_snapshot",
    "pnl_attribution_since_entry",
    "aggregate_risk_metrics",
    "positions",
    "sectors",
    "poly_events",
    "spy_max_pain",
}


def _fake_datetime_cls(target_ny: datetime) -> type[datetime]:
    class _FakeDatetime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> _FakeDatetime:
            dt = (
                target_ny.replace(tzinfo=None)
                if tz is None
                else target_ny.astimezone(tz)
            )
            return cls(
                dt.year,
                dt.month,
                dt.day,
                dt.hour,
                dt.minute,
                dt.second,
                dt.microsecond,
                dt.tzinfo,
            )

    return _FakeDatetime


# ── 日曆判定與標記查詢 ────────────────────────────────────────────────────────


def test_normal_and_invalid_dates_return_none() -> None:
    for day in (
        "2026-12-21",
        date(2026, 12, 21),
        "2026-11-20",  # 一般月線 OpEx（非四巫月）
        "2026-01-16",
        None,
        "",
        "not-a-date",
    ):
        assert get_special_settlement_info(day) is None

    assert is_quad_witching_date("2026-12-21") is False
    assert is_quad_witching_date("2026-11-20") is False
    assert is_quad_witching_date("garbage") is False


def test_quad_witching_and_configured_dates() -> None:
    assert "2026-12-18" in SPECIAL_SETTLEMENT_DATES

    # 2026-06-19 為 Juneteenth NYSE 休市，6 月四巫日提前至 2026-06-18
    for day in ("2026-03-20", "2026-06-18", "2026-09-18", "2026-12-18"):
        assert is_quad_witching_date(day) is True
    assert is_quad_witching_date("2026-06-19") is False

    march = get_special_settlement_info("2026-03-20")
    assert march == SpecialSettlementInfo(
        trade_date="2026-03-20",
        description="四巫日",
        is_quad_witching=True,
    )
    assert march is not None
    assert march.formatted_label == f"{SPECIAL_SETTLEMENT_TAG}（四巫日）"

    dec18 = get_special_settlement_info(date(2026, 12, 18))
    assert dec18 is not None
    assert dec18.is_quad_witching is True
    assert dec18.description == "四巫日 + Nasdaq-100 調整"
    assert (
        dec18.formatted_label == f"{SPECIAL_SETTLEMENT_TAG}（四巫日 + Nasdaq-100 調整）"
    )
    assert dec18.to_dict()["description"] == "四巫日 + Nasdaq-100 調整"


def test_quad_witching_shifts_earlier_on_nyse_holiday() -> None:
    # 若 3 月第三個週五休市，四巫日應隨 monthly_opex_date 提前至週四
    def _mock_trading_day(d: date) -> bool:
        return d != date(2026, 3, 20)

    with patch(
        "market_analysis.option_expiry_calendar.is_nyse_trading_day",
        side_effect=_mock_trading_day,
    ):
        assert is_quad_witching_date("2026-03-20") is False
        assert is_quad_witching_date("2026-03-19") is True
        info = get_special_settlement_info("2026-03-19")
        assert info is not None
        assert info.is_quad_witching is True
        assert info.description == "四巫日"


def test_custom_extra_dates_non_quad_witching() -> None:
    info = get_special_settlement_info(
        "2026-11-25",
        extra_dates={"2026-11-25": "MSCI 指數調整"},
    )
    assert info is not None
    assert info.trade_date == "2026-11-25"
    assert info.is_quad_witching is False
    assert info.description == "MSCI 指數調整"
    assert info.formatted_label == f"{SPECIAL_SETTLEMENT_TAG}（MSCI 指數調整）"


# ── 盤後 Embed 渲染 ──────────────────────────────────────────────────────────


def test_post_market_intelligence_embed_tag_only_on_special_day() -> None:
    base = build_post_market_intelligence_embed([])
    normal = build_post_market_intelligence_embed([], report_date="2026-12-21")
    special = build_post_market_intelligence_embed([], report_date="2026-12-18")

    assert normal[0].description == base[0].description
    assert SPECIAL_SETTLEMENT_TAG not in (normal[0].description or "")

    desc = special[0].description or ""
    assert SPECIAL_SETTLEMENT_TAG in desc
    assert "四巫日 + Nasdaq-100 調整" in desc


def test_portfolio_report_embed_tag_only_on_special_day() -> None:
    # 空持倉分支
    empty_base = create_portfolio_report_embed([])
    empty_normal = create_portfolio_report_embed([], report_date="2026-12-21")
    empty_special = create_portfolio_report_embed([], report_date="2026-12-18")
    assert empty_normal.description == empty_base.description
    assert SPECIAL_SETTLEMENT_TAG not in (empty_normal.description or "")
    assert SPECIAL_SETTLEMENT_TAG in (empty_special.description or "")
    assert "四巫日 + Nasdaq-100 調整" in (empty_special.description or "")

    # 一般持倉／宏觀分支
    lines = ["🌐 **【宏觀風險與資金水位報告】**", "正常"]
    pop_base = create_portfolio_report_embed(lines)
    pop_normal = create_portfolio_report_embed(lines, report_date="2026-12-21")
    pop_special = create_portfolio_report_embed(lines, report_date=date(2026, 12, 18))
    assert pop_normal.description == pop_base.description
    assert SPECIAL_SETTLEMENT_TAG not in (pop_normal.description or "")
    assert SPECIAL_SETTLEMENT_TAG in (pop_special.description or "")
    assert "四巫日 + Nasdaq-100 調整" in (pop_special.description or "")


# ── Dispatcher 貫通 ──────────────────────────────────────────────────────────


async def _run_analyst_dispatch(
    target_ny: datetime,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    bot = MagicMock()
    with patch("discord.ext.tasks.Loop.start"):
        agent = AnalystAgent(bot)
    agent.gather_sector_rotation_data = AsyncMock(  # type: ignore[method-assign]
        return_value={
            "vix": 16.0,
            "vix_tier_name": "Low",
            "spy_price": 500.0,
            "sectors": [],
            "poly_events": [],
            "spy_max_pain": None,
        }
    )
    ctx = SimpleNamespace(
        enable_analyst_agent=True, capital=100000.0, load_failed=False
    )
    with (
        patch("cogs.analyst_agent.datetime", _fake_datetime_cls(target_ny)),
        patch("database.purge_old_cache", return_value=0),
        patch(
            "services.trading_service.TradingService.get_after_market_report_data",
            new_callable=AsyncMock,
            return_value={},
        ),
        patch("database.get_all_user_ids", return_value=[7]),
        patch("database.is_notification_enabled", return_value=True),
        patch("database.get_full_user_context", return_value=ctx),
        patch("cogs.analyst_agent.is_memory_safe", return_value=True),
        patch(
            "cogs.analyst_agent.generate_analyst_report",
            new_callable=AsyncMock,
            return_value="ok",
        ) as gen,
        patch(
            "services.withdrawal_runway_service.get_runway_display",
            new_callable=AsyncMock,
            return_value=(None, False),
        ),
        patch(
            "services.downside_risk_service.get_downside_snapshots",
            new_callable=AsyncMock,
            return_value=([], []),
        ),
        patch(
            "services.mdd_guard_service.build_mdd_report_field",
            new_callable=AsyncMock,
            return_value=("MDD", "ok", False),
        ),
        patch(
            "cogs.embed_builder.build_post_market_intelligence_embed", return_value=[]
        ) as build,
        patch("cogs.analyst_agent.notify_many", new_callable=AsyncMock),
    ):
        await agent.dispatch_post_market_intelligence()

    report_type, raw_data = gen.call_args.args[0], gen.call_args.args[1]
    return str(report_type), dict(raw_data), dict(build.call_args.kwargs)


@pytest.mark.asyncio
async def test_analyst_dispatch_attaches_tag_only_on_special_day() -> None:
    rt_norm, raw_norm, kw_norm = await _run_analyst_dispatch(
        datetime(2026, 12, 21, 16, 20, tzinfo=NY_TZ)
    )
    assert set(raw_norm) == TOP_KEYS
    assert "special_settlement_day" not in raw_norm["macro_snapshot"]
    assert SPECIAL_SETTLEMENT_TAG not in rt_norm
    assert kw_norm["report_date"] == date(2026, 12, 21)

    rt_spec, raw_spec, kw_spec = await _run_analyst_dispatch(
        datetime(2026, 12, 18, 16, 20, tzinfo=NY_TZ)
    )
    assert set(raw_spec) == TOP_KEYS
    assert raw_spec["macro_snapshot"]["special_settlement_day"]["description"] == (
        "四巫日 + Nasdaq-100 調整"
    )
    assert SPECIAL_SETTLEMENT_TAG in rt_spec
    assert "四巫日 + Nasdaq-100 調整" in rt_spec
    assert kw_spec["report_date"] == date(2026, 12, 18)


@pytest.mark.asyncio
async def test_after_market_pipeline_attaches_tag_only_on_special_day() -> None:
    async def _run_pipeline(
        target_ny: datetime,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        bot = MagicMock()
        bot.get_cog.return_value = None
        with patch("discord.ext.tasks.Loop.start"):
            cog = AfterMarketCog(bot)
        cog.trading_service = MagicMock()
        cog.trading_service.get_after_market_report_data = AsyncMock(
            return_value={
                5: {
                    "report_lines": [],
                    "hedge_analysis": {},
                    "runway": None,
                    "runway_stale": False,
                }
            }
        )
        with (
            patch("cogs.trading.after_market.datetime", _fake_datetime_cls(target_ny)),
            patch(
                "cogs.trading.after_market.create_portfolio_report_embed"
            ) as mk_embed,
            patch("cogs.trading.after_market.database"),
        ):
            mk_embed.return_value = MagicMock(fields=[])
            stats = await cog._run_after_market_report_pipeline(dry_run=True)
        return stats, dict(mk_embed.call_args.kwargs)

    stats_norm, kw_norm = await _run_pipeline(
        datetime(2026, 12, 21, 16, 20, tzinfo=NY_TZ)
    )
    assert "special_settlement_tag" not in stats_norm
    assert kw_norm["report_date"] == date(2026, 12, 21)

    stats_spec, kw_spec = await _run_pipeline(
        datetime(2026, 12, 18, 16, 20, tzinfo=NY_TZ)
    )
    assert SPECIAL_SETTLEMENT_TAG in stats_spec["special_settlement_tag"]
    assert "四巫日 + Nasdaq-100 調整" in stats_spec["special_settlement_tag"]
    assert kw_spec["report_date"] == date(2026, 12, 18)


# ── 前向蒐集覆盤分離與報告渲染 ────────────────────────────────────────────────


def _fwd_row(day: str, touch: int, idx: int) -> dict[str, Any]:
    return {
        "evaluator": "ENTRY_SQUEEZE",
        "regime": "I",
        "source": "WATCHLIST_ADVISOR",
        "symbol": f"SYM{idx}",
        "bar_ts": f"{day}T15:50:00-05:00",
        "decision": 1,
        "direction": "LONG",
        "first_touch_k15": touch,
        "fwd_ret_5d": 0.01 if touch == 1 else -0.02,
        "spot": 100.0,
        "next_negative_node": 95.0,
        "atr_1d": 2.0,
        "resistance_wall": 105.0,
        "atr_15m": 0.5,
        "put_wall": 95.0,
        "conditions_mask": 1,
        "conditions_evaluated_mask": 1,
        "features_json": "{}",
    }


def test_forward_report_separates_special_settlement_by_default() -> None:
    cfg = CalibrationConfig(n_boot=100, seed=7)
    normal_rows = [_fwd_row("2026-12-21", 1, i) for i in range(105)]
    special_rows = [_fwd_row("2026-12-18", -1, i) for i in range(5)]
    mixed_df = pd.DataFrame(normal_rows + special_rows)
    normal_only_df = pd.DataFrame(normal_rows)

    # 純正常日資料集：不影響 sections 且 markdown 不出現獨立統計區塊
    normal_report = build_forward_report(normal_only_df, cfg)
    assert normal_report["special_settlement_summary"]["n_rows"] == 0
    normal_md = render_markdown(
        {
            "generated_at": "x",
            "config": {},
            "parameters": [],
            "event_tables": [],
            "forward_collection": normal_report,
        }
    )
    assert "特殊結算／指數調整日獨立統計" not in normal_md

    # 混合資料集：預設將 2026-12-18（全敗）分離，不污染日常勝率
    separated = build_forward_report(mixed_df, cfg)
    assert len(separated["sections"]) == 1
    assert separated["sections"][0]["n"] == 105
    assert separated["sections"][0]["win_rate"] == pytest.approx(1.0)

    summary = separated["special_settlement_summary"]
    assert summary["tag"] == SPECIAL_SETTLEMENT_TAG
    assert summary["n_rows"] == 5
    assert summary["dates"] == {"2026-12-18": "四巫日 + Nasdaq-100 調整"}
    assert len(summary["sections"]) == 1
    assert summary["sections"][0]["n"] == 5

    md = render_markdown(
        {
            "generated_at": "x",
            "config": {},
            "parameters": [],
            "event_tables": [],
            "forward_collection": separated,
        }
    )
    assert "### 特殊結算／指數調整日獨立統計" in md
    assert SPECIAL_SETTLEMENT_TAG in md
    assert "2026-12-18（四巫日 + Nasdaq-100 調整）" in md
    assert "`ENTRY_SQUEEZE` decision=1：n=5" in md

    # separate_special_settlement=False 時保留合併計算
    combined = build_forward_report(mixed_df, cfg, separate_special_settlement=False)
    assert combined["sections"][0]["n"] == 110
    assert combined["sections"][0]["win_rate"] < 1.0
    assert combined["special_settlement_summary"]["sections"] == []
    combined_md = render_markdown(
        {
            "generated_at": "x",
            "config": {},
            "parameters": [],
            "event_tables": [],
            "forward_collection": combined,
        }
    )
    assert "特殊結算／指數調整日獨立統計" not in combined_md


@pytest.mark.asyncio
async def test_after_market_live_analyst_path_returns_tag() -> None:
    bot = MagicMock()
    analyst = MagicMock()
    analyst.dispatch_post_market_intelligence = AsyncMock()
    bot.get_cog.return_value = analyst
    with patch("discord.ext.tasks.Loop.start"):
        cog = AfterMarketCog(bot)

    target = datetime(2026, 12, 18, 16, 20, tzinfo=NY_TZ)
    with (
        patch("cogs.trading.after_market.datetime", _fake_datetime_cls(target)),
        patch("cogs.trading.after_market.database") as db,
    ):
        db.get_all_user_ids.return_value = [1, 2]
        stats = await cog._run_after_market_report_pipeline(dry_run=False)

    analyst.dispatch_post_market_intelligence.assert_awaited_once()
    assert stats["users_total"] == 2 and stats["users_queued"] == 2
    assert SPECIAL_SETTLEMENT_TAG in stats["special_settlement_tag"]
