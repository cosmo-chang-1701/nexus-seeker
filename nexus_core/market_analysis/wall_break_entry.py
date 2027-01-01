"""「T+1 確認突破」實推卡的純函式核心：風控閘門、第一段資金調度與雙狀態卡片資料。

不做 I/O、不讀系統時間；所有時間與帳戶資料由呼叫端傳入。
缺值與非有限值一律 fail-closed。
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Callable, Literal, Optional

from market_analysis.mdd_guard import MDD_LEVEL_LABELS, STATE_YELLOW
from market_analysis.push_engine.capital_guard import (
    ch1_limits,
    evaluate_regime_a_capital,
    is_mid_price,
)
from market_analysis.push_engine.card_payload import (
    buffer_note,
    correlation_label,
    correlation_parts,
    entry_reserve_parts,
    funding_sources_text,
)
from market_analysis.push_engine.channel1_right_side import (
    CH1_MIN_RR,
    CH1_RISK_ATR15_MULT,
    CH1_RISK_MAX_PCT,
    CH1_RISK_MIN_PCT,
    CH1_WALL_MIN_ROOM_PCT,
)
from market_analysis.push_engine.clock import (
    CONFIRMATION_WINDOW_ET,
    FIRST_ROUND_EXECUTION_WINDOW_ET,
    MOMENTUM_GAP_WINDOW_ET,
    OPEN_SPREAD_WINDOW_ET,
    format_utc8,
    is_half_day,
    is_us_dst,
    is_within,
    to_et,
    utc8_window_label,
)
from market_analysis.push_engine.common import DataQuality, evaluate_common_vetoes
from market_analysis.push_engine.correlation_caps import CorrelationRoom
from market_analysis.push_engine.entry_sizing import (
    EntrySizingInputs,
    SizedEntry,
    SizingLimits,
    compute_daily_stop,
    resolve_sizing_limits,
    size_entry,
)
from market_analysis.push_engine.position_tiers import GateDecision
from market_analysis.push_engine.router import RegimeDecision
from market_analysis.push_engine.silence_gate import (
    DAILY_CIRCUIT_BREAKER_MAX_TRADES,
    MacroEvent,
    SessionContext,
    active_macro_blackout,
    ch4_reservation_reason,
    non_ch4_cap,
)
from market_analysis.regime_allocation import EntryFundingPlan
from market_analysis.regime_hysteresis import REENTRY_BUFFER_PCT
from market_analysis.regime_profile import (
    REGIME_PROFILE_CONSERVATIVE,
    RegimeRiskProfile,
    yellow_level_label,
)
from market_analysis.wall_break import GEX_HYSTERESIS_RATIO, T1StructureMetrics

T1_FULL_SHARES: int = 100
T1_STAGE1_SHARES: int = 30
T1_DAILY_P1_CAP: int = DAILY_CIRCUIT_BREAKER_MAX_TRADES
GateKey = Literal["regime", "firewall", "momentum", "room_rr", "stop_width"]

_EPS: float = 1e-9
_MONEY_EPS: float = 1e-6
_MISSING = "缺值"
_GATES_NOT_PASSED = "閘門未通過"
_STOP_RANGE = f"{CH1_RISK_MIN_PCT:.1f}%~{CH1_RISK_MAX_PCT:.1f}%"
_DAILY_STOP_BASIS = (
    "日線停損 max(進場價−1.5×ATR(1D), 10 日結構低點, 進場價×0.915)"
    f"，最小寬度 {CH1_RISK_MIN_PCT:.1f}%"
)


@dataclass(frozen=True)
class T1Gate:
    key: GateKey
    label: str
    passed: bool
    lines: tuple[str, ...]  # 未通過時的硬鎖文字
    unlock: str  # 解鎖條件文字


@dataclass(frozen=True)
class T1MarketInputs:
    symbol: str
    now: datetime
    spot: Optional[float]
    new_call_wall: Optional[float]
    atr_15m: Optional[float]
    regime: RegimeDecision
    momentum_w: Optional[float]
    momentum_3d: Optional[float]
    session: SessionContext
    macro_events: Sequence[MacroEvent]
    calendar_known: bool
    earnings_date: Optional[date]
    earnings_read_failed: bool
    gamma_flip: Optional[float]
    pin_magnet: Optional[float]
    old_wall: Optional[float]
    max_pain: Optional[float]
    max_pain_degraded: bool
    gex_age_minutes: Optional[float]
    gex_is_stale: bool
    pin_status: str  # NOT_APPLICABLE | NOISE | CLEAN | UNKNOWN
    ex_weekly_call_wall: Optional[float]
    monthly_expiry: Optional[date]
    # True：空間與 R/R 改用 `room_wall`（DTE>=5 CallWall）；
    # `new_call_wall` 仍供結構核對（突破偵測）
    use_room_wall: bool = False
    room_wall: Optional[float] = None
    room_wall_gap: str = ""  # `room_wall` 缺值時的閘門文字
    room_wall_basis: Optional[str] = None


@dataclass(frozen=True)
class T1EntryDecision:
    gates: tuple[T1Gate, ...]  # 恆為 5 道
    all_passed: bool
    spot: Optional[float]
    new_call_wall: Optional[float]
    headroom_pct: Optional[float]
    risk_per_share: Optional[float]
    stop_price: Optional[float]
    stop_pct: Optional[float]
    rr: Optional[float]
    risk_basis: Optional[Literal["ATR", "FLOOR"]]
    gamma_flip: Optional[float]
    flip_buffer_pct: Optional[float]
    pin_magnet: Optional[float]
    notes: tuple[str, ...]
    structure_ok: bool
    structure_reasons: tuple[str, ...]
    pin_status: str
    ex_weekly_call_wall: Optional[float]
    monthly_expiry: Optional[date]
    earnings_known: bool
    session: SessionContext
    regime: Optional[RegimeDecision] = None  # 供呼叫端判定生效參數組
    use_room_wall: bool = False
    room_wall: Optional[float] = None
    room_wall_basis: Optional[str] = None

    @property
    def target_wall(self) -> Optional[float]:
        """空間與 R/R 使用的目標牆。"""
        return self.room_wall if self.use_room_wall else self.new_call_wall


@dataclass(frozen=True)
class T1AccountInputs:
    nav: Optional[float]
    symbol_held_qty: Optional[float]
    unknown_reasons: tuple[str, ...]
    # 以買進金額回傳籌資方案；None = 無法計算（fail-closed）
    fund: Optional[Callable[[float], EntryFundingPlan]] = None
    boxx_floor_pct: Optional[float] = None
    mdd_level: Optional[str] = None  # None = 未知（fail-closed）
    ch1_slots_used: Optional[int] = None  # None = 未知（fail-closed）
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE
    stock_slot: Optional[GateDecision] = None  # None = 未知（fail-closed）
    sizing: Optional[EntrySizingInputs] = None  # None = 股數資料缺值（fail-closed）
    aggressive_formal: bool = False  # 正式期單檔上限開關；讀取失敗亦為 False
    correlation: Optional[CorrelationRoom] = None  # None = 未知（fail-closed）


@dataclass(frozen=True)
class T1Funding:
    target_shares: int  # 定股後股數（固定第一段股數僅為上限）
    limit_price: float
    buy_usd: float
    plan: EntryFundingPlan
    boxx_floor_pct: float
    alloc_pct: float
    max_loss_usd: float
    max_loss_pct: float
    stop_price: float
    stop_pct: float
    rr: Optional[float]
    sizing_note: str
    daily_stop: bool = False  # 日線停損較 15 分 K 停損緊
    slots_used_after: Optional[int] = None
    slots_max: Optional[int] = None
    mdd_level: Optional[str] = None
    mid_price: bool = False
    profile: RegimeRiskProfile = REGIME_PROFILE_CONSERVATIVE
    correlation: Optional[CorrelationRoom] = None


@dataclass(frozen=True)
class T1Structure:
    symbol: str
    event_date: str
    old_wall: float
    metrics: Optional[T1StructureMetrics]


@dataclass(frozen=True)
class T1Card:
    tier: Literal["P1", "P2"]
    title: str
    header_lines: tuple[str, ...]
    structure_title: str
    structure_lines: tuple[str, ...]
    body_title: str
    body_lines: tuple[str, ...]
    unlock_title: Optional[str]
    unlock_lines: tuple[str, ...]
    footer: str
    funding: Optional[T1Funding] = None  # 僅 P1 有值


# ---------------------------------------------------------------- 共用


def _finite(value: Optional[float]) -> Optional[float]:
    if value is None or not math.isfinite(value):
        return None
    return float(value)


def _positive(value: Optional[float]) -> Optional[float]:
    out = _finite(value)
    return out if out is not None and out > 0 else None


def _money(value: Optional[float]) -> str:
    out = _finite(value)
    return _MISSING if out is None else f"${out:,.2f}"


def _num(value: Optional[float], spec: str, suffix: str = "") -> str:
    out = _finite(value)
    return _MISSING if out is None else f"{format(out, spec)}{suffix}"


def _tree(lines: Sequence[str]) -> tuple[str, ...]:
    last = len(lines) - 1
    return tuple(
        f"{'└─' if i == last else '├─'} {line}" for i, line in enumerate(lines)
    )


def _gate(key: GateKey, label: str, lines: Sequence[str], unlock: str) -> T1Gate:
    return T1Gate(key, label, not lines, tuple(lines), unlock)


# ---------------------------------------------------------------- 閘門


def _regime_block_text(
    regime: RegimeDecision, buffer: Optional[float]
) -> tuple[str, str]:
    """體制未通行時的（原因, 解除條件）。"""
    buffer_text = f"SPX 緩衝 {_num(buffer, '+.2f', '%')}"
    if regime.hysteresis_alert:
        # 緩衝 ≥ 0% 仍在警戒態，代表沿用前一收盤狀態，盤中不解除
        unlock = (
            "下次收盤緩衝 ≥ 0%（解除遲滯警戒態）"
            if buffer is not None and buffer >= -_EPS
            else "SPX 緩衝回到 ≥ 0%（前一收盤已為遲滯警戒態者，須待下次收盤）"
        )
        return f"宏觀體制未通行：遲滯警戒態（{buffer_text}），暫停新開 Tier 1", unlock
    line = f"宏觀體制未通行：目前體制 {regime.regime}（{buffer_text}，"
    if regime.phase in ("B", "B_HOLD"):
        reentry = f"正規盤收盤緩衝 ≥ {REENTRY_BUFFER_PCT:+.2f}%"
        return f"{line}需{reentry} 才回體制 A）", f"SPX {reentry}（回體制 A）"
    return f"{line}需體制 A 且緩衝 ≥ 0%）", "SPX 緩衝回到 ≥ 0%（體制 A）"


def _gate_regime(regime: RegimeDecision) -> T1Gate:
    buffer = _finite(regime.spx_buffer_pct)
    passed = (
        regime.regime == "A"
        and regime.allow_channel1
        and buffer is not None
        and buffer >= -_EPS
    )
    lines: list[str] = []
    unlock = "SPX 緩衝回到 ≥ 0%（體制 A）"
    if not passed:
        if regime.regime == "UNKNOWN":
            lines.append("宏觀體制未知（fail-closed）")
        else:
            line, unlock = _regime_block_text(regime, buffer)
            lines.append(line)
    return _gate("regime", "宏觀體制", lines, unlock)


def _gate_firewall(inp: T1MarketInputs) -> tuple[T1Gate, tuple[str, ...]]:
    now_et = to_et(inp.now)
    today = now_et.date()
    session = inp.session
    reasons: list[str] = []
    gap_hit = macro_hit = other_hit = data_hit = False

    if not session.is_trading_day:
        reasons.append("非交易日")
        other_hit = True
    if is_half_day(session.session_close_et):
        reasons.append("半日市：全日禁止新倉")
        other_hit = True
    if not (session.session_open_et <= now_et.time() < session.session_close_et):
        reasons.append("非正規交易時段")
        other_hit = True
    if is_within(inp.now, OPEN_SPREAD_WINDOW_ET):
        label = utc8_window_label(OPEN_SPREAD_WINDOW_ET, today)
        reasons.append(f"開盤點差期 09:30–10:00 ET（{label}）禁止新倉")
        other_hit = True
    if is_within(inp.now, FIRST_ROUND_EXECUTION_WINDOW_ET):
        label = utc8_window_label(FIRST_ROUND_EXECUTION_WINDOW_ET, today)
        reasons.append(
            f"首輪例行限價執行期 10:00–10:15 ET（{label}）僅放行白名單排程執行，禁止新倉"
        )
        gap_hit = True
    if is_within(inp.now, MOMENTUM_GAP_WINDOW_ET):
        label = utc8_window_label(MOMENTUM_GAP_WINDOW_ET, today)
        reasons.append(f"動能斷層期 10:15–11:30 ET（{label}）禁止新倉")
        gap_hit = True
    blackout = active_macro_blackout(inp.macro_events, inp.now, inp.calendar_known)
    if blackout is not None:
        reasons.append(blackout)
        macro_hit = True

    spot = _positive(inp.spot)
    veto = evaluate_common_vetoes(
        "CH1",
        spot=float("nan") if spot is None else spot,
        max_pain=inp.max_pain,
        earnings_date=inp.earnings_date,
        today_et=today,
        quality=DataQuality(
            max_pain_degraded=inp.max_pain_degraded,
            using_cached_data=inp.gex_is_stale,
            # NaN 與任何上限比較皆為假，需先轉為未知
            gex_age_minutes=_finite(inp.gex_age_minutes),
            micro_15m_available=_positive(inp.atr_15m) is not None,
        ),
    )
    for reason in veto.reasons:
        reasons.append(reason)
        if reason.startswith("財報隔離"):
            other_hit = True
        else:
            data_hit = True
    notes = veto.notes
    if inp.earnings_read_failed:
        reasons.append("財報日查詢失敗，無法確認財報隔離（fail-closed）")
        # 公共否決的「財報日未知，放行」備註在查詢失敗時不成立
        notes = tuple(n for n in notes if not n.startswith("財報日未知"))

    unlocks: list[str] = []
    if gap_hit:
        label = utc8_window_label(MOMENTUM_GAP_WINDOW_ET, today)
        unlocks.append(f"動能斷層期結束（{label} 之後）")
    if macro_hit:
        unlocks.append("總經黑窗結束")
    if other_hit:
        unlocks.append("離開淨空窗")
    if data_hit:
        unlocks.append("資料與 Max Pain 否決解除")
    if inp.earnings_read_failed:
        unlocks.append("財報日查詢恢復")
    gate = _gate("firewall", "靜默防火牆", reasons, "、".join(unlocks))
    return gate, notes


def _gate_momentum(w: Optional[float], d3: Optional[float]) -> T1Gate:
    fw, fd = _finite(w), _finite(d3)
    lines: list[str] = []
    if not (fw is not None and fw > 0 and fd is not None and fd > 0):
        lines.append(
            f"大週期動能未共振：W ({_num(fw, '.2f')}) 與 3D ({_num(fd, '.2f')})，"
            "未達 W 大於 0 且 3D 大於 0"
        )
    return _gate("momentum", "大週期動能", lines, "W 與 3D 動能皆翻正")


def _structure_check(
    old_wall: Optional[float], spot: Optional[float], call_wall: Optional[float]
) -> tuple[str, ...]:
    old, px, cw = _positive(old_wall), _positive(spot), _positive(call_wall)
    if old is None or px is None or cw is None:
        return ("T+1 結構無法再核對（資料缺值）",)
    reasons: list[str] = []
    if not px >= old:
        reasons.append(f"T+1 結構已失效：現價 {_money(px)} 已收回舊牆 {_money(old)} 內")
    if not cw > old:
        reasons.append(
            f"T+1 結構已失效：即時 CallWall {_money(cw)} 未高於舊牆 {_money(old)}"
        )
    return tuple(reasons)


# 探測「僅差牆位幾何」用的極遠牆倍數
_PROBE_WALL_MULT: float = 1000.0
_ROOM_WALL_MISSING = "DTE≥5 CallWall 缺值（fail-closed）"


def t1_needs_room_wall(inp: T1MarketInputs) -> bool:
    """牆位以外的閘門與結構核對是否全過（僅此時才值得載入 DTE>=5 CallWall）。"""
    spot = _positive(inp.spot)
    if spot is None:
        return False
    probe = evaluate_t1_entry_gates(
        replace(inp, use_room_wall=True, room_wall=spot * _PROBE_WALL_MULT)
    )
    return probe.all_passed and probe.structure_ok


def evaluate_t1_entry_gates(inp: T1MarketInputs) -> T1EntryDecision:
    spot = _positive(inp.spot)
    edge_wall = _finite(inp.new_call_wall)
    wall = _finite(inp.room_wall) if inp.use_room_wall else edge_wall
    wall_label = "DTE≥5 頂牆" if inp.use_room_wall else "新牆"
    atr = _positive(inp.atr_15m)
    wall_above = wall is not None and spot is not None and wall > spot

    risk: Optional[float] = None
    basis: Optional[Literal["ATR", "FLOOR"]] = None
    stop: Optional[float] = None
    stop_pct: Optional[float] = None
    if spot is not None and atr is not None:
        atr_risk = CH1_RISK_ATR15_MULT * atr
        floor_risk = CH1_RISK_MIN_PCT / 100.0 * spot
        risk = max(atr_risk, floor_risk)
        basis = "ATR" if atr_risk > floor_risk else "FLOOR"
        stop = spot - risk
        stop_pct = risk / spot * 100.0

    headroom: Optional[float] = None
    rr: Optional[float] = None
    if wall is not None and spot is not None and wall > spot:
        headroom = (wall - spot) / spot * 100.0
        if risk is not None:
            rr = (wall - spot) / risk

    room_lines: list[str] = []
    if spot is None:
        room_lines.append("現價缺值，無法計算盈虧比")
    if inp.use_room_wall and wall is None:
        room_lines.append(inp.room_wall_gap or _ROOM_WALL_MISSING)
    elif not wall_above:
        room_lines.append(f"{wall_label}不在現價上方或缺值")
    if atr is None:
        room_lines.append("ATR₁₅ₘ 缺值，無法計算停損")
    if (
        not room_lines
        and headroom is not None
        and rr is not None
        and not (headroom >= CH1_WALL_MIN_ROOM_PCT - _EPS and rr >= CH1_MIN_RR - _EPS)
    ):
        basis_text = (
            f"{CH1_RISK_ATR15_MULT:g}×ATR₁₅ₘ "
            if basis == "ATR"
            else f"{CH1_RISK_MIN_PCT:.1f}% 下限 "
        )
        room_lines.append(
            f"盈虧比未達門檻：現價 {_money(spot)} 距{wall_label} {_money(wall)} "
            f"空間 +{headroom:.2f}%，{basis_text}停損需 {_money(risk)}"
            f"（{_num(stop_pct, '.2f', '%')}），實算 R/R = {rr:.2f}"
            f"（低於 {CH1_MIN_RR:.2f}）"
        )

    stop_lines: list[str] = []
    if stop_pct is None or not math.isfinite(stop_pct):
        stop_lines.append("停損寬度無法計算")
    elif not (CH1_RISK_MIN_PCT - _EPS <= stop_pct <= CH1_RISK_MAX_PCT + _EPS):
        stop_lines.append(f"停損寬度超限：{stop_pct:.2f}% 不在 {_STOP_RANGE}")

    firewall, notes = _gate_firewall(inp)
    gates = (
        _gate_regime(inp.regime),
        firewall,
        _gate_momentum(inp.momentum_w, inp.momentum_3d),
        _gate(
            "room_rr",
            "新牆空間與 R/R",
            room_lines,
            (
                f"DTE≥5 頂牆{'' if wall is None else f' {_money(wall)} '}對現價留出空間"
                if inp.use_room_wall
                else f"帶量突破 {_money(wall)} 打開新牆空間"
            )
            + f"（空間 ≥ {CH1_WALL_MIN_ROOM_PCT:g}% 且 R/R ≥ {CH1_MIN_RR:.2f}）",
        ),
        _gate("stop_width", "停損寬度", stop_lines, f"停損寬度回到 {_STOP_RANGE}"),
    )

    flip = _positive(inp.gamma_flip)
    flip_buffer = (
        (spot - flip) / flip * 100.0 if spot is not None and flip is not None else None
    )
    structure_reasons = _structure_check(inp.old_wall, inp.spot, inp.new_call_wall)
    return T1EntryDecision(
        gates=gates,
        all_passed=all(g.passed for g in gates),
        spot=spot,
        new_call_wall=edge_wall,
        headroom_pct=headroom,
        risk_per_share=risk,
        stop_price=stop,
        stop_pct=stop_pct,
        rr=rr,
        risk_basis=basis,
        gamma_flip=flip,
        flip_buffer_pct=flip_buffer,
        pin_magnet=_positive(inp.pin_magnet),
        notes=notes,
        structure_ok=not structure_reasons,
        structure_reasons=structure_reasons,
        pin_status=inp.pin_status,
        ex_weekly_call_wall=_positive(inp.ex_weekly_call_wall),
        monthly_expiry=inp.monthly_expiry,
        earnings_known=inp.earnings_date is not None,
        session=inp.session,
        regime=inp.regime,
        use_room_wall=inp.use_room_wall,
        room_wall=wall if inp.use_room_wall else None,
        room_wall_basis=inp.room_wall_basis,
    )


# ---------------------------------------------------------------- 資金


@dataclass(frozen=True)
class _T1Sizing:
    """T+1 定股結果；shares 為 None 代表無法定股。"""

    single_name_cap_pct: Optional[float]
    shares: Optional[int] = None
    stop: Optional[float] = None
    daily_stop: bool = False
    note: str = ""
    reasons: tuple[str, ...] = ()


def _legacy_stage_shares(account: T1AccountInputs) -> int:
    limits = ch1_limits(account.mdd_level, profile=account.profile)
    if limits is not None and limits.stage1_shares > 0:
        return limits.stage1_shares
    return account.profile.ch1_stage_shares[0]


def _sizing_note(sized: SizedEntry, limits: SizingLimits, room_label: str) -> str:
    """卡片股數說明：只寫建議股數與以 % NAV 表示的瓶頸，不列其他候選股數。"""
    labels = {
        "legacy": "原通道股數",
        "risk": f"單筆風險 {limits.max_risk_pct:.2f}% NAV",
        "batch": f"首批上限 {limits.batch_cap_pct:.1f}% NAV",
        "single_name": f"單一個股上限 {limits.single_name_cap_pct:.1f}% NAV",
        "correlation": room_label,
    }
    note = f"建議股數 {sized.shares}（瓶頸：{labels.get(sized.bottleneck or '', _MISSING)}）"
    if limits.halved:
        note += f"；半額：{'、'.join(limits.halve_reasons)}"
    return note


def _size_t1(decision: T1EntryDecision, account: T1AccountInputs) -> _T1Sizing:
    """日線停損與股數三取小；NAV／持股缺值的原因由呼叫端列示，不重複。"""
    spot, channel_stop = decision.spot, decision.stop_price
    regime = decision.regime
    inputs = account.sizing
    limits = (
        None
        if regime is None
        else resolve_sizing_limits(
            account.profile,
            hy_oas_tier=regime.hy_oas_tier,
            spx_buffer_pct=regime.spx_buffer_pct,
            # 缺資料時僅取單一個股上限（不受半額影響）
            is_quad_witching=inputs is None or inputs.is_quad_witching,
            aggressive_formal=account.aggressive_formal,
        )
    )
    if limits is None:
        return _T1Sizing(None, reasons=("部位上限無法解析（fail-closed）",))
    cap = limits.single_name_cap_pct
    if inputs is None:
        return _T1Sizing(
            cap,
            reasons=(
                "股數資料缺值（日線 ATR／結構低點／四巫日讀取失敗，fail-closed）",
            ),
        )
    if spot is None or channel_stop is None:
        return _T1Sizing(cap, reasons=("停損價無法計算（fail-closed）",))
    entry = round(spot, 2)
    stop = compute_daily_stop(
        entry,
        inputs.atr_1d,
        inputs.structural_low,
        channel_stop,
        min_width_pct=CH1_RISK_MIN_PCT,
    )
    if stop is None:
        return _T1Sizing(
            cap,
            reasons=(
                "停損價無法計算（ATR(1D)／結構低點缺值或無效，"
                "或停損未低於進場價，fail-closed）",
            ),
        )
    nav = _positive(account.nav)
    held = _finite(account.symbol_held_qty)
    room = account.correlation
    # 額度未知或不放行的原因由呼叫端列示
    if nav is None or held is None or room is None or not room.ok:
        return _T1Sizing(cap)
    room_label = correlation_label(room)
    sized = size_entry(
        legacy_shares=_legacy_stage_shares(account),
        entry=entry,
        stop=stop,
        nav=nav,
        held_qty=held,
        limits=limits,
        correlation_remaining_usd=room.remaining_usd,
        correlation_label=room_label,
    )
    return _T1Sizing(
        cap,
        shares=sized.shares,
        stop=stop,
        # 高出 15 分 K 停損進位值一分以上，才視為日線停損較緊
        daily_stop=stop > math.ceil(channel_stop * 100.0 - 1e-7) / 100.0 + _EPS,
        note=_sizing_note(sized, limits, room_label),
        reasons=sized.reasons if sized.shares < 1 else (),
    )


def t1_sized_shares(
    decision: T1EntryDecision, account: T1AccountInputs
) -> Optional[int]:
    """本次定股股數（P2 卡文字的股數上限）；閘門未過或無法定股回傳 None。"""
    if not decision.all_passed:
        return None
    return _size_t1(decision, account).shares


def plan_t1_funding(
    decision: T1EntryDecision, account: T1AccountInputs
) -> tuple[Optional[T1Funding], tuple[str, ...]]:
    spot, stop = decision.spot, decision.stop_price
    if not decision.all_passed or spot is None or stop is None:
        return None, (_GATES_NOT_PASSED,)

    reasons: list[str] = list(account.unknown_reasons)
    nav = _positive(account.nav)
    if nav is None:
        reasons.append("總資產（NAV）無法完整計算（fail-closed）")
    held = _finite(account.symbol_held_qty)
    if held is None:
        reasons.append("持倉讀取失敗")
    elif abs(held) > _EPS:
        reasons.append(f"已持有 {held:g} 股，非第一段新倉")
    if account.stock_slot is None:
        reasons.append("全帳戶個股槽位未知(fail-closed)")
    elif not account.stock_slot.allowed:
        reasons.append(account.stock_slot.reason)
    if account.correlation is None:
        reasons.append("主題／板塊額度未知（fail-closed）")
    elif not account.correlation.ok:
        reasons.extend(account.correlation.reasons)
    profile = account.profile
    limits = ch1_limits(account.mdd_level, profile=profile)
    if limits is None:
        reasons.append("MDD 狀態未知（fail-closed）")
    elif limits.max_slots == 0:
        reasons.append("MDD 紅燈鎖定：禁止新倉")
    target = _legacy_stage_shares(account)
    sizing = _size_t1(decision, account)

    limit = round(spot, 2)
    floor_pct = _finite(account.boxx_floor_pct)

    plan: Optional[EntryFundingPlan] = None
    if nav is not None and limits is not None and limits.max_slots > 0:
        check = evaluate_regime_a_capital(
            spot=limit,
            nav=nav,
            fund=account.fund,
            slots_used=account.ch1_slots_used,
            mdd_level=account.mdd_level,
            buy_shares=target,
            profile=profile,
            single_name_cap_pct=sizing.single_name_cap_pct,
            max_suggested_shares=sizing.shares or 0,
        )
        plan = check.funding
        reasons.extend(r for r in check.reasons if r not in reasons)
    reasons.extend(r for r in sizing.reasons if r not in reasons)

    slots_used = account.ch1_slots_used
    if (
        reasons
        or nav is None
        or limits is None
        or slots_used is None
        or plan is None
        or not plan.ok
        or floor_pct is None
        or account.fund is None
        or sizing.shares is None
        or sizing.shares < 1
        or sizing.stop is None
    ):
        return None, tuple(reasons)

    # 原股數已通過全部資金檢查，再以定股後股數重算籌資
    shares, final_stop = sizing.shares, sizing.stop
    buy_usd = shares * limit
    plan = account.fund(buy_usd)
    if not plan.ok:
        return None, tuple(plan.reasons) or ("籌資方案被拒（fail-closed）",)

    risk = limit - final_stop
    wall = decision.target_wall
    max_loss = shares * risk
    return (
        T1Funding(
            target_shares=shares,
            limit_price=limit,
            buy_usd=buy_usd,
            plan=plan,
            boxx_floor_pct=floor_pct,
            alloc_pct=buy_usd / nav * 100.0,
            max_loss_usd=max_loss,
            max_loss_pct=max_loss / nav * 100.0,
            stop_price=final_stop,
            stop_pct=risk / limit * 100.0,
            rr=None if wall is None else (wall - limit) / risk,
            sizing_note=sizing.note,
            daily_stop=sizing.daily_stop,
            slots_used_after=slots_used + 1,
            slots_max=limits.max_slots,
            mdd_level=account.mdd_level,
            mid_price=is_mid_price(limit),
            profile=profile,
            correlation=account.correlation,
        ),
        (),
    )


# ---------------------------------------------------------------- 卡片


def _header_time(decision: T1EntryDecision, generated_at: datetime) -> str:
    now_et = to_et(generated_at)
    season = "夏令" if is_us_dst(now_et.date()) else "冬令"
    t = now_et.time()
    open_et = decision.session.session_open_et
    close_et = decision.session.session_close_et
    if t < open_et:
        phase = "盤前"
    elif t < close_et:
        phase = "盤中"
    else:
        phase = "盤後"
    return f"🕒 推播時間：{format_utc8(generated_at)}（美股{season}{phase}）"


def _depth_text(metrics: T1StructureMetrics, moved: bool) -> str:
    ratio = _finite(metrics.gex_ratio)
    if ratio is not None:
        prefix = "結算時 " if moved else ""
        return f"GEX 深度 {prefix}{ratio:.2f}x ≥ {GEX_HYSTERESIS_RATIO:.2f}x"
    old_gex = _finite(metrics.old_wall_gex)
    if old_gex is not None and old_gex <= 0:
        return "GEX 深度 不適用（舊牆淨 GEX ≤ 0）"
    return f"GEX 深度 {_MISSING}"


def _structure_lines(
    structure: T1Structure, decision: T1EntryDecision, p1: bool
) -> tuple[str, ...]:
    metrics = structure.metrics
    prev = None if metrics is None else metrics.old_wall_oi_prev
    now = None if metrics is None else metrics.old_wall_oi_now
    stood = "站穩" if p1 else "放量站穩"
    oi_label = "OI" if p1 else "舊牆 OI"
    first = (
        f"突破事件：{structure.event_date} {stood}舊牆 {_money(structure.old_wall)}"
        f"（{oi_label} {_num(prev, ',.0f')} → {_num(now, ',.0f')}）"
    )
    if metrics is None:
        second = "新牆重錨資料缺值"
    else:
        live = decision.new_call_wall
        settled = _finite(metrics.new_call_wall)
        moved = (
            live is not None
            and settled is not None
            and abs(live - settled) > _MONEY_EPS
        )
        second = (
            f"新牆重錨：CallWall 上移至 {_money(live)}（{_depth_text(metrics, moved)}）"
        )
        if moved:
            second += f"（結算時 {_money(settled)}）"
    lines = [first, second]
    if not p1 and decision.pin_status == "NOISE":
        lines.append(
            f"即期釘住：當週 CallWall {_money(decision.new_call_wall)}"
            f"｜剔除週選後月線 CallWall {_money(decision.ex_weekly_call_wall)}"
        )
    return _tree(lines)


def _p1_body(
    symbol: str,
    decision: T1EntryDecision,
    funding: T1Funding,
    p1_sent_today: int,
    shared_trades_today: int,
    cash_scenario: Optional[str],
) -> tuple[str, ...]:
    profile = funding.profile
    mdd_label = MDD_LEVEL_LABELS.get(funding.mdd_level or "", _MISSING)
    if funding.mdd_level == STATE_YELLOW:
        label_profile = profile
        if funding.target_shares < profile.ch1_yellow_stage1_shares:
            # 僅供顯示：黃燈首段股數不得高於建議股數；基準組燈號為固定文字，
            # 改用非基準名稱讓它讀本副本的數值
            label_profile = replace(
                profile,
                name="AGGRESSIVE",
                ch1_yellow_stage1_shares=funding.target_shares,
            )
        mdd_label = yellow_level_label(label_profile)
    compliance = (
        "5. 合規確認標籤：零股禁開 CC 與 -3x 對沖"
        f"｜當日准入推送 {p1_sent_today}/{T1_DAILY_P1_CAP}（實際成交筆數請自行確認）"
        f"｜熔斷 {shared_trades_today}/{DAILY_CIRCUIT_BREAKER_MAX_TRADES}"
        f"｜情境 {cash_scenario or '未知'}"
        "｜通道 4 保留額度："
        f"{'可用' if shared_trades_today < DAILY_CIRCUIT_BREAKER_MAX_TRADES else '已用'}"
        "｜同日停損鎖：無｜非總經淨空窗"
        f"｜MDD 等級：{mdd_label}"
        f"｜Tier 1 槽位 {funding.slots_used_after}/{funding.slots_max}"
    )
    compliance += "".join(
        f"｜{part}"
        for part in entry_reserve_parts(
            funding.plan.reserve_pct_after,
            funding.boxx_floor_pct,
            shared_trades_today,
        )
    )
    compliance += "".join(
        f"｜{part}" for part in correlation_parts(funding.correlation)
    )
    if funding.mid_price:
        compliance += "｜中價位效率標的（$150–$265）"
    if not decision.earnings_known:
        compliance += "｜財報日未知（請自行確認）"

    micro = (
        f"6. 微觀結構與委託單：現價 {_money(decision.spot)}"
        f"｜Flip {_money(decision.gamma_flip)}"
        f"（{_num(decision.flip_buffer_pct, '+.2f', '%')}）"
        f"｜Pin Magnet {_money(decision.pin_magnet)}"
        f"｜新頂牆 {_money(decision.new_call_wall)}"
    )
    if decision.use_room_wall:
        micro += f"（近月）｜牆位基準 {decision.room_wall_basis or _MISSING}"
    if decision.pin_status == "NOISE":
        monthly = decision.monthly_expiry
        micro += (
            f"｜Ex-Weekly 月線頂牆 {_money(decision.ex_weekly_call_wall)}"
            f"（{_MISSING if monthly is None else monthly.isoformat()}）"
        )
    elif decision.pin_status == "UNKNOWN":
        micro += "｜即期釘住資料未知"

    shares = funding.target_shares
    stop_basis = (
        f"，採{_DAILY_STOP_BASIS}）"
        if funding.daily_stop
        else f"且 ≥ {CH1_RISK_ATR15_MULT:g}×ATR₁₅ₘ）"
    )
    return (
        f"1. 標的與階段：{symbol}｜Tier 1 右側第一段蓄力試單"
        f"（目標百股 {shares * 100 // T1_FULL_SHARES}% = {shares} 股）",
        f"2. 資金調度指令：{funding_sources_text(funding.plan)}"
        f" → 限價買入 {shares} 股 {symbol} @ {_money(funding.limit_price)}"
        f"（佔總資金 {funding.alloc_pct:.2f}%）（下單後請先更新持股與現金）",
        "3. 硬停損單規格：成交後 30 秒內掛設單一張 STOP MARKET "
        f"@ {_money(funding.stop_price)}"
        f"（寬度 -{_num(funding.stop_pct, '.2f', '%')}，符合 {_STOP_RANGE} "
        f"{stop_basis}",
        f"4. 實算盈虧比與最大虧損：R/R = {_num(funding.rr, '.2f')}"
        f"（目標{'DTE≥5 ' if decision.use_room_wall else ''}頂牆 "
        f"{_money(decision.target_wall)}，"
        f"空間 +{_num(decision.headroom_pct, '.2f', '%')}）"
        f"｜單筆最大止損 {_money(funding.max_loss_usd)}"
        f"（佔總資金 {funding.max_loss_pct:.2f}%）｜{funding.sizing_note}",
        compliance,
        micro,
    )


def build_t1_card(
    structure: T1Structure,
    decision: T1EntryDecision,
    funding: Optional[T1Funding],
    funding_reasons: Sequence[str],
    generated_at: datetime,
    p1_sent_today: Optional[int],
    has_long_stopout_today: Optional[bool] = None,
    window_reason: Optional[str] = None,
    stage1_shares: int = T1_STAGE1_SHARES,
    shared_trades_today: Optional[int] = None,
    cash_scenario: Optional[str] = None,
    sized_shares: Optional[int] = None,
) -> T1Card:
    """`shared_trades_today` 為與推播引擎共用的當日換倉計數；None（未知）不發 P1。

    T+1 屬非通道 4：上限依現金情境（`cash_scenario` 缺值按 A）。
    `sized_shares` 為定股股數（見 `t1_sized_shares`），P2 卡提及的股數不得高於它。
    """
    symbol = structure.symbol
    time_line = _header_time(decision, generated_at)
    footer = f"門檻未校準（PRE_CALIBRATION）｜事件日 {structure.event_date}"
    structure_title = "🧪 T+1 結構定案"
    others_ok = (
        decision.all_passed
        and decision.structure_ok
        and funding is not None
        and not funding_reasons
        and structure.metrics is not None
        and window_reason is None
    )

    if (
        others_ok
        and funding is not None
        and p1_sent_today is not None
        and p1_sent_today < T1_DAILY_P1_CAP
        and shared_trades_today is not None
        and shared_trades_today < non_ch4_cap(cash_scenario)
        and has_long_stopout_today is False
    ):
        note = buffer_note(decision.regime)
        return T1Card(
            tier="P1",
            title=(
                "🟢 [P1 准入買點｜T+1 確認突破・右側第一段 "
                f"{funding.target_shares * 100 // T1_FULL_SHARES}%] {symbol}"
            ),
            header_lines=(
                *(() if note is None else (note,)),
                time_line,
                "🚦 判定：🟢 准入買點（體制 A 通行・全閘門通過）",
            ),
            structure_title=structure_title,
            structure_lines=_structure_lines(structure, decision, True),
            body_title="📋 右側第一段建倉指令（固定 6 項執行參數）",
            body_lines=_p1_body(
                symbol,
                decision,
                funding,
                p1_sent_today,
                shared_trades_today,
                cash_scenario,
            ),
            unlock_title=None,
            unlock_lines=(),
            footer=footer,
            funding=funding,
        )

    blocks: list[str] = list(decision.structure_reasons)
    unlocks: list[str] = []
    if not decision.structure_ok:
        unlocks.append("結構重新站穩舊牆且即時 CallWall 高於舊牆")
    for gate in decision.gates:
        if not gate.passed:
            blocks.extend(gate.lines)
            unlocks.append(gate.unlock)
    # 閘門未過時的資金佔位原因不重複列示
    money_reasons = [r for r in funding_reasons if r != _GATES_NOT_PASSED]
    if (
        decision.all_passed
        and funding is None
        and not money_reasons
        and window_reason is None
    ):
        money_reasons = ["資金試算缺值（fail-closed）"]
    if money_reasons:
        blocks.extend(f"資金閘門：{r}" for r in money_reasons)
        unlocks.append("資金條件滿足")
    if window_reason:
        blocks.append(f"進場時窗：{window_reason}")
    if structure.metrics is None:
        blocks.append("結構數值缺失（fail-closed）")
        unlocks.append("結構數值齊備")
    if has_long_stopout_today is True:
        blocks.append("同日停損鎖：今日已觸發多單停損，暫停准入")
        unlocks.append("次一交易日停損鎖重置")
    elif has_long_stopout_today is None:
        blocks.append("同日停損鎖狀態讀取失敗（fail-closed）")
        unlocks.append("同日停損鎖狀態恢復可讀")
    if others_ok:
        if p1_sent_today is None:
            blocks.append("當日准入推送計數讀取失敗（fail-closed）")
            unlocks.append("當日准入推送計數恢復可讀")
        elif p1_sent_today >= T1_DAILY_P1_CAP:
            blocks.append(f"單日熔斷：系統今日已推送 {T1_DAILY_P1_CAP} 張准入買點")
            unlocks.append("單日熔斷解除")
        if shared_trades_today is None:
            blocks.append("當日換倉計數讀取失敗（fail-closed）")
            unlocks.append("當日換倉計數恢復可讀")
        elif shared_trades_today >= DAILY_CIRCUIT_BREAKER_MAX_TRADES:
            blocks.append(f"每日 {DAILY_CIRCUIT_BREAKER_MAX_TRADES} 筆熔斷")
            unlocks.append("次一交易日額度重置")
        elif shared_trades_today >= non_ch4_cap(cash_scenario):
            blocks.append(ch4_reservation_reason(cash_scenario))
            unlocks.append("次一交易日額度重置")

    now_et = to_et(generated_at)
    window = utc8_window_label(CONFIRMATION_WINDOW_ET, now_et.date())
    if now_et.time() >= CONFIRMATION_WINDOW_ET.end:
        prefix = f"待{'、'.join(unlocks)}；" if unlocks else ""
        unlock_line = (
            f"└─ {prefix}今日 T+1 當日確認期 {window} 已結束，今日不再自動重估。"
        )
    else:
        if window_reason and not unlocks:
            unlocks.append("進入 T+1 當日確認期")
        cap = funding.target_shares if funding is not None else sized_shares
        upper = stage1_shares if cap is None else min(stage1_shares, cap)
        stage_text = (
            f" {upper * 100 // T1_FULL_SHARES}% 第一段（上限 {upper} 股）"
            if upper > 0
            else "第一段（股數依重估結果）"
        )
        unlock_line = (
            f"└─ 待{'、'.join(unlocks)}，屆時再啟動右側{stage_text}建倉；"
            f"本事件僅於 T+1 當日確認期 {window} 內自動重估。"
        )
    return T1Card(
        tier="P2",
        title=f"🟡 [P2 結構確認・暫列觀察名單] {symbol}（T+1 確認突破・不追價）",
        header_lines=(
            time_line,
            "🚦 判定：⏸ 觀察名單（今日零下單；資金依體制配置目標）",
        ),
        structure_title=f"{structure_title}（事實確認）",
        structure_lines=_structure_lines(structure, decision, False),
        body_title=f"⛔ 阻擋進場硬鎖（命中 {len(blocks)} 項否決條件）",
        body_lines=_tree([f"{i}. {t}" for i, t in enumerate(blocks, 1)]),
        unlock_title="📌 後續追蹤解鎖條件",
        unlock_lines=(unlock_line,),
        footer=footer,
    )
