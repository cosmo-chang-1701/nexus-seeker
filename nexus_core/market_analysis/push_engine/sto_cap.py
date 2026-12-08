"""STO 買權物理封頂（Call Physical Cap）的 DTE 三分桶與兩階段驗證狀態機。

葉節點純函式模組：不做 I/O、不讀資料庫、不呼叫 `datetime.now()`、不匯入 `discord`。
狀態規則：
- 0 <= DTE <= 2：`WEEKLY_PIN_NOISE`（短週期釘住雜訊，週五收盤自動解鎖）。
- 3 <= DTE <= 4：`INTRAWEEK_PRESSURE`（週內壓力參考，非中線硬封頂，週五收盤自動解鎖）。
- DTE >= 5：`MIDTERM_TWO_STAGE`（兩階段驗證：盤中暫定警示 → 盤後確認是否仍為 STO
  → 次日開盤前 OI 增量確認，兩段皆通過才升級為 `CONFIRMED_HARD_CAP`）。
"""

from __future__ import annotations

import math
import numbers
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal, Optional

STO_WEEKLY_PIN_MAX_DTE: int = 2
STO_INTRAWEEK_MIN_DTE: int = 3
STO_INTRAWEEK_MAX_DTE: int = 4
STO_MIDTERM_MIN_DTE: int = 5
STO_CAP_MIN_OI_DELTA: int = 500
STO_CAP_MIN_OI_RATIO: float = 0.25

_EPS: float = 1e-9

StoDteBucket = Literal[
    "WEEKLY_PIN_NOISE",
    "INTRAWEEK_PRESSURE",
    "MIDTERM_TWO_STAGE",
]

StoCapStatus = Literal[
    "WEEKLY_PIN_NOISE",
    "INTRAWEEK_PRESSURE",
    "PROVISIONAL_CAP_WARNING",
    "PENDING_NEXT_DAY_OI",
    "CONFIRMED_HARD_CAP",
    "CLEARED",
]


@dataclass(frozen=True)
class StoCapRecord:
    """STO 物理封頂候選與兩階段驗證狀態紀錄。"""

    symbol: str
    expiry: str
    strike: float
    detected_trade_date: str
    dte_at_detection: int
    dte_bucket: StoDteBucket
    status: StoCapStatus
    sto_volume: int
    prev_day_oi: int
    opt_type: str = "CALL"
    post_market_is_sto: Optional[bool] = None
    next_day_oi: Optional[int] = None
    oi_delta: Optional[int] = None
    confirmed_trade_date: Optional[str] = None
    reason: str = ""

    @property
    def is_hard_cap(self) -> bool:
        """僅在兩階段（盤後 STO + 次日 OI 增量）皆通過後才構成硬封頂阻擋。"""
        return self.status == "CONFIRMED_HARD_CAP"

    @property
    def is_auto_unlock_friday(self) -> bool:
        """短週期（DTE <= 4）於週五收盤自動解鎖。"""
        return self.status in ("WEEKLY_PIN_NOISE", "INTRAWEEK_PRESSURE")


def classify_sto_dte_bucket(dte: int) -> StoDteBucket:
    """將非負 DTE 無縫切分為三個桶（<=2 / 3–4 / >=5）；負數或布林值 fail-closed 拋錯。"""
    if isinstance(dte, bool) or dte < 0:
        raise ValueError(f"DTE 必須為非負整數，收到: {dte!r}")
    if dte <= STO_WEEKLY_PIN_MAX_DTE:
        return "WEEKLY_PIN_NOISE"
    if dte <= STO_INTRAWEEK_MAX_DTE:
        return "INTRAWEEK_PRESSURE"
    return "MIDTERM_TWO_STAGE"


def is_weekly_pin_noise_sto(item: Mapping[str, Any]) -> bool:
    """判定 UOA／封頂字典項目是否屬 DTE <= 2 的週選釘住雜訊（WEEKLY_PIN_NOISE）。"""
    if item.get("sto_dte_bucket") == "WEEKLY_PIN_NOISE":
        return True
    dte = item.get("dte")
    if dte is not None and not isinstance(dte, bool) and isinstance(dte, numbers.Real):
        dte_num = float(dte)
        if (
            math.isfinite(dte_num)
            and 0 <= dte_num
            and int(dte_num) <= STO_WEEKLY_PIN_MAX_DTE
        ):
            return True
    return False


