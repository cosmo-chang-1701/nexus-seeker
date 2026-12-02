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


def compute_realtime_insights(data: dict[str, Any]) -> str:
    if not isinstance(data, dict):
        return ""
    sym = data.get("symbol") or "UNKNOWN"
    spot = _clean_float(data.get("spot"), 0.0)
    max_pain = _clean_float(data.get("max_pain"), 0.0)
    put_wall = _clean_float(data.get("put_wall"), 0.0)
    gex_status = data.get("gex_status") or "UNKNOWN"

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

    # RiskContext: 底牆危機判斷
    is_put_wall_crisis = False
    if put_wall > 0 and spot > 0:
        distance_to_pw = (spot - put_wall) / spot
        if distance_to_pw <= 0.02 and "NEG" in str(gex_status).upper():
            is_put_wall_crisis = True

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

    neg = "NEG" in str(gex_status).upper()

    # 2. 量化偏離事實
    if neg and dist_pct < -10.0:
        dev_fact = f"，股價距離 Max Pain 有 {dist_pct:.1f}% 的偏差，但處負 Gamma 環境，磁吸效應不成立"
    elif dist_pct < -10.0:
        dev_fact = (
            f"，股價距離 Max Pain 有 {dist_pct:.1f}% 的偏差，存在顯著的向上磁吸效應"
        )
    else:
        dev_fact = f"，股價距離 Max Pain 有 {dist_pct:.1f}% 的偏差，面臨向上動能衰退與拉回修正壓力"

    # 3. 實盤防禦指引
    raw_gex = data.get("gex_profile_data")
    if not isinstance(raw_gex, Mapping):
        raw_gex = data.get("gex_metrics")
    gex_dict: Mapping[str, Any] = raw_gex if isinstance(raw_gex, Mapping) else {}
    psq_raw = data.get("psq_result")
    psq_mom: Optional[float] = None
    if isinstance(psq_raw, Mapping):
        psq_mom = _clean_opt_float(
            psq_raw.get("momentum", psq_raw.get("momentum_value"))
        )
    elif psq_raw is not None:
        psq_mom = _clean_opt_float(getattr(psq_raw, "momentum_value", None))

    net_gex_val = _clean_opt_float(
        data.get("net_gex")
        if data.get("net_gex") is not None
        else gex_dict.get("net_gex")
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
    call_wall_val = _clean_opt_float(
        data.get("call_wall")
        if data.get("call_wall") is not None
        else gex_dict.get("call_wall")
    )
    top_prev_cw = _clean_opt_float(data.get("previous_call_wall"))
    prev_cw_val = (
        top_prev_cw
        if top_prev_cw is not None and top_prev_cw > 0.0
        else _clean_opt_float(gex_dict.get("previous_call_wall"))
    )
    reanchored_up = bool(
        data.get("call_wall_reanchored_up") or gex_dict.get("call_wall_reanchored_up")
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
    )
    market_regime_val = (
        str(data.get("market_regime"))
        if data.get("market_regime") is not None
        else None
    )

    ivr_raw = data.get("iv_rank")
    iv_rank = _clean_float(ivr_raw, math.nan) if ivr_raw is not None else math.nan

    if is_skew_exempt and not neg and sp_hi:
        chip_status = "🟢 正 Gamma 動能擴張且 CallWall 上移（高 Skew 豁免）"
        guidance = (
            "；處於 LONG_GAMMA 且日線 SQZ 擴張、CallWall 動態上移，"
            "豁免高 Skew 避險防禦，建議現貨續抱追蹤。"
        )
        if priority_tracking_rank(is_skew_exempt, market_regime_val) == 1:
            guidance += f"（大盤轉正，列為 {PRIORITY_TRACKING_BADGE}）"
    elif math.isfinite(iv_rank) and iv_rank < 15.0:
        if dist_pct < 0:
            guidance = "；IVR 處於絕對低位，具備高盈虧比的買方建倉條件。建議透過買入看漲期權 (Long Call) 或構建借方價差 (Debit Spread) 捕捉磁吸效應，避免 Vega 擴張風險。"
        else:
            guidance = "；IVR 處於絕對低位，建議以買入看跌期權 (Long Put) 或借方價差 (Debit Spread) 防禦，避免賣出期權的 Vega 擴張風險。"
    else:
        guidance = "；操作上建議於支撐區間分批逢低吸納，降低建倉成本。"
        if dist_pct < -10.0 and sp_hi:
            guidance = "；雖有磁吸引力但避險情緒仍重，建議透過賣出 CSP（備兌看跌）分批建倉，避免單腿買入。"
        elif dist_pct < -10.0 and sp_lo:
            guidance = "；此時散戶搶購情緒極端，防範主力拉回殺多，嚴禁盲目單腿裸買 Call，建議逢高分批鎖定利潤。"
        elif dist_pct < -10.0 and uoa_calls_vol > uoa_puts_vol * 1.5:
            guidance = "；量化磁吸與多頭籌碼共振，可於波動下緣分批逢低吸納，或部署 Bull Put Spread 策略。"
        elif dist_pct < -10.0:
            guidance = "；操作上建議保持現貨防禦，嚴禁單腿操作。"
        elif dist_pct > 10.0 and sp_hi:
            guidance = "；操作上應嚴禁單腿追高，建議以現貨持有搭配賣出 OTM Call（備兌看漲）進行防禦保護，或買入 Put 鎖定下行風險。"
        elif dist_pct > 10.0 and sp_lo:
            guidance = "；此時散戶搶購情緒極端，防範主力拉回殺多，嚴禁盲目單腿裸買 Call，建議逢高分批鎖定利潤。"
        elif dist_pct > 10.0:
            guidance = "；操作上建議保持現貨防禦，嚴禁單腿操作。"

    if neg and dist_pct < 0:
        guidance = (
            "；負 Gamma 環境禁止賣 Put 與左側接刀，持股可逢反彈賣出 Covered Call 防禦。"
        )

    emoji, text = chip_status.split(" ", 1)
    return f"• {emoji} {sym}: {text}{dev_fact}{guidance}"
