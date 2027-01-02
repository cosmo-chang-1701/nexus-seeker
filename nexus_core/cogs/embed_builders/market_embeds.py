"""市場數據與風險掃描 Embed 建構函式。

包含：
- create_max_pain_embed：最大痛點分析
- create_financial_runway_embed：財務生存跑道
- create_system_health_embed：系統健康診斷
- create_asset_promotion_embed：資產晉升成功
- create_transition_simulation_embed：戰略轉軌模擬
- create_market_calendar_embed：市場事件日曆
- create_iv_risk_scan_embed：高 IV 風險掃描
- build_radar_scan_embed：量化雷達批次掃描
- build_market_macro_overview_embed：宏觀風控情報中心
"""

import discord
import math
import re

from collections.abc import Mapping
from datetime import date, datetime, time as dt_time, timezone
from typing import Any, Dict, List, Optional
import market_time

from cogs.embed_builders._ansi_utils import (
    _safe_float,
    _to_float_or_none,
    _truncate_with_boundary,
    fmt_or_dash,
)
from cogs.embed_builders._embed_helpers import (
    _ANSI_0,
    _ANSI_G,
    _ANSI_R,
    _ANSI_W,
    ANSI_CONTINUATION_FIELD_NAME,
    _add_ansi_field_safely,
    _ansi_tree_lines,
    fedwatch_source_note,
)
from cogs.embed_builders.settings_embeds import create_info_embed
from cogs.embed_builders._core import (
    OPTION_DATA_TIMING_NOTE,
    NexusEmbed,
)
from cogs.embed_builders._radar_freshness import FIXED_INCOME_SYMBOLS, assess_radar_row
from market_analysis.macro_signals import SAHM_THRESHOLD
from market_analysis.fedwatch_labels import cut_label
from market_analysis.hy_oas_throttle import (
    HY_OAS_TIERS,
    RECOVERY_REQUIRED_DAYS,
    TIER_CAUTION,
    TIER_REDUCE,
    TIER_SYSTEMIC,
    HyOasState,
    HyOasTier,
    classify_raw_tier,
    format_hy_oas_action_flags,
    tier_badge,
)
from market_analysis.macro_calendar_translator import translate_macro_event
from market_analysis.index_microstructure import (
    classify_gamma_flip_zone,
    estimate_symbol_gamma_flip,
    is_deep_breakdown_triple_lock,
)
from market_analysis.spx_flip_buffer import BufferResolution, format_buffer_note
from market_analysis.insight_generator import compute_realtime_insights
from market_analysis.insights_engine import (
    InsightsEngine,
    RiskInsightsContext,
    classify_putwall_gex,
)
from market_analysis.push_engine.sto_cap import is_weekly_pin_noise_sto
from market_analysis.room_threshold import resolve_atr_15m
from market_analysis.sentiment.max_pain import MAGNET_MIN_DTE, select_magnet_pain
from market_analysis.trading_orchestration import (
    RRP_MATERIAL_BALANCE_BILLIONS,
    evaluate_recession_warning,
)
from market_analysis.uoa_telemetry import (
    UOA_DIRECTION_FLIP_TAG,
    UOA_INTRADAY_REF_HINT,
    is_uoa_direction_flipped,
)

# `import database`（模組物件 + 呼叫時屬性存取）可以留在頂層：
# `patch("database.get_full_user_context")` 改寫的是模組屬性，仍能攔截到。
# 但 `from database.X import <name>` **不可**提升——那會在 import 時就把函式物件
# 綁進本模組的命名空間，讓既有測試對來源模組的 patch
# (`patch("database.cache.get_kv_cache")` 等，全套件共 11 個測試檔在用) 對本模組
# 完全失效。同一理由在 `services/market_data_service/quote.py` 也有記載；省下的
# 只是一次 sys.modules 字典查詢，不值得換掉一個全套件共用的 patch 介面。
import database
from market_analysis.dynamic_rollover.constants import (
    _MICROSTRUCTURE_SL_STRUCTURAL_ATR_MULT,
)
from market_analysis.sentiment.skew_taxonomy import (
    PRIORITY_TRACKING_BADGE,
    SKEW_DIVERGENCE_HIGH_PERCENTILE,
    SKEW_HIGH_DEFENSE_PERCENTILE,
    SKEW_TRIPLE_CONFLUENCE_PERCENTILE,
    is_long_gamma_sqz_callwall_exempt,
)

from market_analysis.push_engine.entry_geometry import (
    PRE_FLIP_MAX_DIST_PCT,
    PRE_FLIP_MIN_D_MOMENTUM,
    PreFlipHit,
    pre_flip_watch,
)
from market_analysis.x_guards import (
    BADGE_WEEKLY_DOMINATED,
    LABEL_BELOW_VWAP,
    LABEL_DATA_DEGRADED,
    LABEL_MACRO_OVERRIDE,
    RR_MIN,
    STOP_MAX_WIDTH_PCT,
    TEXT_STO_UNKNOWN,
    TEXT_STO_UNTRACKED,
    UNKNOWN_MACRO,
    MacroState,
    compact_stop_plan,
    confirmed_cap_strike,
    awaiting_data_tactical,
    cache_stale_tactical,
    data_degraded_tactical,
    data_fail_closed_reasons,
    is_awaiting_data_only_reasons,
    is_cache_stale_only_reasons,
    is_below_vwap,
    is_protective_alert,
    is_weekly_dominated,
    macro_allows_priority,
    macro_override_active,
    nearest_positive_gex_support,
    short_dte_gex_share,
    sto_tracking_note,
)

# 雷達表格不定長欄位的單元格上限：單列不得因上游異常字串撐破 1024 字元的
# field，否則 _safe_clamp_field_value 會在 code block 內硬切，表格失去閉合 `|`。
_RADAR_STO_CELL_MAX_CHARS = 24
_RADAR_STO_UOA_CELL_MAX_CHARS = 56
_RADAR_FREE_TEXT_CELL_MAX_CHARS = 72


# 薩姆規則早期預警水位 (低於觸發門檻 SAHM_THRESHOLD 的黃色警戒起點)
_SAHM_EARLY_WARNING = 0.30


def _format_sahm_rule(value: Any, obs_month: Any) -> str:
    """薩姆規則值的面板片段：依門檻上色並附觸發門檻與 FRED 觀測月份。

    無值或無法解析 (含非有限值) 時回傳空字串。"""
    if value is None:
        return ""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(v):
        return ""
    if v >= SAHM_THRESHOLD:
        color = "\u001b[1;31m"
    elif v >= _SAHM_EARLY_WARNING:
        color = "\u001b[1;33m"
    else:
        color = "\u001b[1;32m"
    text = f"{v:.2f}"
    if text == "-0.00":
        text = "0.00"
    month = f"・{obs_month}" if isinstance(obs_month, str) and obs_month else ""
    return f" (薩姆規則值: {color}{text}\u001b[0m / {SAHM_THRESHOLD:.2f}{month})"


def _clip_cell(text: str, max_chars: int) -> str:
    """表格單元格長度防線：超長以 `…` 截斷，並移除會破壞表格欄位的 `|` 與換行。"""
    cleaned = text.replace("|", "/").replace("\n", " ")
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max_chars - 1] + "…"


def _radar_sto_eligible(item: dict[str, Any]) -> bool:
    """過濾 STO 項目，排除跨式、借方價差賣出腿及 DTE<=2 Call 週選釘住雜訊。"""
    if not isinstance(item, dict):
        return False
    if str(item.get("type", "")).upper().startswith("C") and is_weekly_pin_noise_sto(
        item
    ):
        return False
    # 若為 UOA 項（帶 structure 或 spread_role）
    if "structure" in item or "spread_role" in item:
        return item.get("structure") != "STRADDLE" and (
            item.get("spread_role") != "SHORT_LEG" or bool(item.get("spread_credit"))
        )
    # 若為封頂清單項（帶 structure_leg 或 spread_credit，或一般單腿項）
    return not bool(item.get("structure_leg")) or bool(item.get("spread_credit"))


