import math
from datetime import datetime
from typing import Any, Dict, Optional, Tuple

import market_time

from market_analysis.atr_utils import compute_atr_15m_from_df
from market_analysis.index_microstructure import estimate_symbol_gamma_flip
from market_analysis.room_threshold import (
    compute_dynamic_room_threshold,
    evaluate_wall_buffer,
)
from market_analysis.uoa_telemetry import is_uoa_direction_flipped

from . import logger
from ._shared import resolve_room_threshold_inputs
from .constants import (
    _ENTRY_VOLUME_LOOKBACK_BARS,
    _LEFT_ENTRY_CALL_BTO_MIN_DTE,
    _LEFT_ENTRY_CALL_BTO_MIN_NOTIONAL_USD,
    _LEFT_ENTRY_CALL_BTO_MIN_RATIO,
    _LEFT_ENTRY_CANDIDATE_MIN_DTE,
    _LEFT_ENTRY_CAPITULATION_RANGE_RATIO,
    _LEFT_ENTRY_DOJI_BODY_RANGE_RATIO,
    _LEFT_ENTRY_DRAGONFLY_WICK_RANGE_RATIO,
    _LEFT_ENTRY_IVR_SPREAD_THRESHOLD,
    _LEFT_ENTRY_PIN_BAR_WICK_RATIO,
    _LEFT_ENTRY_PUT_STO_MIN_DTE,
    _LEFT_ENTRY_PUT_STO_MIN_NOTIONAL_USD,
    _LEFT_ENTRY_PUT_STO_MIN_RATIO,
    _LEFT_ENTRY_PUT_WALL_GEX_PROXY_THRESHOLD,
    _LEFT_ENTRY_PUT_WALL_LOWER_PCT,
    _LEFT_ENTRY_PUT_WALL_UPPER_PCT,
    _LEFT_ENTRY_UOA_CHASE_MIN_PREMIUM_USD,
    _LEFT_ENTRY_UOA_CHASE_RATIO_THRESHOLD,
    _LEFT_ENTRY_VOLUME_EXHAUST_MULT,
    _LEFT_ENTRY_VOLUME_PANIC_MULT,
    _LEFT_ENTRY_VTS_BACKWARDATION_RATIO,
    _LEFT_ENTRY_VWAP_ATR_MULT,
    _LEFT_ENTRY_RSI_MAX,
)


# --- 左側交易六重嚴格過濾鐵律 (逆勢均值回歸／做市商 Put Wall 底牆接刀) ---
# 結構曾比照已退役的原右側六重鐵律 (opportunity_cost.py，2026-10 刪除) 的組裝方式：共用衍生資料、
# reasons 列表原地累積、條件五/六在 1-4 未全數通過時短路略過 (⏭️ 標記)，
# orchestrator 對六項條件 AND 後回傳整體結果。技術定義方向與原右側相反，故
# 同一時間點同一標的技術上幾乎不可能同時滿足兩套條件一。


