from typing import Any
import pytest
import discord
from unittest.mock import AsyncMock
import database
from cogs.terminal import AccountSettingsView, AccountSettingsModal, SETTINGS_LABELS


@pytest.fixture(autouse=True)
def clean_db(db_conn: Any):  # type: ignore
    """每個測試前清理 user_settings，並置入預設資料以防萬一"""
    cursor = db_conn.cursor()
    cursor.execute("DELETE FROM user_settings")
    db_conn.commit()
    yield


@pytest.mark.asyncio
async def test_settings_view_structure(db_conn: Any):  # type: ignore
    """測試 AccountSettingsView 的基礎結構與下拉選單項目"""
    user_id = 12345
    view = AccountSettingsView(user_id)

    # 驗證只有 1 個下拉選單
    assert len(view.children) == 1
    select = view.children[0]
    assert isinstance(select, discord.ui.Select)
    assert select.custom_id == "select_account_settings"

    # 驗證包含設定選項
    assert len(select.options) == len(SETTINGS_LABELS)
    labels = [opt.label for opt in select.options]
    assert "💰 現金儲備金額" in labels
    assert "🛡️ 基準風險上限 %" in labels
    assert "👻 虛擬交易室 (VTR)" in labels
    assert "🛜 本地 Tunnel 呼叫" not in labels


@pytest.mark.asyncio
async def test_settings_toggle_boolean(db_conn: Any):  # type: ignore
    """測試在下拉選單選中布林值設定時，是否能直接切換狀態並儲存至資料庫"""
    user_id = 555666
    view = AccountSettingsView(user_id)

    # 1. 預設 enable_vtr 是 True
    ctx_init = database.get_full_user_context(user_id)
    assert ctx_init.enable_vtr is True

    # 2. 模擬選擇 "enable_vtr"
    mock_interaction = AsyncMock()
    mock_interaction.user.id = user_id
    mock_interaction.data = {"values": ["enable_vtr"]}

    # 模擬 edit_message 回應
    mock_interaction.response.edit_message = AsyncMock()

    await view.on_select_callback(mock_interaction)

    # 驗證資料庫已成功更新為 False
    ctx_after = database.get_full_user_context(user_id)
    assert ctx_after.enable_vtr is False

    # 驗證有呼叫 edit_message 更新介面
    mock_interaction.response.edit_message.assert_called_once()

    # 再次點擊切換回 True
    await view.on_select_callback(mock_interaction)
    ctx_back = database.get_full_user_context(user_id)
    assert ctx_back.enable_vtr is True


@pytest.mark.asyncio
async def test_settings_numeric_modal_trigger(db_conn: Any):  # type: ignore
    """測試選擇數值類型參數時，是否會正確彈出 Modal 視窗"""
    user_id = 777888
    view = AccountSettingsView(user_id)

    # 模擬選擇 "risk_limit" (基準風險上限 %)
    mock_interaction = AsyncMock()
    mock_interaction.user.id = user_id
    mock_interaction.data = {"values": ["risk_limit"]}
    mock_interaction.response.send_modal = AsyncMock()

    await view.on_select_callback(mock_interaction)

    # 驗證確實呼叫了 send_modal 並且傳入的是 AccountSettingsModal 物件
    mock_interaction.response.send_modal.assert_called_once()
    modal = mock_interaction.response.send_modal.call_args[0][0]
    assert isinstance(modal, AccountSettingsModal)
    assert modal.key == "risk_limit"
    assert modal.label == "🛡️ 基準風險上限 %"


@pytest.mark.asyncio
async def test_settings_modal_validation_cash_reserve(db_conn: Any):  # type: ignore
    """測試 Modal 針對 cash_reserve (現金儲備) 的輸入邊界驗證"""
    user_id = 999000
    view = AccountSettingsView(user_id)

    # 建立 Modal 實例
    modal = AccountSettingsModal(
        user_id=user_id,
        key="cash_reserve",
        label="💰 現金儲備金額",
        current_value=0.0,
        placeholder="輸入大於等於 0 的現金儲備",
        view=view,
    )

    # 1. 測試輸入非數字 (ValueError)
    modal.input_field._value = "abc"
    mock_interaction = AsyncMock()
    mock_interaction.response.send_message = AsyncMock()
    await modal.on_submit(mock_interaction)
    mock_interaction.response.send_message.assert_called_once()
    assert (
        "無效"
        in mock_interaction.response.send_message.call_args[1]["embed"].description
    )

    # 2. 測試輸入小於 0
    modal.input_field._value = "-100"
    mock_interaction = AsyncMock()
    mock_interaction.response.send_message = AsyncMock()
    await modal.on_submit(mock_interaction)
    mock_interaction.response.send_message.assert_called_once()
    assert (
        "金額不能為負數"
        in mock_interaction.response.send_message.call_args[1]["embed"].description
    )


