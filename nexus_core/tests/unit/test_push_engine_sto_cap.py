"""STO 買權物理封頂三分桶與兩階段驗證狀態機單元測試。"""

from __future__ import annotations

import ast
import pathlib
from datetime import date, datetime, timezone
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import pytest

from market_analysis.push_engine.sto_cap import (
    STO_CAP_MIN_OI_DELTA,
    STO_CAP_MIN_OI_RATIO,
    STO_INTRAWEEK_MAX_DTE,
    STO_INTRAWEEK_MIN_DTE,
    STO_MIDTERM_MIN_DTE,
    STO_WEEKLY_PIN_MAX_DTE,
    StoCapRecord,
    classify_sto_dte_bucket,
    create_intraday_sto_cap,
    effective_confirmed_sto_cap,
    is_weekly_pin_noise_sto,
    review_sto_cap_post_market,
    unlock_if_friday_close,
    verify_sto_cap_next_day_oi,
)
from tests.unit.test_push_engine_dry_run import Harness, M, _tick_at, at, h

__all__ = ["h"]

_STO_CAP_PATH = (
    pathlib.Path(__file__).resolve().parents[2]
    / "market_analysis"
    / "push_engine"
    / "sto_cap.py"
)


def test_sto_cap_module_is_pure_leaf() -> None:
    """葉節點不變式：不得匯入 I/O、資料庫、discord 或呼叫 datetime.now()。"""
    source = _STO_CAP_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: set[str] = set()
    called_attrs: set[str] = set()
    called_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute):
                called_attrs.add(node.func.attr)
            elif isinstance(node.func, ast.Name):
                called_names.add(node.func.id)
    assert imported.isdisjoint(
        {"discord", "sqlite3", "database", "services", "datetime"}
    )
    assert "now" not in called_attrs
    assert "open" not in called_names


def test_classify_sto_dte_bucket_partitions_with_zero_gap() -> None:
    """0–2 / 3–4 / >=5 三分桶必須連續覆蓋全部非負整數且無真空帶。"""
    assert (STO_WEEKLY_PIN_MAX_DTE, STO_INTRAWEEK_MIN_DTE) == (2, 3)
    assert (STO_INTRAWEEK_MAX_DTE, STO_MIDTERM_MIN_DTE) == (4, 5)
    assert (STO_CAP_MIN_OI_DELTA, STO_CAP_MIN_OI_RATIO) == (500, 0.25)

    for dte in range(0, 60):
        bucket = classify_sto_dte_bucket(dte)
        if dte <= 2:
            assert bucket == "WEEKLY_PIN_NOISE"
        elif dte <= 4:
            assert bucket == "INTRAWEEK_PRESSURE"
        else:
            assert bucket == "MIDTERM_TWO_STAGE"

    with pytest.raises(ValueError):
        classify_sto_dte_bucket(-1)
    with pytest.raises(ValueError):
        classify_sto_dte_bucket(True)


def test_acceptance_scenario_2_pltr_short_term_buckets_and_friday_unlock() -> None:
    """驗收情境 2（PLTR）：DTE=0 與 DTE=3,4 分類，週五收盤自動解鎖。"""
    pltr_dte0 = create_intraday_sto_cap(
        "PLTR", "2026-12-04", 70.0, 0, 1200, 800, "2026-12-04"
    )
    pltr_dte3 = create_intraday_sto_cap(
        "PLTR", "2026-12-07", 72.0, 3, 900, 600, "2026-12-04"
    )
    pltr_dte4 = create_intraday_sto_cap(
        "PLTR", "2026-12-08", 75.0, 4, 900, 600, "2026-12-04"
    )

    assert pltr_dte0.dte_bucket == "WEEKLY_PIN_NOISE"
    assert pltr_dte0.status == "WEEKLY_PIN_NOISE"
    assert pltr_dte0.is_hard_cap is False
    assert pltr_dte0.is_auto_unlock_friday is True

    for intra in (pltr_dte3, pltr_dte4):
        assert intra.dte_bucket == "INTRAWEEK_PRESSURE"
        assert intra.status == "INTRAWEEK_PRESSURE"
        assert intra.is_hard_cap is False
        assert intra.is_auto_unlock_friday is True

    # 非週五收盤不得提前解鎖
    assert unlock_if_friday_close(pltr_dte0, is_friday_close=False) == pltr_dte0
    assert unlock_if_friday_close(pltr_dte3, is_friday_close=False) == pltr_dte3

    # 週五收盤兩類短週期皆自動解鎖
    assert unlock_if_friday_close(pltr_dte0, is_friday_close=True).status == "CLEARED"
    assert unlock_if_friday_close(pltr_dte3, is_friday_close=True).status == "CLEARED"
    assert unlock_if_friday_close(pltr_dte4, is_friday_close=True).status == "CLEARED"


