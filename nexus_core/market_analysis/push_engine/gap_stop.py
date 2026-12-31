"""盤前跳空洗盤與隔夜停損單稽核的純規則與文案。

純函式模組：不做 I/O、不讀資料庫或 Discord、不呼叫 `now()`；時間一律由呼叫端傳入。
缺值一律 fail-closed：缺資料時保留原停損，`UNKNOWN` 不得視為已受保護。
本模組只回傳判定與文字，不下單、不改動任何委託紀錄。
"""

from __future__ import annotations

import math
import numbers
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Optional

from market_analysis.push_engine.exits_positions import tier2_cc_lines

# 每口 Covered Call 覆蓋的股數
SHARES_PER_CALL_CONTRACT: int = 100
# GTC_90 委託效期（含第 90 天）
GTC_90_LIFETIME: timedelta = timedelta(days=90)
# 股數與價格比較容差
QUANTITY_TOLERANCE: float = 1e-6
PRICE_TOLERANCE: float = 1e-6

_CC_DEDUCT_NOTE = "若有賣出中的 Covered Call，須扣除備兌股數"

_BELOW_PRICE_NOTE = (
    "若現價已低於此價，掛單會立即觸發或遭拒，請改以限價單手動出場"
    "（僅限應保護股數；備兌股數須先買回平倉 Covered Call 才能賣出）"
)
_KEEP_ONE_NOTE = "請僅保留一張停損單，其餘撤銷，並同步更新系統登記的委託單"
_REHANG_DEADLINE = "請於 00:30（UTC+8）前"
_REHANG_CONDITION = (
    "以下僅適用於您已暫撤停損單且目前仍持有者；"
    "請先向券商確認，停損單仍在者切勿再下第二張"
)
_STOPPED_OUT_NOTE = (
    "今日已記錄停損觸價：請先向券商確認是否成交並更新持股；"
    "僅在仍有持股且券商端無停損單時才掛回，切勿重複下單"
)
_STOPPED_OUT_HEADLINE = "今日已記錄停損觸價，停損保護狀態待確認"

_STOP_ORDER_TYPES: frozenset[str] = frozenset(
    {"STOP", "STOP_LIMIT", "TRAILING_STOP_USD", "TRAILING_STOP_PCT"}
)


class GapWashoutKind(str, Enum):
    NOT_TRIGGERED = "NOT_TRIGGERED"
    WITHDRAW_ALLOWED = "WITHDRAW_ALLOWED"
    DATA_MISSING = "DATA_MISSING"


class FirstBodyKind(str, Enum):
    EXIT_MANUAL = "EXIT_MANUAL"
    HOLD_PENDING_REHANG = "HOLD_PENDING_REHANG"
    DATA_MISSING = "DATA_MISSING"


class StopAuditKind(str, Enum):
    PROTECTED = "PROTECTED"
    NOT_REQUIRED = "NOT_REQUIRED"
    MISSING = "MISSING"
    WRONG_QUANTITY = "WRONG_QUANTITY"
    MULTIPLE_ORDERS = "MULTIPLE_ORDERS"
    WRONG_TYPE = "WRONG_TYPE"
    BELOW_FLOOR = "BELOW_FLOOR"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class StopAuditResult:
    """稽核結果。

    `required_shares` 為應受停損單保護的整股數，無法推得時為 None；
    `unprotected_fraction` 為無法掛單的零股（/add_order 僅接受整股）。
    """

    kind: StopAuditKind
    required_shares: Optional[float]
    unprotected_fraction: float = 0.0


def _finite(value: object) -> Optional[float]:
    """有限數值轉 float；None、bool、NaN、inf 或非數值回傳 None。"""
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def _price(value: object) -> Optional[float]:
    """有效價格（有限且 > 0），否則 None。"""
    result = _finite(value)
    return result if result is not None and result > 0 else None


def detect_gap_washout(
    premarket_price: Optional[float], trigger_price: Optional[float]
) -> GapWashoutKind:
    """盤前價嚴格低於 STOP MARKET 觸發價才允許暫撤舊停損單。"""
    price, trigger = _price(premarket_price), _price(trigger_price)
    if price is None or trigger is None:
        return GapWashoutKind.DATA_MISSING
    if price < trigger:
        return GapWashoutKind.WITHDRAW_ALLOWED
    return GapWashoutKind.NOT_TRIGGERED


def confirm_first_15m_body(
    close_price: Optional[float], defense_price: Optional[float]
) -> FirstBodyKind:
    """只以首根 15 分鐘 K 的實體收盤價判定，不看影線。"""
    close, defense = _price(close_price), _price(defense_price)
    if close is None or defense is None:
        return FirstBodyKind.DATA_MISSING
    if close < defense:
        return FirstBodyKind.EXIT_MANUAL
    return FirstBodyKind.HOLD_PENDING_REHANG