def _detect_bullish_reversal_candle_pattern(df_15m: Any) -> Tuple[bool, str]:
    """K棒形態拒絕灌壓判定 (左側條件一子檢查)。

    本模組唯一全新發明的量化原語——全倉搜尋確認程式庫先前完全沒有任何 K 棒
    型態辨識邏輯 (無 hammer/doji/pin_bar 相關函式)。此為啟發式代理判定，非
    嚴謹的技術分析形態庫，門檻為經驗值，非逐 K 線形態學精算。

    排除「大陰線實體灌破」(收盤價貼近最低價的大陰線，代表拋壓仍在加速)；
    必須改為出現以下任一止跌訊號才視為通過：
    (a) 錘頭/Pin Bar：下影線長度 >= 實體 × _LEFT_ENTRY_PIN_BAR_WICK_RATIO；
    (b) 蜻蜓十字 (Dragonfly Doji)：實體 <= 全距 × 10% 且下影線 >= 全距 × 60%。
        錘頭的實體比例判定在實體趨近零時會退化 (任何數 >= 0 恆真)，必須靠
        body > 0 防呆排除墓碑十字，但那同時也排除了這個教科書級的底部反轉
        訊號，故以佔全距比例獨立判定補回；
    (c) 連續 2 根實體收窄且未破前低 (孕線整理雛形的簡化代理：後一根
        實體小於前一根，前一根實體亦不大於再前一根，且後兩根低點皆未低於
        再前一根的低點)。
    資料不足 (< 3 根 K 棒) 一律 fail-safe 判定未通過。
    """
    if df_15m is None or len(df_15m) < 3:
        return False, "K 棒資料不足，無法判定止跌型態"

    last = df_15m.iloc[-1]
    o, c, h, low_v = (
        float(last["Open"]),
        float(last["Close"]),
        float(last["High"]),
        float(last["Low"]),
    )
    rng = h - low_v
    body = abs(c - o)

    is_capitulation = False
    if rng > 0 and c < o:
        close_to_low_ratio = (c - low_v) / rng
        is_capitulation = close_to_low_ratio < _LEFT_ENTRY_CAPITULATION_RANGE_RATIO

    lower_wick = min(o, c) - low_v
    is_hammer = (
        rng > 0 and body > 0 and lower_wick >= body * _LEFT_ENTRY_PIN_BAR_WICK_RATIO
    )
    is_dragonfly = (
        rng > 0
        and body <= rng * _LEFT_ENTRY_DOJI_BODY_RANGE_RATIO
        and lower_wick >= rng * _LEFT_ENTRY_DRAGONFLY_WICK_RANGE_RATIO
    )

    prev = df_15m.iloc[-2]
    prev2 = df_15m.iloc[-3]
    prev_body = abs(float(prev["Close"]) - float(prev["Open"]))
    prev2_body = abs(float(prev2["Close"]) - float(prev2["Open"]))
    is_narrowing = (
        body < prev_body
        and prev_body <= prev2_body
        and low_v >= float(prev["Low"])
        and float(prev["Low"]) >= float(prev2["Low"])
    )

    has_reversal_signal = is_hammer or is_dragonfly or is_narrowing

    if is_capitulation:
        return False, "大陰線實體灌破 (Close≈Low)，拋壓仍在加速，非止跌訊號"
    if not has_reversal_signal:
        return False, "未偵測到錘頭/Pin Bar、蜻蜓十字或連續 2 根實體收窄止跌訊號"
    if is_hammer:
        return True, "錘頭/Pin Bar 止跌訊號"
    if is_dragonfly:
        return True, "蜻蜓十字 (Dragonfly Doji) 止跌訊號"
    return True, "連續 2 根實體收窄止跌訊號"


