"""Command-line interface for sqlite-wal-lab."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from .benchmark import run_benchmark_matrix
from .reporter import build_bundle, write_reports
from .scenarios import SCENARIO_NAMES, ScenarioComparison, run_all_scenarios, run_scenario


def _print_scenario_table(comparisons: list[ScenarioComparison]) -> None:
    print(f"{'Scenario':<22} {'Threads':>7} {'BROKEN':>8} {'FIXED':>7}  {'Result'}")
    print("-" * 74)
    for comp in comparisons:
        threads = comp.fixed.threads if comp.fixed else (comp.broken.threads if comp.broken else 0)
        b_def = str(comp.broken.defects) if comp.broken else "-"
        f_def = str(comp.fixed.defects) if comp.fixed else "-"
        if comp.fixed:
            status = "PASS (0 defects)" if comp.fixed.passed else "FAIL"
        else:
            status = "BROKEN-ONLY"
        print(f"{comp.scenario:<22} {threads:>7} {b_def:>8} {f_def:>7}  {status}")


def _print_bench_table(bench: dict) -> None:
    results = bench.get("results") or []
    print(f"{'Profile':<28} {'ops/s':>8} {'w_p99':>8} {'r_p99':>8} {'p50/p95/p99 (ms)':>22} {'BUSY':>6}")
    print("-" * 88)
    for r in results:
        lat = f"{r['p50_ms']:.2f}/{r['p95_ms']:.2f}/{r['p99_ms']:.2f}"
        print(
            f"{r['profile']:<28} {r['ops_per_sec']:>8.1f} "
            f"{r['writer_p99_ms']:>7.2f}m {r['reader_p99_ms']:>7.2f}m {lat:>22} {r['busy_errors']:>6}"
        )


def _cmd_run(args: argparse.Namespace) -> int:
    if args.scenario == "all":
        comps = run_all_scenarios(mode=args.mode)
    else:
        comps = [run_scenario(args.scenario, mode=args.mode)]

    if args.json:
        print(json.dumps([c.to_dict() for c in comps], ensure_ascii=False, indent=2))
    else:
        _print_scenario_table(comps)

    if args.mode in ("both", "fixed"):
        failed = [c.scenario for c in comps if not c.fixed or not c.fixed.passed]
        return 1 if failed else 0
    return 0


def _cmd_bench(args: argparse.Namespace) -> int:
    bench = run_benchmark_matrix(
        readers=args.readers,
        writer_ops=args.writer_ops,
        reader_ops=args.reader_ops,
        seed_rows=args.seed_rows,
        seed=args.seed,
    )
    if args.json:
        print(json.dumps(bench, ensure_ascii=False, indent=2))
    else:
        _print_bench_table(bench)
    return 0


def _cmd_demo(args: argparse.Namespace) -> int:
    comps = run_all_scenarios(mode="both")
    bench = run_benchmark_matrix(
        readers=args.readers,
        writer_ops=args.writer_ops,
        reader_ops=args.reader_ops,
        seed_rows=args.seed_rows,
        seed=args.seed,
    )
    bundle = build_bundle(scenarios=comps, benchmark=bench)
    _print_scenario_table(comps)
    print()
    _print_bench_table(bench)

    if not args.no_write:
        written = write_reports(bundle, out_dir=args.out_dir, fmt=args.format)
        print()
        for kind, path in written.items():
            print(f"[{kind}] {path}")

    failed = [c.scenario for c in comps if not c.fixed or not c.fixed.passed]
    return 1 if failed else 0


def _cmd_report(args: argparse.Namespace) -> int:
    if args.input:
        bundle = json.loads(Path(args.input).read_text(encoding="utf-8"))
    else:
        comps = run_all_scenarios(mode="both")
        bench = run_benchmark_matrix(
            readers=args.readers,
            writer_ops=args.writer_ops,
            reader_ops=args.reader_ops,
            seed_rows=args.seed_rows,
            seed=args.seed,
        )
        bundle = build_bundle(scenarios=comps, benchmark=bench)

    written = write_reports(
        bundle,
        out_dir=args.out_dir,
        fmt=args.format,
        md_path=args.md,
        html_path=args.html,
        json_path=args.json_out,
    )
    for kind, path in written.items():
        print(f"[{kind}] {path}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wallab",
        description="SQLite WAL concurrency pitfalls lab & PRAGMA benchmark suite.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="Run all 6 BROKEN vs FIXED labs + PRAGMA matrix benchmark.")
    p_demo.add_argument("--out-dir", default="wallab-reports", help="Output directory for generated reports.")
    p_demo.add_argument("--format", choices=("all", "md", "html", "json"), default="all")
    p_demo.add_argument("--no-write", action="store_true", help="Print summary tables without writing files.")
    p_demo.add_argument("--readers", type=int, default=4)
    p_demo.add_argument("--writer-ops", type=int, default=60)
    p_demo.add_argument("--reader-ops", type=int, default=200)
    p_demo.add_argument("--seed-rows", type=int, default=200)
    p_demo.add_argument("--seed", type=int, default=42)
    p_demo.set_defaults(func=_cmd_demo)

    p_run = sub.add_parser("run", help="Run one scenario (or 'all') in broken, fixed, or both modes.")
    p_run.add_argument("scenario", choices=(*SCENARIO_NAMES, "all"))
    p_run.add_argument("--mode", choices=("both", "broken", "fixed"), default="both")
    p_run.add_argument("--json", action="store_true")
    p_run.set_defaults(func=_cmd_run)

    p_bench = sub.add_parser("bench", help="Run the SQLite PRAGMA matrix benchmark.")
    p_bench.add_argument("--readers", type=int, default=4)
    p_bench.add_argument("--writer-ops", type=int, default=60)
    p_bench.add_argument("--reader-ops", type=int, default=200)
    p_bench.add_argument("--seed-rows", type=int, default=200)
    p_bench.add_argument("--seed", type=int, default=42)
    p_bench.add_argument("--json", action="store_true")
    p_bench.set_defaults(func=_cmd_bench)

    p_rep = sub.add_parser("report", help="Generate Markdown + zero-CDN HTML Lab Dashboard.")
    p_rep.add_argument("--input", help="Optional JSON bundle generated by demo/report.")
    p_rep.add_argument("--out-dir", default="wallab-reports")
    p_rep.add_argument("--format", choices=("all", "md", "html", "json"), default="all")
    p_rep.add_argument("--md", help="Explicit Markdown output path.")
    p_rep.add_argument("--html", help="Explicit HTML output path.")
    p_rep.add_argument("--json-out", help="Explicit JSON output path.")
    p_rep.add_argument("--readers", type=int, default=4)
    p_rep.add_argument("--writer-ops", type=int, default=60)
    p_rep.add_argument("--reader-ops", type=int, default=200)
    p_rep.add_argument("--seed-rows", type=int, default=200)
    p_rep.add_argument("--seed", type=int, default=42)
    p_rep.set_defaults(func=_cmd_report)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
