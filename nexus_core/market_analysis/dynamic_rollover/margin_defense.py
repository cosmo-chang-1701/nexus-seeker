import math
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional, Tuple

from market_analysis.hy_oas_throttle import (
    INITIAL_HY_OAS_STATE,
    HyOasState,
    format_hy_oas_action_flags,
    format_hy_oas_status_line,
    resolve_throttle_caps,
)
from services.hy_oas_service import get_hy_oas_state

from . import logger
from ._shared import (
    format_cash_impact,
    format_illiquidity_warning,
    resolve_current_value,
    sum_gtc_buy_commitment,
)
from .constants import CORE_DEFENSE_ETF_SYMBOLS
from .models import RolloverInstruction, RolloverScenario
from .regime_hedge_sizing import (
    CASH_EQUIVALENT_SYMBOLS,
    CORE_HEDGE_MIN_SHARES,
    MINUS3X_ETF_SYMBOLS,
    PLUS2X_ETF_SYMBOLS,
)

# 與 hy_oas_throttle 的 SYSTEMIC 動作旗標同文案，避免重複輸出
_BLOCK_NEW_LONGS_TEXT = "禁止任何多頭加碼與新倉（高度疑似體制 C 風險）"


def is_core_defense_protected_symbol(symbol: str) -> bool:
    """SPY／QQQ 等核心防禦 ETF 受免除保護；QLD／SSO（+2x）屬衛星槓桿標的，不列入豁免。"""
    sym = symbol.upper()
    return sym in CORE_DEFENSE_ETF_SYMBOLS and sym not in PLUS2X_ETF_SYMBOLS


def is_inverse_3x_hedge_allowed_for_asset(asset: Mapping[str, Any]) -> bool:
    """判斷單一持倉是否允許開啟 −3x 反向 ETF 對沖。

    通道 4（CH4）、明確設定 `allow_inverse_3x=False`，或股數未滿 100 股之零股一律嚴禁。
    """
    channel = str(asset.get("channel") or "").strip().upper()
    if channel == "CH4":
        return False
    if asset.get("allow_inverse_3x") is False:
        return False
    raw_qty = asset.get("quantity", 0.0)
    if raw_qty is None or isinstance(raw_qty, bool):
        return False
    try:
        qty = float(raw_qty)
    except (TypeError, ValueError):
        return False
    if not math.isfinite(qty) or abs(qty) < CORE_HEDGE_MIN_SHARES:
        return False
    return True


def _is_option_asset(asset: Dict[str, Any]) -> bool:
    """選擇權部位（instrument_type／asset_type 含 OPT 或 CONTRACT）。"""
    instrument_type = str(
        asset.get("instrument_type", asset.get("asset_type", "SPOT"))
    ).upper()
    return "OPT" in instrument_type or "CONTRACT" in instrument_type


class _MarginDefenseMixin:
    """邏輯 (4)：槓桿與保證金防禦 (Leverage & Margin Defense) 輔助方法。"""

    if TYPE_CHECKING:
        # 由 DynamicRolloverEngine（__init__.py）實際提供，此處僅供 mypy 解析
        # mixin 之間互相依賴的方法簽名，執行期不會用到這個宣告。
        async def _compute_structural_breakdown_signals(
            self,
            symbol: str,
            spot: float,
            put_wall: float,
            gamma_flip: float,
            atr_14: float,
            sqz_mom: float,
            skew: float,
            price_15m_close: float,
            gex_profile_data: Optional[Dict[str, Any]],
            asset_class: str,
            call_wall: float = 0.0,
            hvn: float = 0.0,
            uoa_list: Optional[list] = None,
        ) -> Tuple[bool, bool, float, float, float, float]: ...

    async def _evaluate_structural_no_edge(
        self,
        symbol: str,
        spot: float,
        put_wall: float,
        gamma_flip: float,
        atr_14: float,
        sqz_mom: float,
        skew: float,
        price_15m_close: float,
        gex_profile_data: Optional[Dict[str, Any]],
        asset_class: str,
        call_wall: float = 0.0,
        hvn: float = 0.0,
        uoa_list: Optional[list] = None,
    ) -> Tuple[bool, bool, bool]:
        """
        判定該持倉是否已「結構性無勝率」(結構性破位 或 主力空頭封殺)。
        重用與 check_satellite_rebalancing 共用的 _compute_structural_breakdown_signals，
        不發明新的量化門檻，供 evaluate_margin_defense 在宏觀紅線觸發時逐一檢查每檔
        SATELLITE 持倉。uoa_list 轉發給該共用函式供其「主力空頭封殺」(SL-主力對沖，
        真實 UOA PUT BTO 名目金額/比率判定) 使用，確保 Scenario 3/4 對同一威脅永遠
        給出一致判定。

        回傳 (is_no_edge, is_structural_breakdown, is_whale_sto_block)：後兩者額外
        暴露給呼叫端，供判斷此次是單一條件觸發還是「雙重確認」的高信心度空頭情境。
        """
        (
            is_structural_breakdown,
            is_whale_sto_block,
            _support_wall,
            _resistance_wall,
            _support_gex,
            _resistance_gex,
        ) = await self._compute_structural_breakdown_signals(
            symbol=symbol,
            spot=spot,
            put_wall=put_wall,
            gamma_flip=gamma_flip,
            atr_14=atr_14,
            sqz_mom=sqz_mom,
            skew=skew,
            price_15m_close=price_15m_close,
            gex_profile_data=gex_profile_data,
            asset_class=asset_class,
            call_wall=call_wall,
            hvn=hvn,
            uoa_list=uoa_list,
        )
        is_no_edge = is_structural_breakdown or is_whale_sto_block
        return is_no_edge, is_structural_breakdown, is_whale_sto_block