async def _confirm_left_entry_condition1_exhaustion_reversal(
    candidate_symbol: str,
    target_spot: float,
    session_vwap: float,
    reasons: list,
    df_15m: Optional[Any] = None,
    atr_15m: Optional[float] = None,
) -> Tuple[bool, Optional[Any]]:
    """左側條件一：結構性空頭力竭與極值乖離確認。

    15m K 線抓取傳 force_refresh=True（背景路徑由 get_history_df 的 bar 對齊快取
    承接：到期 = 下一根 15m 收盤 + 60 秒，互動路徑才真的強刷），且一律先經
    `price_volume_alert.trim_to_confirmed_15m_bars()` 截斷至最近一根**已收盤**
    K 棒：AGENTS.md 與 price_volume_alert.py 的模組 docstring 都明確警告過
    已退役的原右側條件一 (opportunity_cost.py) 沿用的抓取方式不檢查 bar 完整性、不強制
    刷新，並指名「新的日內K棒邏輯不應照抄該模式」。這對本條件尤其關鍵——
    「縮量窒息 (量 <= 0.7x 均量)」若用尚在成型的 K 棒判定，會在每根 K 棒的
    前段時間恆為真，形成危險方向的偽陽性；錘頭/Pin Bar 形態判定同樣會因
    Close/Low 仍在變動而失真。

    回傳 (是否通過, 本次抓取的 df_15m)，供呼叫端 (regime_classifier.py 路由至
    Regime I 時) 重用同一份 frame，避免對同一標的重複抓取。
    """
    if target_spot <= 0:
        reasons.append("左側條件一❌：candidate 現價無效")
        return False, df_15m

    if df_15m is None:
        try:
            from services import market_data_service

            df_15m = await market_data_service.get_history_df(
                candidate_symbol, period="5d", interval="15m", force_refresh=True
            )
        except Exception as e:
            df_15m = None
            logger.warning(f"[{candidate_symbol}] 左側條件一 15m K 線抓取失敗: {e}")

    from market_analysis.price_volume_alert import trim_to_confirmed_15m_bars

    df_confirmed = trim_to_confirmed_15m_bars(df_15m)
    if df_confirmed is None or len(df_confirmed) < _ENTRY_VOLUME_LOOKBACK_BARS + 1:
        reasons.append("左側條件一❌：15m 已收盤 K 線資料不足，無法確認極值乖離")
        return False, df_15m

    # ATR₁₅ₘ 就地從上方已抓取的同一份 frame 計算，不再另外呼叫 fetch_atr_15m()
    # ——後者抓的正是同樣的 period="5d", interval="15m"，重複呼叫等於對同一標的
    # 多發一次 force_refresh 真實請求，且可能取到與手上 K 棒不同快照的 ATR。
    # 呼叫端 (Regime 分類器路由至 Regime I) 已算好時直接沿用同一個值。
    if atr_15m is None:
        atr_15m = compute_atr_15m_from_df(df_confirmed)

    if session_vwap <= 0 or math.isnan(session_vwap):
        reasons.append("左側條件一❌：Session VWAP 抓取失敗，無法計算乖離門檻")
        return False, df_15m
    if atr_15m <= 0 or math.isnan(atr_15m):
        reasons.append("左側條件一❌：ATR₁₅ₘ 無法取得，無法計算乖離門檻")
        return False, df_15m

    deviation_threshold = session_vwap - _LEFT_ENTRY_VWAP_ATR_MULT * atr_15m
    is_deep_deviation = target_spot <= deviation_threshold

    try:
        import pandas_ta as ta

        rsi_series = ta.rsi(df_confirmed["Close"], length=14)
        rsi_val = (
            float(rsi_series.iloc[-1])
            if rsi_series is not None and not rsi_series.empty
            else float("nan")
        )
    except Exception as e:
        rsi_val = float("nan")
        logger.warning(f"[{candidate_symbol}] 左側條件一 RSI 計算失敗: {e}")

    is_oversold = not math.isnan(rsi_val) and rsi_val <= _LEFT_ENTRY_RSI_MAX

    pattern_ok, pattern_reason = _detect_bullish_reversal_candle_pattern(df_confirmed)

    last_bar = df_confirmed.iloc[-1]
    lookback_bars = df_confirmed.iloc[-(_ENTRY_VOLUME_LOOKBACK_BARS + 1) : -1]
    close_val = float(last_bar["Close"])
    low_val = float(last_bar["Low"])
    high_val = float(last_bar["High"])
    volume_val = float(last_bar["Volume"])
    avg_volume = float(lookback_bars["Volume"].mean())

    is_exhaustion_volume = (
        avg_volume > 0 and volume_val <= avg_volume * _LEFT_ENTRY_VOLUME_EXHAUST_MULT
    )
    rng = high_val - low_val
    closed_at_low = (
        rng > 0 and (close_val - low_val) / rng < _LEFT_ENTRY_CAPITULATION_RANGE_RATIO
    )
    is_panic_absorption = (
        avg_volume > 0
        and volume_val >= avg_volume * _LEFT_ENTRY_VOLUME_PANIC_MULT
        and not closed_at_low
    )
    is_volume_signature_ok = is_exhaustion_volume or is_panic_absorption

    c1_passed = (
        is_deep_deviation and is_oversold and pattern_ok and is_volume_signature_ok
    )

    reasons.append(
        f"左側條件一{'✅' if c1_passed else '❌'}：現價 ${target_spot:.2f} "
        f"{'<=' if is_deep_deviation else '>'} 乖離門檻 ${deviation_threshold:.2f} "
        f"(VWAP ${session_vwap:.2f}-{_LEFT_ENTRY_VWAP_ATR_MULT}×ATR ${atr_15m:.2f})，"
        f"RSI={rsi_val:.1f}{'≤' if is_oversold else '>'}{_LEFT_ENTRY_RSI_MAX:.0f}，"
        f"{pattern_reason}，量能 {volume_val:.0f} vs 均量 {avg_volume:.0f} "
        f"({'縮量窒息' if is_exhaustion_volume else ('恐慌吸收' if is_panic_absorption else '未達量能訊號')})"
    )
    return c1_passed, df_15m