def test_acceptance_scenario_2_net_post_market_bto_flip_clears() -> None:
    """驗收情境 2（NET）：12/18 $400C DTE=14 盤中暫定警示，盤後反轉 BTO 即解除。"""
    net_intraday = create_intraday_sto_cap(
        "NET", "2026-12-18", 400.0, 14, 1500, 1000, "2026-12-04"
    )
    assert net_intraday.dte_bucket == "MIDTERM_TWO_STAGE"
    assert net_intraday.status == "PROVISIONAL_CAP_WARNING"
    assert net_intraday.is_hard_cap is False
    assert net_intraday.is_auto_unlock_friday is False

    # DTE >= 5 不受週五收盤自動解鎖影響
    assert unlock_if_friday_close(net_intraday, is_friday_close=True) == net_intraday

    # 盤後資料缺失時 fail-safe 維持暫定警示（永不升級阻擋）
    net_missing = review_sto_cap_post_market(net_intraday, post_market_is_sto=None)
    assert net_missing.status == "PROVISIONAL_CAP_WARNING"
    assert net_missing.is_hard_cap is False

    # 盤後 16:15 ET 方向反轉為 BTO -> 直接解除
    net_cleared = review_sto_cap_post_market(net_intraday, post_market_is_sto=False)
    assert net_cleared.status == "CLEARED"
    assert net_cleared.post_market_is_sto is False
    assert net_cleared.is_hard_cap is False


def test_acceptance_scenario_2_arm_two_stage_oi_verification() -> None:
    """驗收情境 2（ARM）：12/24 $185C DTE=20 sto_volume=4000 兩階段 OI 增量驗證。"""
    arm_intraday = create_intraday_sto_cap(
        "ARM", "2026-12-24", 185.0, 20, 4000, 1200, "2026-12-04"
    )
    assert arm_intraday.status == "PROVISIONAL_CAP_WARNING"
    assert arm_intraday.is_hard_cap is False

    # 階段 2a：盤後仍維持 STO -> PENDING_NEXT_DAY_OI（尚未為硬封頂）
    arm_pending = review_sto_cap_post_market(arm_intraday, post_market_is_sto=True)
    assert arm_pending.status == "PENDING_NEXT_DAY_OI"
    assert arm_pending.post_market_is_sto is True
    assert arm_pending.is_hard_cap is False

    # 階段 2b 分支 A：oi_delta = +100 < max(500, 0.25 * 4000) = 1000 -> 解除
    arm_failed = verify_sto_cap_next_day_oi(
        arm_pending,
        next_day_oi=1300,
        confirmed_trade_date="2026-12-07",
    )
    assert arm_failed.status == "CLEARED"
    assert arm_failed.oi_delta == 100
    assert arm_failed.is_hard_cap is False
    assert arm_failed.confirmed_trade_date is None

    # 階段 2b 分支 B：oi_delta = +1200 >= 1000 -> 升級為 CONFIRMED_HARD_CAP
    arm_confirmed = verify_sto_cap_next_day_oi(
        arm_pending,
        next_day_oi=2400,
        confirmed_trade_date="2026-12-07",
    )
    assert arm_confirmed.status == "CONFIRMED_HARD_CAP"
    assert arm_confirmed.oi_delta == 1200
    assert arm_confirmed.is_hard_cap is True
    assert arm_confirmed.confirmed_trade_date == "2026-12-07"