def _format_sto_cell(items: Any, price: float, max_items: int = 2) -> str:
    """把 STO / 物理封頂履約價清單格式化為 `C$365.0 / P$300.0 +N`。

    - 只接受 dict 項目；依 (C/P, strike) 去重——同一履約價跨到期日只算一檔。
    - 價外鎖死優先 (CALL 在現價之上、PUT 在現價之下)，同組內依距現價遠近排序。
    - 無有效項目時回傳空字串，由呼叫端退回 density / N/A 路徑。
    """
    if not isinstance(items, list):
        return ""
    seen: set[tuple[str, float]] = set()
    unique: list[tuple[str, float]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        strike = _safe_float(item.get("strike"), 0.0)
        if not math.isfinite(strike) or strike <= 0:
            continue
        opt_type = "C" if str(item.get("type", "")).upper().startswith("C") else "P"
        key = (opt_type, strike)
        if key in seen:
            continue
        seen.add(key)
        unique.append(key)
    if not unique:
        return ""

    def _sort_key(entry: tuple[str, float]) -> tuple[int, float]:
        opt_type, strike = entry
        is_otm = (opt_type == "C" and strike > price) or (
            opt_type == "P" and strike < price
        )
        distance = abs(strike - price) if price > 0 else strike
        return (0 if is_otm else 1, distance)

    unique.sort(key=_sort_key)
    shown = " / ".join(f"{t}${k:.1f}" for t, k in unique[:max_items])
    extra = len(unique) - max_items
    return f"{shown} +{extra}" if extra > 0 else shown


def _extract_daily_momentum_color(
    psq_result: Dict[str, Any], psq_matrix: Any
) -> Optional[str]:
    """提取日線 PSQ 動能柱顏色（LightBlue／DarkBlue／Red／Golden／Neutral）。"""
    mc = psq_result.get("momentum_color") if isinstance(psq_result, dict) else None
    if isinstance(mc, str) and mc:
        return mc
    if isinstance(psq_matrix, dict):
        d_entry = psq_matrix.get("D")
        if isinstance(d_entry, dict):
            d_mc = d_entry.get("momentum_color")
            return str(d_mc) if isinstance(d_mc, str) and d_mc else None
        if d_entry is not None:
            d_mc = getattr(d_entry, "momentum_color", None)
            return str(d_mc) if isinstance(d_mc, str) and d_mc else None
    return None


def _resolve_psq_state(
    r: Dict[str, Any],
) -> tuple[str, bool, float, bool, Optional[bool]]:
    """統一解析雷達列的 PSQ 方向、擠壓狀態、動能數值、缺值旗標與擴張布林。"""
    raw_psq = r.get("psq_result")
    psq_result: Dict[str, Any] = raw_psq if isinstance(raw_psq, dict) else {}
    radar_cache_raw = r.get("radar_cache")
    radar_cache: Dict[str, Any] = (
        radar_cache_raw if isinstance(radar_cache_raw, dict) else {}
    )
    psq_matrix = r.get("psq_matrix") or radar_cache.get("psq_matrix")

    sqz_missing = not psq_result
    if not psq_result:
        sqz_dir = "⚪"
        sqz_is_squeezing = False
        sqz_mom = 0.0
    else:
        sqz_dir_raw = psq_result.get(
            "direction", psq_result.get("signal_direction", "⚪")
        )
        if sqz_dir_raw == "Long":
            sqz_dir = "🟢"
        elif sqz_dir_raw == "Short":
            sqz_dir = "🔴"
        elif sqz_dir_raw == "Neutral":
            sqz_dir = "⚪"
        else:
            sqz_dir = str(sqz_dir_raw or "⚪")
        sqz_is_squeezing = bool(psq_result.get("is_squeezing", False))
        mom_field = psq_result.get("momentum")
        if mom_field is None:
            mom_field = psq_result.get("momentum_value")
        sqz_mom = _safe_float(mom_field, 0.0)
        sqz_missing = _to_float_or_none(mom_field) is None

    if sqz_missing and isinstance(psq_matrix, dict) and psq_matrix.get("D") is not None:
        d_entry = psq_matrix.get("D")
        d_mom = (
            d_entry.get("momentum_value", d_entry.get("momentum"))
            if isinstance(d_entry, dict)
            else getattr(d_entry, "momentum_value", None)
        )
        d_mom_f = _to_float_or_none(d_mom)
        if d_mom_f is not None:
            sqz_mom = d_mom_f
            sqz_missing = False
            sqz_is_squeezing = bool(
                d_entry.get("is_squeezing", False)
                if isinstance(d_entry, dict)
                else getattr(d_entry, "is_squeezing", False)
            )
            sqz_dir = "🟢" if d_mom_f > 0 else ("🔴" if d_mom_f < 0 else "⚪")

    is_sqz_expanding: Optional[bool] = None
    if isinstance(psq_result.get("is_sqz_expanding"), bool):
        is_sqz_expanding = bool(psq_result["is_sqz_expanding"])
    elif isinstance(radar_cache.get("is_sqz_expanding"), bool):
        is_sqz_expanding = bool(radar_cache["is_sqz_expanding"])
    else:
        mom_color = _extract_daily_momentum_color(psq_result, psq_matrix)
        if mom_color == "LightBlue":
            is_sqz_expanding = True
        elif mom_color == "DarkBlue":
            is_sqz_expanding = False

    return sqz_dir, sqz_is_squeezing, sqz_mom, sqz_missing, is_sqz_expanding


def _extract_radar_gex_and_callwall_meta(
    r: Dict[str, Any],
) -> tuple[float, float, float, float, bool]:
    """萃取 (net_gex, call_wall, previous_call_wall, put_wall, call_wall_reanchored_up)。"""
    raw_gex_metrics = r.get("gex_metrics")
    gex_metrics: Dict[str, Any] = (
        raw_gex_metrics if isinstance(raw_gex_metrics, dict) else {}
    )
    raw_gex_prof = r.get("gex_profile_data")
    gex_prof: Dict[str, Any] = raw_gex_prof if isinstance(raw_gex_prof, dict) else {}
    raw_radar_cache = r.get("radar_cache")
    radar_cache: Dict[str, Any] = (
        raw_radar_cache if isinstance(raw_radar_cache, dict) else {}
    )
    iv_metrics = r.get("iv_metrics")

    put_wall = _safe_float(gex_metrics.get("put_wall"))
    if put_wall == 0.0:
        put_wall = _safe_float(gex_prof.get("put_wall"))
    if put_wall == 0.0 and "put_wall" in r:
        put_wall = _safe_float(r.get("put_wall"))
    if put_wall == 0.0 and iv_metrics and hasattr(iv_metrics, "gex_max_put_wall"):
        val = getattr(iv_metrics, "gex_max_put_wall", 0.0)
        if val is not None:
            put_wall = _safe_float(val)

    call_wall = _safe_float(gex_metrics.get("call_wall"))
    if call_wall == 0.0:
        call_wall = _safe_float(gex_prof.get("call_wall"))
    if call_wall == 0.0 and "call_wall" in r:
        call_wall = _safe_float(r.get("call_wall"))
    if call_wall == 0.0 and iv_metrics and hasattr(iv_metrics, "gex_max_call_wall"):
        val = getattr(iv_metrics, "gex_max_call_wall", 0.0)
        if val is not None:
            call_wall = _safe_float(val)

    net_gex = 0.0
    if gex_prof and gex_prof.get("net_gex") is not None:
        net_gex = _safe_float(gex_prof.get("net_gex"))
    elif gex_metrics and gex_metrics.get("net_gex") is not None:
        net_gex = _safe_float(gex_metrics.get("net_gex"))
    elif r.get("net_gex") is not None:
        net_gex = _safe_float(r.get("net_gex"))

    prev_call_wall = _safe_float(
        r.get("previous_call_wall")
        if r.get("previous_call_wall") is not None
        else (
            gex_prof.get("previous_call_wall")
            if gex_prof.get("previous_call_wall") is not None
            else (
                gex_metrics.get("previous_call_wall")
                if gex_metrics.get("previous_call_wall") is not None
                else radar_cache.get("previous_call_wall")
            )
        ),
        0.0,
    )
    reanchored_up = bool(
        r.get("call_wall_reanchored_up")
        or gex_prof.get("call_wall_reanchored_up")
        or gex_metrics.get("call_wall_reanchored_up")
    )
    return net_gex, call_wall, prev_call_wall, put_wall, reanchored_up


def _radar_gex_unknown(r: Dict[str, Any]) -> bool:
    """雷達列的 GEX 是否未知：標記缺值、原始 net_gex 缺值，或沒有有效的 PutWall。

    不可用 `_extract_radar_gex_and_callwall_meta` 的 net_gex 判斷：缺值已被折成 0.0。
    """
    if r.get("gex_missing"):
        return True
    has_net_gex = any(
        isinstance(src, dict) and _to_float_or_none(src.get("net_gex")) is not None
        for src in (r.get("gex_profile_data"), r.get("gex_metrics"), r)
    )
    put_wall = _extract_radar_gex_and_callwall_meta(r)[3]
    return not has_net_gex or put_wall <= 0.0


def _extract_tf_state(
    psq_matrix: Any, tf: str
) -> tuple[Optional[float], Optional[str]]:
    """自 psq_matrix 萃取指定時間框架的 (momentum_value, momentum_color)。"""
    if not isinstance(psq_matrix, dict):
        return None, None
    entry = psq_matrix.get(tf)
    if entry is None:
        return None, None
    if isinstance(entry, dict):
        raw_mom = entry.get("momentum_value")
        if raw_mom is None:
            raw_mom = entry.get("momentum")
        raw_color = entry.get("momentum_color")
        color = raw_color if isinstance(raw_color, str) and raw_color else None
        return _to_float_or_none(raw_mom), color
    if isinstance(entry, (int, float)) and not isinstance(entry, bool):
        return _to_float_or_none(entry), None
    raw_mom = getattr(entry, "momentum_value", None)
    if raw_mom is None:
        raw_mom = getattr(entry, "momentum", None)
    raw_color = getattr(entry, "momentum_color", None)
    color = raw_color if isinstance(raw_color, str) and raw_color else None
    return _to_float_or_none(raw_mom), color


def _has_overhead_neg_swamp(raw: Any) -> bool:
    """判斷是否存在有效的上方負 Gamma 泥淖壓力（排除 (0.0, 0.0) 哨兵值）。"""
    if raw is None or isinstance(raw, bool):
        return bool(raw)
    if isinstance(raw, (tuple, list)):
        if not raw:
            return False
        strike = _to_float_or_none(raw[0])
        return strike is not None and strike > 0.0
    if isinstance(raw, dict):
        if "strike" in raw:
            strike = _to_float_or_none(raw.get("strike"))
            return strike is not None and strike > 0.0
        return bool(raw)
    val = _to_float_or_none(raw)
    return val is not None and val > 0.0


def _extract_radar_structural_context(r: Dict[str, Any]) -> Dict[str, Any]:
    """統一萃取雷達列的高 Skew 豁免與磁吸壓抑共用結構／多週期動能上下文。"""
    raw_quote = r.get("quote")
    quote: Dict[str, Any] = raw_quote if isinstance(raw_quote, dict) else {}
    price_val = _safe_float(quote.get("c"), 0.0)

    raw_radar_cache = r.get("radar_cache")
    radar_cache: Dict[str, Any] = (
        raw_radar_cache if isinstance(raw_radar_cache, dict) else {}
    )
    raw_gex_prof = r.get("gex_profile_data")
    gex_prof_data: Dict[str, Any] = (
        raw_gex_prof if isinstance(raw_gex_prof, dict) else {}
    )
    raw_gex_metrics = r.get("gex_metrics")
    gex_metrics: Dict[str, Any] = (
        raw_gex_metrics if isinstance(raw_gex_metrics, dict) else {}
    )
    raw_profile = gex_prof_data.get("gex_profile")
    if not isinstance(raw_profile, dict):
        raw_profile = gex_metrics.get("gex_profile")
    gex_profile: Dict[Any, Any] = raw_profile if isinstance(raw_profile, dict) else {}

    _, _, _, put_wall, _ = _extract_radar_gex_and_callwall_meta(r)

    gamma_flip = 0.0
    for candidate in (
        r.get("gamma_flip"),
        gex_prof_data.get("gamma_flip"),
        gex_metrics.get("gamma_flip"),
        radar_cache.get("gamma_flip"),
    ):
        cand_f = _to_float_or_none(candidate)
        if cand_f is not None and cand_f > 0.0:
            gamma_flip = cand_f
            break
    if gamma_flip <= 0.0 and gex_profile and price_val > 0.0:
        gamma_flip = estimate_symbol_gamma_flip(gex_profile, price_val)

    overhead_neg_swamp_raw = r.get("overhead_neg_gex_swamp")
    if overhead_neg_swamp_raw is None:
        overhead_neg_swamp_raw = radar_cache.get("overhead_neg_gex_swamp")
    if overhead_neg_swamp_raw is None:
        overhead_neg_swamp_raw = gex_prof_data.get("overhead_neg_gex_swamp")
    has_overhead_neg_swamp = _has_overhead_neg_swamp(overhead_neg_swamp_raw)
    overhead_neg_swamp: Optional[tuple[float, float]] = None
    if (
        isinstance(overhead_neg_swamp_raw, (tuple, list))
        and len(overhead_neg_swamp_raw) >= 2
    ):
        sw_k = _to_float_or_none(overhead_neg_swamp_raw[0])
        sw_gex = _to_float_or_none(overhead_neg_swamp_raw[1])
        if sw_k is not None and sw_gex is not None:
            overhead_neg_swamp = (sw_k, sw_gex)

    put_wall_gex: Optional[float] = None
    if r.get("put_wall_gex") is not None:
        put_wall_gex = _to_float_or_none(r.get("put_wall_gex"))
    elif radar_cache.get("put_wall_gex") is not None:
        put_wall_gex = _to_float_or_none(radar_cache.get("put_wall_gex"))
    elif put_wall > 0.0 and gex_profile:
        raw_pw_gex: Any = None
        if str(put_wall) in gex_profile:
            raw_pw_gex = gex_profile.get(str(put_wall))
        elif put_wall.is_integer() and str(int(put_wall)) in gex_profile:
            raw_pw_gex = gex_profile.get(str(int(put_wall)))
        elif put_wall in gex_profile:
            raw_pw_gex = gex_profile.get(put_wall)
        if raw_pw_gex is not None:
            put_wall_gex = _to_float_or_none(raw_pw_gex)

    near_neg_put_wall = (
        put_wall > 0.0
        and price_val > 0.0
        and (price_val - put_wall) / price_val <= 0.02
        and put_wall_gex is not None
        and put_wall_gex < 0.0
    )

    raw_matrix = r.get("psq_matrix") or radar_cache.get("psq_matrix")
    psq_matrix: Optional[Dict[str, Any]] = (
        raw_matrix if isinstance(raw_matrix, dict) else None
    )
    w_mom, _ = _extract_tf_state(psq_matrix, "W")
    d3_mom, _ = _extract_tf_state(psq_matrix, "3D")
    m15_mom, m15_color = _extract_tf_state(psq_matrix, "15m")

    return {
        "price_val": price_val,
        "put_wall": put_wall,
        "gamma_flip": gamma_flip,
        "overhead_neg_swamp": overhead_neg_swamp,
        "overhead_neg_swamp_raw": overhead_neg_swamp_raw,
        "has_overhead_neg_swamp": has_overhead_neg_swamp,
        "put_wall_gex": put_wall_gex,
        "near_neg_put_wall": near_neg_put_wall,
        "psq_matrix": psq_matrix,
        "w_momentum": w_mom,
        "d3_momentum": d3_mom,
        "m15_momentum": m15_mom,
        "m15_color": m15_color,
    }


def _skew_exempt_structural_kwargs(struct_ctx: Dict[str, Any]) -> Dict[str, Any]:
    """將結構／多週期上下文轉為 `is_long_gamma_sqz_callwall_exempt()` 關鍵字參數。"""
    price_val = _safe_float(struct_ctx.get("price_val"), 0.0)
    gamma_flip = _safe_float(struct_ctx.get("gamma_flip"), 0.0)
    return {
        "spot": price_val if price_val > 0.0 else None,
        "gamma_flip": gamma_flip if gamma_flip > 0.0 else None,
        "w_momentum": struct_ctx.get("w_momentum"),
        "d3_momentum": struct_ctx.get("d3_momentum"),
        "m15_momentum": struct_ctx.get("m15_momentum"),
        "m15_color": struct_ctx.get("m15_color"),
        "has_overhead_neg_swamp": bool(struct_ctx.get("has_overhead_neg_swamp")),
        "near_neg_put_wall": bool(struct_ctx.get("near_neg_put_wall")),
    }


def _is_radar_row_skew_exempt(r: Dict[str, Any]) -> bool:
    """判定單一雷達列是否符合 LONG_GAMMA + 日線 SQZ 擴張 + CallWall 上移高 Skew 豁免。"""
    if not isinstance(r, dict):
        return False
    _, _, sqz_mom, sqz_missing, is_sqz_expanding = _resolve_psq_state(r)
    net_gex, call_wall, prev_call_wall, _, reanchored_up = (
        _extract_radar_gex_and_callwall_meta(r)
    )
    struct_ctx = _extract_radar_structural_context(r)
    return is_long_gamma_sqz_callwall_exempt(
        net_gex,
        sqz_mom if not sqz_missing else None,
        call_wall=call_wall if call_wall > 0 else None,
        previous_call_wall=prev_call_wall if prev_call_wall > 0 else None,
        call_wall_reanchored_up=reanchored_up,
        is_sqz_expanding=is_sqz_expanding,
        **_skew_exempt_structural_kwargs(struct_ctx),
    )


def _row_weekly_share(r: Dict[str, Any]) -> Optional[float]:
    """萃取雷達列的 DTE≤2 淨 GEX 絕對值佔比；缺鍵時回 None。"""
    if not isinstance(r, dict):
        return None
    gex_prof = r.get("gex_profile_data")
    gex_met = r.get("gex_metrics")
    # 鍵存在但值為 None 時算不出佔比，續往下一層回退
    for src in (gex_prof, gex_met):
        if isinstance(src, dict):
            share = short_dte_gex_share(
                src.get("net_gex_dte_le2"), src.get("net_gex_dte_gt2")
            )
            if share is not None:
                return share
    return short_dte_gex_share(r.get("net_gex_dte_le2"), r.get("net_gex_dte_gt2"))


def _is_row_weekly_dominated(r: Dict[str, Any]) -> bool:
    """盤中且週選（DTE≤2）主導時為 True。"""
    return (
        isinstance(r, dict)
        and bool(r.get("is_rth", False))
        and is_weekly_dominated(_row_weekly_share(r))
    )


def _psq_tf_light(entry: Any) -> str:
    """將單一時間框架擠壓狀態對應為燈號（🟢/🔴/🟡/⚪）。"""
    if entry is None:
        return "⚪"
    if isinstance(entry, dict):
        mc = entry.get("momentum_color")
        direction = entry.get("direction", entry.get("signal_direction"))
        mom = _to_float_or_none(entry.get("momentum_value", entry.get("momentum")))
    else:
        mc = getattr(entry, "momentum_color", None)
        direction = getattr(entry, "signal_direction", None)
        mom = _to_float_or_none(getattr(entry, "momentum_value", None))

    if mc == "LightBlue":
        return "🟢"
    if mc in ("DarkBlue", "Golden"):
        return "🟡"
    if mc == "Red":
        return "🔴"
    if mc == "Neutral":
        if mom is not None:
            if mom > 0:
                return "🟢"
            if mom < 0:
                return "🔴"
        return "⚪"

    if direction in ("🟢", "Long"):
        return "🟢"
    if direction in ("🔴", "Short"):
        return "🔴"
    if direction == "🟡":
        return "🟡"

    if mom is not None:
        if mom > 0:
            return "🟢"
        if mom < 0:
            return "🔴"
    return "⚪"


def _format_mtf_resonance_cell(
    r: Dict[str, Any],
    radar_cache: Dict[str, Any],
    sqz_dir: str,
    sqz_is_squeezing: bool,
    sqz_mom: float,
    sqz_missing: bool,
    uoa_dir_downgraded: bool,
) -> str:
    """組合 [W / 3D / D / 65m] 四燈號與日線 SQZ 動能值；缺多週期矩陣時降級顯示日線燈號。"""
    raw_matrix = r.get("psq_matrix") or radar_cache.get("psq_matrix")
    psq_matrix: Dict[str, Any] = raw_matrix if isinstance(raw_matrix, dict) else {}
    has_matrix = bool(psq_matrix)
    if sqz_missing and not has_matrix:
        return "--"

    w_light = _psq_tf_light(psq_matrix.get("W")) if has_matrix else "⚪"
    d3_light = _psq_tf_light(psq_matrix.get("3D")) if has_matrix else "⚪"
    m65_light = _psq_tf_light(psq_matrix.get("65m")) if has_matrix else "⚪"

    if uoa_dir_downgraded:
        d_light = "⚪"
    elif has_matrix and psq_matrix.get("D") is not None:
        d_light = _psq_tf_light(psq_matrix.get("D"))
    else:
        raw_psq = r.get("psq_result")
        psq_dict: Dict[str, Any] = raw_psq if isinstance(raw_psq, dict) else {}
        d_mc = psq_dict.get("momentum_color")
        if d_mc in ("DarkBlue", "Golden"):
            d_light = "🟡"
        elif sqz_dir in ("🟢", "🔴", "🟡", "⚪"):
            d_light = sqz_dir
        else:
            d_light = "⚪"

    prefix = "⏱️" if sqz_is_squeezing else ""
    mom_text = "--" if sqz_missing else f"{sqz_mom:+.1f}"
    return f"{prefix}{w_light}{d3_light}{d_light}{m65_light} {mom_text}"


def _ceil_2dp(value: float) -> str:
    """兩位小數無條件進位（容忍浮點殘差）。"""
    return f"{math.ceil(value * 100 - 1e-9) / 100:.2f}"


def _format_over_cap_width(width_pct: float) -> str:
    """超寬停損的寬度文字；不得顯示成上限值本身。"""
    cap = STOP_MAX_WIDTH_PCT * 100
    text = _ceil_2dp(width_pct)
    # 超寬以原始距離判定、寬度取自進位至分的停損價，低價股可能低於上限
    return f">{cap:.2f}%" if float(text) <= cap + 1e-9 else f"{text}%"


def _format_flip_dist(dist_pct: float) -> str:
    """盯盤名單的距離；無條件捨去，不得顯示成排除值 1.50 或 0.00。"""
    # 命中距離必 < 上限；上限夾住浮點容差造成的進位
    ticks = min(
        math.floor(dist_pct * 100 + 1e-9), round(PRE_FLIP_MAX_DIST_PCT * 100) - 1
    )
    return f"+{ticks / 100:.2f}%" if ticks > 0 else "<0.01%"


def _format_d_momentum(d: float) -> str:
    """盯盤名單的 D 值；貼近門檻時用兩位小數，避免顯示成 +20.0。"""
    if d < PRE_FLIP_MIN_D_MOMENTUM + 0.05:
        return f"+{_ceil_2dp(d)}"
    return f"{d:+.1f}"


def _format_rr_stop_cell(
    price_val: float,
    call_wall: float,
    atr_15m: Any,
    support_strike: Optional[float],
    confirmed_cap: Optional[float],
) -> str:
    """使用 x_guards.compact_stop_plan 計算 R/R 與精簡停損（>= 2.20x 標示 ✅）。

    ATR15 缺失時不給任何數字；停損過寬仍顯示實際寬度與 R/R。
    """
    plan = compact_stop_plan(
        price_val,
        atr_15m,
        support_strike,
        call_wall if call_wall > 0 else None,
        confirmed_cap,
    )
    if plan is None:
        return "--"
    rr = None if plan.rr is None else round(plan.rr, 2)
    if plan.too_wide:
        rr_text = "--" if rr is None else f"{rr:.2f}x"
        return f"⛔寬{_format_over_cap_width(plan.width_pct * 100)} {rr_text}"
    stop_price = round(plan.stop_price, 2)
    stop_fmt = f"${stop_price:.2f}" if stop_price < 10 else f"${stop_price:.1f}"
    if rr is None:
        return f"--（{stop_fmt}）"
    icon = "✅" if rr >= RR_MIN else "⛔"
    return f"{icon}{rr:.2f}x ({stop_fmt})"


_PRE_FLIP_FIELD_NAME = "🎯 逼近 Flip 重點盯盤名單"
_PRE_FLIP_MAX_ROWS = 10
_PRE_FLIP_NOTE = "跨過 Flip 後由推播引擎優先執行通道 4 完整檢核；D 動能為價格尺度"


def _format_pre_flip_watch(results: List[Dict[str, Any]]) -> Optional[str]:
    """Flip 下方不到 1.5% 且日線動能 > +20 的標的清單（僅呈現）；無符合者回 None。"""
    hits: list[tuple[str, PreFlipHit]] = []
    for r in results:
        ctx = _extract_radar_structural_context(r)
        d_mom, _ = _extract_tf_state(ctx.get("psq_matrix"), "D")
        hit = pre_flip_watch(
            spot=ctx.get("price_val"),
            effective_gamma_flip=ctx.get("gamma_flip"),
            d_momentum=d_mom,
        )
        if hit is not None:
            hits.append((str(r.get("symbol", "")), hit))
    if not hits:
        return None
    hits.sort(key=lambda item: item[1].dist_pct)
    lines = [
        f"{sym} 距 Flip {_format_flip_dist(hit.dist_pct)}｜D {_format_d_momentum(hit.d_momentum)}"
        for sym, hit in hits[:_PRE_FLIP_MAX_ROWS]
    ]
    if len(hits) > _PRE_FLIP_MAX_ROWS:
        lines.append(f"其餘 {len(hits) - _PRE_FLIP_MAX_ROWS} 檔")
    lines.append(_PRE_FLIP_NOTE)
    return "\n".join(lines)


_PAIN_DEVIATION_CLAUSE = re.compile(
    r"雖然股價距離 Max Pain 有 [^，]*的偏差，但|，股價距離 Max Pain 有 [^，；]*的偏差"
)


def _strip_unqualified_pain(insight: str) -> str:
    """無合格痛點時刪去痛點偏離子句，其餘風險指引保留。"""
    return _PAIN_DEVIATION_CLAUSE.sub("", insight)


def _format_event_max_pain_cell(
    r: Dict[str, Any],
    price_val: float,
    mp_data: Any,
    month_max_pains: list[Any],
    cb_triggered: bool,
    is_fixed_income: bool,
) -> str:
    """組合「財報倒數 / 磁吸痛點偏離」單元格。"""
    hours = _to_float_or_none(r.get("earnings_tte_hours"))
    dte_er = _to_float_or_none(r.get("dte_er"))
    if hours is not None and hours >= 0:
        if hours <= 48.0:
            er_part = f"E:{int(round(hours))}h🚨"
        elif hours <= 168.0:
            days = (
                int(round(dte_er))
                if (dte_er is not None and dte_er > 0)
                else max(1, int(round(hours / 24.0)))
            )
            er_part = f"E:{days}d⚠️"
        else:
            days = (
                int(round(dte_er))
                if (dte_er is not None and dte_er > 0)
                else int(round(hours / 24.0))
            )
            er_part = f"E:{days}d"
    elif dte_er is not None and dte_er >= 0:
        days = int(round(dte_er))
        if days <= 2:
            er_part = f"E:{days * 24}h🚨"
        elif days <= 7:
            er_part = f"E:{days}d⚠️"
        else:
            er_part = f"E:{days}d"
    else:
        er_part = "E:--"

    mp_val: Optional[float] = None
    if not is_fixed_income and price_val > 0 and not cb_triggered:
        # 只採 DTE 合格的痛點；沒有時顯示缺值，不退回當週
        magnet = select_magnet_pain(
            mp_data, month_max_pains, datetime.now(market_time.ny_tz).date()
        )
        mp_val = magnet["max_pain"] if magnet else None

    if mp_val is not None and mp_val > 0 and price_val > 0:
        mp_dev = (price_val - mp_val) / mp_val * 100.0
        mp_part = f"MP+{mp_dev:.1f}%🚨" if mp_dev > 15.0 else f"MP{mp_dev:+.1f}%"
    elif cb_triggered and not is_fixed_income and price_val > 0:
        # 30% 斷路器：痛點不納入判定，但要與「缺值」區分（雷達無偏離值，只給通用短字）
        mp_part = "MP:過熱"
    else:
        mp_part = "MP:--"

    return f"{er_part} / {mp_part}"


def create_max_pain_embed(symbol: str, data: Dict[str, Any]) -> discord.Embed:
    """建立最大痛點分析 Embed。"""
    embed = NexusEmbed(
        title=f"📍 {symbol} 最大痛點分析 (Max Pain)",
        color=discord.Color.blue(),
        timestamp=datetime.now(timezone.utc),
    )
    # 只看斷路旗標；單純缺值（無旗標）不得顯示成斷路
    cb_triggered = bool(data.get("circuit_breaker_triggered", False))
    mp_missing = not cb_triggered and data.get("max_pain") is None

    mp_val = data.get("max_pain")
    mp_display = fmt_or_dash(mp_val, prefix="$", placeholder="N/A")

    spot_val = data.get("current_price")
    spot_display = fmt_or_dash(spot_val, prefix="$", placeholder="N/A")

    if cb_triggered:
        _bk_pct = _to_float_or_none(data.get("breaker_deviation_pct"))
        if _bk_pct is None:
            distance_text = "痛點嚴重過熱：超出 ±30%（已觸發自動斷路）"
        else:
            distance_text = (
                f"痛點嚴重過熱：現價偏離痛點 {_bk_pct:+.1f}%"
                "（超出 ±30%，已觸發自動斷路）"
            )
        # Suppress converging and execution recommendation
    elif mp_missing:
        distance_text = f"{_ANSI_W}--%{_ANSI_0}（缺少痛點）"
    else:
        distance_pct = _to_float_or_none(data.get("distance_pct"))
        if distance_pct is None:
            distance_text = f"{_ANSI_W}--%{_ANSI_0}（缺少現價或痛點）"
        elif distance_pct > 0:
            distance_text = f"現價高於痛點 {_ANSI_W}{distance_pct:.2f}%{_ANSI_0}"
        elif distance_pct < 0:
            distance_text = f"現價低於痛點 {_ANSI_W}{abs(distance_pct):.2f}%{_ANSI_0}"
        else:
            distance_text = f"現價貼近最大痛點 {_ANSI_W}0.00%{_ANSI_0}"

    _add_ansi_field_safely(
        embed,
        "📍 最大痛點概覽",
        _ansi_tree_lines(
            [
                f"到期日        : {_ANSI_W}{data.get('expiry', 'N/A')}{_ANSI_0}",
                f"最大痛點 Strike: {_ANSI_W}{mp_display}{_ANSI_0}",
                f"目前價格      : {_ANSI_W}{spot_display}{_ANSI_0}",
                f"偏離度        : {distance_text}",
            ]
        ),
    )

    magnet = select_magnet_pain(data, None, datetime.now(market_time.ny_tz).date())
    if magnet is not None and data.get("is_converging"):
        embed.description = "🎯 **價格正向最大痛點收斂中** (預期結算日波動縮小)"

    embed.set_footer(text="Execution Automation")
    return embed


def create_system_health_embed(
    *,
    main_os: str = "Linux",
    memory_percent: float,
    memory_available_mb: float,
    swap_percent: float = 0.0,
    cpu_percent: float,
    process_memory_mb: float,
    disk_percent: float,
    disk_free_gb: float,
    sma_cache_size: int,
    ema_cache_size: int,
    poly_cache_size: int = 0,
    orderbook_size: int = 0,
    edge_stats: dict | None = None,
) -> discord.Embed:
    """建立系統健康診斷 Embed。"""
    is_healthy = memory_percent < 80 and disk_percent < 85
    if edge_stats:
        is_healthy = (
            is_healthy
            and edge_stats.get("memory_percent", 0) < 80
            and edge_stats.get("disk_percent", 0) < 85
        )

    embed = NexusEmbed(
        title="🖥️ Nexus Seeker 分散式系統健康診斷",
        color=discord.Color.green() if is_healthy else discord.Color.red(),
        timestamp=datetime.now(timezone.utc),
    )

    # ── [主節點] ──
    main_value = (
        f"🧠 **記憶體 (RAM)**: `{memory_percent}%` (可用: {memory_available_mb:.1f} MB)\n"
        f"⚡ **CPU 負載**: `{cpu_percent}%`\n"
        f"📌 **程序占用 (RSS)**: `{process_memory_mb:.1f} MB`\n"
        f"💿 **硬碟空間**: `{disk_percent}%` (可用: {disk_free_gb:.1f} GB)\n"
        f"🔄 **Swap 占用**: `{swap_percent}%`\n"
        f"📦 **快取統計**:\n"
        f"　• 🔹 SMA/EMA 快取: `{sma_cache_size}/{ema_cache_size}`\n"
        f"　• 🔹 Polymarket 快取: `{poly_cache_size}`\n"
        f"　• 🔹 訂單簿 (OrderBooks): `{orderbook_size}`"
    )
    embed.add_field(name=f"🖥️ 【主節點 {main_os}】", value=main_value, inline=False)

    # ── [邊緣節點] ──
    if edge_stats:
        edge_os = edge_stats.get("os_system", "Edge")
        proc_mem_str = (
            f"`{edge_stats.get('process_memory_mb', 0):.1f} MB`"
            if "process_memory_mb" in edge_stats
            else "`N/A`"
        )
        edge_value = (
            f"🧠 **記憶體 (RAM)**: `{edge_stats.get('memory_percent', 0)}%` (可用: {edge_stats.get('memory_available_mb', 0):.1f} MB)\n"
            f"⚡ **CPU 負載**: `{edge_stats.get('cpu_percent', 0)}%`\n"
            f"📌 **程序占用 (RSS)**: {proc_mem_str}\n"
            f"💿 **硬碟空間**: `{edge_stats.get('disk_percent', 0)}%` (可用: {edge_stats.get('disk_free_gb', 0):.1f} GB)\n"
            f"🔄 **Swap 占用**: `{edge_stats.get('swap_percent', 0)}%`"
        )

        battery = edge_stats.get("battery")
        if battery:
            status_icon = "🔌" if battery.get("power_plugged") else "🔋"
            plugged_text = "插電中" if battery.get("power_plugged") else "未插電"
            edge_value += f"\n{status_icon} **電力狀態**: `{battery.get('percent', 0)}%` ({plugged_text})"

        embed.add_field(
            name=f"💻 【邊緣節點 {edge_os}】", value=edge_value, inline=False
        )
    else:
        embed.add_field(
            name="💻 【邊緣節點 Edge】",
            value="⚠️ **連線狀態**: `離線或無法連線`",
            inline=False,
        )

    health_status = "✅ **狀態優良**"
    if not is_healthy:
        health_status = "⚠️ **資源吃緊**"

        msgs = []
        if memory_percent > 85:
            msgs.append("主節點記憶體吃緊")
        if disk_percent > 85:
            msgs.append("主節點硬碟空間不足")

        if edge_stats:
            if edge_stats.get("memory_percent", 0) > 85:
                msgs.append("邊緣記憶體吃緊")
            if edge_stats.get("disk_percent", 0) > 85:
                msgs.append("邊緣硬碟不足")

        if msgs:
            health_status += f" ({', '.join(msgs)})"

    if (
        memory_percent > 95
        or disk_percent > 95
        or (
            edge_stats
            and (
                edge_stats.get("memory_percent", 0) > 95
                or edge_stats.get("disk_percent", 0) > 95
            )
        )
    ):
        health_status = "🆘 **極度危險 (OOM 警告)**"

    embed.add_field(name="🩺 【整體健康評級】", value=health_status, inline=False)
    embed.set_footer(text="Argo Optimization Engine | Low-RAM VPS & Edge Architecture")
    return embed


def create_asset_promotion_embed(
    symbol: str,
    expiry: str,
    strike: float,
    opt_type: str,
    quantity: int,
    price: float,
) -> discord.Embed:
    """建立 WATCH -> TRADE 晉升成功 Embed。"""
    embed = NexusEmbed(
        title="🌌 Nexus | 資產晉升成功",
        description=f"標的 **{symbol}** 已從「觀察」提升為「實單交易」。",
        color=discord.Color.green(),
        timestamp=datetime.now(timezone.utc),
    )
    embed.add_field(
        name="📄 合約細節",
        value=f"`{expiry}` ${strike} {opt_type.upper()}\n數量: `{quantity}` 口 | 價格: `${price}`",
    )
    embed.set_footer(text="Unified Asset Lifecycle v1.0")
    return embed


def create_transition_simulation_embed(
    *,
    symbol: str,
    current_price: float,
    initial_pnl: float,
    additional_capital_required: float,
    adjusted_cost_basis: float,
    target_cc_strike: float,
    target_cc_premium: float,
    projected_aroc: float,
    capital_efficiency_gain: float,
) -> discord.Embed:
    """建立戰略轉軌模擬 Embed。"""
    embed = NexusEmbed(
        title=f"🔄 戰略轉軌模擬 (演進) | {symbol}",
        description=f"模擬將 `{symbol}` 投機期權部位演進為 **核心現股 + 備兌買權 (Covered Call)** 模型。",
        color=discord.Color.blue(),
        timestamp=datetime.now(timezone.utc),
    )
    _add_ansi_field_safely(
        embed,
        "📊 轉軌模擬概覽",
        _ansi_tree_lines(
            [
                f"現價 (Price)         : {_ANSI_W}${current_price:.2f}{_ANSI_0}",
                f"期權獲利 (Option PnL): {_ANSI_W}${initial_pnl:,.2f}{_ANSI_0}",
            ]
        ),
    )
    roadmap_rows = [
        "1. 執行動作：平倉現有 DITM 部位，回收收益。",
        f"2. 購入現股：以 {_ANSI_W}${current_price:.2f}{_ANSI_0} 購入 100 股。",
        f"3. 追加資本：需額外投入 {_ANSI_W}${additional_capital_required:,.2f}{_ANSI_0}。",
        f"4. 成本調整：調整後每股成本為 {_ANSI_W}${adjusted_cost_basis:.2f}{_ANSI_0}。",
        f"5. 建立 CC：賣出 ${target_cc_strike} Call，收取 {_ANSI_W}${target_cc_premium:.2f}{_ANSI_0} 權利金。",
    ]
    _add_ansi_field_safely(
        embed,
        "🚀 資本重分配路線圖 (Roadmap)",
        _ansi_tree_lines(roadmap_rows),
    )
    aroc_ok = projected_aroc >= 15
    aroc_color = _ANSI_G if aroc_ok else _ANSI_R
    efficiency_rows = [
        f"預期年化回報 (AROC): {aroc_color}{projected_aroc:.1f}%{_ANSI_0} "
        f"{'✅ 符合 15% 門檻' if aroc_ok else '⚠️ 低於效率門檻'}",
        f"單次收租殖利率     : {_ANSI_W}{capital_efficiency_gain:.2f}%{_ANSI_0}",
    ]
    _add_ansi_field_safely(embed, "📊 資本效率評估", _ansi_tree_lines(efficiency_rows))
    embed.set_footer(text="戰略轉軌引擎 v1.0 | 專業營運模式")
    return embed


def create_market_calendar_embed(
    events: List[Any],
    *,
    max_items: int = 15,
    empty_message: str = "📭 未來 7 日內無重大事件。",
) -> discord.Embed:
    """建立市場事件與財報日曆 Embed。"""
    if not events:
        return create_info_embed("查無資料", empty_message)

    embed = NexusEmbed(
        title="📅 【 重大市場事件 & 財報日曆 】",
        color=discord.Color.blue(),
        timestamp=datetime.now(timezone.utc),
    )

    for event in events[:max_items]:
        event_name = getattr(event, "event", None)
        symbol = getattr(event, "symbol", None)
        tte_hours = getattr(event, "tte_hours", "N/A")
        event_date = getattr(event, "date", None)
        country = getattr(event, "country", None)
        impact = str(getattr(event, "impact", "")).lower()
        event_time = getattr(event, "time", None)

        if event_name is not None:
            translated_event_name = translate_macro_event(event_name) or event_name
            impact_icon = "🔴" if impact == "high" else "🟡"
            field_name = (
                f"{impact_icon} {translated_event_name} ({country})"
                if country
                else f"{impact_icon} {translated_event_name}"
            )
            time_part = f" | `{event_time}`" if event_time else ""
            field_value = f"⏰ TTE: `{tte_hours}`h{time_part}"
        elif symbol is not None:
            field_name = f"📊 {symbol} 財報發布"
            date_part = f" | `{event_date}`" if event_date else ""
            field_value = f"⏰ TTE: `{tte_hours}`h{date_part}"
        else:
            continue

        embed.add_field(name=field_name, value=field_value, inline=False)

    embed.set_footer(text="Calendar-Aware Guard")
    return embed


def create_iv_risk_scan_embed(results: List[Dict[str, Any]]) -> discord.Embed:
    """建立高 IV / IV Crush 風險掃描 Embed。"""
    if not results:
        return create_info_embed("系統資訊", "🔎 未發現 IV Rank > 80% 的高波動標的。")

    embed = NexusEmbed(
        title="🔥 【 高波動 & IV Crush 風險掃描 】",
        color=discord.Color.red(),
        timestamp=datetime.now(timezone.utc),
    )

    # 高風險 (🚨) 優先，其次 IV Rank 由高到低（缺值排最後），避免截斷時藏起最危險的標的
    def _sort_key(r: Dict[str, Any]) -> tuple:
        ivr = _to_float_or_none(r.get("iv_rank"))
        return (
            0 if r.get("is_high_risk_vol") else 1,
            ivr is None,
            -(ivr if ivr is not None else 0.0),
        )

    ordered = sorted(results, key=_sort_key)
    for res in ordered[:10]:
        risk_icon = "🚨" if res.get("is_high_risk_vol") else "⚠️"
        embed.add_field(
            name=f"{risk_icon} {res.get('symbol', 'N/A')} (IVR: {fmt_or_dash(res.get('iv_rank'), 'g', suffix='%', placeholder='--%')})",
            value=(
                f"TTE: `{fmt_or_dash(res.get('tte_hours'), '.1f')}`h | "
                f"策略: {res.get('strategy', 'N/A')}"
            ),
            inline=False,
        )
    if len(ordered) > 10:
        omitted = [str(r.get("symbol", "N/A")) for r in ordered[10:]]
        shown = omitted[:30]
        names = ", ".join(shown) + (", …" if len(omitted) > len(shown) else "")
        embed.description = f"…另有 {len(omitted)} 檔未列出：{names}"
    embed.set_footer(text="IV Rank Scanner")
    return embed


_INSIGHTS_MAX_CHARS = 920
_INSIGHTS_MAX_BULLETS = 10
_INSIGHTS_EMPTY_TEXT = "• ✨ 所有標的當前價格與 Max Pain 及波動邊界皆無極端異常偏離。"


def _strip_sym_prefix(text: str, sym: str) -> str:
    """移除「• {emoji} {sym}: 」中的標的前綴（僅第一次），空字串原樣回傳。"""
    text = (text or "").strip()
    return text.replace(f"{sym}: ", "", 1) if text else ""


_INSIGHTS_FRESHNESS_KEY = "資料時效"
_INSIGHTS_OVERFLOW_MAX_NAMES = 6


def _overflow_line(dropped: int, syms: list[str]) -> str:
    """「其餘 N 則警示略」行；有被捨棄的標的時附上名單（至多 6 檔，超過加「等」）。"""
    base = f"• …其餘 {dropped} 則警示略"
    names = [s for s in syms if s and s != _INSIGHTS_FRESHNESS_KEY]
    if not names:
        return base
    shown = names[:_INSIGHTS_OVERFLOW_MAX_NAMES]
    more = "等" if len(names) > len(shown) else ""
    return f"{base}：{'、'.join(shown)}{more}"


def _overflow_reserve(groups: dict[str, list[str]]) -> int:
    """預留溢出行的最大長度（含換行；名單以最長的 6 個標的名估算）。"""
    total = sum(1 for items in groups.values() for it in items if it.strip())
    lens = sorted(
        (len(k) for k in groups if k != _INSIGHTS_FRESHNESS_KEY), reverse=True
    )
    worst = ["X" * n for n in lens[: _INSIGHTS_OVERFLOW_MAX_NAMES + 1]]
    return len("\n" + _overflow_line(total, worst))


def _layout_grouped_insights(
    groups: dict[str, list[str]],
    budget: int,
    max_bullets: int,
    dropped_syms: list[str] | None = None,
) -> tuple[list[str], int]:
    """依字數／則數預算排版分組警示，回傳 (行列表, 被捨棄的則數)。

    dropped_syms（可選）會被填入有警示被捨棄的標的（依原順序、去重）。
    """
    lines: list[str] = []
    cur_len = 0
    kept = 0
    dropped = 0
    full = False
    for sym, items in groups.items():
        header = f"\u001b[1;36m{sym}\u001b[0m"
        header_emitted = False
        for it in items:
            ins = it.strip()
            if not ins:
                continue
            if full:
                dropped += 1
                if dropped_syms is not None and sym not in dropped_syms:
                    dropped_syms.append(sym)
                continue
            sep = 0 if not lines else (1 if header_emitted else 2)
            head_cost = 0 if header_emitted else len(header) + 1
            cost = sep + head_cost + len(ins)
            if kept >= max_bullets or cur_len + cost > budget:
                full = True
                if kept == 0:
                    # 第一則就放不下：維持舊行為，截斷後置於標頭下
                    ins = _truncate_with_boundary(ins, 900)
                    lines.extend([header, ins])
                    kept += 1
                    cur_len += len(header) + 1 + len(ins)
                    header_emitted = True
                else:
                    dropped += 1
                    if dropped_syms is not None and sym not in dropped_syms:
                        dropped_syms.append(sym)
                continue
            if not header_emitted:
                if lines:
                    lines.append("")
                lines.append(header)
                header_emitted = True
            lines.append(ins)
            kept += 1
            cur_len += cost
    return lines, dropped


def _render_grouped_insights(groups: dict[str, list[str]]) -> str:
    """將每標的警示渲染為「標的標頭 + 項目符號」分組文字（含字數／則數預算）。"""
    lines, dropped = _layout_grouped_insights(
        groups, _INSIGHTS_MAX_CHARS, _INSIGHTS_MAX_BULLETS
    )
    if dropped:
        # 為「其餘 N 則警示略：名單」行預留字數與則數
        reserve = _overflow_reserve(groups)
        dropped_syms: list[str] = []
        lines, dropped = _layout_grouped_insights(
            groups,
            _INSIGHTS_MAX_CHARS - reserve,
            _INSIGHTS_MAX_BULLETS - 1,
            dropped_syms,
        )
        if dropped:
            lines.append(_overflow_line(dropped, dropped_syms))
    if not lines:
        return _INSIGHTS_EMPTY_TEXT
    return "\n".join(lines)


# ---- 多欄位警示排版（批次雷達頁面預算內） ----
_INSIGHTS_FIELD_NAME = "💡 即時聯動警示 (Real-time Insights)"
_INSIGHTS_PAGE_BUDGET = 5300
_INSIGHTS_MAX_FIELDS = 3
_INSIGHTS_FIELD_BODY_MAX = 920
_INSIGHTS_MULTI_MAX_BULLETS = 30
_INSIGHTS_FIELD_FENCE_OVERHEAD = len("```ansi\n\n```")

_TIER_CRITICAL_EMOJIS = ("🚨", "🔴", "⛔")
_TIER_INFO_EMOJIS = ("🚀", "🟢", "⏱️", "📈")
_TIER_DATA_QUALITY_EMOJIS = ("🕓", "🌙")


def _insight_tier(bullet: str) -> int:
    """依項目符號後的 emoji 判斷嚴重度：0 嚴重、1 警告（含未知）、2 機會／資訊、3 資料品質。"""
    text = bullet.strip()
    if text.startswith("•"):
        text = text[1:].lstrip()
    if text.startswith(_TIER_CRITICAL_EMOJIS):
        return 0
    if text.startswith(_TIER_DATA_QUALITY_EMOJIS):
        return 3
    if text.startswith(_TIER_INFO_EMOJIS):
        return 2
    return 1


def _pack_insight_fields(
    kept: list[tuple[str, str, int]],
    dropped: int,
    max_fields: int,
    total_budget: int,
    dropped_syms: list[str] | None = None,
) -> list[str] | None:
    """將已選定的警示（依標的順序、標的內依嚴重度）切成最多 max_fields 個欄位本文。

    塞不下時回傳 None。跨欄的標的會在新欄頂端重複標頭。
    """
    fields: list[list[str]] = [[]]
    lens: list[int] = [0]
    cur_sym: str | None = None
    # 只含標頭而尚無項目符號的狀態不會出現：標頭永遠與其第一則一起放入

    def add(lines_cost: int, new_lines: list[str]) -> bool:
        if lens[-1] + lines_cost > _INSIGHTS_FIELD_BODY_MAX:
            return False
        fields[-1].extend(new_lines)
        lens[-1] += lines_cost
        return True

    entries: list[tuple[str, str]] = [(sym, text) for sym, text, _ in kept]
    if dropped:
        entries.append(("", _overflow_line(dropped, dropped_syms or [])))
    for sym, text in entries:
        header = f"\u001b[1;36m{sym}\u001b[0m" if sym else ""
        while True:
            nonempty = bool(fields[-1])
            if sym and sym != cur_sym:
                sep = 2 if nonempty else 0
                cost = sep + len(header) + 1 + len(text)
                new_lines = ([""] if nonempty else []) + [header, text]
            else:
                sep = 1 if nonempty else 0
                cost = sep + len(text)
                new_lines = [text]
                if nonempty is False and sym:
                    # 新欄頂端重複標頭
                    cost = len(header) + 1 + len(text)
                    new_lines = [header, text]
            if add(cost, new_lines):
                break
            if not nonempty:
                return None
            fields.append([])
            lens.append(0)
            cur_sym = None if sym else cur_sym
            if len(fields) > max_fields:
                return None
        if sym:
            cur_sym = sym
    bodies = ["\n".join(f) for f in fields]
    if sum(len(b) for b in bodies) > total_budget:
        return None
    return bodies


def _render_grouped_insights_fields(
    groups: dict[str, list[str]], available: int
) -> list[str]:
    """回傳警示欄位本文列表（1~3 欄）。

    全部放得進單欄時與 _render_grouped_insights 完全相同；放不下時依嚴重度
    （tier 小者優先，同級保留原順序）挑選，再依原標的順序、標的內依嚴重度排版。
    """
    single = _render_grouped_insights(groups)
    total = sum(1 for items in groups.values() for it in items if it.strip())
    if "…其餘" not in single.rsplit("\n", 1)[-1] or total == 0:
        return [single]

    first_cost = len(_INSIGHTS_FIELD_NAME) + _INSIGHTS_FIELD_FENCE_OVERHEAD
    cont_cost = len(ANSI_CONTINUATION_FIELD_NAME) + _INSIGHTS_FIELD_FENCE_OVERHEAD
    max_fields = 1
    for k in range(_INSIGHTS_MAX_FIELDS, 1, -1):
        if available - first_cost - (k - 1) * cont_cost >= 200 * k:
            max_fields = k
            break
    total_budget = max(
        min(
            available - first_cost - (max_fields - 1) * cont_cost,
            max_fields * _INSIGHTS_FIELD_BODY_MAX,
        ),
        0,
    )

    ranked: list[tuple[int, int, int, str, str]] = []
    order = 0
    for sym_idx, (sym, items) in enumerate(groups.items()):
        for it in items:
            ins = it.strip()
            if not ins:
                continue
            ins = _truncate_with_boundary(ins, 800)
            ranked.append((_insight_tier(ins), order, sym_idx, sym, ins))
            order += 1
    ranked.sort(key=lambda r: (r[0], r[1]))

    def arrange(
        chosen: list[tuple[int, int, int, str, str]],
    ) -> list[tuple[str, str, int]]:
        ordered = sorted(chosen, key=lambda r: (r[2], r[0], r[1]))
        return [(r[3], r[4], r[0]) for r in ordered]

    best: list[str] | None = None
    limit = min(len(ranked), _INSIGHTS_MULTI_MAX_BULLETS)
    for n in range(1, limit + 1):
        dropped = len(ranked) - n
        dropped_rows = sorted(ranked[n:], key=lambda r: r[2])
        dropped_names: list[str] = []
        for r in dropped_rows:
            if r[3] not in dropped_names:
                dropped_names.append(r[3])
        packed = _pack_insight_fields(
            arrange(ranked[:n]), dropped, max_fields, total_budget, dropped_names
        )
        if packed is None:
            break
        best = packed
    if best is None:
        return [single]
    return best


def build_radar_scan_embed(
    scan_results: List[Dict[str, Any]],
    scan_type_name: str,
    user_id: int,
    *,
    market_regime: Optional[str] = None,
    macro_state: Optional[MacroState] = None,
    theme_resonance_line: Optional[str] = None,
) -> List[discord.Embed]:
    """
    建構持倉/掛單/期權標的的批次掃描量化與情緒彙總 Embed 列表。
    為防止 Discord embed description 超過 4096 個字元限制，每頁最多顯示 10 個標的。
    """
    # 通知頻道只決定「推不推」，不決定「雷達內容顯示什麼」。過去這裡依
    # defense_macro_tail_risk / alpha_market_signals / defense_portfolio_risk 三個開關
    # 以 emoji 子字串刪減洞察行（例如任何含 🚨 的行都會被刪），使用者關掉某類推播後
    # 雷達內容也被靜默閹割，且 slash command 的手動掃描同樣受影響。雷達的推播與否
    # 由呼叫端決定（15 分鐘自選雷達推播已移除，目前僅 /x 手動掃描使用）。
    title_map = {
        "HOLDINGS": "現貨持倉批次量化雷達 (Holdings)",
        "ORDERS": "待成交掛單批次量化雷達 (Pending Orders)",
        "OPTIONS": "期權持倉批次量化雷達 (Option Holdings)",
        "WATCHLIST": "自選標的批次量化雷達 (Watchlist)",
        "ALL": "核心 AI 暨持倉批次量化雷達 (ALL)",
    }
    display_type = title_map.get(scan_type_name, "自選標的")

    # 先獲取該使用者的 active orders 以便在警示中聯動
    user_orders = []
    try:
        from database.orders import get_user_active_orders

        user_orders = get_user_active_orders(user_id)
    except Exception:
        pass

    # 使用者設定與投組 Greeks 對所有列相同，整個 Embed 建構只查一次
    ctx_db = database.get_full_user_context(user_id)

    effective_macro: MacroState = (
        macro_state if isinstance(macro_state, MacroState) else UNKNOWN_MACRO
    )
    today_ny = datetime.now(market_time.ny_tz).date()

    ordered_results = list(scan_results)
    if macro_allows_priority(effective_macro):
        ordered_results.sort(
            key=lambda row: (
                0
                if isinstance(row, dict)
                and _is_radar_row_skew_exempt(row)
                and not _is_row_weekly_dominated(row)
                else 1
            )
        )

    # 將 ordered_results 分組，每組最多 10 個標的
    chunk_size = 10
    chunks = [
        ordered_results[i : i + chunk_size]
        for i in range(0, len(ordered_results), chunk_size)
    ]
    if not chunks:
        chunks = [[]]

    embeds: List[discord.Embed] = []
    total_pages = len(chunks)
    pre_flip_body = _format_pre_flip_watch(ordered_results)

    for page_idx, chunk in enumerate(chunks):
        page_num = page_idx + 1
        page_title = f"🌌 交易員終端: {display_type}"
        if total_pages > 1:
            page_title += f" (第 {page_num}/{total_pages} 頁)"

        embed = NexusEmbed(
            title=page_title,
            color=0x3498DB,  # Default to 資訊藍
        )

        # 依標的分組（保持列順序；同標的多列合併為同一組）
        insights_by_sym: dict[str, list[str]] = {}
        # 資料時效備註改為整頁合併一行（不再逐標的各佔一則警示）
        degraded_notes: list[tuple[str, str]] = []
        cache_stale_notes: list[tuple[str, str]] = []
        unpolled_syms: list[str] = []
        premarket_syms: list[str] = []
        md_lines = []
        page_has_cache_stale_row = False
        page_has_genuine_degraded_row = False
        page_has_unpolled_row = False
        page_has_proxy_put_wall = False
        page_has_macro_backwardation = False
        page_sto_untracked = False
        page_has_uoa = False
        overridden_rows_count = 0
        override_data_count = 0
        override_macro_count = 0
        override_vwap_count = 0
        override_weekly_count = 0

        for r in chunk:
            sym = r["symbol"]
            intraday = bool(r.get("is_rth", False))
            weekly_share = _row_weekly_share(r)
            weekly_dominated = intraday and is_weekly_dominated(weekly_share)
            insights = insights_by_sym.setdefault(sym, [])
            quote = r["quote"] or {}
            iv_metrics: Any = r.get("iv_metrics")
            mp_data = r["max_pain"] or {}

            # 1. 價格與漲跌幅
            price_raw = quote.get("c")
            price_val = float(price_raw) if price_raw is not None else 0.0
            dp_raw = quote.get("dp")
            dp_val = float(dp_raw) if dp_raw is not None else 0.0
            # 缺報價（None／<=0）：下游沿用 0.0 讓判斷式自然跳過，但顯示一律 `--`
            price_missing = _to_float_or_none(price_raw) is None or price_val <= 0

            # 2. IV Rank (未知時為 None，不再以 0.0 冒充「低 IVR」)
            iv_rank_val: Optional[float] = None
            em_weekly = 0.0
            if iv_metrics:
                if not isinstance(iv_metrics, dict) and hasattr(iv_metrics, "iv_rank"):
                    iv_rank_val = (
                        float(iv_metrics.iv_rank)
                        if iv_metrics.iv_rank is not None
                        else None
                    )
                    em_weekly = (
                        float(iv_metrics.expected_move_weekly)
                        if iv_metrics.expected_move_weekly is not None
                        else 0.0
                    )
                elif isinstance(iv_metrics, dict):
                    ivr_raw = iv_metrics.get("iv_rank")
                    iv_rank_val = float(ivr_raw) if ivr_raw is not None else None
                    em_raw = iv_metrics.get("expected_move_weekly")
                    em_weekly = float(em_raw) if em_raw is not None else 0.0

            # 3. 本週預期區間 (EM)
            is_fixed_income = sym.upper() in FIXED_INCOME_SYMBOLS
            if is_fixed_income:
                em_low = em_high = price_val
            elif price_val > 0 and em_weekly > 0 and iv_metrics is not None:
                if isinstance(iv_metrics, dict):
                    em_low = _safe_float(iv_metrics.get("expected_move_lower"))
                    em_high = _safe_float(iv_metrics.get("expected_move_upper"))
                    ref_p = iv_metrics.get("reference_price")
                else:
                    em_low = _safe_float(
                        getattr(iv_metrics, "expected_move_lower", None)
                    )
                    em_high = _safe_float(
                        getattr(iv_metrics, "expected_move_upper", None)
                    )
                    ref_p = getattr(iv_metrics, "reference_price", None)
                if em_high <= em_low:
                    pc_raw = quote.get("pc")
                    pc_val = _safe_float(pc_raw) if pc_raw is not None else 0.0
                    ref_val = _safe_float(ref_p) if ref_p is not None else 0.0
                    center_price = (
                        pc_val if pc_val > 0 else (ref_val if ref_val > 0 else 0.0)
                    )
                    if center_price > 0:
                        reference_price = round(float(center_price), 2)
                        em_weekly_rounded = round(em_weekly, 2)
                        em_low = reference_price - em_weekly_rounded
                        em_high = reference_price + em_weekly_rounded
                    else:
                        em_low = em_high = 0.0
            else:
                price_val_rounded = round(price_val, 2)
                fallback_em = round(price_val_rounded * 0.05, 2)
                em_low = price_val_rounded - fallback_em
                em_high = price_val_rounded + fallback_em

            # 4. Max Pain 與與痛點價差
            max_pain_strike = 0.0
            dist_pct = 0.0
            cb_triggered = False

            if is_fixed_income:
                max_pain_strike = 0.0
                dist_pct = 0.0
                cb_triggered = False
            elif isinstance(mp_data, dict):
                mp_val = mp_data.get("max_pain")
                max_pain_strike = float(mp_val) if mp_val is not None else 0.0
                cb_triggered = mp_data.get("circuit_breaker_triggered", False)
                if max_pain_strike > 0 and price_val > 0:
                    dist_pct = (price_val - max_pain_strike) / max_pain_strike * 100
            elif isinstance(mp_data, (float, int)):
                max_pain_strike = float(mp_data)
                if max_pain_strike > 0 and price_val > 0:
                    dist_pct = (price_val - max_pain_strike) / max_pain_strike * 100

            # 磁吸判讀只採 DTE 合格的痛點（近到期不作磁吸警示／標籤／建議）
            mp_magnet = (
                select_magnet_pain(mp_data, r.get("month_max_pains"), today_ny)
                if not is_fixed_income and price_val > 0
                else None
            )
            magnet_strike = mp_magnet["max_pain"] if mp_magnet else 0.0
            magnet_dist = (
                (price_val - magnet_strike) / magnet_strike * 100 if mp_magnet else 0.0
            )
            # 風險判定同時看主痛點與磁吸痛點的下行偏離
            risk_dist = min(dist_pct, magnet_dist) if mp_magnet else dist_pct

            # 解析 PutWall
            put_wall = 0.0
            if "gex_metrics" in r and isinstance(r["gex_metrics"], dict):
                put_wall = _safe_float(r["gex_metrics"].get("put_wall"))
            if (
                put_wall == 0.0
                and "gex_profile_data" in r
                and isinstance(r["gex_profile_data"], dict)
            ):
                put_wall = _safe_float(r["gex_profile_data"].get("put_wall"))
            if put_wall == 0.0 and "put_wall" in r:
                put_wall = _safe_float(r.get("put_wall"))
            if (
                put_wall == 0.0
                and r.get("iv_metrics")
                and hasattr(r["iv_metrics"], "gex_max_put_wall")
            ):
                val = getattr(r["iv_metrics"], "gex_max_put_wall", 0.0)
                if val is not None:
                    put_wall = _safe_float(val)
            put_wall_is_proxy = False
            put_wall_display = put_wall
            if put_wall == 0.0:
                # 嘗試從 metrics 提取 (如果是 Watchlist pipeline 的輸出)
                mp_raw = r.get("max_pain")
                if isinstance(mp_raw, dict):
                    mp_val = mp_raw.get("max_pain")
                elif isinstance(mp_raw, (float, int, str)):
                    mp_val = mp_raw
                else:
                    mp_val = None

                mp_flt = _safe_float(mp_val)
                proxy_val = round(mp_flt * 0.9, 2) if mp_flt > 0 else 0.0
                put_wall_display = proxy_val
                put_wall_is_proxy = proxy_val > 0

            # 解析 CallWall
            call_wall = 0.0
            if "gex_metrics" in r and isinstance(r["gex_metrics"], dict):
                c_wall_raw = r["gex_metrics"].get("call_wall")
                call_wall = _safe_float(c_wall_raw)
            if (
                call_wall == 0.0
                and "gex_profile_data" in r
                and isinstance(r["gex_profile_data"], dict)
            ):
                c_wall_raw = r["gex_profile_data"].get("call_wall")
                call_wall = _safe_float(c_wall_raw)
            if (
                call_wall == 0.0
                and r.get("iv_metrics")
                and hasattr(r["iv_metrics"], "gex_max_call_wall")
            ):
                val = getattr(r["iv_metrics"], "gex_max_call_wall", 0.0)
                if val is not None:
                    call_wall = _safe_float(val)

            # 動態判定共振狀態
            vpoc_raw = (
                r.get("volume_poc")
                if r.get("volume_poc") is not None
                else r.get("dp_poc")
            )
            volume_poc = _safe_float(vpoc_raw)
            is_magnetic = False
            if price_val > 0 and magnet_strike > 0 and put_wall > 0 and volume_poc > 0:
                dev = abs(price_val - magnet_strike) / magnet_strike
                if (
                    dev > 0.10
                    and price_val >= put_wall
                    and abs(volume_poc - put_wall) / put_wall < 0.01
                ):
                    is_magnetic = True

            # 負 Gamma／結構轉弱時 Max Pain 磁吸不成立；須在標籤前判定
            struct_ctx = _extract_radar_structural_context(r)
            gamma_flip = _safe_float(struct_ctx.get("gamma_flip"), 0.0)
            overhead_neg_swamp: Optional[tuple[float, float]] = struct_ctx.get(
                "overhead_neg_swamp"
            )
            overhead_neg_swamp_raw: Any = struct_ctx.get("overhead_neg_swamp_raw")
            has_overhead_neg_swamp = bool(struct_ctx.get("has_overhead_neg_swamp"))
            pw_gex_val: Optional[float] = struct_ctx.get("put_wall_gex")
            near_neg_put_wall = bool(struct_ctx.get("near_neg_put_wall"))
            psq_matrix = struct_ctx.get("psq_matrix")
            w_mom: Optional[float] = struct_ctx.get("w_momentum")
            d3_mom: Optional[float] = struct_ctx.get("d3_momentum")
            m15_mom: Optional[float] = struct_ctx.get("m15_momentum")
            m15_color: Optional[str] = struct_ctx.get("m15_color")

            net_gex = 0.0
            if "gex_profile_data" in r and isinstance(r["gex_profile_data"], dict):
                net_gex = _safe_float(r["gex_profile_data"].get("net_gex"))
            elif "gex_metrics" in r and isinstance(r["gex_metrics"], dict):
                net_gex = _safe_float(r["gex_metrics"].get("net_gex"))
            is_neg_gamma = (
                net_gex < 0
                or (put_wall > 0 and price_val > 0 and price_val < put_wall)
                or (gamma_flip > 0 and price_val > 0 and price_val < gamma_flip)
            )
            # 賣 Put 禁令：負 Gamma／GEX 未知／IVR 未知或 > 80／財報窗內
            gex_unknown = _radar_gex_unknown(r)
            put_sell_blocked = (
                is_neg_gamma
                or gex_unknown
                or iv_rank_val is None
                or iv_rank_val > 80.0
                or _radar_earnings_within_window(r, r.get("iv_metrics"))
            )
            raw_radar_cache_early = r.get("radar_cache")
            raw_radar_cache_dp = (
                raw_radar_cache_early.get("dp")
                if isinstance(raw_radar_cache_early, dict)
                else None
            )
            dp_eff = _to_float_or_none(
                dp_raw if dp_raw is not None else raw_radar_cache_dp
            )
            magnet_suppressed = (
                is_neg_gamma
                or (dp_eff is not None and dp_eff <= -5.0)
                or (
                    w_mom is not None
                    and w_mom < 0.0
                    and d3_mom is not None
                    and d3_mom < 0.0
                )
                or (m15_mom is not None and m15_mom < 0.0)
                or m15_color == "DarkBlue"
                or near_neg_put_wall
                or has_overhead_neg_swamp
            )

            # 判定狀態標籤 (透過 InsightsEngine 核心風控鐵律)
            status_label = ""
            if is_magnetic:
                status_label = "[🧲 共振磁吸]"
            elif max_pain_strike > 0 or mp_magnet:
                if is_neg_gamma and risk_dist <= -5.0:
                    status_label = "負Gamma超跌 ⚠️"
                elif is_neg_gamma and risk_dist < 0.0:
                    status_label = "負Gamma ⚠️"
                elif magnet_suppressed and risk_dist <= -5.0:
                    status_label = "結構未止跌 ⚠️"
                elif magnet_suppressed and risk_dist < 0.0:
                    status_label = "動能轉弱 ⚠️"
                elif mp_magnet is None:
                    status_label = "正常運行"
                elif magnet_dist < -10.0:
                    status_label = "超跌磁吸 🚀"
                elif magnet_dist < 0.0:
                    status_label = "磁吸回升"
                elif magnet_dist <= 15.0:
                    status_label = "需防壓回 ⚠️"
                else:  # > 15.0
                    status_label = "籌碼斷層 ⚠️"
            else:
                status_label = "正常運行"

            # -- D-MP 動態阻斷機制與 InsightsEngine --
            # 解析 UOA
            uoa_list = r.get("uoa") or []
            uoa_calls_vol = sum(
                u.get("volume", 0) for u in uoa_list if u.get("type") == "CALL"
            )
            uoa_puts_vol = sum(
                u.get("volume", 0) for u in uoa_list if u.get("type") == "PUT"
            )
            uoa_institutional_short_call = (
                uoa_puts_vol > (uoa_calls_vol * 1.5) and uoa_puts_vol > 0
            )

            # 解析 Term Structure
            term_structure = 1.0
            if (
                iv_metrics
                and hasattr(iv_metrics, "term_structure_ratio")
                and getattr(iv_metrics, "term_structure_ratio")
            ):
                term_structure = float(getattr(iv_metrics, "term_structure_ratio"))
            elif isinstance(iv_metrics, dict) and iv_metrics.get(
                "term_structure_ratio"
            ):
                val = iv_metrics.get("term_structure_ratio")
                term_structure = float(val) if val is not None else 1.0

            # 判斷 has_positive_gamma_support: 盤中週選主導時取消正 Gamma 支撐
            has_positive_gamma_support = (not weekly_dominated) and (
                net_gex > 10_000_000
            )
            if weekly_dominated and weekly_share is not None:
                insights.append(
                    f"• {BADGE_WEEKLY_DOMINATED} 佔比 {weekly_share * 100:.0f}%"
                )
            sqz_mom_val = _safe_float((r.get("psq_result") or {}).get("momentum", 0.0))

            vol_pcr = (
                _safe_float(r.get("volume_pcr"))
                if r.get("volume_pcr") is not None
                else None
            )
            pos_gex_below = (
                _safe_float(r.get("positive_gex_below"))
                if r.get("positive_gex_below") is not None
                else None
            )
            _gpd = r.get("gex_profile_data")
            adv_dollar_20d = (
                _gpd.get("adv_dollar_20d") if isinstance(_gpd, dict) else None
            )
            pw_class = classify_putwall_gex(pw_gex_val, adv_dollar_20d)
            vp_dict = r.get("vp_data")
            lvn_p = (
                _safe_float(vp_dict.get("lvn")) if isinstance(vp_dict, dict) else 0.0
            )
            hvn_p = (
                _safe_float(vp_dict.get("hvn")) if isinstance(vp_dict, dict) else 0.0
            )
            skew_val = _safe_float(r.get("skew"), 0.0)
            # 分位未知時為 None (跳過該指標)，不再補 50 冒充「中性」。
            skew_percentile_val: Optional[float] = (
                _safe_float(r.get("skew_percentile"))
                if r.get("skew_percentile") is not None
                else None
            )

            risk_ctx = RiskInsightsContext(
                symbol=sym,
                current_price=price_val,
                put_wall=put_wall,
                net_gex_status="NEGATIVE_GAMMA_ZONE"
                if is_neg_gamma
                else "POSITIVE_GAMMA",
                term_structure=term_structure,
                uoa_institutional_short_call=uoa_institutional_short_call,
                # iv_rank_val 上游一律為 0~100 百分點 (IVMetrics 已 clamp)；
                # 舊的 `> 1.0 才除 100` 啟發式會把 IVR 0.9% 當成 90%。
                iv_rank=iv_rank_val / 100.0 if iv_rank_val is not None else 0.0,
                max_pain_deviation_pct=(magnet_dist if mp_magnet else dist_pct) / 100.0,
                can_trade_spreads=ctx_db.can_trade_spreads,
                cash_reserve_protection=ctx_db.cash_reserve_protection,
                expected_move_lower=em_low if em_weekly > 0 and em_low > 0 else None,
                expected_move_upper=em_high if em_weekly > 0 and em_high > 0 else None,
                sqz_mom=sqz_mom_val,
                has_positive_gamma_support=has_positive_gamma_support,
                cb_triggered=cb_triggered,
                volume_pcr=vol_pcr,
                skew_percentile=skew_percentile_val,
                lvn_price=lvn_p if lvn_p > 0 else None,
                hvn_price=hvn_p if hvn_p > 0 else None,
                positive_gex_below=pos_gex_below,
                overhead_neg_gex_swamp=overhead_neg_swamp,
                put_wall_gex=pw_gex_val,
                adv_dollar_20d=adv_dollar_20d,
            )

            override_dmp, override_status, suggestion = (
                InsightsEngine.generate_cro_insight(risk_ctx)
            )
            # 沒有 DTE 合格的痛點時，不呈現任何「痛點區間」判讀
            if mp_magnet is None:
                if override_dmp == "[底牆測試 / 痛點區間]":
                    override_dmp = None
                if override_status == "價格接近最大痛點，維持震盪":
                    override_status = None

            if override_dmp:
                if override_status:
                    # Append the warning if it's not already somewhat present
                    if override_dmp.strip("[]") not in override_status:
                        override_status = f"{override_status} {override_dmp}"
                else:
                    override_status = override_dmp

            if override_status:
                status_label = override_status
                if "🛑" in status_label or "🚨" in status_label:
                    embed.color = 0xE74C3C  # 高危警報紅色
                elif "⚖️" in status_label:
                    if embed.color.value != 0xE74C3C:
                        embed.color = 0x3498DB  # 資訊藍色

            # Local Rules: 聯動警示 insights
            if (max_pain_strike > 0 or mp_magnet) and price_val > 0:
                if em_weekly > 0 and price_val <= em_low * 1.02 and risk_dist < -3.0:
                    matched_order = next(
                        (
                            o
                            for o in user_orders
                            if o["symbol"].upper() == sym
                            and o.get("side", "BUY") == "BUY"
                        ),
                        None,
                    )
                    if is_neg_gamma:
                        # 負 Gamma 下 Max Pain 磁吸不成立：否決多頭磁吸／限價捕獵建議
                        if matched_order:
                            reason = (
                                "負 Gamma 環境 Max Pain 磁吸不成立"
                                if mp_magnet
                                else "負 Gamma 環境"
                            )
                            insights.append(
                                f"• ⚠️ {reason}，既有限價買單 ID: {matched_order['id']} (${matched_order['limit_price']:.2f}) 建議重新評估。"
                            )
                    elif magnet_suppressed:
                        if matched_order:
                            insights.append(
                                f"• ⚠️ 結構／動能未止跌{'，Max Pain 磁吸不成立' if mp_magnet else ''}，既有限價買單 ID: {matched_order['id']} (${matched_order['limit_price']:.2f}) 建議重新評估。"
                            )
                        else:
                            insights.append(
                                f"• ⚠️ 價格逼近本週波動下緣 (${em_low:.2f})，但結構／動能未止跌{'，痛點磁吸不成立' if mp_magnet else ''}，勿抄底。"
                            )
                    elif mp_magnet is None or magnet_dist >= -3.0:
                        pass
                    elif matched_order:
                        insights.append(
                            f"• 🚀 價格已極度逼近本週波動下緣 (${em_low:.2f})，且距離 Max Pain 有 {magnet_dist:+.1f}% 的多頭磁吸引力，系統已自動激活 ID: {matched_order['id']} 坑底捕獸夾 (${matched_order['limit_price']:.2f})。"
                        )
                    else:
                        insights.append(
                            f"• 🚀 價格已極度逼近本週波動下緣 (${em_low:.2f})，且距離 Max Pain 有 {magnet_dist:+.1f}% 的多頭磁吸引力，建議部署限價捕獵。"
                        )

            radar_cache = r.get("radar_cache")
            if not isinstance(radar_cache, dict):
                radar_cache = {}

            # 連動 SQZ MOM 擠壓蓄力 (Squeeze Momentum)
            psq_result = r.get("psq_result") or {}
            (
                sqz_dir,
                sqz_is_squeezing,
                sqz_mom,
                sqz_missing,
                is_sqz_expanding,
            ) = _resolve_psq_state(r)
            (
                net_gex_meta,
                call_wall_meta,
                prev_call_wall_meta,
                _,
                reanchored_up_meta,
            ) = _extract_radar_gex_and_callwall_meta(r)
            is_skew_exempt = is_long_gamma_sqz_callwall_exempt(
                net_gex_meta,
                sqz_mom if not sqz_missing else None,
                call_wall=call_wall_meta if call_wall_meta > 0 else None,
                previous_call_wall=(
                    prev_call_wall_meta if prev_call_wall_meta > 0 else None
                ),
                call_wall_reanchored_up=reanchored_up_meta,
                is_sqz_expanding=is_sqz_expanding,
                **_skew_exempt_structural_kwargs(struct_ctx),
            )
            if weekly_dominated:
                is_skew_exempt = False
            is_priority_one = is_skew_exempt and macro_allows_priority(effective_macro)

            # 穿透式 UOA 與偏離度聯動判定：當偏離度顯著時 (例如 |dist_pct| > 10%)
            # 磁吸痛點偏離夠大才用它（可作磁吸判讀）；否則主痛點偏離夠大時仍須呼叫
            # 以保留風險指引（以主痛點判定防禦方向），但刪去痛點子句。
            insight_uses_magnet = mp_magnet is not None and abs(magnet_dist) > 10.0
            insight_mp = magnet_strike if insight_uses_magnet else max_pain_strike
            has_mp_insight = insight_uses_magnet or (
                max_pain_strike > 0 and price_val > 0 and abs(dist_pct) > 10.0
            )
            if has_mp_insight:
                data = {
                    "symbol": sym,
                    "spot": price_val,
                    "max_pain": insight_mp,
                    "put_wall": put_wall,
                    "call_wall": call_wall_meta if call_wall_meta > 0 else None,
                    "previous_call_wall": (
                        None
                        if weekly_dominated
                        else (prev_call_wall_meta if prev_call_wall_meta > 0 else None)
                    ),
                    "call_wall_reanchored_up": (
                        False if weekly_dominated else reanchored_up_meta
                    ),
                    # 缺值傳 None（不得以 0.0 冒充），建議函式才擋得住賣 Put
                    "net_gex": None if gex_unknown else net_gex_meta,
                    "earnings_lockout": _radar_earnings_within_window(
                        r, r.get("iv_metrics")
                    ),
                    "sqz_momentum": sqz_mom if not sqz_missing else None,
                    "is_sqz_expanding": is_sqz_expanding,
                    "market_regime": (
                        "NORMAL"
                        if (
                            macro_allows_priority(effective_macro)
                            and not weekly_dominated
                        )
                        else None
                    ),
                    "gex_status": "NEGATIVE_GAMMA_ZONE"
                    if is_neg_gamma
                    else "POSITIVE_GAMMA",
                    "gamma_flip": gamma_flip if gamma_flip > 0.0 else None,
                    "put_wall_gex": pw_gex_val,
                    "dp": dp_eff,
                    "overhead_neg_gex_swamp": overhead_neg_swamp_raw,
                    "psq_matrix": psq_matrix,
                    "uoa_calls_vol": uoa_calls_vol,
                    "uoa_puts_vol": uoa_puts_vol,
                    "skew_percentile": r.get("skew_percentile"),
                    "iv_rank": iv_rank_val,
                }

                # Skew 分位未知時維持 None (insight_generator 跳過該指標)；
                # 過去依 skew 正負號捏造 75/25/50 分位。
                insight_str = _strip_sym_prefix(
                    compute_realtime_insights(
                        data, magnet_available=insight_uses_magnet
                    ),
                    sym,
                )
                if not insight_uses_magnet:
                    insight_str = _strip_unqualified_pain(insight_str)
                if insight_str:
                    insights.append(insight_str)

            # --- 新增：UOA Barrier Index (做市商實質封頂/地板) ---
            # 封頂只認現價「上方」的 CALL、地板只認現價「下方」的 PUT，且取最近
            # 的一檔；履約價已在現價另一側 (價內) 不構成阻力/支撐。
            # 觸發時只把 SQZ 方向降級為中性，不改動能數值——表格、警示、戰術建議
            # 共用同一個 sqz_mom，避免過去 `sqz_mom - 1.0` 造成的 1.0 落差。
            uoa_list_safe = r.get("uoa") or []
            uoa_barrier_cap: Optional[float] = None
            uoa_barrier_floor: Optional[float] = None
            uoa_dir_downgraded = False

            for u in uoa_list_safe:
                u_vol = float(u.get("volume", 0) or 0)
                u_oi = float(u.get("oi", 0) or 0)
                u_type = u.get("type", "")
                u_strike = float(u.get("strike", 0.0) or 0.0)

                if price_val > 0 and u_oi > 0 and u_vol > 5 * u_oi and u_vol > 10000:
                    if u_type == "CALL" and u_strike > price_val:
                        if uoa_barrier_cap is None or u_strike < uoa_barrier_cap:
                            uoa_barrier_cap = u_strike
                    elif u_type == "PUT" and 0 < u_strike < price_val:
                        if uoa_barrier_floor is None or u_strike > uoa_barrier_floor:
                            uoa_barrier_floor = u_strike

            if uoa_barrier_cap is not None and sqz_mom > 0:
                if sqz_dir == "🟢":
                    sqz_dir = "⚪"
                uoa_dir_downgraded = True
                insights.append(
                    f"• 🧱 偵測到上方 ${uoa_barrier_cap:.2f} 存在實質硬封頂 (Volume > 5x OI)，SQZ 多頭動能方向已降級為中性。"
                )

            if uoa_barrier_floor is not None and sqz_mom < 0:
                if sqz_dir == "🔴":
                    sqz_dir = "⚪"
                uoa_dir_downgraded = True
                insights.append(
                    f"• 🧱 偵測到下方 ${uoa_barrier_floor:.2f} 存在實質硬地板 (Volume > 5x OI)，SQZ 空頭動能方向已降級為中性。"
                )

            # --- 新增：多週期 Max Pain 引力階梯 (Multi-DTE Gravity Filter) ---
            month_max_pains = r.get("month_max_pains") or []
            mp_gravity_strong_down = False
            if price_val > 0:
                for mp_entry in month_max_pains:
                    exp_str = mp_entry.get("expiry")
                    if exp_str:
                        try:
                            exp_dt = datetime.strptime(exp_str, "%Y-%m-%d").date()
                            dte = market_time.days_to_expiry_et(exp_dt)
                            mp_val = float(mp_entry.get("max_pain", 0.0) or 0.0)
                            if mp_val > 0 and MAGNET_MIN_DTE <= dte <= 14:
                                dev = (price_val - mp_val) / mp_val * 100
                                if dev > 10.0:
                                    insights.append(
                                        f"• 🧲 遠期痛點 (DTE {dte}, ${mp_val:.2f}) 正乖離高達 +{dev:.1f}%，上方空間受限，觸發【下行磁吸預警】。"
                                    )
                                    if (
                                        "正常運行" in status_label
                                        or "磁吸回升" in status_label
                                    ):
                                        status_label = "下行磁吸預警 ⚠️"
                                    mp_gravity_strong_down = True
                                    break
                        except Exception:
                            pass

            # --- 新增：SQZ - Skew 結構背離過濾器 (Micro-Divergence Gate) ---
            skew_raw = r.get("skew_percentile")
            skew_percentile_val = float(skew_raw) if skew_raw is not None else None

            if (
                not is_skew_exempt
                and sqz_mom > 0
                and skew_percentile_val is not None
                and skew_percentile_val > SKEW_DIVERGENCE_HIGH_PERCENTILE
            ):
                status_label = "🚫 偽突破 (嚴禁單腿看多)"
                embed.color = 0xE74C3C
                insights.append(
                    f"• 🚨 SQZ 呈現多頭但 Skew 分位極端 ({skew_percentile_val:.1f}%)，判定為散戶追高/機構偷買 Put 防禦之偽突破，【已封鎖單腿看多建議】。"
                )
            elif (
                is_skew_exempt
                and skew_percentile_val is not None
                and skew_percentile_val > SKEW_DIVERGENCE_HIGH_PERCENTILE
                and not has_mp_insight
            ):
                insights.append(
                    f"• 🟢 LONG_GAMMA + SQZ 擴張 + CallWall 上移，豁免高 Skew ({skew_percentile_val:.1f}%) 偽突破/防洗盤封鎖"
                    + (f"（{PRIORITY_TRACKING_BADGE}）" if is_priority_one else "")
                    + "。"
                )

            # 訊號融合層嚴格布林 AND-gate (Entry Trigger)
            # 須在牆體警示之前算出：CallWall 軋空警示與下方灰階戰術建議共用同一個
            # 判定，避免警示寫「現貨重砲攻擊」而戰術建議卻是「保持觀察」。
            # 「現貨重砲」等進場建議須四規則同時成立才可輸出激進語句，
            # 任一規則為 False 僅能降級為「保持觀察」或「禁止進場」。
            oi_pcr_val = (
                _safe_float(r.get("oi_pcr")) if r.get("oi_pcr") is not None else None
            )
            raw_sto_records = r.get("sto_cap_records")
            sto_cap_records = tuple(raw_sto_records) if raw_sto_records else ()
            confirmed_sto_cap = confirmed_cap_strike(
                sto_cap_records, price_val, as_of=today_ny
            )
            rule1_no_sto_veto = confirmed_sto_cap is None
            if "sto_tracking_enabled" in r or "sto_cap_records_ok" in r:
                sto_note = sto_tracking_note(
                    bool(r.get("sto_tracking_enabled", True)),
                    bool(r.get("sto_cap_records_ok", True)),
                )
                if sto_note == TEXT_STO_UNTRACKED:
                    page_sto_untracked = True
                elif sto_note == TEXT_STO_UNKNOWN:
                    insights.append(f"• ⚠️ {TEXT_STO_UNKNOWN}")

            gex_prof_data_dict = r.get("gex_profile_data")
            gex_profile_gate = (
                gex_prof_data_dict.get("gex_profile", {})
                if isinstance(gex_prof_data_dict, dict)
                else {}
            ) or {}
            gamma_flip_est_gate = estimate_symbol_gamma_flip(
                gex_profile_gate, price_val
            )
            from database.cache import get_kv_cache

            prev_iv_rank_gate = get_kv_cache(f"iv_rank_prev_{sym.upper()}")
            iv_rising_with_price_gate = (
                prev_iv_rank_gate is not None
                and iv_rank_val is not None
                and iv_rank_val > float(prev_iv_rank_gate)
            )
            crossed_gamma_flip_up_gate = (
                gamma_flip_est_gate > 0
                and price_val > gamma_flip_est_gate
                and net_gex > 0
            )
            pcr_confirms_gate = oi_pcr_val is not None and oi_pcr_val >= 1.0
            rule2_gamma_flip_squeeze = (
                crossed_gamma_flip_up_gate
                and pcr_confirms_gate
                and iv_rising_with_price_gate
            )

            # Rule 3 刻意採用「成交量 PCR」而非 Rule 2 已使用的「未平倉 OI PCR」：
            # OI PCR>=1.0 是 Rule 2 判定軋空籌碼燃料是否存在的必要條件，若 Rule 3
            # 也對同一個 OI PCR 要求 <1.0，會與 Rule 2 邏輯矛盾導致此 AND-gate 永
            # 遠無法為真。改採當日實際成交流的 Volume PCR，並沿用本函式既有的
            # 破位殺盤閾值 (>=1.2，見「案例 1」)，確認當日盤中賣壓未惡化。
            rule3_pcr_ok = vol_pcr is None or vol_pcr < 1.2
            rule4_term_structure_ok = term_structure <= 1.05

            entry_trigger_confirmed = (
                rule1_no_sto_veto
                and rule2_gamma_flip_squeeze
                and rule3_pcr_ok
                and rule4_term_structure_ok
            )

            # 連動 GEX PutWall (做市商底牆) / CallWall (做市商頂牆)
            # 兩道牆的「逼近」判定各自獨立時，在窄幅履約價密集區會同時觸發多空
            # 對立的警示 (例如 PW 327.5 / CW 330 / 現價 330.32)。兩者同時成立時以
            # 區間相對位置 (Spot−PW)/(CW−PW) 決定只發哪一側；牆體倒掛 (CW≤PW)
            # 時改以距離較近者為準。
            walls_active = price_val > 0 and not is_fixed_income
            pw_dist = (
                (price_val - put_wall) / put_wall * 100
                if walls_active and put_wall > 0
                else None
            )
            has_putwall_warning = any("PutWall" in msg for msg in insights)
            pw_near = (
                pw_dist is not None and 0 <= pw_dist <= 2.0 and not has_putwall_warning
            )
            cw_bullish = (
                walls_active
                and call_wall > 0
                and price_val >= call_wall * 0.98
                and sqz_mom > 0
            )
            cw_capped = (
                walls_active
                and call_wall > 0
                and price_val >= call_wall
                and sqz_mom <= 0
            )
            cw_near = cw_bullish or cw_capped
            wall_pos_note = ""
            if pw_near and cw_near:
                if call_wall > put_wall:
                    wall_pos = (price_val - put_wall) / (call_wall - put_wall)
                    prefer_call_side = wall_pos >= 0.5
                    wall_pos_note = f"，區間位置 {wall_pos:.0%}"
                else:
                    prefer_call_side = abs(price_val - call_wall) < abs(
                        price_val - put_wall
                    )
                if prefer_call_side:
                    pw_near = False
                else:
                    cw_bullish = cw_capped = False

            if pw_near and pw_class == "助跌":
                insights.append(
                    f"• 🛡️ 價格已逼近 GEX PutWall (${put_wall:.2f}{wall_pos_note})，但該履約價淨 GEX 為負，屬助跌區而非承接支撐，跌破後做市商避險將加劇賣壓。"
                )
            elif pw_near:
                insights.append(
                    f"• 🛡️ 價格已逼近 GEX PutWall 做市商底牆 (${put_wall:.2f}{wall_pos_note})，此處具備強大流動性支撐，若有效跌破將觸發 Delta 負向螺旋。"
                )
            elif (
                pw_dist is not None
                and pw_dist < 0
                and not has_putwall_warning
                and net_gex < 0
                and sqz_dir == "🔴"
            ):
                if vol_pcr is None or vol_pcr < 1.2:
                    insights.append(
                        f"• 🚨 價格已跌破 GEX PutWall 做市商底牆 (${put_wall:.2f})，進入 Delta 負向螺旋高風險區間，嚴防流動性踩踏。"
                    )

            # 行動建議與下方灰階戰術建議同一套 AND-gate 分支，兩處措辭不得互相矛盾
            if cw_bullish:
                if entry_trigger_confirmed:
                    cw_action = "提防軋空發動，現貨重砲攻擊"
                elif not rule1_no_sto_veto:
                    cw_action = "但偵測到 STO 物理封頂，機構鎖死上方空間，禁止進場"
                else:
                    cw_action = (
                        "進場訊號未全數共振 (Gamma Flip/PCR/IV 期限結構)，保持觀察"
                    )
                insights.append(
                    f"• 🟢 價格強勢逼近或突破 Call Wall (${call_wall:.1f}{wall_pos_note})，且 SQZ 動能偏多 ({sqz_mom:+.1f})，{cw_action}。"
                )
            elif cw_capped:
                cw_action = (
                    ("建議獲利落袋" if put_sell_blocked else "建議 Sell Put 獲利落袋")
                    if rule1_no_sto_veto
                    else "且偵測到 STO 物理封頂，禁止進場"
                )
                insights.append(
                    f"• 🔴 價格已觸及 Call Wall (${call_wall:.1f}{wall_pos_note}) 且 SQZ 動能轉弱 ({sqz_mom:+.1f})，面臨物理封頂壓力，{cw_action}。"
                )

            if psq_result and sqz_is_squeezing:
                if sqz_mom > 0:
                    insights.append(
                        f"• ⏱️ SQZ 正處於動能擠壓蓄力期 (Squeezing)，當前動能偏多 ({sqz_mom:+.1f})，建議關注向上突破機會。"
                    )
                elif sqz_mom < 0:
                    insights.append(
                        f"• ⏱️ SQZ 正處於動能擠壓蓄力期 (Squeezing)，當前動能偏空 ({sqz_mom:+.1f})，建議嚴防向下殺跌風險。"
                    )

            # 案例 1：STX 結構破位與 Volume PCR 殺盤背離警示
            if (
                put_wall > 0
                and price_val < put_wall
                and vol_pcr is not None
                and vol_pcr >= 1.2
            ):
                insights.append(
                    f"• 🚨 實體跌破 ${put_wall:.2f} PutWall，Volume PCR 飆升至 {vol_pcr:.2f} (順向搶購 Put 殺盤)，期權偏斜結構性背離，嚴禁抄底！"
                )

            # 案例 2：AMAT 跌穿 20日 LVN 真空區且正 Gamma 枯竭 / 負 Gamma 泥淖
            if (
                lvn_p > 0
                and price_val < lvn_p
                and put_wall > 0
                and price_val < put_wall
                and pos_gex_below is not None
                and pos_gex_below < 500_000.0
            ):
                insights.append(
                    f"• 📉 跌穿 20 日 LVN 真空區 (${lvn_p:.2f}) 且下方正 Gamma 枯竭，失守支撐易引發無量滑步暴跌！"
                )
            if (
                overhead_neg_swamp
                and overhead_neg_swamp[0] > 0
                and overhead_neg_swamp[1] <= -5_000_000.0
                and price_val < overhead_neg_swamp[0]
            ):
                sw_k, sw_gex = overhead_neg_swamp
                insights.append(
                    f"• 🪨 上方 ${sw_k:.1f} 聚集 {abs(sw_gex) / 1_000_000:.1f}M 負 Gamma 泥淖，反彈必遭壓制。"
                )

            # 案例 3：RCAT 薄弱紙牆 (無做市商深度)
            if pw_gex_val is not None and pw_class == "紙牆" and put_wall > 0:
                insights.append(
                    f"• ⚠️ 名義 PutWall (${put_wall:.2f}) 僅單薄 +{pw_gex_val / 1000:.0f}K GEX (無做市商深度)，過濾零星雜訊防假防守。"
                )

            # Volume Profile Level (hvn_price/lvn_price)
            # 安全讀取經交易日檢驗之 vp_data（優先重用上游 hvn_p / lvn_p，缺則安全回退 radar_cache）
            raw_vp = r.get("vp_data")
            vp_dict_safe: dict[str, Any] = raw_vp if isinstance(raw_vp, dict) else {}
            hvn = (
                hvn_p
                if hvn_p > 0
                else _safe_float(
                    vp_dict_safe.get("hvn"),
                    _safe_float(radar_cache.get("hvn_price"), 0.0),
                )
            )
            lvn = (
                lvn_p
                if lvn_p > 0
                else _safe_float(
                    vp_dict_safe.get("lvn"),
                    _safe_float(radar_cache.get("lvn_price"), 0.0),
                )
            )
            if lvn > 0 and abs(price_val - lvn) / lvn < 0.01:
                insights.append(
                    f"• 📉 價格接近 LVN 真空區 (${lvn:.2f})，注意突破或無支撐風險。"
                )
            if hvn > 0 and abs(price_val - hvn) / hvn < 0.01:
                insights.append(
                    f"• 📈 價格接近 HVN 密集區 (${hvn:.2f})，此處為籌碼換手重要支撐/壓力。"
                )

            # ---- 產生 Markdown 行 (高 Alpha 欄位) ----
            # 2. IV Rank & Skew (未知時為 None，相關判斷一律跳過)
            iv_rank_val = None
            if iv_metrics:
                if hasattr(iv_metrics, "iv_rank"):
                    iv_rank_val = (
                        float(iv_metrics.iv_rank)
                        if iv_metrics.iv_rank is not None
                        else None
                    )
                elif isinstance(iv_metrics, dict):
                    ivr_raw = iv_metrics.get("iv_rank")
                    iv_rank_val = float(ivr_raw) if ivr_raw is not None else None
            skew_val = _safe_float(r.get("skew"), 0.0)
            # 分位未知時為 None (跳過該指標)，不再補 50 冒充「中性」。
            skew_percentile_val = (
                _safe_float(r.get("skew_percentile"))
                if r.get("skew_percentile") is not None
                else None
            )

            # 3. EM Z-Score
            em_z_score_str = "N/A"
            z_score = None
            if em_weekly > 0 and (em_high - em_low) > 0 and not is_fixed_income:
                pos_pct = (price_val - em_low) / (em_high - em_low) * 100
                z_score = (pos_pct - 50.0) / 50.0
                em_z_score_str = f"{z_score:+.2f}σ"

            # 4. G-Wall / P-Wall & Neg-GEX Distance
            p_wall_disp = float(put_wall_display)
            if p_wall_disp > 0:
                if pw_class == "助跌":
                    p_wall_str = f"${p_wall_disp:.1f}(助)"
                elif pw_class == "紙牆":
                    p_wall_str = f"${p_wall_disp:.1f}(薄)"
                else:
                    p_wall_str = f"${p_wall_disp:.1f}"
                if put_wall_is_proxy:
                    # R5：Max Pain×0.9 代理值，非 GEX 實測 PutWall
                    p_wall_str += "*"
                    page_has_proxy_put_wall = True
            else:
                p_wall_str = "N/A"

            if (
                overhead_neg_swamp
                and overhead_neg_swamp[0] > 0
                and overhead_neg_swamp[1] <= -5_000_000.0
                and price_val < overhead_neg_swamp[0]
            ):
                sw_k = overhead_neg_swamp[0]
                c_wall_str = (
                    f"阻${sw_k:.0f}"
                    if call_wall == 0
                    else f"${call_wall:.1f}(阻${sw_k:.0f})"
                )
            else:
                c_wall_str = f"${call_wall:.1f}" if call_wall > 0 else "N/A"

            if (
                call_wall > 0
                or p_wall_disp > 0
                or (overhead_neg_swamp and overhead_neg_swamp[0] > 0)
            ):
                g_p_wall_str = f"{c_wall_str} / {p_wall_str}"
            else:
                g_p_wall_str = "N/A"

            if put_wall > 0 and price_val > 0:
                neg_gex_dist = (price_val - put_wall) / put_wall * 100
                neg_gex_str = f"{neg_gex_dist:+.1f}%"
            else:
                neg_gex_str = "N/A"

            # 4.1 STO 鎖死履約價 (STO Strikes & Density)
            sto_str = "N/A"
            uoa_list = r.get("uoa") or []

            # --- 新增：DTE≥7 實質機構買盤支撐判定 (沿用 heartbeat.py 的
            # is_uoa_aligned 定義：BTO CALL 或 STO PUT 視為機構買方力量) ---
            has_dte7_institutional_buy_support = False
            for uoa_item in uoa_list:
                if not isinstance(uoa_item, dict):
                    continue
                if is_uoa_direction_flipped(uoa_item):
                    continue
                action_str = str(uoa_item.get("action", ""))
                opt_type = str(uoa_item.get("type", "")).upper()
                exp_str = uoa_item.get("expiry")
                if not exp_str:
                    continue
                try:
                    item_exp_dt = datetime.strptime(exp_str, "%Y-%m-%d").date()
                    item_dte = market_time.days_to_expiry_et(item_exp_dt)
                except Exception:
                    continue
                if item_dte >= 7 and (
                    ("BTO" in action_str and opt_type == "CALL")
                    or ("STO" in action_str and opt_type == "PUT")
                ):
                    has_dte7_institutional_buy_support = True
                    break

            sto_uoa_items = [
                u
                for u in uoa_list
                if isinstance(u, dict)
                and not is_uoa_direction_flipped(u)
                and "STO" in str(u.get("action", "")).upper()
                and _radar_sto_eligible(u)
            ]
            sto_strikes_raw = radar_cache.get("sto_strikes")
            sto_strikes_filtered = (
                [
                    s
                    for s in sto_strikes_raw
                    if isinstance(s, dict)
                    and not is_uoa_direction_flipped(s)
                    and _radar_sto_eligible(s)
                ]
                if isinstance(sto_strikes_raw, list)
                else sto_strikes_raw
            )
            sto_cell = _format_sto_cell(sto_uoa_items, price_val) or _format_sto_cell(
                sto_strikes_filtered, price_val
            )
            if sto_cell:
                sto_str = sto_cell
            else:
                sto_density = radar_cache.get("straddle_sto_density")
                if sto_density is not None:
                    sto_str = f"{_safe_float(sto_density) * 100:.1f}%"

            # 4.2 IV 階級、期限結構與策略匹配 (具備負 Gamma 踩踏區風控熔斷)
            is_iv_backwardation = term_structure > 1.05
            earnings_soon = _radar_earnings_within_window(r, iv_metrics)
            if is_iv_backwardation:
                if earnings_soon:
                    iv_strategy_str = "⚠️財報事件期"
                else:
                    iv_strategy_str = "⚠️期限倒掛"
                    page_has_macro_backwardation = True
            elif is_neg_gamma:
                iv_strategy_str = "🔴禁賣Put"
            elif iv_rank_val is not None and iv_rank_val < 15.0:
                iv_strategy_str = "🔴CSP 禁售"
            elif iv_rank_val is None:
                iv_strategy_str = "⚪IVR 資料不足"
            elif earnings_soon:
                iv_strategy_str = "⚠️財報事件期"
            elif gex_unknown:
                iv_strategy_str = "⚪GEX 資料不足"
            elif iv_rank_val > 80.0:
                iv_strategy_str = "⚠️高IV禁賣Put"
            elif pw_class == "助跌":
                iv_strategy_str = "⚠️牆助跌"
            else:
                iv_strategy_str = "🟢適宜賣方"

            # 5. Top UOA
            top_uoa_str = "N/A"
            if uoa_list or sto_cell:
                page_has_uoa = True
            if uoa_list:
                top_u = uoa_list[0]
                u_type = (
                    "C" if str(top_u.get("type", "C")).upper().startswith("C") else "P"
                )
                u_strike = float(top_u.get("strike", 0.0) or 0.0)
                u_vol = float(top_u.get("volume", 0.0) or 0.0)
                u_action_raw = str(top_u.get("action", "BTO"))
                if "STO" in u_action_raw.upper():
                    u_action = "STO"
                    icon = "🛡️"
                elif "BTO" in u_action_raw.upper():
                    u_action = "BTO"
                    icon = "🔥"
                else:
                    u_action = str(top_u.get("trade_type", "SWEEP")).upper()
                    icon = "🚀"
                expiry_raw = str(top_u.get("expiry", ""))
                expiry_short = (
                    expiry_raw[5:].replace("-", "/")
                    if len(expiry_raw) >= 10
                    else expiry_raw
                )
                vol_k = f"{u_vol / 1000.0:.0f}k" if u_vol >= 1000 else f"{u_vol:.0f}"
                if is_uoa_direction_flipped(top_u):
                    top_uoa_str = (
                        f"⚠️ {expiry_short} ${u_strike:.1f}{u_type} "
                        f"({UOA_DIRECTION_FLIP_TAG})"
                    )
                else:
                    top_uoa_str = f"{icon} {expiry_short} ${u_strike:.1f}{u_type} ({u_action} {vol_k})"

            # 6. 防洗盤絕對防守位 (Anti-Washout Stop Loss)
            atr_1d = _safe_float(r.get("atr_14"), 0.0)
            if atr_1d <= 0.0:
                atr_1d = _safe_float(r.get("atr_1d"), 0.0)
            atr_15m_res = resolve_atr_15m(_safe_float(r.get("atr_15m"), 0.0), atr_1d)
            # 與出場引擎軌道一同一公式 (docs/strategies/05 §2.2)：
            # PutWall − _MICROSTRUCTURE_SL_STRUCTURAL_ATR_MULT (0.5) × ATR_15m；
            # ATR 缺失時停損即錨點本身 (同 anti_washout.py)。過去雷達自用 1.5×，
            # 且缺 ATR 時改用 PutWall × 0.96，顯示的防守位比引擎實際停損寬 3 倍。
            if put_wall > 0:
                anti_washout_stop = round(
                    put_wall - _MICROSTRUCTURE_SL_STRUCTURAL_ATR_MULT * atr_15m_res,
                    2,
                )
            else:
                anti_washout_stop = 0.0

            # 7. 灰階戰術建議 (Multi-dimensional Gray-scale Evaluation)
            tactical_adv = "⚪ 區間震盪，觀察籌碼堆疊"
            if "破位順向殺盤" in status_label or (
                put_wall > 0
                and price_val < put_wall
                and vol_pcr is not None
                and vol_pcr >= 1.2
            ):
                tactical_adv = f"🚨 破位殺盤 (PCR {vol_pcr:.2f})，嚴防下殺"
            elif "跌穿LVN真空區" in status_label or (
                lvn_p > 0
                and price_val < lvn_p
                and put_wall > 0
                and price_val < put_wall
                and pos_gex_below is not None
                and pos_gex_below < 500_000.0
            ):
                tactical_adv = f"🛑 跌穿LVN真空區(${lvn_p:.1f})，防無量滑步"
            elif "薄弱紙牆" in status_label or (
                pw_class == "紙牆" and put_wall > 0 and price_val >= put_wall
            ):
                tactical_adv = f"⚠️ ${put_wall:.1f} 僅單薄紙牆，無做市商深度"
            elif (
                skew_percentile_val is not None
                and skew_percentile_val >= SKEW_TRIPLE_CONFLUENCE_PERCENTILE
                and mp_gravity_strong_down
                and not has_dte7_institutional_buy_support
            ):
                status_label = "三重結構性風險合流 🚨"
                tactical_adv = (
                    "🚨 三重結構性風險合流：避險背離+痛點引力+機構真空，嚴禁抄底"
                )
                insights.append(
                    f"• 🚨 Skew 避險分位 {skew_percentile_val:.0f}% 極端背離，疊加 Max Pain 向下引力，且無 DTE≥7 機構買盤護航，結構性風險合流。"
                )
            elif (
                not is_skew_exempt
                and skew_percentile_val is not None
                and skew_percentile_val > SKEW_HIGH_DEFENSE_PERCENTILE
            ):
                tactical_adv = "🛑 防洗盤處置，嚴守 15 分鐘實體 K 線撤退線"
            elif z_score is not None and (z_score > 0.9 or z_score < -0.9):
                tactical_adv = "🟡 貼近 EM 頂/底緣，停損墊高或觀察突破"
            elif call_wall > 0 and price_val >= call_wall * 0.98 and sqz_mom > 0:
                if entry_trigger_confirmed:
                    tactical_adv = f"🟢 撕裂 ${call_wall:.1f} 發動軋空，現貨重砲"
                elif not rule1_no_sto_veto:
                    tactical_adv = "⛔ 禁止進場：偵測到 STO 物理封頂，機構鎖死上方空間"
                else:
                    tactical_adv = "🟡 保持觀察：訊號未全數共振（Gamma Flip/PCR/IV 期限結構未同步確認）"
            elif call_wall > 0 and price_val >= call_wall and sqz_mom <= 0:
                if not rule1_no_sto_veto:
                    tactical_adv = "⛔ 禁止進場：偵測到 STO 物理封頂，機構鎖死上方空間"
                else:
                    take_profit = (
                        "獲利落袋" if put_sell_blocked else "Sell Put 獲利落袋"
                    )
                    tactical_adv = f"🔴 ${call_wall:.1f} 物理封頂，{take_profit}"
            elif put_wall > 0 and price_val < put_wall:
                # 「護航網」必須有實質支撐：正 Gamma 深度或 DTE≥7 機構買盤。
                # 過去另含「有 GEX profile」(幾乎恆真) 與「IVR<60 且期限結構正常」
                # (那是波動率環境，不是支撐)，使跌破底牆的標的仍被建議續抱。
                if price_val >= anti_washout_stop and (
                    has_positive_gamma_support or has_dte7_institutional_buy_support
                ):
                    tactical_adv = f"🟡 護航網支撐，現貨續抱，防守退至 ${anti_washout_stop:.2f} (嚴守15分K收盤)"
                elif iv_rank_val is not None and iv_rank_val >= 80.0:
                    tactical_adv = "🟡 跌破底牆，暫泊 VOO 或僅以持股 Covered Call 防禦"
                elif anti_washout_stop > 0 and price_val >= anti_washout_stop:
                    tactical_adv = f"🔴 跌破底牆 ${put_wall:.1f}，負 Gamma Delta 拋售風險，嚴守 ${anti_washout_stop:.2f} (15分K收盤)"
                else:
                    tactical_adv = f"🔴 跌破底牆 ${put_wall:.1f}，已破防守位，負 Gamma Delta 拋售風險"
            elif risk_dist <= -5.0 and is_neg_gamma:
                tactical_adv = (
                    "🔴 負 Gamma，痛點磁吸不成立，勿抄底"
                    if mp_magnet
                    else "🔴 負 Gamma，勿抄底"
                )
            elif risk_dist <= -5.0 and magnet_suppressed:
                tactical_adv = (
                    "⚠️ 結構／動能未止跌，痛點磁吸不成立，勿抄底"
                    if mp_magnet
                    else "⚠️ 結構／動能未止跌，勿抄底"
                )
            elif mp_magnet and magnet_dist <= -5.0:
                tactical_adv = f"🟢 超跌磁吸，預期向 ${magnet_strike:.1f} 收斂"
            elif mp_magnet and magnet_dist >= 10.0:
                tactical_adv = f"⚠️ 籌碼斷層，防範向 ${magnet_strike:.1f} 壓回"
            elif is_skew_exempt:
                tactical_adv = (
                    "🥇 #1 優先追蹤：高Skew豁免，現貨續抱"
                    if is_priority_one
                    else "🟢 高Skew豁免：正Gamma動能擴張，續抱追蹤"
                )

            freshness = assess_radar_row(r)
            raw_freshness_val = r.get("_freshness")
            raw_freshness_dict: Dict[str, Any] = (
                raw_freshness_val if isinstance(raw_freshness_val, dict) else {}
            )
            raw_gex_metrics_val = r.get("gex_metrics")
            raw_gex_metrics_dict: Dict[str, Any] = (
                raw_gex_metrics_val if isinstance(raw_gex_metrics_val, dict) else {}
            )
            raw_gex_prof_val = r.get("gex_profile_data")
            raw_gex_prof_dict: Dict[str, Any] = (
                raw_gex_prof_val if isinstance(raw_gex_prof_val, dict) else {}
            )
            if intraday:
                gex_stale_for_gate = bool(
                    raw_gex_metrics_dict.get("_is_stale_cache")
                    or raw_gex_prof_dict.get("_is_stale_cache")
                )
                raw_gex_age = raw_freshness_dict.get("gex_age_seconds")
            else:
                gex_stale_for_gate = r.get("gex_rth_snapshot_ok") is False
                raw_gex_age = None
            gex_age_for_gate: Optional[float] = (
                float(raw_gex_age)
                if isinstance(raw_gex_age, (int, float))
                and not isinstance(raw_gex_age, bool)
                else None
            )
            raw_uoa_age = r.get("uoa_age_seconds")
            uoa_age_for_gate: Optional[float] = (
                float(raw_uoa_age)
                if isinstance(raw_uoa_age, (int, float))
                and not isinstance(raw_uoa_age, bool)
                else None
            )
            degraded_reasons = data_fail_closed_reasons(
                intraday=intraday,
                gex_stale=gex_stale_for_gate,
                gex_age_seconds=gex_age_for_gate,
                uoa_missing=bool(r.get("uoa_fetch_failed") or r.get("uoa_missing")),
                uoa_age_seconds=uoa_age_for_gate,
                mp_degraded=freshness.mp_degraded,
                matrix=psq_matrix,
                # 固定收益標的沒有 GEX 曝險屬正常，不視為缺失
                gex_missing=bool(r.get("gex_missing")) and not is_fixed_income,
                uoa_unpolled=bool(r.get("uoa_unpolled")),
            )
            row_overridden = False
            if price_missing:
                # 缺報價時現價為 0.0，避免「0 < put_wall」誤判為跌破底牆警示
                tactical_adv = LABEL_DATA_DEGRADED
                override_data_count += 1
                row_overridden = True
            elif degraded_reasons:
                if is_cache_stale_only_reasons(degraded_reasons):
                    tactical_adv = cache_stale_tactical(tactical_adv)
                elif is_awaiting_data_only_reasons(degraded_reasons):
                    tactical_adv = awaiting_data_tactical(tactical_adv)
                else:
                    tactical_adv = data_degraded_tactical(tactical_adv)
                override_data_count += 1
                row_overridden = True
            elif macro_override_active(effective_macro) and not is_protective_alert(
                tactical_adv
            ):
                tactical_adv = LABEL_MACRO_OVERRIDE
                override_macro_count += 1
                row_overridden = True
            elif (
                intraday
                and is_below_vwap(
                    price_val if not price_missing else None, r.get("session_vwap")
                )
                and not is_protective_alert(tactical_adv)
            ):
                tactical_adv = LABEL_BELOW_VWAP
                override_vwap_count += 1
                row_overridden = True
            if weekly_dominated:
                override_weekly_count += 1
                row_overridden = True
            if row_overridden:
                overridden_rows_count += 1
                # 覆寫列不得再掛優先追蹤標記（表格前綴與聯動警示一致）
                is_priority_one = False
                insights[:] = [
                    text.replace(
                        f"（大盤轉正，列為 {PRIORITY_TRACKING_BADGE}）", ""
                    ).replace(f"（{PRIORITY_TRACKING_BADGE}）", "")
                    for text in insights
                ]

            if price_missing:
                price_str_md = "--"
            elif dp_raw is None:
                price_str_md = f"${price_val:.2f} (--%)"
            else:
                price_str_md = (
                    f"${price_val:.2f} ({'+' if dp_val >= 0 else ''}{dp_val:.2f}%)"
                )
            is_below_put_wall = put_wall > 0 and price_val > 0 and price_val < put_wall
            gex_pol = "-" if (net_gex < 0 or is_below_put_wall) else "+"
            g_p_wall_str = (
                f"({gex_pol}) {g_p_wall_str}" if g_p_wall_str != "N/A" else "N/A"
            )
            gp_neggex_str = (
                f"{g_p_wall_str} ({neg_gex_str})" if g_p_wall_str != "N/A" else "N/A"
            )
            sp_disp = (
                f"{skew_percentile_val:.0f}%"
                if skew_percentile_val is not None
                else "--%"
            )
            if vol_pcr is not None and vol_pcr >= 1.2:
                skew_pct_str = f"{sp_disp} (PCR:{vol_pcr:.2f}⚠️)"
            elif skew_val != 0.0:
                skew_pct_str = f"{sp_disp} ({skew_val:+.2f}%)"
            else:
                skew_pct_str = sp_disp

            mtf_res_str = _format_mtf_resonance_cell(
                r,
                radar_cache,
                sqz_dir,
                sqz_is_squeezing,
                sqz_mom,
                sqz_missing,
                uoa_dir_downgraded,
            )
            gex_profile_for_stop = (
                gex_prof_data_dict.get("gex_profile", {})
                if isinstance(gex_prof_data_dict, dict)
                else {}
            )
            if not isinstance(gex_profile_for_stop, dict):
                gex_profile_for_stop = {}
            support_strike_for_stop = nearest_positive_gex_support(
                gex_profile_for_stop, price_val
            )
            rr_stop_str = _format_rr_stop_cell(
                price_val,
                call_wall,
                r.get("atr_15m"),
                support_strike_for_stop,
                confirmed_sto_cap,
            )
            event_mp_str = _format_event_max_pain_cell(
                r,
                price_val,
                mp_data,
                month_max_pains,
                cb_triggered,
                is_fixed_income,
            )
            iv_em_z_str = f"{iv_strategy_str} / {em_z_score_str}"

            # 標的異常與偏離度視覺強連動標示 (⚠️ 快速識別)
            is_high_risk_or_anomaly = (
                abs(magnet_dist) > 10.0
                or is_neg_gamma
                or (bool(radar_cache.get("is_divergence")) and not is_skew_exempt)
                or (bool(radar_cache.get("is_skew_extreme")) and not is_skew_exempt)
                or any(mark in status_label for mark in ["⚠️", "🚨", "🛑"])
                or cb_triggered
            )
            # 資料新鮮度標示 (🕓)：與上方「結構性風險」⚠️ 刻意分開，避免把「資料只是
            # 舊了」和「真正的結構性風險」混為一談，誤導使用者過度反應舊資料。
            # 非交易時段單純的年齡過期屬正常 (🌙)；MP 過期／降級或斷路器觸發才是
            # 真正的資料品質問題，維持較強烈的警語 (判定見 _radar_freshness)。
            if freshness.is_benign_premarket:
                if sym not in premarket_syms:
                    premarket_syms.append(sym)
            elif freshness.is_stale:
                if freshness.is_genuine_degradation:
                    if all(sym != _s for _s, _ in degraded_notes):
                        degraded_notes.append((sym, freshness.compact_note()))
                else:
                    # 尚未補抓者沒有任何資料過期，不得列入逾時條列
                    if freshness.has_cache_stale and all(
                        sym != _s for _s, _ in cache_stale_notes
                    ):
                        cache_stale_notes.append((sym, freshness.expired_note()))
                    if freshness.has_unpolled and sym not in unpolled_syms:
                        unpolled_syms.append(sym)
            if not freshness.is_benign_premarket:
                page_has_cache_stale_row |= freshness.has_cache_stale
                page_has_unpolled_row |= freshness.has_unpolled
            if price_missing or (
                freshness.is_stale
                and not freshness.is_benign_premarket
                and freshness.is_genuine_degradation
            ):
                page_has_genuine_degraded_row = True
            risk_prefix = "⚠️" if is_high_risk_or_anomaly else ""
            freshness_prefix = (
                "🌙"
                if freshness.is_benign_premarket
                else "🕓"
                if freshness.is_stale
                else ""
            )
            priority_prefix = "🥇#1" if is_priority_one else ""
            sym_cell_md = (
                f"{priority_prefix}{risk_prefix}{freshness_prefix} {sym}".strip()
            )

            if sto_str != "N/A" and top_uoa_str != "N/A":
                sto_top_uoa_str = f"{sto_str} · {top_uoa_str}"
            elif sto_str != "N/A":
                sto_top_uoa_str = sto_str
            elif top_uoa_str != "N/A":
                sto_top_uoa_str = top_uoa_str
            else:
                sto_top_uoa_str = "N/A"
            sto_uoa_cell_md = _clip_cell(sto_top_uoa_str, _RADAR_STO_UOA_CELL_MAX_CHARS)
            tactical_cell_md = _clip_cell(tactical_adv, _RADAR_FREE_TEXT_CELL_MAX_CHARS)
            md_line = (
                f"| {sym_cell_md} | {price_str_md} | {gp_neggex_str} | {skew_pct_str} "
                f"| {mtf_res_str} | {rr_stop_str} | {event_mp_str} | {iv_em_z_str} "
                f"| {sto_uoa_cell_md} | {tactical_cell_md} |"
            )
            md_lines.append(md_line)
            # ---- 產生 Markdown 行結束 ----

        if page_has_genuine_degraded_row and page_has_cache_stale_row:
            embed.title = f"{embed.title} [快取/降級]"
        elif page_has_genuine_degraded_row:
            embed.title = f"{embed.title} [數據降級]"
        elif page_has_cache_stale_row:
            embed.title = f"{embed.title} [快取逾時]"
        elif page_has_unpolled_row:
            embed.title = f"{embed.title} [等待補抓]"

        radar_title = "🧠 核心 AI 暨持倉量化雷達"
        md_table_header = (
            "| 標的 | 現價 (漲跌%) | G/P-Wall / Neg-GEX | Skw% | MTF共振 | R/R (停損) | 事件/痛點 | IV / EM-Z | STO / Top UOA | 戰術建議 |\n"
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"
        )

        # 動態安全分塊：確保單一 codeblock 不超過 900 字元 (通常容納 3~4 列)
        max_chunk_chars = 900
        md_chunks: List[List[str]] = []
        current_chunk: List[str] = []
        current_chunk_len = len(md_table_header) + 12  # 包含 ```ansi\n...\n```

        for line in md_lines:
            line_len = len(line) + 1
            if current_chunk and (
                current_chunk_len + line_len > max_chunk_chars
                or len(current_chunk) >= 4
            ):
                md_chunks.append(current_chunk)
                current_chunk = [line]
                current_chunk_len = len(md_table_header) + 12 + line_len
            else:
                current_chunk.append(line)
                current_chunk_len += line_len

        if current_chunk:
            md_chunks.append(current_chunk)

        if not md_chunks:
            md_chunks = [[]]

        for idx, md_chunk in enumerate(md_chunks):
            field_name = (
                radar_title
                if len(md_chunks) == 1
                else f"{radar_title} ({idx + 1}/{len(md_chunks)})"
            )

            ansi_content = md_table_header + "\n" + "\n".join(md_chunk)

            embed.add_field(
                name=field_name,
                value=f"```ansi\n{ansi_content}\n```",
                inline=False,
            )

        # 整份掃描的清單只放第一頁；須在洞察預算計算前加入，長度才會被扣除
        if page_idx == 0 and pre_flip_body is not None:
            embed.add_field(
                name=_PRE_FLIP_FIELD_NAME, value=pre_flip_body, inline=False
            )

        desc_lines: list[str] = [f"大盤體制：{effective_macro.detail_label}"]
        if overridden_rows_count > 0:
            override_parts: list[str] = []
            if override_data_count:
                override_parts.append(f"數據 {override_data_count}")
            if override_macro_count:
                override_parts.append(f"宏觀 {override_macro_count}")
            if override_vwap_count:
                override_parts.append(f"VWAP {override_vwap_count}")
            if override_weekly_count:
                override_parts.append(f"週選 {override_weekly_count}")
            desc_lines.append(
                f"本頁覆寫 {overridden_rows_count}/{len(chunk)}：{'・'.join(override_parts)}"
            )
        if page_sto_untracked:
            desc_lines.append(f"⚠️ {TEXT_STO_UNTRACKED}")
        if page_has_macro_backwardation:
            desc_lines.append(
                "⚠️總經事件防禦期：偵測到標的 IV 期限結構倒掛 (>1.05x)，全域賣方策略降級防禦。"
            )
        if page_has_uoa:
            desc_lines.append(f"ℹ️ UOA：{UOA_INTRADAY_REF_HINT}")
        # 主題共振警示僅置於第 1 頁標頭，須在洞察預算計算前寫入 description
        if page_idx == 0 and theme_resonance_line is not None:
            stripped_resonance = theme_resonance_line.strip()
            if stripped_resonance:
                desc_lines.append(stripped_resonance)
        embed.description = "\n".join(desc_lines)

        # 獨立風控圖例與指標指引欄位 (避免擠佔表格 codeblock 字元數)
        legend_notes = (
            "提示: ⚠️ 痛點偏離>10%或籌碼結構異常，需穿透審查。\n"
            "提示: 🕓 快取逾時(>30m)、缺失或待補抓，詳見上方即時警示（盤後GEX無新值）。\n"
            "提示: 🌙 非交易時段沿用收盤快照，屬正常。\n"
            "備註: EM Z-Score：(現價−前收)/週預期波動，±1 代表觸及預期區間上下緣。\n"
            "指標: SQZ 🟢多頭動能/🔴空頭動能，⏱️ 代表處於擠壓蓄力期，數值為動能。\n"
            "風控: 🛑 離場判定鐵律：嚴守 15 分鐘實體 K 線收盤撤退線 (過濾下影線流動性獵殺)。\n"
            f"時效: {OPTION_DATA_TIMING_NOTE}。"
        )
        if page_has_proxy_put_wall:
            legend_notes += (
                "\n註: PutWall 後綴 * 為 Max Pain×0.9 代理估算，非 GEX 實測。"
            )
        legend_name = "📋 雷達圖例與風控指引"
        legend_value = f"```ansi\n{legend_notes}\n```"
        insight_available = _INSIGHTS_PAGE_BUDGET - (
            len(embed) + len(legend_name) + len(legend_value)
        )
        insights_by_sym = {k: v for k, v in insights_by_sym.items() if v}
        freshness_bullets: list[str] = []
        if degraded_notes:
            freshness_bullets.append(
                "• 🕓 數據缺失/降級（請謹慎採信）："
                + "、".join(f"{_s} {_a}" for _s, _a in degraded_notes)
            )
        if cache_stale_notes:
            freshness_bullets.append(
                "• 🕓 快取逾時（>30m，非資料缺失）："
                + "、".join(f"{_s} {_a}" for _s, _a in cache_stale_notes)
            )
        if unpolled_syms:
            freshness_bullets.append(
                "• 🕓 UOA 尚未抓取（背景補抓中，非抓取失敗）："
                + "、".join(unpolled_syms)
            )
        if premarket_syms:
            freshness_bullets.append(
                "• 🌙 非交易時段沿用最近收盤快照（屬正常）："
                + "、".join(premarket_syms)
            )
        if freshness_bullets:
            insights_by_sym[_INSIGHTS_FRESHNESS_KEY] = freshness_bullets
        insight_bodies = _render_grouped_insights_fields(
            insights_by_sym, insight_available
        )
        for body_idx, body in enumerate(insight_bodies):
            embed.add_field(
                name=(
                    _INSIGHTS_FIELD_NAME
                    if body_idx == 0
                    else ANSI_CONTINUATION_FIELD_NAME
                ),
                value=f"```ansi\n{body}\n```",
                inline=False,
            )

        embed.add_field(
            name=legend_name,
            value=legend_value,
            inline=False,
        )

        embeds.append(embed)

    return embeds


def _format_cache_age(age_seconds: Any) -> str:
    """把快取年齡（秒）轉成「N 天前」/「N 小時前」；未知時回傳「過期」。"""
    if not isinstance(age_seconds, (int, float)) or age_seconds < 0:
        return "過期"
    if age_seconds >= 86400:
        return f"{age_seconds / 86400:.1f} 天前"
    return f"{max(1, round(age_seconds / 3600))} 小時前"


# PRE_CALIBRATION／僅呈現：/market 面板的標示門檻，不接任何閘門。
_FLIP_KNIFE_EDGE_PCT = 0.5  # SPY 距 Gamma Flip 的臨界緩衝（%）
_COMPLACENCY_VIX_MAX = (
    20.0  # 低波自滿：VIX 上限（與 short_gamma_critical VIX>20 閘門對齊）
)
_COMPLACENCY_US10Y = 5.0  # 低波自滿：10Y 殖利率下限（%）
_COMPLACENCY_WTI = 90.0  # 低波自滿：WTI 下限（美元）
_COMPLACENCY_HIKE_PROB_PCT = 15.0  # 低波自滿：FedWatch 升息機率下限（%）
_VTS_INVERTED_RATIO = 1.0  # VTS 期限倒掛（與 unified_terminal/utils.py is_backwardation 及 VIX 尾部預警「期限倒掛」對齊）
_VTS_SEVERE_INVERTED_RATIO = (
    1.10  # VTS 嚴重倒掛（與 VIX 尾部預警「嚴重倒掛」及 scheduler 恐慌門檻對齊）
)


def _format_vts(macro_data: Dict[str, Any]) -> str:
    """VIX 期限結構 (VTS) 的面板顯示：逾時效不顯示數字，缺值顯示獲取數據失敗。"""
    if bool(macro_data.get("vts_is_expired", False)):
        age = _format_cache_age(macro_data.get("vts_cache_age_seconds"))
        return f"\u001b[1;33m⚪ 未知 [{age}快取・不納入判定]\u001b[0m"
    v = _opt_float(macro_data.get("vts_ratio"))
    if v is None or v <= 0:
        return "\u001b[1;31m獲取數據失敗\u001b[0m"
    if v >= _VTS_SEVERE_INVERTED_RATIO:
        return f"\u001b[1;31m{v:.2f} (嚴重倒掛)\u001b[0m"
    if v >= _VTS_INVERTED_RATIO:
        return f"\u001b[1;33m{v:.2f} (期限倒掛)\u001b[0m"
    return f"\u001b[1;32m{v:.2f} (正價差)\u001b[0m"


# PRE_CALIBRATION／僅呈現：雷達賣方標籤的財報事件窗（日曆天），與 IVMetrics.has_earnings_event 一致。
_RADAR_EARNINGS_WINDOW_DAYS = 14


def _radar_earnings_within_window(r: Dict[str, Any], iv_metrics: Any) -> bool:
    """雷達列是否落在財報事件窗：優先 dte_er，缺值時退回 iv_metrics.has_earnings_event。"""
    dte_er = r.get("dte_er")
    if dte_er is not None:
        try:
            return 0 <= float(dte_er) <= _RADAR_EARNINGS_WINDOW_DAYS
        except (TypeError, ValueError):
            pass
    if iv_metrics is None:
        return False
    if isinstance(iv_metrics, dict):
        return bool(iv_metrics.get("has_earnings_event", False))
    return bool(getattr(iv_metrics, "has_earnings_event", False))


def _opt_float(value: Any) -> Optional[float]:
    """轉成有限 float；None、無法轉換或非有限值回傳 None。"""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


# 併入置頂欄位後單一 embed 的字數與欄位數上限
_PINNED_TOTAL_MAX_CHARS = 5800
_PINNED_MAX_FIELDS = 25


def pin_field_to_front(
    embeds: list[discord.Embed], field: tuple[str, str, bool]
) -> list[discord.Embed]:
    """欄位置於第一頁第一欄；第一頁放不下時另起一頁置頂。"""
    name, value, inline = field
    first = embeds[0] if embeds else None
    if (
        first is not None
        and len(first.fields) < _PINNED_MAX_FIELDS
        and len(first) + len(name) + len(value) <= _PINNED_TOTAL_MAX_CHARS
    ):
        first.insert_field_at(0, name=name, value=value, inline=inline)
        return embeds
    page = NexusEmbed(title=name)
    page.add_field(name=name, value=value, inline=inline)
    return [page, *embeds]


def _engine_buffer_resolution(
    macro_data: Dict[str, Any],
) -> Optional[BufferResolution]:
    """`engine_buffer` 有有效值時回傳。"""
    value = macro_data.get("engine_buffer")
    if not isinstance(value, BufferResolution):
        return None
    return None if _opt_float(value.effective_buffer_pct) is None else value


def _spy_flip_buffer_pct(
    macro_data: Dict[str, Any], gex_is_expired: bool
) -> Optional[float]:
    """SPY 現價相對 SPY Gamma Flip 的緩衝（%）。

    優先採引擎的跨面板解析值；取不到時以面板自身價格計算。後者任一缺值、非正值或 GEX 快取過期時回傳 None（維持原顯示）。
    """
    if gex_is_expired:
        return None
    engine = _engine_buffer_resolution(macro_data)
    if engine is not None:
        return engine.effective_buffer_pct
    spot = _opt_float(macro_data.get("spy_spot"))
    flip = _opt_float(macro_data.get("spy_gamma_flip"))
    if spot is None or flip is None or spot <= 0 or flip <= 0:
        return None
    return (spot - flip) / flip * 100.0


_SPX_SPY_RATIO_RANGE = (9.8, 10.3)  # 與 unified_terminal/utils.py 的比例換算區間一致


def _spy_ratio_suspect(macro_data: Dict[str, Any]) -> bool:
    """SPX/SPY 比值超出合理區間（報價時點不一致等）時，SPY 緩衝數字不可信。"""
    spx = _opt_float(macro_data.get("spx"))
    spot = _opt_float(macro_data.get("spy_spot"))
    if spx is None or spot is None or spx <= 0 or spot <= 0:
        return False
    lo, hi = _SPX_SPY_RATIO_RANGE
    return not (lo <= spx / spot <= hi)


def _gamma_unmet_reasons(
    macro_data: Dict[str, Any], *, triple_lock: bool = False
) -> str:
    """依實際資料組出 short_gamma_critical / 深層破位三重硬鎖尚未成立的原因（只描述已檢查的事實）。

    - triple_lock=False（淺負 Gamma 區）：VIX > 20 且 VTS 倒掛（VTS 缺值／過期時改依 VIX > 25）。
    - triple_lock=True（深層破位區 > 1.0%）：VIX >= 22.0 且 VTS > 1.00。
    """
    vix = _opt_float(macro_data.get("vix"))
    vts = (
        None
        if bool(macro_data.get("vts_is_expired", False))
        else _opt_float(macro_data.get("vts_ratio"))
    )
    vix_ok = vix is not None and vix > 0
    vts_ok = vts is not None and vts > 0
    reasons: List[str] = []
    if triple_lock:
        if not vix_ok:
            reasons.append("VIX 缺值")
        elif vix is not None and vix < 22.0:
            reasons.append(f"VIX {vix:.2f} < 22.0")
        if not vts_ok:
            reasons.append("VTS 缺值")
        elif vts is not None and vts <= 1.0:
            reasons.append(f"VTS {vts:.2f} ≤ 1.00")
        return "、".join(reasons)

    if not vix_ok:
        reasons.append("VIX 缺值")
    elif vix is not None and vix <= 20.0:
        reasons.append(f"VIX {vix:.2f} ≤ 20")
    if vts_ok and vts is not None:
        if vts < 1.0:
            reasons.append(f"VTS {vts:.2f} 未倒掛")
    elif vix_ok and vix is not None and vix <= 25.0:
        reasons.append(f"VTS 缺值且 VIX {vix:.2f} ≤ 25")
    elif not vix_ok:
        reasons.append("VTS 缺值")
    return "、".join(reasons)


def _format_rrp_change(rrp: Any, rrp_change_30d: Any) -> str:
    """RRP 30 天變動；小基數（< RRP_MATERIAL_BALANCE_BILLIONS）改顯示絕對變動。"""
    chg = _opt_float(rrp_change_30d)
    if chg is None:
        return ""
    rrp_f = _opt_float(rrp)
    if rrp_f is not None and chg > -100.0:
        past = rrp_f / (1 + chg / 100.0)
        # 現值與 30 天前兩端都是小基數才改顯示絕對變動；任一端具實質規模仍印百分比
        if max(rrp_f, past) < RRP_MATERIAL_BALANCE_BILLIONS:
            return f" (30天 \u001b[1;35m{rrp_f - past:+.1f}B\u001b[0m，小基數不計%)"
    return f" (30天變動: \u001b[1;35m{chg:+.1f}%\u001b[0m)"


def _now_et() -> datetime:
    """目前美東時間（獨立函式，供測試 monkeypatch）。"""
    return datetime.now(market_time.ny_tz)


def _complacency_note(
    macro_data: Dict[str, Any], vix: Any, us10y: Any, wti: Any
) -> str:
    """低波自滿（參考級）：VIX 低檔卻有高利率／高油價／升息機率，僅提示不影響判定。"""
    vix_f = _opt_float(vix)
    if vix_f is None or vix_f <= 0 or vix_f >= _COMPLACENCY_VIX_MAX:
        return ""
    y = _opt_float(us10y)
    w = _opt_float(wti)
    parts: List[str] = []
    if y is not None and y >= _COMPLACENCY_US10Y:
        parts.append(f"10Y {y:.2f}%")
    if w is not None and w >= _COMPLACENCY_WTI:
        parts.append(f"WTI ${w:.0f}")
    details = macro_data.get("fedwatch_details") or {}
    is_fb = bool(macro_data.get("fedwatch_is_fallback")) or (
        str(details.get("source", "")).lower() == "fallback"
    )
    if not macro_data.get("fedwatch_is_stale") and not is_fb:
        hike = _opt_float(details.get("prob_hike"))
        if hike is not None and hike >= _COMPLACENCY_HIKE_PROB_PCT:
            parts.append(f"升息機率 {hike:.0f}%")
    if not parts:
        return ""
    # 美股交易日開盤前 ^VIX 仍是前日收盤，而 10Y／WTI／FedWatch 已重新定價，
    # 此時的「低波自滿」是開盤時間差造成的假象，延後到開盤後判讀。
    now_et = _now_et()
    if market_time.is_nyse_trading_day(now_et.date()) and now_et.time() < dt_time(
        9, 30
    ):
        return " └─ ⚪ 低波自滿：盤前 VIX 為前日收盤，開盤後判讀"
    return f" └─ ⚠ 低波自滿（參考）：VIX {vix_f:.1f} 未反映 " + "／".join(parts)


# PRE_CALIBRATION／僅呈現：信用利差（ICE BofA OAS，bps）著色門檻，不接任何閘門。
_HY_OAS_YELLOW_BPS = 400  # 高收益債利差：黃色下限
_HY_OAS_RED_BPS = 500  # 高收益債利差：紅色下限
_IG_OAS_YELLOW_BPS = 150  # 投資級債利差：黃色下限
_IG_OAS_RED_BPS = 200  # 投資級債利差：紅色下限
_CREDIT_SPREAD_STALE_DAYS = 5  # 觀測日距今超過此日曆天數即標示逾期
_CREDIT_SPREAD_SEVERE_STALE_DAYS = 7  # 觀測日距今超過此日曆天數即強制警示並待人工複核


def _parse_credit_spread_obs(side: Any) -> Optional[tuple[int, date]]:
    """安全解析信用利差 bps 與觀測日；缺值或格式異常回傳 None。"""
    if not isinstance(side, dict):
        return None
    try:
        bps = int(side["bps"])
        obs = datetime.strptime(str(side["obs_date"]), "%Y-%m-%d").date()
    except (KeyError, TypeError, ValueError):
        return None
    return bps, obs


def _credit_spread_age_days(side: Any, today: date) -> Optional[int]:
    """安全計算信用利差觀測日距 today 之日曆天數；缺值或格式異常回傳 None。"""
    parsed = _parse_credit_spread_obs(side)
    if parsed is None:
        return None
    _, obs = parsed
    return (today - obs).days


def _format_credit_spread(
    label: str, side: Any, yellow_bps: int, red_bps: int, today: date
) -> str:
    """單行信用利差；缺值（含格式異常）顯示獲取數據失敗。僅呈現。"""
    fail = f" ├─ {label}: \u001b[1;31m獲取數據失敗\u001b[0m"
    parsed = _parse_credit_spread_obs(side)
    if parsed is None:
        return fail
    bps, obs = parsed
    age_days = (today - obs).days
    if bps >= red_bps:
        color = "\u001b[1;31m"
    elif bps >= yellow_bps:
        color = "\u001b[1;33m"
    else:
        color = "\u001b[1;32m"

    if age_days > _CREDIT_SPREAD_SEVERE_STALE_DAYS:
        if bps < yellow_bps:
            color = "\u001b[1;33m"
        stale_str = f" \u001b[1;33m[數據滯後 {age_days} 天｜待人工複核]\u001b[0m"
    elif age_days > _CREDIT_SPREAD_STALE_DAYS:
        stale_str = f" \u001b[1;33m[逾 {age_days} 天]\u001b[0m"
    else:
        stale_str = ""

    change = side.get("change_1m_bps")
    change_str = f" (1M {int(change):+d})" if isinstance(change, (int, float)) else ""
    return (
        f" ├─ {label}: {color}{bps} bps\u001b[0m{change_str} "
        f"{obs.strftime('%m/%d')}{stale_str}"
    )


def _parse_spread_int(raw: Any) -> Optional[int]:
    """解析信用利差整數 bps／變動；排除 bool、str、None 與非有限 float。"""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    if not math.isfinite(raw):
        return None
    return int(round(raw))


def _parse_spread_diff_side(
    side: Any,
) -> Optional[tuple[int, Optional[int], date]]:
    """解析單側信用利差（bps、1M 變動、觀測日）；任一關鍵欄無效回 None。"""
    if not isinstance(side, dict):
        return None
    bps = _parse_spread_int(side.get("bps"))
    raw_obs = side.get("obs_date")
    if bps is None or not isinstance(raw_obs, str):
        return None
    try:
        obs = datetime.strptime(raw_obs, "%Y-%m-%d").date()
    except ValueError:
        return None
    change = _parse_spread_int(side.get("change_1m_bps"))
    return bps, change, obs


def _format_credit_spread_diff(hy: Any, ig: Any) -> str:
    """HY−IG 利差差值單行；不著色、不加逾期標示。僅呈現。"""
    prefix = " ├─ HY−IG 利差差值: "
    hy_parsed = _parse_spread_diff_side(hy)
    ig_parsed = _parse_spread_diff_side(ig)
    if hy_parsed is None or ig_parsed is None:
        return f"{prefix}--（需 HY 與 IG 同日資料）"
    hy_bps, hy_chg, hy_obs = hy_parsed
    ig_bps, ig_chg, ig_obs = ig_parsed
    if hy_obs != ig_obs:
        return f"{prefix}--（HY／IG 觀測日不同）"
    diff_bps = hy_bps - ig_bps
    change_str = (
        f" (1M {hy_chg - ig_chg:+d})"
        if hy_chg is not None and ig_chg is not None
        else ""
    )
    return f"{prefix}{diff_bps} bps{change_str}"


def _format_ted_spread(macro_data: Dict[str, Any]) -> str:
    """CP−T-Bill 利差（TED 代理）單行；過期或備援快取一律附標示。僅呈現。

    0 與負值是合法利差；缺值、布林值與非有限值顯示獲取數據失敗。
    """
    label = " ├─ CP−T-Bill 利差 (TED 代理)"
    raw = macro_data.get("ted_spread")
    v = None if isinstance(raw, bool) else _opt_float(raw)
    if v is None:
        return f"{label}: \u001b[1;31m獲取數據失敗\u001b[0m"
    if v > 0.5:
        text = f"\u001b[1;31m{v:.2f}\u001b[0m \u001b[1;31m⚠️ 流動性警戒\u001b[0m"
    else:
        text = f"\u001b[1;36m{v:.2f}\u001b[0m"
    if macro_data.get("ted_is_expired", False):
        age = _format_cache_age(macro_data.get("ted_cache_age_seconds"))
        text += f" \u001b[1;33m[{age}快取]\u001b[0m"
    elif macro_data.get("ted_is_fallback", False):
        text += " \u001b[1;33m[即時抓取失敗，沿用快取]\u001b[0m"
    return f"{label}: {text}"


def _coerce_finite_float(raw: Any) -> Optional[float]:
    """將原始欄位轉為有限 float；bool、NaN／inf、溢位與無法轉換一律退回 None。"""
    if isinstance(raw, bool):
        return None
    try:
        return _to_float_or_none(raw)
    except OverflowError:
        return None


def _coerce_non_negative_int(raw: Any) -> int:
    """將原始計數欄位轉為非負 int；bool、非數值、NaN／inf、溢位與負值一律退回 0。"""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return 0
    if isinstance(raw, float) and not math.isfinite(raw):
        return 0
    try:
        return max(int(raw), 0)
    except (ValueError, OverflowError):
        return 0


def _coerce_hy_oas_state(raw: Any) -> Optional[HyOasState]:
    """將 macro_data['hy_oas_state'] 安全正規化為 HyOasState；缺值或無效回 None。"""
    if isinstance(raw, HyOasState):
        return raw
    if not isinstance(raw, Mapping):
        return None
    eff_raw = raw.get("effective_tier")
    if eff_raw not in HY_OAS_TIERS:
        return None
    eff_tier: HyOasTier = eff_raw
    raw_tier_val = raw.get("raw_tier")
    raw_tier: HyOasTier = raw_tier_val if raw_tier_val in HY_OAS_TIERS else eff_tier
    pend_val = raw.get("pending_tier")
    pending_tier: Optional[HyOasTier] = pend_val if pend_val in HY_OAS_TIERS else None

    raw_date = raw.get("last_fred_date")
    last_fred_date: Optional[date] = None
    if isinstance(raw_date, date) and not isinstance(raw_date, datetime):
        last_fred_date = raw_date
    elif isinstance(raw_date, str):
        try:
            last_fred_date = date.fromisoformat(raw_date.strip())
        except ValueError:
            last_fred_date = None

    breach_days = _coerce_non_negative_int(raw.get("consecutive_breach_days"))
    streak_days = _coerce_non_negative_int(raw.get("recovery_streak_days"))

    return HyOasState(
        effective_tier=eff_tier,
        raw_tier=raw_tier,
        pending_tier=pending_tier,
        consecutive_breach_days=breach_days,
        hysteresis_locked=bool(raw.get("hysteresis_locked", False)),
        recovery_streak_days=streak_days,
        last_fred_date=last_fred_date,
        hy_oas=_coerce_finite_float(raw.get("hy_oas")),
        hy_oas_1m=_coerce_finite_float(raw.get("hy_oas_1m")),
        ig_oas=_coerce_finite_float(raw.get("ig_oas")),
        ig_oas_1m=_coerce_finite_float(raw.get("ig_oas_1m")),
        hy_ig_spread=_coerce_finite_float(raw.get("hy_ig_spread")),
        hy_ig_spread_1m=_coerce_finite_float(raw.get("hy_ig_spread_1m")),
        vts_ratio=_coerce_finite_float(raw.get("vts_ratio")),
        reason=str(raw.get("reason") or ""),
        data_available=raw.get("data_available") is not False,
    )


def _hy_oas_tier_ansi_color(tier: HyOasTier) -> str:
    if tier == TIER_SYSTEMIC:
        return "\u001b[1;31m"
    if tier in (TIER_CAUTION, TIER_REDUCE):
        return "\u001b[1;33m"
    return "\u001b[1;32m"


def _fmt_hy_oas_bps_compact(value: Optional[float]) -> str:
    if value is None or not math.isfinite(value):
        return "--"
    if abs(value - round(value)) < 1e-6:
        return str(round(value))
    return f"{value:.1f}"


def _fmt_hy_oas_chg_compact(value: Optional[float]) -> str:
    if value is None or not math.isfinite(value):
        return "--"
    if abs(value - round(value)) < 1e-6:
        return f"{round(value):+d}"
    return f"{value:+.1f}"


def _format_hy_oas_risk_lines(
    hy_state: Optional[HyOasState],
    credit_spreads: Dict[str, Any],
) -> List[str]:
    """格式化聯動風控引擎欄位中的 HY OAS 三段式曝險降速器狀態列。"""
    if hy_state is not None and not hy_state.data_available:
        return [" ├─ 曝險降速器: \u001b[1;33m⚠️ 資料不可用（僅限制新進場）\u001b[0m"]
    if hy_state is not None:
        eff_tier = hy_state.effective_tier
        ansi = _hy_oas_tier_ansi_color(eff_tier)
        parts: List[str] = [f"{ansi}{tier_badge(eff_tier)}\u001b[0m"]
        if hy_state.pending_tier is not None and hy_state.consecutive_breach_days == 1:
            parts.append("\u001b[1;33m連 1 日達標預警（待次日確認或交叉確認）\u001b[0m")
        if hy_state.hysteresis_locked:
            parts.append(
                f"\u001b[1;33m非對稱恢復倒數 {hy_state.recovery_streak_days}/{RECOVERY_REQUIRED_DAYS} 日\u001b[0m"
            )
        flags = format_hy_oas_action_flags(hy_state)
        if flags:
            parts.append("／".join(flags))

        fred_str = (
            hy_state.last_fred_date.isoformat()
            if isinstance(hy_state.last_fred_date, date)
            else "--"
        )
        metrics_line = (
            f" │  └─ HY OAS {_fmt_hy_oas_bps_compact(hy_state.hy_oas)} bps "
            f"(1M {_fmt_hy_oas_chg_compact(hy_state.hy_oas_1m)})"
            f"｜IG OAS {_fmt_hy_oas_bps_compact(hy_state.ig_oas)} bps "
            f"(1M {_fmt_hy_oas_chg_compact(hy_state.ig_oas_1m)})"
            f"｜HY−IG {_fmt_hy_oas_bps_compact(hy_state.hy_ig_spread)} bps "
            f"(1M {_fmt_hy_oas_chg_compact(hy_state.hy_ig_spread_1m)})"
            f"｜{fred_str}"
        )
        return [f" ├─ 曝險降速器: {'｜'.join(parts)}", metrics_line]

    # hy_oas_state 缺席時，僅依 credit_spreads 做純呈現回退（不動 VTS 等其他欄位）
    hy_parsed = _parse_spread_diff_side(credit_spreads.get("hy"))
    ig_parsed = _parse_spread_diff_side(credit_spreads.get("ig"))
    hy_bps = float(hy_parsed[0]) if hy_parsed is not None else None
    hy_1m = (
        float(hy_parsed[1])
        if hy_parsed is not None and hy_parsed[1] is not None
        else None
    )
    fallback_tier = classify_raw_tier(hy_bps, hy_1m)
    # 無法分類（缺值）不得顯示綠燈
    if fallback_tier is None:
        ansi, badge = "\u001b[1;33m", "資料不足"
    else:
        ansi = _hy_oas_tier_ansi_color(fallback_tier)
        badge = tier_badge(fallback_tier)
    if hy_parsed is not None:
        ig_bps = float(ig_parsed[0]) if ig_parsed is not None else None
        ig_1m = (
            float(ig_parsed[1])
            if ig_parsed is not None and ig_parsed[1] is not None
            else None
        )
        diff = (
            (hy_bps - ig_bps)
            if (
                hy_bps is not None
                and ig_bps is not None
                and ig_parsed is not None
                and hy_parsed[2] == ig_parsed[2]
            )
            else None
        )
        # 1M 差值僅在 diff 可得（同觀測日）且兩側 1M 皆有值時才推導，否則顯示缺值占位
        diff_1m = (
            (hy_1m - ig_1m)
            if diff is not None and hy_1m is not None and ig_1m is not None
            else None
        )
        return [
            f" ├─ 曝險降速器: {ansi}{badge}\u001b[0m"
            f"（HY {_fmt_hy_oas_bps_compact(hy_bps)} (1M {_fmt_hy_oas_chg_compact(hy_1m)})"
            f"｜IG {_fmt_hy_oas_bps_compact(ig_bps)} (1M {_fmt_hy_oas_chg_compact(ig_1m)})"
            f"｜HY−IG {_fmt_hy_oas_bps_compact(diff)} (1M {_fmt_hy_oas_chg_compact(diff_1m)})"
            f"｜{hy_parsed[2].isoformat()}）"
        ]
    return [f" ├─ 曝險降速器: {ansi}{badge}\u001b[0m"]


def build_market_macro_overview_embed(macro_data: dict) -> discord.Embed:
    """
    建立美股總體經濟與大盤風險防禦指標 (Macro & Risk Dashboard) Embed。
    採用繁體中文與 ANSI 雙色調 Panel 格式進行呈現。
    """
    # 1. 依據 RAM+Swap 水位判定是否觸發降級
    is_degraded = macro_data.get("is_degraded", False)
    served_stale_cache = macro_data.get("served_stale_cache", False)

    recession_state_raw = macro_data.get("recession_state")
    is_recession_warning = (
        bool(macro_data.get("recession_warning", False))
        or recession_state_raw == "WARNING"
    )
    is_recession_unknown = not is_recession_warning and recession_state_raw == "UNKNOWN"

    gex_is_expired = bool(macro_data.get("gex_is_expired", False))
    _spot_for_zone = None if gex_is_expired else _opt_float(macro_data.get("spy_spot"))
    _flip_for_zone = (
        None if gex_is_expired else _opt_float(macro_data.get("spy_gamma_flip"))
    )
    _engine = None if gex_is_expired else _engine_buffer_resolution(macro_data)
    # 分區須與顯示的緩衝同源（以 Flip=100 換算同一百分比）
    _engine_pct = None if _engine is None else _engine.effective_buffer_pct
    _lock_spot, _lock_flip = (
        (_spot_for_zone, _flip_for_zone)
        if _engine_pct is None
        else (100.0 + _engine_pct, 100.0)
    )
    _flip_zone = classify_gamma_flip_zone(_lock_spot, _lock_flip)
    _vix_for_lock = _opt_float(macro_data.get("vix"))
    _vts_for_lock = (
        None
        if bool(macro_data.get("vts_is_expired", False))
        else _opt_float(macro_data.get("vts_ratio"))
    )
    _triple_lock = (not gex_is_expired) and (
        is_deep_breakdown_triple_lock(
            _vix_for_lock, _vts_for_lock, _lock_spot, _lock_flip
        )
        or bool(macro_data.get("deep_breakdown_triple_lock", False))
    )

    _hy_oas_state_obj = _coerce_hy_oas_state(macro_data.get("hy_oas_state"))

    # 決定顏色
    color = discord.Color.green()
    if (
        is_recession_warning
        or macro_data.get("short_gamma_critical", False)
        or _triple_lock
    ):
        color = discord.Color.red()
    elif is_degraded:
        color = discord.Color.orange()
    # 🟡 負 Gamma／臨界（非 CRITICAL）或衰退判定資料不足：邊框改 gold，優先於降級橘色以外的綠色預設
    _pre_buf = _spy_flip_buffer_pct(macro_data, gex_is_expired)
    if color == discord.Color.green() and (
        is_recession_unknown
        or (_pre_buf is not None and _pre_buf < _FLIP_KNIFE_EDGE_PCT)
    ):
        color = discord.Color.gold()
    if _hy_oas_state_obj is not None:
        if _hy_oas_state_obj.effective_tier == TIER_SYSTEMIC:
            color = discord.Color.red()
        elif color == discord.Color.green():
            if _hy_oas_state_obj.effective_tier == TIER_REDUCE:
                color = discord.Color.orange()
            elif _hy_oas_state_obj.effective_tier == TIER_CAUTION:
                color = discord.Color.gold()

    embed = NexusEmbed(
        title="🌌 全局宏觀風控情報中心 (Macro Risk Control Hub)"
        + (
            " [快取/降級]"
            if is_degraded and served_stale_cache
            else " [降級模式]"
            if is_degraded
            else ""
        ),
        description="本面板整合全套美股總量指標、薩姆衰退防衛線與系統級流動性壓力測試紅線，為高安全邊際期權賣方提供核心營運決策指引。\n\u200b",
        color=color,
        timestamp=datetime.now(timezone.utc),
    )

    # 2. 格式化數值
    spx = macro_data.get("spx")
    vix = macro_data.get("vix")
    us10y = macro_data.get("us10y")
    gamma_flip_line = macro_data.get("gamma_flip_line")
    wti = macro_data.get("wti")
    rrp = macro_data.get("rrp")
    fed_balance = macro_data.get("fed_balance")
    cpi_nfp_calendar = macro_data.get("cpi_nfp_calendar") or "暫無數據"
    fear_greed = macro_data.get("fear_greed")
    uer = macro_data.get("uer")
    sahm_rule = macro_data.get("sahm_rule")
    rrp_change_30d = macro_data.get("rrp_change_30d")

    # 狀態標記
    gex_is_fallback = macro_data.get("gex_is_fallback", False)
    if gex_is_expired:
        gex_age_text = _format_cache_age(macro_data.get("gex_cache_age_seconds"))
        gex_suffix = f" \u001b[1;33m[{gex_age_text}快取・不納入判定]\u001b[0m"
    elif gex_is_fallback:
        gex_suffix = " \u001b[1;33m[備援/快取]\u001b[0m"
    else:
        gex_suffix = ""

    flip_buf = _spy_flip_buffer_pct(macro_data, gex_is_expired)
    # SPY 現價由 SPX÷10 換算時為估算值，百分比前加 ≈（缺鍵視為 False）
    approx = "≈" if macro_data.get("spy_spot_is_derived") is True else ""
    spy_flip_px = _opt_float(macro_data.get("spy_gamma_flip")) or 0.0
    gamma_state: str  # CRITICAL／NEGATIVE／KNIFE_EDGE／NORMAL
    if _triple_lock:
        gamma_state = "CRITICAL"
        buf_note = (
            f"低於 Flip {approx}{flip_buf:+.2f}% > 1.0% 且 "
            if flip_buf is not None
            and (_engine is None or _flip_zone == "DEEP_BREAKDOWN")
            else ""
        )
        short_gamma_desc = f"🚨 CRITICAL｜深層破位三重硬鎖（{buf_note}VIX ≥ 22.0、VTS > 1.00，網格步長 1.5x 已生效）"
    elif macro_data.get("short_gamma_critical", False):
        gamma_state = "CRITICAL"
        short_gamma_desc = "🚨 CRITICAL (網格步長 1.5x 已生效)"
    elif _flip_zone == "SHALLOW_NEGATIVE_GAMMA" and flip_buf is not None:
        gamma_state = "NEGATIVE"
        unmet = _gamma_unmet_reasons(macro_data, triple_lock=False)
        short_gamma_desc = (
            f"🟡 淺負 Gamma 區 (0%~-1.0%)：嚴禁 -3x，至多 -1x PSQ/SH；個股不因體制減碼，依 BOXX 下限配置"
            f"（低於 Flip {approx}{flip_buf:+.2f}%，踩踏條件未全成立：{unmet or '未達危機門檻'}）"
        )
    elif flip_buf is not None and flip_buf < 0:
        gamma_state = "NEGATIVE"
        unmet = _gamma_unmet_reasons(macro_data, triple_lock=True)
        short_gamma_desc = (
            f"🟡 深層破位預警（低於 Flip {approx}{flip_buf:+.2f}% > 1.0%），"
            f"三重硬鎖未全成立（{unmet or '未達 VIX ≥ 22.0 / VTS > 1.00'}），網格維持"
        )
    elif flip_buf is not None and flip_buf < _FLIP_KNIFE_EDGE_PCT:
        gamma_state = "KNIFE_EDGE"
        short_gamma_desc = f"🟡 臨界（緩衝 {approx}{flip_buf:+.2f}%），盤中轉負即踩踏"
    else:
        gamma_state = "NORMAL"
        short_gamma_desc = "🟢 NORMAL (網格步長正常)"
    if gex_is_fallback:
        short_gamma_desc += " [備援估算]"

    if gex_is_expired:
        short_gamma_status = "\u001b[1;33m⚪ 未知 (GEX 快取過期，不納入判定)\u001b[0m"
    elif gamma_state == "CRITICAL":
        short_gamma_status = f"\u001b[1;31m{short_gamma_desc}\u001b[0m"
    elif gamma_state in ("NEGATIVE", "KNIFE_EDGE"):
        short_gamma_status = f"\u001b[1;33m{short_gamma_desc}\u001b[0m"
    else:
        short_gamma_status = f"\u001b[1;32m{short_gamma_desc}\u001b[0m"
    if is_recession_warning:
        raw_triggers = macro_data.get("recession_triggers")
        triggers: List[str] = (
            [str(t) for t in raw_triggers if t]
            if isinstance(raw_triggers, (list, tuple))
            else []
        )
        if not triggers:
            triggers = list(evaluate_recession_warning(sahm_rule, us10y, vix).triggers)
        if triggers:
            trigger_summary = "；".join(triggers)
            recession_status = f"\u001b[1;31m🚨 WARNING (CC 開倉阻斷已生效：{trigger_summary})\u001b[0m"
        else:
            recession_status = "\u001b[1;31m🚨 WARNING (CC 開倉阻斷已生效)\u001b[0m"
    elif is_recession_unknown:
        raw_missing = macro_data.get("recession_missing")
        missing: List[str] = (
            [str(m) for m in raw_missing if m]
            if isinstance(raw_missing, (list, tuple))
            else []
        )
        if missing:
            missing_summary = "、".join(missing)
            recession_status = f"\u001b[1;33m⚪ 未知 (資料不足，CC 開倉保守阻斷：{missing_summary})\u001b[0m"
        else:
            recession_status = (
                "\u001b[1;33m⚪ 未知 (資料不足，CC 開倉保守阻斷)\u001b[0m"
            )
    else:
        recession_status = "\u001b[1;32m🟢 NORMAL (CC 開倉正常)\u001b[0m"

    fedwatch_prob = macro_data.get("fedwatch_probability")
    fedwatch_details = macro_data.get("fedwatch_details") or {}
    fedwatch_is_fallback = macro_data.get("fedwatch_is_fallback", False)
    fedwatch_suffix = ""
    if fedwatch_is_fallback:
        fedwatch_suffix = " \u001b[1;33m[備援]\u001b[0m"
    elif fedwatch_details.get("carried_over"):
        fedwatch_suffix = " \u001b[1;33m[沿用]\u001b[0m"

    meeting_date = fedwatch_details.get("meeting_date", "")
    meeting_prefix = f"({meeting_date}) " if meeting_date else ""
    prob_m = fedwatch_details.get("prob_maintain")
    prob_h = fedwatch_details.get("prob_hike")
    prob_c = fedwatch_details.get("prob_cut")
    decision = fedwatch_details.get("decision", "")

    if fedwatch_prob is not None:
        try:
            fw_val = float(fedwatch_prob)
            if prob_m is not None or prob_h is not None or prob_c is not None:
                p_m = float(prob_m) if prob_m is not None else 0.0
                p_h = float(prob_h) if prob_h is not None else 0.0
                p_c = float(prob_c) if prob_c is not None else 0.0
                # 缺值的機率只用於判斷時視為 0，顯示一律 `--%`，不印 0.0%
                p_m_s = f"{p_m:.1f}%" if prob_m is not None else "--%"
                p_h_s = f"{p_h:.1f}%" if prob_h is not None else "--%"
                p_c_s = f"{p_c:.1f}%" if prob_c is not None else "--%"

                ladder_saturated = bool(fedwatch_details.get("ladder_saturated"))
                p_h50 = float(fedwatch_details.get("prob_hike_50") or 0.0)
                p_h25 = float(fedwatch_details.get("prob_hike_25") or 0.0)
                p_c50 = float(fedwatch_details.get("prob_cut_50") or 0.0)
                p_c25 = float(fedwatch_details.get("prob_cut_25") or 0.0)

                if p_h >= 1.0:
                    # 隱含幅度已跨過一整碼邊界時，附帶 1碼/2碼+ 拆解，避免讓使用者
                    # 誤讀成「對加息這件事本身 100% 確定、且無任何幅度不確定性」
                    hike_ladder = (
                        f" (1碼 {p_h25:.1f}% / 2碼+ {p_h50:.1f}%)"
                        if ladder_saturated and p_h50 > 0.0
                        else ""
                    )
                    if p_h >= p_m:
                        detail_str = (
                            f"加息 {p_h_s}{hike_ladder} / 維持 {p_m_s} / 降息 {p_c_s}"
                        )
                    else:
                        detail_str = (
                            f"維持 {p_m_s} / 加息 {p_h_s}{hike_ladder} / 降息 {p_c_s}"
                        )
                else:
                    cut_ladder = (
                        f" (1碼 {p_c25:.1f}% / 2碼+ {p_c50:.1f}%)"
                        if ladder_saturated and p_c50 > 0.0
                        else ""
                    )
                    if p_c >= p_m:
                        detail_str = f"降息 {p_c_s}{cut_ladder} / 維持 {p_m_s}"
                    else:
                        detail_str = f"維持 {p_m_s} / 降息 {p_c_s}{cut_ladder}"

                if (
                    p_h >= 50.0
                    or decision == "hike"
                    or (p_h >= 30.0 and p_h > p_c and p_h > p_m)
                ):
                    fedwatch_desc = f"\u001b[1;31m{meeting_prefix}鷹派加息 ({detail_str})\u001b[0m{fedwatch_suffix}"
                elif (
                    p_c >= 50.0
                    or decision == "cut"
                    or (p_c >= 30.0 and p_c > p_h and p_c > p_m)
                ):
                    label = cut_label(
                        p_c if prob_c is not None else None,
                        p_m if prob_m is not None else None,
                    )
                    label_color = "33" if label == "均衡定價" else "32"
                    fedwatch_desc = f"\u001b[1;{label_color}m{meeting_prefix}{label} ({detail_str})\u001b[0m{fedwatch_suffix}"
                elif p_m >= 50.0 or decision == "maintain":
                    fedwatch_desc = f"\u001b[1;33m{meeting_prefix}維持利率 ({detail_str})\u001b[0m{fedwatch_suffix}"
                else:
                    fedwatch_desc = f"\u001b[1;33m{meeting_prefix}均衡定價 ({detail_str})\u001b[0m{fedwatch_suffix}"
            else:
                if fw_val > 0.70:
                    fedwatch_desc = f"\u001b[1;31m{meeting_prefix}鷹派高位 ({fw_val * 100:.1f}%)\u001b[0m{fedwatch_suffix}"
                elif fw_val <= 0.40:
                    fedwatch_desc = f"\u001b[1;32m{meeting_prefix}降息傾向 ({fw_val * 100:.1f}%)\u001b[0m{fedwatch_suffix}"
                else:
                    fedwatch_desc = f"\u001b[1;33m{meeting_prefix}均衡定價 ({fw_val * 100:.1f}%)\u001b[0m{fedwatch_suffix}"
        except (ValueError, TypeError):
            fedwatch_desc = "暫無數據"
    elif macro_data.get("fedwatch_is_stale"):
        # 過期不顯示舊數字（與進場閘門的 fail-closed 判斷一致）
        from database.cache import FEDWATCH_PROB_MAX_AGE_HOURS

        fedwatch_desc = f"\u001b[1;33m⚪ 資料過期（逾 {FEDWATCH_PROB_MAX_AGE_HOURS} 小時），不顯示舊值\u001b[0m"
    else:
        fedwatch_desc = "暫無數據"

    cpi_actual = macro_data.get("cpi_actual")
    cpi_expected = macro_data.get("cpi_expected")
    cpi_is_fallback = macro_data.get("cpi_is_fallback", True)
    if cpi_actual is not None and cpi_expected is not None:
        cpi_actual_f = float(cpi_actual)
        cpi_expected_f = float(cpi_expected)
        cpi_diff = cpi_actual_f - cpi_expected_f
        if cpi_diff > 0:
            cpi_color = "[1;31m"  # 高於預期，通膨升溫
        elif cpi_diff < 0:
            cpi_color = "[1;32m"  # 低於預期，通膨降溫
        else:
            cpi_color = "[1;33m"
        cpi_suffix = " [1;33m[備援][0m" if cpi_is_fallback else ""
        cpi_desc = (
            f"{cpi_color}{cpi_actual_f:.1f}% (預期 {cpi_expected_f:.1f}%, "
            f"差 {cpi_diff:+.1f}%)[0m{cpi_suffix}"
        )
    else:
        cpi_desc = "[1;33m--% (尚無最新公布數據)[0m"

    escape_win_status = macro_data.get("escape_win_status")
    if not escape_win_status:
        if fedwatch_prob is not None:
            try:
                fw_val = float(fedwatch_prob)
                if fw_val > 0.70:
                    escape_win_status = "\u001b[1;31m⚠️ 收縮 (高利率)\u001b[0m"
                elif fw_val <= 0.40:
                    escape_win_status = "\u001b[1;32m🟢 寬鬆擴張 (流動性擴張)\u001b[0m"
                else:
                    escape_win_status = "\u001b[1;32m🟢 均衡\u001b[0m"
            except (ValueError, TypeError):
                escape_win_status = "均衡"
        else:
            escape_win_status = "均衡"

    escape_str = str(escape_win_status)
    if "\u001b[" in escape_str:
        escape_win_display = escape_str
    elif "收縮" in escape_str:
        escape_win_display = f"\u001b[1;31m{escape_str}\u001b[0m"
    elif "寬鬆" in escape_str:
        escape_win_display = f"\u001b[1;32m{escape_str}\u001b[0m"
    else:
        escape_win_display = f"\u001b[1;32m{escape_str}\u001b[0m"

    # 3. 建立 ANSI 面板內容 (精簡緊湊，無重複標題)
    spx_val_str = (
        f"\u001b[1;32m{float(spx):,.2f}\u001b[0m"
        if (spx is not None and float(spx) > 0)
        else "\u001b[1;31m獲取數據失敗\u001b[0m"
    )
    vix_suffix = ""
    if vix is not None and float(vix) > 0:
        if macro_data.get("vix_is_expired", False):
            vix_age_text = _format_cache_age(macro_data.get("vix_cache_age_seconds"))
            vix_suffix = f" \u001b[1;33m[{vix_age_text}快取・不納入判定]\u001b[0m"
        elif macro_data.get("vix_is_cache", False):
            vix_suffix = " \u001b[1;33m[快取]\u001b[0m"
    vix_val_str = (
        f"\u001b[1;33m{float(vix):.2f}\u001b[0m{vix_suffix}"
        if (vix is not None and float(vix) > 0)
        else "\u001b[1;31m獲取數據失敗\u001b[0m"
    )
    us10y_suffix = ""
    if us10y is not None and float(us10y) > 0:
        if macro_data.get("us10y_is_expired", False):
            us10y_age_text = _format_cache_age(
                macro_data.get("us10y_cache_age_seconds")
            )
            us10y_suffix = f" \u001b[1;33m[{us10y_age_text}快取・不納入判定]\u001b[0m"
        elif macro_data.get("us10y_is_cache", False):
            us10y_suffix = " \u001b[1;33m[快取]\u001b[0m"
    us10y_val_str = (
        f"\u001b[1;36m{float(us10y):.2f}%\u001b[0m{us10y_suffix}"
        if (us10y is not None and float(us10y) > 0)
        else "\u001b[1;31m獲取數據失敗\u001b[0m"
    )
    source_tag = "，單一來源" if "engine_buffer" in macro_data and not _engine else ""
    flip_val_str = (
        f"\u001b[1;35m{float(gamma_flip_line):,.2f}\u001b[0m{gex_suffix}"
        + (
            f" (SPY Flip ${spy_flip_px:,.2f}，緩衝 {approx}{flip_buf:+.2f}%{source_tag})"
            if flip_buf is not None
            and (_engine is not None or not _spy_ratio_suspect(macro_data))
            else ""
        )
        if (gamma_flip_line is not None and float(gamma_flip_line) > 0)
        else "\u001b[1;31m獲取數據失敗\u001b[0m"
    )

    core_lines = [
        f" ├─ S&P 500 Index (SPX): {spx_val_str}",
        f" ├─ 恐慌指數 (VIX): {vix_val_str}",
        f" ├─ VIX 期限結構 (VTS): {_format_vts(macro_data)}",
        f" ├─ 10年期美債收益率 (US10Y): {us10y_val_str}",
        f" └─ 零 Gamma 翻轉線 (GEX Flip): {flip_val_str}",
    ]
    buffer_note = None if _engine is None else format_buffer_note(_engine)
    if buffer_note:
        core_lines[-1] = core_lines[-1].replace(" └─ ", " ├─ ", 1)
        core_lines.append(f" └─ {buffer_note}")
    core_panel = "```ansi\n" + "\n".join(core_lines) + "\n```"

    raw_credit = macro_data.get("credit_spreads")
    credit_spreads: dict[str, Any] = raw_credit if isinstance(raw_credit, dict) else {}

    hy_lines = _format_hy_oas_risk_lines(_hy_oas_state_obj, credit_spreads)
    risk_lines = [
        f" ├─ 零 Gamma 踩踏: {short_gamma_status}",
        f" ├─ 經濟衰退警告: {recession_status}",
        f" ├─ 流動性狀態: {escape_win_display}",
        *hy_lines,
    ]
    complacency_note = _complacency_note(macro_data, vix, us10y, wti)
    if complacency_note:
        risk_lines.append(complacency_note)
    else:
        # 降速器列為樹尾節點；其子列（若有）不再接續直線
        tail = len(risk_lines) - len(hy_lines)
        risk_lines[tail] = risk_lines[tail].replace(" ├─ ", " └─ ", 1)
        risk_lines[tail + 1 :] = [
            line.replace(" │  ", "    ", 1) for line in risk_lines[tail + 1 :]
        ]
    risk_inner = "\n".join(risk_lines)
    if len(risk_inner) > 1024 - len("```ansi\n\n```"):
        risk_inner = _truncate_with_boundary(risk_inner, 1024 - len("```ansi\n\n```"))
    risk_panel = "```ansi\n" + risk_inner + "\n```"

    wti_val_str = (
        f"\u001b[1;33m${float(wti):.2f}\u001b[0m"
        if (wti is not None and float(wti) > 0)
        else "\u001b[1;31m獲取數據失敗\u001b[0m"
    )
    rrp_change_str = _format_rrp_change(rrp, rrp_change_30d)
    rrp_val_str = (
        f"\u001b[1;36m${float(rrp):,.1f}B\u001b[0m{rrp_change_str}"
        # RRP 餘額趨近 0 是真實狀態（2026 年約 $0.2–0.3B），0 不代表抓取失敗
        if (rrp is not None and float(rrp) >= 0)
        else "\u001b[1;31m獲取數據失敗\u001b[0m"
    )
    fed_bal_str = (
        f"\u001b[1;32m${float(fed_balance):.2f}T\u001b[0m"
        if (fed_balance is not None and float(fed_balance) > 0)
        else "\u001b[1;31m獲取數據失敗\u001b[0m"
    )
    fg_val_str = (
        f"\u001b[1;36m{float(fear_greed):.1f}\u001b[0m"
        if (fear_greed is not None and float(fear_greed) > 0)
        else "\u001b[1;31m獲取數據失敗\u001b[0m"
    )
    sahm_str = _format_sahm_rule(sahm_rule, macro_data.get("sahm_rule_date"))
    uer_val_str = (
        f"\u001b[1;33m{float(uer):.1f}%\u001b[0m{sahm_str}"
        if (uer is not None and float(uer) > 0)
        else "\u001b[1;31m獲取數據失敗\u001b[0m"
    )

    today_et = _now_et().date()
    hy_spread = credit_spreads.get("hy")
    ig_spread = credit_spreads.get("ig")
    hy_age_days = _credit_spread_age_days(hy_spread, today_et)
    ig_age_days = _credit_spread_age_days(ig_spread, today_et)
    severe_stale_sides = [
        side_name
        for side_name, age_days in (("HY", hy_age_days), ("IG", ig_age_days))
        if age_days is not None and age_days > _CREDIT_SPREAD_SEVERE_STALE_DAYS
    ]

    macro_lines = [
        f" ├─ WTI 原油價格: {wti_val_str}",
        f" ├─ 聯準會逆回購 (RRP): {rrp_val_str}",
        f" ├─ 聯準會資產負債表: {fed_bal_str}",
        _format_credit_spread(
            "高收益債利差 (HY OAS)",
            hy_spread,
            _HY_OAS_YELLOW_BPS,
            _HY_OAS_RED_BPS,
            today_et,
        ),
        _format_credit_spread(
            "投資級債利差 (IG OAS)",
            ig_spread,
            _IG_OAS_YELLOW_BPS,
            _IG_OAS_RED_BPS,
            today_et,
        ),
        _format_credit_spread_diff(
            hy_spread,
            ig_spread,
        ),
        _format_ted_spread(macro_data),
        f" ├─ FOMC 利率定價 (FedWatch): {fedwatch_desc}",
        f" ├─ CPI 年增率 (實際 vs 預期): {cpi_desc}",
        f" ├─ CNN 恐懼與貪婪指數: {fg_val_str}",
        f" └─ 美國失業率 (UER): {uer_val_str}",
        "",
    ]
    has_warning_note = False
    if macro_data.get("core_is_expired", False):
        core_age_text = _format_cache_age(macro_data.get("core_cache_age_seconds"))
        macro_lines.append(
            f" \u001b[1;33m⚠️ RRP / 資產負債表 / 恐懼與貪婪 / 失業率為 {core_age_text}"
            "快取（即時抓取失敗）\u001b[0m"
        )
        has_warning_note = True
    if severe_stale_sides:
        stale_sides_label = f"{'/'.join(severe_stale_sides)} OAS"
        macro_lines.append(
            f" \u001b[1;33m⚠️ 信用利差（{stale_sides_label}）數據滯後逾 "
            f"{_CREDIT_SPREAD_SEVERE_STALE_DAYS} 天｜待人工複核\u001b[0m"
        )
        has_warning_note = True
    if has_warning_note:
        macro_lines.append("")
    source_note = fedwatch_source_note(fedwatch_details.get("source"))
    if source_note:
        macro_lines.append(" " + source_note)
    elif macro_lines and macro_lines[-1] == "":
        macro_lines.pop()
    macro_panel = "```ansi\n" + "\n".join(macro_lines) + "\n```"

    calendar_panel = f"```\n └─ {cpi_nfp_calendar}\n```"

    # 4. 加入 Fields 到 Embed
    embed.add_field(
        name="📊 大盤與核心指標 (Market & Core Indices)",
        value=core_panel,
        inline=False,
    )
    embed.add_field(
        name="🛡️ 聯動風控引擎狀態 (Risk Engine Status)",
        value=risk_panel,
        inline=False,
    )
    embed.add_field(
        name="📈 流動性與總經指標 (Liquidity & Macro)",
        value=macro_panel,
        inline=False,
    )
    embed.add_field(
        name="📅 總經事件公布日程 (Macro Calendar)",
        value=calendar_panel,
        inline=False,
    )

    # 如果有降級警告，加入說明（依實際是否命中 LRU 快取回退區分文案，避免冷快取時誤稱已簡化運算）
    if is_degraded:
        if served_stale_cache:
            degradation_notice = (
                "**[警告] 偵測到系統記憶體負載 > 85%，已自動啟用 LRU 降級保護機制，"
                "簡化部分動態計算以確保系統穩定。**"
            )
            # Embed 時間戳為當下，須另外揭露快取資料實際年齡，避免誤讀為即時數據
            stale_age = macro_data.get("stale_cache_age_seconds")
            if isinstance(stale_age, (int, float)) and stale_age >= 0:
                degradation_notice += f"\n📦 本面板數據為約 {max(1, round(stale_age / 60.0))} 分鐘前之快取。"
        else:
            degradation_notice = (
                "**[警告] 偵測到系統記憶體負載 > 85%，尚無可用 LRU 快取可供降級回退，"
                "本次仍執行完整動態運算；記憶體壓力持續期間之後續請求將改用快取回應。**"
            )
        embed.add_field(
            name="⚠️ 系統降級警告",
            value=degradation_notice,
            inline=False,
        )

    embed.set_footer(text="Risk Engine | 總經大盤全局防禦系統")
    return embed


def build_calendar_embed(
    macro_events: List[Any],
    earnings_events: List[Any],
    fedwatch_prob: float | None,
) -> discord.Embed:
    """建立總經與財報事件日曆 Embed。"""
    rate_high = False
    rate_cut = False
    if fedwatch_prob is not None:
        if fedwatch_prob > 0.70:
            rate_high = True
        elif fedwatch_prob <= 0.40:
            rate_cut = True

    now_utc = datetime.now(timezone.utc)
    month_str = now_utc.strftime("%Y年%m月")

    color = discord.Color(0xE74C3C) if rate_high else discord.Color(0x3498DB)

    is_fallback = getattr(macro_events, "is_fallback", False)
    title_suffix = " [總經數據暫時無法獲取，正使用本地歷史快取]" if is_fallback else ""
    embed = NexusEmbed(
        title=f"🗓️ 總經與財報事件日曆 ({month_str}){title_suffix}",
        color=color,
        timestamp=now_utc,
    )

    if rate_high:
        embed.add_field(
            name="⚠️ 總經防護聯動 (Macro Defense)",
            value="`[風險預警] 利率維持高位（FedWatch 鷹派傾向）`",
            inline=False,
        )
    elif rate_cut:
        embed.add_field(
            name="🟢 總經防護聯動 (Macro Defense)",
            value="`[動態調整] 市場預期降息`",
            inline=False,
        )

    # Format Macro Events
    macro_text = ""
    if macro_events:
        for ev in macro_events[:15]:
            raw_name = getattr(ev, "event", "Unknown")
            name = translate_macro_event(raw_name) or raw_name
            try:
                time_dt = datetime.fromisoformat(
                    str(getattr(ev, "time", "")).replace("Z", "+00:00")
                )
                date_str = f"<t:{int(time_dt.timestamp())}:f>"
            except Exception:
                date_str = "`??-?? ??:??`"

            macro_text += f"* 🗓️ {date_str} {name}\n"

        macro_text += (
            "*(註：總經事件由邊緣爬蟲引擎自動從 TradingView 非同步抓取更新)*\n"
        )
    else:
        macro_text = "📭 [總經數據暫時無法獲取] 或當月無重大事件。\n*(註：總經事件由邊緣爬蟲引擎自動從 TradingView 非同步抓取更新)*\n"

    embed.add_field(
        name="💡 當月重要總經事件 (Macro Events) — 數據源: Edge Scraper",
        value=macro_text,
        inline=False,
    )

    # Format Earnings Events
    earn_text = ""
    if earnings_events:
        for ev in earnings_events[:10]:
            sym = getattr(ev, "symbol", "Unknown")
            tte = getattr(ev, "tte_hours", "N/A")
            date_val = getattr(ev, "date", "N/A")
            try:
                date_dt = datetime.strptime(str(date_val), "%Y-%m-%d")
                date_str = f"<t:{int(date_dt.timestamp())}:D>"
                relative_str = f"<t:{int(date_dt.timestamp())}:R>"
                earn_text += f"* 🗓️ {date_str} **{sym}** 財報發布 ({relative_str})\n"
            except Exception:
                date_str = f"`{date_val}`"
                earn_text += f"* 🗓️ {date_str} **{sym}** 財報發布 (TTE: {tte}h)\n"
        if len(earnings_events) > 10:
            earn_text += f"…另有 {len(earnings_events) - 10} 檔未列出\n"
    else:
        earn_text = "📭 您的自選標的近期無財報。"

    embed.add_field(
        name="📊 自選標的財報 (Earnings Calendar) — 數據源: Finnhub",
        value=earn_text,
        inline=False,
    )

    embed.set_footer(text="Calendar-Aware Guard")
    return embed