def _is_live_gtc90(created_at: object, now_utc: datetime) -> bool:
    """`created_at` 為 SQLite UTC 時間字串；缺值或無法解析視為已失效。"""
    try:
        created = datetime.strptime(str(created_at), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return False
    return now_utc - created.replace(tzinfo=timezone.utc) <= GTC_90_LIFETIME


def _is_clearly_dead(created_at: object, now_utc: datetime) -> bool:
    """只有建立時間可解析且逾 90 天（任何效期類別的上限）才確定失效。

    DAY 等短效期單是否已過期需交易日曆，此處無法判定，一律視為仍有效。
    """
    try:
        datetime.strptime(str(created_at), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return False
    return not _is_live_gtc90(created_at, now_utc)


def _split_shares(value: float) -> tuple[float, float]:
    """拆成（可掛單整股數, 零股）；負值視為 0。"""
    if value <= QUANTITY_TOLERANCE:
        return 0.0, 0.0
    whole = float(math.floor(value + QUANTITY_TOLERANCE))
    fraction = value - whole
    return whole, fraction if fraction > QUANTITY_TOLERANCE else 0.0


def audit_overnight_stop(
    symbol: str,
    shares: Optional[float],
    short_call_contracts: Optional[int],
    orders: Optional[Sequence[Mapping[str, Any]]],
    now_utc: datetime,
    *,
    price_floor: Optional[float] = None,
) -> StopAuditResult:
    """稽核隔夜是否恰有一張數量正確、未失效的 STOP MARKET (GTC_90) 賣單。

    `orders` 可混有其他標的，本函式自行過濾。
    應保護股數 = floor(持股 − 100 × 賣出 Call 口數)，零股另記；不足一股回 `NOT_REQUIRED`。
    停損類委託只有 side 明確為 BUY 才忽略，方向空白或不明視為可能有效。
    有效單之外若還有任何未確定失效的停損類賣單，回 `MULTIPLE_ORDERS`。
    有效單恰一張時，停損價須為有限正值（否則 `UNKNOWN`），且不得低於 `price_floor`。
    """
    held = _finite(shares)
    if held is None:
        return StopAuditResult(StopAuditKind.UNKNOWN, None)
    if held <= QUANTITY_TOLERANCE:
        return StopAuditResult(StopAuditKind.NOT_REQUIRED, 0.0)
    contracts = _finite(short_call_contracts)
    if contracts is None or contracts < 0 or not contracts.is_integer():
        return StopAuditResult(StopAuditKind.UNKNOWN, None)
    required, fraction = _split_shares(held - SHARES_PER_CALL_CONTRACT * contracts)
    if required <= 0:
        return StopAuditResult(StopAuditKind.NOT_REQUIRED, 0.0, fraction)

    def result(kind: StopAuditKind) -> StopAuditResult:
        return StopAuditResult(kind, required, fraction)

    target = symbol.strip().upper()
    if not target or orders is None:
        return result(StopAuditKind.UNKNOWN)

    live: list[Mapping[str, Any]] = []
    has_other_stop = False
    has_active_other = False
    for order in orders:
        if not isinstance(order, Mapping):
            return result(StopAuditKind.UNKNOWN)
        row_symbol = order.get("symbol")
        if not isinstance(row_symbol, str) or not row_symbol.strip():
            return result(StopAuditKind.UNKNOWN)
        if row_symbol.strip().upper() != target:
            continue
        order_type = str(order.get("order_type") or "").upper()
        side = str(order.get("side") or "").strip().upper()
        if side == "BUY" or order_type not in _STOP_ORDER_TYPES:
            continue
        if (
            side == "SELL"
            and order_type == "STOP"
            and str(order.get("validity") or "").upper() == "GTC_90"
            and _is_live_gtc90(order.get("created_at"), now_utc)
        ):
            live.append(order)
        else:
            has_other_stop = True
            if not _is_clearly_dead(order.get("created_at"), now_utc):
                has_active_other = True

    if len(live) > 1 or (live and has_active_other):
        return result(StopAuditKind.MULTIPLE_ORDERS)
    if not live:
        return result(
            StopAuditKind.WRONG_TYPE if has_other_stop else StopAuditKind.MISSING
        )

    quantity = _finite(live[0].get("quantity"))
    stop = _price(live[0].get("stop_price"))
    if quantity is None or stop is None:
        return result(StopAuditKind.UNKNOWN)
    if abs(quantity - required) > QUANTITY_TOLERANCE:
        return result(StopAuditKind.WRONG_QUANTITY)
    if price_floor is not None:
        floor = _price(price_floor)
        if floor is None:
            return result(StopAuditKind.UNKNOWN)
        if stop < floor - PRICE_TOLERANCE:
            return result(StopAuditKind.BELOW_FLOOR)
    return result(StopAuditKind.PROTECTED)


def rehang_price_floor(
    original_trigger: Optional[float], current_stop: Optional[float]
) -> Optional[float]:
    """重掛停損價下限：取有效值中的最高者，不建議下調停損；皆無效回 None。"""
    valid = [p for p in (_price(original_trigger), _price(current_stop)) if p]
    return max(valid) if valid else None


def _number_text(value: float) -> str:
    return f"{value:.6f}".rstrip("0").rstrip(".")


def _floor_text(price_floor: float) -> str:
    """無條件進位至小數 2 位，避免顯示值低於實際下限。"""
    return f"{math.ceil(round(price_floor * 100, 6)) / 100:.2f}"


def _rehang_lines(
    required_shares: Optional[float],
    price_floor: Optional[float],
    unprotected_fraction: float = 0.0,
    deadline: str = _REHANG_DEADLINE,
    stopped_out: bool = False,
) -> tuple[str, ...]:
    """掛回停損單的股數與價格指示。

    `stopped_out` 時登記持股可能尚未反映成交，不列出股數。
    """
    value = _finite(required_shares)
    whole, fraction = _split_shares(value) if value is not None else (0.0, 0.0)
    fraction = fraction or _finite(unprotected_fraction) or 0.0
    if value is not None and whole <= 0:
        return ("持股已全數由 Covered Call 備兌或不足一股，目前無須掛停損單",)
    if stopped_out:
        shares = "應保護股數以更新後的最新總股數扣除 Covered Call 備兌股數為準"
        fraction = 0.0
    elif whole > 0:
        shares = (
            f"應保護股數 {_number_text(whole)} 股"
            "（最新總股數扣除 Covered Call 備兌股數）"
        )
    else:
        shares = f"應保護股數（系統無法確認，請自行核對最新總股數；{_CC_DEDUCT_NOTE}）"
    floor = _price(price_floor)
    if floor is None:
        floor_text = "停損價不得低於原停損價"
    else:
        floor_text = f"停損價不得低於 {_floor_text(floor)}"
    lines = [
        f"{deadline}掛回單一張 STOP MARKET (GTC_90)，{shares}，{floor_text}",
        _BELOW_PRICE_NOTE,
    ]
    if fraction > QUANTITY_TOLERANCE:
        lines.append(f"零股 {_number_text(fraction)} 股無法掛停損單，未受保護")
    return tuple(lines)


def build_gap_withdraw_notice(
    symbol: str, premarket_price: float, trigger_price: float
) -> tuple[str, ...]:
    """盤前價低於觸發價時的暫撤指引。"""
    return (
        f"{symbol} 盤前價 {premarket_price:.2f} 低於停損觸發價 {trigger_price:.2f}",
        "僅限您本人在線盯盤時，可於冬令 22:20／夏令 21:20（UTC+8）暫撤舊停損單；"
        "無法在線請保留原停損單",
        "暫撤時請同時用 /remove_order 刪除系統登記的委託單，否則系統會判定停損已觸發",
        "等首根 15 分鐘實體 K 收定（冬令 22:45／夏令 21:45）再判斷，只看實體收盤、不看影線",
        "實體收盤跌破防守價：以限價單手動出場",
        "若未出場（含限價單未成交）：00:30（UTC+8）前必須為最新總股數掛回單一張 "
        "STOP MARKET (GTC_90)",
        _CC_DEDUCT_NOTE,
        "盤前仍禁止新建倉、加碼與 BOXX 買賣",
    )


def build_manual_exit_notice(
    symbol: str,
    close_price: float,
    defense_price: float,
    cc_flag: Optional[bool],
    price_floor: Optional[float] = None,
) -> tuple[str, ...]:
    """首根 15 分鐘實體收盤跌破防守價的手動出場指引。"""
    deduct = () if cc_flag is False else (_CC_DEDUCT_NOTE,)
    floor = _price(price_floor)
    floor_label = "原停損價" if floor is None else _floor_text(floor)
    return (
        "以下僅適用於您已暫撤停損單且目前仍持有者；停損單未撤或已成交者請勿重複賣出",
        f"{symbol} 首根 15 分鐘實體 K 收盤 {close_price:.2f} "
        f"跌破防守價 {defense_price:.2f}",
        *tier2_cc_lines(cc_flag),
        "請以限價單手動出場",
        "全數出清後請撤銷該標的所有停損單",
        "若未全數成交：00:30（UTC+8）前必須為剩餘股數掛回單一張 STOP MARKET (GTC_90)，"
        "嚴禁無保護單過夜",
        f"現價已低於停損價下限時掛單會立即觸發或遭拒：請持續調整限價單直到成交；"
        f"僅當現價回到 {floor_label} 之上時才改掛停損單（停損價不得低於 {floor_label}）",
        *deduct,
    )


def build_pending_rehang_notice(
    symbol: str,
    close_price: float,
    defense_price: float,
    required_shares: Optional[float],
    price_floor: Optional[float],
    unprotected_fraction: float = 0.0,
    stopped_out: bool = False,
) -> tuple[str, ...]:
    """首根 15 分鐘實體收盤守住防守價，提醒掛回停損單。

    首行固定為適用條件；當日已記錄停損觸價時改要求先確認成交，且不寫「續抱」。
    """
    held = "" if stopped_out else "，續抱"
    return (
        _STOPPED_OUT_NOTE if stopped_out else _REHANG_CONDITION,
        f"{symbol} 首根 15 分鐘實體 K 收盤 {close_price:.2f} "
        f"守住防守價 {defense_price:.2f}{held}",
        *_rehang_lines(
            required_shares,
            price_floor,
            unprotected_fraction,
            stopped_out=stopped_out,
        ),
    )


def build_gap_data_missing_notice(symbol: str) -> tuple[str, ...]:
    """缺少報價或防守價時的保守警示。"""
    return (
        f"{symbol} 跳空判定資料缺失，系統無法確認是否適用暫撤停損",
        "若尚未暫撤：請保留原停損單，並自行人工核對報價與委託狀態",
        "若已暫撤，請人工核對首根 15 分鐘實體 K，未出場者 00:30 前必須掛回單一張最新股數 "
        "STOP MARKET (GTC_90)",
        _CC_DEDUCT_NOTE,
    )


_AUDIT_HEADLINES: dict[StopAuditKind, str] = {
    StopAuditKind.MISSING: "找不到停損賣單",
    StopAuditKind.WRONG_QUANTITY: "停損單股數與應保護股數不符",
    StopAuditKind.MULTIPLE_ORDERS: "同時存在多張停損單",
    StopAuditKind.WRONG_TYPE: "只有當日、已逾期、非市價型或買賣方向不明的停損單，無法保護隔夜部位",
    StopAuditKind.BELOW_FLOOR: "停損價低於下限",
    StopAuditKind.UNKNOWN: "無法確認（持股或委託資料無法讀取，停損保護狀態未知）",
}


def build_overnight_audit_alert(
    symbol: str,
    result: StopAuditResult,
    price_floor: Optional[float],
    deadline: str = _REHANG_DEADLINE,
    stopped_out: bool = False,
) -> tuple[str, ...]:
    """隔夜停損稽核警示；`PROTECTED` 與 `NOT_REQUIRED` 回傳空 tuple。

    `stopped_out`（當日已記錄停損觸價且未重新掛單）時，登記單即使相符也要警示。
    """
    if result.kind is StopAuditKind.NOT_REQUIRED:
        return ()
    headline = _AUDIT_HEADLINES.get(result.kind)
    if stopped_out and result.kind is not StopAuditKind.UNKNOWN:
        headline = _STOPPED_OUT_HEADLINE
    if headline is None:
        return ()
    return (
        f"{symbol} 隔夜停損稽核：{headline}",
        *((_STOPPED_OUT_NOTE,) if stopped_out else ()),
        *_rehang_lines(
            result.required_shares,
            price_floor,
            result.unprotected_fraction,
            deadline,
            stopped_out,
        ),
        _KEEP_ONE_NOTE,
    )


def build_unfinished_exit_alert(symbol: str) -> tuple[str, ...]:
    """收盤後仍持有當日應無條件出清的 −3x 部位：先完成出清。"""
    return (
        f"{symbol} 收盤後停損複查：−3x 清倉尚未完成（系統仍登記持股）",
        "請先完成出清（限價單），不要以重掛停損單取代；"
        "出清後撤銷該標的所有停損單並更新持股",
    )


def merge_overnight_audit_alerts(
    alerts: Sequence[tuple[str, Sequence[str]]], max_chars: int
) -> tuple[str, ...]:
    """把多檔 `(標的, 單檔警示)` 合併成一張卡的行；共用指示只列一次。

    超出 `max_chars` 的標的不逐檔展開，但一律列出代號，不得省略。
    """
    lines: list[str] = []
    overflow: list[str] = []
    used = 0
    for symbol, alert in alerts:
        block = [t for t in alert if t not in (_BELOW_PRICE_NOTE, _KEEP_ONE_NOTE)]
        size = sum(len(t) + 3 for t in block)
        if overflow or used + size > max_chars:
            overflow.append(symbol)
            continue
        lines.extend(block)
        used += size
    if overflow:
        lines.append(
            f"另有 {len(overflow)} 檔同樣未確認受保護，請逐一核對停損單："
            f"{'、'.join(overflow)}"
        )
    if lines:
        lines.extend(
            note
            for note in (_BELOW_PRICE_NOTE, _KEEP_ONE_NOTE)
            if any(note in alert for _, alert in alerts)
        )
    return tuple(lines)
