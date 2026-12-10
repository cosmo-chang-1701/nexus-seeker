from typing import Any
import os
import math
from typing import List, Literal, TypedDict, Optional
from dotenv import load_dotenv

# 載入 .env 檔案（若非正式環境）
if os.getenv("NEXUS_ENV") != "production":
    load_dotenv()


class VixTier(TypedDict):
    name: str
    vix_floor: float
    vix_ceil: float
    allow_signal: bool
    sto_delta_cap: float
    sizing_multiplier: float
    # 方向性做空 (Long Put / Bear Call Spread / 空頭現貨) 專用倉位乘數。
    # 賣方係數 (sizing_multiplier) 隨 VIX 單調遞增到 2.0，因為高隱波是賣方的
    # 權利金溢價來源；但對追空而言，VIX 極端區是投降賣壓與政策干預引發暴力
    # 軋空的區域。故做空採「保守倒 U 形」：中段 (18–30) 最大 1.0，兩端收斂，
    # VIX >= 35 直接為 0 (禁止新開空單)。上限 1.0，校準前不放大。
    short_sizing_multiplier: float
    kelly_fraction_override: Optional[float]
    vtr_entry_allowed: bool
    emoji: str
    color_hex: int


def get_env_or_secret(key: Any, default: Any = None):  # type: ignore
    """取得環境變數，若不存在則嘗試從 Docker Secret 讀取。"""
    value = os.getenv(key)
    if value:
        return value

    # 嘗試從 Docker Secret 讀取 (/run/secrets/<key>)
    secret_path = f"/run/secrets/{key}"
    if os.path.exists(secret_path):
        try:
            with open(secret_path, "r") as f:
                return f.read().strip()
        except Exception:
            pass

    return default


DISCORD_TOKEN = get_env_or_secret("DISCORD_TOKEN")
_raw_admin_id = get_env_or_secret("DISCORD_ADMIN_USER_ID", 0)
try:
    DISCORD_ADMIN_USER_ID = int(_raw_admin_id)
except ValueError:
    DISCORD_ADMIN_USER_ID = 0
LOG_LEVEL = get_env_or_secret("LOG_LEVEL", "WARNING").upper()

# 系統與模型參數
RISK_FREE_RATE = 0.042
DB_NAME = get_env_or_secret("NEXUS_DB_NAME", "data/nexus_data.db")
LLM_API_BASE = get_env_or_secret("LLM_API_BASE", None)
LLM_MODEL_NAME = get_env_or_secret("LLM_MODEL_NAME", None)
API_KEY = get_env_or_secret("API_KEY", None)
TUNNEL_URL = get_env_or_secret("TUNNEL_URL", "")
# edge 存取驗證：X-Edge-Token 標頭值，須與 edge 的 EDGE_API_TOKEN 相同（空字串＝不帶）
EDGE_API_TOKEN = get_env_or_secret("EDGE_API_TOKEN", "")
# Cloudflare Access 服務權杖（選填；兩者皆有值才會帶標頭）
CF_ACCESS_CLIENT_ID = get_env_or_secret("CF_ACCESS_CLIENT_ID", "")
CF_ACCESS_CLIENT_SECRET = get_env_or_secret("CF_ACCESS_CLIENT_SECRET", "")
FINNHUB_API_KEY = get_env_or_secret("FINNHUB_API_KEY", "")

# 記憶體與 Swap 緊急警報門檻 (百分比)
try:
    MEMORY_ALERT_THRESHOLD = float(get_env_or_secret("MEMORY_ALERT_THRESHOLD", 90.0))
except (ValueError, TypeError):
    MEMORY_ALERT_THRESHOLD = 90.0

try:
    MEMORY_SWAP_ALERT_THRESHOLD = float(
        get_env_or_secret("MEMORY_SWAP_ALERT_THRESHOLD", 50.0)
    )
except (ValueError, TypeError):
    MEMORY_SWAP_ALERT_THRESHOLD = 50.0

try:
    MEMORY_SWAP_CRITICAL_THRESHOLD = float(
        get_env_or_secret("MEMORY_SWAP_CRITICAL_THRESHOLD", 80.0)
    )
except (ValueError, TypeError):
    MEMORY_SWAP_CRITICAL_THRESHOLD = 80.0

