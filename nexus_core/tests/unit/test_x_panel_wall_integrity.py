"""/x 牆體真偽與盈虧比（PR-A）：助跌／紙牆／實牆、ADV 注入、貼牆、STO 封頂與跌破。

GEX 區塊整段包在 try/except，錯誤只會讓欄位消失，故每例都斷言欄位存在。
"""

import pytest
from typing import Iterator
from unittest.mock import patch
from typing import Any

import pandas as pd

from cogs.embed_builders.portfolio_embeds import create_tactical_symbol_embed
from market_analysis.gex_wall_depth import compute_adv_dollar_20d, with_adv_dollar_20d


@pytest.fixture(autouse=True)
def _sell_put_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    """本檔驗證禁令放行時的賣 Put 文案；禁令由 test_sell_put_guard 覆蓋。"""
    monkeypatch.setattr(
        "cogs.embed_builders.portfolio_embeds.evaluate_sell_put_block",
        lambda **_k: [],
    )


GEX_FIELD = "🧲 GEX 結構與體制"


@pytest.fixture(autouse=True)
def _post_market_phase() -> Iterator[None]:
    """交易時段固定為盤後，測試結果不隨實際時鐘改變（UOA 展開／折疊依時段）。"""
    with patch(
        "cogs.embed_builders.portfolio_embeds._session_phase", return_value="盤後"
    ):
        yield


def _render(data: dict[str, Any]) -> str:
    embed = create_tactical_symbol_embed(data)
    assert any(GEX_FIELD in (f.name or "") for f in embed.fields), "GEX 欄位消失"
    return "\n".join(f"{f.name}\n{f.value}" for f in embed.fields)


def _case(pw_net: float, key: str = "150.0", **extra: Any) -> dict[str, Any]:
    d: dict[str, Any] = {
        "symbol": "SPCX",
        "price": 160.0,
        "atr_1d": 3.0,
        "atr_15m": 0.8,
        "gex_profile_data": {
            "spot": 160.0,
            "put_wall": 150.0,
            "call_wall": 175.0,
            "net_gex": 5_000_000.0,
            "gex_profile": {
                key: pw_net,
                "155.0": 90_000_000.0,
                "160.0": 1_000_000.0,
                "175.0": 3_000_000.0,
            },
        },
    }
    d.update(extra)
    return d


def test_negative_putwall_is_flagged_inline() -> None:
    text = _render(_case(-30_000_000.0))
    assert "PutWall 助跌 (-6.25%" in text


def test_paper_wall_is_flagged_and_gets_alt_stop() -> None:
    text = _render(_case(200_000.0))  # +$2K < 門檻 $5K
    assert "PutWall 紙牆 (-6.25%" in text


def test_solid_wall_has_no_flag() -> None:
    text = _render(_case(80_000_000.0))
    assert "紙牆" not in text and "助跌區" not in text
    assert "參考失效線 (淨 GEX 支撐" not in text


def test_integer_string_key_is_not_paper_wall() -> None:
    """鍵為 "150"（整數字串）時須正確讀值，不得被當成 +0K 紙牆。"""
    for key in ("150", "150.0"):
        text = _render(_case(80_000_000.0, key=key))
        assert "紙牆" not in text, key


def test_paper_wall_kelly_precondition_fails() -> None:
    from tests.unit.test_x_panel_gex_uoa_coherence import _mrvl_data

    d = _mrvl_data()
    d["gex_profile_data"]["gex_profile"]["270.0"] = 200_000  # 紙牆
    text = _render(d)
    assert "PutWall 紙牆" in text
    assert "牆淨GEX❌" in text


def test_too_tight_stop_has_no_verdict_or_ratio() -> None:
    """停損過窄不發判定，也不印盈虧比；只留帶號距離事實。"""
    d = _case(80_000_000.0, price=150.4, atr_1d=3.0, atr_15m=0.5)
    d["gex_profile_data"].update({"spot": 150.4, "put_wall": 150.0, "call_wall": 200.0})
    d["gex_profile_data"]["gex_profile"]["200.0"] = 3_000_000.0
    text = _render(d)
    for gone in ("短線盈虧比", "比值虛高", "過窄", "易遭掃損", "合格停損"):
        assert gone not in text
    assert "PutWall (-0.27%" in text