def _confirm_left_entry_condition2_put_wall_test(
    candidate_symbol: str,
    gex_profile_data: Any,
    target_spot: float,
    reasons: list,
    atr_15m: float = 0.0,
    atr_1d: float = 0.0,
) -> bool:
    """左側條件二：做市商 Put Wall / 負 Gamma 吸附牆密著截擊。

    ⚠️ 資料缺口與代理設計：文獻規格要求「Put OI 名目價值 >= $1,000,000,000」，
    但現有 GEX 爬蟲資料完全沒有「每履約價 OI 名目金額」欄位，僅有 Net GEX
    曝險值。改用該履約價絕對 GEX 曝險量級是否超過 _LEFT_ENTRY_PUT_WALL_GEX_
    PROXY_THRESHOLD 代理門檻（比照既有 GEX_THIN_WALL_THRESHOLD 薄紙牆判定
    慣例），作為「防禦厚度」的近似代理，非真實 OI 名目金額。

    Liquidity Sweep 防護：在既有的密著帶判定之上，額外疊加一道依標的波動率
    伸縮的緩衝雙邊界檢查（room_threshold.evaluate_wall_buffer，profile="LEFT"，
    即下界 0.5×ATR₁₅ₘ、上界絕對 8%）。左側下界刻意遠低於右側的 2.5×——貼牆
    截擊本質上緩衝就極薄，若沿用右側倍率會與上方的密著帶
    [_LEFT_ENTRY_PUT_WALL_LOWER_PCT, _LEFT_ENTRY_PUT_WALL_UPPER_PCT]
    = [-1.0%, +1.5%] 互斥，導致左側六重鐵律永遠無法通過本條件。

    ATR 兩項皆不可得時 evaluate_wall_buffer 會退回固定上限判定，此時本道檢查
    對密著帶內的標的必然放行，行為與本次改版前一致。
    """
    put_wall = (
        float(gex_profile_data.get("put_wall", 0.0) or 0.0)
        if isinstance(gex_profile_data, dict)
        else 0.0
    )
    if put_wall <= 0 or target_spot <= 0:
        reasons.append("左側條件二❌：Put Wall 或現價資料缺失")
        return False

    dist_pct = (target_spot - put_wall) / target_spot
    is_densely_attached = (
        _LEFT_ENTRY_PUT_WALL_LOWER_PCT <= dist_pct <= _LEFT_ENTRY_PUT_WALL_UPPER_PCT
    )

    gex_profile = (
        gex_profile_data.get("gex_profile")
        if isinstance(gex_profile_data, dict)
        else None
    )
    wall_gex_magnitude = 0.0
    if isinstance(gex_profile, dict) and gex_profile:
        try:
            closest_key = min(
                gex_profile.keys(), key=lambda k: abs(float(k) - put_wall)
            )
            wall_gex_magnitude = abs(float(gex_profile.get(closest_key, 0.0) or 0.0))
        except (ValueError, TypeError):
            wall_gex_magnitude = 0.0

    is_thick_wall = wall_gex_magnitude >= _LEFT_ENTRY_PUT_WALL_GEX_PROXY_THRESHOLD

    buffer = evaluate_wall_buffer(
        target_spot, put_wall, atr_15m, atr_1d, profile="LEFT"
    )
    c2_passed = is_densely_attached and is_thick_wall and buffer.passed
    buffer_tag = {
        "TOO_TIGHT": "緩衝過窄，易遭 Liquidity Sweep 掃損",
        "TOO_WIDE": "緩衝過寬，停損距離超出單日波幅",
        "SWEET_SPOT": "緩衝落在甜蜜點",
    }[buffer.state]
    degrade_suffix = f"｜⚠️ {buffer.degrade_reason}" if buffer.degrade_reason else ""
    reasons.append(
        f"左側條件二{'✅' if c2_passed else '❌'}：現價 ${target_spot:.2f} 距 Put Wall "
        f"${put_wall:.2f} {dist_pct:+.2%}"
        f"（{'密著區間內' if is_densely_attached else '未密著'}），防禦厚度代理值 "
        f"${wall_gex_magnitude:,.0f} {'>=' if is_thick_wall else '<'} "
        f"${_LEFT_ENTRY_PUT_WALL_GEX_PROXY_THRESHOLD:,.0f} "
        f"(⚠️GEX曝險量級代理，非真實OI名目金額)，{buffer_tag}{degrade_suffix}"
    )
    return c2_passed