# 動態轉倉引擎：真實期權持倉併入 15 分鐘評估迴圈 (Feature Flag)
# 預設關閉，避免 OPTIONS 快速通道/流動性警告等「首次真正被生產環境觸發」的
# 分支在未經觀察期前意外對使用者發送大量清倉指令。開啟後預設仍為 dry-run
# (派發時只寫 log、去重鍵與 rollover_audit_log 稽核列、不推播)，須另外關閉
# OPTIONS_ROLLOVER_DRY_RUN 才會實際發送 DM。
ENABLE_OPTIONS_ROLLOVER_INGESTION = (
    get_env_or_secret("ENABLE_OPTIONS_ROLLOVER_INGESTION", "false").lower() == "true"
)
OPTIONS_ROLLOVER_DRY_RUN = (
    get_env_or_secret("OPTIONS_ROLLOVER_DRY_RUN", "true").lower() == "true"
)
# 下方 SHORT_ENTRY／PYRAMID_ADD／REGIME_III_B／REGIME_HEDGE_TIER1 四個乾跑旗標
# （不含夾在其間的 SQUEEZE_ENTRY_DRY_RUN，它只管自選標的進場顧問），以及上方的
# OPTIONS_ROLLOVER_DRY_RUN，在 cogs/trading/portfolio_monitor.py 派發迴圈攔下的
# 指令，只要通知頻道開啟且通過去重，仍照常寫入當日去重鍵與 rollover_audit_log
# 稽核列（頻道關閉者在去重前就略過、不寫入），其 delivery_status 欄記為 DRY_RUN；
# /rollover_history 一併列出並標示「乾跑」（沒有此欄值的舊列標示「未知」）。
# 去重鍵照寫，因此同日把乾跑旗標改為 false（需重啟）後，不會補發當天已攔下的
# 同一則指令。
# SHORT_ENTRY 做空進場訊號 dry-run (預設開啟)：派發迴圈對 SHORT_ENTRY 指令不推播
# DM，只寫 log、去重鍵與 rollover_audit_log 稽核列；自選標的進場顧問的做空推播
# 同樣攔下，該路徑只寫 log 與前向紀錄，不寫稽核表也不寫去重旗標。做空進場的倉位
# 與 VIX 係數皆未經回測校準，觀察稽核紀錄的觸發分佈合理後再關閉。
SHORT_ENTRY_DRY_RUN = get_env_or_secret("SHORT_ENTRY_DRY_RUN", "true").lower() == "true"
# PYRAMID_ADD 順勢加碼 dry-run (預設開啟)：只寫入稽核軌跡、不推播 DM。加碼
# 倉位模型與 VIX 乘數皆未經回測校準，累積至少 20 個獨立加碼事件並依
# docs/architecture/05 §5.8 F 檢視後，才由人工決定翻轉。注意本情境的前向
# 資料在 rollover_audit_log，不在 forward-report 的 regime_evaluation_log。
PYRAMID_ADD_DRY_RUN = get_env_or_secret("PYRAMID_ADD_DRY_RUN", "true").lower() == "true"
# 多時間框架擠壓進場 dry-run (預設開啟)：判定與前向紀錄 (regime_evaluation_log
# evaluator=ENTRY_SQUEEZE) 照常進行，但不推播進場 DM。等級門檻與部位比例皆未經
# 回測校準，依 docs/architecture/05 的翻轉準則檢視前向樣本後才由人工決定翻轉。
SQUEEZE_ENTRY_DRY_RUN = (
    get_env_or_secret("SQUEEZE_ENTRY_DRY_RUN", "true").lower() == "true"
)
# Regime III-B 趨勢延續進場路徑 dry-run (預設開啟)：由 III-B 確認的機會成本轉倉／
# 核心資金部署指令只寫稽核軌跡、不推播 DM。本路徑刻意放寬右側條件一與條件四，
# 必然提高交易頻率與摩擦成本，依 docs/architecture/05 §5.8 的不對稱原則，
# 「放寬門檻」一律需要前向紀錄背書才能翻轉為 false。
REGIME_III_B_DRY_RUN = (
    get_env_or_secret("REGIME_III_B_DRY_RUN", "true").lower() == "true"
)
# 兩級體制避險第一級 dry-run (預設開啟)：第一級（NORMAL 盤 PSQ 局部對沖）未經
# 回測，先乾跑只寫去重鍵、log 與 rollover_audit_log 稽核列、不推播 DM，累積前向
# 紀錄後由人工決定翻轉。第二級（大盤危機）不受此旗標影響，照常推播。
REGIME_HEDGE_TIER1_DRY_RUN = (
    get_env_or_secret("REGIME_HEDGE_TIER1_DRY_RUN", "true").lower() == "true"
)

