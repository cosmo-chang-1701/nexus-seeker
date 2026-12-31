import math
from typing import Any, Mapping, Optional

from market_analysis.sentiment.skew_taxonomy import (
    PRIORITY_TRACKING_BADGE,
    is_long_gamma_sqz_callwall_exempt,
    priority_tracking_rank,
)


def _clean_float(val: Any, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool):
        return default
    try:
        res = float(val)
        return res if math.isfinite(res) else default
    except (TypeError, ValueError):
        return default


def _clean_opt_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        res = float(val)
        return res if math.isfinite(res) else None
    except (TypeError, ValueError):
        return None


def _first_opt_float(*values: Any) -> Optional[float]:
    """依序回傳第一個可解析為有限浮點數的值（保留 0.0）。"""
    for val in values:
        parsed = _clean_opt_float(val)
        if parsed is not None:
            return parsed
    return None


def _first_positive_float(*values: Any) -> Optional[float]:
    """依序回傳第一個大於 0 的有限浮點數，略過 0.0 哨兵值。"""
    for val in values:
        parsed = _clean_opt_float(val)
        if parsed is not None and parsed > 0.0:
            return parsed
    return None


def _parse_overhead_neg_swamp(raw: Any) -> bool:
    """判斷是否存在有效的上方負 Gamma 泥淖壓力。"""
    if raw is None or isinstance(raw, bool):
        return bool(raw)
    if isinstance(raw, (tuple, list)):
        if not raw:
            return False
        strike = _clean_opt_float(raw[0])
        return strike is not None and strike > 0.0
    if isinstance(raw, Mapping):
        if "strike" in raw:
            strike = _clean_opt_float(raw.get("strike"))
            return strike is not None and strike > 0.0
        return bool(raw)
    val = _clean_opt_float(raw)
    return val is not None and val > 0.0


def _extract_tf_state(
    psq_matrix: Any, tf: str
) -> tuple[Optional[float], Optional[str]]:
    """自 psq_matrix 萃取指定時間框架的 (momentum_value, momentum_color)。"""
    if not isinstance(psq_matrix, Mapping):
        return None, None
    entry = psq_matrix.get(tf)
    if entry is None:
        return None, None
    if isinstance(entry, Mapping):
        raw_mom = (
            entry.get("momentum_value")
            if entry.get("momentum_value") is not None
            else entry.get("momentum")
        )
        raw_color = entry.get("momentum_color")
        color = raw_color if isinstance(raw_color, str) else None
        return _clean_opt_float(raw_mom), color
    if isinstance(entry, (int, float)) and not isinstance(entry, bool):
        return _clean_opt_float(entry), None
    raw_mom = getattr(entry, "momentum_value", getattr(entry, "momentum", None))
    raw_color = getattr(entry, "momentum_color", None)
    color = raw_color if isinstance(raw_color, str) else None
    return _clean_opt_float(raw_mom), color