def test_callwall_hug_keeps_tag_without_ratio() -> None:
    d = _case(80_000_000.0, price=372.48, atr_15m=1.2, atr_1d=8.0)
    d["gex_profile_data"].update(
        {
            "spot": 372.48,
            "put_wall": 360.0,
            "call_wall": 372.5,
            "gex_profile": {
                "360.0": 80_000_000.0,
                "370.0": -1_000_000.0,
                "372.5": 3_000_000.0,
            },
        }
    )
    text = _render(d)
    assert "貼牆壓制" in text
    assert "盈虧比" not in text
    assert "上檔已封頂" not in text


def test_adv_injection_is_shallow_copy_and_guarded() -> None:
    df = pd.DataFrame({"Close": [10.0] * 25, "Volume": [1000.0] * 25})
    assert compute_adv_dollar_20d(df, 20.0) == 20_000.0
    assert compute_adv_dollar_20d(df.drop(columns=["Volume"]), 20.0) is None
    nan_df = pd.DataFrame({"Close": [10.0], "Volume": [float("nan")]})
    assert compute_adv_dollar_20d(nan_df, 10.0) is None
    assert compute_adv_dollar_20d(None, 10.0) is None
    zero = pd.DataFrame({"Close": [10.0], "Volume": [0.0]})
    assert compute_adv_dollar_20d(zero, 10.0) is None


def test_hug_text_uses_floor_band_when_atr_missing() -> None:
    d = _case(80_000_000.0, price=372.48, atr_1d=0.0, atr_15m=0.0)
    d["gex_profile_data"].update(
        {
            "spot": 372.48,
            "put_wall": 360.0,
            "call_wall": 372.5,
            "gex_profile": {
                "360.0": 80_000_000.0,
                "370.0": -1_000_000.0,
                "372.5": 3_000_000.0,
            },
        }
    )
    assert "貼牆壓制" in _render(d)


def test_putwall_missing_from_profile_is_unknown_not_paper_wall() -> None:
    d = _case(80_000_000.0)
    d["gex_profile_data"]["put_wall"] = 151.0  # 不在 profile
    text = _render(d)
    assert "紙牆" not in text and "助跌區" not in text


def test_mixed_keys_dedup_and_priority() -> None:
    """ "150" 與 "150.0" 並存：熱力圖只有一列，且 "150.0" 優先。"""
    d = _case(80_000_000.0)
    prof = d["gex_profile_data"]["gex_profile"]
    prof["150"] = -90_000_000.0  # 次優先鍵，不得覆蓋 "150.0"
    text = _render(d)
    assert text.count("150.00 |") == 1
    assert "紙牆" not in text and "助跌區" not in text


def test_exception_path_resets_outer_state(monkeypatch: Any) -> None:
    import cogs.embed_builders.portfolio_embeds as pe
    from tests.unit.test_x_panel_gex_uoa_coherence import _mrvl_data

    def _boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(pe, "render_gex_rows", _boom)
    embed = create_tactical_symbol_embed(_mrvl_data())
    text = "\n".join(f"{f.name}\n{f.value}" for f in embed.fields)
    assert not any(GEX_FIELD in (f.name or "") for f in embed.fields)
    assert "牆淨GEX—" in text


def test_sto_exp_dte_behaviour() -> None:
    from datetime import date

    from cogs.embed_builders.portfolio_embeds import _sto_exp_dte

    today = date(2026, 10, 9)
    assert _sto_exp_dte("2026-10-16", today) == " 10-16(DTE7)"
    assert _sto_exp_dte("2026-10-08", today) == " 10-08(DTE-1)"  # 已過期照實顯示
    assert _sto_exp_dte("2026-xx-yy", today) == " xx-yy"  # 無法解析：不附 DTE
    assert _sto_exp_dte("", today) == ""


def test_with_adv_shallow_copy_and_no_overwrite() -> None:
    df = pd.DataFrame({"Close": [10.0] * 25, "Volume": [1000.0] * 25})
    orig = {"gex_profile": {"1.0": 1.0}}
    out = with_adv_dollar_20d(orig, df, 20.0)
    assert out is not orig
    assert "adv_dollar_20d" not in orig
    assert out["adv_dollar_20d"] == 20_000.0
    has = {"adv_dollar_20d": 5.0}
    assert with_adv_dollar_20d(has, df, 20.0) is has and has["adv_dollar_20d"] == 5.0
    assert with_adv_dollar_20d(orig, None, 20.0) is orig
    assert with_adv_dollar_20d(None, df, 20.0) is None