# 推播引擎 v2.2 乾跑日誌開關 (預設關閉)：開啟後由 cogs/trading/push_engine_dry_run.py
# 每 5 分鐘輪詢體制路由與 STOP 觸價，並在 09:55／10:00／尾盤／收盤後 15 分等節點
# 評估 −3x 清倉與排程動作，決策連同卡片內容只寫入 push_engine_dry_run_log。
# 本旗標只控制「是否記錄」：刻意沒有任何旗標能啟用私訊推播，此 Cog 永遠不發送訊息。
# 需讀取真實持倉，請先確認 v100 遷移已套用再開啟。
PUSH_ENGINE_DRY_RUN_LOG_ENABLED = (
    get_env_or_secret("PUSH_ENGINE_DRY_RUN_LOG_ENABLED", "false").lower() == "true"
)

# 推播引擎 v2.2 實推雙旗標 (預設皆關閉、fail-closed)：兩者「同時」為 true 才會啟用
# −3x 清倉的實際推播（cogs/trading/minus3x_live_scheduler.py：尾盤／盤後決策 →
# 次一交易日 09:55 提醒與 10:00 執行卡），且啟用期間舊版動態轉倉引擎的 EXIT_MINUS3X
# 卡片不再推送（以推播引擎為準，避免同一個 −3x 出場訊號重複推送）。
# 其餘推播引擎家族仍只乾跑。
# 緊急關閉：部署時旗標值會寫進 swarm 服務規格（deploy.yml 的 --env-add／--env），
# 單純重啟容器不會改變它。正確做法是二擇一（兩個旗標任一關閉即可，無須重建映像）：
#   1. 把 GitHub Variable（PUSH_ENGINE_LIVE_MINUS3X_ENABLED 或 PUSH_ENGINE_LIVE_ENABLED）
#      設為 false 後重新部署；
#   2. 在主機直接執行 docker service update --env-add PUSH_ENGINE_LIVE_MINUS3X_ENABLED=false
#      <服務名稱>（總閘門同理：--env-add PUSH_ENGINE_LIVE_ENABLED=false），服務會以新值重建任務。
PUSH_ENGINE_LIVE_ENABLED = (
    get_env_or_secret("PUSH_ENGINE_LIVE_ENABLED", "false").lower() == "true"
)
PUSH_ENGINE_LIVE_MINUS3X_ENABLED = (
    get_env_or_secret("PUSH_ENGINE_LIVE_MINUS3X_ENABLED", "false").lower() == "true"
)


def minus3x_live_enabled() -> bool:
    """−3x 清倉實推是否啟用：兩個旗標都必須嚴格為 True（每次呼叫即時讀取）。"""
    return PUSH_ENGINE_LIVE_ENABLED is True and PUSH_ENGINE_LIVE_MINUS3X_ENABLED is True


# 體制參數組自動切換 (基準／擴張) 的全域旗標，預設關閉；關閉時一律使用基準版參數
# (market_analysis/regime_profile.py)。
# 緊急關閉：部署時旗標值會寫進 swarm 服務規格（deploy.yml 的 --env-add／--env），
# 單純重啟容器不會改變它。正確做法是二擇一（無須重建映像）：
#   1. 把 GitHub Variable REGIME_PROFILE_AUTO_SWITCH_ENABLED 設為 false 後重新部署；
#   2. 在主機直接執行 docker service update
#      --env-add REGIME_PROFILE_AUTO_SWITCH_ENABLED=false <服務名稱>。
REGIME_PROFILE_AUTO_SWITCH_ENABLED = (
    get_env_or_secret("REGIME_PROFILE_AUTO_SWITCH_ENABLED", "false").lower() == "true"
)


def regime_profile_auto_switch_enabled() -> bool:
    """體制參數組自動切換是否啟用：旗標必須嚴格為 True（每次呼叫即時讀取）。"""
    return REGIME_PROFILE_AUTO_SWITCH_ENABLED is True


# GEX 牆突破／跌破推播開關 (預設開啟)：只關閉推播，錨點與事件的資料蒐集照常進行。
WALL_BREAK_ALERT_ENABLED = (
    get_env_or_secret("WALL_BREAK_ALERT_ENABLED", "true").lower() == "true"
)

