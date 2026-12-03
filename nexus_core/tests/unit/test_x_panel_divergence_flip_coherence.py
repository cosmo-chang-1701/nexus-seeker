"""
/x 面板三項自相矛盾修正：
  F1 財報鎖定窗口下，情緒背離建議不得鼓勵賣方收租／賣 Put
  F2 結構性背離 overlay 依實際觸發分支描述
  F3 Gamma Flip 列不得「無法估算」與局部翻轉線並存
"""

import pytest
from typing import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from cogs.embed_builders.portfolio_embeds import create_tactical_symbol_embed
from market_analysis.index_microstructure import estimate_symbol_gamma_flip

DRAM_PROFILE = {
    "60.0": 3_000_000,
    "61.0": 2_000_000,
    "62.0": 1_500_000,
    "63.0": -800_000,
    "64.0": -600_000,
}


@pytest.fixture(autouse=True)
def _post_market_phase() -> Iterator[None]:
    """交易時段固定為盤後，測試結果不隨實際時鐘改變（UOA 展開／折疊依時段）。"""
    with patch(
        "cogs.embed_builders.portfolio_embeds._session_phase", return_value="盤後"
    ):
        yield


def _text(data: dict[str, Any]) -> str:
    with patch("database.calendar_cache.get_cached_earnings", return_value=None):
        embed = create_tactical_symbol_embed(data)
    return "\n".join(f"{f.name}\n{f.value}" for f in embed.fields)


def _base(
    skew_pct: float,
    pcr: float,
    dp: float = -0.2,
    iv_rank: float = 50.0,
    earnings: bool = False,
    catalyst: bool = False,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "symbol": "NVDA",
        "price": 130.0,
        "quote": {
            "c": 130.0,
            "dp": dp,
            "d": -0.3,
            "o": 130.5,
            "h": 131.0,
            "l": 129.5,
            "pc": 130.3,
        },
        "skew": 1.0,
        "skew_percentile": skew_pct,
        "polymarket_odds": "N/A",
        "pcr": {"volume_pcr": pcr},
        "iv_data": {
            "iv_rank": iv_rank,
            "current_iv": 0.50,
            "iv_percentile": 55.0,
            "iv_status": "Normal",
            "has_earnings_event": earnings,
        },
    }
    if catalyst:
        data["catalysts"] = [SimpleNamespace(date="2026-12-31", days_to_earnings=4.3)]
    return data


OLD_HIGH = "僅允許小倉位收租"
LOCK_HIGH = "高度背離：嚴禁追價買權與賣方收租，僅限現貨防守減碼"


def test_high_divergence_with_earnings_flag_locks_out_income() -> None:
    """/x 不再輸出建議行：財報前的高度背離只標記，且不得出現任何收租建議。"""
    text = _text(_base(0.0, 1.8, earnings=True))
    assert "⚠️ 結構背離" in text
    assert "收租" not in text


def _gex_data(profile: dict[str, int], price: float, net: float) -> dict[str, Any]:
    return {
        "symbol": "DRAM",
        "price": price,
        "gex_profile_data": {
            "put_wall": 60.0,
            "call_wall": 62.0,
            "net_gex": net,
            "gex_profile": profile,
        },
    }


def test_local_flip_merged_into_single_gamma_flip_row() -> None:
    text = _text(_gex_data(DRAM_PROFILE, 62.90, 5_100_000.0))
    assert "無法估算" not in text
    assert "局部 Gamma 翻轉線" not in text
    # 閘門用的 flip 不採用局部值
    assert estimate_symbol_gamma_flip(DRAM_PROFILE, 62.90) == 0.0
