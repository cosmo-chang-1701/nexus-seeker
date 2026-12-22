"""slash command 全域錯誤處理：互動逾時（10062／40060）安靜放棄。

互動已過期或已被回應時，任何 followup／response 都必然再失敗，因此只記一筆
含延遲資訊的 WARNING 後放棄；其餘例外維持 ERROR＋exc_info，且不發訊息給使用者。
"""

import logging
import math
from collections.abc import Callable, Coroutine
from datetime import datetime
from typing import Any, Optional

import discord
from discord import app_commands

logger = logging.getLogger(__name__)

UNKNOWN_INTERACTION_CODE = 10062
ALREADY_ACKNOWLEDGED_CODE = 40060


def _unwrap(error: BaseException) -> BaseException:
    if isinstance(error, app_commands.CommandInvokeError):
        return error.original
    return error


def is_expired_interaction_error(error: BaseException) -> Optional[int]:
    """若為互動過期（10062）或已回應（40060）回傳錯誤碼，否則回 None。"""
    inner = _unwrap(error)
    code = getattr(inner, "code", None)
    if isinstance(code, bool) or not isinstance(code, int):
        return None
    if isinstance(inner, discord.NotFound) and code == UNKNOWN_INTERACTION_CODE:
        return code
    if isinstance(inner, discord.HTTPException) and code == ALREADY_ACKNOWLEDGED_CODE:
        return code
    return None


def interaction_age_seconds(
    created_at: Optional[datetime], now: Optional[datetime]
) -> Optional[float]:
    """互動建立距今秒數；缺值或非有限值回 None。"""
    if created_at is None or now is None:
        return None
    try:
        age = (now - created_at).total_seconds()
    except (TypeError, OverflowError):
        return None
    if not math.isfinite(age):
        return None
    return age


def _fmt_seconds(value: Optional[float]) -> str:
    if value is None or isinstance(value, bool) or not math.isfinite(value):
        return "未知"
    return f"{value:.2f} 秒"


def _fmt_latency_ms(latency_s: object) -> str:
    if isinstance(latency_s, bool) or not isinstance(latency_s, (int, float)):
        return "未知"
    if not math.isfinite(latency_s):
        return "未知"
    return f"{latency_s * 1000:.0f} ms"


def make_app_command_error_handler(
    latency_getter: Callable[[], float],
) -> Callable[
    [discord.Interaction[Any], app_commands.AppCommandError], Coroutine[Any, Any, None]
]:
    async def on_app_command_error(
        interaction: discord.Interaction[Any], error: app_commands.AppCommandError
    ) -> None:
        command = getattr(interaction, "command", None)
        name = getattr(command, "qualified_name", None) or "未知指令"
        code = is_expired_interaction_error(error)
        if code is not None:
            try:
                latency: object = latency_getter()
            except Exception:
                latency = None
            try:
                now = discord.utils.utcnow()
                age = interaction_age_seconds(interaction.created_at, now)
            except Exception:
                age = None
            logger.warning(
                "⚠️ 指令 /%s 的互動已逾時或已回應（錯誤碼 %s），放棄回應；"
                "互動建立距今 %s、gateway 延遲 %s",
                name,
                code,
                _fmt_seconds(age),
                _fmt_latency_ms(latency),
            )
            return
        # 與 discord.py CommandTree.on_error 一致：指令自帶錯誤處理器時不重複記錄
        has_handlers = getattr(command, "_has_any_error_handlers", None)
        if callable(has_handlers) and has_handlers() is True:
            return
        logger.error("❌ 指令 /%s 執行失敗：%s", name, error, exc_info=error)

    return on_app_command_error
