"""Real SQLite PRAGMA matrix benchmark (multi-reader + single-writer)."""

from __future__ import annotations

import math
import random
import sqlite3
import tempfile
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .db import connect_sqlite, init_db_pragmas, is_busy_error, rollback_quietly, runtime_env


@dataclass(frozen=True, slots=True)
class PragmaProfile:
    """One SQLite journal/synchronization/timeout configuration to benchmark."""

    name: str
    journal_mode: str
    synchronous: str
    busy_timeout_ms: int


DEFAULT_PROFILES: tuple[PragmaProfile, ...] = (
    PragmaProfile("DELETE | FULL | bt=0ms", "DELETE", "FULL", 0),
    PragmaProfile("DELETE | FULL | bt=5000ms", "DELETE", "FULL", 5000),
    PragmaProfile("TRUNCATE | FULL | bt=5000ms", "TRUNCATE", "FULL", 5000),
    PragmaProfile("WAL | FULL | bt=5000ms", "WAL", "FULL", 5000),
    PragmaProfile("WAL | NORMAL | bt=0ms", "WAL", "NORMAL", 0),
    PragmaProfile("WAL | NORMAL | bt=5000ms", "WAL", "NORMAL", 5000),
)


@dataclass(slots=True)
class BenchmarkResult:
    """Measured throughput, latency percentiles, and busy errors for a profile."""

    profile: str
    journal_mode: str
    effective_journal_mode: str
    synchronous: str
    busy_timeout_ms: int
    readers: int
    writers: int
    writer_ops_target: int
    reader_ops_target: int
    writer_ok: int
    reader_ok: int
    total_ops: int
    elapsed_s: float
    ops_per_sec: float
    writer_ops_per_sec: float
    reader_ops_per_sec: float
    p50_ms: float
    p95_ms: float
    p99_ms: float
    writer_p99_ms: float
    reader_p99_ms: float
    busy_errors: int
    writer_busy_errors: int
    reader_busy_errors: int
    other_errors: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 3)
    rank = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return round(sorted_vals[lo], 3)
    weight = rank - lo
    return round(sorted_vals[lo] * (1.0 - weight) + sorted_vals[hi] * weight, 3)


def _seed_schema(seed_rows: int) -> str:
    payload = "x" * 120
    inserts = ",\n".join(
        f"({i}, 0, '{payload}')" for i in range(1, seed_rows + 1)
    )
    return f"""
    CREATE TABLE items (
        id INTEGER PRIMARY KEY,
        counter INTEGER NOT NULL,
        payload TEXT NOT NULL
    );
    CREATE TABLE events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        item_id INTEGER NOT NULL,
        note TEXT NOT NULL
    );
    INSERT INTO items (id, counter, payload) VALUES
    {inserts};
    """


