"""極端防禦逃生閥純函式狀態機與政策解析（葉模組，尚未接線）。

不做任何 I/O、不讀寫資料庫、不呼叫 `datetime.now()`，也不含任何時間窗；
是否位於首輪限價窗由呼叫端以 `bool` 傳入。

單位：所有比例一律用小數（`0.010` = 1%），回撤為負數。注意
`push_engine.router.compute_spx_buffer_pct` 回傳的是百分比，呼叫端須先除以 100。

缺值（`None`／非有限值／`bool`）一律不加計、不解除，也不單獨造成觸發或歸零。
唯一例外是 `account_flat is True`：空手帳戶沒有回撤可量，視為回撤已知。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import date
from typing import Any, Literal, Optional

from market_analysis.hy_oas_throttle import (
    TIER_CAUTION,
    TIER_NORMAL,
    TIER_SYSTEMIC,
    HyOasTier,
)
from market_analysis.mdd_guard import MDD_EPS
from market_analysis.regime_allocation import (
    BOXX_FLOOR_HY_SYSTEMIC,
    BOXX_FLOOR_REGIME_C,
    AllocationTarget,
    format_allocation_target,
)
from market_analysis.regime_profile import ProfileName

EscapeValveStatus = Literal["INACTIVE", "ACTIVE_COOLDOWN", "RECOVERY_STAGE_1"]

STATUS_INACTIVE: EscapeValveStatus = "INACTIVE"
STATUS_ACTIVE_COOLDOWN: EscapeValveStatus = "ACTIVE_COOLDOWN"
STATUS_RECOVERY_STAGE_1: EscapeValveStatus = "RECOVERY_STAGE_1"
ESCAPE_VALVE_STATUSES: tuple[EscapeValveStatus, ...] = (
    STATUS_INACTIVE,
    STATUS_ACTIVE_COOLDOWN,
    STATUS_RECOVERY_STAGE_1,
)

# 觸發門檻（30D 滾動回撤，小數負值）
NEAR_LIMIT_DD_CONSERVATIVE = -0.080
NEAR_LIMIT_DD_AGGRESSIVE = -0.125
RED_LIGHT_DD_CONSERVATIVE = -0.090
RED_LIGHT_DD_AGGRESSIVE = -0.140
# 逼近上限解除武裝期間，回撤比基準再惡化此幅度即重新進入冷卻（不清倉）
RETRIGGER_WORSENING_DD = 0.010

# 天數
COOLDOWN_DAYS_DEFAULT = 3
COOLDOWN_DAYS_HY_OAS_RED = 5
RED_SILENCE_DAYS = 3
STAGE1_REQUIRED_DAYS_DEFAULT = 2
STAGE1_REQUIRED_DAYS_CHOICES: tuple[int, ...] = (1, 2)

# 加計與解除條件
RECOVERY_MIN_SPX_BUFFER_EXCLUSIVE = 0.010
MAX_VTS_INCLUSIVE = 1.00

# BOXX 下限（可用權益上限 = 1 − BOXX 下限）
BOXX_FLOOR_SILENCE = 1.00
BOXX_FLOOR_COOLDOWN = BOXX_FLOOR_HY_SYSTEMIC
BOXX_FLOOR_STAGE1_CAUTION = BOXX_FLOOR_REGIME_C
BOXX_FLOOR_STAGE1 = BOXX_FLOOR_REGIME_C

REBOUND_INVALID = "INVALID_BOUNCE"

# 事件
EVENT_ENTER_COOLDOWN = "ENTER_COOLDOWN"
EVENT_HY_OAS_ESCALATION = "HY_OAS_RED_ESCALATION"
EVENT_P0_RED_CLEAR = "P0_RED_CLEAR"
EVENT_ENTER_STAGE_1 = "ENTER_STAGE_1"
EVENT_P0_REVERT = "P0_REVERT"
EVENT_UNLOCKED = "UNLOCKED"


@dataclass(frozen=True)
class EscapeValveState:
    """逃生閥持久化狀態。

    `near_limit_armed`／`red_light_armed`：轉入 BOXX 後 30 日回撤不會立刻回升，
    因此各門檻觸發後即解除武裝，回撤回到該門檻之上才重新武裝。

    `retrigger_ref_mdd`：逼近上限解除武裝期間的回撤基準（<= 0）；武裝中必為 None。
    解鎖時保留。
    """

    status: EscapeValveStatus
    triggered_by_hy_oas_red: bool
    required_cooldown_days: int
    cooldown_days: int
    stage1_hold_days: int
    mdd_red_silence_days_remaining: int
    last_eval_date: Optional[date]
    near_limit_armed: bool
    red_light_armed: bool
    retrigger_ref_mdd: Optional[float] = None


INITIAL_ESCAPE_VALVE_STATE = EscapeValveState(
    status=STATUS_INACTIVE,
    triggered_by_hy_oas_red=False,
    required_cooldown_days=COOLDOWN_DAYS_DEFAULT,
    cooldown_days=0,
    stage1_hold_days=0,
    mdd_red_silence_days_remaining=0,
    last_eval_date=None,
    near_limit_armed=True,
    red_light_armed=True,
)

# 狀態讀不到時的失敗安全值。兩個 MDD 旗標為解除武裝：讀取失敗本身不得衍生出
# 清倉（賣出）事件；回撤回到門檻之上即自動重新武裝。
FAIL_CLOSED_ESCAPE_VALVE_STATE = EscapeValveState(
    status=STATUS_ACTIVE_COOLDOWN,
    triggered_by_hy_oas_red=False,
    required_cooldown_days=COOLDOWN_DAYS_HY_OAS_RED,
    cooldown_days=0,
    stage1_hold_days=0,
    mdd_red_silence_days_remaining=0,
    last_eval_date=None,
    near_limit_armed=False,
    red_light_armed=False,
)


@dataclass(frozen=True)
class EscapeValveObservation:
    """單一交易日 RTH 收盤的評估輸入。

    `guard_mode` 必須取自持久化的 `ProfileSelectorState.guard_profile`
    （經 `guard_profile_of(state)`），不得使用 `get_guard_profile()`，也不是
    進場模式：否則積極模式於 -12.5% 觸發後，隔日改用保守門檻會立刻命中
    -9.0% 紅燈而全數清倉。讀不到或未知時傳 `None`：不評估 MDD 觸發與重新武裝。

    `account_flat`：帳戶確認空手。
    `mdd_guard_red_today`：僅在 MDD 守門紅燈「觸發的那個交易日」（含盤中觸發）
    為 True，鎖定期間的其後各日不得為 True；效果等同紅燈觸發。
    `mdd_guard_locked`：取自該日 EOD 轉移之後的守門狀態，整段鎖定期間皆為 True；
    期間紅燈旗標不重新武裝。
    三者皆僅 `True` 生效。
    """

    trade_date: date
    guard_mode: Optional[ProfileName]
    rolling_30d_mdd: Optional[float]
    hy_tier: Optional[HyOasTier]
    hy_oas_locked: Optional[bool]
    hy_oas_not_making_5d_high: Optional[bool]
    spx_buffer: Optional[float]
    vts: Optional[float]
    account_flat: Optional[bool] = None
    mdd_guard_red_today: Optional[bool] = None
    mdd_guard_locked: Optional[bool] = None


@dataclass(frozen=True)
class EscapeValvePolicy:
    """逃生閥對下游的限制。`INACTIVE` 表示本閥不施加任何限制。"""

    boxx_floor: float
    available_equity_cap: float
    allow_aggressive_entry: bool
    allow_pyramid_addon: bool
    allow_channel4: bool
    allow_stage0_probe: bool
    allow_new_long_call: bool
    allow_2x_etf: bool
    available_new_long_budget: Optional[float]  # None = 本閥不設限
    allow_core_refill_spy_qqq: bool
    rebound_signal: Optional[str]
    allow_short_term_rebound: bool
    header_prefix: str


def _finite(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    converted = float(value)
    return converted if math.isfinite(converted) else None


def _enter_cooldown(state: EscapeValveState, *, hy_red: bool) -> EscapeValveState:
    """進入（或重置）冷卻：計數歸零；🔴 為黏性升級，不得降回 3 日。"""
    from_red = hy_red or state.triggered_by_hy_oas_red
    return replace(
        state,
        status=STATUS_ACTIVE_COOLDOWN,
        triggered_by_hy_oas_red=from_red,
        required_cooldown_days=(
            COOLDOWN_DAYS_HY_OAS_RED if from_red else COOLDOWN_DAYS_DEFAULT
        ),
        cooldown_days=0,
        stage1_hold_days=0,
    )


def evaluate_escape_valve_eod(
    prev: EscapeValveState,
    obs: EscapeValveObservation,
    *,
    stage1_required_days: int = STAGE1_REQUIRED_DAYS_DEFAULT,
) -> tuple[EscapeValveState, tuple[str, ...]]:
    """每日 RTH 收盤評估，回傳（新狀態, 事件）；依 `last_eval_date` 冪等。"""
    if (
        isinstance(stage1_required_days, bool)
        or stage1_required_days not in STAGE1_REQUIRED_DAYS_CHOICES
    ):
        raise ValueError(f"stage1_required_days 僅接受 1–2: {stage1_required_days!r}")
    if prev.last_eval_date is not None and obs.trade_date <= prev.last_eval_date:
        return prev, ()

    mdd = _finite(obs.rolling_30d_mdd)
    buffer = _finite(obs.spx_buffer)
    vts = _finite(obs.vts)
    hy_red = obs.hy_tier == TIER_SYSTEMIC

    lines: Optional[tuple[float, float]] = None
    if obs.guard_mode == "AGGRESSIVE":
        lines = (NEAR_LIMIT_DD_AGGRESSIVE, RED_LIGHT_DD_AGGRESSIVE)
    elif obs.guard_mode == "CONSERVATIVE":
        lines = (NEAR_LIMIT_DD_CONSERVATIVE, RED_LIGHT_DD_CONSERVATIVE)

    near_armed, red_armed = prev.near_limit_armed, prev.red_light_armed
    near_fired = red_fired = False
    if mdd is not None and lines is not None:
        near_line, red_line = lines
        if mdd > near_line + MDD_EPS:
            near_armed = True
        elif near_armed:
            near_fired, near_armed = True, False
        if mdd > red_line + MDD_EPS:
            if obs.mdd_guard_locked is not True:
                red_armed = True
        elif red_armed:
            # 紅燈涵蓋逼近上限，兩者一併解除武裝
            red_fired, red_armed, near_armed = True, False, False
    # 守門盤中紅燈（收盤可能已回升或缺值）。旗標已解除但不在靜默中，代表守門
    # 的新紅燈，仍須清倉；靜默中則視為同一次紅燈，不重複
    if obs.mdd_guard_red_today is True and (
        red_armed or prev.mdd_red_silence_days_remaining == 0
    ):
        red_fired, red_armed, near_armed = True, False, False

    ref = prev.retrigger_ref_mdd
    current = None if mdd is None else min(mdd, 0.0)
    if near_armed:
        ref = None
    elif near_fired or red_fired:
        ref = ref if current is None else current
    elif current is not None and lines is not None:
        if prev.status == STATUS_ACTIVE_COOLDOWN:
            ref = current if ref is None else min(ref, current)
        elif ref is None:
            ref = current
        elif current <= ref - RETRIGGER_WORSENING_DD + MDD_EPS:
            near_fired, ref = True, current

    state = replace(
        prev,
        last_eval_date=obs.trade_date,
        near_limit_armed=near_armed,
        red_light_armed=red_armed,
        retrigger_ref_mdd=ref,
    )
    in_stage1 = prev.status == STATUS_RECOVERY_STAGE_1

    if red_fired:
        state = replace(
            _enter_cooldown(state, hy_red=hy_red),
            mdd_red_silence_days_remaining=RED_SILENCE_DAYS,
        )
        events = (EVENT_P0_RED_CLEAR,)
        return state, ((EVENT_P0_REVERT, *events) if in_stage1 else events)

    newly_red = hy_red and not prev.triggered_by_hy_oas_red

    if state.mdd_red_silence_days_remaining > 0:
        state = replace(
            state,
            mdd_red_silence_days_remaining=state.mdd_red_silence_days_remaining - 1,
            cooldown_days=0,
        )
        if hy_red:
            state = _enter_cooldown(state, hy_red=True)
        return state, ((EVENT_HY_OAS_ESCALATION,) if newly_red else ())

    if prev.status == STATUS_INACTIVE:
        if hy_red or near_fired:
            return _enter_cooldown(state, hy_red=hy_red), (EVENT_ENTER_COOLDOWN,)
        return state, ()

    flip_broken = buffer is not None and buffer < 0.0
    vts_inverted = vts is not None and vts > MAX_VTS_INCLUSIVE
    drawdown_known = (mdd is not None and lines is not None) or obs.account_flat is True

    if in_stage1:
        if hy_red or near_fired or flip_broken or vts_inverted:
            return _enter_cooldown(state, hy_red=hy_red), (EVENT_P0_REVERT,)
        # 任一輸入缺漏（含守門參數組，缺了就沒評估 MDD 觸發）：計數不變、不解除
        if buffer is None or vts is None or not drawdown_known or obs.hy_tier is None:
            return state, ()
        if buffer > 0.0:
            state = replace(state, stage1_hold_days=state.stage1_hold_days + 1)
        if (
            state.stage1_hold_days >= stage1_required_days
            and obs.hy_tier == TIER_NORMAL
            and obs.hy_oas_locked is False
            and buffer > RECOVERY_MIN_SPX_BUFFER_EXCLUSIVE
            and vts <= MAX_VTS_INCLUSIVE
        ):
            # 重置時保留武裝旗標，否則尚未回升的回撤會立刻重觸發
            return (
                replace(
                    INITIAL_ESCAPE_VALVE_STATE,
                    last_eval_date=obs.trade_date,
                    near_limit_armed=near_armed,
                    red_light_armed=red_armed,
                    retrigger_ref_mdd=ref,
                ),
                (EVENT_UNLOCKED,),
            )
        return state, ()

    # ACTIVE_COOLDOWN（逼近上限觸發不重置計數）
    if hy_red:
        return (
            _enter_cooldown(state, hy_red=True),
            (EVENT_HY_OAS_ESCALATION,) if newly_red else (),
        )
    if flip_broken or vts_inverted:
        return replace(state, cooldown_days=0), ()
    if (
        drawdown_known
        and buffer is not None
        and buffer > RECOVERY_MIN_SPX_BUFFER_EXCLUSIVE
        and vts is not None
        and obs.hy_tier in (TIER_NORMAL, TIER_CAUTION)
        and obs.hy_oas_not_making_5d_high is True
    ):
        state = replace(state, cooldown_days=state.cooldown_days + 1)
        if state.cooldown_days >= state.required_cooldown_days:
            return (
                replace(state, status=STATUS_RECOVERY_STAGE_1, stage1_hold_days=0),
                (EVENT_ENTER_STAGE_1,),
            )
    return state, ()


def resolve_escape_valve_policy(
    state: EscapeValveState,
    *,
    spx_buffer: Optional[float],
    hy_tier: Optional[HyOasTier],
    regime_requires_forced: bool,
    in_first_limit_window: bool,
    stage1_required_days: int = STAGE1_REQUIRED_DAYS_DEFAULT,
) -> EscapeValvePolicy:
    """由狀態與即時輸入解析下游限制與推播標頭。"""
    silence = state.mdd_red_silence_days_remaining
    if state.status == STATUS_INACTIVE and silence <= 0:
        return EscapeValvePolicy(
            boxx_floor=0.0,
            available_equity_cap=1.0,
            allow_aggressive_entry=True,
            allow_pyramid_addon=True,
            allow_channel4=True,
            allow_stage0_probe=True,
            allow_new_long_call=True,
            allow_2x_etf=True,
            available_new_long_budget=None,
            allow_core_refill_spy_qqq=False,
            rebound_signal=None,
            allow_short_term_rebound=True,
            header_prefix="",
        )

    buffer = _finite(spx_buffer)
    refill = False
    if silence > 0:
        floor = BOXX_FLOOR_SILENCE
        header = f"[極端防禦逃生閥｜MDD 紅燈清倉靜默 100% BOXX（剩餘 {silence} 日）]"
    elif state.status == STATUS_RECOVERY_STAGE_1:
        if hy_tier == TIER_SYSTEMIC:
            floor = BOXX_FLOOR_COOLDOWN
        elif hy_tier == TIER_NORMAL and not regime_requires_forced:
            floor = BOXX_FLOOR_STAGE1
        else:
            floor = BOXX_FLOOR_STAGE1_CAUTION
        # 層級未知、🟠／🔴 或跌破 Flip 時不得補回核心
        refill = (
            in_first_limit_window
            and hy_tier in (TIER_NORMAL, TIER_CAUTION)
            and buffer is not None
            and buffer >= 0.0
        )
        # HY 系統性紅燈時仍維持冷卻下限
        target_text = format_allocation_target(
            None,
            AllocationTarget(True, floor, 0.0, refill, True, False, ()),
        )
        header = (
            f"[逃生閥第 1 階恢復｜{target_text}・觀察 "
            f"{state.stage1_hold_days}/{stage1_required_days} 日・僅首輪窗補回 SPY/QQQ]"
        )
    else:
        floor = BOXX_FLOOR_COOLDOWN
        header = (
            "[極端防禦逃生閥｜BOXX ≥ 40%・可用權益 60%・冷卻 "
            f"{state.cooldown_days}/{state.required_cooldown_days} 日]"
        )

    invalid_bounce = buffer is None or buffer < 0.0
    return EscapeValvePolicy(
        boxx_floor=floor,
        available_equity_cap=round(1.0 - floor, 2),
        allow_aggressive_entry=False,
        allow_pyramid_addon=False,
        allow_channel4=False,
        allow_stage0_probe=False,
        allow_new_long_call=False,
        allow_2x_etf=False,
        available_new_long_budget=0.0,
        allow_core_refill_spy_qqq=refill,
        rebound_signal=REBOUND_INVALID if invalid_bounce else None,
        allow_short_term_rebound=not invalid_bounce,
        header_prefix=header,
    )