def _confirm_left_entry_condition3_no_panic_cliff(
    uoa_list: list,
    gex_profile_data: Any,
    target_spot: float,
    session_vwap: float,
    reasons: list,
    atr_15m: float = 0.0,
    atr_1d: float = 0.0,
    stop_wall: Optional[float] = None,
) -> bool:
    """左側條件三：下檔無恐慌踩踏斷崖 + 向上均值回歸空間達動態門檻。

    回歸空間門檻自固定 3.5% 升級為動態自適應波動率門檻（見
    market_analysis/room_threshold.py 公式 A）：

        Threshold = max(2.2 × Risk_actual, 1.5 × ATR₁D/Spot, 3.5%)
        Risk_actual = (Spot − (PutWall − 0.5 × ATR₁₅ₘ)) / Spot

    舊版 3.5% 附有一段校準備註坦承「宣稱 3:1 R:R 實際只在現價貼齊 Put Wall
    ±0.168% 時成立」——左側條件二允許的密著帶上界 +1.5% 處實際 R:R 僅 1.41。
    改為動態門檻後，密著帶內任一位置的盈虧比都由 2.2 × Risk_actual 直接保證，
    3.5% 降格為 max() 的絕對底線而非主要判據。

    stop_wall（選填）：由 orchestrator 經 resolve_room_threshold_inputs(target_spot=...)
    解析過**現價物理約束**的 Put Wall，僅供動態門檻的 stop_wall 使用。之所以不能
    直接用本函式讀到的 raw put_wall：快取的 put_wall 是隔夜靜態值，現價跌穿它後
    (put_wall >= spot) compute_reference_stop 會觸發拓撲逆轉 fallback，把停損改成
    spot − 2.0 × ATR₁₅ₘ——一個與真實支撐位置完全脫鉤的固定 ATR 代理。次一道真實
    支撐若遠在下方，Risk_actual 會被系統性**低估**（例：現價 100、失效底牆 102、
    真實支撐 90 → 代理值 2% vs 真實 10.5%，門檻 4.4% vs 23.1%），放行本應拒絕
    的進場。重錨不到更低支撐時傳入 0.0，門檻會走 room_threshold 的降級階梯並由
    下方 degrade_suffix 強制揭露。

    ⚠️ 上方的追空踩踏過濾（strike < put_wall）刻意**仍用 raw put_wall**——它問的
    是「原始底牆下方有無追空大單」，與停損所依託的牆體是兩個不同的問題。"""
    put_wall = (
        float(gex_profile_data.get("put_wall", 0.0) or 0.0)
        if isinstance(gex_profile_data, dict)
        else 0.0
    )

    has_chase_selloff = False
    for entry in uoa_list:
        if not isinstance(entry, dict) or is_uoa_direction_flipped(entry):
            continue
        if str(entry.get("type", "")).upper() != "PUT":
            continue
        if "BTO" not in str(entry.get("action", "")):
            continue
        ratio = float(entry.get("ratio", 0.0) or 0.0)
        notional_value = float(entry.get("notional_value", 0.0) or 0.0)
        strike = float(entry.get("strike", 0.0) or 0.0)
        if (
            ratio > _LEFT_ENTRY_UOA_CHASE_RATIO_THRESHOLD
            and notional_value >= _LEFT_ENTRY_UOA_CHASE_MIN_PREMIUM_USD
            and put_wall > 0
            and strike < put_wall
        ):
            has_chase_selloff = True
            break

    gex_profile = (
        gex_profile_data.get("gex_profile")
        if isinstance(gex_profile_data, dict)
        else None
    )
    gamma_flip = estimate_symbol_gamma_flip(
        gex_profile if isinstance(gex_profile, dict) else {}, target_spot
    )

    candidates = [v for v in (session_vwap, gamma_flip) if v and v > 0]
    if not candidates or target_spot <= 0:
        reasons.append(
            "左側條件三❌：Session VWAP 與 Gamma Flip 皆無法取得，無法計算回歸空間"
        )
        return False

    reference_level = min(candidates)
    room_pct = (reference_level - target_spot) / target_spot
    effective_stop_wall = stop_wall if stop_wall is not None else put_wall
    room = compute_dynamic_room_threshold(
        target_spot, effective_stop_wall, atr_15m, atr_1d, direction="LONG"
    )
    has_room = room_pct >= room.threshold_pct
    degrade_suffix = f"｜⚠️ {room.degrade_reason}" if room.degrade_reason else ""

    c3_passed = (not has_chase_selloff) and has_room
    if has_chase_selloff:
        reasons.append(
            f"左側條件三❌：偵測到追空踩踏 PUT BTO "
            f"(ratio>{_LEFT_ENTRY_UOA_CHASE_RATIO_THRESHOLD}x、"
            f"權利金>=${_LEFT_ENTRY_UOA_CHASE_MIN_PREMIUM_USD:,.0f}、strike<Put Wall)"
        )
    elif not has_room:
        reasons.append(
            f"左側條件三❌：回歸空間 {room_pct:+.2%} 不足動態門檻 "
            f"{room.threshold_pct:.2%}"
            f"（參考 min(VWAP,GammaFlip)=${reference_level:.2f}）{degrade_suffix}"
        )
    else:
        reasons.append(
            f"左側條件三✅：無追空踩踏，回歸空間 {room_pct:+.2%} "
            f"(動態門檻 {room.threshold_pct:.2%})"
            f"（參考 min(VWAP,GammaFlip)=${reference_level:.2f}）{degrade_suffix}"
        )
    return c3_passed


