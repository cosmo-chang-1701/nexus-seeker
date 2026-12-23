"""動態調整狀態切換引擎 (Transition Engine)。

**職責邊界**：Regime 只負責「環境識別與進場權限許可」(Gatekeeper)，部位的
生死存亡一律回歸獨立的風控階梯 (anti_washout.py 的微觀結構出場決策矩陣)。

因此本模組只保留唯一一條真正屬於「狀態轉換」的路徑：

- 路徑 1：左側部位站回 Session VWAP 與 Gamma Flip 且帶量——僅建議停損上移至
  保本點 (ratchet)。不再授權任何新開倉：加碼一律走 `pyramid_add.py` 的
  PYRAMID_ADD (擠壓規則，docs/strategies/10 §2.6)。

曾經存在的路徑 2 (破 Put Wall 硬停損)、路徑 3 (右側假突破平倉)、路徑 4
(推進至 Call Wall 獲利了結) 已全部移除，因為它們是出場決策矩陣既有分層的
重複實作，而且更糟的是：它們把「部位能否活下去」綁在**進場當下貼上的
entry_regime 標籤**上。實務後果是 entry_regime 從不更新，路徑 1 觸發後部位
仍掛著 REGIME_I 標籤，導致只服務 REGIME_III 的路徑 3 永遠不會套用到它，而
路徑 2 又因為部位剛站上 VWAP 而不可達——等於演化後的部位失去所有例行停損。

既有階梯本就更嚴格且不看標籤：
  - SL-結構失效在 anchor_base − 0.5×ATR₁₅ₘ 觸發，而 anchor_base 的優先序
    本就包含 put_wall，對貼著底牆的部位比舊路徑 2 的 put_wall×0.985 更早。
  - TP1/TP2/TP3 依實際價格與 Call Wall 距離分層減碼，取代舊路徑 4 的一次性
    100% 平倉；TP3 的 VWAP 帶量失守判定則涵蓋舊路徑 3。

移除後，anti_washout.py 掛載點不再需要為已標記部位開「軌道二極端瞬時停損」
與「OPTIONS IV 崩塌快速通道」兩個例外孔——階梯對所有部位一律照跑。
"""

import math
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Mapping, Optional

from market_analysis.breakeven_gate import BreakevenGate, can_move_breakeven_stop

from . import logger
from .constants import _TRANSITION_PATH1_VWAP_VOLUME_MULT
from .models import RolloverInstruction, RolloverScenario


# EnhancedWatchlistMetrics 取不到日線 ATR 時寫入的佔位值，視為缺值
_ATR_1D_PLACEHOLDER = 0.01


def usable_atr_1d(value: Any) -> Optional[float]:
    """可用於保本閘門的日線 ATR；缺值、非有限值、布林、佔位值一律回傳 None。"""
    if value is None or isinstance(value, bool):
        return None
    atr = float(value)
    return atr if math.isfinite(atr) and atr > _ATR_1D_PLACEHOLDER else None


def spot_breakeven_gate(
    metrics: Mapping[str, Any], *, avg_cost: float, side: Literal["LONG", "SHORT"]
) -> BreakevenGate:
    """現貨部位的保本閘門（+1R／1.0×ATR(1D)），三條停損上移路徑共用。

    持倉沒有可靠的初始停損，1R 項恆傳 None，由 ATR 項決定。
    `breakeven_atr_1d` 為 `atr_14` 缺值時的補抓值，只供本閘門使用。
    """
    atr = usable_atr_1d(metrics.get("atr_14"))
    if atr is None:
        atr = usable_atr_1d(metrics.get("breakeven_atr_1d"))
    gate = can_move_breakeven_stop(
        entry_price=avg_cost,
        current_price=float(metrics.get("spot_price", 0.0) or 0.0),
        initial_stop=None,
        atr_1d=atr,
        side=side,
    )
    # 轉倉情境的部位可能已有上移過的停損，不稱「初始停損」
    return replace(gate, reason=gate.reason.replace("維持初始停損", "維持現有停損"))


def is_stop_behind_price(
    stop: float, spot: float, side: Literal["LONG", "SHORT"]
) -> bool:
    """新停損（取到分）是否仍在現價的保護側：多頭嚴格低於、空頭嚴格高於。"""
    if not (math.isfinite(stop) and math.isfinite(spot) and stop > 0 and spot > 0):
        return False
    rounded = round(stop, 2)
    return rounded > spot if side == "SHORT" else rounded < spot


def improves_ratchet_stop(
    stop: float, metrics: Mapping[str, Any], side: Literal["LONG", "SHORT"]
) -> bool:
    """新停損（取到分）是否嚴格優於已持久化的 `ratchet_stop`（多頭更高、空頭更低）。

    棘輪只能收緊；尚無 `ratchet_stop` 時一律成立。
    """
    ratchet = float(metrics.get("ratchet_stop", 0.0) or 0.0)
    if not (math.isfinite(ratchet) and ratchet > 0):
        return True
    rounded = round(stop, 2)
    return rounded < ratchet if side == "SHORT" else rounded > ratchet