def run_profile_benchmark(
    profile: PragmaProfile,
    *,
    readers: int = 4,
    writer_ops: int = 60,
    reader_ops: int = 200,
    seed_rows: int = 200,
    seed: int = 42,
) -> BenchmarkResult:
    """Run one multi-reader / single-writer benchmark profile on a temp DB."""
    if readers < 1:
        raise ValueError("readers must be >= 1")
    if writer_ops < 1 or reader_ops < 1:
        raise ValueError("writer_ops and reader_ops must be >= 1")
    if seed_rows < 20:
        raise ValueError("seed_rows must be >= 20")

    schema = _seed_schema(seed_rows)
    start_barrier = threading.Barrier(readers + 1)
    lock = threading.Lock()
    writer_lat: list[float] = []
    reader_lat: list[float] = []
    writer_busy = 0
    reader_busy = 0
    other_errors = 0
    writer_elapsed = 0.0
    reader_max_elapsed = 0.0
    effective_mode = profile.journal_mode

    with tempfile.TemporaryDirectory(prefix="wallab_bench_", ignore_cleanup_errors=True) as tmp:
        db_path = Path(tmp) / "bench.db"
        init_db_pragmas(
            db_path,
            journal_mode=profile.journal_mode,
            synchronous=profile.synchronous,
            busy_timeout_ms=profile.busy_timeout_ms,
            schema_sql=schema,
        )
        verify_conn = connect_sqlite(
            db_path,
            journal_mode=profile.journal_mode,
            synchronous=profile.synchronous,
            busy_timeout_ms=profile.busy_timeout_ms,
            apply_journal_mode=True,
        )
        try:
            effective_mode = str(verify_conn.execute("PRAGMA journal_mode").fetchone()[0]).upper()
        finally:
            verify_conn.close()

        def writer_fn() -> None:
            nonlocal writer_busy, other_errors, writer_elapsed
            rng = random.Random(seed)
            local_lat: list[float] = []
            local_busy = 0
            local_other = 0
            conn = None
            try:
                conn = connect_sqlite(
                    db_path,
                    journal_mode=profile.journal_mode,
                    synchronous=profile.synchronous,
                    busy_timeout_ms=profile.busy_timeout_ms,
                    apply_journal_mode=True,
                )
                try:
                    start_barrier.wait(timeout=5.0)
                except threading.BrokenBarrierError:
                    pass
                w_start = time.perf_counter()
                for i in range(writer_ops):
                    item_id = rng.randint(1, seed_rows)
                    note = f"write-{i}-{item_id}"
                    op_t0 = time.perf_counter()
                    try:
                        conn.execute("BEGIN IMMEDIATE")
                        conn.execute(
                            "UPDATE items SET counter = counter + 1, payload = ? WHERE id = ?",
                            (note.ljust(120, "."), item_id),
                        )
                        conn.execute(
                            "INSERT INTO events (item_id, note) VALUES (?, ?)",
                            (item_id, note),
                        )
                        conn.execute("COMMIT")
                        local_lat.append((time.perf_counter() - op_t0) * 1000.0)
                    except sqlite3.OperationalError as exc:
                        rollback_quietly(conn)
                        if is_busy_error(exc):
                            local_busy += 1
                        else:
                            local_other += 1
                    except Exception:
                        rollback_quietly(conn)
                        local_other += 1
                w_elapsed = time.perf_counter() - w_start
            except Exception:
                try:
                    start_barrier.abort()
                except Exception:
                    pass
                local_other += 1
                w_elapsed = 0.0
            finally:
                if conn is not None:
                    conn.close()
            with lock:
                writer_lat.extend(local_lat)
                writer_busy += local_busy
                other_errors += local_other
                writer_elapsed = w_elapsed

        def reader_fn(idx: int) -> None:
            nonlocal reader_busy, other_errors, reader_max_elapsed
            rng = random.Random(seed + 100 + idx)
            local_lat: list[float] = []
            local_busy = 0
            local_other = 0
            conn = None
            try:
                conn = connect_sqlite(
                    db_path,
                    journal_mode=profile.journal_mode,
                    synchronous=profile.synchronous,
                    busy_timeout_ms=profile.busy_timeout_ms,
                    apply_journal_mode=True,
                )
                try:
                    start_barrier.wait(timeout=5.0)
                except threading.BrokenBarrierError:
                    pass
                r_start = time.perf_counter()
                for _ in range(reader_ops):
                    lo = rng.randint(1, seed_rows - 15)
                    hi = lo + 15
                    op_t0 = time.perf_counter()
                    try:
                        rows = conn.execute(
                            "SELECT id, counter, length(payload) FROM items WHERE id BETWEEN ? AND ?",
                            (lo, hi),
                        ).fetchall()
                        _ = len(rows)
                        local_lat.append((time.perf_counter() - op_t0) * 1000.0)
                    except sqlite3.OperationalError as exc:
                        if is_busy_error(exc):
                            local_busy += 1
                        else:
                            local_other += 1
                    except Exception:
                        local_other += 1
                r_elapsed = time.perf_counter() - r_start
            except Exception:
                try:
                    start_barrier.abort()
                except Exception:
                    pass
                local_other += 1
                r_elapsed = 0.0
            finally:
                if conn is not None:
                    conn.close()
            with lock:
                reader_lat.extend(local_lat)
                reader_busy += local_busy
                other_errors += local_other
                if r_elapsed > reader_max_elapsed:
                    reader_max_elapsed = r_elapsed

        threads = [threading.Thread(target=writer_fn, name="bench-writer")]
        threads.extend(threading.Thread(target=reader_fn, args=(i,), name=f"bench-reader-{i}") for i in range(readers))
        wall_t0 = time.perf_counter()
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        wall_elapsed = max(0.0001, time.perf_counter() - wall_t0)

    all_lat = sorted(writer_lat + reader_lat)
    w_sorted = sorted(writer_lat)
    r_sorted = sorted(reader_lat)
    writer_ok = len(writer_lat)
    reader_ok = len(reader_lat)
    total_ops = writer_ok + reader_ok

    return BenchmarkResult(
        profile=profile.name,
        journal_mode=profile.journal_mode,
        effective_journal_mode=effective_mode,
        synchronous=profile.synchronous,
        busy_timeout_ms=profile.busy_timeout_ms,
        readers=readers,
        writers=1,
        writer_ops_target=writer_ops,
        reader_ops_target=reader_ops,
        writer_ok=writer_ok,
        reader_ok=reader_ok,
        total_ops=total_ops,
        elapsed_s=round(wall_elapsed, 4),
        ops_per_sec=round(total_ops / wall_elapsed, 1),
        writer_ops_per_sec=round(writer_ok / max(0.0001, writer_elapsed), 1),
        reader_ops_per_sec=round(reader_ok / max(0.0001, reader_max_elapsed), 1),
        p50_ms=_percentile(all_lat, 50.0),
        p95_ms=_percentile(all_lat, 95.0),
        p99_ms=_percentile(all_lat, 99.0),
        writer_p99_ms=_percentile(w_sorted, 99.0),
        reader_p99_ms=_percentile(r_sorted, 99.0),
        busy_errors=writer_busy + reader_busy,
        writer_busy_errors=writer_busy,
        reader_busy_errors=reader_busy,
        other_errors=other_errors,
    )


def run_benchmark_matrix(
    profiles: tuple[PragmaProfile, ...] = DEFAULT_PROFILES,
    *,
    readers: int = 4,
    writer_ops: int = 60,
    reader_ops: int = 200,
    seed_rows: int = 200,
    seed: int = 42,
) -> dict[str, Any]:
    """Run all configured PRAGMA profiles and return a serializable report dict."""
    results = [
        run_profile_benchmark(
            profile,
            readers=readers,
            writer_ops=writer_ops,
            reader_ops=reader_ops,
            seed_rows=seed_rows,
            seed=seed + idx,
        ).to_dict()
        for idx, profile in enumerate(profiles)
    ]
    return {
        "env": runtime_env(),
        "config": {
            "readers": readers,
            "writers": 1,
            "writer_ops": writer_ops,
            "reader_ops": reader_ops,
            "seed_rows": seed_rows,
            "seed": seed,
        },
        "results": results,
    }