async def _resolve_hy_oas_state(hy_oas_state: Optional[HyOasState]) -> HyOasState:
    """解析 HY OAS 節流閥狀態；未傳入時經服務層非同步讀取並 fail-safe 退回常態。"""
    if hy_oas_state is not None:
        return hy_oas_state
    try:
        return await get_hy_oas_state()
    except Exception as exc:
        logger.warning(f"[MARGIN_DEFENSE] 讀取 HY OAS 狀態失敗，退回常態: {exc}")
        return INITIAL_HY_OAS_STATE


def _parse_asset_quantity(asset: Mapping[str, Any]) -> float:
    raw_qty = asset.get("quantity", 0.0)
    if raw_qty is None or isinstance(raw_qty, bool):
        return 0.0
    try:
        qty = float(raw_qty)
    except (TypeError, ValueError):
        return 0.0
    return qty if math.isfinite(qty) else 0.0


def _resolve_asset_class_and_type(asset: Mapping[str, Any]) -> Tuple[str, str]:
    instrument_type = str(
        asset.get("instrument_type", asset.get("asset_type", "SPOT"))
    ).upper()
    asset_class = (
        "OPTIONS"
        if ("OPT" in instrument_type or "CONTRACT" in instrument_type)
        else "SPOT"
    )
    return instrument_type, asset_class


def _build_plus2x_exit_instruction(
    asset: Mapping[str, Any],
    symbol: str,
    quantity: float,
    instrument_type: str,
    asset_class: str,
    status_line: str,
    action_flags: tuple[str, ...],
    suspected_regime_c: bool,
) -> RolloverInstruction:
    """建構 HY OAS CAUTION+ 觸發的 +2x ETF 強制退出並鎖定純 1.0x Beta 指令。"""
    is_short_option = (
        "OPT" in instrument_type or "CONTRACT" in instrument_type
    ) and quantity < 0
    sell_action = "BTC" if is_short_option else "STC"

    current_value = resolve_current_value(
        float(asset.get("current_value", 0.0) or 0.0),
        abs(quantity),
        float(asset.get("spot_price", 0.0) or 0.0),
    )
    cash_impact = format_cash_impact(current_value)

    reason_lines = [
        "🚨 **HY OAS 節流閥強制退出 +2x 槓桿 ETF**",
        f"HY OAS 狀態：{status_line}",
    ]
    if action_flags:
        reason_lines.append(f"動作旗標：{'／'.join(action_flags)}")
    reason_lines.append(
        f"觸發退出 +2x ETF（QLD／SSO）並鎖定純 1.0x Beta，請全數清倉 {symbol} 轉入 BOXX。"
    )
    if suspected_regime_c and _BLOCK_NEW_LONGS_TEXT not in action_flags:
        reason_lines.append(_BLOCK_NEW_LONGS_TEXT)

    return {
        "symbol": symbol,
        "action": "LIQUIDATE",
        "sell_ratio": 1.0,
        "target_core": "BOXX",
        "reason": "\n".join(reason_lines),
        "suggested_strategy": (
            f"{sell_action} 100% {symbol} 退出 +2x ETF → 轉入 BOXX（鎖定純 1.0x Beta）"
        ),
        "sell_action": sell_action,
        "buy_action_label": "轉入 BOXX（鎖定純 1.0x Beta）",
        "is_manual_override_required": True,
        "scenario": RolloverScenario.MARGIN_DEFENSE.value,
        "cash_impact": cash_impact,
        "limit_price": None,
        "instrument_type": asset_class,
    }