def build_initial_dynamic_strategy_state(
    entry_regime: str, entry_bar_low: Optional[float] = None
) -> Dict[str, Any]:
    """建立部位首次標記為動態調整引擎管理時的初始 `dynamic_strategy_state`
    JSON 結構，供 `/add_trade`、`/add_holding` 手動標記時使用。

    `entry_regime` 僅接受會產生多頭新開倉的三個值：`REGIME_I_LEFT_CATCH`、
    `REGIME_III_RIGHT_MOMENTUM` 或 `REGIME_III_B_TREND_CONTINUATION`
    ——Regime II (混沌泥淖態) 與 Regime IV (結構封頂危機態) 由定義上不會產生
    已建立部位；Regime V (破位追空態) 產生的是空頭部位，由 SHORT_ENTRY 情境
    自行處理，不走本狀態機。呼叫端不應傳入這三者。

    ⚠️ 下方路徑一的 `pyramided` 旗標（現僅讓保本停損上移建議只發一次）**刻意只認
    `REGIME_I_LEFT_CATCH`**。III-B 標記的部位不會、也不該觸發它：路徑一的語意是
    「左側接刀倉站穩後上移保本」，而 III-B 本來就已經是右側倉。III-B 部位的順勢
    加碼由 `pyramid_add.py` 的 PYRAMID_ADD 情境負責（可重複觸發，語意不同）。

    `entry_bar_low` 為標記當下最近一根已收盤 15m K 棒的低點，供切換路徑 3
    的「下破進場 K 棒低點」判定使用 (見
    `build_dynamic_strategy_state_for_symbol`)；未提供時路徑 3 自動退回僅以
    Session VWAP 判定。
    """
    return {
        "entry_mode": "DYNAMIC",
        "entry_regime": entry_regime,
        "entry_timestamp": datetime.now(timezone.utc).isoformat(),
        "entry_bar_low": entry_bar_low,
        "ratchet_applied": False,
        "pyramided": False,
        "pyramid_parent_asset_id": None,
        "lockout": False,
    }


async def build_dynamic_strategy_state_for_symbol(
    symbol: str, entry_regime: str
) -> Dict[str, Any]:
    """標記入口 (`/add_trade`、`/add_holding`、`/edit_*`) 專用的組裝函式：先擷取
    標記當下最近一根**已收盤** 15m K 棒的低點，再組裝初始 state。

    ⚠️ 語意界定：本平台完全沒有自動下單，標記時機完全由使用者決定，因此這裡記到
    的是「本部位進入動態調整引擎託管當下」那根 K 棒的低點，**不必然等於實際成交
    當下**那根。使用者若在進場後隔了一段時間才標記，該值會偏離真實的進場 K 棒——
    這是手動標記模型的先天限制，非實作缺陷。

    抓取失敗一律留空 (None) 而非猜測，路徑 3 會自動退回僅以 Session VWAP 判定
    (等同未記錄此欄位時的行為)。
    """
    entry_bar_low: Optional[float] = None
    try:
        from market_analysis.price_volume_alert import get_confirmed_15m_bar

        bar = await get_confirmed_15m_bar(symbol)
        if bar is not None and bar.low is not None and bar.low > 0:
            entry_bar_low = float(bar.low)
        else:
            logger.warning(
                f"[{symbol}] 標記動態調整部位時無可用的已收盤 15m K 棒，"
                "entry_bar_low 留空 (路徑3 將僅以 Session VWAP 判定)"
            )
    except Exception as e:
        logger.warning(f"[{symbol}] 標記動態調整部位時擷取進場 K 棒低點失敗: {e}")

    return build_initial_dynamic_strategy_state(
        entry_regime, entry_bar_low=entry_bar_low
    )


def set_asset_dynamic_state(user_id: int, asset_id: int, **patch: Any) -> bool:
    """讀取現有 `dynamic_strategy_state`、套用 patch 後寫回 `assets.metadata`。

    複用 `services/asset_manager.py::AssetManager` 既有的 get-merge-write
    CRUD（TRADE/HOLDING 皆存於同一張 `assets` 表，`AssetManager` 對兩者一視
    同仁，這也是 `/add_trade`/`/add_holding`/`/edit_trade`/`/edit_holding`
    實際使用的寫入層），刻意不在 `database/holdings.py`、`database/
    portfolio.py` 各自另外維護一份幾乎逐字重複的 read-merge-write helper。
    """
    from services.asset_manager import AssetManager

    manager = AssetManager()
    asset = manager.get_asset_by_id(user_id, asset_id)
    if not asset:
        return False
    current_state = dict(asset.metadata.get("dynamic_strategy_state") or {})
    current_state.update(patch)
    return manager.update_asset_metadata(
        user_id, asset_id, {"dynamic_strategy_state": current_state}
    )


