"""戴維斯雙擊（DDP）v2.0 規則與回報契約（純函式，無 I/O）。

比率一律以小數表示（0.15 代表 15%）。缺值一律回傳 None，不以其他值替代。
"""

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Literal, NamedTuple, Optional

import numpy as np
import pandas as pd

# --- 等級 ---
Tier = Literal["ACTIONABLE", "WATCHLIST"]
WATCHLIST: Literal["WATCHLIST"] = "WATCHLIST"
ACTIONABLE_LOCKED: Literal["ACTIONABLE_LOCKED"] = "ACTIONABLE_LOCKED"
ACTIONABLE: Literal["ACTIONABLE"] = "ACTIONABLE"

# --- 警語與註記 ---
WARNING_BASIS_MISMATCH = "⚠️ 口徑差異警語（疑似 GAAP/Non-GAAP 落差）"
WARNING_HIGH_PE_SOFTWARE = (
    "⚠️ 高 P/E 軟體股（非典型 DDP，改走 Rule of 40 / Reverse DCF 檢核）"
)
WARNING_HIGH_VALUATION = "⚠️ 高絕對估值（偏純動能，非典型雙擊）"
WARNING_CYCLE_PEAK = "⚠️ 週期見頂風險（低 P/E + 超高 YoY 常為景氣高峰）"
NOTE_NO_SPY = "無 SPY 資料，未比較相對強弱"

# --- 產業表（Yahoo 分類，非 GICS） ---
SOFTWARE_INDUSTRY_PREFIX = "Software"
CYCLICAL_SECTORS = frozenset({"Energy", "Basic Materials"})
# 不可列入整個 Semiconductors，否則 NVDA、AVGO 也會被判為強週期
CYCLICAL_INDUSTRIES = frozenset(
    {"Semiconductor Equipment & Materials", "Computer Hardware", "Marine Shipping"}
)
CYCLICAL_TICKERS = frozenset(
    {
        "MU",
        "WDC",
        "STX",
        "SNDK",
        "DELL",
        "HPE",
        "HPQ",
        "SMCI",
        "AMAT",
        "LRCX",
        "KLAC",
        "ASML",
    }
)

# --- 門檻 ---
PE_RANK_GATE = 25.0
BASIS_MISMATCH_RATIO = 2.2
PEG_FAIR = 1.5
PEG_LOOSE = 2.0
RULE_OF_40_MIN = 0.40
HIGH_FWD_PE = 45.0
CYCLE_PEAK_FWD_PE = 10.0
CYCLE_PEAK_EPS_YOY = 1.5
RVOL_QUIET = 0.70
RVOL_STABLE = 1.20
RVOL_SURGE = 2.00
OCF_TO_NET_INCOME_MIN = 0.8
ACTIONABLE_MIN_SCORE = 75.0

# --- 評分權重 ---
VALUATION_RANK_MAX = 15.0
VALUATION_RANK_FLOOR = 10.0
PEG_POINTS = 10.0
PEG_FULL = 1.0
PEG_ZERO = 1.8
GROWTH_FLOOR = 0.15
GROWTH_CAP = 0.50
GROWTH_POINTS = 15.0
GROWTH_POINTS_NO_REVISION = 25.0
REVISION_POINTS = 10.0
QUALITY_ITEM_POINTS = 5.0
TREND_ITEM_POINTS = 5.0
STRUCTURE_POINTS = 15.0
PENALTY_HIGH_FWD_PE = 20.0
PENALTY_CYCLE_PEAK = 25.0
PENALTY_QUIET_VOLUME = 10.0
PENALTY_BELOW_MA = 15.0

_VOLUME_WINDOW = 20
_RETURN_WINDOW = 20
_SLOPE_LAG = 5


class PegResult(NamedTuple):
    value: float
    label: str