def test_oi_delta_exact_boundary_and_min_floor() -> None:
    """驗證 oi_delta 剛好等於 0.25 * sto_volume (=1000) 與 min_oi_delta=500 下限。"""
    big_vol = review_sto_cap_post_market(
        create_intraday_sto_cap(
            "ARM", "2026-12-24", 185.0, 20, 4000, 1000, "2026-12-04"
        ),
        post_market_is_sto=True,
    )
    assert (
        verify_sto_cap_next_day_oi(big_vol, next_day_oi=2000).status
        == "CONFIRMED_HARD_CAP"
    )
    assert verify_sto_cap_next_day_oi(big_vol, next_day_oi=1999).status == "CLEARED"

    # sto_volume=1000 時 0.25 * 1000 = 250 < min_oi_delta(500)，門檻應採 500
    small_vol = review_sto_cap_post_market(
        create_intraday_sto_cap(
            "NVDA", "2026-12-24", 150.0, 15, 1000, 800, "2026-12-04"
        ),
        post_market_is_sto=True,
    )
    assert verify_sto_cap_next_day_oi(small_vol, next_day_oi=1299).status == "CLEARED"
    assert (
        verify_sto_cap_next_day_oi(small_vol, next_day_oi=1300).status
        == "CONFIRMED_HARD_CAP"
    )


def test_verify_next_day_oi_guards_and_edge_cases() -> None:
    """未經盤後 STO 確認或次日 OI 缺失時不得升級硬封頂。"""
    provisional = create_intraday_sto_cap(
        "NET", "2026-12-18", 400.0, 14, 1000, 500, "2026-12-04"
    )
    assert verify_sto_cap_next_day_oi(provisional, next_day_oi=2000).status == "CLEARED"

    pending = review_sto_cap_post_market(provisional, post_market_is_sto=True)
    assert verify_sto_cap_next_day_oi(pending, next_day_oi=None).status == "CLEARED"

    # 非中線短週期不受 next-day OI 函式改動
    pin = create_intraday_sto_cap("PLTR", "2026-12-04", 70.0, 1, 500, 300, "2026-12-03")
    assert verify_sto_cap_next_day_oi(pin, next_day_oi=2000) == pin

    with pytest.raises(ValueError):
        verify_sto_cap_next_day_oi(pending, next_day_oi=-1)


def test_effective_confirmed_sto_cap_selects_lowest_above_spot() -> None:
    """只採用現價上方最低履約價的 CONFIRMED_HARD_CAP，忽略未確認與短週期紀錄。"""
    provisional = create_intraday_sto_cap(
        "ARM", "2026-12-24", 175.0, 20, 4000, 1000, "2026-12-04"
    )
    pending = review_sto_cap_post_market(
        create_intraday_sto_cap(
            "ARM", "2026-12-24", 178.0, 20, 4000, 1000, "2026-12-04"
        ),
        post_market_is_sto=True,
    )
    itm_confirmed = verify_sto_cap_next_day_oi(
        review_sto_cap_post_market(
            create_intraday_sto_cap(
                "ARM", "2026-12-24", 160.0, 20, 4000, 1000, "2026-12-04"
            ),
            post_market_is_sto=True,
        ),
        next_day_oi=2500,
    )
    cap_190 = verify_sto_cap_next_day_oi(
        review_sto_cap_post_market(
            create_intraday_sto_cap(
                "ARM", "2026-12-24", 190.0, 20, 4000, 1000, "2026-12-04"
            ),
            post_market_is_sto=True,
        ),
        next_day_oi=2500,
    )
    cap_185 = verify_sto_cap_next_day_oi(
        review_sto_cap_post_market(
            create_intraday_sto_cap(
                "ARM", "2026-12-24", 185.0, 20, 4000, 1000, "2026-12-04"
            ),
            post_market_is_sto=True,
        ),
        next_day_oi=2500,
    )

    records: list[StoCapRecord] = [
        provisional,
        pending,
        itm_confirmed,
        cap_190,
        cap_185,
    ]
    selected = effective_confirmed_sto_cap(records, spot=170.0)
    assert selected is not None
    assert selected.strike == 185.0
    assert selected.is_hard_cap is True

    assert effective_confirmed_sto_cap([provisional, pending], spot=170.0) is None
    assert effective_confirmed_sto_cap(records, spot=float("nan")) is None
    assert effective_confirmed_sto_cap(records, spot=0.0) is None