# GEX 牆突破快速偵測開關 (預設開啟)：與 15m K 收盤對齊 (:03/:18/:33/:48 ET) 的
# 輕量路徑，獨立於深度心跳；關閉後仍由 :10/:40 深度心跳偵測，判定門檻不變。
WALL_BREAK_FAST_PASS_ENABLED = (
    get_env_or_secret("WALL_BREAK_FAST_PASS_ENABLED", "true").lower() == "true"
)

# 基本面分析管線 (Fundamental Event Pipeline) 核心開關與前向乾跑標記
ENABLE_FUNDAMENTAL_PIPELINE_LOG = (
    get_env_or_secret("ENABLE_FUNDAMENTAL_PIPELINE_LOG", "true").lower() == "true"
)
FUNDAMENTAL_PIPELINE_DRY_RUN = (
    get_env_or_secret("FUNDAMENTAL_PIPELINE_DRY_RUN", "true").lower() == "true"
)
SEC_USER_AGENT = get_env_or_secret("SEC_USER_AGENT", "")
# SEC EDGAR 每秒請求上限（官方上限 10 req/s，預設 8 保留安全餘量）；全 process 共用
# rate_gate 的 sec 閘門，不論建構幾個 SecEdgarClient 實例。
try:
    SEC_LIMITER_MAX_RATE = max(
        1, int(float(get_env_or_secret("SEC_LIMITER_MAX_RATE", 8)))
    )
except (ValueError, TypeError):
    SEC_LIMITER_MAX_RATE = 8
try:
    FUNDAMENTAL_UNIVERSE_MAX_SYMBOLS = int(
        get_env_or_secret("FUNDAMENTAL_UNIVERSE_MAX_SYMBOLS", 80)
    )
except (ValueError, TypeError):
    FUNDAMENTAL_UNIVERSE_MAX_SYMBOLS = 80

# 自選標的進場顧問 dry-run (預設開啟)：只寫 log 與前向紀錄、不推播 DM。
# 觸發頻率未經觀察，依 docs/architecture/05 §5.8 的不對稱原則，
# 「新增推播路徑」一律需要一週觀察期才能翻轉為 false。乾跑期間**不寫**去重旗標，
# 否則正式開啟當天所有標的都已被當日旗標鎖住。
WATCHLIST_ADVISOR_DRY_RUN = (
    get_env_or_secret("WATCHLIST_ADVISOR_DRY_RUN", "true").lower() == "true"
)
# Regime 分類、進場判定與出場分層訊號紀錄的前向蒐集
# (market_analysis/evaluation_recorder.py)。GEX 相關門檻無法回測，這是唯一的校準
# 資料來源，預設開啟 (~260 列/日)。
ENABLE_REGIME_EVALUATION_LOG = (
    get_env_or_secret("ENABLE_REGIME_EVALUATION_LOG", "true").lower() == "true"
)

# notify() 回報已入列（不保證佇列寫入成功或 Discord 送達）的可行動通知之前向蒐集
# (services/notification_dispatch_recorder.py)，只在 leader 實例記錄。
# 評估各通知頻道「照做 vs 持有」對 Sortino / MDD / CVaR 的影響的唯一資料來源。
ENABLE_NOTIFICATION_DISPATCH_LOG = (
    get_env_or_secret("ENABLE_NOTIFICATION_DISPATCH_LOG", "true").lower() == "true"
)

# ---------------------------------------------------------------------------
# Alpaca 即時 1 分 K 串流 (services/alpaca_stream_service.py，leader-only)
# 預設關閉；需同時設定金鑰才會連線。免費 Basic 方案只有 IEX 資料源 (約佔全市場
# 成交量 2~3%)，且 WebSocket 同時訂閱上限約 30 檔。
ALPACA_API_KEY = get_env_or_secret("ALPACA_API_KEY", "")
ALPACA_API_SECRET = get_env_or_secret("ALPACA_API_SECRET", "")
ALPACA_DATA_FEED = str(get_env_or_secret("ALPACA_DATA_FEED", "iex")).lower()
ENABLE_ALPACA_STREAM = (
    get_env_or_secret("ENABLE_ALPACA_STREAM", "false").lower() == "true"
)
# ---------------------------------------------------------------------------
# 總經訊號乾跑記錄 (services/macro_signal_service.py，leader-only、16:15 ET)
# 只寫入 macro_signal_log / macro_regime_log，不推播、不影響任何建議；用於以 LLM 時代的
# 真實資料前向驗證候選總經指標（market_analysis/macro_signals.py）。
ENABLE_MACRO_SIGNAL_LOG = (
    get_env_or_secret("ENABLE_MACRO_SIGNAL_LOG", "true").lower() == "true"
)
# 「科技池相對 VOO 強弱」指標的固定科技池；刻意不讀使用者持倉，前向資料才可跨時間比較。
MACRO_TECH_POOL: tuple[str, ...] = (
    "NVDA",
    "META",
    "GOOGL",
    "TSLA",
    "MU",
    "PLTR",
    "AAPL",
    "MSFT",
    "AMZN",
    "AVGO",
    "AMD",
)