def _confirm_left_entry_condition4_smart_money_absorption(
    uoa_list: list, target_spot: float, reasons: list
) -> bool:
    """左側條件四：主力大額 PUT STO 接刀或長天期跨期 CALL BTO 佈局。

    ⚠️ 規格中的「須在過去 4 小時內偵測到」時間窗**刻意未實作**，且在現有資料源
    上無法實作：UOA 清單來自 `uoa_detector.py` 對選擇權鏈的**當日累計快照**
    (`volume` 是該履約價的當日累計成交量、`oi` 是前一交易日收盤未平倉量)，
    並非逐筆 time-and-sales tape，因此每一列都不帶、也無從帶有成交時間戳。
    同模組的 `paced_ratio` (依交易時段進度正規化) 之所以存在，正是為了補償這個
    資料模型的先天限制。若日後接上真實的選擇權逐筆成交資料源，此處才有條件
    加上時間窗過濾。
    """
    for entry in uoa_list:
        if not isinstance(entry, dict) or is_uoa_direction_flipped(entry):
            continue
        opt_type = str(entry.get("type", "")).upper()
        action = str(entry.get("action", ""))
        ratio = float(entry.get("ratio", 0.0) or 0.0)
        notional_value = float(entry.get("notional_value", 0.0) or 0.0)
        strike = float(entry.get("strike", 0.0) or 0.0)
        try:
            expiry_str = str(entry.get("expiry", ""))
            exp_dt = datetime.strptime(expiry_str, "%Y-%m-%d").date()
            dte = market_time.days_to_expiry_et(exp_dt)
        except (ValueError, TypeError):
            continue

        if (
            opt_type == "PUT"
            and "STO" in action
            and dte >= _LEFT_ENTRY_PUT_STO_MIN_DTE
            and ratio >= _LEFT_ENTRY_PUT_STO_MIN_RATIO
            and notional_value >= _LEFT_ENTRY_PUT_STO_MIN_NOTIONAL_USD
            and strike <= target_spot
        ):
            reasons.append(
                f"左側條件四✅：主力 PUT STO 護盤 DTE={dte}、ratio={ratio:.2f}x、"
                f"權利金 ${notional_value:,.0f}"
            )
            return True
        if (
            opt_type == "CALL"
            and "BTO" in action
            and dte >= _LEFT_ENTRY_CALL_BTO_MIN_DTE
            and ratio >= _LEFT_ENTRY_CALL_BTO_MIN_RATIO
            and notional_value >= _LEFT_ENTRY_CALL_BTO_MIN_NOTIONAL_USD
        ):
            reasons.append(
                f"左側條件四✅：機構長天期 CALL BTO 底層潛伏 DTE={dte}、ratio={ratio:.2f}x、"
                f"權利金 ${notional_value:,.0f}"
            )
            return True

    reasons.append(
        f"左側條件四❌：未偵測到符合門檻的主力 PUT STO 護盤 "
        f"(DTE>={_LEFT_ENTRY_PUT_STO_MIN_DTE}、ratio>={_LEFT_ENTRY_PUT_STO_MIN_RATIO}、"
        f"Premium>=${_LEFT_ENTRY_PUT_STO_MIN_NOTIONAL_USD:,.0f}) 或 CALL BTO 底層潛伏 "
        f"(DTE>={_LEFT_ENTRY_CALL_BTO_MIN_DTE}、ratio>={_LEFT_ENTRY_CALL_BTO_MIN_RATIO}、"
        f"Premium>=${_LEFT_ENTRY_CALL_BTO_MIN_NOTIONAL_USD:,.0f})"
    )
    return False


