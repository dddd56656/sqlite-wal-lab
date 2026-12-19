"""Markdown, JSON, and zero-CDN interactive HTML Lab Dashboard renderers."""

from __future__ import annotations

import html
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .db import runtime_env
from .scenarios import ScenarioComparison


def _esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def build_bundle(
    scenarios: list[ScenarioComparison] | list[dict[str, Any]] | None = None,
    benchmark: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble a JSON-serializable lab bundle for reporting."""
    serialized_scenarios: list[dict[str, Any]] = []
    if scenarios:
        for item in scenarios:
            if isinstance(item, ScenarioComparison):
                serialized_scenarios.append(item.to_dict())
            else:
                serialized_scenarios.append(item)
    return {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "env": runtime_env(),
        "scenarios": serialized_scenarios,
        "benchmark": benchmark,
    }


def render_json(bundle: dict[str, Any]) -> str:
    """Render lab bundle as formatted UTF-8 JSON."""
    return json.dumps(bundle, ensure_ascii=False, indent=2)


def render_markdown(bundle: dict[str, Any]) -> str:
    """Render a crisp Markdown report covering scenarios and PRAGMA benchmarks."""
    env = bundle.get("env", {})
    generated_at = bundle.get("generated_at", "")
    scenarios: list[dict[str, Any]] = bundle.get("scenarios") or []
    benchmark: dict[str, Any] | None = bundle.get("benchmark")

    lines: list[str] = [
        "# sqlite-wal-lab 实验报告",
        "",
        f"- **生成时间**: `{generated_at}`",
        f"- **Python**: `{env.get('python_version', 'unknown')}` | **SQLite**: `{env.get('sqlite_version', 'unknown')}`",
        f"- **平台**: `{env.get('platform', 'unknown')}` (`{env.get('machine', 'unknown')}`)",
        "",
    ]

    if scenarios:
        broken_total = sum((s.get("broken") or {}).get("defects", 0) for s in scenarios)
        fixed_total = sum((s.get("fixed") or {}).get("defects", 0) for s in scenarios)
        lines.extend(
            [
                "## 1. 六大并发陷阱 BROKEN vs FIXED 汇总",
                "",
                f"- **场景数**: {len(scenarios)} | **`BROKEN` 总缺陷**: `{broken_total}` | **`FIXED` 总缺陷**: `{fixed_total}`",
                "",
                "| 场景 | 并发度 | `BROKEN` 缺陷 | `BROKEN` 实测 | `FIXED` 缺陷 | `FIXED` 实测 | 结论 |",
                "| :--- | :---: | :---: | :--- | :---: | :--- | :---: |",
            ]
        )
        for s in scenarios:
            b = s.get("broken") or {}
            f = s.get("fixed") or {}
            threads = f.get("threads", b.get("threads", "-"))
            status = "PASS (0 缺陷)" if f.get("passed") else ("FAIL" if f else "BROKEN-ONLY")
            lines.append(
                f"| `{s['scenario']}` ({s['title']}) | {threads} | "
                f"**{b.get('defects', '-')}** | {b.get('actual', '-')} | "
                f"**{f.get('defects', '-')}** | {f.get('actual', '-')} | {status} |"
            )

        lines.extend(["", "## 2. 根因、不变量与修复对比", ""])
        for s in scenarios:
            b = s.get("broken") or {}
            f = s.get("fixed") or {}
            lines.extend(
                [
                    f"### `{s['scenario']}` — {s['title']}",
                    "",
                    f"- **场景**: {s['summary']}",
                    f"- **不变量**: {s['invariant']}",
                    f"- **根因**: {s['root_cause']}",
                    f"- **修复策略**: {s['fix_strategy']}",
                    f"- **实测**: `BROKEN` defects={b.get('defects', '-')}, busy={b.get('busy_errors', '-')}, "
                    f"elapsed={b.get('elapsed_ms', '-')}ms | "
                    f"`FIXED` defects={f.get('defects', '-')}, retries={f.get('retries', '-')}, "
                    f"busy={f.get('busy_errors', '-')}, elapsed={f.get('elapsed_ms', '-')}ms",
                    "",
                    "**BROKEN**:",
                    "```python",
                    str(s.get("broken_code", "")),
                    "```",
                    "",
                    "**FIXED**:",
                    "```python",
                    str(s.get("fixed_code", "")),
                    "```",
                    "",
                ]
            )

    if benchmark and benchmark.get("results"):
        cfg = benchmark.get("config", {})
        lines.extend(
            [
                "## 3. SQLite PRAGMA 矩阵基准测试",
                "",
                f"- **负载**: {cfg.get('readers', 4)} 读线程 + {cfg.get('writers', 1)} 写线程 "
                f"（writer_ops={cfg.get('writer_ops', '-')}, reader_ops={cfg.get('reader_ops', '-')}/reader, "
                f"seed_rows={cfg.get('seed_rows', '-')}）",
                "",
                "| Profile | Journal | Sync | busy_timeout | ops/s | writer p99 (ms) | reader p99 (ms) | p50 / p95 / p99 (ms) | SQLITE_BUSY |",
                "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
            ]
        )
        for r in benchmark["results"]:
            lines.append(
                f"| `{r['profile']}` | {r['effective_journal_mode']} | {r['synchronous']} | "
                f"{r['busy_timeout_ms']}ms | **{r['ops_per_sec']}** | {r['writer_p99_ms']} | "
                f"{r['reader_p99_ms']} | {r['p50_ms']} / {r['p95_ms']} / {r['p99_ms']} | "
                f"{r['busy_errors']} (w:{r['writer_busy_errors']}/r:{r['reader_busy_errors']}) |"
            )
        lines.append("")

    lines.extend(
        [
            "## 4. 测量声明",
            "",
            "- 本报告数据均在当前单机临时文件系统与默认磁盘缓存策略下实时测得，不同 OS/NVMe/ext4/APFS/NTFS 环境的 `fsync` 延迟与 `SQLITE_BUSY` 分布会有明显差异。",
            "- `WAL + synchronous=NORMAL` 在进程崩溃时通常不丢失已提交数据，但在操作系统断电时可能回滚最近尚未 checkpoint 的事务；关键账本/审计请优先使用 `FULL`。",
            "",
        ]
    )
    return "\n".join(lines)


def _svg_defect_chart(scenarios: list[dict[str, Any]]) -> str:
    if not scenarios:
        return '<p class="empty-note">未运行并发场景。</p>'
    width = 760
    left = 200
    right = 90
    bar_area = width - left - right
    row_h = 44
    top_pad = 30
    height = top_pad + len(scenarios) * row_h + 24
    max_defects = max([1] + [int((s.get("broken") or {}).get("defects", 0)) for s in scenarios])

    parts: list[str] = [
        f'<svg viewBox="0 0 {width} {height}" class="chart-svg" role="img" aria-label="BROKEN vs FIXED defect counts">',
        f'<text x="{left}" y="18" class="svg-legend-red">■ BROKEN 缺陷数</text>',
        f'<text x="{left + 130}" y="18" class="svg-legend-green">■ FIXED 缺陷数 (=0 目标)</text>',
        f'<line x1="{left}" y1="{top_pad - 4}" x2="{left}" y2="{height - 18}" class="svg-axis" />',
    ]

    for idx, s in enumerate(scenarios):
        y = top_pad + idx * row_h
        b_def = int((s.get("broken") or {}).get("defects", 0))
        f_def = int((s.get("fixed") or {}).get("defects", 0))
        b_w = max(4, round((b_def / max_defects) * bar_area)) if b_def > 0 else 2
        f_w = max(4, round((f_def / max_defects) * bar_area)) if f_def > 0 else 4
        b_color = "#ef4444" if b_def > 0 else "#64748b"
        f_color = "#10b981" if f_def == 0 else "#f59e0b"

        parts.append(
            f'<text x="{left - 12}" y="{y + 20}" text-anchor="end" class="svg-label">{_esc(s["scenario"])}</text>'
        )
        parts.append(
            f'<rect x="{left}" y="{y + 4}" width="{b_w}" height="14" rx="3" fill="{b_color}"></rect>'
        )
        parts.append(
            f'<text x="{left + b_w + 8}" y="{y + 15}" class="svg-val-red">{b_def}</text>'
        )
        parts.append(
            f'<rect x="{left}" y="{y + 21}" width="{f_w}" height="12" rx="3" fill="{f_color}"></rect>'
        )
        parts.append(
            f'<text x="{left + f_w + 8}" y="{y + 31}" class="svg-val-green">{f_def}</text>'
        )

    parts.append("</svg>")
    return "\n".join(parts)


def _svg_throughput_chart(results: list[dict[str, Any]]) -> str:
    if not results:
        return '<p class="empty-note">未运行 PRAGMA 基准测试。</p>'
    width = 760
    left = 220
    right = 135
    bar_area = width - left - right
    row_h = 38
    top_pad = 26
    height = top_pad + len(results) * row_h + 20
    max_ops = max([1.0] + [float(r.get("ops_per_sec", 0.0)) for r in results])

    parts: list[str] = [
        f'<svg viewBox="0 0 {width} {height}" class="chart-svg" role="img" aria-label="PRAGMA matrix throughput ops per second">',
        f'<line x1="{left}" y1="{top_pad - 4}" x2="{left}" y2="{height - 14}" class="svg-axis" />',
    ]
    for idx, r in enumerate(results):
        y = top_pad + idx * row_h
        ops = float(r.get("ops_per_sec", 0.0))
        bar_w = max(4, round((ops / max_ops) * bar_area))
        mode = str(r.get("effective_journal_mode", "")).upper()
        sync = str(r.get("synchronous", "")).upper()
        if mode == "WAL" and sync == "NORMAL":
            color = "#10b981"
        elif mode == "WAL":
            color = "#38bdf8"
        elif mode == "TRUNCATE":
            color = "#a78bfa"
        else:
            color = "#f97316"
        busy = int(r.get("busy_errors", 0))
        busy_note = f"  BUSY:{busy}" if busy > 0 else "  BUSY:0"
        busy_cls = "svg-val-amber" if busy > 0 else "svg-val-muted"

        parts.append(
            f'<text x="{left - 12}" y="{y + 18}" text-anchor="end" class="svg-label">{_esc(r["profile"])}</text>'
        )
        parts.append(
            f'<rect x="{left}" y="{y + 5}" width="{bar_w}" height="18" rx="4" fill="{color}"></rect>'
        )
        parts.append(
            f'<text x="{left + bar_w + 8}" y="{y + 18}" class="svg-val-main">{_esc(f"{ops:.1f}")} ops/s'
            f'<tspan class="{busy_cls}">{_esc(busy_note)}</tspan></text>'
        )

    parts.append("</svg>")
    return "\n".join(parts)


def _svg_latency_chart(results: list[dict[str, Any]]) -> str:
    if not results:
        return ""
    width = 760
    left = 220
    right = 95
    bar_area = width - left - right
    row_h = 44
    top_pad = 30
    height = top_pad + len(results) * row_h + 20
    max_ms = max(
        [1.0]
        + [float(r.get("writer_p99_ms", 0.0)) for r in results]
        + [float(r.get("reader_p99_ms", 0.0)) for r in results]
    )

    parts: list[str] = [
        f'<svg viewBox="0 0 {width} {height}" class="chart-svg" role="img" aria-label="PRAGMA writer and reader p99 latency in milliseconds">',
        f'<text x="{left}" y="18" class="svg-legend-orange">■ writer p99 (ms)</text>',
        f'<text x="{left + 135}" y="18" class="svg-legend-cyan">■ reader p99 (ms)</text>',
        f'<line x1="{left}" y1="{top_pad - 4}" x2="{left}" y2="{height - 14}" class="svg-axis" />',
    ]
    for idx, r in enumerate(results):
        y = top_pad + idx * row_h
        wp = float(r.get("writer_p99_ms", 0.0))
        rp = float(r.get("reader_p99_ms", 0.0))
        ww = max(3, round((wp / max_ms) * bar_area)) if wp > 0 else 2
        rw = max(3, round((rp / max_ms) * bar_area)) if rp > 0 else 2

        parts.append(
            f'<text x="{left - 12}" y="{y + 20}" text-anchor="end" class="svg-label">{_esc(r["profile"])}</text>'
        )
        parts.append(f'<rect x="{left}" y="{y + 5}" width="{ww}" height="12" rx="3" fill="#fb923c"></rect>')
        parts.append(f'<text x="{left + ww + 8}" y="{y + 15}" class="svg-val-muted">{wp:.2f} ms</text>')
        parts.append(f'<rect x="{left}" y="{y + 21}" width="{rw}" height="12" rx="3" fill="#38bdf8"></rect>')
        parts.append(f'<text x="{left + rw + 8}" y="{y + 31}" class="svg-val-muted">{rp:.2f} ms</text>')

    parts.append("</svg>")
    return "\n".join(parts)


def render_html(bundle: dict[str, Any]) -> str:
    """Render a zero-CDN, XSS-safe interactive HTML Lab Dashboard."""
    env = bundle.get("env", {})
    generated_at = str(bundle.get("generated_at", ""))
    scenarios: list[dict[str, Any]] = bundle.get("scenarios") or []
    benchmark: dict[str, Any] | None = bundle.get("benchmark")
    bench_results: list[dict[str, Any]] = (benchmark or {}).get("results") or []

    broken_total = sum(int((s.get("broken") or {}).get("defects", 0)) for s in scenarios)
    fixed_total = sum(int((s.get("fixed") or {}).get("defects", 0)) for s in scenarios)
    passed_count = sum(1 for s in scenarios if (s.get("fixed") or {}).get("passed"))
    best_ops = max((float(r.get("ops_per_sec", 0.0)) for r in bench_results), default=0.0)
    total_busy = sum(int(r.get("busy_errors", 0)) for r in bench_results)

    cards_html: list[str] = []
    for idx, s in enumerate(scenarios):
        b = s.get("broken") or {}
        f = s.get("fixed") or {}
        b_def = int(b.get("defects", 0))
        f_def = int(f.get("defects", 0))
        status_tag = "pass" if f.get("passed") else "warn"
        open_attr = " open" if idx == 0 else ""
        errors_html = ""
        err_list = list(b.get("errors") or []) + list(f.get("errors") or [])
        if err_list:
            errors_html = (
                '<div class="error-box"><strong>Errors:</strong> '
                + _esc("; ".join(err_list[:5]))
                + "</div>"
            )
        cards_html.append(
            f"""
            <details class="scenario-card" data-status="{status_tag}" data-has-defect="{'yes' if b_def > 0 else 'no'}"{open_attr}>
              <summary class="scenario-summary">
                <div class="scenario-title-group">
                  <span class="mono-id">{_esc(s['scenario'])}</span>
                  <span class="scenario-title">{_esc(s['title'])}</span>
                </div>
                <div class="badge-group">
                  <span class="badge badge-broken">BROKEN: {b_def} 缺陷</span>
                  <span class="badge badge-fixed">FIXED: {f_def} 缺陷</span>
                </div>
              </summary>
              <div class="scenario-body">
                <div class="meta-grid">
                  <div><strong>场景</strong><p>{_esc(s['summary'])}</p></div>
                  <div><strong>不变量</strong><p>{_esc(s['invariant'])}</p></div>
                  <div><strong>根因</strong><p>{_esc(s['root_cause'])}</p></div>
                  <div><strong>修复策略</strong><p>{_esc(s['fix_strategy'])}</p></div>
                </div>
                <div class="diff-grid">
                  <div class="code-pane pane-broken">
                    <div class="pane-head">
                      <span>BROKEN 实测</span>
                      <span>{_esc(b.get('actual', '-'))} · {b_def} {_esc(b.get('defect_label', 'defects'))} · {_esc(b.get('elapsed_ms', '-'))}ms</span>
                    </div>
                    <pre><code>{_esc(s.get('broken_code', ''))}</code></pre>
                  </div>
                  <div class="code-pane pane-fixed">
                    <div class="pane-head">
                      <span>FIXED 实测</span>
                      <span>{_esc(f.get('actual', '-'))} · retries={_esc(f.get('retries', 0))} · {_esc(f.get('elapsed_ms', '-'))}ms</span>
                    </div>
                    <pre><code>{_esc(s.get('fixed_code', ''))}</code></pre>
                  </div>
                </div>
                {errors_html}
              </div>
            </details>
            """
        )

    bench_rows_html: list[str] = []
    for r in bench_results:
        busy = int(r.get("busy_errors", 0))
        busy_cls = "cell-warn" if busy > 0 else "cell-ok"
        bench_rows_html.append(
            f"""
            <tr>
              <td class="mono-id">{_esc(r['profile'])}</td>
              <td>{_esc(r['effective_journal_mode'])}</td>
              <td>{_esc(r['synchronous'])}</td>
              <td>{_esc(r['busy_timeout_ms'])} ms</td>
              <td class="num-strong">{_esc(r['ops_per_sec'])}</td>
              <td>{_esc(r['writer_p99_ms'])} ms</td>
              <td>{_esc(r['reader_p99_ms'])} ms</td>
              <td>{_esc(r['p50_ms'])} / {_esc(r['p95_ms'])} / {_esc(r['p99_ms'])} ms</td>
              <td class="{busy_cls}">{busy} (w:{_esc(r['writer_busy_errors'])}/r:{_esc(r['reader_busy_errors'])})</td>
            </tr>
            """
        )

    bench_section = ""
    if bench_results:
        cfg = (benchmark or {}).get("config", {})
        bench_section = f"""
        <section class="panel">
          <div class="panel-head">
            <h2>PRAGMA 矩阵基准测试（{_esc(cfg.get('readers', 4))} 读 / {_esc(cfg.get('writers', 1))} 写）</h2>
            <span class="muted">writer_ops={_esc(cfg.get('writer_ops', '-'))}, reader_ops={_esc(cfg.get('reader_ops', '-'))}/reader</span>
          </div>
          <div class="charts-two">
            <div class="chart-box">
              <h3>总吞吐量 (ops/s)</h3>
              {_svg_throughput_chart(bench_results)}
            </div>
            <div class="chart-box">
              <h3>尾延迟对比 (p99 ms)</h3>
              {_svg_latency_chart(bench_results)}
            </div>
          </div>
          <div class="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>Profile</th>
                  <th>Journal</th>
                  <th>Sync</th>
                  <th>busy_timeout</th>
                  <th>ops/s</th>
                  <th>writer p99</th>
                  <th>reader p99</th>
                  <th>p50 / p95 / p99</th>
                  <th>SQLITE_BUSY</th>
                </tr>
              </thead>
              <tbody>
                {''.join(bench_rows_html)}
              </tbody>
            </table>
          </div>
        </section>
        """

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>sqlite-wal-lab · SQLite WAL 并发陷阱复现与修复实验室</title>
  <style>
    :root {{
      --bg: #0b1120;
      --surface: #111827;
      --surface-2: #172033;
      --border: #263249;
      --text: #e2e8f0;
      --muted: #94a3b8;
      --red: #ef4444;
      --red-bg: rgba(239, 68, 68, 0.12);
      --green: #10b981;
      --green-bg: rgba(16, 185, 129, 0.12);
      --amber: #f59e0b;
      --cyan: #38bdf8;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: ui-sans-serif, system-ui, -apple-system, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
    }}
    .container {{
      max-width: 1180px;
      margin: 0 auto;
      padding: 28px 20px 56px;
    }}
    header {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: flex-end;
      gap: 16px;
      margin-bottom: 24px;
      border-bottom: 1px solid var(--border);
      padding-bottom: 18px;
    }}
    h1 {{
      margin: 0 0 6px;
      font-size: 1.65rem;
      letter-spacing: -0.02em;
    }}
    h2 {{
      margin: 0;
      font-size: 1.15rem;
    }}
    h3 {{
      margin: 0 0 10px;
      font-size: 0.95rem;
      color: #cbd5e1;
    }}
    .subtitle, .muted {{
      color: var(--muted);
      font-size: 0.88rem;
    }}
    .kpi-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(190px, 1fr));
      gap: 14px;
      margin-bottom: 22px;
    }}
    .kpi {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 14px 16px;
    }}
    .kpi-label {{
      font-size: 0.78rem;
      color: var(--muted);
      text-transform: uppercase;
      letter-spacing: 0.04em;
    }}
    .kpi-value {{
      font-size: 1.6rem;
      font-weight: 700;
      margin-top: 4px;
    }}
    .kpi-red {{ color: var(--red); }}
    .kpi-green {{ color: var(--green); }}
    .kpi-cyan {{ color: var(--cyan); }}
    .kpi-amber {{ color: var(--amber); }}
    .panel {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 18px 20px;
      margin-bottom: 22px;
    }}
    .panel-head {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      margin-bottom: 14px;
    }}
    .toolbar {{
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
    }}
    button.btn {{
      background: var(--surface-2);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 6px 12px;
      font-size: 0.82rem;
      cursor: pointer;
    }}
    button.btn:hover {{ border-color: var(--cyan); }}
    button.btn.active {{
      border-color: var(--cyan);
      background: rgba(56, 189, 248, 0.14);
    }}
    .chart-svg {{
      width: 100%;
      height: auto;
      display: block;
    }}
    .svg-label {{ fill: #cbd5e1; font-size: 12px; font-family: ui-monospace, SFMono-Regular, Consolas, monospace; }}
    .svg-axis {{ stroke: #334155; stroke-width: 1; }}
    .svg-val-red {{ fill: #f87171; font-size: 12px; font-weight: 700; }}
    .svg-val-green {{ fill: #34d399; font-size: 12px; font-weight: 700; }}
    .svg-val-main {{ fill: #e2e8f0; font-size: 12px; font-weight: 600; }}
    .svg-val-amber {{ fill: #fbbf24; font-size: 11px; }}
    .svg-val-muted {{ fill: #94a3b8; font-size: 11px; }}
    .svg-legend-red {{ fill: #f87171; font-size: 12px; font-weight: 600; }}
    .svg-legend-green {{ fill: #34d399; font-size: 12px; font-weight: 600; }}
    .svg-legend-orange {{ fill: #fb923c; font-size: 12px; font-weight: 600; }}
    .svg-legend-cyan {{ fill: #38bdf8; font-size: 12px; font-weight: 600; }}
    .charts-two {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(360px, 1fr));
      gap: 16px;
      margin-bottom: 16px;
    }}
    .chart-box {{
      background: var(--surface-2);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 12px 14px;
    }}
    details.scenario-card {{
      background: var(--surface-2);
      border: 1px solid var(--border);
      border-radius: 10px;
      margin-bottom: 12px;
      overflow: hidden;
    }}
    details.scenario-card[hidden] {{ display: none; }}
    summary.scenario-summary {{
      list-style: none;
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      padding: 13px 16px;
      cursor: pointer;
    }}
    summary.scenario-summary::-webkit-details-marker {{ display: none; }}
    summary.scenario-summary:hover {{ background: rgba(255, 255, 255, 0.03); }}
    .scenario-title-group {{ display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }}
    .mono-id {{
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
      font-size: 0.85rem;
      color: var(--cyan);
    }}
    .scenario-title {{ font-weight: 600; }}
    .badge-group {{ display: flex; gap: 8px; flex-wrap: wrap; }}
    .badge {{
      padding: 3px 9px;
      border-radius: 999px;
      font-size: 0.78rem;
      font-weight: 600;
    }}
    .badge-broken {{ background: var(--red-bg); color: #fca5a5; border: 1px solid rgba(239, 68, 68, 0.35); }}
    .badge-fixed {{ background: var(--green-bg); color: #6ee7b7; border: 1px solid rgba(16, 185, 129, 0.35); }}
    .scenario-body {{
      border-top: 1px solid var(--border);
      padding: 14px 16px 16px;
    }}
    .meta-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
      gap: 10px 16px;
      margin-bottom: 14px;
      font-size: 0.87rem;
    }}
    .meta-grid p {{ margin: 3px 0 0; color: #cbd5e1; }}
    .diff-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(360px, 1fr));
      gap: 14px;
    }}
    .code-pane {{
      border-radius: 10px;
      overflow: hidden;
      border: 1px solid var(--border);
      background: #0a101d;
    }}
    .pane-broken {{ border-color: rgba(239, 68, 68, 0.4); }}
    .pane-fixed {{ border-color: rgba(16, 185, 129, 0.4); }}
    .pane-head {{
      display: flex;
      justify-content: space-between;
      gap: 10px;
      padding: 8px 12px;
      font-size: 0.76rem;
      font-weight: 600;
      border-bottom: 1px solid var(--border);
    }}
    .pane-broken .pane-head {{ background: var(--red-bg); color: #fecaca; }}
    .pane-fixed .pane-head {{ background: var(--green-bg); color: #a7f3d0; }}
    pre {{
      margin: 0;
      padding: 12px;
      overflow-x: auto;
      font-size: 0.8rem;
      line-height: 1.48;
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
      color: #e2e8f0;
    }}
    .error-box {{
      margin-top: 10px;
      padding: 8px 12px;
      border-radius: 8px;
      background: var(--red-bg);
      color: #fecaca;
      font-size: 0.82rem;
    }}
    .table-wrap {{ overflow-x: auto; }}
    table {{
      width: 100%;
      border-collapse: collapse;
      font-size: 0.84rem;
    }}
    th, td {{
      text-align: left;
      padding: 9px 10px;
      border-bottom: 1px solid var(--border);
      white-space: nowrap;
    }}
    th {{ color: var(--muted); font-weight: 600; }}
    .num-strong {{ font-weight: 700; color: #f8fafc; }}
    .cell-warn {{ color: #fbbf24; font-weight: 600; }}
    .cell-ok {{ color: #34d399; font-weight: 600; }}
    footer {{
      color: var(--muted);
      font-size: 0.8rem;
      margin-top: 18px;
      border-top: 1px solid var(--border);
      padding-top: 14px;
    }}
    .empty-note {{ color: var(--muted); font-size: 0.88rem; }}
  </style>
</head>
<body>
  <div class="container">
    <header>
      <div>
        <h1>sqlite-wal-lab · 并发陷阱复现与修复实验室</h1>
        <div class="subtitle">纯 Python 3.10+ 标准库 · 零外部 CDN · 本地真实 SQLite WAL 复现与基准测试</div>
      </div>
      <div class="subtitle">
        {_esc(generated_at)}<br>
        Python {_esc(env.get('python_version', 'unknown'))} · SQLite {_esc(env.get('sqlite_version', 'unknown'))} · {_esc(env.get('machine', 'unknown'))}
      </div>
    </header>

    <section class="kpi-grid">
      <div class="kpi">
        <div class="kpi-label">复现场景通过</div>
        <div class="kpi-value kpi-green">{passed_count} / {len(scenarios)}</div>
      </div>
      <div class="kpi">
        <div class="kpi-label">BROKEN 总缺陷</div>
        <div class="kpi-value kpi-red">{broken_total}</div>
      </div>
      <div class="kpi">
        <div class="kpi-label">FIXED 总缺陷</div>
        <div class="kpi-value kpi-green">{fixed_total}</div>
      </div>
      <div class="kpi">
        <div class="kpi-label">最高吞吐 (ops/s)</div>
        <div class="kpi-value kpi-cyan">{best_ops:.1f}</div>
      </div>
      <div class="kpi">
        <div class="kpi-label">累计 SQLITE_BUSY</div>
        <div class="kpi-value kpi-amber">{total_busy}</div>
      </div>
    </section>

    <section class="panel">
      <div class="panel-head">
        <h2>BROKEN vs FIXED 缺陷数对比</h2>
        <span class="muted">绿色目标为 0 缺陷</span>
      </div>
      {_svg_defect_chart(scenarios)}
    </section>

    <section class="panel">
      <div class="panel-head">
        <h2>六大并发陷阱并排 Diff 实验台</h2>
        <div class="toolbar">
          <button type="button" class="btn active" id="btn-filter-all">全部 ({len(scenarios)})</button>
          <button type="button" class="btn" id="btn-expand-all">全部展开</button>
          <button type="button" class="btn" id="btn-collapse-all">全部折叠</button>
        </div>
      </div>
      {''.join(cards_html)}
    </section>

    {bench_section}

    <footer>
      测量声明：本页面所有数据均由当前单机临时文件上的真实 SQLite 连接测得。不同 OS/文件系统/NVMe 设备的 fsync 行为与 SQLITE_BUSY 频率会有差异；
      WAL + synchronous=NORMAL 适用于允许断电丢失极少量未 checkpoint 提交的场景，核心账本与审计建议使用 synchronous=FULL。
    </footer>
  </div>
  <script>
    (function () {{
      var cards = function () {{
        return Array.prototype.slice.call(document.querySelectorAll('details.scenario-card'));
      }};
      var expandBtn = document.getElementById('btn-expand-all');
      var collapseBtn = document.getElementById('btn-collapse-all');
      var allBtn = document.getElementById('btn-filter-all');
      if (expandBtn) {{
        expandBtn.addEventListener('click', function () {{
          cards().forEach(function (el) {{ el.open = true; }});
        }});
      }}
      if (collapseBtn) {{
        collapseBtn.addEventListener('click', function () {{
          cards().forEach(function (el) {{ el.open = false; }});
        }});
      }}
      if (allBtn) {{
        allBtn.addEventListener('click', function () {{
          cards().forEach(function (el) {{ el.hidden = false; }});
          allBtn.classList.add('active');
        }});
      }}
    }})();
  </script>
</body>
</html>
"""


def write_reports(
    bundle: dict[str, Any],
    *,
    out_dir: str | Path,
    fmt: str = "all",
    md_path: str | Path | None = None,
    html_path: str | Path | None = None,
    json_path: str | Path | None = None,
) -> dict[str, Path]:
    """Persist requested report formats to disk and return written paths."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    written: dict[str, Path] = {}

    if fmt in ("all", "json") or json_path is not None:
        target = Path(json_path) if json_path is not None else out / "results.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(render_json(bundle), encoding="utf-8")
        written["json"] = target

    if fmt in ("all", "md") or md_path is not None:
        target = Path(md_path) if md_path is not None else out / "report.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(render_markdown(bundle), encoding="utf-8")
        written["md"] = target

    if fmt in ("all", "html") or html_path is not None:
        target = Path(html_path) if html_path is not None else out / "dashboard.html"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(render_html(bundle), encoding="utf-8")
        written["html"] = target

    return written
