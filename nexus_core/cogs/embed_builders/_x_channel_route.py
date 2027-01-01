"""/x 通道路由：以推播引擎同一套公式把正 Gamma 個股分流到 Tier 1 或通道 4。

純函式 leaf 模組：不做 I/O、不讀 DB／網路／時鐘（today 由呼叫端傳入）。
公式與常數一律來自 `market_analysis.push_engine.entry_geometry`。
缺值與非有限值一律 fail-closed。
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, Optional

from cogs.embed_builders._x_track_gate import ChannelRouteGate
from market_analysis.hy_oas_throttle import (
    TIER_CAUTION,
    TIER_NORMAL,
    HyOasTier,
    effective_throttle_tier,
)
from market_analysis.mdd_guard import STATE_NORMAL
from market_analysis.push_engine.channel2_stage0 import STAGE0_MAX_VTS_RATIO
from market_analysis.push_engine.common import (
    CH4_MAX_ACTIVE,
    MAX_PAIN_PREMIUM_EPS,
    ch4_max_pain_limit_pct,
    max_pain_deviation_from_price_pct,
)
from market_analysis.push_engine.entry_geometry import (
    CH1_STOP_ATR15_MULT,
    CH1_STOP_MAX_PCT,
    CH1_STOP_MIN_PCT,
    CH4_STOP_ATR15_MULT,
    CH4_STOP_MAX_PCT,
    CH4_STOP_MIN_PCT,
    WEEKLY_PIN_SHARE_MIN,
    ChannelPreview,
    Ch4MomentumPaths,
    StopChannel,
    ch1_stage1_momentum_ok,
    ch1_structure_invalidation,
    ch4_momentum_paths,
    effective_ceiling,
    first_wall_rr,
    near_support_invalidation,
    preview_channel,
    select_route,
)
from market_analysis.push_engine.sto_cap import StoCapRecord
from market_analysis.x_guards import MacroState

_WALL_MATCH_TOL: float = 1e-6
_TEXT_MDD_UNKNOWN: str = "通道路由未啟用：MDD 資料不足"
_TEXT_STO_READ_FAILED: str = "STO 封頂讀取失敗"
_CMP_EPS: float = 1e-9

# 第 0 段 B 提示門檻（僅呈現，不開啟交易）
STAGE0B_MAX_DEV_20D_PCT: float = 12.0  # 百分點
STAGE0B_MIN_RVOL_15M: float = 1.5  # 倍
STAGE0B_MIN_RR: float = 0.60  # 倍
_STAGE0B_HY_TIERS: tuple[HyOasTier, ...] = (TIER_NORMAL, TIER_CAUTION)


@dataclass(frozen=True)
class Stage0bContext:
    """第 0 段 B 提示的預取資料；None 表示未知或缺值。"""

    # DTE≥5 CallWall 價位
    entry_call_wall: Optional[float] = None
    valve_blocked: Optional[bool] = None
    mdd_level: Optional[str] = None


def build_stage0b_hint(
    *,
    spot: Optional[float],
    low_20d: Optional[float],
    momentum_65m: Optional[float],
    rvol_15m: Optional[float],
    rr: Optional[float],
    regime: Optional[str],
    vts_ratio: Optional[float],
    hy_oas_tier: Optional[HyOasTier],
    valve_blocked: Optional[bool],
    mdd_level: Optional[str],
) -> str:
    """第 0 段 B 單行檢查。

    20D 乖離為百分點（8.3 代表 +8.3%）；量比、R/R、VTS 為倍數。缺值或非有限值
    顯示 N/A 且不算通過；任一關閉紅線成立或狀態未知皆標示第 0 段已關閉。
    """
    s, low = _positive(spot), _positive(low_20d)
    dev = None if s is None or low is None else (s / low - 1.0) * 100.0
    m65 = _finite(momentum_65m)
    rvol = _finite(rvol_15m)
    if rvol is not None and rvol < 0:
        rvol = None
    ratio = _finite(rr)

    checks = (
        (
            "20D乖離",
            None if dev is None else f"{dev:+.1f}%",
            dev is not None and dev <= STAGE0B_MAX_DEV_20D_PCT + _CMP_EPS,
            f"≤+{STAGE0B_MAX_DEV_20D_PCT:.0f}%",
        ),
        (
            "65m",
            None if m65 is None else f"{m65:.2f}",
            m65 is not None and m65 > 0,
            ">0",
        ),
        (
            "15m量比",
            None if rvol is None else f"{rvol:.1f}x",
            rvol is not None and rvol >= STAGE0B_MIN_RVOL_15M - _CMP_EPS,
            f"≥{STAGE0B_MIN_RVOL_15M:.1f}x",
        ),
        (
            "R/R",
            None if ratio is None else f"{ratio:.2f}x",
            ratio is not None and ratio >= STAGE0B_MIN_RR - _CMP_EPS,
            f"≥{STAGE0B_MIN_RR:.2f}x",
        ),
    )

    vts = _positive(vts_ratio)
    known_regime = regime if regime in ("A", "B", "C") else None
    closed = (
        known_regime == "C"
        or (vts is not None and vts > STAGE0_MAX_VTS_RATIO)
        or (hy_oas_tier is not None and hy_oas_tier not in _STAGE0B_HY_TIERS)
        or valve_blocked is True
        or (mdd_level is not None and mdd_level != STATE_NORMAL)
    )
    unknown = any(
        v is None for v in (known_regime, vts, hy_oas_tier, valve_blocked, mdd_level)
    )
    if closed or unknown:
        verdict = "[第 0 段已關閉]" + ("（狀態未知）" if unknown else "")
    elif all(ok for _, _, ok, _ in checks):
        verdict = "符合候選"
    else:
        verdict = "未達標"

    body = "｜".join(
        f"{name} {value or 'N/A'} ({'✅' if ok else '❌'} {rule})"
        for name, value, ok, rule in checks
    )
    return f"🐟 第 0 段 B 檢查：{body} → {verdict}"


@dataclass(frozen=True)
class XChannelRoute:
    channel: StopChannel
    gate: ChannelRouteGate
    main_line: str
    detail_lines: tuple[str, ...]
    # 通道停損價（公式無法定義時 None）與寬度上限（%）
    stop_price: Optional[float]
    stop_cap_pct: float


def _finite(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _positive(value: Any) -> Optional[float]:
    number = _finite(value)
    return number if number is not None and number > 0 else None


def _momentum(matrix: Optional[Mapping[str, Any]], timeframe: str) -> Optional[float]:
    state = (matrix or {}).get(timeframe)
    if state is None:
        return None
    if isinstance(state, Mapping):
        return _finite(state.get("momentum_value"))
    return _finite(getattr(state, "momentum_value", None))


def _d_state_field(matrix: Optional[Mapping[str, Any]], field: str) -> Any:
    state = (matrix or {}).get("D")
    if state is None:
        return None
    if isinstance(state, Mapping):
        return state.get(field)
    return getattr(state, field, None)


def _clean_profile(raw: Any) -> dict[float, float]:
    if not isinstance(raw, Mapping):
        return {}
    profile: dict[float, float] = {}
    for key, value in raw.items():
        strike, gex = _finite(key), _finite(value)
        if strike is not None and gex is not None:
            profile[strike] = gex
    return profile


def _money(value: Optional[float]) -> str:
    return "--" if value is None else f"${value:.2f}"


def _rr_text(value: Optional[float]) -> str:
    return "--" if value is None else f"{value:.2f}x"


def _width_text(width: float) -> str:
    return f"−{width:.2f}%"


def mdd_unknown_note(macro: MacroState, mdd_known: Optional[bool]) -> Optional[str]:
    """體制 A／B 且因 MDD 未知而未路由時的提示；其餘回 None。

    `mdd_known` 為 None（呼叫端未提供）時僅體制 A 可由旗標推定：路由器在體制 A
    恆開放 Tier 1，兩旗標皆 False 只可能是 MDD 未知。
    """
    if macro.regime not in ("A", "B") or macro.allow_channel1 or macro.allow_channel4:
        return None
    if mdd_known is False or (mdd_known is None and macro.regime == "A"):
        return _TEXT_MDD_UNKNOWN
    return None


def _ch4_max_pain(
    spot: float,
    max_pain: Any,
    degraded: bool,
    breaker: bool = False,
    breaker_pct: Optional[float] = None,
    low_20d: Optional[float] = None,
    expiry: Optional[date] = None,
) -> tuple[Optional[str], str]:
    """通道 4 Max Pain 否決（與實盤共同否決同一公式）：(阻擋原因, 🔐 明細行)。"""
    limit = ch4_max_pain_limit_pct(spot, _finite(low_20d))
    level = _positive(max_pain)
    premium = max_pain_deviation_from_price_pct(spot, level)
    reason: Optional[str] = None
    if degraded:
        reason = "資料否決：Max Pain 資料降級"
    elif breaker:
        # 斷路器：痛點維持缺值（不參與決策），但理由呈現為「痛點嚴重過熱」而非資料缺失
        pct = _finite(breaker_pct)
        reason = (
            "觀察：痛點嚴重過熱（Max Pain 偏離現價"
            + ("" if pct is None else f" {pct:+.1f}%")
            + "，超出 ±30% 斷路器）"
        )
    elif premium is None:
        reason = "資料否決：Max Pain 缺失"
    elif premium > limit + MAX_PAIN_PREMIUM_EPS:
        reason = f"Max Pain 正乖離 {premium:+.1f}%（通道 4 上限 {limit:.1f}%）"
    if reason is not None:
        return reason, f"Max Pain: ⛔ {reason}"
    due = "" if expiry is None else f"（{expiry:%m-%d} 到期）"
    return None, (
        f"Max Pain: {_money(level)}{due}｜偏離 {premium:+.1f}%（上限 +{limit:.1f}%）通過"
    )


def _path_reason(
    m15: Optional[float], spot: float, session_vwap: Optional[float]
) -> str:
    """路徑 A／B 皆未過時的精簡原因。"""
    unmet: list[str] = []
    if _positive(m15) is None:
        unmet.append("15m 未轉正")
    vwap = _positive(session_vwap)
    if vwap is None:
        unmet.append("當日 VWAP 缺失")
    elif spot < vwap:
        unmet.append("現價低於 VWAP")
    if not unmet:
        unmet.append("D 與 65m 皆未轉正")
    return f"通道 4 路徑 A／B 未過（{'、'.join(unmet)}）"


def _paths_line(paths: Ch4MomentumPaths) -> str:
    passed = [name for name, ok in (("A", paths.path_a), ("B", paths.path_b)) if ok]
    if passed:
        return f"動能路徑: {'＋'.join(passed)} 通過（豁免 W／3D）"
    return f"動能路徑: A／B 未過（{'；'.join(paths.reasons)}）"


def _stop_line(
    preview: ChannelPreview,
    spot: float,
    atr_15m: Optional[float],
    invalidation: Optional[float],
) -> str:
    stop = preview.stop
    if stop is None or atr_15m is None:
        return "停損: 無法計算（15m ATR 或結構失效線缺失，fail-closed）"
    if preview.channel == "CH1":
        mult, min_pct = CH1_STOP_ATR15_MULT, CH1_STOP_MIN_PCT
    else:
        mult, min_pct = CH4_STOP_ATR15_MULT, CH4_STOP_MIN_PCT
    support = (
        _money(spot - invalidation)
        if invalidation is not None and invalidation < spot
        else "--"
    )
    mark = " ⚠超寬" if stop.too_wide else ""
    return (
        f"停損: {_money(stop.stop_price)}（{_width_text(stop.width_pct)}）"
        f"上限 {stop.max_width_pct:.1f}%{mark}｜取大 "
        f"{mult}×ATR15 {_money(mult * atr_15m)}／"
        f"{min_pct}%×現價 {_money(min_pct / 100.0 * spot)}／支撐 {support}"
    )


def _cur_date_note(as_of: Optional[date], today: date) -> str:
    if as_of == today:
        return ""
    return "（資料日期未知）" if as_of is None else f"（資料日期 {as_of:%m-%d}）"


def _ex_weekly(
    pin_noise: Any,
    *,
    spot: float,
    risk: Optional[float],
    call_wall: Optional[float],
    sto_records: Sequence[StoCapRecord],
    today: date,
) -> tuple[str, Optional[str]]:
    """剔週選 CallWall：(🔐 明細行, 主面板附註或 None)。不捏造任何缺值。"""
    if pin_noise is None or getattr(pin_noise, "ex_weekly_ready", None) is not True:
        return "剔週選 CallWall：無資料", None
    wall = _positive(getattr(pin_noise, "ex_weekly_call_wall", None))
    as_of = getattr(pin_noise, "as_of_et_date", None)
    date_note = _cur_date_note(as_of, today)
    if wall is None or not wall > spot:
        return f"剔週選 CallWall：無現價上方候選{date_note}", None

    # 實盤規則：已確認（DTE ≥ 5）硬封頂低於剔週選牆時，以硬封頂計 R/R
    ceiling = effective_ceiling(wall, sto_records, spot, as_of=today)
    rr = first_wall_rr(spot, risk, ceiling)
    text = f"剔週選 CallWall {_money(wall)}｜R/R {_rr_text(rr)}"
    if ceiling is not None and ceiling < wall:
        text += f"（STO 硬封頂 {_money(ceiling)}）"

    share: Optional[float] = None
    pin_wall = _positive(getattr(pin_noise, "call_wall", None))
    if (
        pin_wall is not None
        and call_wall is not None
        and abs(pin_wall - call_wall) <= _WALL_MATCH_TOL
    ):
        shares = [
            v
            for v in (
                _finite(getattr(pin_noise, "weekly_oi_share", None)),
                _finite(getattr(pin_noise, "weekly_gex_share", None)),
            )
            if v is not None and 0.0 <= v <= 1.0
        ]
        share = max(shares) if shares else None
    if share is not None:
        text += f"（首牆 DTE≤2 佔比 {share * 100:.0f}%）"
    if not getattr(pin_noise, "weekly_expiries", ()):
        day = "今日" if as_of == today else "該日"
        text += f"（{day}無 DTE≤2 合約）"
    text += date_note

    main: Optional[str] = None
    if share is not None and share >= WEEKLY_PIN_SHARE_MIN and rr is not None:
        main = f"剔週選 R/R {rr:.2f}x" + (
            "" if as_of == today or as_of is None else f"（{as_of:%m-%d}）"
        )
    return text, main


def build_channel_route(
    *,
    macro: MacroState,
    spot: Optional[float],
    gamma_flip: Optional[float],
    net_gex: Optional[float],
    profile: Any,
    atr_15m: Optional[float],
    atr_1d: Optional[float],
    call_wall: Optional[float],
    put_wall: Optional[float],
    sto_records: Sequence[StoCapRecord],
    sto_records_ok: bool,
    today: date,
    matrix: Optional[Mapping[str, Any]],
    session_vwap: Optional[float],
    pin_noise: Any,
    max_pain: Optional[float],
    max_pain_degraded: bool,
    max_pain_breaker: bool = False,
    max_pain_breaker_pct: Optional[float] = None,
    ch4_active_ticker: Optional[str] = None,
    low_20d: Optional[float] = None,
    max_pain_expiry: Optional[date] = None,
    rvol_15m: Optional[float] = None,
    stage0b: Optional[Stage0bContext] = None,
) -> Optional[XChannelRoute]:
    """回傳路由結果；負 Gamma、未站上 Flip 或體制不放行時回 None。

    `atr_15m` 僅接受真實 15m ATR（不得傳入由日線折算的備援值）。
    `max_pain*` 須為進場閘門到期日（DTE ≥ 5 第一個）的值，不是面板頭條痛點。
    """
    s = _positive(spot)
    net = _finite(net_gex)
    if s is None or (net is not None and net < 0):
        return None
    atr = _positive(atr_15m)
    wall = _positive(call_wall)
    gex = _clean_profile(profile)
    m_w, m_3d = _momentum(matrix, "W"), _momentum(matrix, "3D")
    m_d, m65 = _momentum(matrix, "D"), _momentum(matrix, "65m")
    m15 = _momentum(matrix, "15m")

    ch1_line = "Tier 1: 未評估（體制非 A 或未放行）"
    ch1: Optional[ChannelPreview] = None
    ch1_momentum = False
    ch1_invalidation: Optional[float] = None
    if macro.regime == "A" and macro.allow_channel1:
        ch1_momentum = ch1_stage1_momentum_ok(w=m_w, d3=m_3d, d=m_d, m65=m65)
        ch1_invalidation = ch1_structure_invalidation(
            gex, spot=s, atr_15m=atr, put_wall=put_wall, atr_1d=atr_1d
        )
        ch1 = preview_channel(
            "CH1",
            spot=s,
            atr_15m=atr,
            invalidation_line=ch1_invalidation,
            call_wall=wall,
            sto_records=sto_records,
            as_of=today,
        )
        failed = list(ch1.reasons)
        if not ch1_momentum:
            failed.insert(0, "W／3D／D／65m 動能未全數 > 0")
        if not sto_records_ok:
            failed.append(_TEXT_STO_READ_FAILED)
        ch1_line = f"Tier 1: 未過（{'；'.join(failed)}）" if failed else "Tier 1: 通過"

    channel = select_route(
        regime=macro.regime,
        allow_channel1=macro.allow_channel1,
        allow_channel4=macro.allow_channel4,
        spot=s,
        gamma_flip=gamma_flip,
        # 封頂紀錄讀不到時不得以 Tier 1 放行
        ch1_momentum_ok=ch1_momentum and sto_records_ok,
        ch1_preview=ch1,
    )
    if channel is None:
        return None

    paths: Optional[Ch4MomentumPaths] = None
    if channel == "CH1":
        assert ch1 is not None
        preview, invalidation = ch1, ch1_invalidation
    else:
        invalidation = near_support_invalidation(gex, s, atr)
        preview = preview_channel(
            "CH4",
            spot=s,
            atr_15m=atr,
            invalidation_line=invalidation,
            call_wall=wall,
            sto_records=sto_records,
            as_of=today,
        )
        d_color_raw = _d_state_field(matrix, "momentum_color")
        paths = ch4_momentum_paths(
            d=m_d,
            m65=m65,
            m15=m15,
            spot=s,
            session_vwap=session_vwap,
            d_color=d_color_raw if isinstance(d_color_raw, str) else None,
            d_green_dot=_d_state_field(matrix, "green_dot") is True,
        )

    stop, first = preview.stop, preview.first_wall
    mp_reason: Optional[str] = None
    mp_line: Optional[str] = None
    if channel == "CH4":
        mp_reason, mp_line = _ch4_max_pain(
            s,
            max_pain,
            max_pain_degraded,
            max_pain_breaker,
            max_pain_breaker_pct,
            low_20d=low_20d,
            expiry=max_pain_expiry,
        )
    exempt = paths is not None and (paths.path_a or paths.path_b)
    # 通道 4 單一部位：任何持有中的 CH4（含本標的）皆阻擋，與實盤否決一致
    ch4_block: Optional[str] = None
    if channel == "CH4" and ch4_active_ticker and ch4_active_ticker.strip():
        ch4_block = f"已持有部位 {ch4_active_ticker}（最多 {CH4_MAX_ACTIVE} 檔）"
    blockers = [
        text
        for text in (ch4_block, None if sto_records_ok else _TEXT_STO_READ_FAILED)
        if text
    ]
    gate = ChannelRouteGate(
        channel=channel,
        momentum_exempt=exempt,
        path_reason=(
            None if paths is None or exempt else _path_reason(m15, s, session_vwap)
        ),
        stop_width_pct=None if stop is None else stop.width_pct,
        stop_cap_pct=CH1_STOP_MAX_PCT if channel == "CH1" else CH4_STOP_MAX_PCT,
        rr=None if first is None else first.rr,
        rr_min=preview.min_rr,
        room_pct=None if first is None else first.room_pct,
        room_min=preview.min_room_pct,
        data_gap="／".join(blockers) or None,
        too_wide=stop is not None and stop.too_wide,
        max_pain_reason=mp_reason,
    )

    label = gate.label
    risk = None if stop is None else stop.risk_per_share
    ex_line, ex_main = _ex_weekly(
        pin_noise,
        spot=s,
        risk=risk,
        call_wall=wall,
        sto_records=sto_records,
        today=today,
    )
    if stop is None:
        stop_text = "無法計算"
    else:
        stop_text = f"{_money(stop.stop_price)} ({_width_text(stop.width_pct)})"
        if stop.too_wide:
            stop_text += " ⚠超寬"
    main_line = f"{label} 停損: {stop_text}｜首牆 R/R {_rr_text(gate.rr)}"
    if ex_main:
        main_line += f"｜{ex_main}"

    stage0b_line: Optional[str] = None
    if (
        stage0b is not None
        and channel == "CH4"
        and (
            gate.rr is None
            or gate.rr < gate.rr_min - _CMP_EPS
            or (gate.room_pct is not None and gate.room_pct < gate.room_min - _CMP_EPS)
        )
    ):
        hy = macro.hy_oas_state
        # 風險距離沿用通道 4 停損；封頂讀取失敗時天花板不可信
        stage0b_rr = (
            first_wall_rr(
                s,
                risk,
                effective_ceiling(stage0b.entry_call_wall, sto_records, s, as_of=today),
            )
            if sto_records_ok
            else None
        )
        stage0b_line = build_stage0b_hint(
            spot=s,
            low_20d=low_20d,
            momentum_65m=m65,
            rvol_15m=rvol_15m,
            rr=stage0b_rr,
            regime=macro.regime,
            vts_ratio=macro.vts_ratio,
            # 與推播路徑同義：尚無 FRED 觀測視為未知，綠燈但遲滯鎖定視為減碼
            hy_oas_tier=(
                effective_throttle_tier(hy.effective_tier, hy.hysteresis_locked)
                if hy is not None
                and hy.data_available
                and hy.last_fred_date is not None
                else None
            ),
            valve_blocked=stage0b.valve_blocked,
            mdd_level=stage0b.mdd_level,
        )

    room_text = "--" if gate.room_pct is None else f"{gate.room_pct:+.2f}%"
    details = [
        f"大盤體制: {macro.detail_label}",
        f"路由: {label}",
        ch1_line,
    ]
    if ch4_block is not None:
        details.append(f"單一部位: ⛔ {ch4_block}")
    if paths is not None:
        details.append(_paths_line(paths))
    details += [
        _stop_line(preview, s, atr, invalidation),
        f"首牆 R/R {_rr_text(gate.rr)}（天花板 {_money(preview.ceiling)}｜空間 "
        f"{room_text}｜門檻 ≥ {gate.rr_min:.2f}x／≥ {gate.room_min:.1f}%）",
        *([] if stage0b_line is None else [stage0b_line]),
        ex_line,
        *([] if mp_line is None else [mp_line]),
        (
            "⚠️ STO 封頂讀取失敗，天花板未能驗證（fail-closed）"
            if not sto_records_ok
            else "天花板僅計 CONFIRMED_HARD_CAP（DTE ≥ 5）STO，DTE ≤ 4 不封頂"
        ),
    ]
    return XChannelRoute(
        channel=channel,
        gate=gate,
        main_line=main_line,
        detail_lines=tuple(details),
        stop_price=None if stop is None else stop.stop_price,
        stop_cap_pct=gate.stop_cap_pct,
    )