@pytest.mark.asyncio
async def test_settings_modal_validation_risk_limit(db_conn: Any):  # type: ignore
    """測試 Modal 針對 risk_limit (風險上限) 的 1% ~ 50% 範圍驗證"""
    user_id = 999001
    view = AccountSettingsView(user_id)
    modal = AccountSettingsModal(
        user_id=user_id,
        key="risk_limit",
        label="🛡️ 基準風險上限 %",
        current_value=15.0,
        placeholder="輸入 1.0 - 50.0 之間的數值",
        view=view,
    )

    # 測試輸入超出上限 (e.g., 60%)
    modal.input_field._value = "60.0"
    mock_interaction = AsyncMock()
    mock_interaction.response.send_message = AsyncMock()
    await modal.on_submit(mock_interaction)
    mock_interaction.response.send_message.assert_called_once()
    assert (
        "1.0% 至 50.0%"
        in mock_interaction.response.send_message.call_args[1]["embed"].description
    )


@pytest.mark.asyncio
async def test_settings_modal_validation_tax_reserve_rate(db_conn: Any):  # type: ignore
    """測試 Modal 針對 tax_reserve_rate (稅務比例) 的輸入百分比支援與驗證"""
    user_id = 999002
    view = AccountSettingsView(user_id)
    modal = AccountSettingsModal(
        user_id=user_id,
        key="tax_reserve_rate",
        label="🏦 稅務預留比例",
        current_value=0.20,
        placeholder="輸入 0.0 - 1.0",
        view=view,
    )

    # 1. 測試輸入直接數值超過 100% 的錯誤
    modal.input_field._value = "150.0"
    mock_interaction = AsyncMock()
    mock_interaction.response.send_message = AsyncMock()
    await modal.on_submit(mock_interaction)
    mock_interaction.response.send_message.assert_called_once()
    assert (
        "稅務比例"
        in mock_interaction.response.send_message.call_args[1]["embed"].description
    )

    # 2. 測試輸入百分比式數值 (例如 35.0 代表 35%)
    modal.input_field._value = "35.0"
    mock_interaction = AsyncMock()
    mock_interaction.response.edit_message = AsyncMock()
    await modal.on_submit(mock_interaction)

    # 驗證資料庫是否自動將 35.0 轉換成 0.35 儲存
    ctx = database.get_full_user_context(user_id)
    assert abs(ctx.tax_reserve_rate - 0.35) < 1e-6
    mock_interaction.response.edit_message.assert_called_once()


@pytest.mark.asyncio
async def test_settings_modal_successful_submission(db_conn: Any):  # type: ignore
    """測試 Modal 正常送出時，更新資料庫並渲染重新更新的 settings view / embed"""
    user_id = 999003
    view = AccountSettingsView(user_id)
    modal = AccountSettingsModal(
        user_id=user_id,
        key="risk_limit",
        label="🛡️ 基準風險上限 %",
        current_value=15.0,
        placeholder="輸入 1.0 - 50.0 之間的數值",
        view=view,
    )

    modal.input_field._value = "25.0"
    mock_interaction = AsyncMock()
    mock_interaction.response.edit_message = AsyncMock()

    await modal.on_submit(mock_interaction)

    # 驗證資料庫已成功儲存 25.0
    ctx = database.get_full_user_context(user_id)
    assert ctx.risk_limit == 25.0

    # 驗證 edit_message 中有傳入更新後的 embed，其內容包含新設定的風險限制
    mock_interaction.response.edit_message.assert_called_once()
    call_kwargs = mock_interaction.response.edit_message.call_args[1]
    embed_sent = call_kwargs["embed"]
    assert "25.0%" in embed_sent.fields[0].value


@pytest.mark.asyncio
async def test_settings_capital_auto_calculation(db_conn: Any):  # type: ignore
    """測試總資金自動計算：加總持倉 (HOLDING)、期權 (TRADE) 與現金儲備 (cash_reserve)"""
    user_id = 999111

    # 1. 設置現金儲備
    database.upsert_user_config(user_id, cash_reserve=5000.0)

    # 2. 寫入持倉 (HOLDING) 資訊到 assets 表
    from database.holdings import add_holding

    add_holding(user_id, symbol="AAPL", quantity=10, avg_cost=150.0)  # Value: 1500.0

    # 3. 寫入期權 (TRADE) 資訊到 assets 表
    from database.portfolio import add_portfolio_record

    add_portfolio_record(
        user_id=user_id,
        symbol="AAPL",
        opt_type="CALL",
        strike=160.0,
        expiry="2026-07-17",
        entry_price=2.5,
        quantity=2,  # Value: 2.5 * 2 * 100 = 500.0
    )

    # 驗證自動計算的總資金：5000.0 (cash) + 1500.0 (holding) + 500.0 (option) = 7000.0
    ctx = database.get_full_user_context(user_id)
    assert ctx.capital == 7000.0