def create_intraday_sto_cap(
    symbol: str,
    expiry: str,
    strike: float,
    dte: int,
    sto_volume: int,
    prev_day_oi: int,
    detected_trade_date: str,
    *,
    opt_type: str = "CALL",
) -> StoCapRecord:
    """建立盤中初檢 STO 封頂紀錄；DTE >= 5 一律先列為暫定警示（永不直接阻擋進場）。"""
    clean_symbol = symbol.strip().upper()
    if not clean_symbol:
        raise ValueError("標的代號不可為空")
    clean_expiry = expiry.strip()
    if not clean_expiry:
        raise ValueError("到期日不可為空")
    if not math.isfinite(strike) or strike <= 0:
        raise ValueError(f"履約價必須為正有限數值，收到: {strike!r}")
    if isinstance(sto_volume, bool) or sto_volume < 0:
        raise ValueError(f"STO 成交量不可為負數，收到: {sto_volume!r}")
    if isinstance(prev_day_oi, bool) or prev_day_oi < 0:
        raise ValueError(f"前一日 OI 不可為負數，收到: {prev_day_oi!r}")
    clean_date = detected_trade_date.strip()
    if not clean_date:
        raise ValueError("偵測交易日不可為空")

    bucket = classify_sto_dte_bucket(dte)
    if bucket == "WEEKLY_PIN_NOISE":
        status: StoCapStatus = "WEEKLY_PIN_NOISE"
        reason = "DTE 0–2 屬週選釘住雜訊，不構成中線封頂且週五收盤自動解鎖"
    elif bucket == "INTRAWEEK_PRESSURE":
        status = "INTRAWEEK_PRESSURE"
        reason = "DTE 3–4 屬週內短壓參考，不構成中線硬封頂且週五收盤自動解鎖"
    else:
        status = "PROVISIONAL_CAP_WARNING"
        reason = "DTE >= 5 盤中暫定封頂警示，待盤後方向與次日 OI 兩階段驗證"

    return StoCapRecord(
        symbol=clean_symbol,
        expiry=clean_expiry,
        strike=float(strike),
        detected_trade_date=clean_date,
        dte_at_detection=dte,
        dte_bucket=bucket,
        status=status,
        sto_volume=sto_volume,
        prev_day_oi=prev_day_oi,
        opt_type=opt_type.strip().upper() or "CALL",
        reason=reason,
    )


def review_sto_cap_post_market(
    record: StoCapRecord,
    *,
    post_market_is_sto: Optional[bool],
) -> StoCapRecord:
    """階段 2a（盤後 16:15 ET 掃描）：檢驗當日收盤後方向是否仍為 STO。

    - 若目前非 `PROVISIONAL_CAP_WARNING`，原樣回傳（短週期或已定案紀錄不受影響）。
    - `post_market_is_sto is False`（反轉為 BTO）：轉為 `CLEARED` 解除警示。
    - `post_market_is_sto is True`：轉為 `PENDING_NEXT_DAY_OI` 等待次日 OI 驗證。
    - `post_market_is_sto is None`：資料缺失維持 `PROVISIONAL_CAP_WARNING`（不升級阻擋）。
    """
    if record.status != "PROVISIONAL_CAP_WARNING":
        return record
    if post_market_is_sto is None:
        return replace(
            record,
            post_market_is_sto=None,
            reason="盤後方向資料缺失，維持暫定警示（不升級為硬封頂）",
        )
    if post_market_is_sto is False:
        return replace(
            record,
            status="CLEARED",
            post_market_is_sto=False,
            reason="盤後方向反轉為 BTO，解除暫定封頂警示",
        )
    return replace(
        record,
        status="PENDING_NEXT_DAY_OI",
        post_market_is_sto=True,
        reason="盤後仍維持 STO，進入次日開盤前 OI 增量驗證",
    )