async def evaluate_transition_for_position(
    engine: Any,
    user_id: int,
    asset: Dict[str, Any],
    metrics: Dict[str, Any],
) -> List[RolloverInstruction]:
    """評估單一已標記部位的狀態切換路徑，回傳本輪應發出的 `RolloverInstruction`
    列表（可能為空 list = 本輪無動作；路徑 1 僅回傳一筆停損上移保本 HOLD 指令）。

    呼叫端 (`anti_washout.py::check_satellite_rebalancing_impl`) 負責先行
    篩選出 `dynamic_strategy_state.entry_mode == "DYNAMIC"` 且未 `lockout`
    的部位才呼叫本函式；本函式不重複這道閘門判斷。
    """
    state = asset.get("dynamic_strategy_state") or {}
    entry_regime = state.get("entry_regime")
    asset_id = asset.get("asset_id")
    symbol = str(asset.get("symbol", ""))
    avg_cost = float(asset.get("avg_cost", 0.0))
    asset_class = str(
        asset.get("instrument_type", asset.get("asset_type", "SPOT"))
    ).upper()
    asset_class = (
        "OPTIONS" if ("OPT" in asset_class or "CONTRACT" in asset_class) else "SPOT"
    )

    spot = float(metrics.get("spot_price", 0.0))
    price_15m_close = float(metrics.get("price_15m_close", spot))
    gamma_flip = float(metrics.get("gamma_flip", 0.0))
    session_vwap = float(metrics.get("session_vwap", 0.0))
    vwap_reclaim_with_volume = bool(metrics.get("vwap_reclaim_with_volume", False))

    if entry_regime == "REGIME_I_LEFT_CATCH":
        # 路徑 1：左側部位站回 VWAP／Gamma Flip (僅停損上移保本，不加碼)。只觸發一次
        # (pyramided 旗標)，需同時站上 Session VWAP 與 Gamma Flip 且帶量。
        if (
            not state.get("pyramided")
            and vwap_reclaim_with_volume
            and price_15m_close > 0
            and gamma_flip > 0
            and price_15m_close > gamma_flip
            and session_vwap > 0
            and price_15m_close > session_vwap
        ):
            side: Literal["LONG", "SHORT"] = (
                "SHORT" if engine._resolve_position_side(metrics) == "SHORT" else "LONG"
            )
            gate_note = ""
            # 現貨須先達保本門檻；未達時不發指令、不標記 pyramided，之後仍可觸發
            if asset_class != "OPTIONS":
                gate = spot_breakeven_gate(metrics, avg_cost=avg_cost, side=side)
                if not gate.allowed:
                    return []
                gate_note = gate.reason
            anchor_base, _ = engine._correct_wall_topology(metrics)
            # 先濾掉位於現價錯誤側的候選，避免無效錨點蓋掉有效的成本停損
            candidates = [
                v
                for v in (avg_cost, anchor_base)
                if is_stop_behind_price(v, spot, side)
            ]
            if not candidates:
                return []
            new_stop = max(candidates)
            if not improves_ratchet_stop(new_stop, metrics, side):
                return []
            # 狀態刻意**不在此處**落地：DM 要到 portfolio_monitor 的派發迴圈才
            # 實際送出，中間還隔著通知開關、每日 dedup 與 OPTIONS_ROLLOVER_DRY_RUN
            # (預設為 true) 三道閘門。若在這裡就寫入 pyramided=True，一旦推播被
            # 抑制，這個一次性切換就永久燒掉、保本停損建議再也不會發出。
            # 改為附在指令上，由派發端在確認送出後才提交 (見 dynamic_state_patch)。
            # ratchet_stop 會被 anti_washout.py::_compute_anti_washout_stop 讀取為
            # 停損地板 (取 max)，讓「已上移至保本」這件事真正被風控階梯執行，
            # 而不只是出現在一封已發出的 DM 文字裡。
            _state_patch = {
                "ratchet_applied": True,
                "pyramided": True,
                "ratchet_stop": round(new_stop, 2),
            }
            return [
                {
                    "symbol": symbol,
                    "action": "HOLD",
                    "sell_ratio": 0.0,
                    "target_core": symbol,
                    "reason": (
                        "🔀 **動態調整・路徑1：左側部位站回 VWAP／Gamma Flip**\n"
                        f"{symbol} 於 Regime I (左側接刀態) 建立的部位，15m 收盤已帶量 "
                        f"(>= {_TRANSITION_PATH1_VWAP_VOLUME_MULT}x) 站上 Session VWAP "
                        f"(${session_vwap:.2f}) 與 Gamma Flip (${gamma_flip:.2f})，"
                        "價格動能延續。停損上移至保本點，"
                        "鎖定無風險利潤。" + (f"\n{gate_note}。" if gate_note else "")
                    ),
                    "suggested_strategy": f"移動止盈 (保本) @ ${new_stop:.2f}",
                    "scenario": RolloverScenario.TRANSITION_ENGINE.value,
                    "exit_tier": "TRANSITION_RATCHET",
                    "entry_regime": entry_regime,
                    "instrument_type": asset_class,
                    "asset_id": asset_id,
                    "dynamic_state_patch": _state_patch,
                },
            ]

    return []