def test_settings_no_longer_offers_escape_window(db_conn: Any) -> None:
    """宏觀逃頂窗口已退役：設定面板不再提供／顯示，DB 欄位保留但不使用。"""
    user_id = 999888
    assert "escape_window" not in SETTINGS_LABELS
    for label, desc, _ in SETTINGS_LABELS.values():
        assert "逃頂窗口" not in label and "逃頂窗口" not in desc
    # 宏觀逃頂前瞻防禦的說明不得再宣稱減碼
    assert "減碼" not in SETTINGS_LABELS["enable_macro_top_escape_defense"][1]
    view = AccountSettingsView(user_id)
    embed = view.build_embed()
    text = " ".join(
        [str(embed.title or ""), str(embed.description or "")]
        + [f"{f.name} {f.value}" for f in embed.fields]
    )
    assert "宏觀逃頂窗口" not in text
    assert "宏觀逃頂前瞻防禦" in text
    # UserSettings 不再讀寫已退役欄位（DB 欄位保留）
    ctx = database.get_full_user_context(user_id)
    assert not [a for a in vars(ctx) if a.startswith("escape_window")]


def test_withdrawal_settings_registered_in_labels() -> None:
    for key in ("withdrawal_amount", "withdrawal_anchor_month", "withdrawal_months"):
        assert key in SETTINGS_LABELS
    assert len(SETTINGS_LABELS) <= 25  # Discord Select 上限


@pytest.mark.asyncio
async def test_cash_reserve_unset_vs_explicit_zero_display(db_conn: Any) -> None:
    """未設定 cash_reserve 時 DB 須保留 NULL 且 UI 顯示「未設定」；顯式設 0 時須保留 0.0 且顯示「$0」。"""
    from database.user_settings import get_cash_reserve_strict

    uid_unset = 999201
    database.upsert_user_config(uid_unset, risk_limit=20.0)
    assert get_cash_reserve_strict(uid_unset) is None

    ctx_unset = database.get_full_user_context(uid_unset)
    assert ctx_unset.cash_reserve == 0.0
    assert ctx_unset.cash_reserve_is_set is False

    view_unset = AccountSettingsView(uid_unset)
    select_unset = view_unset.children[0]
    assert isinstance(select_unset, discord.ui.Select)
    opt_unset = next(o for o in select_unset.options if o.value == "cash_reserve")
    assert opt_unset.description is not None and "目前: 未設定" in opt_unset.description
    embed_unset = view_unset.build_embed()
    runway_unset = embed_unset.fields[1].value
    assert runway_unset is not None and "現金儲備金額**: `未設定`" in runway_unset

    uid_zero = 999202
    database.upsert_user_config(uid_zero, cash_reserve=0.0)
    assert get_cash_reserve_strict(uid_zero) == 0.0

    ctx_zero = database.get_full_user_context(uid_zero)
    assert ctx_zero.cash_reserve == 0.0
    assert ctx_zero.cash_reserve_is_set is True

    view_zero = AccountSettingsView(uid_zero)
    select_zero = view_zero.children[0]
    assert isinstance(select_zero, discord.ui.Select)
    opt_zero = next(o for o in select_zero.options if o.value == "cash_reserve")
    assert opt_zero.description is not None and "目前: $0" in opt_zero.description
    embed_zero = view_zero.build_embed()
    runway_zero = embed_zero.fields[1].value
    assert runway_zero is not None and "現金儲備金額**: `$0`" in runway_zero


def test_settings_no_longer_offers_psq_watchlist(db_conn: Any) -> None:
    """enable_psq_watchlist 已退役：從 /settings UI 與指令參數移除，DB 欄位保留。"""
    import inspect
    from cogs.terminal.cog import TerminalCog
    from cogs.terminal.settings import update_settings_impl

    assert "enable_psq_watchlist" not in SETTINGS_LABELS
    for label, desc, _ in SETTINGS_LABELS.values():
        assert "PowerSqueeze" not in label and "PowerSqueeze" not in desc

    assert (
        "enable_psq_watchlist" not in inspect.signature(update_settings_impl).parameters
    )
    assert (
        "enable_psq_watchlist"
        not in inspect.signature(TerminalCog._update_settings_impl).parameters
    )

    view = AccountSettingsView(999889)
    embed = view.build_embed()
    text = " ".join(
        [str(embed.title or ""), str(embed.description or "")]
        + [f"{f.name} {f.value}" for f in embed.fields]
    )
    assert "PowerSqueeze" not in text
    assert "盤中背景掃描排程" in text
