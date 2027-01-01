"""推播引擎資金守門純規則：體制 A Tier 1 槽位與資金上限、體制 B 雙軌合併上限。

純函式模組：不做 I/O、不讀資料庫、不呼叫 `now()`。缺值一律 fail-closed，系統只做建議。
本模組不得匯入第 0 段探針／RS 龍頭零股評估器（它們匯入本模組）。

單一個股上限（佔 NAV %）一律由呼叫端取自 `entry_sizing.resolve_sizing_limits` 傳入。
各函式的 `profile` 省略時為基準參數組；模組常數保留為基準值供既有匯入端使用。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Callable, Iterable, Literal, Mapping, Optional, Sequence, TypeGuard

from market_analysis.dynamic_rollover.regime_hedge_sizing import (
    CASH_EQUIVALENT_SYMBOLS,
    MINUS1X_ETF_SYMBOLS,
    MINUS3X_ETF_SYMBOLS,
)
from market_analysis.hy_oas_throttle import (
    THROTTLED_CH4_MAX_LOSS_PCT_NAV,
    THROTTLED_CH4_MAX_NOMINAL_PCT,
    TIER_CAUTION,
    TIER_REDUCE,
    TIER_SYSTEMIC,
    HyOasTier,
    effective_throttle_tier,
    tier_badge,
)
from market_analysis.regime_allocation import EntryFundingPlan
from market_analysis.regime_profile import (
    REGIME_PROFILE_CONSERVATIVE,
    RegimeRiskProfile,
)

MAX_REGIME_A_SLOTS: int = 2
YELLOW_REGIME_A_SLOTS: int = 1
CORE_BASE_INDEX_SYMBOLS: frozenset[str] = frozenset({"SPY", "QQQ"})
FULL_LOT_SHARES: int = 100
NORMAL_STAGE1_SHARES: int = 30
YELLOW_STAGE1_SHARES: int = 15
REGIME_B_MAX_TOTAL_PCT: float = 22.0
REGIME_B_MAX_STOP_LOSS_PCT_NAV: float = 1.4
REGIME_B_WITH_CH4_MAX_TOTAL_PCT: float = 25.0
REGIME_A_MAX_EQUITY_PCT: float = 60.0
CH4_MAX_NOMINAL_PCT: float = 6.0
CH4_MAX_LOSS_PCT_NAV: float = 0.30
CH4_DEEP_B_MAX_NOMINAL_PCT: float = 4.0
CH4_DEEP_B_MAX_LOSS_PCT_NAV: float = 0.20
HIGH_PRICE_LEADER_USD: float = 450.0
MID_PRICE_MIN: float = 150.0
MID_PRICE_MAX: float = 265.0
CAPITAL_EPS: float = 1e-9

MddLevel = Literal["NORMAL", "YELLOW_COOLDOWN", "RED_LOCKOUT"]

_QTY_EPS: float = 1e-9


@dataclass(frozen=True)
class Ch1Limits:
    stage1_shares: int
    max_slots: int


@dataclass(frozen=True)
class RegimeACheck:
    allowed: bool
    reasons: tuple[str, ...]
    stage1_shares: int
    buy_shares: int
    full_lot_pct: Optional[float]
    funding: Optional[EntryFundingPlan]  # 本次買進股數的籌資方案
    slots_used: Optional[int]
    slots_max: Optional[int]
    suggested_max_shares: Optional[int]
    mid_price: bool


@dataclass(frozen=True)
class RegimeBCapCheck:
    """體制 B 檢核結果；reason 為所有 reasons 以「；」串接，放行時為 None。"""

    allowed: bool
    total_pct: Optional[float]
    reason: Optional[str]
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class Ch4SizingResult:
    """通道 4 零股倉位計算結果；無法買滿 1 股或輸入無效時 abandoned=True、shares=0。"""

    shares: int
    abandoned: bool
    nominal_cap: Optional[float]
    nominal_amount: float
    nominal_pct_nav: float
    risk_pct_nav: float
    reasons: tuple[str, ...] = ()


def _finite(value: object) -> TypeGuard[float]:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _non_negative(value: object) -> bool:
    return _finite(value) and value >= 0


def _positive(value: object) -> bool:
    return _finite(value) and value > 0


def ch1_limits(
    level: Optional[str],
    *,
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
) -> Optional[Ch1Limits]:
    """依 MDD 狀態回傳 Tier 1 第 1 段股數與槽位上限；未知狀態回傳 None。"""
    if level == "NORMAL":
        return Ch1Limits(profile.ch1_stage_shares[0], profile.ch1_max_slots)
    if level == "YELLOW_COOLDOWN":
        return Ch1Limits(profile.ch1_yellow_stage1_shares, profile.ch1_yellow_slots)
    if level == "RED_LOCKOUT":
        return Ch1Limits(0, 0)
    return None


def is_mid_price(price: Optional[float]) -> bool:
    if price is None or not _finite(price):
        return False
    return MID_PRICE_MIN - CAPITAL_EPS <= price <= MID_PRICE_MAX + CAPITAL_EPS


def count_regime_a_slots(
    holdings: Mapping[str, Optional[float]], exclude: Iterable[str] = ()
) -> Optional[int]:
    """計算已占用的 Tier 1 槽位數（多空皆算）；任一股數缺值或無效則回傳 None。"""
    if any(not _finite(qty) for qty in holdings.values()):
        return None
    skipped = (
        CASH_EQUIVALENT_SYMBOLS
        | MINUS1X_ETF_SYMBOLS
        | MINUS3X_ETF_SYMBOLS
        | CORE_BASE_INDEX_SYMBOLS
        | {s.upper() for s in exclude}
    )
    return len(
        {
            symbol.upper()
            for symbol, qty in holdings.items()
            if qty is not None and abs(qty) > _QTY_EPS and symbol.upper() not in skipped
        }
    )


def evaluate_regime_a_capital(
    *,
    spot: Optional[float],
    nav: Optional[float],
    fund: Optional[Callable[[float], EntryFundingPlan]],
    slots_used: Optional[int],
    mdd_level: Optional[str],
    buy_shares: Optional[int] = None,
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
    single_name_cap_pct: Optional[float],
    max_suggested_shares: Optional[int] = None,
) -> RegimeACheck:
    """體制 A Tier 1 建倉資金檢核；蒐集所有阻擋原因。

    `fund` 以買進金額（美元）回傳籌資方案；None 或方案被拒一律阻擋。
    `single_name_cap_pct` 為單檔百股上限（佔 NAV %）；缺值或無效（非有限或 ≤ 0）即阻擋。
    `max_suggested_shares` 為「可改以 N 股建倉」建議的股數上限。
    """
    reasons: list[str] = []
    limits = ch1_limits(mdd_level, profile=profile)
    if limits is None:
        reasons.append("MDD 狀態未知（fail-closed）")
    elif limits.max_slots == 0:
        reasons.append("MDD 紅燈鎖定：禁止新倉")
    stage1 = 0 if limits is None else limits.stage1_shares

    requested = stage1 if buy_shares is None else buy_shares
    buy = requested if _positive(requested) and isinstance(requested, int) else 0

    spot_ok = _positive(spot)
    nav_ok = _positive(nav)
    if not (spot_ok and nav_ok):
        reasons.append("現價或總資產（NAV）無效（fail-closed）")
    if fund is None:
        reasons.append("籌資方案無法計算（fail-closed）")

    used = slots_used if _non_negative(slots_used) else None
    slots_max = None if limits is None else limits.max_slots
    if used is None:
        reasons.append("Tier 1 槽位數未知（fail-closed）")
    elif slots_max is not None and slots_max > 0 and used >= slots_max:
        # slots_max == 0（紅燈）已由「禁止新倉」說明，不再重複報槽位已滿
        reasons.append(f"Tier 1 槽位已滿 {used}/{slots_max}")

    cap_ok = _positive(single_name_cap_pct)
    if not cap_ok:
        reasons.append("單一個股上限參數無效（fail-closed）")

    full_lot_pct: Optional[float] = None
    if spot is not None and nav is not None and spot_ok and nav_ok:
        full_lot_pct = FULL_LOT_SHARES * spot / nav * 100.0
        if (
            single_name_cap_pct is not None
            and cap_ok
            and full_lot_pct > single_name_cap_pct + CAPITAL_EPS
        ):
            # 超限時顯示值無條件進位，避免看起來等於上限
            shown_pct = math.ceil(full_lot_pct * 100) / 100
            reasons.append(
                f"單檔百股 {shown_pct:.2f}% NAV 超過 {single_name_cap_pct:g}% 上限"
            )

    funding: Optional[EntryFundingPlan] = None
    suggested: Optional[int] = None
    if fund is not None and spot is not None and spot_ok and nav_ok and buy > 0:
        funding = fund(buy * spot)
        if not funding.ok:
            reasons.extend(funding.reasons or ("籌資方案被拒（fail-closed）",))
            suggested = 0
            upper = buy - 1
            if max_suggested_shares is not None:
                upper = min(upper, max_suggested_shares)
            for n in range(upper, 0, -1):
                if fund(n * spot).ok:
                    suggested = n
                    break
            if suggested >= 1:
                reasons.append(f"可改以 {suggested} 股建倉")
            else:
                reasons.append("無可建倉股數")

    if buy <= 0 and not reasons:
        reasons.append("可買股數為 0")

    return RegimeACheck(
        allowed=not reasons,
        reasons=tuple(reasons),
        stage1_shares=stage1,
        buy_shares=buy,
        full_lot_pct=full_lot_pct,
        funding=funding,
        slots_used=used,
        slots_max=slots_max,
        suggested_max_shares=suggested,
        mid_price=is_mid_price(spot),
    )


def check_regime_b_cap(
    stage0_pcts: Optional[Sequence[float]],
    rs_leader_pct: Optional[float],
    candidate_pct: Optional[float],
    *,
    existing_stop_loss_pcts: Optional[Sequence[Optional[float]]] = None,
    candidate_stop_loss_pct: Optional[float] = None,
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
) -> RegimeBCapCheck:
    """體制 B 雙軌合併檢核：曝險 ≤ 22%、停損虧損合計 ≤ 1.4% NAV。

    買後 BOXX 下限不在此檢核，由進場籌資（`services.core_rotation_service.fund_entry`／
    `regime_allocation.plan_entry_funding`）把關。

    上述數值取自 profile，兩組參數相同；擴張組含通道 4 的合計上限 35% 因此不會綁定
    （雙軌 22% + 通道 4 名目 10% < 35%）。

    所有百分比皆為佔 NAV %。existing_stop_loss_pcts 為現有體制 B 部位各自的停損虧損，
    筆數少於現有部位數視為停損未知。任一缺值即阻擋，各項原因分別列出。
    """
    reasons: list[str] = []
    total: Optional[float] = None
    if (
        stage0_pcts is None
        or rs_leader_pct is None
        or candidate_pct is None
        or not all(
            _non_negative(v) for v in (*stage0_pcts, rs_leader_pct, candidate_pct)
        )
    ):
        reasons.append("體制 B 雙軌曝險無法計算（持倉佔比缺值或無效，fail-closed）")
    else:
        stage0_sum = float(sum(stage0_pcts))
        total = stage0_sum + rs_leader_pct + candidate_pct
        if total > profile.regime_b_max_total_pct + CAPITAL_EPS:
            reasons.append(
                f"體制 B 雙軌曝險上限：新增後合計 {total:.2f}% 超過 "
                f"{profile.regime_b_max_total_pct:.0f}%"
                f"（第 0 段探針 {stage0_sum:.2f}%・RS 龍頭零股 {rs_leader_pct:.2f}%・"
                f"本筆 {candidate_pct:.2f}%）"
            )

    held = len(stage0_pcts or ())
    if rs_leader_pct is not None and _positive(rs_leader_pct):
        held += 1
    losses: list[float] = []
    unknown = (
        existing_stop_loss_pcts is None
        or len(existing_stop_loss_pcts) < held
        or candidate_stop_loss_pct is None
    )
    if existing_stop_loss_pcts is not None:
        for value in (*existing_stop_loss_pcts, candidate_stop_loss_pct):
            if value is not None and _non_negative(value):
                losses.append(value)
            else:
                unknown = True
    if unknown:
        reasons.append("體制 B 停損虧損合計無法計算（部位停損未知或無效，fail-closed）")
    else:
        loss_total = sum(losses)
        if loss_total > profile.regime_b_max_stop_loss_pct_nav + CAPITAL_EPS:
            reasons.append(
                f"體制 B 停損虧損合計 {loss_total:.2f}% NAV 超過 "
                f"{profile.regime_b_max_stop_loss_pct_nav:g}% 上限"
            )

    return RegimeBCapCheck(
        allowed=not reasons,
        total_pct=total,
        reason="；".join(reasons) if reasons else None,
        reasons=tuple(reasons),
    )


def regime_b_line(
    total_pct: float,
    ch2_count: int,
    ch2_max: int,
    ch3_count: int,
    ch3_max: int,
    *,
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
) -> str:
    return (
        f"體制 B 雙軌曝險 {total_pct:.1f}% / {profile.regime_b_max_total_pct:.0f}%"
        f"（第 0 段探針: {ch2_count}/{ch2_max}・RS 龍頭零股: {ch3_count}/{ch3_max}）"
    )


def is_high_price_leader(spot: Optional[float]) -> bool:
    """是否為高價龍頭股（股價 > $450）；無效輸入回傳 False。"""
    if not _positive(spot):
        return False
    assert spot is not None
    return spot > HIGH_PRICE_LEADER_USD + CAPITAL_EPS


def can_merge_ch4_into_ch1(
    *,
    spot: Optional[float],
    nav: Optional[float],
    regime: str,
    w: Optional[float],
    d3: Optional[float],
    avg_cost: Optional[float],
    single_name_cap_pct: Optional[float],
) -> tuple[bool, tuple[str, ...]]:
    """評估通道 4 部位是否允許轉正併入 Tier 1。

    百股超過單一個股上限（`single_name_cap_pct`，佔 NAV %）嚴禁轉正，上限缺值或無效亦禁止；
    僅於體制 A、W > 0、3D > 0 且現價高於均價時放行。
    """
    reasons: list[str] = []
    spot_ok = _positive(spot)
    nav_ok = _positive(nav)
    if not (spot_ok and nav_ok):
        reasons.append("現價或總資產（NAV）無效，禁止併入 Tier 1")
    else:
        assert spot is not None and nav is not None
        if (
            single_name_cap_pct is not None
            and _positive(single_name_cap_pct)
            and FULL_LOT_SHARES * spot / nav * 100.0 > single_name_cap_pct + CAPITAL_EPS
        ):
            reasons.append(
                f"單檔百股超過 {single_name_cap_pct:g}% NAV，禁止轉正併入 Tier 1"
            )

    if not _positive(single_name_cap_pct):
        reasons.append("單一個股上限參數無效，禁止併入 Tier 1")

    if regime != "A":
        reasons.append(f"目前體制為 {regime}（需為體制 A），禁止併入 Tier 1")

    if w is None or not _finite(w) or w <= 0:
        reasons.append("週線動能（W）未轉正或無效，禁止併入 Tier 1")
    if d3 is None or not _finite(d3) or d3 <= 0:
        reasons.append("3 日線動能（3D）未轉正或無效，禁止併入 Tier 1")

    if not _positive(avg_cost):
        reasons.append("持倉均價無效，禁止併入 Tier 1")
    elif spot_ok:
        assert spot is not None and avg_cost is not None
        if spot <= avg_cost + CAPITAL_EPS:
            reasons.append("現價未高於持倉均價，禁止併入 Tier 1")

    return (not reasons, tuple(reasons))


def available_equity_budget(
    regime: str,
    nav: Optional[float],
    current_non_boxx_equity: Optional[float],
    *,
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
    core_index_equity: Optional[float],
    hy_oas_tier: Optional[HyOasTier] = None,
    hy_oas_hysteresis_locked: bool = False,
) -> Optional[float]:
    """依大盤體制計算尚可用的衛星權益預算（美元）；輸入無效或核心部位未知回傳 None。

    核心指數基地（SPY／QQQ）不排擠 Tier 1／通道 4 衛星額度：體制 A、B 與 HY OAS 實質減碼時，
    衛星曝險一律為非 BOXX 權益扣除 `core_index_equity`（必填，None 表示未知）。
    BOXX 下限由進場籌資（`services.core_rotation_service.fund_entry`／
    `regime_allocation.plan_entry_funding`）把關。
    基準組：體制 A 上限 60% NAV、體制 B（含通道 4）上限 25% NAV（擴張組 80%／35%）；
    體制 C／UNKNOWN 為 0.0。
    HY OAS 實質減碼／遲滯鎖定時強制套用基準上限；
    系統性壓力時非 BOXX 上限收斂至 ≤ 25% NAV 並將新多單可用預算歸零。
    """
    if not (
        _positive(nav)
        and _non_negative(current_non_boxx_equity)
        and _non_negative(core_index_equity)
    ):
        return None
    assert (
        nav is not None
        and current_non_boxx_equity is not None
        and core_index_equity is not None
    )
    eff_tier = effective_throttle_tier(hy_oas_tier, hy_oas_hysteresis_locked)
    if eff_tier == TIER_SYSTEMIC:
        return 0.0
    if eff_tier == TIER_REDUCE:
        if regime == "A":
            cap_pct = min(
                profile.regime_a_max_equity_pct,
                REGIME_PROFILE_CONSERVATIVE.regime_a_max_equity_pct,
            )
        elif regime == "B":
            cap_pct = min(
                profile.regime_b_with_ch4_max_total_pct,
                REGIME_PROFILE_CONSERVATIVE.regime_b_with_ch4_max_total_pct,
            )
        else:
            return 0.0
    elif regime == "A":
        cap_pct = profile.regime_a_max_equity_pct
    elif regime == "B":
        cap_pct = profile.regime_b_with_ch4_max_total_pct
    else:
        return 0.0
    satellite_equity = max(0.0, current_non_boxx_equity - core_index_equity)
    return max(0.0, nav * (cap_pct / 100.0) - satellite_equity)


def compute_ch4_shares(
    nav: Optional[float],
    entry_price: Optional[float],
    stop_price: Optional[float],
    available_budget: Optional[float],
    *,
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE,
    reduced_sizing: bool = False,
    hy_oas_tier: Optional[HyOasTier] = None,
    hy_oas_hysteresis_locked: bool = False,
) -> Ch4SizingResult:
    """依雙重上限計算通道 4 零股股數：min(名目上限, 可用預算) 與單筆 NAV 風險上限。

    基準組為 6% NAV 名目／0.30% NAV 風險；擴張組為 10%／0.60%；
    若 reduced_sizing=True（體制 B 深負且 VTS ≤ 1.00），另取 min 上限為 4.0% NAV 名目／0.20% NAV 風險。
    HY OAS 警戒降速／實質減碼／遲滯鎖定時，名目與風險上限皆強制收斂至 ≤ 6.0%／0.30% NAV；
    系統性壓力時 fail-closed 放棄（shares=0, abandoned=True）。
    停損寬度上限為 8.5%；寬度較大時由風險項自動縮減股數（不改名目上限）。
    名目上限的綁定分界＝風險上限 ÷ 名目上限：基準組在停損寬度 < 5.0% 時綁定、
    ≥ 5.0% 時不綁定；擴張組的分界是 6.0%。
    無法買滿 1 股或任何輸入無效時，fail-closed 回傳 shares=0、abandoned=True。
    """
    reasons: list[str] = []
    nav_ok = _positive(nav)
    entry_ok = _positive(entry_price)
    stop_ok = _positive(stop_price)
    budget_ok = _non_negative(available_budget)

    if not nav_ok:
        reasons.append("總資產（NAV）無效（fail-closed）")
    if not entry_ok:
        reasons.append("進場價無效（fail-closed）")
    if not stop_ok:
        reasons.append("停損價無效（fail-closed）")
    if not budget_ok:
        reasons.append("可用權益預算無效（fail-closed）")

    if reasons:
        return Ch4SizingResult(
            shares=0,
            abandoned=True,
            nominal_cap=None,
            nominal_amount=0.0,
            nominal_pct_nav=0.0,
            risk_pct_nav=0.0,
            reasons=tuple(reasons),
        )

    assert (
        nav is not None
        and entry_price is not None
        and stop_price is not None
        and available_budget is not None
    )
    eff_tier = effective_throttle_tier(hy_oas_tier, hy_oas_hysteresis_locked)
    if eff_tier == TIER_SYSTEMIC:
        return Ch4SizingResult(
            shares=0,
            abandoned=True,
            nominal_cap=0.0,
            nominal_amount=0.0,
            nominal_pct_nav=0.0,
            risk_pct_nav=0.0,
            reasons=(
                f"HY OAS {tier_badge(eff_tier)}：全面停開通道 4 新倉（高度疑似體制 C 風險）",
            ),
        )

    eff_nominal_pct = profile.ch4_max_nominal_pct
    eff_loss_pct = profile.ch4_max_loss_pct_nav
    if eff_tier in (TIER_CAUTION, TIER_REDUCE):
        eff_nominal_pct = min(eff_nominal_pct, THROTTLED_CH4_MAX_NOMINAL_PCT)
        eff_loss_pct = min(eff_loss_pct, THROTTLED_CH4_MAX_LOSS_PCT_NAV)
    if reduced_sizing:
        eff_nominal_pct = min(eff_nominal_pct, CH4_DEEP_B_MAX_NOMINAL_PCT)
        eff_loss_pct = min(eff_loss_pct, CH4_DEEP_B_MAX_LOSS_PCT_NAV)
    risk_per_share = entry_price - stop_price
    if risk_per_share <= CAPITAL_EPS:
        return Ch4SizingResult(
            shares=0,
            abandoned=True,
            nominal_cap=min(nav * (eff_nominal_pct / 100.0), available_budget),
            nominal_amount=0.0,
            nominal_pct_nav=0.0,
            risk_pct_nav=0.0,
            reasons=("進場價須高於停損價，無法計算風險股數（fail-closed）",),
        )

    nominal_cap = min(nav * (eff_nominal_pct / 100.0), available_budget)
    risk_budget = nav * (eff_loss_pct / 100.0)
    max_by_nominal = nominal_cap / entry_price
    max_by_risk = risk_budget / risk_per_share
    shares = int(math.floor(min(max_by_nominal, max_by_risk)))

    if shares < 1:
        return Ch4SizingResult(
            shares=0,
            abandoned=True,
            nominal_cap=nominal_cap,
            nominal_amount=0.0,
            nominal_pct_nav=0.0,
            risk_pct_nav=0.0,
            reasons=("名目上限或風險預算不足以買進 1 股，放棄本筆通道 4 進場",),
        )

    nominal_amount = shares * entry_price
    nominal_pct_nav = nominal_amount / nav * 100.0
    risk_pct_nav = shares * risk_per_share / nav * 100.0
    return Ch4SizingResult(
        shares=shares,
        abandoned=False,
        nominal_cap=nominal_cap,
        nominal_amount=nominal_amount,
        nominal_pct_nav=nominal_pct_nav,
        risk_pct_nav=risk_pct_nav,
        reasons=(),
    )
