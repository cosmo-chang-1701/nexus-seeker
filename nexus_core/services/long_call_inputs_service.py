"""Long Call 進出場所需的資料轉接（唯讀，不下單、不推播、不讀寫資料庫）。

共同原則：「未知」與「沒有」分開表示（None 對 False／空 tuple）；NaN、±inf、bool 與
缺值一律視為無效，缺值永遠不當 0；讀取失敗不得冒充空結果。
"""

from __future__ import annotations

import asyncio
import logging
import math
import numbers
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Literal, NamedTuple, Optional

from market_analysis.greeks import MIN_IV_THRESHOLD, calculate_greeks
from market_analysis.index_microstructure import find_overhead_negative_gex_swamp
from market_analysis.portfolio import get_option_chain_quote
from market_analysis.psq_engine import compute_psq_series
from market_analysis.push_engine.long_call_contract_screen import (
    LONG_CALL_DTE_MAX,
    LONG_CALL_DTE_MIN,
    LongCallCandidate,
)
from market_analysis.push_engine.long_call_exits import (
    LONG_CALL_HARD_STOP_PCT,
    premium_pnl_pct,
)
from market_analysis.sentiment import SentimentEngine
from services import market_data_service
from services.tier2_inputs_service import load_validated_daily_frame

logger = logging.getLogger(__name__)

_SHARES_PER_CONTRACT: int = 100
_CATEGORY_HEDGE: str = "HEDGE"
_CALL_TYPES: frozenset[str] = frozenset({"CALL", "C"})
_PUT_TYPES: frozenset[str] = frozenset({"PUT", "P"})

InvalidationSource = Literal["FLIP", "STRUCTURE"]


