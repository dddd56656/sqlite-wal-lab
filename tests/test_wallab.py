"""Unit and concurrency integration tests for sqlite-wal-lab."""

from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from wallab.benchmark import DEFAULT_PROFILES, run_benchmark_matrix
from wallab.cli import main as cli_main
from wallab.reporter import build_bundle, render_html, render_markdown, write_reports
from wallab.scenarios import (
    SCENARIO_NAMES,
    audit_scd2_invariants,
    run_all_scenarios,
    run_scenario,
)


class TestScenarios(unittest.TestCase):
    """Verify deterministic reproduction of BROKEN bugs and 0-defect FIXED runs."""

    def test_registry_has_six_scenarios(self) -> None:
        self.assertEqual(
            SCENARIO_NAMES,
            (
                "lost_update",
                "flash_oversell",
                "outbox_double_claim",
                "audit_rollback_loss",
                "refresh_replay_race",
                "scd2_overlap",
            ),
        )

    def test_lost_update_broken_vs_fixed(self) -> None:
        comp = run_scenario("lost_update", mode="both")
        assert comp.broken is not None and comp.fixed is not None
        self.assertEqual(comp.broken.errors, [])
        self.assertFalse(comp.broken.passed)
        self.assertEqual(comp.broken.details["lost_updates"], 11)
        self.assertEqual(comp.broken.details["final_balance"], 1100)

        self.assertEqual(comp.fixed.errors, [])
        self.assertTrue(comp.fixed.passed)
        self.assertEqual(comp.fixed.defects, 0)
        self.assertEqual(comp.fixed.details["final_balance"], 2200)
        self.assertEqual(comp.fixed.details["final_version"], 13)

    def test_flash_oversell_broken_vs_fixed(self) -> None:
        comp = run_scenario("flash_oversell", mode="both")
        assert comp.broken is not None and comp.fixed is not None
        self.assertEqual(comp.broken.errors, [])
        self.assertFalse(comp.broken.passed)
        self.assertEqual(comp.broken.details["oversold"], 15)
        self.assertEqual(comp.broken.details["final_stock"], -15)

        self.assertEqual(comp.fixed.errors, [])
        self.assertTrue(comp.fixed.passed)
        self.assertEqual(comp.fixed.defects, 0)
        self.assertEqual(comp.fixed.details["order_count"], 5)
        self.assertEqual(comp.fixed.details["final_stock"], 0)
        self.assertEqual(comp.fixed.details["rejected"], 15)

    def test_outbox_double_claim_broken_vs_fixed(self) -> None:
        comp = run_scenario("outbox_double_claim", mode="both")
        assert comp.broken is not None and comp.fixed is not None
        self.assertEqual(comp.broken.errors, [])
        self.assertFalse(comp.broken.passed)
        self.assertGreaterEqual(comp.broken.details["duplicate_deliveries"], 7)

        self.assertEqual(comp.fixed.errors, [])
        self.assertTrue(comp.fixed.passed)
        self.assertEqual(comp.fixed.defects, 0)
        self.assertEqual(comp.fixed.details["total_deliveries"], 10)
        self.assertEqual(comp.fixed.details["unique_events"], 10)
        self.assertEqual(comp.fixed.details["duplicate_deliveries"], 0)
        self.assertEqual(comp.fixed.details["pending_left"], 0)

    def test_audit_rollback_loss_broken_vs_fixed(self) -> None:
        comp = run_scenario("audit_rollback_loss", mode="both")
        assert comp.broken is not None and comp.fixed is not None
        self.assertEqual(comp.broken.errors, [])
        self.assertFalse(comp.broken.passed)
        self.assertEqual(comp.broken.details["transfer_count"], 4)
        self.assertEqual(comp.broken.details["missing_audits"], 6)

        self.assertEqual(comp.fixed.errors, [])
        self.assertTrue(comp.fixed.passed)
        self.assertEqual(comp.fixed.defects, 0)
        self.assertEqual(comp.fixed.details["transfer_count"], 4)
        self.assertEqual(comp.fixed.details["audit_total"], 10)
        self.assertEqual(comp.fixed.details["audit_committed"], 4)
        self.assertEqual(comp.fixed.details["audit_rolled_back"], 6)

    def test_refresh_replay_race_broken_vs_fixed(self) -> None:
        comp = run_scenario("refresh_replay_race", mode="both")
        assert comp.broken is not None and comp.fixed is not None
        self.assertEqual(comp.broken.errors, [])
        self.assertFalse(comp.broken.passed)
        self.assertEqual(comp.broken.details["issued_count"], 10)
        self.assertFalse(comp.broken.details["family_revoked"])

        self.assertEqual(comp.fixed.errors, [])
        self.assertTrue(comp.fixed.passed)
        self.assertEqual(comp.fixed.defects, 0)
        self.assertEqual(comp.fixed.details["issued_count"], 1)
        self.assertEqual(comp.fixed.details["active_after_replay"], 0)
        self.assertEqual(comp.fixed.details["replay_detections"], 9)
        self.assertTrue(comp.fixed.details["family_revoked"])

    def test_scd2_overlap_broken_vs_fixed(self) -> None:
        comp = run_scenario("scd2_overlap", mode="both")
        assert comp.broken is not None and comp.fixed is not None
        self.assertEqual(comp.broken.errors, [])
        self.assertFalse(comp.broken.passed)
        self.assertEqual(comp.broken.details["current_count"], 10)
        self.assertGreaterEqual(comp.broken.details["overlaps"], 9)

        self.assertEqual(comp.fixed.errors, [])
        self.assertTrue(comp.fixed.passed)
        self.assertEqual(comp.fixed.defects, 0)
        self.assertEqual(comp.fixed.details["row_count"], 11)
        self.assertEqual(comp.fixed.details["current_count"], 1)
        self.assertEqual(comp.fixed.details["overlaps"], 0)
        self.assertEqual(comp.fixed.details["gaps"], 0)
        self.assertEqual(comp.fixed.details["invalid_range"], 0)
        self.assertEqual(comp.fixed.details["open_ended_mismatch"], 0)

    def test_scd2_invariant_auditor_detects_all_fault_classes(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        try:
            conn.execute(
                """
                CREATE TABLE customer_tier (
                    row_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    customer_id TEXT NOT NULL,
                    tier TEXT NOT NULL,
                    valid_from INTEGER NOT NULL,
                    valid_to INTEGER,
                    is_current INTEGER NOT NULL
                )
                """
            )
            conn.executemany(
                "INSERT INTO customer_tier (customer_id, tier, valid_from, valid_to, is_current) VALUES (?, ?, ?, ?, ?)",
                [
                    ("c1", "A", 1, 5, 0),
                    ("c1", "C", 9, None, 1),  # gap (5->9) + open row before another row (overlap)
                    ("c1", "B", 10, 8, 0),    # invalid range (8<=10)
                    ("c1", "D", 12, 20, 1),   # gap (8->12) + multi-current + open_ended_mismatch
                ],
            )
            report = audit_scd2_invariants(conn, "c1")
        finally:
            conn.close()
        self.assertEqual(report["multi_current"], 1)
        self.assertEqual(report["open_ended_mismatch"], 1)
        self.assertEqual(report["invalid_range"], 1)
        self.assertEqual(report["gaps"], 2)
        self.assertGreaterEqual(report["overlaps"], 1)
        self.assertGreater(report["total_defects"], 5)


class TestBenchmarkAndReporter(unittest.TestCase):
    """Verify PRAGMA matrix benchmark schema, zero-CDN HTML, XSS safety, and CLI."""

    def test_benchmark_matrix_schema_and_values(self) -> None:
        bench = run_benchmark_matrix(
            profiles=DEFAULT_PROFILES,
            readers=2,
            writer_ops=15,
            reader_ops=40,
            seed_rows=50,
            seed=7,
        )
        self.assertIn("env", bench)
        self.assertIn("config", bench)
        results = bench["results"]
        self.assertEqual(len(results), len(DEFAULT_PROFILES))

        required_keys = {
            "profile",
            "journal_mode",
            "effective_journal_mode",
            "synchronous",
            "busy_timeout_ms",
            "ops_per_sec",
            "p50_ms",
            "p95_ms",
            "p99_ms",
            "writer_p99_ms",
            "reader_p99_ms",
            "busy_errors",
            "writer_busy_errors",
            "reader_busy_errors",
            "other_errors",
        }
        seen_modes = set()
        for row in results:
            self.assertTrue(required_keys.issubset(row.keys()))
            self.assertEqual(row["other_errors"], 0)
            self.assertGreater(row["ops_per_sec"], 0.0)
            self.assertLessEqual(row["p50_ms"], row["p95_ms"])
            self.assertLessEqual(row["p95_ms"], row["p99_ms"])
            seen_modes.add((row["effective_journal_mode"], row["synchronous"]))

        self.assertIn(("DELETE", "FULL"), seen_modes)
        self.assertIn(("TRUNCATE", "FULL"), seen_modes)
        self.assertIn(("WAL", "FULL"), seen_modes)
        self.assertIn(("WAL", "NORMAL"), seen_modes)

    def test_html_zero_cdn_and_xss_escaping(self) -> None:
        payload = '<script>alert("xss")</script>'
        attr_payload = '" onclick="alert(1)'
        fake_bundle = {
            "generated_at": payload,
            "env": {
                "python_version": payload,
                "sqlite_version": "3.42.0",
                "platform": attr_payload,
                "machine": "x86_64",
            },
            "scenarios": [
                {
                    "scenario": payload,
                    "title": payload,
                    "summary": attr_payload,
                    "invariant": payload,
                    "root_cause": payload,
                    "fix_strategy": payload,
                    "broken_code": payload,
                    "fixed_code": attr_payload,
                    "broken": {
                        "threads": 4,
                        "defects": 3,
                        "defect_label": payload,
                        "actual": payload,
                        "elapsed_ms": 1.2,
                        "errors": [payload],
                        "passed": False,
                    },
                    "fixed": {
                        "threads": 4,
                        "defects": 0,
                        "defect_label": "none",
                        "actual": "ok",
                        "retries": 2,
                        "elapsed_ms": 1.1,
                        "errors": [],
                        "passed": True,
                    },
                }
            ],
            "benchmark": {
                "config": {"readers": 2, "writers": 1, "writer_ops": 10, "reader_ops": 20},
                "results": [
                    {
                        "profile": payload,
                        "effective_journal_mode": "WAL",
                        "synchronous": "NORMAL",
                        "busy_timeout_ms": 5000,
                        "ops_per_sec": 1234.5,
                        "writer_p99_ms": 2.0,
                        "reader_p99_ms": 0.4,
                        "p50_ms": 0.1,
                        "p95_ms": 0.5,
                        "p99_ms": 1.5,
                        "busy_errors": 0,
                        "writer_busy_errors": 0,
                        "reader_busy_errors": 0,
                    }
                ],
            },
        }
        rendered = render_html(fake_bundle)
        self.assertNotIn("http://", rendered.lower())
        self.assertNotIn("https://", rendered.lower())
        self.assertNotIn("<script src=", rendered.lower())
        self.assertNotIn("<link ", rendered.lower())
        self.assertNotIn(payload, rendered)
        self.assertNotIn(attr_payload, rendered)
        self.assertIn("&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;", rendered)
        self.assertIn("&quot; onclick=&quot;alert(1)", rendered)
        self.assertIn("<svg ", rendered)

    def test_reporter_and_cli_end_to_end(self) -> None:
        comps = run_all_scenarios(mode="both")
        bench = run_benchmark_matrix(readers=2, writer_ops=10, reader_ops=20, seed_rows=40)
        bundle = build_bundle(scenarios=comps, benchmark=bench)
        md = render_markdown(bundle)
        for name in SCENARIO_NAMES:
            self.assertIn(name, md)
        self.assertIn("PRAGMA", md)

        with tempfile.TemporaryDirectory(prefix="wallab_cli_", ignore_cleanup_errors=True) as tmp:
            out_dir = Path(tmp) / "out"
            written = write_reports(bundle, out_dir=out_dir)
            self.assertTrue(written["json"].exists())
            self.assertTrue(written["md"].exists())
            self.assertTrue(written["html"].exists())

            html_text = written["html"].read_text(encoding="utf-8")
            self.assertNotIn("http://", html_text.lower())
            self.assertNotIn("https://", html_text.lower())

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["run", "flash_oversell", "--json"])
            self.assertEqual(rc, 0)
            parsed = json.loads(buf.getvalue())
            self.assertEqual(parsed[0]["fixed"]["defects"], 0)
            self.assertGreater(parsed[0]["broken"]["defects"], 0)

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli_main(["report", "--input", str(written["json"]), "--out-dir", str(Path(tmp) / "rebuilt")])
            self.assertEqual(rc2, 0)
            self.assertTrue((Path(tmp) / "rebuilt" / "dashboard.html").exists())


if __name__ == "__main__":
    unittest.main()