# 只有白名單內的標的被視為「IEX 成交量足以代表全市場」的大型股 (StreamTier)。
ALPACA_LARGE_CAP_SYMBOLS: frozenset[str] = frozenset(
    {
        "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "TSLA",
        "SPY", "QQQ", "IWM", "AMD", "NFLX", "AVGO", "SMCI", "COIN",
    }
)  # fmt: skip
ALPACA_MAX_FFILL_MINUTES: int = 30  # 缺口超過此分鐘數視為停牌／跨日，不補齊
ALPACA_MAX_STREAM_SYMBOLS: int = int(get_env_or_secret("ALPACA_MAX_STREAM_SYMBOLS", 30))
ALPACA_MAX_BUFFER_BARS: int = 200  # 每檔保留的 1 分 K 根數 (約 3.3 小時)
# get_quote Tier 0：最後一根「真實成交」1 分 K 的收盤時刻距今超過此秒數即不採用
ALPACA_TIER0_MAX_AGE_SECONDS: int = 90
# 15 分鐘價量警報改用串流 15 分 K 的開關 (預設 false = 影子模式：照舊以 yfinance
# 判定，只記錄兩者差異)。開啟後也只有 ALPACA_LARGE_CAP_SYMBOLS 會改走串流。
ALPACA_PV_ALERT_LIVE = (
    get_env_or_secret("ALPACA_PV_ALERT_LIVE", "false").lower() == "true"
)

# 策略目標 Delta 參數
TARGET_DELTAS = {"STO_PUT": -0.20, "STO_CALL": 0.20, "BTO_PUT": -0.50, "BTO_CALL": 0.50}

# ---------------------------------------------------------------------------
# VIX 戰情階梯系統 (VIX Battle Ladder)
# 根據 VIX 即時水位動態調整 STO Delta 上限、倉位大小與 VTR 建倉權限。
# 每個 tier 由 [vix_floor, vix_ceil) 半開區間定義，清單需按 vix_floor 升序排列。
# ---------------------------------------------------------------------------
VIX_LADDER_CONFIG: List[VixTier] = [
    {
        "name": "休兵 (Dormant)",
        "vix_floor": 0.0,
        "vix_ceil": 15.0,
        "allow_signal": False,
        "sto_delta_cap": 0.0,
        "sizing_multiplier": 0.0,
        "short_sizing_multiplier": 0.5,
        "kelly_fraction_override": None,
        "vtr_entry_allowed": False,
        "emoji": "⚪",
        "color_hex": 0x99AAB5,  # 中性：層級差異由 emoji 承擔，色值僅取色票語意
    },
    {
        "name": "少買 (Caution)",
        "vix_floor": 15.0,
        "vix_ceil": 18.0,
        "allow_signal": True,
        "sto_delta_cap": -0.12,
        "sizing_multiplier": 0.5,
        "short_sizing_multiplier": 0.75,
        "kelly_fraction_override": None,
        "vtr_entry_allowed": True,
        "emoji": "🟡",
        "color_hex": 0xF39C12,  # 警示：層級差異由 emoji 承擔，色值僅取色票語意
    },
    {
        "name": "摩拳擦掌 (Ready)",
        "vix_floor": 18.0,
        "vix_ceil": 24.0,
        "allow_signal": True,
        "sto_delta_cap": -0.20,
        "sizing_multiplier": 1.0,
        "short_sizing_multiplier": 1.0,
        "kelly_fraction_override": None,
        "vtr_entry_allowed": True,
        "emoji": "🟠",
        "color_hex": 0xF39C12,  # 警示：層級差異由 emoji 承擔，色值僅取色票語意
    },
    {
        "name": "大買 (Aggressive)",
        "vix_floor": 24.0,
        "vix_ceil": 30.0,
        "allow_signal": True,
        "sto_delta_cap": -0.20,
        "sizing_multiplier": 1.2,
        "short_sizing_multiplier": 1.0,
        "kelly_fraction_override": None,
        "vtr_entry_allowed": True,
        "emoji": "🔴",
        "color_hex": 0xE74C3C,  # 危險：層級差異由 emoji 承擔，色值僅取色票語意
    },
    {
        "name": "重砲進場 (Heavy)",
        "vix_floor": 30.0,
        "vix_ceil": 35.0,
        "allow_signal": True,
        "sto_delta_cap": -0.25,
        "sizing_multiplier": 1.5,
        "short_sizing_multiplier": 0.5,
        "kelly_fraction_override": None,
        "vtr_entry_allowed": True,
        "emoji": "🔴",
        "color_hex": 0xE74C3C,  # 危險：層級差異由 emoji 承擔，色值僅取色票語意
    },
    {
        "name": "All-in (Extreme)",
        "vix_floor": 35.0,
        "vix_ceil": 999.0,
        "allow_signal": True,
        "sto_delta_cap": -0.35,
        "sizing_multiplier": 2.0,
        "short_sizing_multiplier": 0.0,
        "kelly_fraction_override": 0.50,
        "vtr_entry_allowed": True,
        "emoji": "🟥",
        "color_hex": 0x8E44AD,  # 罕見事件：層級差異由 emoji 承擔，色值僅取色票語意
    },
]

