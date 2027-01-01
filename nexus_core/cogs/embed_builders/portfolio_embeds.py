"""Portfolio and trading position embed builders"""

import discord
import config
from cogs.embed_builders._core import (
    NexusEmbed,
    format_cache_age_suffix,
)
import logging
import math

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import List, Dict, Any, Literal, Mapping, Optional

from market_analysis.uoa_telemetry import (
    UOA_DIRECTION_FLIP_TAG,
    UOA_INTRADAY_REF_HINT,
    UOATradeResult,
    generate_uoa_ascii_table,
    is_uoa_direction_flipped,
    reconcile_breached_levels,
)
from market_analysis.index_microstructure import (
    GAMMA_FLIP_MATERIALITY_DISPLAY,
    analyze_local_gamma_regime,
    estimate_material_gamma_flip,
    estimate_symbol_gamma_flip,
    gamma_flip_materiality,
)
from market_analysis.room_threshold import (
    _BUFFER_MAX_STOP_DISTANCE_PCT,
    is_valid_daily_atr,
    resolve_atr_15m,
)
from market_analysis.ivr_strategy_gate import is_selling_locked_by_ivr
from market_analysis.sentiment.history_storage import _MIN_PERCENTILE_SAMPLES
from market_analysis.sentiment.max_pain import (
    _EXPIRY_SETTLE_HOUR_ET,
    SETTLEMENT_GRAVITY_MAX_DTE,
)
from market_analysis.gex_wall_depth import (
    is_wall_depth_sufficient,
    thin_wall_threshold,
)
from database.user_settings import USER_CONTEXT_LOAD_FAILED_WARNING
from market_analysis.payout_coverage import short_put_collateral
from market_analysis.sell_put_guard import (
    evaluate_sell_put_block,
    format_sell_put_block,
)
from market_analysis.squeeze_entry.evaluator import (
    SqueezeEvaluation,
    apply_channel_stop,
)
from market_analysis.squeeze_entry.intraday_conflict import (
    assess_intraday_conflict,
)
from market_analysis.dynamic_rollover.constants import (
    _ENTRY_VOLUME_SURGE_MULTIPLIER,
)
from market_analysis.dynamic_rollover.structural_signals import (
    _scan_gex_walls,
    _scan_resistance_wall_above_spot,
)

from cogs.embed_builders._x_channel_route import (
    build_channel_route,
    mdd_unknown_note,
)
from cogs.embed_builders._x_gex_render import (
    render_gex_field_name,
    render_gex_rows,
    render_regime_conclusion,
)
from cogs.embed_builders._x_momentum import (
    render_momentum_field_name,
    render_momentum_rows,
    short_term_weakness,
)
from market_analysis.x_guards import (
    UOA_MAX_AGE_SECONDS,
    BADGE_WEEKLY_DOMINATED,
    UNKNOWN_MACRO,
    MacroState,
    confirmed_cap_strike,
    data_fail_closed_reasons,
    earnings_tier,
    is_weekly_dominated,
    macro_allows_priority,
    macro_override_active,
    short_dte_gex_share,
    sto_tracking_note,
)
from cogs.embed_builders._x_track_gate import (
    IV_FAILED_NOTE,
    TEXT_IV_HEDGE_WARNING,
    TEXT_IV_OPTION_HALT,
    TrackGateInput,
    evaluate_track_gate,
    events_within,
    format_event_warnings,
    key_events,
    main_layout_events,
)
from market_analysis.gex_pin_structure import (
    find_pin_magnet,
    fmt_signed_pct,
    signed_pct,
)
from market_analysis.option_expiry_calendar import (
    nearest_weekly_and_monthly,
    pain_label,
)
from cogs.embed_builders._ansi_utils import (
    _render_aligned_table,
    _visual_len,
    _safe_float,
    _to_float_or_none,
    fmt_or_dash,
)
from cogs.embed_builders._embed_helpers import (
    _ANSI_0,
    _ANSI_W,
    _ANSI_Y,
    _add_ansi_field_safely,
    _ansi_tree_lines,
    format_runway_lines,
    gamma_flip_noise_note,
    _add_ansi_table_fields,
)
from market_analysis.sentiment.skew_taxonomy import (
    SKEW_DIVERGENCE_HIGH_PERCENTILE,
    SKEW_DIVERGENCE_LOW_PERCENTILE,
    SKEW_HIGH_DEFENSE_PERCENTILE,
    is_long_gamma_sqz_callwall_exempt,
)

logger = logging.getLogger(__name__)

# GEX PutWall 與機構大額 STO PUT 履約價的分歧門檻（相對現價的距離百分比）。
# 超過此門檻視為兩個支撐訊號互相矛盾，值得在顯示層揭露供使用者交叉參考。
_GEX_STO_DIVERGENCE_THRESHOLD_PCT = 2.0
# CallWall 貼牆帶：距牆 < max(ATR₁₅ₘ/現價, 此下限%) 視為貼牆（文案一律印實際帶寬%）（PRE_CALIBRATION／僅呈現）。
_CALLWALL_HUG_MIN_PCT = 0.10
# 被跌破（價內）的 STO Put 往上掃描的最大範圍 %（PRE_CALIBRATION／僅呈現）。
_STO_PUT_BREACH_MAX_PCT = 5.0


def _to_float(value: Any, default: float = 0.0) -> float:
    casted = _to_float_or_none(value)
    return casted if casted is not None else default


def _sto_cap_eligible(s: Any) -> bool:
    """STO 大單是否可作方向性牆體訊號：非價差／跨式腿，或為貸方價差賣出腿。"""
    return isinstance(s, dict) and (
        not s.get("structure_leg") or bool(s.get("spread_credit"))
    )


def _sto_notional_suffix(notional: float) -> str:
    if notional >= 1_000_000:
        return f", 權利金 ${notional / 1_000_000:.2f}M"
    if notional > 0:
        return f", 權利金 ${notional / 1_000:.1f}k"
    return ""


def _sto_exp_dte(expiry: str, today: Any) -> str:
    """回傳「 10-16(DTE7)」（前置一個空白）。

    - 空到期日 → 空字串；
    - 格式無法解析 → 只回傳「 {expiry[5:]}」，不附 DTE；
    - 已過期 → DTE 為負數，照實顯示（不遮蔽資料異常）。
    """
    if not expiry:
        return ""
    try:
        dte = (datetime.strptime(expiry, "%Y-%m-%d").date() - today).days
    except ValueError:
        return f" {expiry[5:]}"
    return f" {expiry[5:]}(DTE{dte})"


def _sto_find_uoa_row(
    uoa: Any, expiry: str, strike: float, opt_type: str
) -> Optional[dict[str, Any]]:
    """在前 5 大 UOA 表中找同 (到期日, 履約價, 類型) 的列；找不到回傳 None。"""
    for u in uoa or []:
        if (
            isinstance(u, dict)
            and str(u.get("expiry", "")) == expiry
            and _to_float(u.get("strike"), 0.0) == strike
            and str(u.get("type", "")).upper() == opt_type
        ):
            return u
    return None


def _sto_cross_expiry_tag(expiry: str, gex_exp: Optional[str]) -> str:
    return "〔跨到期〕" if gex_exp and expiry != gex_exp else ""


