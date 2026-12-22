"""報告輸出：results.json + report.md (繁中) + manifest.json。

路徑限制：只允許寫入 `{out_dir}/calibration/` 之下；任何解析後落在外面的路徑
一律拒絕 (測試強制)。本模組是整個 calibration 套件唯一會寫檔的地方 (快取除外)。
"""

import json
import math
import subprocess
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from calibration.config import CalibrationConfig
from calibration.forward_log import EXIT_BREAKDOWN_EXCLUDED_SYMBOLS
from calibration.parameter_registry import ParameterResult

SCHEMA_VERSION = 1


class UnsafeOutputPathError(ValueError):
    pass


def resolve_output_dir(out_dir: Path, stamp: str) -> Path:
    base = (Path(out_dir) / "calibration").resolve()
    target = (base / stamp).resolve()
    if base not in target.parents:
        raise UnsafeOutputPathError(f"輸出路徑不在 {base} 之下: {target}")
    return target


def _git_sha() -> Optional[str]:
    try:
        return (
            subprocess.run(
                ["git", "rev-parse", "--short", "HEAD"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            ).stdout.strip()
            or None
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _jsonable(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, Path):
        return str(value)
    if hasattr(value, "item"):  # numpy scalar
        return _jsonable(value.item())
    return value


def build_results(
    cfg: CalibrationConfig,
    parameters: Sequence[ParameterResult],
    event_tables: Sequence[dict[str, Any]],
    data_coverage: dict[str, Any],
    forward: Optional[dict[str, Any]] = None,
    generated_at: Optional[str] = None,
) -> dict[str, Any]:
    config_dict = asdict(cfg)
    config_dict.pop("cache_dir", None)
    config_dict.pop("out_dir", None)
    payload: dict[str, Any] = _jsonable(
        {
            "schema_version": SCHEMA_VERSION,
            "generated_at": generated_at or datetime.now(timezone.utc).isoformat(),
            "git_sha": _git_sha(),
            "config": config_dict,
            "data_coverage": data_coverage,
            "parameters": [asdict(p) for p in parameters],
            "event_tables": list(event_tables),
            "forward_collection": forward,
        }
    )
    return payload


def _fmt(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.3f}"
    if isinstance(value, (list, tuple)) and len(value) == 2:
        return f"[{_fmt(value[0])}, {_fmt(value[1])}]"
    return str(value)


def _fmt_ci(value: Any, ci: Any) -> str:
    """`0.156 [0.100, 0.220]`；無 CI 時 CI 欄顯示 `—`。"""
    return f"{_fmt(value)} {_fmt(ci)}"


def _render_regime_breakdown(forward: dict[str, Any]) -> list[str]:
    rows = forward.get("regime_breakdown") or []
    if not rows:
        return []
    lines = [
        "",
        "### 體制分組 (REGIME_CLASSIFIER)",
        "",
        "Regime III／III-B 自 v1.16.0 起不再是多頭進場閘門（建倉改由擠壓規則判定），"
        "分類器 decision=1 不等於進場，請依體制解讀。",
        "",
        "| 體制 | 來源 | n | 交易日數 | 勝率 | 逆向 | 逾時 | 期望值 [95% CI] | 狀態 |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        exp = _fmt(r["expectancy"])
        if r.get("expectancy_ci"):
            exp += f" {_fmt(r['expectancy_ci'])}"
        lines.append(
            f"| {r['regime']} | {r['source']} | {r['n']} | {r['n_dates']} "
            f"| {_fmt(r['win_rate'])} | {_fmt(r['adverse_rate'])} "
            f"| {_fmt(r['timeout_rate'])} | {exp} | {r['status']} |"
        )
    return lines


def _tier_text(counts: dict[str, Any]) -> str:
    tiers = counts.get("by_tier") or {}
    return "、".join(
        f"等級{t}＝{tiers.get(t, tiers.get(str(t), 0))}" for t in (1, 2, 3)
    )


def _render_squeeze_block(title: str, data: dict[str, Any]) -> list[str]:
    g1, g2 = data.get("g1") or {}, data.get("g2") or {}
    lines = [
        f"**{title}**",
        "",
        f"- G.1 獨立事件：{g1.get('independent_events', 0)}（{_tier_text(g1)}）；"
        f"達標：{_flag(g1.get('g1_passed'))}（需 ≥ 30 且各等級 ≥ 5）",
    ]
    if g1.get("t1_since"):
        raw = g1.get("unsegmented") or {}
        lines.append(
            f"  - T1 窗口切分（§5.8 G）：等級1 僅計 {g1['t1_since']} 起；"
            f"排除起日前的等級1 決策列 {g1.get('t1_excluded_rows', 0)} 筆；"
            f"未切分（參考，不參與判定）：獨立事件 {raw.get('independent_events', 0)}"
            f"（{_tier_text(raw)}）、達標：{_flag(raw.get('g1_passed'))}"
        )
    if g2.get("status") == "價格不可得":
        lines.append("- G.2 20 日超額報酬：價格不可得")
    else:
        extra = f"；{g2['status']}" if g2.get("status") else ""
        if g2.get("g2_passed") is None and g2.get("status"):
            verdict = g2["status"]
        else:
            verdict = f"達標：{_flag(g2.get('g2_passed'))}{extra}"
        lines.append(
            f"- G.2 20 日超額報酬：處理組 n={g2.get('n_treat', 0)}、對照組 n={g2.get('n_control', 0)}、"
            f"待滿 20 日 {g2.get('pending', 0)}；超額 {_fmt(g2.get('excess'))} "
            f"{_fmt(g2.get('excess_ci'))}、t={_fmt(g2.get('t_stat'))}；"
            f"{verdict}"
        )
    if "control_excluded_other_source" in g2:
        lines.append(
            "  - G.2 對照組：已排除其他來源（含 `SYMBOL_VIEW`）有進場紀錄的 (標的, 日) "
            f"{g2['control_excluded_other_source']} 組"
        )
    strata = g2.get("strata")
    if strata:
        lines += _render_squeeze_strata(strata)
    if data.get("g3"):
        lines.append(f"- G.3 判讀：{data['g3']}")
    lines += _render_shadow_vetoes(data.get("shadow_vetoes"))
    lines.append("")
    return lines


def _render_shadow_vetoes(shadow: Any) -> list[str]:
    if not shadow:
        return []
    lines = ["- 影子否決分組（僅參考，判定不動）："]
    if not isinstance(shadow, dict):
        return lines + [f"  - {shadow}"]
    for e in shadow.values():
        lines.append(
            f"  - {e.get('label')}：成立 n={e.get('n_flag', 0)}／放行 n={e.get('n_pass', 0)}"
            f"／無資料 n={e.get('n_null', 0)}；差 {_fmt(e.get('diff'))} {_fmt(e.get('ci'))}；"
            f"{e.get('verdict')}"
        )
    return lines


def _render_squeeze_strata(strata: dict[str, Any]) -> list[str]:
    tag = "（參考，不影響達標判定）"
    m = strata.get("日期匹配") or {}
    lines = [
        f"  - G.2 日期匹配{tag}：超額 {_fmt(m.get('excess'))} {_fmt(m.get('excess_ci'))}、"
        f"n={m.get('n', 0)}、交易日數 {m.get('n_dates', 0)}、"
        f"無同日對照 {m.get('no_same_day_control', 0)}"
    ]
    layered = strata.get("市況分層")
    if not isinstance(layered, dict):
        lines.append(f"  - G.2 市況分層{tag}：{layered or '基準價格不可得'}")
        return lines
    for st in ("下跌", "盤整", "上漲"):
        e = layered.get(st)
        if not e:
            continue
        extra = f"；{e['status']}" if e.get("status") else ""
        lines.append(
            f"  - G.2 市況分層「{st}」{tag}：處理組 n={e.get('n_treat', 0)}、"
            f"對照組 n={e.get('n_control', 0)}；超額 {_fmt(e.get('excess'))} "
            f"{_fmt(e.get('excess_ci'))}{extra}"
        )
    if layered.get("pending_benchmark"):
        lines.append(
            f"  - G.2 市況分層：基準報酬未滿 20 日而排除 {layered['pending_benchmark']} 筆"
        )
    return lines


def _flag(value: Any) -> str:
    return "—" if value is None else ("是" if value else "否")


def _render_gamma_flip_materiality(data: Any) -> list[str]:
    """Gamma Flip 雜訊交叉 vs 重要交叉研究 (docs §5.13)；缺值或字串照實呈現。"""
    if data is None:
        return []
    lines = ["**Gamma Flip 重要性 (ρ)**", ""]
    if not isinstance(data, dict):
        return lines + [f"- {data}", ""]
    lines.append(f"- 呈現層門檻 ρ = {_fmt(data.get('threshold'))}")
    if data.get("since"):
        lines.append(
            f"- 樣本起日 {data['since']}（edge 股息率修正，microstructure/03 §5.w）；"
            f"排除起日前 {data.get('n_excluded_before_since', 0)} 列"
        )
    groups = data.get("groups")
    if isinstance(groups, dict) and groups:
        lines += [
            "",
            "| 分組 | n | 交易日數 | 勝率 | 逆向先觸及 [95% CI] |",
            "|---|---|---|---|---|",
        ]
        for name, g in groups.items():
            g = g if isinstance(g, dict) else {}
            lines.append(
                f"| {name} | {_fmt(g.get('n'))} | {_fmt(g.get('n_dates'))} "
                f"| {_fmt(g.get('win_rate'))} "
                f"| {_fmt_ci(g.get('adverse_rate'), g.get('adverse_ci95'))} |"
            )
    quartiles = data.get("ratio_quartiles")
    if isinstance(quartiles, list) and quartiles:
        lines += [
            "",
            "| ρ 區間 | n | 交易日數 | 勝率 [95% CI] | 逆向先觸及 [95% CI] | 狀態 |",
            "|---|---|---|---|---|---|",
        ]
        for r in quartiles:
            lines.append(
                f"| {r.get('bucket')} | {_fmt(r.get('n'))} | {_fmt(r.get('n_dates'))} "
                f"| {_fmt_ci(r.get('win_rate'), r.get('win_ci95'))} "
                f"| {_fmt_ci(r.get('adverse_rate'), r.get('adverse_ci95'))} "
                f"| {_fmt(r.get('status'))} |"
            )
    if data.get("判讀"):
        lines += ["", f"- 判讀：{data['判讀']}"]
    lines.append("")
    return lines


def _render_squeeze_flip_check(check: Optional[dict[str, Any]]) -> list[str]:
    if not check:
        return []
    lines = ["", "### 擠壓乾跑翻轉檢核 (§5.8 G)", ""]
    if check.get("status"):
        return lines + [f"- {check['status']}", ""]
    lines += _render_squeeze_block(
        f"主結果（`{check.get('primary_source')}`，n 列={check.get('n_rows', 0)}）",
        check.get("primary") or {},
    )
    allsrc = check.get("all_sources") or {}
    lines += _render_squeeze_block(
        f"全部來源（參考，含 `SYMBOL_VIEW`，不參與達標判定；n 列={allsrc.get('n_rows', 0)}）",
        allsrc,
    )
    lines += [f"- {check.get('g4_reminder')}", "", f"**{check.get('footer')}**", ""]
    return lines


def _format_forward_section_line(section: Mapping[str, Any]) -> str:
    line = (
        f"- `{section['evaluator']}` decision={section['decision']}："
        f"n={section['n']}，{section.get('status')}"
    )
    if section.get("status") == "OK":
        line += (
            f"，勝率 {_fmt(section.get('win_rate'))}"
            f"，期望值 {_fmt(section.get('expectancy'))}R"
        )
    return line


def render_markdown(results: dict[str, Any]) -> str:
    lines = [
        "# 回測校準報告",
        "",
        f"- 產出時間：{results['generated_at']}",
        f"- git：`{results.get('git_sha') or 'unknown'}`",
        "- ⚠️ 本報告只提供建議值；**任何常數變更都必須人工審核後另開 PR**，工具不會修改程式碼。",
        "",
        "## 參數建議",
        "",
        "| 參數 | 現行值 | 估計值 | 95% CI | n | 交易日數 | 樣本外一致 | 充足 | 建議值 | 護欄 |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for p in results["parameters"]:
        lines.append(
            f"| `{p['name']}` | {_fmt(p['current'])} | {_fmt(p['estimate'])} | {_fmt(p['ci95'])} "
            f"| {p['n']} | {p['n_dates']} | {'✅' if p['oos_agrees'] else '❌'} "
            f"| {'✅' if p['sufficient'] else '❌'} | {_fmt(p['proposed'])} | {p.get('guardrail_applied') or '—'} |"
        )
    lines += ["", "## 參數明細", ""]
    for p in results["parameters"]:
        lines.append(f"### `{p['name']}`")
        lines.append("")
        lines.append(f"- 程式碼位置：`{p['code_path']}`")
        lines.append(f"- 方法：{p['method']}")
        for note in p.get("notes") or []:
            lines.append(f"- {note}")
        lines.append("")
    lines += [
        "## 事件統計",
        "",
        "| 事件類型 | 方向 | n | 交易日數 | 勝率 | 期望值 (R) | 95% CI |",
        "|---|---|---|---|---|---|---|",
    ]
    for t in results["event_tables"]:
        lines.append(
            f"| {t['event_type']} | {t['side']} | {t['n']} | {t['n_dates']} | {_fmt(t['win_rate'])} "
            f"| {_fmt(t['expectancy'])} | {_fmt(t['expectancy_ci'])} |"
        )
    forward = results.get("forward_collection")
    if forward:
        lines += [
            "",
            "## 前向蒐集 (production 評估紀錄)",
            "",
            f"- 狀態：{forward.get('status')}",
            f"- 已標註：{forward.get('total_labeled')}",
        ]
        for s in forward.get("sections", []):
            lines.append(_format_forward_section_line(s))
        special_summary = forward.get("special_settlement_summary") or {}
        if special_summary.get("n_rows", 0) > 0 and bool(
            special_summary.get("sections")
        ):
            date_items = [
                f"{day}（{desc}）"
                for day, desc in sorted((special_summary.get("dates") or {}).items())
            ]
            lines += [
                "",
                "### 特殊結算／指數調整日獨立統計",
                "",
                f"- 標記：{special_summary.get('tag', '')}",
                f"- 筆數：{special_summary.get('n_rows', 0)}",
                f"- 日期：{'、'.join(date_items) if date_items else '無'}",
            ]
            for s in special_summary.get("sections", []):
                lines.append(_format_forward_section_line(s))
        exit_tiers = forward.get("exit_tiers") or []
        if exit_tiers:
            lines += [
                "",
                "### 出場分層洗盤率 (EXIT_*)",
                "",
                "訊號正確＝平倉後價格先朝不利原部位的方向觸及 1.5×ATR₁D；"
                "洗盤＝反向先觸及 (被掃出後價格回到原方向)。",
                "",
                "| evaluator | 顧問持倉 | n | 標的數 | 交易日數 | 訊號正確 | 洗盤 | 逾時 | 5 日報酬中位數 | 狀態 |",
                "|---|---|---|---|---|---|---|---|---|---|",
            ]
            for e in exit_tiers:
                lines.append(
                    f"| `{e['evaluator']}` | {'是' if e['advisory'] else '否'} | {e['n']} "
                    f"| {_fmt(e.get('n_symbols'))} | {_fmt(e.get('n_dates'))} "
                    f"| {_fmt(e['correct_rate'])} | {_fmt(e['washout_rate'])} "
                    f"| {_fmt(e['timeout_rate'])} | {_fmt(e['median_fwd_ret_5d'])} "
                    f"| {e['status']} |"
                )
            excluded = forward.get("exit_tiers_excluded")
            if excluded is not None:
                lines += [
                    "",
                    f"已排除現金等價標的 ({'／'.join(sorted(EXIT_BREAKDOWN_EXCLUDED_SYMBOLS))}) 的 EXIT_* 列 {excluded} 筆，不計入上表。",
                ]
    lines += _render_regime_breakdown(forward or {})
    lines += _render_squeeze_flip_check((forward or {}).get("squeeze_flip_check"))
    studies = (forward or {}).get("threshold_studies") or {}
    if studies:
        lines += [
            "",
            "### 門檻前向驗證 (docs §5.13)",
            "",
            "狀態 OK 只代表 n ≥ 100；同一交易日的樣本高度相關，有效樣本約等於交易日數。",
            "",
        ]
        if forward and forward.get("gex_since"):
            lines += [
                f"- 牆體深度比與牆距分佈：樣本起日 {forward['gex_since']}"
                "（edge 股息率修正，microstructure/03 §5.w）；"
                f"排除起日前 {forward.get('n_excluded_before_gex_since', 0)} 列",
                "",
            ]
        canonical = studies.get("skew_canonical_dates")
        if isinstance(canonical, dict):
            lines += [
                "- Skew 門檻 `CANONICAL` 紀錄交易日數："
                f"{canonical.get('n_dates')}／{canonical.get('min_dates')}"
                f"（以實際紀錄日計，§5.13）；{canonical.get('status')}",
                "",
            ]
        for name, title in (
            ("wall_depth_ratio", "牆體深度比四分位 (D-04)"),
            ("skew_percentile", "Skew 分位區間"),
        ):
            data = studies.get(name)
            lines.append(f"**{title}**")
            lines.append("")
            if data is None or isinstance(data, str):
                lines += [f"- {data or '無資料'}", ""]
                continue
            groups: list[tuple[str, Any]] = (
                list(data.items()) if isinstance(data, dict) else [("", data)]
            )
            for group, rows in groups:
                if group:
                    lines.append(f"- 母體來源 `{group}`")
                lines += [
                    "",
                    "| 區間 | n | 交易日數 | 勝率 [95% CI] | 逆向先觸及 [95% CI] | 狀態 |",
                    "|---|---|---|---|---|---|",
                ]
                for r in rows:
                    lines.append(
                        f"| {r['bucket']} | {r['n']} | {_fmt(r.get('n_dates'))} "
                        f"| {_fmt_ci(r['win_rate'], r.get('win_ci95'))} "
                        f"| {_fmt_ci(r['adverse_rate'], r.get('adverse_ci95'))} | {r['status']} |"
                    )
                lines.append("")
        lines += _render_gamma_flip_materiality(studies.get("gamma_flip_materiality"))
        by_ev = studies.get("skew_percentile_by_evaluator")
        if isinstance(by_ev, dict):
            lines += ["**Skew 分位區間（依評估器拆分）**", ""]
            for ev_name, per_source in by_ev.items():
                lines.append(f"- 評估器 `{ev_name}`")
                if isinstance(per_source, str):
                    lines += [f"  - {per_source}", ""]
                    continue
                for src, rows in per_source.items():
                    lines += [
                        "",
                        f"  母體來源 `{src}`",
                        "",
                        "| 區間 | n | 交易日數 | 勝率 [95% CI] | 逆向先觸及 [95% CI] | 狀態 |",
                        "|---|---|---|---|---|---|",
                    ]
                    for r in rows:
                        lines.append(
                            f"| {r['bucket']} | {r['n']} | {_fmt(r.get('n_dates'))} "
                            f"| {_fmt_ci(r['win_rate'], r.get('win_ci95'))} "
                            f"| {_fmt_ci(r['adverse_rate'], r.get('adverse_ci95'))} | {r['status']} |"
                        )
                lines.append("")
    lines += [
        "",
        "## 限制與警語",
        "",
        "- **倖存者偏差**：標的池取自現在的 watchlist／持倉與固定流動性清單，已下市或被移出的標的不在樣本內。",
        "- **GEX 代理薄弱**：歷史 GEX 不存在，Put Wall／Gamma Flip／次級負 GEX 節點全以純價格代理 (前 10/60 日高低點、SMA20)。GEX 相關常數的調整必須等待前向蒐集資料，本報告的相關建議僅供參考。",
        "- **RSI 週期代理**：分類器使用 15m RSI，離線研究以 1h RSI 代理 (yfinance 15m 僅 60 天)；ATR₁₅ₘ 以 ATR₁ₕ/2 近似。",
        "- **未模擬選擇權損益**：只標註標的價格路徑，不含權利金、Theta、IV Crush 與滑價。",
        "- **多重比較**：RSI 門檻掃描的訓練期最佳值有偏高傾向，須以樣本外一致性為準。",
        "",
        "## 重現",
        "",
        "```",
        "cd nexus_core",
        'docker compose run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp nexus-seeker python -m calibration fetch --max-symbols 40',
        'docker compose run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp nexus-seeker '
        f"python -m calibration run --offline --seed {results['config'].get('seed')}",
        "```",
        "",
    ]
    return "\n".join(lines)


def write_report(
    cfg: CalibrationConfig,
    results: dict[str, Any],
    manifest: dict[str, Any],
    stamp: Optional[str] = None,
) -> Path:
    stamp = stamp or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    target = resolve_output_dir(cfg.out_dir, stamp)
    target.mkdir(parents=True, exist_ok=True)
    (target / "results.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    (target / "report.md").write_text(render_markdown(results), encoding="utf-8")
    (target / "manifest.json").write_text(
        json.dumps(_jsonable(manifest), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return target


def write_study_report(
    out_dir: Path,
    name: str,
    result: dict[str, Any],
    markdown: Optional[str] = None,
) -> Path:
    """研究型子命令 (micro-report / skew-proxy / notif-report) 的輸出：
    {out_dir}/calibration/{name}_{stamp}/results.json（有 `markdown` 時另寫 report.md）。"""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    target = resolve_output_dir(out_dir, f"{name}_{stamp}")
    target.mkdir(parents=True, exist_ok=True)
    path = target / "results.json"
    path.write_text(
        json.dumps(_jsonable(result), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if markdown is not None:
        (target / "report.md").write_text(markdown, encoding="utf-8")
    return path
