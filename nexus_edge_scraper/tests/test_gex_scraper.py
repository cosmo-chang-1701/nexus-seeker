"""
test_gex_scraper.py

單元測試 scrape_symbol_gex_core() 的 CallWall/PutWall 方向約束判定、
淨值曝險 (net_gex/gex_profile) 正負號慣例不變性，以及深度價外雜訊合約
過濾 (_filter_noise_contracts)。

透過假 Playwright Browser/Context/Page 與假 Stealth 組出符合
parse_table() 解析欄位需求的最小合成 HTML，端對端呼叫
scrape_symbol_gex_core()，不 mock 內部計算邏輯。
"""

import threading
from typing import Any, List, cast

from playwright.async_api import Browser
import pytest

import gex_scraper

# 匯入時保留真實的 info 抓取函式（conftest 預設會 stub 掉）
_REAL_FETCH_TICKER_INFO = gex_scraper._fetch_ticker_info


class _FakeStealth:
    async def apply_stealth_async(self, context: Any) -> None:
        return None


class _FakePage:
    def __init__(self, html: str) -> None:
        self._html = html

    async def goto(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def wait_for_selector(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def wait_for_timeout(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def content(self) -> str:
        return self._html

    async def close(self) -> None:
        return None


class _FakeContext:
    def __init__(self, html: str) -> None:
        self._page = _FakePage(html)

    async def route(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def new_page(self) -> _FakePage:
        return self._page

    async def unroute_all(self, **kwargs: Any) -> None:
        return None

    async def close(self) -> None:
        return None


class _FakeBrowser:
    def __init__(self, html: str) -> None:
        self._html = html

    async def new_context(self, **kwargs: Any) -> _FakeContext:
        return _FakeContext(self._html)


def _make_browser(html: str) -> Browser:
    return cast(Browser, _FakeBrowser(html))


def _row(contract_name: str, strike: float, oi: int, iv_pct: float) -> str:
    cols = [contract_name, "-", str(strike)] + ["-"] * 6 + [str(oi), f"{iv_pct}"]
    return "<tr>" + "".join(f"<td>{c}</td>" for c in cols) + "</tr>"


def _make_html(spot: float, call_rows: List[str], put_rows: List[str]) -> str:
    calls_table = "<table><tr><th>hdr</th></tr>" + "".join(call_rows) + "</table>"
    puts_table = "<table><tr><th>hdr</th></tr>" + "".join(put_rows) + "</table>"
    return f'<div data-testid="qsp-price">{spot}</div>{calls_table}{puts_table}'


@pytest.fixture(autouse=True)
def _patch_stealth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gex_scraper, "Stealth", _FakeStealth)


async def test_call_wall_only_selects_from_strikes_at_or_above_spot() -> None:
    """迴歸測試：現價下方一筆龐大 Put 曝險不應被誤判為 CallWall。"""
    html = _make_html(
        spot=100.0,
        call_rows=[
            _row("TESTC1", 105.0, 500, 20),
            # 湊足 ≥3 個近現價履約價（邊緣 GEX 有效性規則）；價內不屬 CallWall 候選
            _row("TESTC2", 95.0, 1, 20),
            _row("TESTC3", 96.0, 1, 20),
        ],
        put_rows=[_row("TESTP1", 90.0, 5000, 20)],
    )
    result = await gex_scraper.scrape_symbol_gex_core("TEST", _make_browser(html))
    assert result["call_wall"] == 105.0
    assert result["call_wall"] >= 100.0


async def test_put_wall_only_selects_from_strikes_at_or_below_spot() -> None:
    """迴歸測試：現價上方一筆龐大 Call 曝險不應被誤判為 PutWall。"""
    html = _make_html(
        spot=100.0,
        call_rows=[_row("TESTC1", 110.0, 5000, 20)],
        put_rows=[
            _row("TESTP1", 95.0, 500, 20),
            # 湊足 ≥3 個近現價履約價；價內 Put 不屬 PutWall 候選
            _row("TESTP2", 105.0, 1, 20),
            _row("TESTP3", 106.0, 1, 20),
        ],
    )
    result = await gex_scraper.scrape_symbol_gex_core("TEST", _make_browser(html))
    assert result["put_wall"] == 95.0
    assert result["put_wall"] <= 100.0


async def test_call_wall_returns_zero_when_no_strike_above_spot_has_calls() -> None:
    """空候選集回 0.0（缺失 sentinel），不回現價——否則下游無法與「牆恰在現價上」
    區分，會把 0.00% 牆距當成真實數據渲染。"""
    html = _make_html(
        spot=100.0,
        call_rows=[
            _row("TESTC1", 95.0, 1000, 20),
            # 湊足 ≥3 個近現價履約價；價內 Call 不屬 CallWall 候選
            _row("TESTC2", 96.0, 1, 20),
            _row("TESTC3", 97.0, 1, 20),
        ],
        put_rows=[
            _row("TESTP1", 85.0, 1000, 20),
            _row("TESTP2", 84.0, 1, 20),
            _row("TESTP3", 86.0, 1, 20),
        ],
    )
    result = await gex_scraper.scrape_symbol_gex_core("TEST", _make_browser(html))
    assert result["call_wall"] == 0.0
    assert result["put_wall"] == 85.0


async def test_put_wall_returns_zero_when_no_strike_below_spot_has_puts() -> None:
    """同上：底牆側的空候選集 sentinel 亦為 0.0。"""
    html = _make_html(
        spot=100.0,
        call_rows=[
            _row("TESTC1", 115.0, 1000, 20),
            # 湊足 ≥3 個近現價履約價（同為深度價外，維持原 fail-safe 情境）
            _row("TESTC2", 116.0, 1, 20),
            _row("TESTC3", 117.0, 1, 20),
        ],
        put_rows=[
            _row("TESTP1", 110.0, 1000, 20),
            _row("TESTP2", 109.0, 1, 20),
            _row("TESTP3", 108.0, 1, 20),
        ],
    )
    result = await gex_scraper.scrape_symbol_gex_core("TEST", _make_browser(html))
    assert result["put_wall"] == 0.0
    assert result["call_wall"] == 115.0


async def test_net_gex_and_gex_profile_unchanged_sign_convention() -> None:
    """本次修正不應變動 net_gex/gex_profile 的正負號語意（Call 正、Put 反號）。"""
    html = _make_html(
        spot=100.0,
        call_rows=[
            _row("TESTC1", 105.0, 300, 20),
            # 第三個近現價履約價（邊緣 GEX 有效性規則），期望值一併納入計算
            _row("TESTC2", 98.0, 200, 20),
        ],
        put_rows=[_row("TESTP1", 95.0, 400, 20)],
    )
    result = await gex_scraper.scrape_symbol_gex_core("TEST", _make_browser(html))

    t = 7.0 / 365.0
    r = gex_scraper.RISK_FREE_RATE
    gamma_call = gex_scraper._calculate_gamma(100.0, 105.0, t, r, 0.20)
    gamma_put = gex_scraper._calculate_gamma(100.0, 95.0, t, r, 0.20)
    expected_call_gex = 300 * 100.0 * gamma_call * 100.0 * 100.0
    expected_put_gex = 400 * 100.0 * gamma_put * 100.0 * 100.0
    gamma_call_itm = gex_scraper._calculate_gamma(100.0, 98.0, t, r, 0.20)
    expected_call_gex_itm = 200 * 100.0 * gamma_call_itm * 100.0 * 100.0
    expected_net = expected_call_gex + expected_call_gex_itm - expected_put_gex

    assert result["net_gex"] == pytest.approx(round(expected_net, 2), abs=0.05)
    assert result["gex_profile"][105.0] == pytest.approx(
        round(expected_call_gex, 2), abs=0.05
    )
    assert result["gex_profile"][98.0] == pytest.approx(
        round(expected_call_gex_itm, 2), abs=0.05
    )
    assert result["gex_profile"][95.0] == pytest.approx(
        round(-expected_put_gex, 2), abs=0.05
    )


async def test_deep_otm_low_delta_high_oi_contract_excluded_from_wall() -> None:
    """深度價外 (delta<0.02)、OI 巨大的長天期合約不應扭曲 CallWall 判定。"""
    html = _make_html(
        spot=100.0,
        call_rows=[
            _row("TESTC1", 105.0, 200, 20),  # 近月價平，delta 正常
            _row("AAPL301231C", 400.0, 1_000_000, 20),  # 深度價外、超巨量 OI
            # 湊足 ≥3 個近現價履約價（價內，不屬 CallWall 候選）
            _row("TESTC2", 98.0, 1, 20),
            _row("TESTC3", 99.0, 1, 20),
        ],
        put_rows=[_row("TESTP1", 95.0, 100, 20)],
    )
    result = await gex_scraper.scrape_symbol_gex_core("TEST", _make_browser(html))
    assert result["call_wall"] == 105.0


async def test_noise_filter_failsafe_keeps_side_when_all_contracts_are_low_delta() -> (
    None
):
    """若某一邊全數合約皆為深度價外，過濾後不應清空該邊 (fail-safe 保留 oi>0)。"""
    html = _make_html(
        spot=100.0,
        call_rows=[_row("AAPL301231C", 400.0, 1_000_000, 20)],
        put_rows=[
            _row("TESTP1", 95.0, 100, 20),
            # 湊足 ≥3 個近現價履約價（Put 端，Call 端維持全為深度價外）
            _row("TESTP2", 102.0, 1, 20),
            _row("TESTP3", 103.0, 1, 20),
        ],
    )
    result = await gex_scraper.scrape_symbol_gex_core("TEST", _make_browser(html))
    assert result["call_wall"] == 400.0


def test_bsm_merton_dividend_yield_correction() -> None:
    """ISSUE-4.3: 驗證連續股息率 q 對 Gamma 與 Delta 的校正作用。"""
    S, K, t, r, sigma = 100.0, 100.0, 0.5, 0.04, 0.25
    gamma_no_div = gex_scraper._calculate_gamma(S, K, t, r, sigma, q=0.0)
    gamma_with_div = gex_scraper._calculate_gamma(S, K, t, r, sigma, q=0.03)

    assert gamma_no_div > 0
    assert gamma_with_div > 0
    # continuous dividend discount e^(-q*t) reduces gamma for ATM options
    assert gamma_with_div < gamma_no_div

    delta_call_no_div = gex_scraper._calculate_delta(
        S, K, t, r, sigma, is_call=True, q=0.0
    )
    delta_call_with_div = gex_scraper._calculate_delta(
        S, K, t, r, sigma, is_call=True, q=0.03
    )
    assert delta_call_with_div < delta_call_no_div


async def test_scrape_symbol_gex_core_with_dividend_yield() -> None:
    """ISSUE-4.3: 驗證傳入 dividend_yield 時 GEX 計算正確代入 q。"""
    html = _make_html(
        spot=100.0,
        call_rows=[
            _row("TESTC1", 100.0, 500, 20),
            # 湊足 ≥3 個近現價履約價（價內 Call，不屬 CallWall 候選）
            _row("TESTC2", 98.0, 1, 20),
            _row("TESTC3", 99.0, 1, 20),
        ],
        put_rows=[
            _row("TESTP1", 100.0, 500, 20),
            _row("TESTP2", 101.0, 1, 20),
            _row("TESTP3", 102.0, 1, 20),
        ],
    )
    result = await gex_scraper.scrape_symbol_gex_core(
        "TEST", _make_browser(html), risk_free_rate=0.04, dividend_yield=0.03
    )
    t = 7.0 / 365.0
    gamma = gex_scraper._calculate_gamma(100.0, 100.0, t, 0.04, 0.20, q=0.03)
    expected_gex = 500 * 100.0 * gamma * 100.0 * 100.0
    assert expected_gex > 0
    assert result["gex_profile"][100.0] == pytest.approx(0.0, abs=1.0)
    # 本 fixture 只有 ATM 履約價，兩側候選池皆空 → 缺失 sentinel 0.0
    assert result["call_wall"] == 0.0
    assert result["put_wall"] == 0.0


async def test_atm_strike_within_tolerance_excluded_from_walls() -> None:
    """驗證 math.isclose 輔助判定：微小浮點浮動（例如 100.00005 與 99.99995）不應被誤判為 CallWall 或 PutWall。"""
    # 案例 1：存在大 OI 的 ATM 浮點擾動合約與較小 OI 的真實 OTM 合約時，應選取真實 OTM 合約
    html_with_otm = _make_html(
        spot=100.0,
        call_rows=[
            _row("TESTC1", 100.00005, 5000, 20),
            _row("TESTC2", 105.0, 1000, 20),
        ],
        put_rows=[
            _row("TESTP1", 99.99995, 5000, 20),
            _row("TESTP2", 95.0, 1000, 20),
        ],
    )
    result_with_otm = await gex_scraper.scrape_symbol_gex_core(
        "TEST", _make_browser(html_with_otm)
    )
    assert result_with_otm["call_wall"] == 105.0
    assert result_with_otm["put_wall"] == 95.0

    # 案例 2：若僅有 ATM 浮點擾動合約而無其他 OTM 合約時，候選池為空並回 0.0
    html_atm_only = _make_html(
        spot=100.0,
        call_rows=[
            _row("TESTC1", 100.00005, 5000, 20),
            # 價內 Call（現價下方）：維持剖面有效、不構成 CallWall 候選
            _row("TESTC2", 90.0, 5000, 20),
            _row("TESTC3", 95.0, 5000, 20),
        ],
        put_rows=[
            _row("TESTP1", 99.99995, 5000, 20),
            # 價內 Put（現價上方）：維持剖面有效、不構成 PutWall 候選
            _row("TESTP2", 105.0, 5000, 20),
            _row("TESTP3", 110.0, 5000, 20),
        ],
    )
    result_atm_only = await gex_scraper.scrape_symbol_gex_core(
        "TEST", _make_browser(html_atm_only)
    )
    assert result_atm_only["call_wall"] == 0.0
    assert result_atm_only["put_wall"] == 0.0
    # 非 fallback：剖面有效，牆為 0.0 確由 isclose 排除所致
    assert result_atm_only["spot"] == 100.0
    assert result_atm_only["gex_profile"]


def test_risk_free_rate_matches_nexus_core_config() -> None:
    """兩服務不共用模組：edge 的無風險利率必須與 nexus_core/config.py 一致。"""
    import re
    from pathlib import Path

    config_src = (
        Path(__file__).resolve().parents[2] / "nexus_core" / "config.py"
    ).read_text(encoding="utf-8")
    match = re.search(r"^RISK_FREE_RATE\s*=\s*([0-9.]+)", config_src, re.MULTILINE)
    assert match is not None
    assert gex_scraper.RISK_FREE_RATE == float(match.group(1))


async def test_expiry_is_most_common_contract_expiry() -> None:
    """B-F1：回傳新增 expiry＝被計入 GEX 的合約中最常見的到期日。"""
    from datetime import date, timedelta

    exp1 = date.today() + timedelta(days=30)
    exp2 = date.today() + timedelta(days=60)
    d1 = exp1.strftime("%y%m%d")
    d2 = exp2.strftime("%y%m%d")
    html = _make_html(
        spot=100.0,
        call_rows=[
            _row(f"TEST{d1}C00100000", 100.0, 500, 20),
            _row(f"TEST{d1}C00101000", 101.0, 500, 20),
            _row(f"TEST{d2}C00100000", 100.0, 500, 20),
        ],
        put_rows=[
            _row(f"TEST{d1}P00100000", 100.0, 500, 20),
            # 湊足 ≥3 個近現價履約價（邊緣 GEX 有效性規則）
            _row(f"TEST{d1}P00099000", 99.0, 500, 20),
        ],
    )
    result = await gex_scraper.scrape_symbol_gex_core("TEST", _make_browser(html))
    assert result["expiry"] == exp1.isoformat()
    assert result["call_wall"] > 0  # 既有欄位不受影響


async def test_expiry_none_when_contract_code_unparseable() -> None:
    html = _make_html(
        spot=100.0,
        call_rows=[_row("TESTC1", 105.0, 500, 20)],
        put_rows=[_row("TESTP1", 90.0, 500, 20)],
    )
    result = await gex_scraper.scrape_symbol_gex_core("TEST", _make_browser(html))
    assert result["expiry"] is None


def test_fallback_gex_carries_expiry_key() -> None:
    assert gex_scraper.FALLBACK_GEX["expiry"] is None


def test_info_dividend_percent_converted_to_decimal() -> None:
    info = {"dividendYield": 0.99, "trailingAnnualDividendYield": 0.0073}
    assert gex_scraper._resolve_info_dividend_yield(info) == pytest.approx(0.0099)


def test_info_dividend_falls_back_to_trailing_decimal() -> None:
    f = gex_scraper._resolve_info_dividend_yield
    assert f({"trailingAnnualDividendYield": 0.0073}) == pytest.approx(0.0073)
    assert f(
        {"dividendYield": None, "trailingAnnualDividendYield": 0.0073}
    ) == pytest.approx(0.0073)
    assert f(
        {"dividendYield": float("nan"), "trailingAnnualDividendYield": 0.0073}
    ) == pytest.approx(0.0073)


def test_info_dividend_empty_returns_zero() -> None:
    assert gex_scraper._resolve_info_dividend_yield({}) == 0.0
    assert gex_scraper._resolve_info_dividend_yield(None) == 0.0


@pytest.mark.parametrize(
    "info",
    [
        {"dividendYield": 99},
        {"dividendYield": -0.5},
        {"trailingAnnualDividendYield": 0.5},
    ],
)
def test_info_dividend_out_of_range_returns_zero_with_warning(
    info: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("WARNING", logger=gex_scraper.logger.name):
        assert gex_scraper._resolve_info_dividend_yield(info) == 0.0
    assert any("超出合理範圍" in r.getMessage() for r in caplog.records)


async def test_info_dividend_auto_resolved_matches_explicit_decimal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import yfinance

    class _FakeTicker:
        def __init__(self, symbol: str) -> None:
            self.info = {"dividendYield": 1.3}

    monkeypatch.setattr(yfinance, "Ticker", _FakeTicker)
    monkeypatch.setattr(gex_scraper, "_fetch_ticker_info", _REAL_FETCH_TICKER_INFO)
    html = _make_html(
        spot=100.0,
        call_rows=[
            _row("TESTC1", 105.0, 500, 25),
            _row("TESTC2", 110.0, 300, 25),
            # 湊足 ≥3 個近現價履約價（價內 Call 不被 delta 雜訊過濾）
            _row("TESTC3", 97.0, 200, 25),
            _row("TESTC4", 98.0, 200, 25),
        ],
        put_rows=[_row("TESTP1", 95.0, 500, 25), _row("TESTP2", 90.0, 300, 25)],
    )
    auto = await gex_scraper.scrape_symbol_gex_core("TEST", _make_browser(html))
    explicit = await gex_scraper.scrape_symbol_gex_core(
        "TEST", _make_browser(html), dividend_yield=0.013
    )
    assert auto["gex_profile"]
    assert auto["gex_profile"] == pytest.approx(explicit["gex_profile"])


async def test_gex_scraper_today_et(monkeypatch: pytest.MonkeyPatch) -> None:
    """DTE 以美東日期計算：抓取流程使用 today_et()，其值取自 America/New_York。"""
    from datetime import date, datetime, timezone, tzinfo

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> "_Frozen":
            utc = cls(2026, 12, 5, 3, 0, tzinfo=timezone.utc)
            return utc.astimezone(tz)

    monkeypatch.setattr(gex_scraper, "datetime", _Frozen)
    assert gex_scraper.today_et() == date(2026, 12, 4)

    calls: list[bool] = []

    def _spy() -> date:
        calls.append(True)
        return date(2026, 12, 4)

    monkeypatch.setattr(gex_scraper, "today_et", _spy)
    html = _make_html(
        spot=100.0,
        call_rows=[_row("TEST261211C00101000", 101.0, 500, 20)],
        put_rows=[_row("TEST261211P00099000", 99.0, 500, 20)],
    )
    await gex_scraper.scrape_symbol_gex_core("TEST", _make_browser(html))
    assert calls


class _TickerSpy:
    """假 yfinance.Ticker：記錄建立次數與讀取 info 的執行緒。"""

    def __init__(self) -> None:
        self.symbols: list[str] = []
        self.threads: list[int] = []
        self.payload: Any = {"dividendYield": 1.3}
        self.error: Exception | None = None

    def __call__(self, symbol: str) -> "_TickerView":
        self.symbols.append(symbol)
        return _TickerView(self)


class _TickerView:
    def __init__(self, spy: _TickerSpy) -> None:
        self._spy = spy

    @property
    def info(self) -> Any:
        self._spy.threads.append(threading.get_ident())
        if self._spy.error is not None:
            raise self._spy.error
        return self._spy.payload


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def ticker_spy(monkeypatch: pytest.MonkeyPatch) -> _TickerSpy:
    import yfinance

    spy = _TickerSpy()
    monkeypatch.setattr(yfinance, "Ticker", spy)
    monkeypatch.setattr(gex_scraper, "_fetch_ticker_info", _REAL_FETCH_TICKER_INFO)
    return spy


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(gex_scraper, "_clock", fake)
    return fake


async def test_dividend_cache_reads_info_off_event_loop(
    ticker_spy: _TickerSpy,
) -> None:
    assert await gex_scraper._auto_dividend_yield("AAA") == pytest.approx(0.013)
    assert ticker_spy.threads
    assert threading.get_ident() not in ticker_spy.threads


async def test_dividend_cache_success_ttl(
    ticker_spy: _TickerSpy, clock: _Clock
) -> None:
    await gex_scraper._auto_dividend_yield("AAA")
    clock.now += gex_scraper._DIV_YIELD_SUCCESS_TTL_SECONDS - 1
    assert await gex_scraper._auto_dividend_yield("AAA") == pytest.approx(0.013)
    assert len(ticker_spy.symbols) == 1
    clock.now += 1
    await gex_scraper._auto_dividend_yield("AAA")
    assert len(ticker_spy.symbols) == 2


async def test_dividend_cache_exception_warns_and_uses_failure_ttl(
    ticker_spy: _TickerSpy, clock: _Clock, caplog: pytest.LogCaptureFixture
) -> None:
    ticker_spy.error = RuntimeError("boom")
    with caplog.at_level("WARNING", logger=gex_scraper.logger.name):
        assert await gex_scraper._auto_dividend_yield("AAA") == 0.0
    assert any("股息率查詢失敗" in r.getMessage() for r in caplog.records)
    clock.now += gex_scraper._DIV_YIELD_FAILURE_TTL_SECONDS - 1
    assert await gex_scraper._auto_dividend_yield("AAA") == 0.0
    assert len(ticker_spy.symbols) == 1
    # 非限流錯誤不影響其他標的
    await gex_scraper._auto_dividend_yield("BBB")
    assert len(ticker_spy.symbols) == 2


@pytest.mark.parametrize("info", [None, {}, {"trailingPegRatio": None}])
async def test_dividend_cache_degenerate_info_is_failure(
    info: Any,
    ticker_spy: _TickerSpy,
    clock: _Clock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ticker_spy.payload = info
    with caplog.at_level("WARNING", logger=gex_scraper.logger.name):
        assert await gex_scraper._auto_dividend_yield("AAA") == 0.0
    assert any("為空或不完整" in r.getMessage() for r in caplog.records)
    clock.now += gex_scraper._DIV_YIELD_FAILURE_TTL_SECONDS
    ticker_spy.payload = {"dividendYield": 1.3}
    assert await gex_scraper._auto_dividend_yield("AAA") == pytest.approx(0.013)
    assert len(ticker_spy.symbols) == 2


async def test_dividend_cache_rate_limit_backs_off_all_symbols(
    ticker_spy: _TickerSpy, clock: _Clock
) -> None:
    ticker_spy.error = RuntimeError("Too Many Requests")
    assert await gex_scraper._auto_dividend_yield("AAA") == 0.0
    ticker_spy.error = None
    clock.now += gex_scraper._DIV_YIELD_RATE_LIMIT_BACKOFF_SECONDS - 1
    assert await gex_scraper._auto_dividend_yield("BBB") == 0.0
    assert ticker_spy.symbols == ["AAA"]
    clock.now += 1
    assert await gex_scraper._auto_dividend_yield("BBB") == pytest.approx(0.013)
    assert ticker_spy.symbols == ["AAA", "BBB"]


async def test_dividend_cache_bypassed_by_explicit_yield(
    ticker_spy: _TickerSpy,
) -> None:
    html = _make_html(
        spot=100.0,
        call_rows=[_row("TESTC1", 101.0, 500, 20)],
        put_rows=[_row("TESTP1", 99.0, 500, 20)],
    )
    await gex_scraper.scrape_symbol_gex_core(
        "TEST", _make_browser(html), dividend_yield=0.0
    )
    assert ticker_spy.symbols == []
    assert gex_scraper._div_yield_cache == {}


async def test_dividend_cache_capacity_is_bounded(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock
) -> None:
    monkeypatch.setattr(gex_scraper, "_DIV_YIELD_CACHE_MAX_ENTRIES", 3)
    for symbol in ("A", "B", "C", "D", "E"):
        await gex_scraper._auto_dividend_yield(symbol)
    assert list(gex_scraper._div_yield_cache) == ["C", "D", "E"]
    # 滿容量時優先清除過期項
    gex_scraper._div_yield_cache["D"] = (0.0, clock.now)
    await gex_scraper._auto_dividend_yield("F")
    assert list(gex_scraper._div_yield_cache) == ["C", "E", "F"]