# VIX 歷史分位數邊界 (供 PSQ 動能標記使用)
VIX_QUANTILE_BOUNDS = {
    "lower_10": 13.9,
    "lower_4": 15.3,
    "lower_3": 16.8,
    "upper_3": 24.6,
    "upper_4": 26.1,
    "upper_10": 29.5,
}


def get_vix_tier(vix_spot: Optional[float]) -> VixTier:
    """根據 VIX 即時價格回傳對應的戰情階梯 tier 配置。

    若 vix_spot 為 None、NaN 或無效值，回傳 Ready 階梯作為安全預設值。
    """
    if vix_spot is None or math.isnan(vix_spot) or vix_spot < 0:
        # 預設回傳 Ready 階梯 (index=2)，避免因資料遺失而硬拒所有訊號
        return VIX_LADDER_CONFIG[2]

    for tier in VIX_LADDER_CONFIG:
        if tier["vix_floor"] <= vix_spot < tier["vix_ceil"]:
            return tier

    # Fallback: 若 vix_spot 超出所有範圍 (理論上不會發生)
    return VIX_LADDER_CONFIG[-1]


# 交易意圖分類 (market_analysis/risk_engine.py::classify_trade_intent 的輸出)。
# 放在 config 而非 risk_engine：risk_engine 已匯入 config，反向匯入會形成循環。
TradeIntent = Literal["PREMIUM_SELL", "DIRECTIONAL_LONG", "DIRECTIONAL_SHORT"]

# VIX 未知時的做空乘數。刻意**不**沿用 get_vix_tier(None) 的 Ready (1.0)：
# 那個預設是為了「資料遺失時不要硬拒所有賣方訊號」，但對做空而言，VIX 抓取
# 失敗絕不能是最寬鬆的情況。
SHORT_VIX_UNKNOWN_MULTIPLIER: float = 0.5


def get_short_vix_multiplier(vix_spot: Optional[float]) -> float:
    """方向性做空的 VIX 倉位乘數 (保守倒 U 形，上限 1.0)。VIX 未知回傳 0.5。"""
    if vix_spot is None or math.isnan(vix_spot) or vix_spot < 0:
        return SHORT_VIX_UNKNOWN_MULTIPLIER
    return float(get_vix_tier(vix_spot)["short_sizing_multiplier"])


def get_vix_sizing_multiplier(vix_spot: Optional[float], intent: TradeIntent) -> float:
    """依交易意圖回傳 VIX 倉位乘數：方向性做空走倒 U 形，其餘沿用賣方階梯。"""
    if intent == "DIRECTIONAL_SHORT":
        return get_short_vix_multiplier(vix_spot)
    return float(get_vix_tier(vix_spot)["sizing_multiplier"])