def _sto_best(cands: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    cands = [
        c
        for c in cands
        if _to_float(c.get("strike"), 0.0) > 0 and _to_float(c.get("volume"), 0.0) > 0
    ]
    if not cands:
        return None
    return max(
        cands,
        key=lambda c: _to_float(
            c.get("notional_value"), _to_float(c.get("volume"), 0.0)
        ),
    )


# 「極端高波」採用的 IV 至少要有的 DTE：太短的到期日含結算 Gamma，IV 被墊高。
# 跨式反推 IV 與 LIVE_IV 共用同一門檻。
_EXTREME_VOL_MIN_DTE = 5

# LIVE_IV 與跨式 IV 的倍數差距 >= 此值時，標示「與跨式背離」並改用跨式 IV/HV20。
_IV_STRADDLE_DIVERGENCE_RATIO: float = 2.0  # PRE_CALIBRATION／僅呈現：未校準

# 擠壓 ENTRY 至 CallWall 的報酬（CallWall−現價）／至擠壓停損的風險（現價−停損）低於
# 此值時，判定行加註 ⚠封頂R{x}。
_SQUEEZE_CAP_RR_MIN: float = 1.0  # PRE_CALIBRATION／僅呈現


def _compact_notional(value: float) -> str:
    """名目金額緊湊顯示（最長 6 字元）：$8,400／$327K／$1.2M／$12M／$1.2B／$9999B／$>10T／—。

    檔位以四捨五入後的值判斷，避免 9999.6 → `$10,000`、999_600 → `$1000K`。
    """
    if not math.isfinite(value):
        return "—"
    if round(value) < 10_000:
        return f"${value:,.0f}"
    if round(value / 1_000) < 1_000:
        return f"${value / 1_000:.0f}K"
    if round(value / 1_000_000, 1) < 10:
        return f"${value / 1_000_000:.1f}M"
    if round(value / 1_000_000) < 1_000:
        return f"${value / 1_000_000:.0f}M"
    if round(value / 1_000_000_000, 1) < 10:
        return f"${value / 1_000_000_000:.1f}B"
    if round(value / 1_000_000_000) < 10_000:
        return f"${value / 1_000_000_000:.0f}B"
    return "$>10T"


def _kelly_verdict_header(marks: List[str]) -> str:
    """Kelly 區塊標題：前提有 ❌ 標未過、有 ⚠ 標待確認，否則維持原標題。"""
    if "❌" in marks:
        return " 賣 Put 曝險上限 (Kelly·16Δ) ⛔前提未過"
    if "⚠" in marks:
        return " 賣 Put 曝險上限 (Kelly·16Δ) ⚠前提待確認"
    return " 賣 Put 曝險上限 (Kelly·16Δ，非現貨進場許可)"


def _squeeze_cap_rr(
    call_wall: Optional[float], price: float, stop: Optional[float]
) -> Optional[float]:
    """擠壓進場至 CallWall 的報酬／至停損的風險；資料不全或方向不合回 None。"""
    if call_wall is None or stop is None:
        return None
    if not (stop > 0 and stop < price < call_wall):
        return None
    return (call_wall - price) / (price - stop)


def _iv_diverged_from_straddle(
    live_iv: Optional[float], straddle_iv: Optional[float]
) -> bool:
    """LIVE_IV 與跨式 IV 是否相差 >= _IV_STRADDLE_DIVERGENCE_RATIO 倍（僅呈現）。"""
    if not live_iv or not straddle_iv or live_iv <= 0 or straddle_iv <= 0:
        return False
    hi, lo = max(live_iv, straddle_iv), min(live_iv, straddle_iv)
    return hi / lo >= _IV_STRADDLE_DIVERGENCE_RATIO


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _resolve_gex_expiry(
    gex_data: Any, data: Dict[str, Any], now_ny: datetime
) -> str | None:
    """/x GEX 區塊所涵蓋的到期日：實際值優先、推定後備。

    1. 過期快取（`_is_stale_cache`）不標到期日。
    2. edge 回傳的 `expiry`（被計入 GEX 的合約最常見到期日）。
    3. 後備：完整期權到期日清單的最近一檔未結算者（Yahoo 預設頁）；
       到期當日 16:00 ET 後無法確定，回傳 None。
    """
    if not isinstance(gex_data, dict) or gex_data.get("_is_stale_cache"):
        return None
    actual = gex_data.get("expiry")
    if actual:
        return str(actual)
    expiries = data.get("option_expiries")
    if not isinstance(expiries, list) or not expiries:
        return None
    from market_analysis.sentiment.max_pain import next_unsettled_expiry

    return next_unsettled_expiry(expiries, now_ny)


def _session_phase(now_ny: datetime) -> Literal["盤中", "盤前", "盤後", "夜盤", "休市"]:
    """標題與 IV 文案共用的交易時段判定（美東時間）。

    優先保留 `is_market_open()`（維持既有用例 mock 契約），其餘依
    `market_time.get_equity_session` 判定 23/5 時段（含週日 20:00 ET 夜盤）。
    """
    import market_time as _mt

    if _mt.is_market_open():
        return "盤中"
    sess = _mt.get_equity_session(now_ny)
    if sess == "PRE_MARKET":
        return "盤前"
    if sess == "AFTER_HOURS":
        return "盤後"
    if sess == "OVERNIGHT":
        return "夜盤"
    if sess == "REGULAR":
        return "盤中"
    return "休市"


def _dte0_time_years(now_ny: Optional[datetime] = None) -> Optional[float]:
    """DTE 0 的同日 ±1σ 時間（年，交易日基準 1/252）。

    09:30 前取整個常規盤（1.0）；盤中取剩餘分鐘/390；16:00 後回 None。
    now_ny 可注入以利測試。
    """
    if now_ny is None:
        from market_time import ny_tz as _d0_tz

        now_ny = datetime.now(_d0_tz)
    minutes = now_ny.hour * 60 + now_ny.minute
    if minutes >= 16 * 60:
        return None
    if minutes < 9 * 60 + 30:
        frac = 1.0
    else:
        frac = (16 * 60 - minutes) / 390.0
    return frac / 252.0


def _quote_range_label(quote_ts: Any, now_ny: datetime) -> str:
    """報價區間標籤：o/h/l 是否屬於今日。

    回傳 " 前日區間" 的兩種情況：
    1. 美東時間早於 09:30（今日常規盤尚未開盤，o/h/l 只能是前一交易日的）。
    2. 報價時間 t（epoch 秒）的美東日期早於 now 的美東日期（週末／假日）。
    其餘（含 t 缺失、無效或為 0）回傳 " 今日區間"。
    """
    from market_time import ny_tz as _range_ny_tz

    local_now = now_ny.astimezone(_range_ny_tz)
    if local_now.hour * 60 + local_now.minute < 9 * 60 + 30:
        return " 前日區間"
    t_val = _to_float(quote_ts)
    if t_val > 0:
        try:
            quote_date = datetime.fromtimestamp(t_val, _range_ny_tz).date()
        except (OverflowError, OSError, ValueError):
            return " 今日區間"
        if quote_date < local_now.date():
            return " 前日區間"
    return " 今日區間"


def get_scenario_guidance(
    current_price: float,
    max_pain: float,
    threshold: float = 0.03,
    *,
    sigma_to_expiry: float | None = None,
    pin_strike: float | None = None,
    expiry: str | None = None,
    negative_gamma: bool = False,
    magnet_available: bool = False,
) -> str:
    """Generate Max Pain settlement guidance from the spot/Max Pain spread.

    expiry（ISO YYYY-MM-DD）供方向性文案標明痛點所屬到期日；negative_gamma 為 True 時
    「價低於痛點」不再宣稱向上磁吸（負 Gamma 下做市商順勢賣壓，磁吸不成立）。
    magnet_available 為 False（痛點 DTE 不足，見 `select_magnet_pain`）時僅陳述痛點價位。
    """
    if max_pain <= 0.0:
        return "期權未平倉量數據不足，無法評估結算痛點。"
    if pin_strike is not None:
        return (
            f"Long Gamma 釘住 ${pin_strike:.2f} 為主；痛點 ${max_pain:.2f} 僅供參考。"
        )
    if sigma_to_expiry is not None and abs(current_price - max_pain) > sigma_to_expiry:
        return (
            f"痛點 ${max_pain:.2f} 超出結算前 1σ (±${sigma_to_expiry:.1f})，"
            "收斂機率低。"
        )

    spread_pct = (current_price - max_pain) / max_pain

    mp_label = ""
    if expiry:
        try:
            _ed = datetime.strptime(str(expiry), "%Y-%m-%d")
            mp_label = f"{_ed.month:02d}/{_ed.day:02d}"
        except ValueError:
            mp_label = ""

    if not magnet_available and abs(spread_pct) > threshold:
        if mp_label:
            return f"{mp_label} 痛點 ${max_pain:.2f}。"
        return f"最大痛點 ${max_pain:.2f}。"

    if spread_pct > threshold:
        if mp_label:
            return f"高於 {mp_label} 痛點，結算前防向痛點拉回。"
        return "價格高於最大痛點，結算日前需防範向痛點震盪拉回的壓制力。"
    if spread_pct < -threshold:
        if negative_gamma:
            if mp_label:
                return f"負Gamma，{mp_label} 痛點磁吸不成立。"
            return "負Gamma，痛點磁吸不成立。"
        if mp_label:
            return f"低於 {mp_label} 痛點，具磁吸回升動能。"
        return "價格遠低於最大痛點，具備磁吸效應回升動能。"
    return "目前價差適中，依技術指標操作為主。"


# IVR 母體重建日：migration v088（v1.14.1）一次性清空 historical_iv，
# 見 docs/valuation_pricing/04_ivr_regime_and_seller_lockout.md。
_IVR_POPULATION_REBUILD_DATE = date(2026, 10, 1)
# 重建後交易日數 − 已累積筆數 ≥ 此值，才註記「非每日取樣」
_IVR_SPARSE_SAMPLING_GAP = 3


def _ivr_sparse_sampling_note(hist_cnt: int) -> str:
    """historical_iv 僅在盤中算出 LIVE_IV 時寫入；筆數明顯落後交易日數則註記。"""
    try:
        import market_time as _mt_ivr

        today_ny = datetime.now(_mt_ivr.ny_tz).date()
        sessions = _mt_ivr.count_nyse_sessions_after(
            _IVR_POPULATION_REBUILD_DATE - timedelta(days=1), today_ny
        )
    except Exception:
        return ""
    if sessions - hist_cnt >= _IVR_SPARSE_SAMPLING_GAP:
        return "，非每日取樣"
    return ""


def _format_uoa_field(uoa_data: list) -> str:
    """將 uoa_data 列表轉換為動態對齊的標準 ASCII 表格。"""
    trades = []
    for item in uoa_data:
        if "action" in item and "intent" in item:
            action_str = str(item.get("action", ""))
            intent_str = str(item.get("intent", ""))
            trade_type_str = str(item.get("trade_type", "SWEEP")).upper()
            has_flip_tag = (
                UOA_DIRECTION_FLIP_TAG in action_str
                or UOA_DIRECTION_FLIP_TAG in intent_str
            )
            if is_uoa_direction_flipped(item) and not has_flip_tag:
                flow_tag = f"⚠️ {UOA_DIRECTION_FLIP_TAG}"
            elif action_str.startswith("⚖️ MIDPOINT"):
                flow_tag = "❔ 未定" if item.get("direction_note") else "⚖️ CROSS"
            elif item.get("trade_type_inferred"):
                flow_tag = "📊 日累積"
            elif trade_type_str == "BLOCK":
                flow_tag = "📦 BLOCK"
            else:
                flow_tag = "🔥 SWEEP"
            _ratio_f = float(item.get("ratio", 0.0))
            _paced = item.get("paced_ratio")
            _ratio_str = str(item.get("ratio_str", f"{_ratio_f}x"))
            if _paced is not None and abs(float(_paced) - _ratio_f) >= 0.05:
                _ratio_str = f"{_ratio_f:.2f}x→{float(_paced):.2f}x"
            trade = UOATradeResult(
                expiry=str(item.get("expiry", "")),
                strike_price=float(item.get("strike", 0.0)),
                option_type=str(item.get("type", "")),
                trade_price=float(item.get("trade_price", 0.0)),
                bid_price=float(item.get("bid_price", 0.0)),
                ask_price=float(item.get("ask_price", 0.0)),
                volume=int(item.get("volume", 0)),
                open_interest=int(item.get("oi", 0)),
                ratio=_ratio_f,
                ratio_str=_ratio_str,
                action=f"{flow_tag} {action_str}",
                intent=intent_str,
                symbol=item.get("symbol"),
            )
        else:
            expiry = str(item.get("expiry", ""))
            strike = float(item.get("strike", 0.0))
            opt_type = str(item.get("type", ""))
            volume = int(item.get("volume", 0))
            oi = int(item.get("oi", 0))
            ratio_val = float(item.get("ratio", 0.0))
            trade_type = str(item.get("trade_type", "SWEEP")).upper()
            action = (
                "🟢 買入開倉 (BTO - Ask)"
                if trade_type == "SWEEP"
                else "🔴 賣出開倉 (STO - Bid)"
            )
            # 動態意圖生成：綁定真實交易數據
            symbol_tag = f"[{item.get('symbol')}] " if item.get("symbol") else ""
            strike_tag = f"${strike:.2f}"
            vol_tag = f"{volume:,}"
            oi_tag = f"{oi:,}"
            if trade_type == "SWEEP":
                if opt_type.upper() == "CALL":
                    intent = (
                        f"🔥 {symbol_tag}在 {strike_tag} 主動買入 {vol_tag} 口"
                        f" CALL (OI={oi_tag})，Gamma 逼空火力集中"
                    )
                else:
                    intent = (
                        f"⚠️ {symbol_tag}在 {strike_tag} 急買 {vol_tag} 口"
                        f" PUT (OI={oi_tag})，恐慌性避險避雷"
                    )
            else:
                if opt_type.upper() == "CALL":
                    intent = (
                        f"🛡️ {symbol_tag}機構在 {strike_tag} 開倉賣出 {vol_tag} 口"
                        f" CALL (OI={oi_tag})，舊版快取缺少價內外資訊，無法判定是否構成天花板"
                    )
                else:
                    intent = (
                        f"🛡️ {symbol_tag}機構在 {strike_tag} 開倉賣出 {vol_tag} 口"
                        f" PUT (OI={oi_tag})，舊版快取缺少價內外資訊，無法判定是否構成地板"
                    )
            if is_uoa_direction_flipped(item) and UOA_DIRECTION_FLIP_TAG not in intent:
                intent = f"{intent}｜⚠️ {UOA_DIRECTION_FLIP_TAG}"
            trade = UOATradeResult(
                expiry=expiry,
                strike_price=strike,
                option_type=opt_type,
                trade_price=0.0,
                bid_price=0.0,
                ask_price=0.0,
                volume=volume,
                open_interest=oi,
                ratio=ratio_val,
                ratio_str=f"{ratio_val:.2f}x",
                action=action,
                intent=intent,
                symbol=item.get("symbol"),
            )
        trades.append(trade)
    return generate_uoa_ascii_table(trades)


# ---------------------------------------------------------------------------
# Public embed builders
# ---------------------------------------------------------------------------


# 摘要欄內長期持有代號清單的長度上限（保留其餘摘要列的空間，不超過欄位 1024 字元）
_MARKED_SYMBOLS_MAX_LEN = 500


def _holding_slot_rows(
    holdings_data: List[Dict[str, Any]], slot_count: Optional[int]
) -> List[str]:
    """個股槽位與長期持有標記的摘要列。"""
    from market_analysis.push_engine.position_tiers import MAX_STOCK_SLOTS

    if slot_count is None:
        slot_row = f"🎯 個股槽位 {_ANSI_W}未知{_ANSI_0}"
    else:
        slot_row = f"🎯 個股槽位 {_ANSI_W}{slot_count}/{MAX_STOCK_SLOTS}{_ANSI_0}"
        if slot_count >= MAX_STOCK_SLOTS:
            slot_row += " \u001b[1;33m(已滿,暫停新開個股)\u001b[0m"

    marked = sorted(
        str(h.get("symbol", "")) for h in holdings_data if h.get("buy_and_hold") is True
    )
    marked_row = f"🏷️ 長期持有 {_ANSI_W}{len(marked)}{_ANSI_0} 檔"
    if marked:
        shown: List[str] = []
        for symbol in marked:
            if len(", ".join(shown + [symbol])) > _MARKED_SYMBOLS_MAX_LEN:
                break
            shown.append(symbol)
        marked_row += f": {', '.join(shown)}"
        if len(shown) < len(marked):
            marked_row += f" …另 {len(marked) - len(shown)} 檔"
    return [slot_row, marked_row]


def create_holdings_embed(
    holdings_data: List[Dict[str, Any]],
    total_capital: float,
    slot_count: Optional[int] = None,
) -> discord.Embed:
    """建構現貨持倉 (Holdings) 狀態報告 Embed

    slot_count 為嚴格讀取的個股槽位數；None 代表未知。
    """
    embed = NexusEmbed(
        title="💰 Nexus Seeker | 現貨持倉清單",
        description="追蹤您的長期股權資產與成本分佈。\n\u200b",
        color=discord.Color.blue(),
        timestamp=datetime.now(timezone.utc),
    )

    if not holdings_data:
        embed.description = "📭 目前無現貨持倉紀錄。請使用 `/add_holding` 進行登錄。"
        return embed

    # A-Z sort by symbol
    sorted_holdings = sorted(holdings_data, key=lambda x: x.get("symbol", "").upper())

    total_value = 0.0
    total_pnl = 0.0
    missing_quotes = 0

    table_rows: List[List[str]] = []
    # CORE 目標配置總經建議（桶總目標由未設定持倉平分）：僅供參考，
    # 不會自動套用生效，獨立列於表格外的提示區塊，避免與已實際生效的配置欄位混淆。
    target_alloc_suggestions: List[str] = []
    core_bucket_header: Optional[str] = None

    # 第一輪：計算有報價列的絕對市值合計（配置佔比分母，與再平衡引擎同口徑），
    # 以及市值取代成本後的預算分母調整量。
    gross_priced = 0.0
    cost_to_market_adj = 0.0
    for h in sorted_holdings:
        _p = _to_float_or_none(h.get("current_price"))
        if _p is None or _p <= 0:
            continue
        gross_priced += abs(h["quantity"]) * _p
        cost_to_market_adj += abs(h["quantity"]) * (_p - h["avg_cost"])

    for h in sorted_holdings:
        _curr_raw = _to_float_or_none(h.get("current_price"))
        price_missing = _curr_raw is None or _curr_raw <= 0
        curr_p = 0.0 if _curr_raw is None else _curr_raw
        pnl = 0.0
        pnl_pct = 0.0
        if price_missing:
            missing_quotes += 1
        else:
            pnl = (curr_p - h["avg_cost"]) * h["quantity"]
            _basis = abs(h["quantity"]) * h["avg_cost"]
            pnl_pct = pnl / _basis if h["avg_cost"] > 0 and _basis > 0 else 0.0
            total_pnl += pnl
            total_value += curr_p * abs(h["quantity"])

        sym = h["symbol"]
        # 最多 4 位小數，去除尾端 0 與小數點（零股 0.5 不可被四捨五入成 0）
        qty = f"{h['quantity']:,.4f}".rstrip("0").rstrip(".")
        if qty in ("-0", ""):
            qty = "0"
        cost = f"${h['avg_cost']:,.2f}"
        curr_p_fmt = "--" if price_missing else f"${curr_p:,.2f}"

        # 使用 ANSI 顏色：綠色表示正損益，紅色表示負損益
        if price_missing:
            color_start = "\u001b[0;30m"
            pnl_pct_str = "--%"
        else:
            color_start = "\u001b[0;32m" if pnl >= 0 else "\u001b[0;31m"
            pnl_pct_str = f"{pnl_pct:+.1%}"
        pnl_fmt = f"{color_start}{pnl_pct_str}\u001b[0m"

        # 核心/衛星分類與配置上限：透過 /edit_holding 設定，供動態轉倉引擎
        # (Scenario 3 核心衛星再平衡) 判斷是否超限。target 僅在使用者設定過
        # 目標配置比例時才附加顯示。
        asset_class_label = "CORE" if h.get("asset_class") == "CORE" else "SAT"
        max_alloc = h.get("max_allocation_pct")
        # 當前配置 = |市值| / Σ|有報價市值|；無報價以 -- 表示
        if price_missing:
            cur_alloc_str = "--"
            over_cap = False
        else:
            cur_alloc = (
                abs(h["quantity"]) * curr_p / gross_priced if gross_priced > 0 else 0.0
            )
            cur_alloc_str = f"{cur_alloc * 100:.0f}%"
            over_cap = max_alloc is not None and cur_alloc > max_alloc
        if max_alloc is not None:
            alloc_str = f"{asset_class_label} {cur_alloc_str}/{max_alloc * 100:.0f}%"
        else:
            alloc_str = f"{asset_class_label} {cur_alloc_str}"
        target_alloc = h.get("target_allocation_pct")
        if target_alloc is not None:
            alloc_str += f"→{target_alloc * 100:.0f}%"
        else:
            suggested_target = h.get("suggested_target_allocation_pct")
            if suggested_target is not None:
                bucket_pct = h.get("suggested_core_bucket_pct")
                if core_bucket_header is None and bucket_pct is not None:
                    set_pct = h.get("suggested_core_set_pct") or 0.0
                    n_unset = sum(
                        1
                        for x in sorted_holdings
                        if x.get("suggested_target_allocation_pct") is not None
                        and x.get("target_allocation_pct") is None
                    )
                    if set_pct > 0 and suggested_target <= 0:
                        core_bucket_header = (
                            f"CORE 總目標 {bucket_pct:.0f}%；"
                            f"已設定 {set_pct:.0f}% 已達標，未設定持倉建議 0%"
                        )
                    elif set_pct > 0:
                        core_bucket_header = (
                            f"CORE 總目標 {bucket_pct:.0f}%（依當前總經市況）；"
                            f"已設定 {set_pct:.0f}%，剩餘由 {n_unset} 檔未設定持倉平分"
                        )
                    else:
                        core_bucket_header = (
                            f"CORE 總目標 {bucket_pct:.0f}%（依當前總經市況），"
                            f"由 {n_unset} 檔未設定持倉平分"
                        )
                target_alloc_suggestions.append(
                    f" • {h['symbol']}：建議 {suggested_target:.0f}%"
                    "（未生效，需自行以 /edit_holding 設定）"
                )
        if over_cap:
            alloc_str = f"\u001b[0;33m{alloc_str}\u001b[0m"
        table_rows.append(
            [
                sym,
                qty,
                cost,
                curr_p_fmt,
                pnl_fmt,
                alloc_str,
                h.get("acquired_at") or "—",
            ]
        )

    # 動態欄寬：依 _visual_len 計算，5 碼代號（GOOGL）與 CJK 欄位都不會錯位。
    header_line, divider, *data_lines = _render_aligned_table(
        ["標的", "數量", "平均成本", "現價", "當前損益", "配置", "建倉日"],
        table_rows,
        ["left", "right", "right", "right", "right", "right", "right"],
        sep=" | ",
    )
    _add_ansi_table_fields(embed, "📦 持倉明細", header_line, divider, data_lines)

    if target_alloc_suggestions:
        embed.add_field(
            name="💡 CORE 目標配置建議（總經參考）",
            value="\n".join(
                ([core_bucket_header] if core_bucket_header else [])
                + target_alloc_suggestions
            ),
            inline=False,
        )

    _w, _z = _ANSI_W, _ANSI_0
    _pnl_c = "\u001b[1;32m" if total_pnl >= 0 else "\u001b[1;31m"
    # total_capital 為成本口徑：將有報價持倉的成本換成市值，分子分母同口徑
    _budget_mv = total_capital + cost_to_market_adj
    _ratio = (total_value / _budget_mv * 100) if _budget_mv > 0 else 0
    summary_rows = [
        f"💰 持倉總市值: {_w}${total_value:,.2f}{_z}",
        f"📈 累計未實現損益: {_pnl_c}${total_pnl:,.2f}{_z}",
        f"⚖️ 佔總預算比例: {_w}{_ratio:.1f}%{_z}",
        *_holding_slot_rows(sorted_holdings, slot_count),
    ]
    if missing_quotes:
        summary_rows.append(
            f"\u001b[1;33m⚠️ {missing_quotes} 檔缺報價，未計入市值與損益{_z}"
        )
    _add_ansi_field_safely(embed, "🏁 財務摘要", _ansi_tree_lines(summary_rows))

    embed.set_footer(text="Accounting Engine | 專業股權追蹤")
    return embed


def create_trades_embed(
    pnl_data: Dict[str, Any],
    total_capital: float = 0.0,
) -> discord.Embed:
    """建構實單持倉 (Portfolio) 狀態與未實現損益報告 Embed"""
    embed = NexusEmbed(
        title="💰 Nexus Seeker | 實單持倉清單 (包含帳面損益)",
        description="追蹤您的期權實單持倉與即時未實現損益 (Unrealized PnL)。\n\u200b",
        color=discord.Color.green(),
        timestamp=datetime.now(timezone.utc),
    )

    trades = pnl_data.get("trades", [])
    if not trades:
        embed.description = "📭 目前無持倉紀錄。"
        return embed

    table_rows: List[List[str]] = []

    total_cost = 0.0
    for t in trades:
        trade_id = t["id"]
        sym = t["symbol"]
        o_type = t["opt_type"]
        strike = t["strike"]
        exp = t["expiry"]
        qty = t["quantity"]
        qty_valid = (
            qty is not None
            and not isinstance(qty, bool)
            and isinstance(qty, (int, float))
            and math.isfinite(qty)
        )
        entry_p = t["entry_price"]
        curr_p = t.get("current_price", 0.0)
        unrealized_pnl = t["unrealized_pnl"]
        pnl_pct = t["pnl_pct"]

        if qty_valid:
            total_cost += abs(entry_p * qty * 100)

        id_fmt = f"{trade_id:02d}"
        sym_fmt = sym
        exp_fmt = exp
        st_type_fmt = f"{strike}{o_type[0].upper()}"

        if qty_valid:
            color_code = "\x1b[0;32m" if qty > 0 else "\x1b[0;31m"
            qty_fmt = f"{color_code}{qty}\x1b[0m"
        else:
            qty_fmt = "\x1b[0;33m缺值\x1b[0m"

        cost_fmt = f"{entry_p:.2f}"
        # 報價缺失 (current_price None) 顯示 `--`，不再顯示 ±100% 損益；
        # 數量缺失顯示「數量缺失」；ask/2 估算值加註 `*`。
        if not qty_valid:
            if curr_p is None:
                curr_fmt = "--"
            else:
                est_mark = "*" if t.get("quote_source") == "ASK_HALF" else ""
                curr_fmt = f"{curr_p:.2f}{est_mark}"
            pnl_fmt = "\x1b[0;33m數量缺失\x1b[0m"
        elif curr_p is None or unrealized_pnl is None or pnl_pct is None:
            curr_fmt = "--"
            pnl_fmt = "\x1b[0;33m報價缺失\x1b[0m"
        else:
            est_mark = "*" if t.get("quote_source") == "ASK_HALF" else ""
            curr_fmt = f"{curr_p:.2f}{est_mark}"
            pnl_color = "\x1b[0;32m" if unrealized_pnl >= 0 else "\x1b[0;31m"
            pnl_val = f"${unrealized_pnl:+.0f} ({pnl_pct:+.1%})"
            pnl_fmt = f"{pnl_color}{pnl_val}\x1b[0m"

        table_rows.append(
            [
                id_fmt,
                sym_fmt,
                exp_fmt,
                st_type_fmt,
                qty_fmt,
                cost_fmt,
                curr_fmt,
                pnl_fmt,
            ]
        )

    header_line, divider, *data_lines = _render_aligned_table(
        ["ID", "標的", "到期日", "履約", "數量", "成本", "現價", "帳面損益"],
        table_rows,
        ["left", "left", "left", "left", "right", "right", "right", "right"],
        sep=" | ",
    )
    _add_ansi_table_fields(embed, "📦 持倉明細", header_line, divider, data_lines)

    total_unrealized_pnl = pnl_data.get("total_unrealized_pnl", 0.0)
    missing_quotes = int(pnl_data.get("missing_quote_count", 0) or 0)
    missing_quantities = int(pnl_data.get("missing_quantity_count", 0) or 0)
    has_estimate = any(t.get("quote_source") == "ASK_HALF" for t in trades)
    if missing_quotes > 0:
        embed.title = f"{embed.title} [部分報價缺失/降級模式]"
    elif missing_quantities > 0:
        embed.title = f"{embed.title} [部分資料缺失/降級模式]"

    _w, _z = _ANSI_W, _ANSI_0
    _pnl_c = "\u001b[1;32m" if total_unrealized_pnl >= 0 else "\u001b[1;31m"
    _ratio = (total_cost / total_capital * 100) if total_capital > 0 else 0
    summary_rows = [
        f"💰 持倉總權利金成本 (概算): {_w}${total_cost:,.2f}{_z}",
        f"⚖️ 佔總預算比例: {_w}{_ratio:.1f}%{_z}",
        f"📈 總未實現損益 (Unrealized PnL): {_pnl_c}${total_unrealized_pnl:,.2f}{_z}",
    ]
    if missing_quotes:
        summary_rows.append(
            f"\u001b[1;33m⚠️ {missing_quotes} 筆部位報價缺失，未計入損益{_z}"
        )
    if missing_quantities:
        summary_rows.append(
            f"\u001b[1;33m⚠️ {missing_quantities} 筆部位數量缺失，未計入損益{_z}"
        )
    if has_estimate:
        summary_rows.append("* 零 bid，現價以 ask/2 估算")
    _add_ansi_field_safely(
        embed, "🏁 財務摘要 (Financial Summary)", _ansi_tree_lines(summary_rows)
    )

    embed.set_footer(text="Portfolio Engine | 專業實單與損益監控")
    return embed


def create_strategic_dash_embed(
    user_ctx: Any,
    pnl_data: Dict[str, Any],
    vix_spot: Optional[float] = None,
    runway: Any = None,
    runway_stale: bool = False,
    nav_data: Optional[Dict[str, Any]] = None,
    spy_price: Optional[float] = None,
    market_regime: Optional[str] = None,
) -> discord.Embed:
    """
    建構戰略看板 (Strategic Dashboard) Embed（純呈現，不做網路 I/O）。

    欄位（共兩個）：
    1. 🏁 提領跑道：NAV（按市價）、現金儲備、跑道、期權 Theta、可動用現金
       （= 現金儲備 + 現金等價物市值 − Short Put 擔保金）。
    2. 🛡️ 組合風險精算：Beta-Delta（名目與 NAV 占比）、Vanna 壓力、體制避險狀態。
    不提供 SPY 買賣建議：現金帳戶無法放空，避險以兩級體制避險推播為準。
    """
    embed = NexusEmbed(
        title="📊 Nexus 交易員戰略看板",
        color=discord.Color.dark_blue(),
        timestamp=datetime.now(timezone.utc),
    )

    # VIX／SPY 缺值屬主資料降級（Vanna 壓力測試與對沖判定皆無法進行）
    if vix_spot is None or spy_price is None:
        embed.title = f"{embed.title} [降級模式]"

    # 1. 提領跑道 (Withdrawal Runway；docs/risk_portfolio/05)
    daily_theta = _safe_float(user_ctx.total_theta)
    monthly_expense = _safe_float(user_ctx.monthly_expense)
    daily_expense = monthly_expense / 30.0 if monthly_expense > 0 else 0.0
    coverage_pct = (daily_theta / daily_expense * 100) if daily_expense > 0 else 100.0
    cash_reserve = _safe_float(user_ctx.cash_reserve)

    # NAV 按市價：現金 + 現貨市值 + 期權市值 (賣方為負債)，見
    # ReportsMixin.get_market_nav。未提供 nav_data 時顯示 `--` (不再用成本
    # 資本 + 未實現損益——那會忽略現貨漲跌並重複計入賣方權利金)。
    nav_missing = ""
    if nav_data is not None:
        _nav_txt = fmt_or_dash(nav_data.get("nav"), ",.0f", prefix="$")
        nav_line = f"{_nav_txt} (按市價)"
        missing_parts: List[str] = []
        if nav_data.get("missing_spot_symbols"):
            missing_parts.append(
                "現貨 " + "、".join(nav_data.get("missing_spot_symbols") or [])
            )
        if nav_data.get("missing_option_quotes"):
            missing_parts.append(f"期權 {nav_data.get('missing_option_quotes')} 筆")
        if missing_parts:
            nav_missing = f"⚠️ 報價缺失未計入：{'；'.join(missing_parts)}"
    else:
        nav_line = "--"

    _w, _y, _z = _ANSI_W, _ANSI_Y, _ANSI_0
    runway_rows = [f"總資產 (NAV): {_w}{nav_line}{_z}"]
    if nav_missing:
        runway_rows.append(f"{_y}{nav_missing}{_z}")
    runway_rows.append(f"現金儲備: {_w}${cash_reserve:,.2f}{_z}")
    for line in format_runway_lines(runway, stale=runway_stale):
        runway_rows.append(line)
    if abs(daily_theta) < 0.005:
        runway_rows.append("期權 Theta: 無期權部位")
    elif daily_theta > 0:
        runway_rows.append(
            f"期權 Theta: 每日 {_w}+${daily_theta:,.2f}{_z}（淨賣方收租）"
            + (
                f" 覆蓋期權熔斷月支出 {coverage_pct:.1f}%"
                if monthly_expense > 0
                else ""
            )
        )
    else:
        runway_rows.append(
            f"期權 Theta: 每日 {_w}−${-daily_theta:,.2f}{_z}（淨買方時間價值流失）"
        )
    _trades_raw = (pnl_data or {}).get("trades") if isinstance(pnl_data, dict) else None
    _put_collateral = short_put_collateral(
        _trades_raw if isinstance(_trades_raw, list) else []
    )
    _cash_eq = (
        float(nav_data.get("cash_equivalent_value") or 0.0)
        if isinstance(nav_data, dict)
        else 0.0
    )
    if cash_reserve <= 0 and _cash_eq <= 0:
        runway_rows.append("可動用現金 --（未設定現金儲備）")
    else:
        _usable_cash = cash_reserve + _cash_eq - _put_collateral
        _usable_sign = "−" if _usable_cash < 0 else ""
        _eq_txt = f"＋現金等價物 ${_cash_eq:,.0f}" if _cash_eq > 0 else ""
        runway_rows.append(
            f"可動用現金 {_w}{_usable_sign}${abs(_usable_cash):,.0f}{_z}"
            f"（現金儲備 ${cash_reserve:,.0f}{_eq_txt} − Short Put 擔保金 ${_put_collateral:,.0f}）"
        )
        if _usable_cash < 0:
            runway_rows.append(f"{_y}⚠️ 擔保金超過現金{_z}")

    _add_ansi_field_safely(
        embed, "🏁 提領跑道 (Withdrawal Runway)", _ansi_tree_lines(runway_rows)
    )

    # 2. 組合風險精算 (NRO Integrity)
    # Vanna Sensitivity Stress Test: 若 VIX 上升 10%，隱含 Delta 將變動至 [New_Delta]
    total_vanna = _safe_float(user_ctx.total_vanna)
    total_delta = _safe_float(user_ctx.total_weighted_delta)
    # VIX 未知時不做 Vanna 壓力測試（過去以 18.0 冒充真實 VIX）。
    new_delta: Optional[float] = None
    if vix_spot is not None and vix_spot > 0:
        vanna_impact = total_vanna * (vix_spot * 0.10 / 100.0)
        new_delta = total_delta + vanna_impact

    # Beta-Delta 為 SPY 等值股數；有 SPY 現價時換算美元名目與 NAV 占比。
    _nav_val = _safe_float(nav_data.get("nav")) if isinstance(nav_data, dict) else 0.0
    if spy_price is not None and spy_price > 0:
        _notional = total_delta * spy_price
        _nav_pct = f"（NAV {_notional / _nav_val * 100:.0f}%）" if _nav_val > 0 else ""
        _sign = "" if _notional >= 0 else "−"
        delta_row = (
            f"Beta-Delta: {_w}{total_delta:+.1f}{_z} 股 SPY ≈ "
            f"{_sign}${abs(_notional):,.0f}{_nav_pct}"
        )
    else:
        delta_row = (
            f"Beta-Delta: {_w}{total_delta:+.1f}{_z} 股 SPY"
            "（SPY 現價未知，無法換算名目）"
        )

    if market_regime == "NORMAL":
        regime_row = (
            "體制避險: 大盤 NORMAL｜第二級未觸發"
            "（第一級依個股跌破 PutWall，見體制避險推播）"
        )
    elif market_regime in ("SHORT_GAMMA_CRITICAL", "SYSTEMIC_LIQUIDITY_CRISIS"):
        regime_row = (
            f"{_y}⚠️ 體制避險: 大盤 {market_regime}｜第二級條件成立"
            "（個股不因體制減碼，結構失效者除外；不建議開立或加碼 −3x；"
            "淺負 Gamma 0%～−1.0% 至多 PSQ／SH，見體制避險推播）"
            f"{_z}"
        )
    else:
        regime_row = "體制避險: 大盤體制未知（資料不足）"

    nro_rows = [
        delta_row,
        (
            f"Vanna 敏感度: 若 VIX 上升 10%，隱含 Delta 將變動至 {_w}{new_delta:+.1f}{_z}。"
            if new_delta is not None
            else f"Vanna 敏感度: {_w}--{_z} (VIX 資料不足，無法壓力測試)"
        ),
        regime_row,
    ]
    _add_ansi_field_safely(
        embed, "🛡️ 組合風險精算 (NRO Integrity)", _ansi_tree_lines(nro_rows)
    )

    embed.set_footer(text="戰術風險管理終端")
    return embed


# 釘住效應判定帶寬：ATR₁D 不可得時，現價距 CallWall 在此百分比內即視為貼牆。
_PIN_FALLBACK_BAND_PCT: float = 1.0

# 15m 量比「放量」門檻；沿用右側鐵律條件一的放量倍數，避免兩處漂移。
RVOL_EXPANSION_THRESHOLD: float = _ENTRY_VOLUME_SURGE_MULTIPLIER
# PRE_CALIBRATION／僅呈現：陽線量比低於此值且 15m 空方動能加速 → 疑似熊旗（無量反彈）
_LOW_VOLUME_BOUNCE_RVOL: float = 0.7
# PRE_CALIBRATION／僅呈現：次週痛點與即期痛點相差達此 % 才提示結算後重心轉移
_MP_SHIFT_MIN_PCT: float = 3.0
# PRE_CALIBRATION／僅呈現：Volume PCR 結構背離下緣（< 此值且 Skew 高分位 → High Divergence）
_PCR_DIVERGENCE_LOW: float = 0.40
# PRE_CALIBRATION／僅呈現：PCR「中性偏多」上緣（DDP 區塊與 Skew 高避險提示共用）
_PCR_BULLISH_NEUTRAL: float = 0.90


def _settlement_shift_overlay(month_mps: Any, price: float) -> Optional[str]:
    """第一檔未結算痛點（DTE<=SETTLEMENT_GRAVITY_MAX_DTE）與次檔痛點差距 >= _MP_SHIFT_MIN_PCT 時回傳提示。

    未結算判定：DTE<0 跳過；DTE=0 且已過 16:00 ET 視為已結算。
    """
    if not isinstance(month_mps, list) or price <= 0:
        return None
    from market_time import ny_tz as _shift_tz

    now_ny = datetime.now(_shift_tz)
    rows: list[tuple[int, str, float]] = []
    for item in sorted(
        (i for i in month_mps if isinstance(i, dict)),
        key=lambda x: str(x.get("expiry", "")),
    ):
        try:
            exp = str(item.get("expiry", ""))
            dte = (datetime.strptime(exp, "%Y-%m-%d").date() - now_ny.date()).days
            mp = float(item.get("max_pain") or 0.0)
        except (TypeError, ValueError):
            continue
        if dte < 0 or (dte == 0 and now_ny.hour >= _EXPIRY_SETTLE_HOUR_ET):
            continue
        if not (math.isfinite(mp) and mp > 0):
            continue  # 無效痛點先濾掉，避免 [285/None/250] 時以中間缺值擋掉後兩檔
        rows.append((dte, exp, mp))
    if len(rows) < 2:
        return None
    (f_dte, f_exp, f_mp), (_, n_exp, n_mp) = rows[0], rows[1]
    if f_dte > SETTLEMENT_GRAVITY_MAX_DTE:
        return None
    shift_pct = (n_mp - f_mp) / price * 100
    if abs(shift_pct) < _MP_SHIFT_MIN_PCT:
        return None
    return (
        f"⚠️ 重心轉移：{f_exp[5:]} ${f_mp:.2f} → {n_exp[5:]} "
        f"${n_mp:.2f} ({shift_pct:+.1f}%)，結算後釘住失效"
    )


_POLY_PCT_PATTERN = re.compile(r"(\d+(?:\.\d+)?)%\s*(?:巨鯨看多|巨鯨偏空|中性分歧)")


def _iv_has_earnings_event(iv_data: Any) -> bool:
    """IV 資料自帶的財報事件旗標（attr 或 dict key）。"""
    if not iv_data:
        return False
    return bool(
        getattr(iv_data, "has_earnings_event", False)
        or (isinstance(iv_data, dict) and iv_data.get("has_earnings_event", False))
    )


def _cached_earnings_within_14d(symbol: str) -> bool:
    """日曆快取的財報日是否落在今日起 14 日內；任何例外視為否。"""
    try:
        from database.calendar_cache import get_cached_earnings

        earnings = get_cached_earnings(symbol)
        if earnings and earnings.get("earnings_date"):
            today_dt = datetime.now().date()
            earn_date = datetime.strptime(
                earnings["earnings_date"][:10], "%Y-%m-%d"
            ).date()
            return today_dt <= earn_date <= today_dt + timedelta(days=14)
    except Exception:
        pass
    return False


def _parse_poly_bullish_pct(summary: Any) -> Optional[float]:
    """自 `calculate_polymarket_weighted_odds()` 的標籤字串解析加權看多機率 (0~100)。"""
    if not summary:
        return None
    m = _POLY_PCT_PATTERN.search(str(summary))
    if m is None:
        return None
    try:
        val = float(m.group(1))
    except ValueError:
        return None
    return val if 0.0 <= val <= 100.0 else None


def _format_psq_freshness(
    bar_date: Any, is_live: bool, fetched_at: Any
) -> Optional[str]:
    """擠壓欄位的資料時間行：計算所用的最後一根日線＋日線抓取時刻 (ET)。

    盤中最後一根是今日仍在成型的 K 棒（數值會隨盤中變動），須與已收盤定案的
    K 棒區分；兩項資訊皆缺時回傳 None，不顯示該行。
    """
    parts: List[str] = []
    if bar_date is not None and hasattr(bar_date, "isoformat"):
        bar_str = bar_date.isoformat()
        parts.append(
            f"日線 {bar_str}（盤中成型中）" if is_live else f"日線 {bar_str} 收盤"
        )
    if isinstance(fetched_at, datetime):
        parts.append(f"抓取於 {fetched_at.strftime('%m/%d %H:%M')} ET")
    if not parts:
        return None
    return " 🕒 資料時間: " + " │ ".join(parts)


# ---------------------------------------------------------------------------
# /x 奧卡姆版面：具名常數（PRE_CALIBRATION／僅呈現）
# ---------------------------------------------------------------------------
# 個別 HVN／LVN 距現價超過此 % 即視為射程外（再與 7 日 1σ 區間交叉）。
HVN_LVN_MAX_DIST_PCT: float = 15.0  # PRE_CALIBRATION／僅呈現
# 7 日 1σ 區間旁標註「集中波動風險」的關鍵事件窗（小時）。
EM_EVENT_WINDOW_HOURS: float = 168.0  # PRE_CALIBRATION／僅呈現
# OI PCR 分類：< 此值偏多、> OI_PCR_DEFENSE_MIN 防禦，其餘中性。
OI_PCR_BULL_MAX: float = 0.90  # PRE_CALIBRATION／僅呈現
OI_PCR_DEFENSE_MIN: float = 1.20  # PRE_CALIBRATION／僅呈現
# 期權買賣點差超過此 % 時加註流動性警示。
SPREAD_WARN_RATIO: float = 15.0  # PRE_CALIBRATION／僅呈現
# iv_metrics.py 對快取／HV 代理 IV 套用的事件加載倍數（顯示端還原用，須與引擎同值）。
_HARD_ZERO_REASON_KEYS: tuple[str, ...] = ("禁用", "fail-closed", "暫停")
# 收合行（口數 > 0）須附上的硬警告
_HARD_WARNING_KEYS: tuple[str, ...] = _HARD_ZERO_REASON_KEYS + (
    "持倉讀取失敗",
    "無擔保上限",
)
_EVENT_LOADING_FACTOR: float = 1.4  # 對齊 iv_metrics 的事件加載；僅供顯示端 ÷ 還原
# GEX 快照現價與即時價偏離達此 % 才顯示 ⏱ 漂移行（PRE_CALIBRATION／僅呈現）。
_SNAPSHOT_DRIFT_MIN_PCT: float = 1.0
# 無日線 ATR 可比較時，漂移超過此 % 即標「牆位僅供參考」（PRE_CALIBRATION／僅呈現）。
_SNAPSHOT_DRIFT_ATR_FALLBACK_PCT: float = 5.0
# 極端高波／低波時框建議的門檻（PRE_CALIBRATION／僅呈現）。
_HIGH_VOL_IVR: float = 50.0
_HIGH_VOL_STRADDLE_IV_PCT: float = 80.0
_LOW_VOL_IVR: float = 30.0
_LOW_VOL_ABS_MOMENTUM: float = 0.5
# IVR 達此值於 IV 行加註「極高」（PRE_CALIBRATION／僅呈現）。
_IVR_EXTREME: float = 90.0
# 容許誤差：兩個價位視為同一點的絕對差。
_PRICE_EPS: float = 0.005

_GEX_BASE_NAME: str = "🧲 GEX 結構與體制"
_FOLD_FIELD_NAME: str = "ℹ️ 盤前／無效欄位已折疊"
_EMOJI_PREFIX_RE = re.compile(r"^[^\w一-鿿]+")


@dataclass
class _GexView:
    """GEX 欄位渲染結果與供 Kelly／擠壓使用的外層狀態。"""

    name: str = ""
    lines: List[str] = field(default_factory=list)
    rendered: bool = False
    missing: bool = False
    put_wall_weak: Optional[bool] = None
    local_short_gamma: Optional[bool] = None
    neg_gamma_hint: bool = False
    call_wall_hug: Optional[float] = None
    call_wall_px: Optional[float] = None
    gamma_flip: Optional[float] = None
    fold_items: List[str] = field(default_factory=list)


def _daily_atr(data: Dict[str, Any]) -> Optional[float]:
    """日線 ATR：先 atr_14 後 atr_1d，排除 0.01 佔位值；皆無回 None。"""
    for key in ("atr_14", "atr_1d"):
        val = _to_float(data.get(key), 0.0)
        if is_valid_daily_atr(val):
            return val
    return None


def _parse_profile(gex_prof: Dict[Any, Any]) -> Dict[float, float]:
    """履約價鍵一律正規化為 float；同價多鍵優先序：str(float) 鍵 > float 物件鍵 > 其他。"""
    by_strike: Dict[float, float] = {}
    rank_by_strike: Dict[float, int] = {}
    for k in gex_prof.keys():
        try:
            f = float(k)
            if not math.isfinite(f):
                continue
        except (ValueError, TypeError):
            continue
        rank = 0 if k == str(f) else (1 if k == f else 2)
        if f not in rank_by_strike or rank < rank_by_strike[f]:
            rank_by_strike[f] = rank
            by_strike[f] = _to_float(gex_prof[k], 0.0)
    return by_strike


def _resolve_15m_bar(
    data: Dict[str, Any], today_ny: date
) -> tuple[Optional[float], Optional[float], Optional[float]]:
    """最新已收盤 15m K 棒的 (開, 收, 有效量比)。

    量比優先採同時段量比；凍結／合併 K 棒與前一交易日 K 棒的量比一律視為無效（None）。
    """
    bar_15m = data.get("bar_15m")
    has_explicit = any(
        data.get(k) is not None
        for k in ("volume_15m", "close_15m", "open_15m", "rvol_15m")
    )
    if bar_15m is None and not has_explicit and "bar_15m" not in data:
        return None, None, None
    o_15m: Optional[float] = None
    c_15m: Optional[float] = None
    vol_15m: Optional[float] = None
    sma20_15m: Optional[float] = None
    if bar_15m is not None:
        if hasattr(bar_15m, "open"):
            o_15m = _to_float_or_none(getattr(bar_15m, "open", None))
            c_15m = _to_float_or_none(getattr(bar_15m, "close", None))
            vol_15m = _to_float_or_none(getattr(bar_15m, "volume", None))
            sma20_15m = _to_float_or_none(getattr(bar_15m, "avg_volume", None))
        elif isinstance(bar_15m, dict):
            o_15m = _to_float_or_none(bar_15m.get("open"))
            c_15m = _to_float_or_none(bar_15m.get("close"))
            vol_15m = _to_float_or_none(bar_15m.get("volume"))
            sma20_15m = _to_float_or_none(
                bar_15m.get("avg_volume", bar_15m.get("volume_15m_sma20"))
            )
    if o_15m is None:
        o_15m = _to_float_or_none(data.get("open_15m"))
    if c_15m is None:
        c_15m = _to_float_or_none(data.get("close_15m"))
    if vol_15m is None:
        vol_15m = _to_float_or_none(data.get("volume_15m"))
    if sma20_15m is None:
        sma20_15m = _to_float_or_none(
            data.get("volume_15m_sma20", data.get("avg_volume_15m"))
        )
    raw_notes = data.get("bar_15m_notes")
    has_notes = isinstance(raw_notes, list) and bool(raw_notes)
    rvol_raw = _to_float_or_none(data.get("rvol_15m"))
    rvol_val: Optional[float]
    if has_notes:
        rvol_val = None
    elif rvol_raw is not None and sma20_15m is not None and sma20_15m > 0:
        rvol_val = rvol_raw
    elif vol_15m is not None and sma20_15m is not None and sma20_15m > 0:
        rvol_val = vol_15m / sma20_15m
    else:
        rvol_val = None
    rvol_tod = (
        _to_float_or_none(data.get("rvol_15m_tod")) if rvol_val is not None else None
    )
    rvol_eff = rvol_tod if rvol_tod is not None else rvol_val
    bar_time = data.get("bar_15m_time")
    if (
        rvol_val is not None
        and isinstance(bar_time, datetime)
        and bar_time.date() != today_ny
    ):
        rvol_eff = None  # 前一交易日 K 棒的量比不是即時量比
    return o_15m, c_15m, rvol_eff


def _snapshot_drift_line(
    gex_data: Dict[str, Any], data: Dict[str, Any], spot: float
) -> Optional[str]:
    """快取 GEX 的快照現價 → 即時價漂移行（僅呈現，不影響任何閘門）。"""
    snap_spot = _to_float(gex_data.get("spot"), 0.0)
    if snap_spot <= 0 or spot <= 0:
        return None
    drift_pct = signed_pct(spot, snap_spot)
    if drift_pct is None or abs(drift_pct) < _SNAPSHOT_DRIFT_MIN_PCT:
        return None
    atr_pct = _SNAPSHOT_DRIFT_ATR_FALLBACK_PCT
    atr = _daily_atr(data)
    if atr is not None:
        atr_pct = abs(signed_pct(spot + atr, spot) or atr_pct)
    line = f" ⏱ 快照現價 ${snap_spot:.2f} → 即時 ${spot:.2f}（{drift_pct:+.1f}%）"
    if abs(drift_pct) > atr_pct:
        line += "，牆位僅供參考"
    return line


_GAP_KIND_TEXT: tuple[tuple[str, str], ...] = (
    ("cooldown", "限流冷卻"),
    ("queue_full", "佇列已滿"),
    ("timeout", "排隊逾時"),
    ("busy", "節點忙碌"),
)


def _fetch_gap_fold_items(gaps: Any) -> List[str]:
    """抓取缺口 → 折疊列項目：「{原因}：{代號·代號}」，依固定原因順序；僅呈現。"""
    if not isinstance(gaps, dict) or not gaps:
        return []
    out: List[str] = []
    for kind, text in _GAP_KIND_TEXT:
        names = [str(k) for k, v in gaps.items() if v == kind]
        if names:
            out.append(f"{text}：{'·'.join(names)}")
    return out


# 缺口代號 → 折疊列上指向同一資料的項目名稱（避免重複列名）
_GAP_FOLD_COVERS: dict[str, tuple[str, ...]] = {
    "VWAP": ("15m 量比",),
    "15m K": ("15m 量比",),
    "IV": ("期限結構", "市場 IV"),
    "PCR": ("Vol PCR",),
    "UOA": ("UOA",),
    "日線": ("動能矩陣",),
}


def _gap_covered_fold_items(gaps: Any) -> set[str]:
    """已列於抓取缺口列的資料所對應的折疊項目名稱。"""
    if not isinstance(gaps, dict):
        return set()
    shown = {kind for kind, _ in _GAP_KIND_TEXT}
    return {
        item
        for token, kind in gaps.items()
        if kind in shown
        for item in _GAP_FOLD_COVERS.get(str(token), ())
    }


def _snapshot_age_suffix(item: Mapping[str, Any]) -> str:
    """痛點列來自快照時的年齡後綴；沒有 snapshot_age_s 鍵（即時列）回空字串。"""
    if "snapshot_age_s" not in item:
        return ""
    age = _to_float_or_none(item.get("snapshot_age_s"))
    if age is None:
        return "(快照)"
    if age < 3600:
        return f"(快照{max(1, round(age / 60))}m)"
    return f"(快照{max(1, round(age / 3600))}h)"


def _pain_items(data: Dict[str, Any], now_ny: datetime) -> List[tuple[str, float]]:
    """(標籤, 痛點價)：最近一檔週選＋最近一檔月線；清單缺席時退回頭條 Max Pain。"""
    mps = data.get("month_max_pains")
    if not isinstance(mps, list) or not mps:
        headline = _to_float_or_none(data.get("max_pain"))
        expiry = data.get("max_pain_expiry")
        if headline is not None and headline > 0 and expiry:
            mps = [{"expiry": str(expiry), "max_pain": headline}]
        else:
            return []
    weekly, monthly = nearest_weekly_and_monthly(mps, now_ny)
    out: List[tuple[str, float]] = []
    for item in (weekly, monthly):
        if item is not None:
            label = pain_label(item) + _snapshot_age_suffix(item)
            out.append((label, float(item.get("max_pain") or 0.0)))
    return out


def _build_gex_view(
    data: Dict[str, Any],
    symbol: str,
    spot: float,
    now_ny: datetime,
    cb_triggered: bool,
    intraday: bool = False,
) -> _GexView:
    """🧲 GEX 結構與體制欄位；例外時回空 view（外層狀態一律還原為「未取得」）。"""
    gex_data = data.get("gex_profile_data")
    if not (
        isinstance(gex_data, dict)
        and isinstance(gex_data.get("gex_profile"), dict)
        and gex_data.get("gex_profile")
    ):
        return _GexView(
            name=_GEX_BASE_NAME,
            lines=["GEX 資料暫缺（期權鏈未刷新且無可用快照）"],
            rendered=True,
            missing=True,
        )
    view = _GexView()
    try:
        _fill_gex_view(
            view, data, gex_data, symbol, spot, now_ny, cb_triggered, intraday
        )
    except Exception as e:
        logger.debug(f"GEX Profile rendering skipped: {e}")
        return _GexView()
    return view


def _fill_gex_view(
    view: _GexView,
    data: Dict[str, Any],
    gex_data: Dict[str, Any],
    symbol: str,
    spot: float,
    now_ny: datetime,
    cb_triggered: bool,
    intraday: bool = False,
) -> None:
    gex_prof = gex_data["gex_profile"]
    prof = _parse_profile(gex_prof)
    strike_keys = sorted(prof)
    if not strike_keys:
        view.name = _GEX_BASE_NAME
        view.lines = ["GEX 資料暫缺（期權鏈未刷新且無可用快照）"]
        view.rendered = view.missing = True
        return
    eff = spot if spot > 0 else strike_keys[len(strike_keys) // 2]
    closest_idx = min(range(len(strike_keys)), key=lambda i: abs(strike_keys[i] - eff))
    display_strikes = strike_keys[max(0, closest_idx - 3) : closest_idx + 4]
    gex_putwall = gex_data.get("put_wall")
    has_putwall = False
    try:
        if gex_putwall and float(gex_putwall) > 0:
            has_putwall = True
    except (ValueError, TypeError):
        pass
    if all(abs(prof.get(k, 0.0)) == 0.0 for k in display_strikes) and has_putwall:
        view.name = _GEX_BASE_NAME
        putwall_text = f"靜態 PutWall ${_to_float(gex_putwall):.2f}"
        view.lines = [
            f" ⚠️ GEX 鏈暫無有效曝險｜{putwall_text}（沿用舊底牆）"
            if intraday
            else f" ⚠️ GEX 鏈盤前未刷新｜{putwall_text}（快取底牆）"
        ]
        view.rendered = True
        return

    atr_1d = _daily_atr(data)
    atr_15m = resolve_atr_15m(_to_float(data.get("atr_15m"), 0.0), atr_1d or 0.0)

    # --- PutWall：重錨、助跌／紙牆判定 ---
    put_wall_float = _to_float(gex_putwall, 0.0) if has_putwall else 0.0
    if eff > 0 and (
        not has_putwall
        or put_wall_float >= eff
        or math.isclose(put_wall_float, eff, abs_tol=1e-4)
    ):
        dyn_supp, _, _, _ = _scan_gex_walls(symbol, gex_data, spot=eff)
        if dyn_supp > 0:
            put_wall_float = dyn_supp
            has_putwall = True
    if has_putwall and 0 < eff < put_wall_float:
        view.neg_gamma_hint = True
    put_wall: Optional[float] = put_wall_float if has_putwall else None
    put_kind = ""
    if put_wall is not None:
        pw_net = prof.get(float(put_wall))
        if pw_net is not None:
            thin = thin_wall_threshold(gex_data.get("adv_dollar_20d"))
            if pw_net < 0:
                put_kind = "助跌"
            elif pw_net < thin:
                put_kind = "紙牆"
            view.put_wall_weak = bool(put_kind)

    # --- Gamma Flip（雜訊判定與濾噪值僅呈現，閘門不動）---
    flip_val = estimate_symbol_gamma_flip(gex_prof, eff)
    flip: Optional[float] = flip_val if flip_val > 0 else None
    view.gamma_flip = flip
    flip_noise = False
    flip_filtered: Optional[float] = None
    if flip is not None:
        filtered = estimate_material_gamma_flip(
            gex_prof, eff, GAMMA_FLIP_MATERIALITY_DISPLAY
        )
        flip_noise = bool(
            gamma_flip_noise_note(gamma_flip_materiality(gex_prof, eff), filtered)
        )
        flip_filtered = filtered if filtered > 0 else None

    # --- CallWall：重錨、深度驗證、真空、助漲、貼牆 ---
    tail_notes: List[str] = []
    gex_callwall = gex_data.get("call_wall")
    has_cw = False
    try:
        if gex_callwall and float(gex_callwall) > 0:
            has_cw = True
    except (ValueError, TypeError):
        pass
    cw_float = _to_float(gex_callwall, 0.0) if has_cw else 0.0
    cw_peak_pos = max((v for v in prof.values() if v > 0), default=None)
    cw_adv = gex_data.get("adv_dollar_20d")

    def _cw_depth_ok(k: float) -> bool:
        depth = prof.get(float(k))
        # 淨 GEX ≤ 0 的牆是另一類問題（助漲區），本驗證只攔「薄正牆」。
        if depth is not None and depth <= 0:
            return True
        return is_wall_depth_sufficient(depth, cw_peak_pos, cw_adv) is not False

    cw_edge_thin = False
    cw_all_invalid = False
    cw_rejected = 0.0
    if eff > 0:
        cw_edge_above = (
            has_cw and cw_float > eff and not math.isclose(cw_float, eff, abs_tol=1e-4)
        )
        cw_edge_thin = cw_edge_above and not _cw_depth_ok(cw_float)
        if (
            not has_cw
            or cw_float <= eff
            or math.isclose(cw_float, eff, abs_tol=1e-4)
            or cw_edge_thin
        ):
            dyn_res, _ = _scan_resistance_wall_above_spot(symbol, gex_data, eff)
            if dyn_res > 0 and _cw_depth_ok(dyn_res):
                cw_float = dyn_res
                has_cw = True
                cw_edge_thin = False
            else:
                if dyn_res > 0:
                    cw_rejected = dyn_res
                cw_all_invalid = cw_edge_thin or cw_rejected > 0
                if not has_cw and cw_rejected > 0:
                    has_cw = True
                    cw_float = cw_rejected
                    cw_all_invalid = True
    call_vacuum = cw_all_invalid or (
        has_cw
        and eff > 0
        and cw_float < eff
        and not math.isclose(cw_float, eff, abs_tol=1e-4)
    )
    call_wall: Optional[float] = None
    call_kind = ""
    call_hug = False
    if call_vacuum:
        tail_notes.append("上方無正 Gamma 牆")
    elif has_cw and eff > 0:
        cw_net = prof.get(float(cw_float))
        neg_net = cw_net is not None and cw_net < 0
        dist_pct = signed_pct(cw_float, eff)
        if not neg_net:
            view.call_wall_px = cw_float
        elif flip is not None and flip > eff:
            view.call_wall_px = flip
        band_pct = max(
            (signed_pct(eff + atr_15m, eff) or 0.0) if atr_15m > 0 else 0.0,
            _CALLWALL_HUG_MIN_PCT,
        )
        if (
            not neg_net
            and dist_pct is not None
            and (dist_pct >= 0 or math.isclose(dist_pct, 0.0, abs_tol=1e-4))
            and dist_pct < band_pct
        ):
            call_hug = True
            view.call_wall_hug = max(dist_pct, 0.0)
        call_wall = cw_float
        call_kind = "助漲" if neg_net else ""

    # --- 淨 GEX 與局部體制 ---
    net_gex = _to_float_or_none(gex_data.get("net_gex"))
    if net_gex is not None and net_gex < 0:
        view.neg_gamma_hint = True
    local_regime = analyze_local_gamma_regime(gex_prof, eff)
    if local_regime is not None:
        view.local_short_gamma = bool(local_regime.is_short_gamma)
        if local_regime.is_short_gamma:
            view.neg_gamma_hint = True

    # --- 釘住目標：ATR₁D 內最大正 GEX；無則不推薦（折疊列說明）---
    magnet = find_pin_magnet(prof, eff, atr_1d)
    if magnet is None:
        view.fold_items.append(
            "釘住目標 (ATR₁D 缺)"
            if atr_1d is None
            else "釘住目標 (±1×ATR₁D 內無正 GEX)"
        )

    # --- 體制結論尾註 ---
    if _settlement_shift_overlay(data.get("month_max_pains"), eff):
        tail_notes.append("結算後重心轉移")

    rows = render_gex_rows(
        prof,
        eff,
        call_wall=call_wall,
        call_wall_kind=call_kind,
        call_wall_hug=call_hug,
        put_wall=put_wall,
        put_wall_kind=put_kind,
        magnet=magnet,
        flip=flip,
        flip_noise=flip_noise,
        flip_filtered=flip_filtered,
        atr_15m=atr_15m if atr_15m > 0 else None,
        atr_1d=atr_1d,
    )
    conclusion = render_regime_conclusion(
        net_gex=net_gex,
        magnet=magnet,
        call_wall=call_wall,
        call_wall_kind=call_kind,
        pains=_pain_items(data, now_ny),
        spot=eff,
        tail_notes=tail_notes,
    )
    lines: List[str] = []
    if gex_data.get("_is_stale_cache"):
        drift = _snapshot_drift_line(gex_data, data, spot)
        if drift:
            lines.append(drift)
    lines.extend(rows)
    lines.append(conclusion)
    view.name = render_gex_field_name(net_gex)
    view.lines = lines
    view.rendered = True


def _iv_display(iv_data: Any, iv_source: Optional[str]) -> tuple[Optional[float], bool]:
    """(顯示用市場 IV 小數, 是否為事件加載後值)；IV 不可得回 (None, False)。"""

    def attr(name: str) -> Any:
        if isinstance(iv_data, dict):
            return iv_data.get(name)
        return getattr(iv_data, name, None)

    cur = _to_float_or_none(attr("current_iv"))
    if iv_source == "UNAVAILABLE" or cur is None or cur <= 0:
        return None, False
    loaded = bool(attr("event_loading_applied"))
    return (cur / _EVENT_LOADING_FACTOR if loaded else cur), loaded


def _clean_catalysts(catalysts: Any) -> List[Any]:
    """事件清單防呆：tte_hours 為字串／非有限值的事件無法判距離，一律略過。"""
    out: List[Any] = []
    for cat in catalysts or []:
        tte = getattr(cat, "tte_hours", None)
        if tte is None:
            out.append(cat)
            continue
        if isinstance(tte, bool) or not isinstance(tte, (int, float)):
            continue
        if math.isfinite(tte):
            out.append(cat)
    return out


def _strip_reason(reason: str) -> str:
    """去掉理由開頭的 emoji 與「多頭前提不成立：」前綴。"""
    text = _EMOJI_PREFIX_RE.sub("", reason.strip())
    for prefix in ("多頭前提不成立：", "多頭前提不成立:"):
        if text.startswith(prefix):
            text = text[len(prefix) :]
    return text.strip()


def create_tactical_symbol_embed(data: Dict[str, Any]) -> discord.Embed:
    """
    建構標的深度分析 (Tactical Deep-Dive) Embed（奧卡姆版面）。

    🚦 判定為唯一決策出口；報價與波動、GEX 圖文合一、動能壓縮、執行與風控條件展開；
    無效／盤前欄位收進 ℹ️ 折疊列。全表價差統一為 (target−spot)/spot 並帶號，現價只有
    一個來源（quote c，缺則 GEX 快照現價）。所有推薦皆由當下數據即時算出。
    """
    import market_time as _mt_embed

    _ny_tz = _mt_embed.ny_tz

    symbol = data.get("symbol", "UNKNOWN")
    now_ny = datetime.now(_ny_tz)
    today_ny = now_ny.date()
    phase = _session_phase(now_ny)
    intraday = phase == "盤中"
    # ℹ️ 折疊列各項（依規格順序在最後組裝）
    fold_levels: List[str] = []
    fold_iv = False
    fold_em = False
    fold_mom = False

    # ------------------------------------------------------------------ 資料前處理
    iv_data = data.get("iv_data")

    def _iv_attr(name: str, default: Any = None) -> Any:
        if iv_data is None:
            return default
        if isinstance(iv_data, dict):
            return iv_data.get(name, default)
        return getattr(iv_data, name, default)

    is_premarket = bool(_iv_attr("is_premarket", False))
    iv_source = _iv_attr("iv_source")
    current_iv_num = _to_float_or_none(_iv_attr("current_iv"))
    if (
        iv_source is None
        and is_premarket
        and current_iv_num is not None
        and current_iv_num > 0.0
    ):
        iv_source = "STORED_IV"
    # skew_percentile is None 刻意不計入 is_degraded：分位需 20 筆樣本，樣本不足是
    # 設計上的 fail-safe，不代表本次抓取退化；只有 IV 整體抓取失敗才算降級。
    is_degraded = iv_source == "UNAVAILABLE" or current_iv_num is None

    quote = data.get("quote") or {}
    c_val = _to_float(
        quote.get("c") if quote.get("c") is not None else data.get("price")
    )
    dp_val = _to_float(quote.get("dp"))
    has_quote = _to_float(quote.get("c")) > 0.0

    raw_gex = data.get("gex_profile_data")
    gex_dict: Dict[str, Any] = raw_gex if isinstance(raw_gex, dict) else {}
    # 統一現價：全表所有 % 的分母（現價只有一個來源）
    spot = c_val if c_val > 0.0 else _to_float(gex_dict.get("spot"), 0.0)
    # 無即時報價時的分母標籤：data["price"] 是最後一根日線 K 的收盤（盤前＝前日、
    # 盤中＝今日未收完、盤後／休市＝最近交易日）；只剩 GEX 快照現價時據實標示
    daily_label = {"盤前": "前日收盤價", "盤中": "日線最新價"}.get(phase, "日線收盤價")
    fallback_label = daily_label if c_val > 0.0 else "快照現價"
    if spot <= 0.0:
        spot = _to_float(data.get("price"), 0.0)
        fallback_label = daily_label

    skew_val = _to_float_or_none(data.get("skew"))
    skew_percentile = _to_float_or_none(data.get("skew_percentile"))
    raw_pcr = data.get("pcr")
    pcr_dict: Dict[str, Any] = raw_pcr if isinstance(raw_pcr, dict) else {}
    pcr_for_div = _to_float_or_none(pcr_dict.get("volume_pcr", pcr_dict.get("pcr")))
    ivr_num = _to_float_or_none(data.get("iv_rank"))
    if ivr_num is None:
        ivr_num = _to_float_or_none(_iv_attr("iv_rank"))
    hist_cnt = int(_to_float(_iv_attr("iv_history_count", 0), 0.0))
    hist_req = int(_to_float(_iv_attr("iv_history_required", 60), 60.0))
    ivr_accumulating = ivr_num is None and 0 < hist_cnt < hist_req

    # 高 Skew 豁免（SSOT）與優先追蹤條件
    cb_triggered = bool(data.get("circuit_breaker_triggered", False))
    gex_view = _build_gex_view(
        data, symbol, spot, now_ny, cb_triggered, intraday=intraday
    )
    gex_metrics_raw = data.get("gex_metrics")
    gex_for_exempt: Dict[str, Any] = (
        gex_dict
        if gex_dict
        else (gex_metrics_raw if isinstance(gex_metrics_raw, dict) else {})
    )
    sq_eval = data.get("squeeze_eval")
    raw_matrix = getattr(sq_eval, "matrix", None)
    matrix: Optional[Mapping[str, Any]] = (
        raw_matrix if isinstance(raw_matrix, Mapping) else None
    )
    sq_res = getattr(sq_eval, "result", None)

    def _tf_mom(tf_name: str) -> tuple[Optional[float], Optional[str]]:
        if matrix is None:
            return None, None
        st = matrix.get(tf_name)
        if st is None:
            return None, None
        if isinstance(st, Mapping):
            color_raw = st.get("momentum_color")
            return _to_float_or_none(st.get("momentum_value")), (
                str(color_raw) if color_raw is not None else None
            )
        color_raw = getattr(st, "momentum_color", None)
        return _to_float_or_none(getattr(st, "momentum_value", None)), (
            str(color_raw) if color_raw is not None else None
        )

    w_momentum, _ = _tf_mom("W")
    d3_momentum, _ = _tf_mom("3D")
    m15_momentum, m15_color = _tf_mom("15m")

    raw_gamma_flip = gex_view.gamma_flip
    if raw_gamma_flip is None:
        cand_flip = _to_float_or_none(
            gex_for_exempt.get("gamma_flip")
            if gex_for_exempt.get("gamma_flip") is not None
            else data.get("gamma_flip")
        )
        if cand_flip is not None and cand_flip > 0.0:
            raw_gamma_flip = cand_flip
    gamma_flip: Optional[float] = (
        raw_gamma_flip
        if (raw_gamma_flip is not None and raw_gamma_flip > 0.0)
        else None
    )

    psq_for_exempt = data.get("psq_result")
    if hasattr(psq_for_exempt, "momentum_value"):
        psq_mom: Optional[float] = _to_float_or_none(
            getattr(psq_for_exempt, "momentum_value", None)
        )
    elif isinstance(psq_for_exempt, dict):
        psq_mom = _to_float_or_none(
            psq_for_exempt.get("momentum", psq_for_exempt.get("momentum_value"))
        )
    else:
        psq_mom = None
    sqz_mom_exempt = _to_float_or_none(
        data.get("sqz_momentum")
        if data.get("sqz_momentum") is not None
        else (
            data.get("squeeze_momentum")
            if data.get("squeeze_momentum") is not None
            else psq_mom
        )
    )
    net_gex_exempt = _to_float_or_none(
        data.get("net_gex")
        if data.get("net_gex") is not None
        else gex_for_exempt.get("net_gex")
    )
    cw_exempt = _to_float_or_none(
        data.get("call_wall")
        if data.get("call_wall") is not None
        else gex_for_exempt.get("call_wall")
    )
    top_prev_cw = _to_float_or_none(data.get("previous_call_wall"))
    prev_cw_exempt = (
        top_prev_cw
        if top_prev_cw is not None and top_prev_cw > 0.0
        else _to_float_or_none(gex_for_exempt.get("previous_call_wall"))
    )
    sqz_expanding = data.get("is_sqz_expanding")
    is_skew_exempt = is_long_gamma_sqz_callwall_exempt(
        net_gex_exempt,
        sqz_mom_exempt,
        call_wall=cw_exempt,
        previous_call_wall=prev_cw_exempt,
        call_wall_reanchored_up=bool(
            data.get("call_wall_reanchored_up")
            or gex_for_exempt.get("call_wall_reanchored_up")
        ),
        is_sqz_expanding=sqz_expanding if isinstance(sqz_expanding, bool) else None,
        spot=spot if spot > 0.0 else None,
        gamma_flip=gamma_flip,
        w_momentum=w_momentum,
        d3_momentum=d3_momentum,
        m15_momentum=m15_momentum,
        m15_color=m15_color,
    )
    # 週選主導（edge 有提供 DTE 拆分才判定）：盤中取消 Skew 豁免與優先追蹤
    weekly_share = short_dte_gex_share(
        gex_dict.get("net_gex_dte_le2"), gex_dict.get("net_gex_dte_gt2")
    )
    if intraday and weekly_share is not None and is_weekly_dominated(weekly_share):
        is_skew_exempt = False
        if gex_view.rendered:
            gex_view.lines.append(
                f"{BADGE_WEEKLY_DOMINATED} 佔比 {weekly_share * 100:.0f}%"
            )
    raw_macro = data.get("macro_state")
    macro_state = raw_macro if isinstance(raw_macro, MacroState) else UNKNOWN_MACRO
    priority_basis: Optional[str] = None
    if is_skew_exempt and macro_allows_priority(macro_state):
        priority_basis = "Skew 豁免＋大盤體制 A"
        if net_gex_exempt is not None and net_gex_exempt > 0:
            priority_basis += "＋正 Gamma"

    # 結構性背離（僅決定情緒行是否加註；盤前 PCR=0.0 不觸發）
    is_structural_divergence = False
    if skew_percentile is not None and pcr_for_div is not None:
        if (
            not is_skew_exempt
            and skew_percentile > SKEW_DIVERGENCE_HIGH_PERCENTILE
            and 0.0 < pcr_for_div < _PCR_DIVERGENCE_LOW
        ):
            is_structural_divergence = True
        elif skew_percentile < SKEW_DIVERGENCE_LOW_PERCENTILE and pcr_for_div > 1.5:
            is_structural_divergence = True
        elif (
            not is_skew_exempt
            and dp_val > 0.0
            and skew_percentile > SKEW_HIGH_DEFENSE_PERCENTILE
        ):
            is_structural_divergence = True
        elif dp_val < -3.0 and ivr_num is not None and ivr_num < 15.0:
            is_structural_divergence = True

    catalysts = _clean_catalysts(data.get("catalysts"))

    # 賣 Put 禁令（#387）：讀原始 GEX（不用重錨後的 PutWall），缺值 fail-closed
    put_block = evaluate_sell_put_block(
        gex=data.get("gex_profile_data"),
        spot=spot,
        ivr=ivr_num,
        earnings_within_window=_iv_has_earnings_event(iv_data)
        or _cached_earnings_within_14d(symbol),
    )

    # 盤前／盤後 Vol PCR 視為封盤（None）；0 亦視為缺失
    vol_pcr_raw = _to_float_or_none(pcr_dict.get("volume_pcr"))
    vol_pcr_valid: Optional[float] = (
        vol_pcr_raw
        if (intraday and vol_pcr_raw is not None and vol_pcr_raw > 0)
        else None
    )

    vwap = _to_float_or_none(data.get("session_vwap"))
    vwap_date = data.get("session_vwap_date")
    intraday_vwap: Optional[float] = (
        vwap
        if (
            intraday
            and vwap is not None
            and vwap > 0.0
            and (vwap_date is None or vwap_date == today_ny)
        )
        else None
    )
    sq_status = str(getattr(sq_res, "status", "") or "") if sq_res is not None else ""
    sq_stop_val = (
        _to_float_or_none(getattr(sq_res, "stop", None)) if sq_res is not None else None
    )
    squeeze_stop_pct: Optional[float] = (
        (spot - sq_stop_val) / spot * 100.0
        if (
            sq_status in ("ENTRY", "VETOED")
            and sq_stop_val is not None
            and spot > 0.0
            and 0.0 < sq_stop_val < spot
        )
        else None
    )

    # ------------------------------------------------------------------ 通道路由
    # VWAP 路徑：盤中用當日 VWAP；盤外僅在日期可知時沿用最近常規時段 VWAP
    route_vwap: Optional[float] = intraday_vwap
    if not intraday and vwap is not None and vwap > 0.0 and vwap_date is not None:
        route_vwap = vwap
    atr_15m_route = _to_float_or_none(data.get("atr_15m"))
    channel_route = build_channel_route(
        macro=macro_state,
        spot=spot,
        gamma_flip=gamma_flip,
        net_gex=net_gex_exempt,
        profile=gex_dict.get("gex_profile"),
        # 僅真實 15m ATR；不用日線折算備援
        atr_15m=atr_15m_route,
        atr_1d=_daily_atr(data),
        call_wall=_to_float_or_none(gex_dict.get("call_wall")),
        put_wall=_to_float_or_none(gex_dict.get("put_wall")),
        sto_records=data.get("sto_cap_records") or (),
        sto_records_ok=data.get("sto_cap_records_ok", True) is not False,
        today=today_ny,
        matrix=matrix,
        session_vwap=route_vwap,
        pin_noise=data.get("pin_noise"),
        # 通道閘門只讀進場到期日（DTE ≥ 5）的痛點，不讀面板頭條；缺值由路由端視為缺失
        max_pain=_to_float_or_none(data.get("entry_max_pain")),
        max_pain_degraded=bool(data.get("entry_max_pain_degraded")),
        max_pain_breaker=bool(data.get("entry_max_pain_breaker")),
        max_pain_breaker_pct=_to_float_or_none(data.get("entry_max_pain_breaker_pct")),
        max_pain_expiry=data.get("entry_max_pain_expiry"),
        low_20d=_to_float_or_none(data.get("low_20d")),
        ch4_active_ticker=data.get("ch4_active_ticker"),
    )
    data["x_channel_route"] = channel_route
    if channel_route is not None:
        data["x_channel_route_lines"] = list(channel_route.detail_lines)
        # 有路由時擠壓欄位改用通道停損與寬度上限重算（不沿用日線結構停損）
        if isinstance(sq_eval, SqueezeEvaluation) and sq_res is not None:
            sq_res = apply_channel_stop(
                sq_eval,
                stop=channel_route.stop_price,
                max_stop_width_pct=channel_route.stop_cap_pct,
                spot=spot,
            ).result
    else:
        mdd_note = mdd_unknown_note(macro_state, data.get("macro_mdd_known"))
        data["x_channel_route_lines"] = [mdd_note] if mdd_note else None

    gex_data_ts = _to_float(gex_dict.get("_data_ts"), 0.0)
    degraded_reasons = data_fail_closed_reasons(
        intraday=intraday,
        gex_stale=bool(gex_dict.get("_is_stale_cache", False)),
        # 盤中整包缺失同樣視為降級（缺資料不等於新鮮）
        gex_missing=bool(intraday and gex_view.missing),
        gex_age_seconds=(now_ny.timestamp() - gex_data_ts if gex_data_ts > 0 else None),
        uoa_missing=bool(data.get("uoa_fetch_failed")),
        uoa_age_seconds=_to_float_or_none(data.get("uoa_age_seconds")),
        mp_degraded=bool(data.get("max_pain_degraded")),
        matrix=matrix,
    )

    # ------------------------------------------------------------------ 🚦 閘門與標題
    verdict = evaluate_track_gate(
        TrackGateInput(
            matrix=matrix,
            squeeze_reason=getattr(sq_res, "reason", None),
            catalysts=catalysts,
            gex_stale=bool(gex_dict.get("_is_stale_cache", False)),
            iv_source=iv_source,
            iv_rank=ivr_num,
            iv_history_count=hist_cnt,
            iv_history_required=hist_req,
            volume_pcr=vol_pcr_valid,
            priority_basis=priority_basis,
            spot=spot if spot > 0.0 else None,
            net_gex=net_gex_exempt,
            gamma_flip=gamma_flip,
            session_vwap=intraday_vwap,
            intraday=intraday,
            uoa=data.get("uoa"),
            squeeze_stop_pct=squeeze_stop_pct,
            data_degraded_reasons=degraded_reasons,
            macro_override=macro_override_active(macro_state),
            macro_label=macro_state.label,
            sto_hard_cap=confirmed_cap_strike(
                data.get("sto_cap_records") or (), spot, as_of=today_ny
            ),
            channel_route=None if channel_route is None else channel_route.gate,
            ignore_option_cache=config.X_IGNORE_OPTION_CACHE,
        )
    )
    # 「🔐 進場檢核」頁籤沿用使用者在主面板看到的同一份判定，不另行重算
    data["track_gate_verdict"] = verdict
    title_parts: List[str] = []
    if phase != "盤中":
        title_parts.append(phase)
    if gex_dict.get("_is_stale_cache"):
        if gex_data_ts > 0:
            age_s = max(0.0, now_ny.timestamp() - gex_data_ts)
            if age_s < 3600:
                mins = max(1, round(age_s / 60))
                title_parts.append(f"GEX 舊快照 {mins}m")
            else:
                hours = max(1, round(age_s / 3600))
                title_parts.append(f"GEX 舊快照 {hours}h")
        else:
            title_parts.append("GEX 舊快照")
    elif gex_dict.get("_rth_locked") and gex_data_ts > 0:
        snap_at = datetime.fromtimestamp(gex_data_ts, _ny_tz)
        title_parts.append(f"RTH 快照 {snap_at:%H:%M}")
    if is_degraded:
        title_parts.append("數據降級")
    title_suffix = f" [{'｜'.join(title_parts)}]" if title_parts else ""
    embed = NexusEmbed(
        title=f"🌌 標的分析中心: {symbol}{title_suffix}",
        description=verdict.line(),
        color=discord.Color.dark_magenta(),
        timestamp=datetime.now(timezone.utc),
    )

    # ------------------------------------------------------------------ 💹 報價與波動
    atr_1d = _daily_atr(data)
    atr_15m_real = _to_float(data.get("atr_15m"), 0.0)
    bar_o, bar_c, rvol_effective = _resolve_15m_bar(data, today_ny)

    # IV／7 日 1σ 區間（先算：HVN／LVN 射程判定需要區間）
    iv_disp, loaded = _iv_display(iv_data, iv_source)
    em_lo: Optional[float] = None
    em_hi: Optional[float] = None
    iv_line: Optional[str] = None
    em_line: Optional[str] = None
    term_status = _iv_attr("iv_term_structure_status")
    term_ratio = _to_float_or_none(_iv_attr("term_structure_ratio"))
    term_ok = bool(term_status) and term_ratio is not None
    if iv_disp is None:
        fold_iv = True
    else:
        straddle_iv = _to_float_or_none(_iv_attr("straddle_implied_iv"))
        hv20 = _to_float_or_none(_iv_attr("hv_20"))
        has_straddle = straddle_iv is not None and straddle_iv > 0
        iv_notes: List[str] = []
        if hv20 and hv20 > 0:
            if has_straddle and straddle_iv is not None:
                iv_notes.append(f"跨式 IV/HV20 = {straddle_iv / hv20:.2f}x")
            elif iv_source != "HV_PROXY":
                iv_notes.append(f"IV/HV20 = {iv_disp / hv20:.2f}x")
        if loaded:
            iv_notes.append("不額外加載事件乘數")
        if ivr_num is not None:
            iv_notes.append(
                f"IVR {ivr_num:.0f}%" + (" 極高" if ivr_num >= _IVR_EXTREME else "")
            )
        if intraday and term_ok and term_ratio is not None:
            term_word = {"Contango": "正價差", "Backwardation": "逆價差"}.get(
                str(term_status), "持平"
            )
            iv_notes.append(f"{term_word} {term_ratio:.2f}")
        if iv_source == "HV_PROXY":
            iv_notes.append("HV 代理")
        iv_line = f"市場 IV: {iv_disp * 100:.1f}%" + (
            f"（{'｜'.join(iv_notes)}）" if iv_notes else ""
        )

        em_raw = _to_float_or_none(_iv_attr("expected_move_weekly"))
        em_ctx_raw = data.get("expected_move_context")
        em_ctx: Dict[str, Any] = em_ctx_raw if isinstance(em_ctx_raw, dict) else {}
        if em_raw is None or em_raw <= 0:
            fold_em = True
        else:
            em = (
                em_raw / _EVENT_LOADING_FACTOR
                if loaded and not has_straddle
                else em_raw
            )
            center = _to_float_or_none(em_ctx.get("reference_price"))
            if center is None or center <= 0:
                center = spot
            em_lo, em_hi = center - em, center + em
            notes = ""
            ev_names = [e.name for e in events_within(catalysts, EM_EVENT_WINDOW_HOURS)]
            if ev_names:
                notes += f"，近似值，含 {'/'.join(ev_names)}集中波動風險"
            if spot > 0 and abs(center - spot) > _PRICE_EPS:
                label = str(em_ctx.get("reference_label") or "")
                if label == "現價":
                    base_label = (
                        "盤前現價"
                        if phase == "盤前"
                        else ("夜盤現價" if phase == "夜盤" else "現價")
                    )
                else:
                    base_label = "前日收盤價"
                notes += f"，基準 {base_label} ${center:.2f}"
            em_line = f"7日 1σ 區間: ${em_lo:.2f} ~ ${em_hi:.2f} (±${em:.2f}{notes})"

    quote_rows: List[str] = []
    if has_quote:
        label = {
            "盤中": "現價",
            "盤後": "收盤價",
            "休市": "收盤價",
        }.get(phase, "")
        if phase == "盤前":
            t_val = _to_float(quote.get("t"))
            t_today = False
            if t_val > 0:
                try:
                    t_today = datetime.fromtimestamp(t_val, _ny_tz).date() == today_ny
                except (OverflowError, OSError, ValueError):
                    t_today = False
            label = "盤前現價" if t_today else "前日收盤價"
        elif phase == "夜盤":
            t_val = _to_float(quote.get("t"))
            t_in_session = False
            if t_val > 0:
                try:
                    quote_dt = datetime.fromtimestamp(t_val, _ny_tz)
                    t_in_session = _mt_embed.get_23x5_session_date(
                        quote_dt
                    ) == _mt_embed.get_23x5_session_date(now_ny)
                except (OverflowError, OSError, ValueError):
                    t_in_session = False
            label = "夜盤現價" if t_in_session else "前日收盤價"
        pc_val = _to_float(quote.get("pc"))
        chg = (
            signed_pct(c_val, pc_val)
            if pc_val > 0
            else (dp_val if quote.get("dp") is not None else None)
        )
        paren: List[str] = []
        if chg is not None:
            paren.append(
                f"{fmt_signed_pct(chg)} vs 前收 ${pc_val:.2f}"
                if pc_val > 0
                else fmt_signed_pct(chg)
            )
        h_q = _to_float(quote.get("h"))
        l_q = _to_float(quote.get("l"))
        if h_q > 0 and l_q > 0:
            range_word = _quote_range_label(quote.get("t"), now_ny).strip()
            paren.append(f"{range_word} ${l_q:.2f}–${h_q:.2f}")
        quote_rows.append(
            f"{label}: ${c_val:.2f}" + (f" ({'｜'.join(paren)})" if paren else "")
        )
    else:
        quote_rows.append(
            f"{fallback_label}: ${spot:.2f}（暫無即時報價）"
            if spot > 0
            else "現價: --（暫無即時報價）"
        )

    anchor_parts: List[str] = []
    if vwap is not None and vwap > 0 and spot > 0:
        vwap_name = (
            "前日 VWAP" if vwap_date is not None and vwap_date != today_ny else "VWAP"
        )
        anchor_parts.append(
            f"{vwap_name} ${vwap:.2f} ({fmt_signed_pct(signed_pct(vwap, spot))})"
        )
    if atr_1d is not None and spot > 0:
        atr_pct = signed_pct(spot + atr_1d, spot)
        anchor_parts.append(
            f"ATR₁D ${atr_1d:.2f}"
            + (f" ({atr_pct:.2f}%)" if atr_pct is not None else "")
        )
    if atr_15m_real > 0:
        anchor_parts.append(f"ATR₁₅ₘ ${atr_15m_real:.2f}")
    rvol_shown = intraday and rvol_effective is not None
    if rvol_shown and rvol_effective is not None:
        anchor_parts.append(f"15m 量比 {rvol_effective:.2f}x")
    vp_raw = data.get("volume_profile")
    vp: Dict[str, Any] = vp_raw if isinstance(vp_raw, dict) else {}
    level_state: Dict[str, str] = {}
    for key, name in (("hvn", "HVN"), ("lvn", "LVN")):
        lvl = _to_float_or_none(vp.get(key))
        if lvl is None or lvl <= 0 or spot <= 0:
            level_state[name] = "missing"
            continue
        pct = signed_pct(lvl, spot)
        in_pct = pct is not None and abs(pct) <= HVN_LVN_MAX_DIST_PCT
        in_em = em_lo is None or em_hi is None or (em_lo <= lvl <= em_hi)
        if in_pct and in_em:
            level_state[name] = "shown"
            anchor_parts.append(f"{name} ${lvl:.2f} ({fmt_signed_pct(pct)})")
        else:
            level_state[name] = "far"
    if level_state["HVN"] == "far" and level_state["LVN"] == "far":
        fold_levels.append(f"HVN/LVN (>{HVN_LVN_MAX_DIST_PCT:.0f}%遠)")
    elif level_state["HVN"] == "missing" and level_state["LVN"] == "missing":
        fold_levels.append("HVN/LVN")
    else:
        for name in ("HVN", "LVN"):
            if level_state[name] == "far":
                fold_levels.append(f"{name} (射程外)")
            elif level_state[name] == "missing":
                fold_levels.append(name)
    if anchor_parts:
        quote_rows.append(f"關鍵錨點: {'｜'.join(anchor_parts)}")
    if iv_line:
        quote_rows.append(iv_line)
    if em_line:
        quote_rows.append(em_line)
    quote_lines = ["```ansi"]
    for i, row in enumerate(quote_rows):
        quote_lines.append(f"{' └─' if i == len(quote_rows) - 1 else ' ├─'} {row}")
    quote_lines.append("```")
    _add_ansi_field_safely(embed, "💹 報價與波動 (Quote & Vol)", quote_lines)

    # ------------------------------------------------------------------ 🧲 GEX
    if gex_view.rendered:
        _add_ansi_field_safely(
            embed, gex_view.name, ["```ansi", *gex_view.lines, "```"]
        )

    # ------------------------------------------------------------------ 🌊 動能
    psq_raw = data.get("psq_result") or {}
    rsi_reentry = data.get("rsi_reentry")
    if rsi_reentry is None:
        rsi_reentry = getattr(sq_eval, "rsi_reentry", None)
    mom_rows = render_momentum_rows(
        matrix, d_bar_live=bool(data.get("psq_bar_is_live", False))
    )
    mom_notes: List[str] = []
    if psq_raw:
        if hasattr(psq_raw, "is_squeezing"):
            sqz_momentum = _to_float(getattr(psq_raw, "momentum_value", 0.0))
            sqz_vix_label = str(getattr(psq_raw, "vix_momentum_label", "NORMAL"))
        else:
            sqz_momentum = _to_float(
                psq_raw.get("momentum", psq_raw.get("momentum_value", 0.0))
            )
            sqz_vix_label = str(psq_raw.get("vix_momentum_label", "NORMAL"))
        if sqz_vix_label == "OVEREXTENDED_RISK":
            # 觸發條件是大盤 VIX < 15（psq_engine.py），不是個股 IV
            mom_notes.append(" ⚠️ VIX 標記: 大盤低波 (VIX<15) 過度延伸風險，謹慎追多")
        elif sqz_vix_label == "HIGH_CONVICTION_RECOVERY":
            mom_notes.append(" 🔥 VIX 標記: 高波動期高確信反彈訊號")
        # 時框建議：IV Rank 缺失時維持「未知」，不補 0 當低波；「極端高波」只認市場
        # 隱含 IV（跨式 IV，或 DTE>=5 的即時 IV），HV 代理／快取值不算。
        sqz_iv_pct: Optional[float] = None
        st_dte = _iv_attr("straddle_dte")
        if _to_float_or_none(_iv_attr("straddle_implied_iv")) is not None and (
            st_dte is None or int(st_dte) >= _EXTREME_VOL_MIN_DTE
        ):
            sqz_iv_pct = _to_float_or_none(_iv_attr("straddle_implied_iv"))
        elif iv_source == "LIVE_IV":
            live_dte = _iv_attr("current_iv_dte")
            if live_dte is not None and int(live_dte) >= _EXTREME_VOL_MIN_DTE:
                sqz_iv_pct = current_iv_num
        iv_val_num = sqz_iv_pct * 100 if sqz_iv_pct is not None else None
        high_vol_reasons: List[str] = []
        if ivr_num is not None and ivr_num > _HIGH_VOL_IVR:
            high_vol_reasons.append(f"IVR {ivr_num:.0f}%")
        if iv_val_num is not None and iv_val_num > _HIGH_VOL_STRADDLE_IV_PCT:
            high_vol_reasons.append(f"跨式 IV {iv_val_num:.0f}%")
        vol_note = ""
        if high_vol_reasons:
            k_for_note = data.get("kelly_sizing")
            k_warnings = [str(w) for w in (getattr(k_for_note, "warnings", None) or [])]
            if any("STO 禁用" in w for w in k_warnings):
                advice = "建議縮小部位（賣方策略目前受風控禁用）"
            elif _iv_has_earnings_event(iv_data) or (
                iv_source in ("STORED_IV", "HV_PROXY")
                and _cached_earnings_within_14d(symbol)
            ):
                # 財報前高 IV 是跳空風險而非可收租的權利金
                advice = "財報跳空風險，縮小部位勿賣方收租"
            elif verdict.iv_failed:
                advice = "建議縮小部位（停開新單腿期權）"
            elif put_block:
                advice = "建議縮小部位"
            else:
                advice = "建議縮小部位或使用期權賣方策略保護"
            unknown = "（IVR 累積中，無歷史分位）" if ivr_num is None else ""
            vol_note = (
                f"極端高波環境 ({' / '.join(high_vol_reasons)})，提防劇烈洗盤，"
                f"{advice}。{unknown}"
            )
        elif (
            ivr_num is not None
            and ivr_num < _LOW_VOL_IVR
            and abs(sqz_momentum) < _LOW_VOL_ABS_MOMENTUM
        ):
            vol_note = "低波期，建議以日K/4H為主，忽略30m雜訊"
        if vol_note:
            mom_notes.append(f" 💡 時框建議: {vol_note}")
    if rsi_reentry is not None:
        from market_analysis.rsi_reentry import (
            REENTRY_NO_DATA,
            REENTRY_NONE,
            format_rsi_reentry_line,
        )

        if getattr(rsi_reentry, "daily_reentry_state", REENTRY_NONE) not in (
            REENTRY_NONE,
            REENTRY_NO_DATA,
        ):
            rsi_line = format_rsi_reentry_line(rsi_reentry)
            if rsi_line:
                mom_notes.append(f" 📊 {rsi_line}")
    if mom_rows or mom_notes:
        _add_ansi_field_safely(
            embed,
            render_momentum_field_name(
                getattr(rsi_reentry, "weekly_rsi", None),
                short_term_weakness(matrix),
            ),
            ["```ansi", *mom_rows, *mom_notes, "```"],
        )
    fold_mom = not mom_rows

    # ------------------------------------------------------------------ 🛡️ 執行與風控
    risk_rows: List[tuple[str, List[str]]] = []

    # 情緒結構
    skew_txt = f"Skew {skew_val:.2f}%" if skew_val is not None else "Skew --%"
    skew_pct_txt = "(--%)"
    if skew_percentile is not None:
        skew_pct_txt = f"({skew_percentile:.0f}%)"
    elif skew_val is not None:
        samples = int(_to_float_or_none(data.get("skew_sample_size")) or 0)
        if samples >= _MIN_PERCENTILE_SAMPLES:
            # 筆數已達門檻仍無分位：跨日樣本不足
            skew_pct_txt = "(樣本累積中)"
        elif samples > 0:
            skew_pct_txt = f"(樣本 {samples}/{_MIN_PERCENTILE_SAMPLES})"
    oi_raw = pcr_dict.get("oi_pcr", pcr_dict.get("pcr")) if pcr_dict else None
    oi_val = _to_float_or_none(oi_raw)
    oi_cached_note = ""
    if oi_val is None or oi_val == 0.0:
        cached = _to_float_or_none(pcr_dict.get("oi_pcr_cached")) if pcr_dict else None
        if cached is not None and cached > 0:
            oi_val = cached
            oi_cached_note = "，快取"
            cached_age = _to_float_or_none(pcr_dict.get("oi_pcr_cached_age_seconds"))
            if cached_age is not None and cached_age >= 0:
                oi_cached_note += f" {max(1, round(cached_age / 3600))}h"
        else:
            oi_val = None
    if oi_val is None:
        oi_txt = "OI PCR --"
    else:
        state_word = (
            "偏多"
            if oi_val < OI_PCR_BULL_MAX
            else ("防禦" if oi_val > OI_PCR_DEFENSE_MIN else "中性")
        )
        oi_txt = f"OI PCR {oi_val:.2f} ({state_word}{oi_cached_note})"
    sentiment_parts = [f"{skew_txt} {skew_pct_txt}", oi_txt]
    if vol_pcr_valid is not None:
        sentiment_parts.append(f"Vol PCR {vol_pcr_valid:.2f}")
    event_texts = [format_event_warnings(main_layout_events(catalysts))]
    for ev in key_events(catalysts):
        if ev.name == "財報":
            tier = earnings_tier(ev.tte_hours)
            if tier is not None and tier.kind == "WARN":
                event_texts.append(tier.text)
    sentiment_parts.append(f"事件警示: {'、'.join(filter(None, event_texts)) or '無'}")
    if is_structural_divergence:
        sentiment_parts.append("⚠️ 結構背離")
    elif skew_percentile is None or pcr_for_div is None or pcr_for_div <= 0.0:
        # 缺資料時上面的背離分支全數跳過，不得讓它看起來像「同步」
        missing: List[str] = []
        if skew_percentile is None:
            missing.append("Skew 分位")
        if pcr_for_div is None or pcr_for_div <= 0.0:
            missing.append("Vol PCR")
        gap = "、".join(missing)
        sentiment_parts.append(f"背離未判定（缺 {gap}）")
    risk_rows.append((f"情緒結構: {'｜'.join(sentiment_parts)}", []))

    # 估值（DDP／TDP 啟動時才印）
    ddp_status: Optional[str] = None
    if data.get("tdpq_activated"):
        ddp_status = "⚡ TDPQ 突破共振 (Triple Discount + Squeeze)"
    elif data.get("tdp_activated"):
        ddp_status = "✨ TDP 估值三擊 (Triple Discount Pricing)"
    elif data.get("is_ddp"):
        ddp_status = "符合 (符合 DDP 盈餘/估值雙擊)"
    if ddp_status is not None:
        if data.get("tdpq_activated") or data.get("tdp_activated"):
            d_state = matrix.get("D") if matrix is not None else None
            d_mom = _to_float_or_none(getattr(d_state, "momentum_value", None))
            if d_mom is not None and d_mom <= 0:
                ddp_status = "⚠️" + ddp_status[1:] + f"（D 動能 {d_mom:.2f}，慎防接刀）"
        risk_rows.append((f"估值: {ddp_status}", []))

    # 現貨擠壓
    if sq_res is not None:
        from market_analysis.squeeze_entry import rules as _sq_rules

        status = str(sq_res.status)
        if status != _sq_rules.STATUS_ENTRY:
            status_word = {
                _sq_rules.STATUS_NONE: "⚪ 無訊號",
                _sq_rules.STATUS_WATCH: "🟡 觀察",
                _sq_rules.STATUS_VETOED: "⛔ 否決",
                _sq_rules.STATUS_NO_DATA: "— 資料不足",
            }.get(status, status)
            reason = (
                verdict.momentum_reason
                if status == _sq_rules.STATUS_NONE
                and verdict.momentum_reason
                and channel_route is None
                else _strip_reason(str(getattr(sq_res, "reason", "") or ""))
            )
            risk_rows.append(
                (f"現貨擠壓: {status_word}" + (f"（{reason}）" if reason else ""), [])
            )
        else:
            tier = getattr(sq_res, "tier", None)
            size = getattr(sq_res, "size_pct", None)
            size_label = "部位上限" if verdict.blocked else "建議部位"
            tier_txt = f" T{tier} → {size_label} {size}%" if tier else ""
            cap_tag = ""
            if spot > 0:
                if gex_view.call_wall_hug is not None:
                    cap_tag = " ⚠封頂"
                else:
                    rr = _squeeze_cap_rr(
                        gex_view.call_wall_px,
                        spot,
                        _to_float_or_none(getattr(sq_res, "stop", None)),
                    )
                    if rr is not None and rr < _SQUEEZE_CAP_RR_MIN:
                        cap_tag = f" ⚠封頂R{rr:.1f}"
            subs: List[str] = []
            sq_stop: Optional[float] = getattr(sq_res, "stop", None)
            if sq_stop:
                stop_pct = signed_pct(sq_stop, spot)
                stop_txt = ""
                wide = ""
                if stop_pct is not None:
                    if sq_stop >= spot:
                        stop_txt = (
                            f" (⚠ 高於現價 {fmt_signed_pct(stop_pct)}，錨點已失守)"
                        )
                    else:
                        stop_txt = f" ({fmt_signed_pct(stop_pct)})"
                        stop_dist = -stop_pct
                        wide_cap = (
                            _BUFFER_MAX_STOP_DISTANCE_PCT * 100
                            if channel_route is None
                            else channel_route.stop_cap_pct
                        )
                        if stop_dist > wide_cap:
                            sz = _to_float_or_none(size)
                            risk = (
                                f"（{sz:g}%倉≈{sz * stop_dist / 100:.2f}% NAV）"
                                if sz
                                else ""
                            )
                            wide = f" ⚠ 超寬{risk}"
                stop_label = (
                    "日線結構參考停損"
                    if channel_route is None
                    else f"{channel_route.gate.label} 停損"
                )
                subs.append(f"{stop_label}: ${sq_stop:.2f}{stop_txt}{wide}")
            lvn_raw = _to_float_or_none(vp.get("lvn"))
            conflicts = assess_intraday_conflict(
                matrix,
                bar_open=bar_o,
                bar_close=bar_c,
                rvol_eff=rvol_effective,
                lvn=lvn_raw if lvn_raw and lvn_raw > 0 else None,
            )
            if conflicts:
                subs.append(f"⚠ 日內衝突: {'、'.join(conflicts)}（判定未改）")
            triggers = "、".join(getattr(sq_res, "triggers", []) or []) or "—"
            subs.append(f"觸發: {triggers}")
            subs.append(
                str(getattr(sq_res, "resistance_warning", None) or sq_res.reason)
            )
            sq_head = (
                f"⏸ 進場訊號{tier_txt}{cap_tag}（全局判定：觀察名單）"
                if verdict.blocked
                else f"🟢 可進場{tier_txt}{cap_tag}"
            )
            risk_rows.append((f"現貨擠壓: {sq_head}", subs))

    if channel_route is not None:
        risk_rows.append((channel_route.main_line, []))

    # 賣 Put (16Δ)
    kelly = data.get("kelly_sizing")
    if put_block:
        # 禁令優先於全局判定與口數；僅保留帳戶讀取失敗警示
        risk_rows.append(
            (
                f"賣 Put (16Δ): {format_sell_put_block(put_block)}",
                [
                    str(w)
                    for w in (getattr(kelly, "warnings", None) or [])
                    if str(w) == USER_CONTEXT_LOAD_FAILED_WARNING
                ],
            )
        )
    elif not kelly:
        risk_rows.append(("賣 Put (16Δ): — 資料不足", []))
    else:
        contracts = int(kelly.suggested_contracts)
        exposure = kelly.exposure_pct
        k_warnings_list = [str(w) for w in (getattr(kelly, "warnings", None) or [])]
        if ivr_num is None:
            ivr_mark = "—" if ivr_accumulating else "⚠️"
        elif ivr_num < 0.0:
            ivr_mark = "⚠️"
        else:
            ivr_mark = "❌" if is_selling_locked_by_ivr(ivr_num) else "✅"
        wall_mark = (
            "—"
            if gex_view.put_wall_weak is None
            else ("❌" if gex_view.put_wall_weak else "✅")
        )
        local_mark = (
            "—"
            if gex_view.local_short_gamma is None
            else ("❌" if gex_view.local_short_gamma else "✅")
        )
        event_mark = (
            "⚠️"
            if main_layout_events(catalysts)
            or getattr(kelly, "event_haircut", None) is not None
            else "✅"
        )
        premises = [
            ("IVR", ivr_mark),
            ("牆淨GEX", wall_mark),
            ("局部Γ", local_mark),
            ("事件", event_mark),
        ]
        blocked = any(m == "❌" for _, m in premises)
        if contracts == 0 or blocked:
            flagged = [f"{n}{m}" for n, m in premises if m not in ("✅", "—")]
            parts_c = list(flagged)
            if contracts == 0:
                hard = next(
                    (
                        w
                        for w in k_warnings_list
                        if any(k in w for k in _HARD_ZERO_REASON_KEYS)
                    ),
                    None,
                )
                budget = getattr(kelly, "risk_budget_shares", None)
                if hard is not None:
                    parts_c.append(hard)
                elif budget is not None and budget <= 0:
                    parts_c.append("組合額度已用盡")
                elif getattr(kelly, "degraded_haircut", None) is not None:
                    parts_c.append("降級後額度不足")
                else:
                    parts_c.append("額度不足")
            else:
                # 口數仍大於 0：硬警告（如擔保上限無法套用）不得隨收合而消失
                parts_c.extend(
                    w
                    for w in k_warnings_list
                    if any(k in w for k in _HARD_WARNING_KEYS)
                )
            count_txt = "0 口" if contracts == 0 else f"{contracts} 口"
            risk_rows.append(
                (f"賣 Put (16Δ): ⛔ {count_txt}（{'｜'.join(parts_c)}）", [])
            )
        else:
            notional = (
                f"名目≈{_compact_notional(contracts * spot * 100)}，"
                if spot > 0
                else ""
            )
            subs = []
            k_unit = _to_float_or_none(data.get("kelly_unit_weighted_delta"))
            if k_unit:
                k_beta = data.get("kelly_beta")
                beta_txt = f"{k_beta:.2f}" if k_beta is not None else "—"
                subs.append(f"每口: β={beta_txt} → ≈{k_unit:.1f} 股 SPY 等值")
            subs.append(
                f"賣方前提: IVR{ivr_mark} 結算窗—（未指定到期） 牆淨GEX{wall_mark}"
                f" 局部Γ{local_mark} 事件{event_mark}"
            )
            if k_warnings_list:
                subs.append(f"系統風控: {' | '.join(k_warnings_list)}")
            detail = f"{notional}βΔ佔資金 {exposure}%"
            # 🚦 判定是唯一決策出口：閘門阻擋時口數照給，但不打綠勾
            head = (
                TEXT_IV_OPTION_HALT
                if verdict.iv_failed
                else f"⏸ 上限 {contracts} 口（全局判定：觀察名單｜{detail}）"
                if verdict.blocked
                else f"✅ {contracts} 口（{detail}）"
            )
            risk_rows.append((f"賣 Put (16Δ): {head}", subs))

    spread_ratio = data.get("spread_ratio")
    if spread_ratio is not None and spread_ratio > SPREAD_WARN_RATIO:
        risk_rows.append((f"流動性: ⚠️ 點差 {spread_ratio:.1f}%", []))

    risk_lines = ["```ansi"]
    for i, (text, subs_) in enumerate(risk_rows):
        last_top = i == len(risk_rows) - 1
        risk_lines.append(f"{' └─' if last_top else ' ├─'} {text}")
        for j, sub in enumerate(subs_):
            risk_lines.append(f"    {'└─' if j == len(subs_) - 1 else '├─'} {sub}")
    risk_lines.append("```")
    _add_ansi_field_safely(embed, "🛡️ 執行與風控 (Action & Risk)", risk_lines)

    # ------------------------------------------------------------------ 🐋 UOA
    uoa_data = data.get("uoa") or []
    uoa_age = _to_float_or_none(data.get("uoa_age_seconds"))
    uoa_expand = (
        phase in ("盤中", "盤後")
        and bool(uoa_data)
        and data.get("uoa_oi_missing") is not True
        and not (intraday and uoa_age is not None and uoa_age > UOA_MAX_AGE_SECONDS)
    )
    ivr_fold: Optional[str] = None
    if ivr_accumulating:
        ivr_fold = f"IVR ({hist_cnt}/{hist_req})"
    elif ivr_num is None:
        ivr_fold = "IVR"
    uoa_fold: Optional[str]
    if uoa_expand:
        uoa_field_name = "🐋 異常活動 (UOA)" + format_cache_age_suffix(
            uoa_age, stale_threshold_seconds=UOA_MAX_AGE_SECONDS
        )
        try:
            # 以面板現價（唯一來源）重新核對地板／上限（不修改共享快取）
            if spot > 0.0:
                uoa_data = reconcile_breached_levels(uoa_data, spot)
            table_lines = _format_uoa_field(uoa_data).split("\n")
            table_lines.append("")
            table_lines.append(
                f"⚠️ 方向／SWEEP 為 Bid-Ask 啟發式；OI 為前日；📊日累積 ❔未定｜{UOA_INTRADAY_REF_HINT}"
            )
            _add_ansi_field_safely(embed, uoa_field_name, table_lines)
        except Exception as _uoa_err:
            logger.warning(f"UOA 表格渲染失敗: {_uoa_err}")
            embed.add_field(
                name=uoa_field_name,
                value="```ansi\nUOA 表格渲染失敗\n```",
                inline=False,
            )
        uoa_fold = None
    elif (
        intraday and uoa_data and uoa_age is not None and uoa_age > UOA_MAX_AGE_SECONDS
    ):
        uoa_fold = f"UOA (快取 {max(1, round(uoa_age / 3600))}h)"
    else:
        uoa_fold = "UOA"

    # ------------------------------------------------------------------ ℹ️ 折疊列
    fold: List[str] = _fetch_gap_fold_items(data.get("fetch_gaps"))
    gap_item_count = len(fold)
    if not rvol_shown:
        fold.append("15m 量比")
    if ivr_fold:
        fold.append(ivr_fold)
    if not (intraday and term_ok and iv_disp is not None):
        fold.append("期限結構")
    if vol_pcr_valid is None:
        fold.append("Vol PCR")
    if uoa_fold:
        fold.append(uoa_fold)
    if ddp_status is None:
        fold.append("DDP估值")
    # 只有呼叫端提供 STO 追蹤狀態時才加註（缺鍵＝無資料）
    if "sto_tracking_enabled" in data or "sto_cap_records_ok" in data:
        sto_note = sto_tracking_note(
            bool(data.get("sto_tracking_enabled", True)),
            bool(data.get("sto_cap_records_ok", True)),
        )
        if sto_note:
            fold.append(sto_note)
    fold.extend(fold_levels)
    fold.extend(gex_view.fold_items)
    if fold_iv:
        fold.append("市場 IV")
    if fold_em:
        fold.append("7日 1σ 區間")
    if fold_mom:
        fold.append("動能矩陣")
    covered = _gap_covered_fold_items(data.get("fetch_gaps"))
    fold[gap_item_count:] = [
        item
        for item in fold[gap_item_count:]
        # UOA 可能帶「(快取 Nh)」後綴
        if item not in covered and not ("UOA" in covered and item == uoa_fold)
    ]
    if fold:
        embed.add_field(name=_FOLD_FIELD_NAME, value="、".join(fold), inline=False)

    embed.set_footer(text="/settle_hedge • /event_impact")
    return embed


def create_tactical_hedge_embed(
    symbol: str, ivr: Optional[float], rec_strategy: str, iv_failed: bool = False
) -> discord.Embed:
    """建構標的對沖防禦中心的 Embed（ivr 為 None 代表樣本不足/未知，不捏造數值）"""
    embed = NexusEmbed(
        title=f"🛡️ {symbol} 對沖防禦中心 (Tactical Hedging)"
        + (" [資料不足/降級模式]" if ivr is None else ""),
        color=discord.Color.red(),
    )
    ivr_str = f"{ivr:.1f}%" if ivr is not None else "--% (資料不足)"
    _add_ansi_field_safely(
        embed,
        "📊 當前波動率狀態 (Volatility Context)",
        _ansi_tree_lines(
            [
                f"IV Rank: \u001b[1;37m{ivr_str}\u001b[0m",
                f"推薦防禦策略: \u001b[1;37m{rec_strategy}\u001b[0m",
                # 保護性對沖不因 IV 抓取失敗停開，只提示權利金風險
                *([f"⚠️ {TEXT_IV_HEDGE_WARNING}"] if iv_failed else []),
            ]
        ),
    )
    embed.add_field(
        name="🛠️ 推薦執行步驟",
        value="1. 請在終端機或聊天室中輸入 `/settle_hedge` 以登錄對沖操作。\n2. 可搭配 `/event_impact` 輸入事件代號模擬近期宏觀事件（財報/CPI）對選擇權曝險的影響。",
        inline=False,
    )
    return embed


def _treeify_rule_detail(lines: List[str]) -> List[str]:
    """把鐵律說明的 `•` 子項改成 ` ├─ ` / ` └─ ` 樹狀（每個條件區塊最後一項用 └─）。

    `•` 開頭為新子項；以空白縮排開頭者為前一子項的續行。分隔線長度由
    `_visual_len` 依說明首段最寬的一行計算。
    """
    out: List[str] = []
    header: List[str] = []
    in_header = True
    items: List[List[str]] = []

    def _flush() -> None:
        for idx, item in enumerate(items):
            last = idx == len(items) - 1
            out.append(f" {'└─' if last else '├─'} {item[0]}")
            cont = "    " if last else " │  "
            out.extend(f"{cont}{c.strip()}" for c in item[1:])
        items.clear()

    for line in lines:
        if line == "```ansi" or line == "```":
            _flush()
            out.append(line)
        elif in_header:
            if set(line.strip()) == {"-"}:
                width = max((_visual_len(h) for h in header), default=34)
                out.append(" " + "-" * width)
                in_header = False
            else:
                header.append(line)
                out.append(line)
        elif line.startswith("•"):
            items.append([line[1:]])
        elif line.startswith(" ") and items:
            items[-1].append(line)
        else:
            _flush()
            out.append(line)
    _flush()
    return out


# 左側交易六重鐵律的條件說明區塊 (create_entry_rules_embed 使用)。與右側說明
# 分開維護：兩套鐵律的技術定義方向相反，共用同一份說明會讓使用者看到與實際
# 判定結果自相矛盾的解釋。
_ENTRY_RULES_DETAIL_LEFT = _treeify_rule_detail(
    [
        "```ansi",
        " 條件一～四為核心結構性進場門檻；條件五、六屬總經財報與",
        " candidate 自身 DTE 雜訊安全閥，僅於前置條件皆通過後才會真正發動判定",
        " (未發動時上方仍會列出「⏭️ 略過」標記，六項條件永遠完整列出)",
        " ----------------------------------",
        "條件一",
        "•結構性空頭力竭與極值乖離確認",
        "•現價 ≤ Session VWAP − 1.5 × ATR₁₅ₘ (極度負向乖離)，且 15m RSI ≤ 30",
        "•K棒形態須拒絕灌壓：排除大陰線實體灌破 (Close≈Low)；須出現錘頭/Pin Bar",
        "  (下影線 ≥ 實體 1.5 倍)、蜻蜓十字 (實體 ≤ 全距 10% 且下影線 ≥ 全距 60%)",
        "  或連續 2 根實體收窄且未破前低",
        "•量能二擇一：縮量窒息 (≤ 前20根均量 × 0.7) 或恐慌吸收 (≥ × 2.0 但未收最低點)",
        "•一律以「已收盤」15m K 棒判定：成型中 K 棒只累積部分量能，會讓縮量條件偽陽性",
        "",
        "條件二",
        "•做市商 Put Wall / 負 Gamma 吸附牆密著截擊",
        "•現價距 Put Wall 須落在 −1.0% ~ +1.5% 區間 (允許微幅穿刺洗盤或提前掛單)",
        "•防禦厚度：該履約價絕對 GEX 曝險量級 ≥ $5,000,000",
        "•下檔緩衝雙邊界 (防 Liquidity Sweep)：停損距離 (現價−(PutWall−0.5×ATR₁₅ₘ))/現價",
        "  須落在 [0.5×ATR₁₅ₘ, 絕對 8%] 之內。量停損距離而非牆距——條件二本來",
        "  就要求密著 Put Wall，牆距趨近於零，量牆距會把理想進場點誤判為緩衝過窄",
        "•左側下界 0.5× 與停損墊片 0.5× 綁定：貼牆時停損距離恆等於 0.5×ATR₁₅ₘ，",
        "  下界一旦高於它，策略的設計中心點本身就永遠無法通過",
        "•⚠️ 厚度為 GEX 曝險量級代理值，非真實 Put OI 名目金額",
        "  (現有 GEX 資料源沒有逐履約價的 OI 名目金額欄位)",
        "",
        "條件三",
        "•下檔無恐慌踩踏斷崖 + 向上均值回歸空間",
        "•UOA 不得存在 strike < Put Wall 且 ratio > 1.2x、權利金 ≥ $200,000 的",
        "  PUT BTO 追空踩踏單 (防做市商破牆後進入負 Gamma 螺旋式拋售)",
        "•(min(Session VWAP, Gamma Flip) − 現價)/現價 ≥ 動態自適應波動率門檻",
        "  門檻 = max(2.2 × Risk, 1.5 × ATR₁D/現價, 3.5%)",
        "  Risk = (現價 − (PutWall − 0.5×ATR₁₅ₘ)) / 現價 (與引擎軌道一停損一致)",
        "•即「上方要留多少空間」由「下方實際要冒多少風險」反推，使 2.2:1 盈虧比",
        "  成為結構性保證；3.5% 僅為資料缺失時的絕對底線，非主要判據",
        "",
        "條件四",
        "•主力大額吸收認證 (二擇一即可)",
        "•PUT STO 護盤：DTE ≥ 14、ratio ≥ 1.0x、名目 ≥ $300,000、strike ≤ 現價",
        "•CALL BTO 長天期潛伏：DTE ≥ 30、ratio ≥ 0.8x、名目 ≥ $200,000",
        "•⚠️ 規格的「過去 4 小時內」時間窗無法實作：UOA 為選擇權鏈的當日累計快照",
        "  (volume 為當日累計、oi 為前一日收盤)，並非逐筆成交，故不帶時間戳",
        "",
        "條件五",
        "•總經流動性危機與財報黑天鵝安全閥",
        "•前四項須全數通過才會真正發動，否則列「⏭️ 略過」",
        "•重用共用條件五 (財報緩衝期與大盤 Regime 子檢查，門檻單一來源)",
        "•額外疊加 VIX 期限結構倒掛防禦：vts_ratio ≥ 1.10 直接判定未通過",
        "•任一外部資料抓取失敗一律 fail-safe 判定未通過 (不預設放行)",
        "",
        "條件六",
        "•Candidate 自身 Theta 磨底防禦",
        "•前五項須全數通過才會真正發動，否則列「⏭️ 略過」",
        "•最近效期 DTE ≥ 21：左側須承受底部震盪整理期，嚴禁 0~7 DTE 合約",
        "•IVR ≤ 50 建議輕度 ITM/ATM Call 買進",
        "•IVR > 50 或資料不足：期權觀望，不買單腿 Call",
        "```",
    ]
)


_ENTRY_RULES_DETAIL_SHORT: List[str] = _treeify_rule_detail(
    [
        "```ansi",
        " 做空六重鐵律：結構破位追空／做市商負 Gamma 順勢助跌。",
        " ⚠️ 這是本系統唯一的空頭方向進場路徑——左側交易雖然技術定義與右側相反，",
        "    本質仍是做多 (Put Wall 底牆接刀、向上回歸空間)。",
        " 條件一～四為核心結構性門檻；條件五、六屬事件安全閥與 candidate 自身效期",
        " 檢查，僅於前置條件皆通過後才真正發動 (未發動時列「⏭️ 略過」)",
        " ----------------------------------",
        "條件一",
        "•結構性放量破位確認",
        "•15m 實體『陰線』收盤價 < Gamma Flip 估算門檻",
        "•若全鏈 Net GEX > 0 且無交叉點：做市商正 Gamma 買跌賣漲吸收波動，",
        "  結構性多頭直接判定未通過 (Net GEX < 0 直接判定未通過)",
        "•若全鏈 Net GEX < 0 且無交叉點：改以跌破 Session VWAP − 0.5×ATR₁₅ₘ 確認",
        "•15m 成交量 ≥ 前20根均量 × 1.5 倍，且收盤須跌破 Session VWAP",
        "",
        "條件二",
        "•做市商負 Gamma 壓制頂牆完好",
        "•阻力牆強制約束在現價上方 (K > Spot)，即 Resistance Wall = argmax_{K > Spot} (Net GEX(K))",
        "•曝險低於 500k 薄紙牆門檻視為未偵測到有效頂牆 (未通過)",
        "•停損距離 (現價→頂牆+0.5×ATR₁₅ₘ) 落在 [2.5×ATR₁₅ₘ, 絕對 8%]：下界防停損",
        "  落在日內雜訊帶內遭反抽掃損，上界為絕對風險兜底",
        "  (空單停損設在頂牆上方，牆太近時任何反抽都會先掃穿停損)",
        "",
        "條件三",
        "•下行獲利空間充足 + 無主力大額接刀",
        "•UOA 不得存在 ratio > 1.2x、權利金 ≥ $200,000、strike ≤ 現價的 PUT STO",
        "  接刀單 (主力賣 PUT 為下跌提供接盤，拋壓路徑會被墊住)",
        "•[區間內做空] 現價 > Put Wall：(現價−PutWall)/現價 ≥ 動態門檻",
        "  門檻 = max(2.2 × Risk, 1.5 × ATR₁D/現價, 3.5%)",
        "  Risk = ((頂牆 + 0.5×ATR₁₅ₘ) − 現價)/現價 (停損設在頂牆上方)",
        "•[破位追空] 現價 ≤ Put Wall：改判次級節點空間 ≥ 2.0 × ATR₁D，",
        "  收復剛跌破的 Put Wall 即論點失效",
        "",
        "條件四",
        "•主力跨週期賣壓認證 (二擇一即可，皆須 DTE ≥ 7、ratio ≥ 0.8x、名目 ≥ $200,000)",
        "•PUT BTO 方向性押注：strike ≥ 現價 × 0.85 (排除深度價外低成本尾部樂透單)",
        "•CALL STO 上方築頂：strike ≥ 現價 (排除賣出價內 Call 的平倉單)",
        "",
        "條件五",
        "•總經與財報事件安全閥",
        "•完全重用共用條件五 (財報緩衝期 + 大盤 Regime)：二元事件風險對做多做空",
        "  同樣致命，空單遇上優於預期的財報會被跳空軋空",
        "•刻意不疊加 VIX 倒掛檢查：左側視倒掛為流動性凍結風險，對做空卻是順風，",
        "  兩者語意相反，硬套會方向性地誤殺",
        "",
        "條件六",
        "•Candidate 自身效期防禦與 IVR 結構分流",
        "•最近效期 DTE ≥ 14：破位後常有劇烈反抽回測，短天期會被 Theta/Vega 雙殺",
        "•IVR ≤ 50 建議 Long Put (輕度 OTM)",
        "•IVR > 50 或資料不足：期權觀望，不買 Long Put、嚴禁裸賣 Call",
        "```",
    ]
)


def create_entry_rules_embed(
    symbol: str,
    six_rule_passed: Optional[bool],
    six_rule_reasons: Optional[List[str]],
    trading_strategy: Optional[str] = None,
    dynamic_regime: Optional[str] = None,
    dynamic_regime_reason: Optional[str] = None,
    structure_directive: Optional[str] = None,
    entry_price: Optional[float] = None,
    stop_loss: Optional[float] = None,
    target: Optional[float] = None,
    rr_ratio: Optional[float] = None,
    gate_note: Optional[str] = None,
    iv_failed: bool = False,
) -> discord.Embed:
    """
    建構標的深度分析中心「🔐 進場鐵律檢核」頁籤 Embed。

    彙總呈現左側／做空六重鐵律的即時 Pass/Fail 判定。多頭建倉（右側）已改由
    多時間框架擠壓規則判定，改用 `squeeze_entry_embeds.create_squeeze_entry_embed`。

    :param trading_strategy: 呼叫端使用者當前 /settings 選擇的交易策略模式
        (RIGHT_SIDE/LEFT_SIDE/SHORT_SIDE/DYNAMIC)。僅 "DYNAMIC" 且提供 dynamic_regime 時
        才會額外渲染「當前 Regime」欄位；其餘情境維持既有輸出格式不變
        (向下相容既有呼叫端)。
    :param dynamic_regime: `regime_classifier.py::classify_dynamic_regime`
        回傳的 DynamicRegime 值 (例如 "REGIME_I_LEFT_CATCH")。
    :param dynamic_regime_reason: 對應的分類理由文字。
    :param structure_directive: 鐵律條件六依「當下市況」現算的建議合約天期與
        部位結構字串 (左側來自 left_side_entry.py 的 IVR 分流)。天期刻意設計為每輪重評都重算的輸出參數，而非在進場當下蓋章後
        永不更新的部位標籤。預設 None 時不渲染此欄位，向下相容既有呼叫端。
    :param entry_price / stop_loss / target / rr_ratio: 自選標的進場顧問推播
        (intraday_pipeline/entry_advisor.py) 附帶的價位建議。四者皆為 None (預設，
        `/x` 頁籤的既有呼叫端) 時不渲染「價位建議」欄位；只要任一有值即渲染，
        缺值者顯示 N/A。`rr_ratio` 為 None 代表分母 <= 0 或缺資料，不代表 0。
    :param gate_note: 僅 `/x` 頁籤在全局 `🚦 判定` 阻擋時傳入（主面板同一行文字）：
        加註觀察名單、全數通過時拿掉綠勾。推播不傳，輸出不變。
    :param iv_failed: 僅 `/x` 頁籤傳入。IV 抓取失敗時開倉建議改為停開新單腿期權；
        未被阻擋時另附獨立提示。不影響綜合判定。
    """
    embed = NexusEmbed(
        title=f"🔐 {symbol} 進場鐵律檢核 (Entry Ironclad Rules)",
        description=gate_note or (IV_FAILED_NOTE if iv_failed else None),
        color=discord.Color.dark_magenta(),
        timestamp=datetime.now(timezone.utc),
    )

    # 本 Embed 只剩左側與做空兩套六重鐵律使用（多頭建倉已改由多時間框架擠壓
    # 規則判定，見 squeeze_entry_embeds.py）：SHORT_SIDE／DYNAMIC Regime V 走做空，
    # 其餘（LEFT_SIDE／DYNAMIC Regime I）走左側。
    if trading_strategy == "SHORT_SIDE" or (
        trading_strategy == "DYNAMIC" and dynamic_regime == "REGIME_V_BREAKDOWN_CHASE"
    ):
        _effective_gate = "SHORT"
        _gate_label = "做空交易：結構破位追空"
    else:
        _effective_gate = "LEFT"
        _gate_label = "左側交易：逆勢均值回歸 (做多)"

    if trading_strategy == "DYNAMIC" and dynamic_regime:
        _regime_display = {
            "REGIME_I_LEFT_CATCH": "🩹 Regime I：左側接刀態 (極端負乖離吸籌)",
            "REGIME_II_CHAOS_STANDASIDE": "⚪ Regime II：混沌泥淖態 (多頭交給擠壓規則)",
            "REGIME_III_RIGHT_MOMENTUM": "🎯 Regime III：順勢態 (多頭交給擠壓規則)",
            "REGIME_III_B_TREND_CONTINUATION": (
                "🚀 Regime III-B：趨勢延續態 (多頭交給擠壓規則)"
            ),
            "REGIME_IV_STRUCTURAL_CAP_CRISIS": "🔴 Regime IV：結構封頂 (多頭交給擠壓規則，壓力區只標註)",
            "REGIME_V_BREAKDOWN_CHASE": "🐻 Regime V：破位追空態 (負 Gamma 順勢助跌)",
        }.get(dynamic_regime, dynamic_regime)
        regime_lines = [
            "```ansi",
            f" ├─ 目前 Regime: {_regime_display}",
            f" └─ 分類理由: {dynamic_regime_reason or 'N/A'}",
            "```",
        ]
        _add_ansi_field_safely(
            embed, "🔀 當前 Regime (交易策略：動態調整)", regime_lines
        )

    if iv_failed and structure_directive:
        six_rule_reasons = [
            r.replace(structure_directive, TEXT_IV_OPTION_HALT)
            for r in six_rule_reasons or []
        ]
        structure_directive = TEXT_IV_OPTION_HALT

    six_lines = ["```ansi"]
    if six_rule_reasons:
        for reason in six_rule_reasons:
            six_lines.append(f" ├─ {reason}")
        if not six_rule_passed:
            overall_mark = "\u001b[1;31m❌ 未全數通過\u001b[0m"
        elif gate_note:
            overall_mark = "⏸ 全數通過（全局判定：觀察名單）"
        else:
            overall_mark = "\u001b[1;32m✅ 全數通過\u001b[0m"
        six_lines.append(f" └─ 綜合判定: {overall_mark}")
    else:
        six_lines.append(" └─ 尚無足夠數據進行判定")
    six_lines.append("```")
    _add_ansi_field_safely(embed, f"🔐 進場六重鐵律 ({_gate_label})", six_lines)

    # 純呈現：開盤後 30 分鐘前，GEX／OI 為前一交易日快取，提示重算時刻（美東／台灣）。
    try:
        import market_time as _mt
        from zoneinfo import ZoneInfo

        _ready_at = _mt.get_options_chain_recompute_ready_at()
        if _ready_at is not None:
            _ready_tw = _ready_at.astimezone(ZoneInfo("Asia/Taipei"))
            _add_ansi_field_safely(
                embed,
                "⏰ 期權鏈開盤重算提醒",
                [
                    "```ansi",
                    " ├─ GEX／OI 為前一交易日快取（OI 盤中不更新）",
                    f" └─ Gamma Flip／CallWall 盈虧比以 {_ready_at:%m/%d %H:%M} ET"
                    f"（台灣 {_ready_tw:%m/%d %H:%M}）重算後為準",
                    "```",
                ],
            )
    except Exception as e:
        logger.debug("期權鏈開盤重算提醒欄位略過: %s", e)

    if structure_directive:
        _add_ansi_field_safely(
            embed,
            "🎯 建議進場結構 (依當下市況現算)",
            [
                "```ansi",
                f" ├─ {structure_directive}",
                " └─ 天期依當下 Call Wall 空間/IVR/財報距離每輪重算，非進場時固定標籤",
                "```",
            ],
        )

    if any(v is not None for v in (entry_price, stop_loss, target, rr_ratio)):

        def _px(v: Optional[float]) -> str:
            return f"${v:,.2f}" if v is not None else "N/A"

        _rr_text = f"{rr_ratio:.2f} : 1" if rr_ratio is not None else "N/A"
        _add_ansi_field_safely(
            embed,
            "💰 價位建議 (Entry / Stop / Target)",
            [
                "```ansi",
                f" ├─ 進場價: {_px(entry_price)}",
                f" ├─ 停損價: {_px(stop_loss)}",
                f" ├─ 目標價: {_px(target)}",
                f" └─ 盈虧比: {_rr_text}",
                "```",
            ],
        )

    detail_lines = (
        _ENTRY_RULES_DETAIL_SHORT
        if _effective_gate == "SHORT"
        else _ENTRY_RULES_DETAIL_LEFT
    )
    _add_ansi_field_safely(
        embed, f"📖 條件一～六判定說明 ({_gate_label}指標定義)", detail_lines
    )

    embed.set_footer(text="🔗 進場六重鐵律（左側／做空），僅供進場前快速核對。")
    return embed
