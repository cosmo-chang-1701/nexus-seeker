"""Analyst Agent Cog — scheduling orchestration and DM dispatch.

Business logic for each report domain lives in the runner sub-modules under
``market_analysis/analyst_runners/``.  This cog owns:
  - Task loop scheduling (pre-market, intraday, post-market)
  - dispatch_pre_market_briefing : orchestrates macro + earnings embed delivery
  - dispatch_post_market_intelligence : orchestrates sector + LLM post-market delivery
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Sequence
from datetime import date, datetime, timedelta, timezone
from typing import Any, TypeVar

import database
import discord
from cogs.embed_builders.market_embeds import pin_field_to_front
from database.regime_close_daily import load_regime_closes
from discord.ext import commands, tasks

# ── Runner sub-modules ────────────────────────────────────────────────────────
from market_analysis.analyst_runners import (
    earnings_runner,
    macro_runner,
    portfolio_runner,
    sector_runner,
    strategy_runner,
)

# Re-export SECTORS so existing tests and callers can still do
# ``from cogs.analyst_agent import SECTORS``
from market_analysis.analyst_runners.sector_runner import SECTORS  # noqa: F401
from market_analysis.hy_oas_throttle import (
    HY_OAS_UNAVAILABLE_STATE,
    HyOasState,
    format_hy_oas_action_flags,
    format_hy_oas_status_line,
)
from market_analysis.push_engine.correlation_caps import (
    MAX_SUBSECTOR_STOCKS,
    UNCLASSIFIED_NAME,
    GroupWeight,
    display_name,
)
from market_analysis.push_engine.position_tiers import (
    CROSS_TIER_OPEN_RISK_MAX_PCT,
    LEGACY_TIER1_MV_MAX_PCT,
    CrossTierRisk,
)
from market_analysis.push_engine.router import RegimeDecision
from market_analysis.option_expiry_calendar import get_special_settlement_info
from market_analysis.regime_allocation import (
    compute_spx_levels_from_flip,
    format_allocation_target,
)
from market_analysis.regime_hysteresis import RegimeStateSnapshot
from market_analysis.spx_flip_buffer import format_buffer_note
from market_time import (
    get_last_completed_trading_date,
    get_next_market_target_time,
    get_sleep_seconds,
    ny_tz,
)
from services.account_snapshot import AccountSnapshot
from services.core_rotation_service import UserAllocation
from services.hy_oas_service import get_hy_oas_state
from services.llm_service import generate_analyst_report, is_memory_safe
from services.notification_dispatcher import notify, notify_many
from services.regime_state_service import apply_live_regime_state, load_regime_state

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

_REGIME_PENDING_TAG = "｜待收盤確認"
_CLOSE_NOT_WRITTEN_LINE = "今日收盤體制尚未寫入，下一交易日 10:00 依最新收盤判定"

# Tier 2 狀態行的讀取逾時；逾時視為未知（關閉）
_TIER2_QUOTE_TIMEOUT_SECONDS = 10.0
_TIER2_READ_TIMEOUT_SECONDS = 30.0

_STOP_FIELD_NAME = "🚨 停損單核對"
_STOP_UNCONFIRMED_NAME = "🚨 停損單核對（無法確認）"
_GROUPS_UNAVAILABLE_LINE = "主題／板塊資料暫不可用"
_UNKNOWN_BLOCKED = "未知（暫停新開 Tier 2）"
# 主題／板塊行各顯示的權重前段數
_TOP_THEMES = 3
_TOP_SECTORS = 2
# `_safe_embed_field_value` 另加 2 字尾端間距
_STATUS_VALUE_MAX_CHARS = 1022


def _format_allocation_line(allocation: UserAllocation) -> str:
    """配置目標行；非 OK 一律只報資料不足，不得顯示任何下限。"""
    target = allocation.target
    if not allocation.ok or target is None:
        reason = f"（{allocation.reasons[0]}）" if allocation.reasons else ""
        return f"配置目標：資料不足{reason}"
    line = f"配置目標：{format_allocation_target(target.zone, target)}"
    if not target.allow_core_buy:
        line += "（暫停買進 SPY／QQQ）"
    return line


def _format_regime_line(decision: RegimeDecision, state: RegimeStateSnapshot) -> str:
    """體制與遲滯狀態行；`decision` 須已套用收盤體制狀態。"""
    from market_analysis.x_guards import MacroState

    head = MacroState(
        regime=decision.regime,
        spx_buffer_pct=None,
        b_zone=decision.regime_b_zone,
        phase=decision.phase,
    )._detail_head()
    if not head.startswith("體制"):
        head = f"體制 {head}"
    buffer = (
        "--" if decision.spx_buffer_pct is None else f"{decision.spx_buffer_pct:+.2f}%"
    )
    streak = f"{state.below_flip_streak} 日" if state.status == "FRESH" else "未知"
    return f"大盤體制：{head}｜有效緩衝 {buffer}｜連續收在 Flip 下方 {streak}"


def _format_cross_tier_lines(risk: CrossTierRisk) -> list[str]:
    total = (
        _UNKNOWN_BLOCKED
        if risk.total_pct is None
        else f"{risk.total_pct * 100:.2f}%／{CROSS_TIER_OPEN_RISK_MAX_PCT * 100:.2f}%"
    )
    legacy = (
        _UNKNOWN_BLOCKED
        if risk.legacy_tier1_mv_pct is None
        else f"{risk.legacy_tier1_mv_pct * 100:.1f}%"
        f"（上限 {LEGACY_TIER1_MV_MAX_PCT * 100:g}%）"
    )
    return [f"跨層 Open Risk {total}", f"留存舊 Tier 1 市值 {legacy}"]


def _format_group_line(group: GroupWeight) -> str:
    label = "板塊" if group.kind == "SECTOR" else "主題"
    count = f"{group.count} 檔"
    if group.kind == "THEME" and group.name != UNCLASSIFIED_NAME:
        count = f"{group.count}/{MAX_SUBSECTOR_STOCKS} 檔"
    weight = (
        "權重未知" if group.weight_pct is None else f"{group.weight_pct * 100:.1f}%"
    )
    line = f"{label} {display_name(group.name)} {count} {weight}"
    if group.drifted:
        line += "（漂移超限，鎖定新開與加碼，不需減碼）"
    elif group.locked:
        line += "（鎖定新開與加碼）"
    return line


def _format_group_lines(groups: Sequence[GroupWeight] | None) -> list[str]:
    """權重前幾大的主題與板塊；權重未知者排在最前。讀取失敗回暫不可用。"""
    if groups is None:
        return [_GROUPS_UNAVAILABLE_LINE]
    lines: list[str] = []
    for kind, limit in (("THEME", _TOP_THEMES), ("SECTOR", _TOP_SECTORS)):
        rows = sorted(
            (g for g in groups if g.kind == kind),
            key=lambda g: (g.weight_pct is not None, -(g.weight_pct or 0.0)),
        )
        lines.extend(_format_group_line(g) for g in rows[:limit])
    return lines


def _join_within_budget(lines: list[str], trimmable: list[str]) -> str:
    """超出欄位上限時只由尾端捨棄 `trimmable`（主題／板塊行）。"""
    kept = list(trimmable)
    value = "\n".join([*lines, *kept])
    while kept and len(value) > _STATUS_VALUE_MAX_CHARS:
        kept.pop()
        value = "\n".join([*lines, *kept])
    return value


class AnalystAgent(commands.Cog):
    def __init__(self, bot: Any):
        self.bot = bot
        self._last_pre_market_date: date | None = None
        self._last_post_market_date: date | None = None
        self.pre_market_loop.start()
        self.post_market_loop.start()

    def cog_unload(self) -> None:  # type: ignore
        self.pre_market_loop.cancel()
        self.post_market_loop.cancel()

    # ──────────────────────────────────────────────────────────────────────────
    # Utility helpers
    # ──────────────────────────────────────────────────────────────────────────

    def _get_tw_time_str(self) -> str:
        """Return current Taiwan time (UTC+8) as a formatted tag."""
        now_tw = datetime.now(timezone.utc).astimezone(timezone(timedelta(hours=8)))
        return now_tw.strftime("[%H:%M UTC+8]")

    async def _fetch_macro_data(self) -> dict:
        """Thin wrapper around macro_runner.fetch_macro_data for test-mock compatibility."""
        return await macro_runner.fetch_macro_data()

    # ──────────────────────────────────────────────────────────────────────────
    # Scheduler loops
    # ──────────────────────────────────────────────────────────────────────────

    # ==========================================
    # 🚀 1. 盤前總覽：開盤前 30 分鐘啟動
    # ==========================================
    @tasks.loop(count=1)
    async def pre_market_loop(self) -> None:
        await self.bot.wait_until_ready()
        while True:
            target = get_next_market_target_time("open", offset_minutes=-30)
            sleep_secs = get_sleep_seconds(target)
            logger.info(
                f"🤖 [Analyst Pre-Market] 下次執行時間: {target} (倒數 {sleep_secs / 3600:.2f} 小時)"
            )
            await asyncio.sleep(sleep_secs)

            if target is None:
                logger.warning(
                    "🤖 [Analyst Pre-Market] 未取得市場目標時間，略過本次排程並重試。"
                )
                await asyncio.sleep(60)
                continue

            target_date: date | None = (
                target.date() if isinstance(target, datetime) else None
            )
            if target_date is not None and self._last_pre_market_date == target_date:
                logger.info(
                    f"🤖 [Analyst Pre-Market] 交易日 {target_date} 盤前報告已發送過，略過重複執行。"
                )
                await asyncio.sleep(60)
                continue

            while target is not None and (rem_secs := get_sleep_seconds(target)) > 2.0:
                logger.info(
                    f"🤖 [Analyst Pre-Market] 尚未到達目標時間 {target}，補睡 {rem_secs:.1f} 秒..."
                )
                await asyncio.sleep(rem_secs)

            try:
                if not getattr(self.bot, "_is_leader_instance", True):
                    await asyncio.sleep(30)
                    continue
                logger.info("🤖 [Analyst Pre-Market] 啟動盤前綜合宏觀與自選股報告...")
                await self.dispatch_pre_market_briefing()
                if target_date is not None:
                    self._last_pre_market_date = target_date
            except Exception as e:
                logger.error(f"Analyst Pre-Market loop error: {e}")

            await asyncio.sleep(60)

    # ==========================================
    # 🚀 3. 盤後策略：收盤後 15 分鐘啟動
    # ==========================================
    @tasks.loop(count=1)
    async def post_market_loop(self) -> None:
        await self.bot.wait_until_ready()
        while True:
            target = get_next_market_target_time("close", offset_minutes=15)
            sleep_secs = get_sleep_seconds(target)
            logger.info(
                f"🤖 [Analyst Post-Market] 下次執行時間: {target} (倒數 {sleep_secs / 3600:.2f} 小時)"
            )
            await asyncio.sleep(sleep_secs)

            if target is None:
                logger.warning(
                    "🤖 [Analyst Post-Market] 未取得市場目標時間，略過本次排程並重試。"
                )
                await asyncio.sleep(60)
                continue

            target_date: date | None = (
                target.date() if isinstance(target, datetime) else None
            )
            if target_date is not None and self._last_post_market_date == target_date:
                logger.info(
                    f"🤖 [Analyst Post-Market] 交易日 {target_date} 盤後報告已發送過，略過重複執行。"
                )
                await asyncio.sleep(60)
                continue

            while target is not None and (rem_secs := get_sleep_seconds(target)) > 2.0:
                logger.info(
                    f"🤖 [Analyst Post-Market] 尚未到達目標時間 {target}，補睡 {rem_secs:.1f} 秒..."
                )
                await asyncio.sleep(rem_secs)

            try:
                if not getattr(self.bot, "_is_leader_instance", True):
                    await asyncio.sleep(30)
                    continue
                logger.info(
                    "🤖 [Analyst Post-Market] 啟動盤後綜合風險與 AI 策略報告流程..."
                )
                await self.dispatch_post_market_intelligence()
                if target_date is not None:
                    self._last_post_market_date = target_date
            except Exception as e:
                logger.error(f"Analyst Post-Market loop error: {e}")

            await asyncio.sleep(60)

    # ──────────────────────────────────────────────────────────────────────────
    # Pre-market briefing
    # ──────────────────────────────────────────────────────────────────────────

    async def _load_hy_oas_safe(self) -> HyOasState:
        """讀取 HY OAS 節流閥狀態（永不拋例外）。"""
        try:
            return await get_hy_oas_state()
        except Exception as e:
            logger.warning(f"[AnalystAgent] 讀取 HY OAS 節流狀態失敗: {e}")
            return HY_OAS_UNAVAILABLE_STATE

    async def _build_shared_target_lines(self, uid: int) -> list[str]:
        """收盤確認體制、共用配置目標與輪動卡狀態（不含股數；永不拋例外）。"""
        try:
            from services import core_rotation_service

            market = await core_rotation_service.load_live_market_context(
                datetime.now(ny_tz)
            )
            allocation = await core_rotation_service.resolve_user_allocation(
                uid, market=market
            )

            confirmed = market.confirmed
            closed = (
                confirmed.regime
                if confirmed is not None and confirmed.fresh and confirmed.regime
                else None
            )
            live = None if market.live_regime == "UNKNOWN" else market.live_regime
            regime_line = f"收盤確認體制：{closed or '未知'}（盤中 {live or '未知'}）"
            # 盤中 C 當天即行動，不屬於待確認
            if live != "C" and (
                allocation.pending
                or (confirmed is not None and confirmed.pending is not None)
                or (closed is not None and live is not None and closed != live)
            ):
                regime_line += _REGIME_PENDING_TAG
            lines = [regime_line]

            # 收盤後（最新應有資料日＝今日）但收盤任務尚未寫入當日紀錄
            today = market.now.astimezone(ny_tz).date()
            if market.latest_expected == today:
                try:
                    rows = await asyncio.to_thread(
                        load_regime_closes, until=today, limit=1
                    )
                    if not rows or rows[-1].trade_date != today:
                        lines.append(_CLOSE_NOT_WRITTEN_LINE)
                except Exception as e:
                    logger.warning(
                        f"[AnalystAgent] uid={uid} 讀取收盤體制紀錄失敗: "
                        f"{type(e).__name__}"
                    )

            lines.append(_format_allocation_line(allocation))
            lines.append("輪動卡：由推播引擎發送")
            return lines
        except Exception as e:
            logger.warning(
                f"[AnalystAgent] uid={uid} 組裝配置目標失敗: {type(e).__name__}"
            )
            return ["配置目標：資料不足"]

    async def _build_stop_field(self, uid: int) -> tuple[str, str, bool] | None:
        """停損單核對欄位；無異常回 None，讀取失敗或逾時顯示無法確認（永不拋例外）。"""
        try:
            from services.stop_reconciliation_service import (
                StopReconciliation,
                format_stop_reconciliation,
                load_stop_reconciliation,
            )

            try:
                result = await asyncio.wait_for(
                    load_stop_reconciliation(uid), timeout=_TIER2_READ_TIMEOUT_SECONDS
                )
            except Exception as e:
                logger.warning(
                    f"[AnalystAgent] uid={uid} 停損單核對失敗: {type(e).__name__}"
                )
                result = StopReconciliation(False, ())
            text = format_stop_reconciliation(result)
            if text is None:
                return None
            name = _STOP_FIELD_NAME if result.ok else _STOP_UNCONFIRMED_NAME
            return name, text, False
        except Exception as e:
            logger.warning(
                f"[AnalystAgent] uid={uid} 組裝停損欄位失敗: {type(e).__name__}"
            )
            return _STOP_UNCONFIRMED_NAME, "⚠️ 停損單核對失敗，請手動確認", False

    async def _build_tier2_status_lines(
        self, uid: int, regime: str, hy_state: HyOasState, *, cross_tier: bool = False
    ) -> tuple[list[str], list[str]]:
        """回傳（帳戶層 Tier 2、個股槽位與跨層行，主題／板塊行）。

        永不拋例外；任一讀取失敗視為關閉。

        各項讀取併行、各自設逾時；HY OAS 尚無任何 FRED 資料日時視為未知。
        `cross_tier=True` 或體制 B 時附跨層未保本風險與舊 Tier 1 市值。
        推播引擎另要求近期的收盤 MDD 讀值，故本行顯示開放時，實際進場仍可能被拒。
        """
        try:
            from database import push_engine_state as push_state
            from market_analysis.escape_valve import (
                STATUS_ACTIVE_COOLDOWN,
                STATUS_INACTIVE,
                EscapeValveStatus,
            )
            from market_analysis.push_engine.position_tiers import (
                MAX_STOCK_SLOTS,
                evaluate_cross_tier_risk,
                evaluate_tier2_account,
                format_tier2_account_line,
            )
            from services import (
                escape_valve_service,
                market_data_service,
                mdd_guard_service,
            )
            from services.account_snapshot import load_account_snapshot
            from services.stock_correlation_service import load_group_weights
            from services.stock_slot_service import load_slot_counts, load_valued_lots

            today = datetime.now(ny_tz).date()
            session_date = today.isoformat()

            async def _or_none(what: str, read: Awaitable[_T]) -> _T | None:
                try:
                    return await asyncio.wait_for(
                        read, timeout=_TIER2_READ_TIMEOUT_SECONDS
                    )
                except Exception as e:
                    logger.warning(
                        f"[AnalystAgent] uid={uid} {what}讀取失敗: {type(e).__name__}"
                    )
                    return None

            async def _mdd_level() -> str | None:
                view = await mdd_guard_service.get_effective_mdd_view(uid, today)
                # 從未評估過回撤時，燈號預設值不可當成常態
                if view.last_dd is None or view.last_eval_trade_date is None:
                    return None
                return view.state

            async def _valve_status() -> EscapeValveStatus:
                block = await escape_valve_service.get_escape_valve_entry_block(uid)
                return STATUS_INACTIVE if block is None else STATUS_ACTIVE_COOLDOWN

            async def _daily() -> tuple[bool, int]:
                stopout = await asyncio.to_thread(
                    push_state.has_long_stopout_any_mode, uid, session_date
                )
                state = await asyncio.to_thread(
                    push_state.get_daily_state,
                    uid,
                    push_state.MODE_DRY_RUN,
                    session_date,
                )
                return stopout, state.active_trades_today

            async def _price_of(symbol: str) -> float | None:
                quote = await asyncio.wait_for(
                    market_data_service.get_quote(symbol),
                    timeout=_TIER2_QUOTE_TIMEOUT_SECONDS,
                )
                return quote.get("c") if quote else None

            async def _account_and_groups() -> (
                tuple[AccountSnapshot | None, tuple[GroupWeight, ...] | None]
            ):
                account = await _or_none(
                    "NAV ", load_account_snapshot(self.bot, uid, need_nav=True)
                )
                groups = await _or_none(
                    "主題／板塊權重",
                    load_group_weights(
                        uid,
                        nav=None if account is None else account.nav,
                        price_of=_price_of,
                    ),
                )
                return account, groups

            (
                mdd_level,
                valve_status,
                daily,
                holdings,
                (account, groups),
                counts,
            ) = await asyncio.gather(
                _or_none("MDD 狀態", _mdd_level()),
                _or_none("逃生閥", _valve_status()),
                _or_none("當日交易紀錄", _daily()),
                _or_none("持倉估值", load_valued_lots(uid, _price_of)),
                _account_and_groups(),
                _or_none("個股槽位", load_slot_counts(uid)),
            )

            # 尚無 FRED 資料日的初始狀態雖標示可用，仍視為未知
            hy_known = hy_state.data_available and hy_state.last_fred_date is not None
            account_decision = evaluate_tier2_account(
                regime=regime,
                hy_tier=hy_state.effective_tier if hy_known else None,
                hy_oas_locked=hy_state.hysteresis_locked if hy_known else None,
                mdd_level=mdd_level,
                escape_valve_status=valve_status,
                has_long_stopout_today=None if daily is None else daily[0],
                daily_active_trades=None if daily is None else daily[1],
            )
            tier2_line = format_tier2_account_line(
                account_decision,
                holdings,
                None if account is None else account.nav,
                regime,
                cross_tier=cross_tier,
            )
            lines = [tier2_line]

            slot_line = "個股槽位 未知"
            if counts is not None:
                slot_line = f"個股槽位 {counts.total}/{MAX_STOCK_SLOTS}"
                if counts.total >= MAX_STOCK_SLOTS:
                    slot_line += "（已滿，暫停新開個股）"
            lines.append(slot_line)
            if cross_tier or regime == "B":
                nav = None if account is None else account.nav
                lines.extend(
                    _format_cross_tier_lines(evaluate_cross_tier_risk(holdings, nav))
                )
            return lines, _format_group_lines(groups)
        except Exception as e:
            logger.warning(
                f"[AnalystAgent] uid={uid} 組裝 Tier 2 狀態失敗: {type(e).__name__}"
            )
            return (
                ["Tier 2：關閉（0%）｜狀態讀取失敗", "個股槽位 未知"],
                [_GROUPS_UNAVAILABLE_LINE],
            )

    async def _build_regime_status_field(
        self, uid: int, *, hy_state: HyOasState | None = None
    ) -> tuple[str, str, bool] | None:
        """組裝 Beat-the-Market 雙模態、解鎖開關與共用配置目標欄位（永不拋例外）。"""
        field_name = "🧭 雙模態體制與核心輪動"
        try:
            from market_analysis import index_microstructure, trading_orchestration
            from market_analysis.push_engine.router import route_regime
            from market_analysis.regime_profile import (
                REGIME_PROFILE_CONSERVATIVE,
                format_unlock_switches,
                profile_mode_label,
            )
            from services import regime_profile_service

            inputs: Any = None
            try:
                inputs = await index_microstructure.get_market_regime_inputs()
            except Exception as e:
                logger.warning(f"[AnalystAgent] uid={uid} 取得體制輸入失敗: {e}")

            cc_unlock: bool | None = None
            try:
                cc_unlock = bool(
                    await trading_orchestration.is_covered_call_unlock_allowed()
                )
            except Exception as e:
                logger.warning(f"[AnalystAgent] uid={uid} 取得 CC 解鎖狀態失敗: {e}")

            guard_profile = REGIME_PROFILE_CONSERVATIVE
            # 體制設定只讀一次，守門與進場參數組共用
            profile_inputs: Any = None
            try:
                profile_inputs = await regime_profile_service.load_effective_inputs(uid)
                loaded_guard = await regime_profile_service.get_guard_profile(
                    uid, inputs=profile_inputs
                )
                if loaded_guard is not None:
                    guard_profile = loaded_guard
            except Exception as e:
                logger.warning(f"[AnalystAgent] uid={uid} 讀取體制設定失敗: {e}")

            resolved_hy_state = (
                hy_state if hy_state is not None else await self._load_hy_oas_safe()
            )
            decision = route_regime(
                inputs.spy_spot if inputs else None,
                inputs.gamma_flip if inputs else None,
                inputs.vix if inputs else None,
                inputs.vts_ratio if inputs else None,
                None if cc_unlock is None else (not cc_unlock),
                guard_profile=guard_profile,
                hy_oas_tier=resolved_hy_state.effective_tier,
                hy_oas_hysteresis_locked=resolved_hy_state.hysteresis_locked,
                hy_oas_available=resolved_hy_state.data_available,
                buffer=inputs.buffer if inputs else None,
            )
            now = datetime.now(ny_tz)
            decision = await apply_live_regime_state(
                decision, vts_ratio=inputs.vts_ratio if inputs else None, now=now
            )

            entry_profile = REGIME_PROFILE_CONSERVATIVE
            try:
                entry_profile = await regime_profile_service.get_entry_profile(
                    uid,
                    live_regime=decision.regime,
                    live_unlock_aggressive_equity=decision.unlock_aggressive_equity,
                    inputs=profile_inputs,
                )
            except Exception as e:
                logger.warning(f"[AnalystAgent] uid={uid} 讀取進場參數組失敗: {e}")

            mode_tag = profile_mode_label(entry_profile)
            mode_zh = "積極模式" if entry_profile.name == "AGGRESSIVE" else "保守模式"
            target_pct = abs(entry_profile.mdd_design_target_dd) * 100.0
            mode_line = f"風控分級：{mode_zh} MDD ≤ {target_pct:.1f}% {mode_tag}"
            if (
                guard_profile.name == "AGGRESSIVE"
                and entry_profile.name != "AGGRESSIVE"
            ):
                guard_pct = abs(guard_profile.mdd_design_target_dd) * 100.0
                mode_line += f"（守門遲滯維持 {guard_pct:.1f}%）"

            if decision.regime == "UNKNOWN":
                regime_line = "大盤體制：未知（市場快照缺失，採保守防禦）"
                switches_line = f"解鎖開關：{format_unlock_switches(None, None)}"
            else:
                regime_line = _format_regime_line(
                    decision, await load_regime_state(now)
                )
                switches_line = "解鎖開關：" + format_unlock_switches(
                    decision.unlock_aggressive_equity,
                    decision.unlock_full_cc,
                )

            hy_lines = [
                f"HY OAS 降速器：{format_hy_oas_status_line(resolved_hy_state)}"
            ]
            action_flags = format_hy_oas_action_flags(resolved_hy_state)
            if action_flags:
                hy_lines.append(f"HY OAS 動作旗標：{'／'.join(action_flags)}")

            buffer_line = "緩衝分區：< +0.50% 臨界｜+0.50%～+1.00% 保守｜> +1.00% 積極"
            levels = compute_spx_levels_from_flip(inputs.gamma_flip if inputs else None)
            if levels is not None:
                buffer_line += f"（SPY 分界約 ${levels[0]:,.2f}／${levels[1]:,.2f}）"

            tier2_lines, group_lines = await self._build_tier2_status_lines(
                uid,
                decision.regime,
                resolved_hy_state,
                cross_tier=decision.cross_tier_gate,
            )
            note = (
                format_buffer_note(inputs.buffer)
                if inputs is not None and inputs.buffer is not None
                else None
            )
            value = _join_within_budget(
                [
                    *([note] if note else []),
                    *hy_lines,
                    mode_line,
                    regime_line,
                    *tier2_lines,
                    switches_line,
                    *await self._build_shared_target_lines(uid),
                    buffer_line,
                ],
                group_lines,
            )
            return field_name, value, False
        except Exception as e:
            logger.warning(f"[AnalystAgent] uid={uid} 組裝體制狀態欄位失敗: {e}")
            return None

    async def dispatch_pre_market_briefing(self) -> None:
        # 0. 盤前更新 FedWatch 數據
        try:
            from services.calendar_service import calendar_service

            await calendar_service.update_fedwatch_probability()
        except Exception as e:
            logger.warning(f"更新 FedWatch 概率失敗: {e}")

        # 1. 宏觀資料
        macro_data = await self._fetch_macro_data()
        macro_alerts = macro_runner.build_macro_alerts(macro_data)

        # 2. 財報預警資料
        warning_days = 14
        from services.trading_service import TradingService

        ts = TradingService(self.bot)
        user_earnings_data = await ts.get_pre_market_alerts_data(
            warning_days=warning_days
        )

        # 3. 引用基本面次日候選名單 (唯讀查詢，至多 10 檔)
        fundamental_candidates = await asyncio.to_thread(
            database.get_latest_watch_candidates, 10
        )
        # 名單應為前一個已收盤交易日 20:00 產出；較舊者視為過期（盤前簡報不展示）
        fundamental_expected_date: str | None = None
        try:
            fundamental_expected_date = await asyncio.to_thread(
                get_last_completed_trading_date
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(
                f"[AnalystAgent] 無法推算前一交易日，候選名單不做過期判定: {e}"
            )

        hy_state = await self._load_hy_oas_safe()
        user_ids = database.get_all_user_ids()
        from cogs.embed_builder import build_pre_market_briefing_embed

        for uid in user_ids:
            if not database.is_notification_enabled(uid, "briefing_pre_market"):
                continue
            u_data = user_earnings_data.get(uid, {"alerts": [], "scanned_symbols": []})

            formatted_alerts = []
            for alert in u_data["alerts"]:
                e_date_str = (
                    alert["earnings_date"].strftime("%Y-%m-%d")
                    if isinstance(alert["earnings_date"], datetime)
                    or hasattr(alert["earnings_date"], "strftime")
                    else str(alert["earnings_date"])
                )
                formatted_alerts.append(
                    {
                        "symbol": alert["symbol"],
                        "is_portfolio": alert["is_portfolio"],
                        "earnings_date": e_date_str,
                        "days_left": alert["days_left"],
                    }
                )

            from services.mdd_guard_service import build_mdd_report_field

            mdd_field = await build_mdd_report_field(uid)
            stop_field, status_field = await asyncio.gather(
                self._build_stop_field(uid),
                self._build_regime_status_field(uid, hy_state=hy_state),
            )

            embed = build_pre_market_briefing_embed(
                macro_data=macro_data,
                alerts=macro_alerts,
                earnings_alerts=formatted_alerts,
                scanned_symbols=u_data["scanned_symbols"],
                warning_days=warning_days,
                fundamental_candidates=fundamental_candidates,
                fundamental_expected_date=fundamental_expected_date,
                mdd_fields=[mdd_field],
                regime_status_fields=(
                    [status_field] if status_field is not None else None
                ),
                hy_oas_state=hy_state,
            )
            pages = (
                pin_field_to_front([embed], stop_field)
                if stop_field is not None
                else [embed]
            )
            for page in pages:
                await notify(self.bot, uid, "briefing_pre_market", embed=page)

            # 宏觀逃頂簡報
            try:
                fomc_embed = await self.run_fomc_escape_window_analysis(uid)
                if fomc_embed:
                    await notify(self.bot, uid, "briefing_pre_market", embed=fomc_embed)
            except Exception as e:
                logger.error(f"推送宏觀逃頂簡報 Embed 失敗: {e}")

    # ──────────────────────────────────────────────────────────────────────────
    # Post-market intelligence
    # ──────────────────────────────────────────────────────────────────────────

    async def dispatch_post_market_intelligence(self) -> None:
        # 1. 清除舊快取
        try:
            purged_rows = await asyncio.to_thread(database.purge_old_cache, days=30)
            logger.info(
                f"🧹 financials_cache 清理完成，刪除 {purged_rows} 筆 30 天前資料"
            )
        except Exception as e:
            logger.warning(f"financials_cache 清理失敗: {e}")

        # 2. 板塊輪動資料 (run once for all users)
        sector_rotation_data = await self.gather_sector_rotation_data()

        # 3. 用戶投資組合風險指標
        from services.trading_service import TradingService

        ts = TradingService(self.bot)
        gather_failed = False
        try:
            user_reports = await ts.get_after_market_report_data()
        except Exception as e:
            logger.error(f"Error gathering after market report data: {e}")
            user_reports = {}
            gather_failed = True

        hy_state = await self._load_hy_oas_safe()
        user_ids = database.get_all_user_ids()
        today_ny = datetime.now(ny_tz).date()
        special_info = get_special_settlement_info(today_ny)
        from cogs.embed_builder import build_post_market_intelligence_embed

        for uid in user_ids:
            if not database.is_notification_enabled(uid, "briefing_post_market"):
                continue

            user_ctx = database.get_full_user_context(uid)

            u_report = user_reports.get(uid, {})
            report_failed = gather_failed or bool(u_report.get("report_failed"))
            report_lines = u_report.get("report_lines", [])
            hedge_analysis = u_report.get("hedge_analysis", {})
            runway = u_report.get("runway")
            runway_stale = bool(u_report.get("runway_stale", False))
            if runway is None:
                from services.withdrawal_runway_service import get_runway_display

                runway, runway_stale = await get_runway_display(uid)

            ai_commentary = None
            if user_ctx.enable_analyst_agent:
                # 4. 記憶體安全閘 (RAM + Swap 綜合使用率 < 85%)
                if not is_memory_safe():
                    logger.warning(
                        f"🚨 [Memory Gate] System memory unsafe (RAM+Swap >= 85%), "
                        f"AI Commentary suspended for user {uid}"
                    )
                    ai_commentary = (
                        "⚠️ [Memory Gate] 系統記憶體使用率高於 85%，"
                        "為確保系統穩定，盤後 AI 深度分析與歸因點評已暫停。"
                    )
                else:
                    from models.quant import (
                        PORTFOLIO_BETA_TARGET_MAX,
                        PORTFOLIO_BETA_TARGET_MIN,
                    )

                    spy_px = sector_rotation_data["spy_price"]
                    risk_metrics = u_report.get("risk_metrics") or {}
                    hedge = hedge_analysis or {}

                    def _hedge_val(key: str) -> Any:
                        val = hedge.get(key)
                        return round(float(val), 2) if val is not None else None

                    if report_failed:
                        report_status = "failed"
                    elif uid not in user_reports:
                        report_status = "no_positions"
                    else:
                        report_status = "ok"
                    macro_snapshot: dict[str, Any] = {
                        "vix": sector_rotation_data["vix"],
                        "vix_tier": sector_rotation_data["vix_tier_name"],
                        "spy_price": (
                            spy_px if spy_px is not None and spy_px > 0 else None
                        ),
                    }
                    if special_info is not None:
                        macro_snapshot["special_settlement_day"] = (
                            special_info.to_dict()
                        )
                    raw_data = {
                        "report_status": report_status,
                        "macro_snapshot": macro_snapshot,
                        "pnl_attribution_since_entry": {
                            "scope": hedge.get("scope"),
                            "total_net_pnl": _hedge_val("net_pnl"),
                            "alpha_selection_pnl": _hedge_val("alpha_contribution"),
                            "hedge_pnl": _hedge_val("hedge_contribution"),
                            "unpriced_count": hedge.get("unpriced_count"),
                            "uncosted_count": hedge.get("uncosted_count"),
                        },
                        "aggregate_risk_metrics": {
                            "total_theta": risk_metrics.get("total_theta"),
                            "total_beta_delta": risk_metrics.get("total_beta_delta"),
                            "net_delta_exposure_pct": risk_metrics.get("exposure_pct"),
                            "margin_heat_pct": risk_metrics.get("portfolio_heat"),
                            "total_margin_used": risk_metrics.get("total_margin_used"),
                            "portfolio_beta": risk_metrics.get("portfolio_beta"),
                            "portfolio_beta_target_band": (
                                f"{PORTFOLIO_BETA_TARGET_MIN:.2f}x-"
                                f"{PORTFOLIO_BETA_TARGET_MAX:.2f}x"
                            ),
                            "withdrawal_runway": (
                                {
                                    "stress_years": round(runway.stress_years, 1),
                                    "gfc_years": round(runway.gfc_years, 1),
                                    "dotcom_years": round(runway.dotcom_years, 1),
                                    "zero_return_years": round(runway.zero_years, 1),
                                    "capped_at_10y": runway.capped,
                                }
                                if runway is not None
                                else None
                            ),
                        },
                        "positions": list(u_report.get("positions") or [])[:20],
                        "sectors": sector_rotation_data["sectors"],
                        "poly_events": sector_rotation_data["poly_events"],
                        "spy_max_pain": sector_rotation_data["spy_max_pain"],
                    }
                    time_str = datetime.now().strftime("%Y-%m-%d")
                    report_type = f"{time_str} 盤後綜合風險與 AI 策略報告"
                    if special_info is not None:
                        report_type = f"{report_type} {special_info.formatted_label}"
                    try:
                        ai_commentary = await generate_analyst_report(
                            report_type, raw_data
                        )
                    except Exception as e:
                        logger.error(
                            f"Error generating analyst report for user {uid}: {e}"
                        )
                        ai_commentary = "⚠️ 無法生成 AI 報告分析。"

            downside_fields = None
            if report_failed:
                # 結算失敗：不帶對沖與下行欄位，避免出現 $+0.00 之類的假數字
                hedge_analysis = {}
            else:
                try:
                    from cogs.embed_builders.alert_embeds.downside_alerts import (
                        create_downside_snapshot_fields,
                    )
                    from services.downside_risk_service import (
                        get_downside_snapshots,
                    )

                    simulated, realized = await get_downside_snapshots(uid)
                    downside_fields = create_downside_snapshot_fields(
                        simulated, realized
                    )
                except Exception as e:
                    logger.warning(f"盤後戰報下行風險快照失敗 (uid={uid}): {e}")

                from services.mdd_guard_service import build_mdd_report_field

                downside_fields = [
                    *(downside_fields or []),
                    await build_mdd_report_field(uid),
                ]

            stop_field, status_field = await asyncio.gather(
                self._build_stop_field(uid),
                self._build_regime_status_field(uid, hy_state=hy_state),
            )
            embeds = build_post_market_intelligence_embed(
                report_lines=report_lines,
                hedge_analysis=hedge_analysis,
                runway=runway,
                runway_stale=runway_stale,
                sectors_data=sector_rotation_data["sectors"],
                ai_commentary=ai_commentary,
                downside_fields=downside_fields,
                report_failed=report_failed,
                report_date=today_ny,
                regime_status_fields=(
                    [status_field] if status_field is not None else None
                ),
                hy_oas_state=hy_state,
            )
            if stop_field is not None:
                embeds = pin_field_to_front(embeds, stop_field)
            await notify_many(self.bot, uid, "briefing_post_market", embeds)

    # ──────────────────────────────────────────────────────────────────────────
    # Runner wrappers — thin delegates to runner sub-modules
    # ──────────────────────────────────────────────────────────────────────────

    async def run_macro_scan(self) -> Any:
        return await macro_runner.run_macro_scan()

    async def run_premarket_earnings(self) -> Any:
        return await earnings_runner.run_premarket_earnings()

    async def run_market_open_liquidity(self) -> Any:
        return await sector_runner.run_market_open_liquidity()

    async def run_deep_research(self) -> Any:
        return await sector_runner.run_deep_research()

    async def run_portfolio_hedging(self) -> Any:
        return await portfolio_runner.run_portfolio_hedging()

    async def run_postmarket_summary(self) -> Any:
        return await portfolio_runner.run_postmarket_summary()

    async def run_sector_flow_report(self) -> Any:
        return await sector_runner.run_sector_flow_report(self.bot)

    async def run_next_day_strategy(self) -> Any:
        return await strategy_runner.run_next_day_strategy(self._fetch_macro_data)

    async def run_fomc_escape_window_analysis(
        self, user_id: int
    ) -> discord.Embed | None:
        return await strategy_runner.run_fomc_escape_window_analysis(user_id)

    async def gather_sector_rotation_data(self) -> dict:
        return await sector_runner.gather_sector_rotation_data(self.bot)


async def setup(bot: Any):  # type: ignore
    await bot.add_cog(AnalystAgent(bot))