def _finite(value: object) -> Optional[float]:
    """有限數值轉 float；None、bool、非數值、NaN、inf 回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, numbers.Real):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def _positive(value: object) -> Optional[float]:
    number = _finite(value)
    return number if number is not None and number > 0 else None


# ── 現價上方負 Gamma 泥淖 ────────────────────────────────────────────────
def classify_overhead_swamp(
    profile: object, spot: object, fresh: object
) -> tuple[Optional[bool], Optional[float]]:
    """回傳 (是否有泥淖, 泥淖履約價)。

    (None, None) 代表未知：profile 空或含無法解析的值、現價無效、資料非新鮮
    （fresh 不是 True），或 profile 完全沒有現價上方的履約價。
    """
    price = _positive(spot)
    if fresh is not True or price is None:
        return None, None
    if not isinstance(profile, dict) or not profile:
        return None, None
    covers_overhead = False
    try:
        for key, raw in profile.items():
            # profile 的鍵經 JSON 往返後是字串
            strike = float(key)
            gex = float(raw)
            if not (math.isfinite(strike) and math.isfinite(gex)):
                return None, None
            covers_overhead = covers_overhead or strike > price
        if not covers_overhead:
            return None, None
        swamp_strike, _ = find_overhead_negative_gex_swamp(profile, price)
    except (TypeError, ValueError, OverflowError):
        return None, None
    if swamp_strike > 0:
        return True, float(swamp_strike)
    return False, None


# ── IVR ──────────────────────────────────────────────────────────────────
async def load_ivr(symbol: str) -> Optional[float]:
    """即時 IV 的 IV Rank；非 LIVE_IV、缺值、超出 0–100 或讀取失敗回 None。"""
    try:
        metrics = await SentimentEngine.fetch_and_calculate_iv_metrics(symbol)
        if metrics is None or metrics.iv_source != "LIVE_IV":
            return None
        ivr = _finite(metrics.iv_rank)
    except Exception as exc:
        logger.warning(f"[{symbol}] IVR 讀取失敗: {exc}")
        return None
    return ivr if ivr is not None and 0.0 <= ivr <= 100.0 else None


# ── 日線動能 ─────────────────────────────────────────────────────────────
class MomentumPair(NamedTuple):
    """最後兩根已收盤日線的 PSQ 動能；d 為最新一根，d_prev 為其前一根。"""

    d: Optional[float]
    d_prev: Optional[float]


def _momentum_from_frame(frame: Any) -> MomentumPair:
    """由已驗證日線計算動能；高低價任一無效或不足兩根有效值回 (None, None)。"""
    unknown = MomentumPair(None, None)
    for high, low in zip(frame["High"], frame["Low"]):
        h = _positive(high)
        lo = _positive(low)
        if h is None or lo is None or h < lo:
            return unknown
    series = compute_psq_series(frame)
    if series is None or len(series) < 2:
        return unknown
    last = _finite(series["momentum_value"].iloc[-1])
    prev = _finite(series["momentum_value"].iloc[-2])
    if last is None or prev is None:
        return unknown
    return MomentumPair(last, prev)


async def load_daily_momentum_pair(symbol: str, trade_date: date) -> MomentumPair:
    """`trade_date` 之前最後兩根日線動能；資料不足或讀取失敗回 (None, None)。"""
    try:
        frame = await load_validated_daily_frame(symbol, trade_date)
        if frame is None:
            return MomentumPair(None, None)
        return await asyncio.to_thread(_momentum_from_frame, frame)
    except Exception as exc:
        logger.warning(f"[{symbol}] 日線動能計算失敗: {exc}")
        return MomentumPair(None, None)


# ── 進場候選合約 ─────────────────────────────────────────────────────────
def _candidate_delta(
    row: Mapping[str, Any], spot: float, strike: float, dte: int
) -> Optional[float]:
    """優先採欄位 delta（有限且非 0）；否則以 Black-Scholes 計算。"""
    column = _finite(row.get("delta"))
    if column is not None and column != 0.0:
        return column
    iv = _finite(row.get("impliedVolatility"))
    if iv is None or iv <= MIN_IV_THRESHOLD:
        return None
    computed = _finite(
        calculate_greeks("call", spot, strike, dte / 365.0, iv, 0.0).get("delta")
    )
    return computed if computed is not None and computed != 0.0 else None


def _chain_candidates(
    calls: Any, expiry: date, dte: int, spot: float
) -> Optional[list[LongCallCandidate]]:
    """calls DataFrame 轉候選；沒有任何可解析履約價視為讀取失敗（None）。"""
    if calls is None or calls.empty:
        return None
    candidates: list[LongCallCandidate] = []
    for row in calls.to_dict("records"):
        strike = _positive(row.get("strike"))
        if strike is None:
            continue
        candidates.append(
            LongCallCandidate(
                expiry=expiry,
                strike=strike,
                opt_type="CALL",
                delta=_candidate_delta(row, spot, strike, dte),
                bid=_finite(row.get("bid")),
                ask=_finite(row.get("ask")),
            )
        )
    return candidates or None


async def load_entry_candidates(
    symbol: str, spot: float, today: date
) -> Optional[tuple[LongCallCandidate, ...]]:
    """DTE 60–120 的 Call 候選。

    None 代表無法讀取（現價無效、到期日或任一期權鏈失敗）；空 tuple 代表確認沒有
    合約（Yahoo 確認無期權，或到期日清單內沒有落在區間者）。
    """
    price = _positive(spot)
    if price is None:
        return None
    try:
        expiries = await market_data_service.get_all_option_expiries(symbol)
        if not expiries:
            return () if market_data_service.is_confirmed_no_options(symbol) else None
        candidates: list[LongCallCandidate] = []
        for text in expiries:
            expiry = date.fromisoformat(str(text))
            dte = (expiry - today).days
            if not LONG_CALL_DTE_MIN <= dte <= LONG_CALL_DTE_MAX:
                continue
            chain = await market_data_service.get_option_chain(
                symbol, expiry.isoformat(), prune_pct=None
            )
            if chain is None:
                return None
            rows = await asyncio.to_thread(
                _chain_candidates, chain.calls, expiry, dte, price
            )
            if rows is None:
                return None
            candidates.extend(rows)
    except Exception as exc:
        logger.warning(f"[{symbol}] Long Call 候選合約讀取失敗: {exc}")
        return None
    return tuple(candidates)


async def load_live_candidate(
    symbol: str, spot: float, today: date, expiry: date, strike: float
) -> Optional[LongCallCandidate]:
    """出卡前的即時報價：略過 Edge Snapshot 與 60 秒快取；讀取失敗或找不到合約回 None。"""
    try:
        chain = await market_data_service.get_option_chain(
            symbol, expiry.isoformat(), prune_pct=None, force_live=True
        )
        if chain is None:
            return None
        rows = await asyncio.to_thread(
            _chain_candidates, chain.calls, expiry, (expiry - today).days, spot
        )
    except Exception as exc:
        logger.warning(f"[{symbol}] Long Call 即時報價讀取失敗: {exc}")
        return None
    for candidate in rows or []:
        if abs(candidate.strike - strike) < 0.01:
            return candidate
    return None


# ── 單一合約現值 ─────────────────────────────────────────────────────────
# 即時報價最多用掉總時限的比例，其餘留給快照回退
_LIVE_MARK_BUDGET_SHARE: float = 0.6
MARK_BUDGET_SECONDS: float = 20.0


async def load_contract_mark(
    symbol: str,
    expiry: date,
    strike: float,
    entry_premium: Optional[float],
    budget_seconds: float = MARK_BUDGET_SECONDS,
) -> Optional[float]:
    """持倉 Call 的現值。

    只收雙邊報價的 MID；沒有 MID 時，僅當以 ask 換算的損益已達硬停損線才回 ask
    （ask 是上緣，連它都虧到停損即可確定），其餘回 None。

    先抓即時報價；僅在例外、逾時或報價缺失（MISSING）時回退一般路徑（可讀 Edge
    Snapshot），兩次合計不超過 `budget_seconds`。即時報價有回應但單邊或交叉時，以它
    為準（可能回 None），不用舊快照覆蓋。
    """
    target = _positive(strike)
    if target is None:
        return None
    loop = asyncio.get_running_loop()
    deadline = loop.time() + budget_seconds
    for force_live, timeout_share in ((True, _LIVE_MARK_BUDGET_SHARE), (False, 1.0)):
        try:
            answered, mark = await asyncio.wait_for(
                _quote_mark(symbol, expiry, target, entry_premium, force_live),
                timeout=(deadline - loop.time()) * timeout_share,
            )
        except asyncio.TimeoutError:
            logger.warning(f"[{symbol}] Long Call 合約報價逾時 (live={force_live})")
            continue
        if answered:
            return mark
    return None


async def _quote_mark(
    symbol: str,
    expiry: date,
    strike: float,
    entry_premium: Optional[float],
    force_live: bool,
) -> tuple[bool, Optional[float]]:
    """回傳（是否取得報價, 現值）；例外或 MISSING 視為未取得。"""
    try:
        quote = await get_option_chain_quote(
            symbol, expiry.isoformat(), strike, "call", force_live=force_live
        )
        source = quote.get("source")
        bid = _finite(quote.get("bid"))
        ask = _positive(quote.get("ask"))
        mid = _positive(quote.get("mid"))
    except Exception as exc:
        logger.warning(f"[{symbol}] Long Call 合約報價讀取失敗: {exc}")
        return False, None
    if source == "MISSING":
        return False, None
    if source == "MID":
        # 買賣價交叉屬報價異常，兩邊都不可信
        if bid is None or ask is None or ask < bid:
            return True, None
        return True, mid
    pnl = premium_pnl_pct(entry_premium, ask)
    if pnl is not None and pnl <= LONG_CALL_HARD_STOP_PCT:
        return True, ask
    return True, None


# ── 持倉分組 ─────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class LongCallPosition:
    """同一使用者同一合約合併後的 Long Call；entry_premium 為口數加權平均。"""

    user_id: int
    symbol: str
    expiry: date
    strike: float
    contracts: int
    entry_premium: float


@dataclass(frozen=True)
class LongCallBook:
    """單一使用者的 Long Call 帳。

    total_premium_usd／contract_count 為 None 代表有列無法解析、總額未知；
    此時 positions 只含可解析者，不可視為完整清單；unparsed_rows 非空時
    short_call_symbols 同樣可能不完整，查不到標的不代表沒有賣出 Call。
    """

    positions: tuple[LongCallPosition, ...]
    short_call_symbols: frozenset[str]
    unparsed_rows: tuple[object, ...]
    total_premium_usd: Optional[float]
    contract_count: Optional[int]


@dataclass(frozen=True)
class LongCallGrouping:
    """books 以 user_id 分組；orphan_rows 是連使用者都無法辨識的列。

    orphan_rows 非空時，所有使用者的總額與檔數皆為 None。只有在 orphan_rows 為空
    時，books 沒有某位使用者才代表他沒有相關部位。
    """

    books: dict[int, LongCallBook]
    orphan_rows: tuple[object, ...]


class _Lot(NamedTuple):
    symbol: str
    expiry: date
    strike: float
    contracts: int
    entry_premium: float


def _parse_expiry(value: object) -> Optional[date]:
    if not isinstance(value, str):
        return None
    try:
        # 與 /add_trade 的輸入驗證同格式：接受未補零的月、日（如 2027-1-5）
        return datetime.strptime(value.strip(), "%Y-%m-%d").date()
    except ValueError:
        return None


def _classify_row(row: Mapping[str, Any]) -> tuple[str, Optional[_Lot], str]:
    """回傳 (類別, 長倉, 標的)；類別為 LONG／SHORT／IGNORE／BAD。"""
    opt_type = str(row.get("opt_type") or "").strip().upper()
    if opt_type in _PUT_TYPES:
        return "IGNORE", None, ""
    symbol = str(row.get("symbol") or "").strip().upper()
    quantity = _finite(row.get("quantity"))
    if opt_type not in _CALL_TYPES or not symbol:
        return "BAD", None, symbol
    if quantity is None or not quantity.is_integer():
        return "BAD", None, symbol
    # 賣出 Call 不分類別一律列出（平掉長倉可能留下裸賣部位）
    if quantity < 0:
        return "SHORT", None, symbol
    category = str(row.get("category") or "").strip().upper()
    if quantity == 0 or category == _CATEGORY_HEDGE:
        return "IGNORE", None, symbol
    strike = _positive(row.get("strike"))
    premium = _positive(row.get("entry_price"))
    expiry = _parse_expiry(row.get("expiry"))
    if strike is None or premium is None or expiry is None:
        return "BAD", None, symbol
    return "LONG", _Lot(symbol, expiry, strike, int(quantity), premium), symbol


def _build_book(
    user_id: int,
    lots: list[_Lot],
    shorts: set[str],
    bad: list[object],
    totals_known: bool,
) -> LongCallBook:
    merged: dict[tuple[str, date, float], tuple[int, float]] = {}
    for lot in lots:
        key = (lot.symbol, lot.expiry, round(lot.strike, 4))
        contracts, cost = merged.get(key, (0, 0.0))
        merged[key] = (
            contracts + lot.contracts,
            cost + lot.entry_premium * lot.contracts,
        )
    positions = tuple(
        LongCallPosition(user_id, symbol, expiry, strike, n, cost / n)
        for (symbol, expiry, strike), (n, cost) in sorted(merged.items())
    )
    known = totals_known and not bad
    total = sum(cost for _, cost in merged.values()) * _SHARES_PER_CONTRACT
    return LongCallBook(
        positions=positions,
        short_call_symbols=frozenset(shorts),
        unparsed_rows=tuple(bad),
        total_premium_usd=total if known else None,
        contract_count=len(positions) if known else None,
    )


def group_long_calls(rows: Iterable[object]) -> LongCallGrouping:
    """依使用者與合約彙整 Long Call。

    rows 由呼叫端讀取（讀取失敗應在呼叫端拋出）；迭代中的例外原樣向外拋。
    """
    lots: dict[int, list[_Lot]] = {}
    shorts: dict[int, set[str]] = {}
    bad: dict[int, list[object]] = {}
    users: set[int] = set()
    orphans: list[object] = []
    for row in rows:
        user_id = row.get("user_id") if isinstance(row, Mapping) else None
        if (
            not isinstance(row, Mapping)
            or not isinstance(user_id, int)
            or isinstance(user_id, bool)
        ):
            orphans.append(row)
            continue
        kind, lot, symbol = _classify_row(row)
        if kind == "IGNORE":
            continue
        users.add(user_id)
        if lot is not None:
            lots.setdefault(user_id, []).append(lot)
        elif kind == "SHORT":
            shorts.setdefault(user_id, set()).add(symbol)
        else:
            bad.setdefault(user_id, []).append(row)
    books = {
        uid: _build_book(
            uid,
            lots.get(uid, []),
            shorts.get(uid, set()),
            bad.get(uid, []),
            not orphans,
        )
        for uid in sorted(users)
    }
    return LongCallGrouping(books=books, orphan_rows=tuple(orphans))


# ── 失效線 ───────────────────────────────────────────────────────────────
def resolve_invalidation(
    flip: object, structure: object, spot: object
) -> tuple[Optional[float], Optional[InvalidationSource]]:
    """失效線與來源：低於現價的 Gamma Flip 優先，其次低於現價的結構支撐。"""
    price = _positive(spot)
    if price is None:
        return None, None
    flip_line = _positive(flip)
    if flip_line is not None and flip_line < price:
        return flip_line, "FLIP"
    structure_line = _positive(structure)
    if structure_line is not None and structure_line < price:
        return structure_line, "STRUCTURE"
    return None, None