@dataclass(frozen=True)
class DdpTechnicals:
    """日線技術面；ok=False 時其餘欄位全為 None。"""

    ok: bool
    close: Optional[float] = None
    ma20: Optional[float] = None
    ma50: Optional[float] = None
    ma200: Optional[float] = None
    ma20_rising: Optional[bool] = None
    rvol: Optional[float] = None
    ret_20d: Optional[float] = None
    spy_ret_20d: Optional[float] = None
    price_volume_up_5d: Optional[bool] = None


@dataclass(frozen=True)
class DdpScoreResult:
    """評分結果。

    components 為正規化前的原始分（估值／前瞻／品質／趨勢／結構）；
    雙 Beat 資料缺值時不含「結構」鍵。penalties 的值為負數。
    """

    score: float
    components: dict[str, float]
    penalties: dict[str, float]
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class DdpEntryLock:
    """進場狀態鎖。"""

    account_blocked: bool = False
    regime_c: bool = False
    unknown: bool = False
    reasons: tuple[str, ...] = ()

    @property
    def locked(self) -> bool:
        return self.account_blocked or self.regime_c or self.unknown


def _finite(value: Optional[float]) -> Optional[float]:
    if value is None:
        return None
    number = float(value)
    return number if math.isfinite(number) else None


# --- P/E 分位 ---
def pe_percentile_rank(
    current: Optional[float], history: Sequence[float]
) -> Optional[float]:
    """目前值在歷史中的分位（0–100），為 np.percentile 線性法的反函數。

    保證：rank <= 25 若且唯若 current <= np.percentile(history, 25)。
    """
    value = _finite(current)
    ordered = sorted(float(v) for v in history if math.isfinite(v))
    if value is None or not ordered:
        return None

    last = len(ordered) - 1
    left = int(np.searchsorted(ordered, value, side="left"))
    if left > last:
        rank = 100.0
    elif ordered[left] == value:
        rank = left / last * 100.0 if last else 0.0
    elif left == 0:
        rank = 0.0
    else:
        low, high = ordered[left - 1], ordered[left]
        rank = (left - 1 + (value - low) / (high - low)) / last * 100.0

    # 消除浮點誤差，讓分位與 25 分位門檻的判定永遠一致
    if value <= float(np.percentile(ordered, PE_RANK_GATE)):
        return min(rank, PE_RANK_GATE)
    return max(rank, math.nextafter(PE_RANK_GATE, math.inf))