def test_is_weekly_pin_noise_sto_predicate() -> None:
    """驗證 is_weekly_pin_noise_sto 對 DTE、分桶標籤與缺值／無效值的邊界行為。"""
    for dte in (0, 1, 2, 2.0):
        assert is_weekly_pin_noise_sto({"dte": dte}) is True

    assert is_weekly_pin_noise_sto({"sto_dte_bucket": "WEEKLY_PIN_NOISE"}) is True
    assert is_weekly_pin_noise_sto({"dte": 3}) is False
    assert is_weekly_pin_noise_sto({"dte": 7}) is False
    assert is_weekly_pin_noise_sto({"sto_dte_bucket": "INTRAWEEK_PRESSURE"}) is False
    assert is_weekly_pin_noise_sto({"sto_dte_bucket": "MIDTERM_TWO_STAGE"}) is False
    assert (
        is_weekly_pin_noise_sto({"sto_dte_bucket": "INTRAWEEK_PRESSURE", "dte": 3})
        is False
    )
    assert (
        is_weekly_pin_noise_sto({"sto_dte_bucket": "MIDTERM_TWO_STAGE", "dte": 5})
        is False
    )

    # 舊呼叫端未提供 dte 與 sto_dte_bucket 時保持 False
    assert is_weekly_pin_noise_sto({}) is False
    assert (
        is_weekly_pin_noise_sto({"strike": 131.0, "type": "CALL", "action": "STO"})
        is False
    )

    # 無效值 fail-safe 回傳 False
    for bad in (-1, -0.5, True, False, None, "1", float("nan"), float("inf")):
        assert is_weekly_pin_noise_sto({"dte": bad}) is False


@pytest.mark.parametrize(
    "written,expected",
    [
        (datetime(2026, 12, 4, 20, 40, tzinfo=timezone.utc), True),
        # UTC 已跨日、美東仍為本交易日
        (datetime(2026, 12, 5, 1, 0, tzinfo=timezone.utc), True),
        # 前一交易日 15:40 ET、UTC 為本日但美東仍為前一日、時間未知
        (datetime(2026, 12, 3, 20, 40, tzinfo=timezone.utc), None),
        (datetime(2026, 12, 4, 3, 0, tzinfo=timezone.utc), None),
        (None, None),
    ],
)
async def test_post_market_sto_ignores_prior_day_uoa(
    h: Harness, written: Optional[datetime], expected: Optional[bool]
) -> None:
    fri = date(2026, 12, 4)
    rec = create_intraday_sto_cap(
        "NVDA", "2026-12-18", 112.0, 14, 1000, 800, fri.isoformat()
    )
    rows: list[dict[str, Any]] = [
        {"expiry": "2026-12-18", "strike": 112.0, "type": "CALL", "action": "STO"}
    ]
    cog = h.new_cog()
    tick = await _tick_at(cog, at(fri, 16, 15))
    with (
        patch(f"{M}.get_kv_cache_with_updated_at", return_value=(rows, written)),
        patch(f"{M}._find_contract_row", new=AsyncMock(return_value=None)),
    ):
        result = await cog._resolve_post_market_sto_flag(tick, rec, {}, {})
    assert result is expected