async def evaluate_margin_defense_impl(
    engine: Any,
    get_full_user_context: Any,
    user_id: int,
    portfolio_assets: List[Dict[str, Any]],
    already_flagged_symbols: Optional[set] = None,
    hy_oas_state: Optional[HyOasState] = None,
) -> List[RolloverInstruction]:
    """
    邏輯 (4): 槓桿與保證金防禦 (Leverage & Margin Defense)
    觸發條件: 大盤 Regime 進入 SHORT_GAMMA_CRITICAL / SYSTEMIC_LIQUIDITY_CRISIS
    （或 HY OAS 節流閥進入 SYSTEMIC，視為高度疑似體制 C 風險），
    且「GTC 買單現金赤字 > 現金儲備＋現金等價物」(重用 /stress_test 的 GTC 現金赤字
    算法；現金等價物＝BOXX/BIL/SHV/SGOV 等 0 Delta 標的，隨時可賣出補足買單資金)。

    另於 HY OAS 進入 CAUTION／REDUCE／SYSTEMIC 時，對持有之 +2x ETF（QLD／SSO）
    強制發出退出指令轉入 BOXX 並鎖定純 1.0x Beta，不以 GTC 現金赤字為前提。

    此系統為現貨/純現金帳戶模型，沒有券商槓桿或維持保證金，低現金是 100% 持股的
    常態而非壓力訊號；無 GTC 現金赤字時不觸發非 +2x 衛星強制清倉（不再以
    「SATELLITE 總市值 > 現金儲備」代理誤報），無赤字下的大盤風險由兩級體制避險處理。

    動作: 有真實赤字時，逐一檢查每檔 SATELLITE 持倉是否「結構性無勝率」(結構性破位
    或主力空頭封殺)，無勝率者強制 100% 清倉轉 CASH 補足現金缺口；現金等價物本身
    不參與評估、不會出現在指令中；仍有勝率的持倉維持不動，不強制減倉。

    already_flagged_symbols: 已被 Scenario 3 (核心衛星再平衡) 以實際減碼/
    清倉指令標記過的標的集合 (HOLD 與位階告知卡不計入)，會被跳過以避免
    同一標的同一輪次收到互相矛盾的清倉指令。
    """
    from market_analysis.index_microstructure import get_market_regime

    resolved_hy_oas = await _resolve_hy_oas_state(hy_oas_state)
    caps = resolve_throttle_caps(resolved_hy_oas)
    hy_oas_throttled = caps.effective_tier != "NORMAL" or caps.hysteresis_locked
    status_line = format_hy_oas_status_line(resolved_hy_oas)
    action_flags = format_hy_oas_action_flags(resolved_hy_oas)

    regime = "UNKNOWN"
    try:
        regime = await get_market_regime()
    except Exception as e:
        logger.error(f"取得市場 Regime 失敗: {e}")
        if not caps.flag_exit_plus2x and not caps.suspected_regime_c:
            return []

    instructions: List[RolloverInstruction] = []
    flagged = set(already_flagged_symbols or ())

    # HY OAS CAUTION／REDUCE／SYSTEMIC：無論是否存在 GTC 現金赤字，強制退出 +2x ETF
    if caps.flag_exit_plus2x:
        for asset in portfolio_assets:
            symbol = str(asset.get("symbol", "")).upper()
            if symbol not in PLUS2X_ETF_SYMBOLS:
                continue
            quantity = _parse_asset_quantity(asset)
            if quantity == 0:
                continue
            instrument_type, asset_class = _resolve_asset_class_and_type(asset)
            if (symbol, asset_class) in flagged:
                continue
            instructions.append(
                _build_plus2x_exit_instruction(
                    asset=asset,
                    symbol=symbol,
                    quantity=quantity,
                    instrument_type=instrument_type,
                    asset_class=asset_class,
                    status_line=status_line,
                    action_flags=action_flags,
                    suspected_regime_c=caps.suspected_regime_c,
                )
            )
            flagged.add((symbol, asset_class))

    regime_triggered = (
        regime in ("SHORT_GAMMA_CRITICAL", "SYSTEMIC_LIQUIDITY_CRISIS")
        or caps.suspected_regime_c
    )
    if not regime_triggered:
        return instructions

    # --- 保證金壓力判定 (重用 /stress_test 邏輯) ---
    from database.orders import get_user_active_orders

    try:
        orders = get_user_active_orders(user_id)
    except Exception:
        orders = []
    total_deficit = sum_gtc_buy_commitment(orders)

    user_ctx = get_full_user_context(user_id)
    if getattr(user_ctx, "load_failed", False) is True:
        # 帳戶資料讀取失敗：cash_reserve 為佔位 0，會造成假的保證金警報。
        logger.warning(
            f"[MARGIN_DEFENSE] 使用者 {user_id} 帳戶資料讀取失敗，略過保證金防禦"
        )
        return instructions
    # 現金帳戶沒有保證金：無 GTC 買單現金赤字 -> 無保證金壓力。
    if total_deficit <= 0.0:
        return instructions

    # 緩衝＝手填現金儲備＋現金等價物（BOXX 等 0 Delta，可隨時賣出）市值。
    cash_reserve = float(user_ctx.cash_reserve) if user_ctx else 0.0
    cash_equiv_value = sum(
        abs(float(a.get("current_value", 0.0)))
        for a in portfolio_assets
        if str(a.get("symbol", "")).upper() in CASH_EQUIVALENT_SYMBOLS
        and not _is_option_asset(a)
    )
    buffer = cash_reserve + cash_equiv_value
    if total_deficit <= buffer:
        return instructions
    deficit_desc = (
        f"GTC 買單現金赤字 ${total_deficit:,.0f} vs 現金儲備＋現金等價物 "
        f"${buffer:,.0f}（現金 ${cash_reserve:,.0f}＋BOXX 等 ${cash_equiv_value:,.0f}）"
    )

    # --- 逐一檢查所有 SATELLITE 持倉是否結構性無勝率 ---
    for asset in portfolio_assets:
        symbol = str(asset.get("symbol", "")).upper()
        quantity = _parse_asset_quantity(asset)

        instrument_type, asset_class = _resolve_asset_class_and_type(asset)

        effective_asset_class = (
            "SATELLITE" if symbol in PLUS2X_ETF_SYMBOLS else asset.get("asset_class")
        )
        if (
            effective_asset_class != "SATELLITE"
            or symbol in CASH_EQUIVALENT_SYMBOLS
            or is_core_defense_protected_symbol(symbol)
            or (symbol, asset_class) in flagged
            or quantity == 0
        ):
            continue

        (
            is_no_edge,
            _is_structural_breakdown,
            _is_whale_sto_block,
        ) = await engine._evaluate_structural_no_edge(
            symbol=symbol,
            spot=float(asset.get("spot_price", 0.0)),
            put_wall=float(asset.get("put_wall", 0.0)),
            gamma_flip=float(asset.get("gamma_flip", 0.0)),
            atr_14=float(asset.get("atr_14", 0.0)),
            sqz_mom=float(asset.get("sqz_mom", 0.0)),
            skew=float(asset.get("skew", 0.0)),
            price_15m_close=float(
                asset.get("price_15m_close", asset.get("spot_price", 0.0))
            ),
            gex_profile_data=asset.get("gex_profile_data"),
            asset_class=asset_class,
            call_wall=float(asset.get("call_wall", 0.0)),
            hvn=float(asset.get("hvn", 0.0)),
            uoa_list=asset.get("uoa", []),
        )
        if not is_no_edge:
            continue

        is_short_option = (
            "OPT" in instrument_type or "CONTRACT" in instrument_type
        ) and quantity < 0
        sell_action = "BTC" if is_short_option else "STC"

        target_asset = "CASH"
        is_ch4_or_banned = (
            str(asset.get("channel") or "").strip().upper() == "CH4"
            or asset.get("allow_inverse_3x") is False
        )
        if (
            is_ch4_or_banned
            or not is_inverse_3x_hedge_allowed_for_asset(asset)
            or target_asset in MINUS3X_ETF_SYMBOLS
        ):
            # 規格 §二.2.4：通道 4／零股嚴禁開啟 −3x 反向 ETF 對沖，強制僅保留現金
            target_asset = "CASH"
        buy_label = "保留現金（補足現金儲備，消除追繳風險）"
        strategy_desc = f"{sell_action} 100% 部位以保留現金 (消除保證金追繳風險)"
        # 用詞刻意採強制語氣（平倉/釋放/補足），與本情境 🚨 強制平倉的標題
        # 危急等級一致，避免與 Scenario 2/3 建議性質的措辭混淆。
        dest_reason = (
            "強制平倉釋放資金保留為現金儲備，立即補足保證金缺口以消除追繳風險。"
        )

        regime_display = (
            f"{regime}（HY OAS 高度疑似體制 C 風險）"
            if caps.suspected_regime_c
            and regime not in ("SHORT_GAMMA_CRITICAL", "SYSTEMIC_LIQUIDITY_CRISIS")
            else regime
        )
        reason_text = (
            f"🚨 **槓桿與保證金防禦 (Leverage & Margin Defense)**\n"
            f"大盤 Regime: `{regime_display}`\n"
            f"保證金壓力判定: {deficit_desc}\n"
            f"{symbol} 個股結構無勝率 (結構性破位 或 主力空頭封殺)。\n"
            f"{dest_reason}"
        )
        if is_ch4_or_banned:
            reason_text += (
                "\n通道 4 零股嚴禁開啟 −3x 反向 ETF 對沖，僅保留現金／轉泊 BOXX"
            )
        if hy_oas_throttled:
            reason_text += f"\nHY OAS 狀態：{status_line}"
            if action_flags:
                reason_text += f"\n動作旗標：{'／'.join(action_flags)}"
            if caps.suspected_regime_c and _BLOCK_NEW_LONGS_TEXT not in action_flags:
                reason_text += f"\n{_BLOCK_NEW_LONGS_TEXT}"

        # --- 強制清倉前檢查既有委託單，避免矛盾指令或重複疊加下單 ---
        has_gtc_buy_conflict = any(
            str(o.get("symbol", "")).upper() == symbol
            and "GTC" in str(o.get("validity", "")).upper()
            and str(o.get("side", "")).upper() == "BUY"
            for o in orders
        )
        if has_gtc_buy_conflict:
            reason_text += (
                "\n⚠️ **委託單矛盾警示**：偵測到現有 GTC 買入網格委託單，"
                "與本次強制平倉建議矛盾，請先手動取消買入網格委託單。"
            )

        # --- 流動性閘門 (#7)：期權部位若帶有 bid/ask，點差過寬時附加警示 ---
        bid = float(asset.get("bid", 0.0))
        ask = float(asset.get("ask", 0.0))
        if asset_class == "OPTIONS":
            illiquidity_warning = format_illiquidity_warning(bid, ask)
            if illiquidity_warning:
                reason_text += illiquidity_warning

        _, matching_sell_order = engine._resolve_active_order_defense(
            symbol, orders, 0.0, 0.0
        )
        action = "LIQUIDATE"
        sell_ratio, net_note = engine._net_against_existing_order(
            1.0, abs(quantity), matching_sell_order
        )
        if net_note:
            reason_text += net_note
        if sell_ratio <= 0.0:
            action = "HOLD"

        # 預估資金影響：優先採用持倉市值，缺失時退回股數*現價估算。
        current_value = resolve_current_value(
            float(asset.get("current_value", 0.0)),
            abs(quantity),
            float(asset.get("spot_price", 0.0)),
        )
        recovered_cash = current_value * sell_ratio
        cash_impact = format_cash_impact(recovered_cash)

        # 目標恆為 CASH（單純平倉保留現金，無買入委託）：不提供建議限價，
        # 讓呼叫端退回 "Market" 泛用字串。
        limit_price = None

        instructions.append(
            {
                "symbol": symbol,
                "action": action,
                "sell_ratio": sell_ratio,
                "target_core": target_asset,
                "reason": reason_text,
                "suggested_strategy": strategy_desc,
                "sell_action": sell_action,
                "buy_action_label": buy_label,
                "is_manual_override_required": True,
                "scenario": RolloverScenario.MARGIN_DEFENSE.value,
                "cash_impact": cash_impact,
                "limit_price": limit_price,
                "instrument_type": asset_class,
            }
        )

    return instructions