async def _confirm_left_entry_condition5_macro_earnings_vts_gate(
    candidate_symbol: str,
    prior_conditions_passed: bool,
    reasons: list,
) -> bool:
    """左側條件五：總經流動性危機與財報黑天鵝安全閥。重用
    opportunity_cost.py 既有的 _confirm_entry_condition5_macro_earnings_gate
    做共用的財報緩衝期 + 大盤 Regime 子檢查 (避免重複邏輯，維持門檻校準單一
    來源)，額外疊加 VIX 期限結構倒掛防禦。前四項未全數通過時短路略過，比照
    條件五同樣的短路優化理由，避免對已確定失敗的整體結果仍發動真實 I/O。
    """
    if not prior_conditions_passed:
        reasons.append("左側條件五⏭️：前四項未全數通過，略過總經/財報/VTS 安全閥檢查")
        return True

    from .opportunity_cost import _confirm_entry_condition5_macro_earnings_gate

    shared_reasons: list = []
    # 條件五現已一併回傳距財報天數 (原供右側條件六收斂 DTE band)；左側條件六
    # 的 DTE 門檻是固定的 _LEFT_ENTRY_CANDIDATE_MIN_DTE (磨底需求)，不做財報收斂，
    # 故此處僅取用通過與否。
    (
        c5_base_passed,
        _days_to_earnings,
    ) = await _confirm_entry_condition5_macro_earnings_gate(
        candidate_symbol, True, shared_reasons
    )
    for r in shared_reasons:
        reasons.append(r.replace("條件五", "左側條件五", 1))

    if not c5_base_passed:
        return False

    try:
        from services.market_data_service import get_vix_term_structure

        vts = await get_vix_term_structure()
        vts_ratio = float(vts.get("vts_ratio", 0.0) or 0.0)
    except Exception as e:
        reasons.append(f"左側條件五❌：VIX 期限結構抓取失敗，安全起見判定未通過: {e}")
        return False

    is_backwardation = vts_ratio >= _LEFT_ENTRY_VTS_BACKWARDATION_RATIO
    if is_backwardation:
        reasons.append(
            f"左側條件五❌：VIX 期限結構倒掛 (vts_ratio={vts_ratio:.2f} >= "
            f"{_LEFT_ENTRY_VTS_BACKWARDATION_RATIO:.2f})，流動性凍結風險"
        )
        return False

    reasons.append(f"左側條件五✅：VIX 期限結構正常 (vts_ratio={vts_ratio:.2f})")
    return True


async def _confirm_left_entry_condition6_candidate_dte_ivr(
    candidate_symbol: str,
    prior_conditions_passed: bool,
    target_ivr: Optional[float],
    reasons: list,
) -> Tuple[bool, Optional[str]]:
    """左側條件六：Candidate 自身 Theta 磨底防禦。回傳
    (是否通過, structure_directive)。structure_directive 為依 IVR 分流的建議
    策略字串——這是本函式與已退役的原右側條件六（僅回傳布林值）唯一的簽章差異。target_ivr 由呼叫端從 candidate_radar
    的 iv_metrics 萃取傳入 (與 evaluate_opportunity_cost_for_satellites 既有
    target_ivr 同一來源)，避免另外發動一次 IV 抓取。"""
    if not prior_conditions_passed:
        reasons.append(
            "左側條件六⏭️：前五項未全數通過，略過 candidate 自身 Theta 磨底防禦"
        )
        return True, None

    try:
        from services import market_data_service

        expiries = await market_data_service.get_all_option_expiries(candidate_symbol)
    except Exception as e:
        expiries = []
        logger.warning(f"[{candidate_symbol}] 左側條件六選擇權到期日清單抓取失敗: {e}")

    if not expiries:
        reasons.append("左側條件六❌：無法取得標的最近效期選擇權到期日清單")
        return False, None

    try:
        nearest_expiry_dt = datetime.strptime(expiries[0], "%Y-%m-%d").date()
        dte_nearest = market_time.days_to_expiry_et(nearest_expiry_dt)
    except (ValueError, TypeError) as e:
        reasons.append(f"左側條件六❌：標的最近效期到期日解析失敗: {e}")
        return False, None

    dte_ok = dte_nearest >= _LEFT_ENTRY_CANDIDATE_MIN_DTE
    if not dte_ok:
        reasons.append(
            f"左側條件六❌：標的最近效期 {expiries[0]} DTE={dte_nearest} "
            f"低於門檻 >={_LEFT_ENTRY_CANDIDATE_MIN_DTE}"
        )
        return False, None

    if target_ivr is None:
        # IVR 未知：不宣稱低 IV 而建議單腳買方，改建議有限風險價差。
        structure_directive = "Bull Call Spread (IVR 資料不足，以價差控制 Vega 風險)"
    elif target_ivr <= _LEFT_ENTRY_IVR_SPREAD_THRESHOLD:
        structure_directive = "輕度 ITM/ATM Call 買進"
    else:
        structure_directive = "Bull Call Spread 或 Short Put (IVR 過高，避免單腳買方)"

    reasons.append(
        f"左側條件六✅：標的最近效期 {expiries[0]} DTE={dte_nearest}，"
        f"IVR={f'{target_ivr:.1f}%' if target_ivr is not None else '--'} -> {structure_directive}"
    )
    return True, structure_directive