def pe_bar_position(rank: float, width: int = 12) -> int:
    """分位在長條上的格位（0 起算）；通過門檻者一定落在左側前 1/4。"""
    position = min(int(rank / 100.0 * width), width - 1)
    if rank <= PE_RANK_GATE:
        position = min(position, width // 4 - 1)
    return max(position, 0)


def rvol_label(rvol: Optional[float]) -> str:
    value = _finite(rvol)
    if value is None:
        return "資料不足"
    if value < RVOL_QUIET:
        return "量縮觀望"
    if value < RVOL_STABLE:
        return "量能平穩"
    if value < RVOL_SURGE:
        return "溫和放量"
    return "資金異常湧入"


# --- 估值 ---
def forward_eps_growth(
    forward_eps: Optional[float], ttm_eps: Optional[float]
) -> Optional[float]:
    """前瞻 EPS 成長率；兩者皆大於 0 才計算。"""
    forward, ttm = _finite(forward_eps), _finite(ttm_eps)
    if forward is None or ttm is None or forward <= 0 or ttm <= 0:
        return None
    return forward / ttm - 1.0


def is_basis_mismatch(ttm_pe: Optional[float], fwd_pe: Optional[float]) -> bool:
    """TTM P/E 超過 Forward P/E 的 2.2 倍時視為口徑落差；缺值回 False。"""
    ttm, fwd = _finite(ttm_pe), _finite(fwd_pe)
    if ttm is None or fwd is None or ttm <= 0 or fwd <= 0:
        return False
    return ttm / fwd > BASIS_MISMATCH_RATIO


def compute_peg(
    fwd_pe: Optional[float], growth: Optional[float]
) -> Optional[PegResult]:
    """PEG＝Forward P/E ÷ 成長率百分數；成長率大於 0 才計算。"""
    pe, rate = _finite(fwd_pe), _finite(growth)
    if pe is None or rate is None or pe <= 0 or rate <= 0:
        return None
    peg = pe / (rate * 100.0)
    if peg <= PEG_FAIR:
        label = "合理"
    elif peg <= PEG_LOOSE:
        label = "寬鬆上限"
    else:
        label = "偏貴"
    return PegResult(peg, label)


def rule_of_40(
    rev_yoy: Optional[float], fcf_margin: Optional[float]
) -> Optional[float]:
    """營收年增率＋FCF 利潤率（小數，0.40 即 40%）。"""
    growth, margin = _finite(rev_yoy), _finite(fcf_margin)
    if growth is None or margin is None:
        return None
    return growth + margin


# --- 產業 ---
def is_software(sector: Optional[str], industry: Optional[str]) -> bool:
    return bool(industry) and str(industry).startswith(SOFTWARE_INDUSTRY_PREFIX)


def is_strong_cyclical(
    symbol: str, sector: Optional[str], industry: Optional[str]
) -> bool:
    return (
        sector in CYCLICAL_SECTORS
        or industry in CYCLICAL_INDUSTRIES
        or symbol.upper() in CYCLICAL_TICKERS
    )


# --- 技術面 ---
def _bars_until(df: pd.DataFrame, last_completed: date) -> Optional[pd.DataFrame]:
    """截至 last_completed 的有效 K；最後一根不是該日時回傳 None。"""
    if df.empty or "Close" not in df.columns or "Volume" not in df.columns:
        return None
    days = [pd.Timestamp(ts).date() for ts in df.index]
    bars = df.loc[[day <= last_completed for day in days]]
    bars = bars.sort_index(kind="mergesort")
    bars = bars[np.isfinite(bars["Close"].astype(float))]
    # 同一日期有多根時只留最後一根
    kept = pd.Index([pd.Timestamp(ts).date() for ts in bars.index])
    bars = bars[~kept.duplicated(keep="last")]
    if bars.empty or pd.Timestamp(bars.index[-1]).date() != last_completed:
        return None
    return bars


def _period_return(close: pd.Series, periods: int) -> Optional[float]:
    if len(close) <= periods:
        return None
    base = float(close.iloc[-1 - periods])
    if base <= 0:
        return None
    return float(close.iloc[-1]) / base - 1.0


def _moving_average(close: pd.Series, window: int) -> Optional[float]:
    if len(close) < window:
        return None
    return float(close.iloc[-window:].mean())


def evaluate_technicals(
    df: pd.DataFrame, spy_df: pd.DataFrame, last_completed: date
) -> DdpTechnicals:
    """僅以已完成日 K 計算技術面，盤中未完成 K 一律排除。"""
    bars = _bars_until(df, last_completed)
    if bars is None:
        return DdpTechnicals(ok=False)

    close = bars["Close"].astype(float)
    volume = bars["Volume"].astype(float)

    ma20 = _moving_average(close, 20)
    ma20_prev = _moving_average(close.iloc[:-_SLOPE_LAG], 20)
    ma20_rising = None if ma20 is None or ma20_prev is None else ma20 > ma20_prev

    rvol: Optional[float] = None
    if len(volume) > _VOLUME_WINDOW:
        # 分母為當日「之前」的 20 根，不含當日
        window = volume.iloc[-1 - _VOLUME_WINDOW : -1]
        average = float(window.mean(skipna=False))
        if math.isfinite(average) and average > 0:
            rvol = _finite(float(volume.iloc[-1]) / average)

    price_volume_up: Optional[bool] = None
    ret_5d = _period_return(close, 5)
    if ret_5d is not None and len(volume) >= _VOLUME_WINDOW:
        avg_5 = float(volume.iloc[-5:].mean(skipna=False))
        avg_20 = float(volume.iloc[-_VOLUME_WINDOW:].mean(skipna=False))
        if math.isfinite(avg_5) and math.isfinite(avg_20):
            price_volume_up = ret_5d > 0 and avg_5 > avg_20

    spy_bars = _bars_until(spy_df, last_completed)
    spy_ret = (
        None
        if spy_bars is None
        else _period_return(spy_bars["Close"].astype(float), _RETURN_WINDOW)
    )

    return DdpTechnicals(
        ok=True,
        close=float(close.iloc[-1]),
        ma20=ma20,
        ma50=_moving_average(close, 50),
        ma200=_moving_average(close, 200),
        ma20_rising=ma20_rising,
        rvol=rvol,
        ret_20d=_period_return(close, _RETURN_WINDOW),
        spy_ret_20d=spy_ret,
        price_volume_up_5d=price_volume_up,
    )


# --- 週期見頂 ---
def is_cycle_peak(
    strong_cyclical: bool, fwd_pe: Optional[float], eps_yoy: Optional[float]
) -> bool:
    """強週期股且 0 < Forward P/E < 10 且 EPS YoY > 150%；缺值回 False。"""
    fwd, yoy = _finite(fwd_pe), _finite(eps_yoy)
    return (
        strong_cyclical
        and fwd is not None
        and 0 < fwd < CYCLE_PEAK_FWD_PE
        and yoy is not None
        and yoy > CYCLE_PEAK_EPS_YOY
    )


# --- 評分 ---
def _above(value: Optional[float], reference: Optional[float]) -> bool:
    return value is not None and reference is not None and value > reference


def _below(value: Optional[float], reference: Optional[float]) -> bool:
    return value is not None and reference is not None and value < reference


def _rank_points(pe_rank: Optional[float]) -> float:
    pe_rank = _finite(pe_rank)
    if pe_rank is None or pe_rank > PE_RANK_GATE:
        return 0.0
    span = VALUATION_RANK_MAX - VALUATION_RANK_FLOOR
    return VALUATION_RANK_MAX - span * max(pe_rank, 0.0) / PE_RANK_GATE


def _peg_points(peg: Optional[float]) -> float:
    if peg is None or peg <= 0:
        return 0.0
    ratio = (PEG_ZERO - peg) / (PEG_ZERO - PEG_FULL)
    return PEG_POINTS * min(max(ratio, 0.0), 1.0)


def _growth_points(growth: Optional[float], maximum: float) -> float:
    if growth is None:
        return 0.0
    ratio = (growth - GROWTH_FLOOR) / (GROWTH_CAP - GROWTH_FLOOR)
    return maximum * min(max(ratio, 0.0), 1.0)


def score_ddp(
    *,
    technicals: DdpTechnicals,
    pe_rank: Optional[float],
    fwd_pe: Optional[float],
    peg: Optional[float],
    forward_growth: Optional[float],
    revision_score_30d: Optional[float],
    basis_mismatch: bool,
    revenue_accelerating: Optional[bool],
    gross_margin_expanding: Optional[bool],
    operating_margin_expanding: Optional[bool],
    fcf: Optional[float],
    ocf: Optional[float],
    net_income: Optional[float],
    double_beat: Optional[bool],
    software: bool,
    strong_cyclical: bool,
    eps_yoy: Optional[float],
    rule_of_40_value: Optional[float],
) -> DdpScoreResult:
    """DDP v2.0 評分（0–100，四捨五入至 0.1）。

    revenue_accelerating 與兩個 margin 參數皆為 YoY 判定；net_income 非正時
    OCF/NI 無意義，現金流品質不給分。
    """
    fwd = _finite(fwd_pe)
    growth = _finite(forward_growth)
    revision = _finite(revision_score_30d)
    high_pe = fwd is not None and fwd > HIGH_FWD_PE
    cycle_peak = is_cycle_peak(strong_cyclical, fwd, eps_yoy)

    valuation = 0.0
    if not high_pe:
        valuation = _rank_points(pe_rank)
        if not basis_mismatch:
            valuation += _peg_points(_finite(peg))

    growth_max = GROWTH_POINTS if revision is not None else GROWTH_POINTS_NO_REVISION
    forward = 0.0 if basis_mismatch else _growth_points(growth, growth_max)
    if revision is not None:
        forward += min(max(revision, 0.0) / 10.0, REVISION_POINTS)

    cash_value, ocf_value, income = _finite(fcf), _finite(ocf), _finite(net_income)
    cash_quality = (
        cash_value is not None
        and cash_value > 0
        and ocf_value is not None
        and income is not None
        and income > 0
        and ocf_value / income >= OCF_TO_NET_INCOME_MIN
    )
    quality = QUALITY_ITEM_POINTS * sum(
        (
            bool(revenue_accelerating),
            bool(gross_margin_expanding) or bool(operating_margin_expanding),
            cash_quality,
        )
    )

    rvol = technicals.rvol
    trend = TREND_ITEM_POINTS * sum(
        (
            _above(technicals.close, technicals.ma20),
            _above(technicals.close, technicals.ma50),
            rvol is not None and rvol >= RVOL_STABLE,
            _above(technicals.ret_20d, technicals.spy_ret_20d),
        )
    )

    components = {
        "估值": valuation,
        "前瞻": forward,
        "品質": quality,
        "趨勢": trend,
    }
    total = valuation + forward + quality + trend
    if double_beat is None:
        total *= 100.0 / (100.0 - STRUCTURE_POINTS)
    else:
        components["結構"] = STRUCTURE_POINTS if double_beat else 0.0
        total += components["結構"]

    penalties: dict[str, float] = {}
    if high_pe:
        penalties["Forward P/E 高於 45"] = -PENALTY_HIGH_FWD_PE
    if cycle_peak:
        penalties["週期見頂風險"] = -PENALTY_CYCLE_PEAK
    if rvol is not None and rvol < RVOL_QUIET:
        penalties["量能萎縮"] = -PENALTY_QUIET_VOLUME
    if _below(technicals.close, technicals.ma50) or _below(
        technicals.close, technicals.ma200
    ):
        penalties["跌破 50MA 或 200MA"] = -PENALTY_BELOW_MA

    warnings: list[str] = []
    if basis_mismatch:
        warnings.append(WARNING_BASIS_MISMATCH)
    if high_pe:
        # 兩則高估值警語擇一
        ro40 = _finite(rule_of_40_value)
        if software and ro40 is not None and ro40 >= RULE_OF_40_MIN:
            warnings.append(WARNING_HIGH_PE_SOFTWARE)
        else:
            warnings.append(WARNING_HIGH_VALUATION)
    if cycle_peak:
        warnings.append(WARNING_CYCLE_PEAK)

    score = min(max(total + sum(penalties.values()), 0.0), 100.0)
    return DdpScoreResult(
        score=round(score, 1),
        components=components,
        penalties=penalties,
        warnings=tuple(warnings),
    )


# --- 分級 ---
def classify_tier(technicals: DdpTechnicals, score: float, *, cycle_peak: bool) -> Tier:
    """ACTIONABLE 須趨勢、量能、相對強弱與分數全部成立。

    週期見頂（is_cycle_peak）一律 WATCHLIST，不論分數。
    無 SPY 資料時略過相對強弱（以 tier_notes 註記）。
    """
    if cycle_peak or not technicals.ok:
        return WATCHLIST
    trend_ok = (
        _above(technicals.close, technicals.ma20) and bool(technicals.ma20_rising)
    ) or _above(technicals.close, technicals.ma50)
    volume_ok = (
        technicals.rvol is not None and technicals.rvol >= RVOL_STABLE
    ) or bool(technicals.price_volume_up_5d)
    strength_ok = technicals.spy_ret_20d is None or _above(
        technicals.ret_20d, technicals.spy_ret_20d
    )
    if trend_ok and volume_ok and strength_ok and score >= ACTIONABLE_MIN_SCORE:
        return ACTIONABLE
    return WATCHLIST


def tier_notes(technicals: DdpTechnicals) -> tuple[str, ...]:
    """分級判定中被略過條件的註記。"""
    if technicals.ok and technicals.spy_ret_20d is None:
        return (NOTE_NO_SPY,)
    return ()