def compute_realtime_insights(
    data: dict[str, Any], magnet_available: bool = False
) -> str:
    if not isinstance(data, dict):
        return ""
    sym = data.get("symbol") or "UNKNOWN"
    spot = _clean_float(data.get("spot"), 0.0)
    max_pain = _clean_float(data.get("max_pain"), 0.0)
    put_wall = _clean_float(data.get("put_wall"), 0.0)
    gex_status = data.get("gex_status") or "UNKNOWN"

    raw_gex_prof = data.get("gex_profile_data")
    gex_profile_dict: Mapping[str, Any] = (
        raw_gex_prof if isinstance(raw_gex_prof, Mapping) else {}
    )
    raw_gex_metrics = data.get("gex_metrics")
    gex_metrics_dict: Mapping[str, Any] = (
        raw_gex_metrics if isinstance(raw_gex_metrics, Mapping) else {}
    )
    raw_radar = data.get("radar_cache")
    radar_cache: Mapping[str, Any] = raw_radar if isinstance(raw_radar, Mapping) else {}
    raw_quote = data.get("quote")
    quote_dict: Mapping[str, Any] = raw_quote if isinstance(raw_quote, Mapping) else {}

    gamma_flip = _first_positive_float(
        data.get("gamma_flip"),
        gex_profile_dict.get("gamma_flip"),
        gex_metrics_dict.get("gamma_flip"),
        radar_cache.get("gamma_flip"),
    )
    put_wall_gex = _first_opt_float(
        data.get("put_wall_gex"),
        gex_profile_dict.get("put_wall_gex"),
        gex_metrics_dict.get("put_wall_gex"),
        radar_cache.get("put_wall_gex"),
    )
    dp_val = _first_opt_float(
        data.get("dp"),
        quote_dict.get("dp"),
        radar_cache.get("dp"),
    )
    has_overhead_neg_swamp = any(
        _parse_overhead_neg_swamp(v)
        for v in (
            data.get("overhead_neg_gex_swamp"),
            gex_profile_dict.get("overhead_neg_gex_swamp"),
            gex_metrics_dict.get("overhead_neg_gex_swamp"),
            radar_cache.get("overhead_neg_gex_swamp"),
        )
    )
    psq_matrix = (
        data.get("psq_matrix")
        if isinstance(data.get("psq_matrix"), Mapping)
        else radar_cache.get("psq_matrix")
    )
    w_mom_raw, _ = _extract_tf_state(psq_matrix, "W")
    d3_mom_raw, _ = _extract_tf_state(psq_matrix, "3D")
    m15_mom_raw, m15_color_raw = _extract_tf_state(psq_matrix, "15m")
    w_mom = (
        w_mom_raw if w_mom_raw is not None else _clean_opt_float(data.get("w_momentum"))
    )
    d3_mom = (
        d3_mom_raw
        if d3_mom_raw is not None
        else _clean_opt_float(data.get("d3_momentum"))
    )
    m15_mom = (
        m15_mom_raw
        if m15_mom_raw is not None
        else _clean_opt_float(data.get("m15_momentum"))
    )
    m15_color = (
        m15_color_raw
        if m15_color_raw is not None
        else (data.get("m15_color") if isinstance(data.get("m15_color"), str) else None)
    )

    # Optional fields for deeper analysis if present
    uoa_calls_vol = _clean_float(data.get("uoa_calls_vol"), 0.0)
    uoa_puts_vol = _clean_float(data.get("uoa_puts_vol"), 0.0)
    # Skew 分位 / IVR 未知時為 None：相關判斷一律跳過 (不補 50 冒充中性)。
    sp_raw = data.get("skew_percentile")
    skew_percentile = _clean_float(sp_raw, math.nan) if sp_raw is not None else math.nan
    sp_hi = math.isfinite(skew_percentile) and skew_percentile >= 70.0
    sp_lo = math.isfinite(skew_percentile) and skew_percentile <= 30.0

    if max_pain > 0 and spot > 0:
        dist_pct = (spot - max_pain) / max_pain * 100
    else:
        dist_pct = 0.0

    has_neg_status = "NEG" in str(gex_status).upper()
    below_gamma_flip = (
        spot > 0.0 and gamma_flip is not None and gamma_flip > 0.0 and spot < gamma_flip
    )
    neg = has_neg_status or below_gamma_flip
    has_neg_put_wall_gex = put_wall_gex is not None and put_wall_gex < 0.0

    # RiskContext: 底牆危機判斷（含負 GEX 助跌 PutWall 逼近）
    is_put_wall_crisis = False
    near_neg_put_wall = False
    if put_wall > 0 and spot > 0:
        distance_to_pw = (spot - put_wall) / spot
        if distance_to_pw <= 0.02 and (neg or has_neg_put_wall_gex):
            is_put_wall_crisis = True
            near_neg_put_wall = True

    if is_put_wall_crisis:
        max_pain_diff = round(dist_pct, 1)
        return f"• ⚠️ {sym}: 雖然股價距離 Max Pain 有 {max_pain_diff}% 的偏差，但因現價已穿透/逼近做市商 PutWall 防線，進入負 Gamma 禁區。做市商 Delta 剛性拋壓（Delta Negative Feedback Loop）已全面主導盤面。此處散戶搶購 Call 的偏斜亢奮將加劇做市商的對沖拋售壓力，嚴禁任何左側接刀行為，靜待底牆企穩。"

    # 1. 籌碼狀態
    chip_status = "⚖️ 籌碼結構與情緒波動相對均衡"
    if uoa_calls_vol > uoa_puts_vol * 1.5 and uoa_calls_vol > 0 and sp_lo:
        chip_status = "🔥 籌碼面呈大額買權掃貨且看漲情緒亢奮"
    elif uoa_puts_vol > uoa_calls_vol * 1.5 and uoa_puts_vol > 0 and sp_hi:
        chip_status = "⚠️ 籌碼面顯現大額避險 Put 流入且下行保護需求高企"
    elif uoa_calls_vol > uoa_puts_vol * 1.5 and uoa_calls_vol > 0:
        chip_status = "📈 籌碼面出現大額 Call 掃單"
    elif uoa_puts_vol > uoa_calls_vol * 1.5 and uoa_puts_vol > 0:
        chip_status = "📉 籌碼面湧現大額 Put 避險買盤"
    elif sp_hi:
        chip_status = "🛡️ 情緒面呈現 Put 偏斜昂貴，避險情緒高溫"
    elif sp_lo:
        chip_status = "🚀 情緒面呈現 Call 偏斜亢奮，散戶搶購看漲"

    w_neg = w_mom is not None and w_mom < 0.0
    d3_neg = d3_mom is not None and d3_mom < 0.0
    m15_weak = (m15_mom is not None and m15_mom < 0.0) or m15_color == "DarkBlue"
    steep_plunge = dp_val is not None and dp_val <= -5.0
    suppress_magnet = (
        neg or steep_plunge or (w_neg and d3_neg) or m15_weak or has_overhead_neg_swamp
    )

    # 2. 量化偏離事實（magnet_available 為 False 時僅陳述偏差，不作磁吸／壓回判讀）
    if not magnet_available:
        dev_fact = f"，股價距離 Max Pain 有 {dist_pct:.1f}% 的偏差"
    elif neg and dist_pct < -10.0:
        dev_fact = f"，股價距離 Max Pain 有 {dist_pct:.1f}% 的偏差，但處負 Gamma 環境，磁吸效應不成立"
    elif suppress_magnet and dist_pct < -10.0:
        dev_fact = f"，股價距離 Max Pain 有 {dist_pct:.1f}% 的偏差，但短線結構／動能轉弱，磁吸效應不成立"
    elif dist_pct < -10.0:
        dev_fact = (
            f"，股價距離 Max Pain 有 {dist_pct:.1f}% 的偏差，存在顯著的向上磁吸效應"
        )
    else:
        dev_fact = f"，股價距離 Max Pain 有 {dist_pct:.1f}% 的偏差，面臨向上動能衰退與拉回修正壓力"

    # 3. 實盤防禦指引
    gex_dict: Mapping[str, Any] = (
        gex_profile_dict if gex_profile_dict else gex_metrics_dict
    )
    psq_raw = data.get("psq_result")
    psq_mom: Optional[float] = None
    if isinstance(psq_raw, Mapping):
        psq_mom = _clean_opt_float(
            psq_raw.get("momentum", psq_raw.get("momentum_value"))
        )
    elif psq_raw is not None:
        psq_mom = _clean_opt_float(getattr(psq_raw, "momentum_value", None))

    net_gex_val = _first_opt_float(
        data.get("net_gex"),
        gex_profile_dict.get("net_gex"),
        gex_metrics_dict.get("net_gex"),
    )
    sqz_mom_val = _clean_opt_float(
        data.get("sqz_momentum")
        if data.get("sqz_momentum") is not None
        else (
            data.get("squeeze_momentum")
            if data.get("squeeze_momentum") is not None
            else psq_mom
        )
    )
    call_wall_val = _first_opt_float(
        data.get("call_wall"),
        gex_profile_dict.get("call_wall"),
        gex_metrics_dict.get("call_wall"),
    )
    prev_cw_val = _first_positive_float(
        data.get("previous_call_wall"),
        gex_profile_dict.get("previous_call_wall"),
        gex_metrics_dict.get("previous_call_wall"),
    )
    reanchored_up = bool(
        data.get("call_wall_reanchored_up")
        or gex_profile_dict.get("call_wall_reanchored_up")
        or gex_metrics_dict.get("call_wall_reanchored_up")
        or gex_dict.get("call_wall_reanchored_up")
    )
    is_sqz_exp_raw = data.get("is_sqz_expanding")
    is_sqz_exp = is_sqz_exp_raw if isinstance(is_sqz_exp_raw, bool) else None
    is_skew_exempt = is_long_gamma_sqz_callwall_exempt(
        net_gex_val,
        sqz_mom_val,
        call_wall=call_wall_val,
        previous_call_wall=prev_cw_val,
        call_wall_reanchored_up=reanchored_up,
        is_sqz_expanding=is_sqz_exp,
        spot=spot if spot > 0.0 else None,
        gamma_flip=gamma_flip,
        w_momentum=w_mom,
        d3_momentum=d3_mom,
        m15_momentum=m15_mom,
        m15_color=m15_color,
        has_overhead_neg_swamp=has_overhead_neg_swamp,
        near_neg_put_wall=near_neg_put_wall,
    )
    market_regime_val = (
        str(data.get("market_regime"))
        if data.get("market_regime") is not None
        else None
    )

    ivr_raw = data.get("iv_rank")
    iv_rank = _clean_float(ivr_raw, math.nan) if ivr_raw is not None else math.nan

    if is_skew_exempt and not neg and not suppress_magnet and sp_hi:
        chip_status = "🟢 正 Gamma 動能擴張且 CallWall 上移（高 Skew 豁免）"
        guidance = (
            "；處於 LONG_GAMMA 且日線 SQZ 擴張、CallWall 動態上移，"
            "豁免高 Skew 避險防禦，建議現貨續抱追蹤。"
        )
        if priority_tracking_rank(is_skew_exempt, market_regime_val) == 1:
            guidance += f"（大盤轉正，列為 {PRIORITY_TRACKING_BADGE}）"
    elif suppress_magnet and dist_pct <= 10.0:
        if neg and dist_pct < 0:
            guidance = "；負 Gamma 環境禁止賣 Put 與左側接刀，短線未止跌，勿盲目抄底，持股可逢反彈賣出 Covered Call 防禦。"
        elif magnet_available:
            guidance = "；短線未止跌，勿盲目抄底，磁吸效應不成立，建議維持防禦觀望。"
        else:
            guidance = "；短線未止跌，勿盲目抄底，建議維持防禦觀望。"
    elif math.isfinite(iv_rank) and iv_rank < 15.0:
        if not magnet_available:
            guidance = "；IVR 處於絕對低位，避免賣出期權的 Vega 擴張風險。"
        elif dist_pct < 0:
            guidance = "；IVR 處於絕對低位，具備高盈虧比的買方建倉條件。建議僅以單腿買入看漲期權 (Long Call) 捕捉磁吸效應，避免 Vega 擴張風險。"
        else:
            guidance = "；IVR 處於絕對低位，建議僅以單腿買入看跌期權 (Long Put) 防禦，避免賣出期權的 Vega 擴張風險。"
    elif not magnet_available and dist_pct < -10.0 and not sp_lo:
        # 下行偏離的建倉建議以磁吸回升為理由，磁吸不可用時改為防禦
        guidance = "；操作上建議保持現貨防禦，嚴禁單腿操作。"
    else:
        guidance = "；操作上建議於支撐區間分批逢低吸納，降低建倉成本。"
        if dist_pct < -10.0 and sp_hi:
            # 僅在 IVR 已知且 <= 80、Net GEX 已知且非負、且不在財報鎖定窗口時才可建議賣 Put
            if (
                not data.get("earnings_lockout")
                and math.isfinite(iv_rank)
                and iv_rank <= 80.0
                and net_gex_val is not None
                and net_gex_val >= 0.0
            ):
                guidance = "；雖有磁吸引力但避險情緒仍重，建議透過賣出 CSP（備兌看跌）分批建倉，避免單腿買入。"
            else:
                guidance = "；雖有磁吸引力但避險情緒仍重，建議觀望；持股者僅考慮 Covered Call。"
        elif dist_pct < -10.0 and sp_lo:
            guidance = "；此時散戶搶購情緒極端，防範主力拉回殺多，嚴禁盲目單腿裸買 Call，建議逢高分批鎖定利潤。"
        elif dist_pct < -10.0 and uoa_calls_vol > uoa_puts_vol * 1.5:
            guidance = "；量化磁吸與多頭籌碼共振，可於波動下緣分批逢低吸納。"
        elif dist_pct < -10.0:
            guidance = "；操作上建議保持現貨防禦，嚴禁單腿操作。"
        elif dist_pct > 10.0 and sp_hi:
            guidance = "；操作上應嚴禁單腿追高，建議以現貨持有搭配賣出 OTM Call（備兌看漲）進行防禦保護，或買入 Put 鎖定下行風險。"
        elif dist_pct > 10.0 and sp_lo:
            guidance = "；此時散戶搶購情緒極端，防範主力拉回殺多，嚴禁盲目單腿裸買 Call，建議逢高分批鎖定利潤。"
        elif dist_pct > 10.0:
            guidance = "；操作上建議保持現貨防禦，嚴禁單腿操作。"

    emoji, text = chip_status.split(" ", 1)
    return f"• {emoji} {sym}: {text}{dev_fact}{guidance}"