async def _confirm_left_entry_signal(
    candidate_symbol: str,
    candidate_radar: Dict[str, Any],
    target_spot: float,
    df_15m: Optional[Any] = None,
    session_vwap: Optional[float] = None,
    atr_15m: Optional[float] = None,
) -> Tuple[bool, str, Optional[str]]:
    """左側交易進場訊號六重嚴格過濾鐵律 orchestrator。結構曾比照已退役的原右側六重鐵律 (opportunity_cost.py，2026-10 刪除) 的組裝方式 (共用衍生
    資料、reasons 列表、條件五/六短路略過)。回傳 (六項條件是否全數通過,
    逐項原因說明字串, structure_directive)。

    df_15m / session_vwap / atr_15m 可選：regime_classifier.py 路由至 Regime I
    時會原樣傳入分類判定階段已抓取的同一份資料 (見 RegimeMarketData)，除了避免
    對同一標的重複抓取，更確保「盤勢分類」與「進場確認」建立在同一份快照上。
    """
    reasons: list[str] = []

    gex_profile_data = candidate_radar.get("gex_profile_data") or {}
    uoa_list = candidate_radar.get("uoa") or []
    # IVR 未知時為 None (radar slow/fast path 不再以 0.0/50.0 冒充)。
    _ivr_raw = (candidate_radar.get("iv_metrics") or {}).get("iv_rank")
    target_ivr: Optional[float] = float(_ivr_raw) if _ivr_raw is not None else None

    if session_vwap is None:
        try:
            from market_analysis.vwap_utils import fetch_session_vwap

            session_vwap = await fetch_session_vwap(candidate_symbol)
        except Exception as e:
            session_vwap = 0.0
            logger.warning(
                f"[{candidate_symbol}] 左側訊號 Session VWAP 共用抓取失敗: {e}"
            )

    c1_passed, _df_15m_used = await _confirm_left_entry_condition1_exhaustion_reversal(
        candidate_symbol,
        target_spot,
        session_vwap,
        reasons,
        df_15m=df_15m,
        atr_15m=atr_15m,
    )
    # 動態空間門檻 (room_threshold.py 公式 A/B) 所需輸入在此一次解析，同時餵給
    # 條件二與條件三，避免兩者各自抓取而取到不同快照。條件一已把實際用到的
    # 15m frame 回傳為 _df_15m_used，優先沿用它（與呼叫端傳入的 df_15m 可能不同
    # ——條件一在 df_15m 為 None 時會自行抓取）。
    # target_spot 一併傳入以啟動 PutWall 的現價物理約束校驗：現價跌穿底牆時
    # 向下重錨至次一道正 GEX 支撐，重錨不到則歸 0.0 走降級揭露。缺了它，條件三的
    # Risk_actual 會退化成 compute_reference_stop 的 2.0×ATR₁₅ₘ 拓撲逆轉代理而
    # 系統性低估真實下行風險（見該函式 docstring）。
    _put_wall, _atr15, _atr1d = await resolve_room_threshold_inputs(
        candidate_symbol,
        candidate_radar,
        gex_profile_data,
        _df_15m_used if _df_15m_used is not None else df_15m,
        target_spot=target_spot,
    )
    if atr_15m is not None and atr_15m > 0:
        # 呼叫端 (Regime 分類器) 已就地算好同一份 frame 的 ATR₁₅ₘ，原樣沿用以
        # 確保「盤勢分類」與「進場確認」建立在同一份資料快照上。
        _atr15 = atr_15m
    c2_passed = _confirm_left_entry_condition2_put_wall_test(
        candidate_symbol,
        gex_profile_data,
        target_spot,
        reasons,
        atr_15m=_atr15,
        atr_1d=_atr1d,
    )
    c3_passed = _confirm_left_entry_condition3_no_panic_cliff(
        uoa_list,
        gex_profile_data,
        target_spot,
        session_vwap,
        reasons,
        atr_15m=_atr15,
        atr_1d=_atr1d,
        stop_wall=_put_wall,
    )
    c4_passed = _confirm_left_entry_condition4_smart_money_absorption(
        uoa_list, target_spot, reasons
    )
    c5_passed = await _confirm_left_entry_condition5_macro_earnings_vts_gate(
        candidate_symbol,
        c1_passed and c2_passed and c3_passed and c4_passed,
        reasons,
    )
    (
        c6_passed,
        structure_directive,
    ) = await _confirm_left_entry_condition6_candidate_dte_ivr(
        candidate_symbol,
        c1_passed and c2_passed and c3_passed and c4_passed and c5_passed,
        target_ivr,
        reasons,
    )

    all_passed = (
        c1_passed and c2_passed and c3_passed and c4_passed and c5_passed and c6_passed
    )
    reason_text = " | ".join(reasons)
    from market_analysis.evaluation_recorder import record_gate_reason

    record_gate_reason(
        "ENTRY_LEFT",
        candidate_symbol,
        target_spot,
        bool(all_passed),
        reason_text,
        candidate_radar=candidate_radar,
    )
    return all_passed, reason_text, structure_directive