def verify_sto_cap_next_day_oi(
    record: StoCapRecord,
    *,
    next_day_oi: Optional[int],
    confirmed_trade_date: Optional[str] = None,
    min_oi_delta: int = STO_CAP_MIN_OI_DELTA,
    min_oi_ratio: float = STO_CAP_MIN_OI_RATIO,
) -> StoCapRecord:
    """階段 2b（次日開盤前 OI 驗證）：僅在盤後維持 STO 且 OI 增量達標時升級為硬封頂。"""
    if isinstance(min_oi_delta, bool) or min_oi_delta < 0:
        raise ValueError(f"min_oi_delta 必須為非負整數，收到: {min_oi_delta!r}")
    if (
        isinstance(min_oi_ratio, bool)
        or not math.isfinite(min_oi_ratio)
        or min_oi_ratio < 0
    ):
        raise ValueError(f"min_oi_ratio 必須為非負有限數值，收到: {min_oi_ratio!r}")
    if next_day_oi is not None and (isinstance(next_day_oi, bool) or next_day_oi < 0):
        raise ValueError(f"next_day_oi 不可為負數，收到: {next_day_oi!r}")

    if record.dte_bucket != "MIDTERM_TWO_STAGE" or record.status in (
        "WEEKLY_PIN_NOISE",
        "INTRAWEEK_PRESSURE",
        "CONFIRMED_HARD_CAP",
        "CLEARED",
    ):
        return record

    if record.post_market_is_sto is not True:
        delta_val = None if next_day_oi is None else next_day_oi - record.prev_day_oi
        return replace(
            record,
            status="CLEARED",
            next_day_oi=next_day_oi,
            oi_delta=delta_val,
            confirmed_trade_date=None,
            reason="盤後未確認為 STO，次日不升級為硬封頂並予以解除",
        )

    if next_day_oi is None:
        return replace(
            record,
            status="CLEARED",
            next_day_oi=None,
            oi_delta=None,
            confirmed_trade_date=None,
            reason="次日開盤前 OI 缺失，未能確認實質增倉而解除封頂",
        )

    oi_delta = next_day_oi - record.prev_day_oi
    required_delta = max(float(min_oi_delta), min_oi_ratio * float(record.sto_volume))
    if float(oi_delta) + _EPS >= required_delta:
        return replace(
            record,
            status="CONFIRMED_HARD_CAP",
            next_day_oi=next_day_oi,
            oi_delta=oi_delta,
            confirmed_trade_date=confirmed_trade_date,
            reason=(
                f"盤後維持 STO 且次日 OI 增量 {oi_delta:+d} 達門檻 "
                f"{required_delta:.0f}，升級為確認硬封頂"
            ),
        )

    return replace(
        record,
        status="CLEARED",
        next_day_oi=next_day_oi,
        oi_delta=oi_delta,
        confirmed_trade_date=None,
        reason=(
            f"次日 OI 增量 {oi_delta:+d} 未達實質增倉門檻 "
            f"{required_delta:.0f}（多為平倉或當沖換手），解除封頂"
        ),
    )


def unlock_if_friday_close(
    record: StoCapRecord,
    *,
    is_friday_close: bool,
) -> StoCapRecord:
    """週五收盤自動解鎖短週期（DTE <= 4）紀錄；保留 DTE >= 5 紀錄。"""
    if not is_friday_close or not record.is_auto_unlock_friday:
        return record
    return replace(
        record,
        status="CLEARED",
        reason="週五收盤自動解鎖短週期（DTE <= 4）STO 壓制",
    )


def effective_confirmed_sto_cap(
    records: Sequence[StoCapRecord],
    spot: float,
) -> Optional[StoCapRecord]:
    """回傳現價上方最低履約價的 `CONFIRMED_HARD_CAP`；無有效硬封頂或現價無效時回 None。"""
    if not math.isfinite(spot) or spot <= 0:
        return None
    candidates = [
        r
        for r in records
        if r.is_hard_cap and math.isfinite(r.strike) and r.strike > spot
    ]
    if not candidates:
        return None
    return min(candidates, key=lambda r: (r.strike, r.expiry))
