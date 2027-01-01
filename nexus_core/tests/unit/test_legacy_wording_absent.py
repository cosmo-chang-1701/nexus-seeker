"""正式程式碼的字串常數（含 docstring）不得出現已停用的舊稱。"""

import ast
import re
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_PACKAGES = ("cogs", "market_analysis", "services", "database")
# 「通道 1/2/3/4」及全形斜線寫法皆由第一項涵蓋
_FORBIDDEN = re.compile(
    r"通道\s*[123１２３]|方案\s*B|安全提領紅線|MDD\s*(?:≤|<=)\s*7\.5%"
)


def _violations(source: str) -> list[str]:
    return [
        node.value
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and _FORBIDDEN.search(node.value)
    ]


@pytest.mark.parametrize("package", _PACKAGES)
def test_no_legacy_wording(package: str) -> None:
    files = sorted((_ROOT / package).rglob("*.py"))
    assert files
    found = [
        f"{path.relative_to(_ROOT)}: {text!r}"
        for path in files
        for text in _violations(path.read_text(encoding="utf-8"))
    ]
    assert not found, "\n".join(found)


@pytest.mark.parametrize(
    "text",
    [
        "通道 1",
        "通道2",
        "通道 3",
        "通道 1/2/3/4",
        "通道 1／2／3／4",
        "方案 B",
        "安全提領紅線",
        "MDD ≤ 7.5%",
        "MDD <= 7.5%",
    ],
)
def test_detector_flags_legacy_wording(text: str) -> None:
    assert _violations(f"x = {text!r}") == [text]
    assert _violations(f'x = f"{{n}}｜{text}"')


@pytest.mark.parametrize(
    "text", ["通道 4", "Tier 1", "第 0 段探針", "RS 龍頭零股", "現金提領跑道"]
)
def test_detector_allows_current_wording(text: str) -> None:
    assert _violations(f"x = {text!r}") == []
