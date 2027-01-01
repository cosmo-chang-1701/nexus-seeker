"""盤中背景掃描排程註冊表：所有盤中排程開關與 `/settings` UI 的單一真實來源。

本模組刻意只依賴 Python 標準函式庫（比照 `database/notification_channels.py`），
可被 `database` / `services` / `cogs` 任一層匯入而不產生循環相依。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

IntradayScannerKey = Literal[
    "market_macro_ddp",
    "intraday_watchlist_pipeline",
    "portfolio_risk_monitor",
    "push_engine",
    "cc_close_scheduler",
    "minus3x_live_scheduler",
    "order_telemetry",
    "vtr_monitor",
    "hedge_monitor",
    "wti_oil_monitor",
]


@dataclass(frozen=True)
class IntradayScannerMeta:
    """單一盤中背景掃描排程的中繼資料定義。"""

    key: IntradayScannerKey
    label: str
    description: str
    schedule: str
    default: bool = True
    uses_edge: bool = False


INTRADAY_SCANNERS: tuple[IntradayScannerMeta, ...] = (
    IntradayScannerMeta(
        key="market_macro_ddp",
        label="🕒 15分大盤總經與 DDP 掃描",
        description="掃描大盤結構、總經指標與戴維斯雙擊 (DDP) 訊號",
        schedule="每 15 分鐘",
        default=True,
        uses_edge=True,
    ),
    IntradayScannerMeta(
        key="intraday_watchlist_pipeline",
        label="🔬 30分自選深度掃描與牆突破",
        description="執行自選股期權結構深度掃描與 Gamma 牆突破偵測",
        schedule="每 30 分鐘",
        default=True,
        uses_edge=True,
    ),
    IntradayScannerMeta(
        key="portfolio_risk_monitor",
        label="🛡️ 15分持倉風控與動態轉倉",
        description="巡檢持倉希臘字母、保證金防禦與動態轉倉指令",
        schedule="每 15 分鐘",
        default=True,
        uses_edge=True,
    ),
    IntradayScannerMeta(
        key="push_engine",
        label="🎯 5分推播引擎 (Tier 1／第 0 段探針／RS 龍頭零股／通道 4、持倉、CC 賣出)",
        description="評估 Tier 1／第 0 段探針／RS 龍頭零股／通道 4 買賣點、持倉監控與 Covered Call 賣出訊號",
        schedule="每 5 分鐘",
        default=True,
        uses_edge=True,
    ),
    IntradayScannerMeta(
        key="cc_close_scheduler",
        label="✂️ Covered Call 平倉排程 (每分鐘)",
        description="監控到期或觸及停利目標之 Covered Call 平倉時機",
        schedule="每 1 分鐘",
        default=True,
        uses_edge=False,
    ),
    IntradayScannerMeta(
        key="minus3x_live_scheduler",
        label="🚨 −3x 反向 ETF 清倉排程 (每分鐘)",
        description="追蹤 −3x 反向槓桿 ETF 強制清倉排程與執行提醒",
        schedule="每 1 分鐘",
        default=True,
        uses_edge=False,
    ),
    IntradayScannerMeta(
        key="order_telemetry",
        label="🌌 30分掛單遙測對齊",
        description="比對待成交掛單與即時結構支撐／壓力位階",
        schedule="每 30 分鐘",
        default=True,
        uses_edge=False,
    ),
    IntradayScannerMeta(
        key="vtr_monitor",
        label="👻 30分虛擬交易室 (VTR) 巡檢",
        description="巡檢虛擬交易室模擬部位損益與出場觸發條件",
        schedule="每 30 分鐘",
        default=True,
        uses_edge=False,
    ),
    IntradayScannerMeta(
        key="hedge_monitor",
        label="🦇 5分 VIX 急升自動對沖監控",
        description="偵測 VIX 恐慌急升並即時計算 SPY 對沖股數建議",
        schedule="每 5 分鐘",
        default=True,
        uses_edge=False,
    ),
    IntradayScannerMeta(
        key="wti_oil_monitor",
        label="🛢️ 30分 WTI 原油價格監控",
        description="追蹤 WTI 原油即時報價與使用者設定之價格閾值警報",
        schedule="每 30 分鐘",
        default=True,
        uses_edge=False,
    ),
)

INTRADAY_SCANNERS_BY_KEY: dict[str, IntradayScannerMeta] = {
    scanner.key: scanner for scanner in INTRADAY_SCANNERS
}

ALL_INTRADAY_SCANNER_KEYS: tuple[IntradayScannerKey, ...] = tuple(
    scanner.key for scanner in INTRADAY_SCANNERS
)

DEFAULT_INTRADAY_SCANNER_SETTINGS: dict[str, bool] = {
    scanner.key: scanner.default for scanner in INTRADAY_SCANNERS
}

EDGE_DEPENDENT_SCANNER_KEYS: frozenset[IntradayScannerKey] = frozenset(
    scanner.key for scanner in INTRADAY_SCANNERS if scanner.uses_edge
)
