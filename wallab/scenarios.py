"""Six runnable BROKEN vs FIXED SQLite WAL concurrency laboratories."""

from __future__ import annotations

import queue
import random
import sqlite3
import tempfile
import threading
import time
from concurrent.futures import Future
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from .db import connect_sqlite, init_db_pragmas, is_busy_error, retry_on_busy, rollback_quietly

BARRIER_TIMEOUT_S = 5.0


@dataclass(slots=True)
class ScenarioOutcome:
    """Measured outcome of running one scenario mode (broken or fixed)."""

    scenario: str
    mode: str
    threads: int
    defects: int
    defect_label: str
    expected: str
    actual: str
    retries: int
    busy_errors: int
    errors: list[str]
    elapsed_ms: float
    passed: bool
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class ScenarioComparison:
    """Side-by-side comparison bundle for a single concurrency scenario."""

    scenario: str
    title: str
    summary: str
    invariant: str
    root_cause: str
    fix_strategy: str
    broken_code: str
    fixed_code: str
    broken: ScenarioOutcome | None = None
    fixed: ScenarioOutcome | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario": self.scenario,
            "title": self.title,
            "summary": self.summary,
            "invariant": self.invariant,
            "root_cause": self.root_cause,
            "fix_strategy": self.fix_strategy,
            "broken_code": self.broken_code,
            "fixed_code": self.fixed_code,
            "broken": self.broken.to_dict() if self.broken else None,
            "fixed": self.fixed.to_dict() if self.fixed else None,
        }


@dataclass(frozen=True, slots=True)
class ScenarioSpec:
    """Metadata and callable runner for a registered scenario."""

    name: str
    title: str
    summary: str
    invariant: str
    root_cause: str
    fix_strategy: str
    broken_code: str
    fixed_code: str
    runner: Callable[[str], ScenarioOutcome]


def _wait_barrier(barrier: threading.Barrier) -> None:
    try:
        barrier.wait(timeout=BARRIER_TIMEOUT_S)
    except threading.BrokenBarrierError:
        pass


def _abort_barrier(barrier: threading.Barrier) -> None:
    try:
        barrier.abort()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 1. lost_update
# ---------------------------------------------------------------------------

def _run_lost_update(mode: str) -> ScenarioOutcome:
    n_threads = 12
    initial_balance = 1000
    initial_version = 1
    delta = 100
    expected_balance = initial_balance + n_threads * delta
    expected_version = initial_version + n_threads
    schema = """
    CREATE TABLE accounts (
        id INTEGER PRIMARY KEY,
        balance INTEGER NOT NULL,
        version INTEGER NOT NULL
    );
    INSERT INTO accounts (id, balance, version) VALUES (1, 1000, 1);
    """

    barrier = threading.Barrier(n_threads)
    lock = threading.Lock()
    retries = 0
    busy_errors = 0
    errors: list[str] = []

    def inc_retry() -> None:
        nonlocal retries
        with lock:
            retries += 1

    def inc_busy() -> None:
        nonlocal busy_errors
        with lock:
            busy_errors += 1

    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="wallab_lost_", ignore_cleanup_errors=True) as tmp:
        db_path = Path(tmp) / "lab.db"
        init_db_pragmas(db_path, journal_mode="WAL", synchronous="FULL", busy_timeout_ms=5000, schema_sql=schema)

        def worker(idx: int) -> None:
            conn = connect_sqlite(db_path, journal_mode="WAL", synchronous="FULL", busy_timeout_ms=5000)
            try:
                if mode == "broken":
                    row = retry_on_busy(
                        lambda: conn.execute("SELECT balance, version FROM accounts WHERE id = 1").fetchone(),
                        on_retry=inc_busy,
                    )
                    balance, version = int(row["balance"]), int(row["version"])
                    _wait_barrier(barrier)

                    def write_blind() -> None:
                        conn.execute(
                            "UPDATE accounts SET balance = ?, version = ? WHERE id = 1",
                            (balance + delta, version + 1),
                        )

                    retry_on_busy(write_blind, on_retry=inc_busy)
                else:
                    _wait_barrier(barrier)
                    for _ in range(300):
                        try:
                            row = conn.execute(
                                "SELECT balance, version FROM accounts WHERE id = 1"
                            ).fetchone()
                            balance, version = int(row["balance"]), int(row["version"])
                            cur = conn.execute(
                                "UPDATE accounts SET balance = ?, version = ? WHERE id = 1 AND version = ?",
                                (balance + delta, version + 1, version),
                            )
                            if cur.rowcount == 1:
                                return
                            inc_retry()
                            time.sleep(random.uniform(0.0005, 0.0025))
                        except sqlite3.OperationalError as exc:
                            if is_busy_error(exc):
                                inc_busy()
                                inc_retry()
                                time.sleep(random.uniform(0.0005, 0.003))
                                continue
                            raise
                    raise RuntimeError(f"worker-{idx} exhausted optimistic lock retries")
            except Exception as exc:
                _abort_barrier(barrier)
                with lock:
                    errors.append(f"worker-{idx}: {type(exc).__name__}: {exc}")
            finally:
                conn.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()

        check_conn = connect_sqlite(db_path, journal_mode="WAL", synchronous="FULL", busy_timeout_ms=5000)
        try:
            row = check_conn.execute("SELECT balance, version FROM accounts WHERE id = 1").fetchone()
            final_balance = int(row["balance"])
            final_version = int(row["version"])
        finally:
            check_conn.close()

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    lost_balance = max(0, expected_balance - final_balance)
    lost_updates = lost_balance // delta
    version_gap = abs(expected_version - final_version)
    defects = max(lost_updates, version_gap) + len(errors)

    return ScenarioOutcome(
        scenario="lost_update",
        mode=mode,
        threads=n_threads,
        defects=defects,
        defect_label="lost updates",
        expected=f"balance={expected_balance}, version={expected_version}",
        actual=f"balance={final_balance}, version={final_version}",
        retries=retries,
        busy_errors=busy_errors,
        errors=errors,
        elapsed_ms=round(elapsed_ms, 2),
        passed=(defects == 0 and final_balance == expected_balance and final_version == expected_version),
        details={
            "initial_balance": initial_balance,
            "delta": delta,
            "expected_balance": expected_balance,
            "final_balance": final_balance,
            "expected_version": expected_version,
            "final_version": final_version,
            "lost_updates": lost_updates,
            "lost_amount": lost_balance,
        },
    )


# ---------------------------------------------------------------------------
# 2. flash_oversell
# ---------------------------------------------------------------------------

def _run_flash_oversell(mode: str) -> ScenarioOutcome:
    n_threads = 20
    initial_stock = 5
    qty = 1
    schema_broken = """
    CREATE TABLE inventory (
        sku TEXT PRIMARY KEY,
        stock INTEGER NOT NULL
    );
    CREATE TABLE orders (
        order_id INTEGER PRIMARY KEY AUTOINCREMENT,
        sku TEXT NOT NULL,
        user_id TEXT NOT NULL,
        qty INTEGER NOT NULL
    );
    INSERT INTO inventory (sku, stock) VALUES ('SKU-001', 5);
    """
    schema_fixed = """
    CREATE TABLE inventory (
        sku TEXT PRIMARY KEY,
        stock INTEGER NOT NULL CHECK (stock >= 0)
    );
    CREATE TABLE orders (
        order_id INTEGER PRIMARY KEY AUTOINCREMENT,
        sku TEXT NOT NULL,
        user_id TEXT NOT NULL,
        qty INTEGER NOT NULL
    );
    INSERT INTO inventory (sku, stock) VALUES ('SKU-001', 5);
    """

    barrier = threading.Barrier(n_threads)
    lock = threading.Lock()
    rejected = 0
    retries = 0
    busy_errors = 0
    errors: list[str] = []

    def inc_busy() -> None:
        nonlocal busy_errors, retries
        with lock:
            busy_errors += 1
            retries += 1

    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="wallab_oversell_", ignore_cleanup_errors=True) as tmp:
        db_path = Path(tmp) / "lab.db"
        init_db_pragmas(
            db_path,
            journal_mode="WAL",
            synchronous="FULL",
            busy_timeout_ms=5000,
            schema_sql=schema_broken if mode == "broken" else schema_fixed,
        )

        def worker(idx: int) -> None:
            nonlocal rejected
            conn = connect_sqlite(db_path, journal_mode="WAL", synchronous="FULL", busy_timeout_ms=5000)
            try:
                if mode == "broken":
                    row = retry_on_busy(
                        lambda: conn.execute("SELECT stock FROM inventory WHERE sku = 'SKU-001'").fetchone(),
                        on_retry=inc_busy,
                    )
                    stock = int(row["stock"])
                    _wait_barrier(barrier)
                    if stock >= qty:
                        def do_order() -> None:
                            try:
                                conn.execute("BEGIN IMMEDIATE")
                                conn.execute(
                                    "UPDATE inventory SET stock = stock - ? WHERE sku = 'SKU-001'",
                                    (qty,),
                                )
                                conn.execute(
                                    "INSERT INTO orders (sku, user_id, qty) VALUES ('SKU-001', ?, ?)",
                                    (f"user-{idx}", qty),
                                )
                                conn.execute("COMMIT")
                            except Exception:
                                rollback_quietly(conn)
                                raise

                        retry_on_busy(do_order, on_retry=inc_busy)
                    else:
                        with lock:
                            rejected += 1
                else:
                    _wait_barrier(barrier)

                    def do_atomic_order() -> bool:
                        try:
                            conn.execute("BEGIN IMMEDIATE")
                            cur = conn.execute(
                                "UPDATE inventory SET stock = stock - ? WHERE sku = 'SKU-001' AND stock >= ?",
                                (qty, qty),
                            )
                            if cur.rowcount == 1:
                                conn.execute(
                                    "INSERT INTO orders (sku, user_id, qty) VALUES ('SKU-001', ?, ?)",
                                    (f"user-{idx}", qty),
                                )
                                conn.execute("COMMIT")
                                return True
                            conn.execute("ROLLBACK")
                            return False
                        except Exception:
                            rollback_quietly(conn)
                            raise

                    won = retry_on_busy(do_atomic_order, on_retry=inc_busy)
                    if not won:
                        with lock:
                            rejected += 1
            except Exception as exc:
                _abort_barrier(barrier)
                with lock:
                    errors.append(f"user-{idx}: {type(exc).__name__}: {exc}")
            finally:
                conn.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()

        check_conn = connect_sqlite(db_path, journal_mode="WAL", synchronous="FULL", busy_timeout_ms=5000)
        try:
            final_stock = int(check_conn.execute("SELECT stock FROM inventory WHERE sku = 'SKU-001'").fetchone()["stock"])
            order_count = int(check_conn.execute("SELECT COUNT(*) AS cnt FROM orders").fetchone()["cnt"])
        finally:
            check_conn.close()

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    oversold = max(0, order_count - initial_stock)
    stock_invariant_break = 1 if (final_stock < 0 or final_stock + order_count != initial_stock) else 0
    defects = oversold + (0 if oversold > 0 else stock_invariant_break) + len(errors)

    return ScenarioOutcome(
        scenario="flash_oversell",
        mode=mode,
        threads=n_threads,
        defects=defects,
        defect_label="oversold orders",
        expected=f"orders={initial_stock}, stock=0, rejected={n_threads - initial_stock}",
        actual=f"orders={order_count}, stock={final_stock}, rejected={rejected}",
        retries=retries,
        busy_errors=busy_errors,
        errors=errors,
        elapsed_ms=round(elapsed_ms, 2),
        passed=(defects == 0 and order_count == initial_stock and final_stock == 0),
        details={
            "initial_stock": initial_stock,
            "order_count": order_count,
            "final_stock": final_stock,
            "rejected": rejected,
            "oversold": oversold,
        },
    )


# ---------------------------------------------------------------------------
# 3. outbox_double_claim
# ---------------------------------------------------------------------------

def _run_outbox_double_claim(mode: str) -> ScenarioOutcome:
    n_workers = 8
    n_events = 10
    lease_seconds = 30.0
    rows_sql = ",\n".join(
        f"('evt-{i:02d}', '{{\"seq\": {i}}}', 'PENDING', NULL, NULL, 0)"
        for i in range(1, n_events + 1)
    )
    schema = f"""
    CREATE TABLE outbox (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_key TEXT NOT NULL UNIQUE,
        payload TEXT NOT NULL,
        status TEXT NOT NULL,
        worker_id TEXT,
        lease_until REAL,
        claimed_count INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE deliveries (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id INTEGER NOT NULL,
        worker_id TEXT NOT NULL
    );
    INSERT INTO outbox (event_key, payload, status, worker_id, lease_until, claimed_count) VALUES
    {rows_sql};
    """

    first_wave_barrier = threading.Barrier(n_workers)
    start_barrier = threading.Barrier(n_workers)
    lock = threading.Lock()
    retries = 0
    busy_errors = 0
    errors: list[str] = []

    def inc_busy() -> None:
        nonlocal busy_errors, retries
        with lock:
            busy_errors += 1
            retries += 1

    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="wallab_outbox_", ignore_cleanup_errors=True) as tmp:
        db_path = Path(tmp) / "lab.db"
        init_db_pragmas(db_path, journal_mode="WAL", synchronous="FULL", busy_timeout_ms=5000, schema_sql=schema)

        def worker(idx: int) -> None:
            worker_id = f"worker-{idx}"
            conn = connect_sqlite(db_path, journal_mode="WAL", synchronous="FULL", busy_timeout_ms=5000)
            try:
                if mode == "broken":
                    round_no = 0
                    while True:
                        row = retry_on_busy(
                            lambda: conn.execute(
                                "SELECT id FROM outbox WHERE status = 'PENDING' ORDER BY id LIMIT 1"
                            ).fetchone(),
                            on_retry=inc_busy,
                        )
                        if row is None:
                            if round_no == 0:
                                _wait_barrier(first_wave_barrier)
                            break
                        event_id = int(row["id"])
                        if round_no == 0:
                            _wait_barrier(first_wave_barrier)
                        round_no += 1

                        def claim_and_deliver() -> None:
                            try:
                                conn.execute("BEGIN IMMEDIATE")
                                conn.execute(
                                    """
                                    UPDATE outbox
                                       SET status = 'CLAIMED',
                                           worker_id = ?,
                                           claimed_count = claimed_count + 1
                                     WHERE id = ?
                                    """,
                                    (worker_id, event_id),
                                )
                                conn.execute(
                                    "INSERT INTO deliveries (event_id, worker_id) VALUES (?, ?)",
                                    (event_id, worker_id),
                                )
                                conn.execute("COMMIT")
                            except Exception:
                                rollback_quietly(conn)
                                raise

                        retry_on_busy(claim_and_deliver, on_retry=inc_busy)
                else:
                    _wait_barrier(start_barrier)
                    while True:
                        now = time.time()

                        def lease_claim() -> int | None:
                            try:
                                conn.execute("BEGIN IMMEDIATE")
                                row = conn.execute(
                                    """
                                    SELECT id FROM outbox
                                     WHERE status = 'PENDING'
                                        OR (status = 'CLAIMED' AND lease_until < ?)
                                     ORDER BY id
                                     LIMIT 1
                                    """,
                                    (now,),
                                ).fetchone()
                                if row is None:
                                    conn.execute("ROLLBACK")
                                    return None
                                eid = int(row["id"])
                                conn.execute(
                                    """
                                    UPDATE outbox
                                       SET status = 'CLAIMED',
                                           worker_id = ?,
                                           lease_until = ?,
                                           claimed_count = claimed_count + 1
                                     WHERE id = ?
                                    """,
                                    (worker_id, now + lease_seconds, eid),
                                )
                                conn.execute("COMMIT")
                                return eid
                            except Exception:
                                rollback_quietly(conn)
                                raise

                        claimed_id = retry_on_busy(lease_claim, on_retry=inc_busy)
                        if claimed_id is None:
                            break
                        time.sleep(0.001)

                        def finish_with_fence() -> None:
                            try:
                                conn.execute("BEGIN IMMEDIATE")
                                cur = conn.execute(
                                    """
                                    UPDATE outbox
                                       SET status = 'DONE', lease_until = NULL
                                     WHERE id = ? AND worker_id = ? AND status = 'CLAIMED'
                                    """,
                                    (claimed_id, worker_id),
                                )
                                if cur.rowcount == 1:
                                    conn.execute(
                                        "INSERT INTO deliveries (event_id, worker_id) VALUES (?, ?)",
                                        (claimed_id, worker_id),
                                    )
                                    conn.execute("COMMIT")
                                else:
                                    conn.execute("ROLLBACK")
                            except Exception:
                                rollback_quietly(conn)
                                raise

                        retry_on_busy(finish_with_fence, on_retry=inc_busy)
            except Exception as exc:
                _abort_barrier(first_wave_barrier)
                _abort_barrier(start_barrier)
                with lock:
                    errors.append(f"{worker_id}: {type(exc).__name__}: {exc}")
            finally:
                conn.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_workers)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()

        check_conn = connect_sqlite(db_path, journal_mode="WAL", synchronous="FULL", busy_timeout_ms=5000)
        try:
            total_deliveries = int(check_conn.execute("SELECT COUNT(*) AS cnt FROM deliveries").fetchone()["cnt"])
            unique_events = int(check_conn.execute("SELECT COUNT(DISTINCT event_id) AS cnt FROM deliveries").fetchone()["cnt"])
            pending_left = int(check_conn.execute("SELECT COUNT(*) AS cnt FROM outbox WHERE status = 'PENDING'").fetchone()["cnt"])
            max_claim = int(check_conn.execute("SELECT COALESCE(MAX(claimed_count), 0) AS m FROM outbox").fetchone()["m"])
            dup_events = int(
                check_conn.execute(
                    "SELECT COUNT(*) AS cnt FROM (SELECT event_id FROM deliveries GROUP BY event_id HAVING COUNT(*) > 1)"
                ).fetchone()["cnt"]
            )
        finally:
            check_conn.close()

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    duplicate_deliveries = max(0, total_deliveries - unique_events)
    unprocessed_events = max(0, n_events - unique_events)
    defects = duplicate_deliveries + unprocessed_events + pending_left + len(errors)

    return ScenarioOutcome(
        scenario="outbox_double_claim",
        mode=mode,
        threads=n_workers,
        defects=defects,
        defect_label="duplicate/missed deliveries",
        expected=f"deliveries={n_events}, unique={n_events}, duplicates=0",
        actual=f"deliveries={total_deliveries}, unique={unique_events}, duplicates={duplicate_deliveries}",
        retries=retries,
        busy_errors=busy_errors,
        errors=errors,
        elapsed_ms=round(elapsed_ms, 2),
        passed=(defects == 0 and total_deliveries == n_events and unique_events == n_events),
        details={
            "total_events": n_events,
            "total_deliveries": total_deliveries,
            "unique_events": unique_events,
            "duplicate_deliveries": duplicate_deliveries,
            "duplicated_event_keys": dup_events,
            "max_claim_count": max_claim,
            "pending_left": pending_left,
        },
    )


# ---------------------------------------------------------------------------
# 4. audit_rollback_loss
# ---------------------------------------------------------------------------

class _CommitSafeAuditWriter:
    """Dedicated single-writer audit thread using its own SQLite connection."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._queue: queue.Queue[tuple[tuple[str, str, str, str, str], Future[None]] | None] = queue.Queue()
        self.busy_errors = 0
        self.retries = 0
        self._thread = threading.Thread(target=self._run, name="audit-writer", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        conn = connect_sqlite(self._db_path, journal_mode="WAL", synchronous="FULL", busy_timeout_ms=5000)
        try:
            while True:
                item = self._queue.get()
                if item is None:
                    self._queue.task_done()
                    break
                payload, fut = item
                try:
                    def write_row() -> None:
                        try:
                            conn.execute("BEGIN IMMEDIATE")
                            conn.execute(
                                """
                                INSERT INTO audit_logs (tx_id, actor, event_type, outcome, detail)
                                VALUES (?, ?, ?, ?, ?)
                                """,
                                payload,
                            )
                            conn.execute("COMMIT")
                        except Exception:
                            rollback_quietly(conn)
                            raise

                    retry_on_busy(write_row, on_retry=self._record_retry)
                    fut.set_result(None)
                except Exception as exc:
                    fut.set_exception(exc)
                finally:
                    self._queue.task_done()
        finally:
            conn.close()

    def _record_retry(self) -> None:
        self.busy_errors += 1
        self.retries += 1

    def record(self, tx_id: str, actor: str, event_type: str, outcome: str, detail: str) -> None:
        fut: Future[None] = Future()
        self._queue.put(((tx_id, actor, event_type, outcome, detail), fut))
        fut.result(timeout=10.0)

    def close(self) -> None:
        self._queue.put(None)
        self._thread.join(timeout=10.0)


def _run_audit_rollback_loss(mode: str) -> ScenarioOutcome:
    n_ops = 10
    succeed_indices = {0, 2, 4, 6}
    expected_committed = len(succeed_indices)
    expected_rolled_back = n_ops - expected_committed
    schema = """
    CREATE TABLE transfers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tx_id TEXT NOT NULL UNIQUE,
        actor TEXT NOT NULL,
        amount INTEGER NOT NULL
    );
    CREATE TABLE audit_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tx_id TEXT NOT NULL,
        actor TEXT NOT NULL,
        event_type TEXT NOT NULL,
        outcome TEXT NOT NULL,
        detail TEXT NOT NULL
    );
    """

    barrier = threading.Barrier(n_ops)
    lock = threading.Lock()
    retries = 0
    busy_errors = 0
    errors: list[str] = []

    def inc_busy() -> None:
        nonlocal busy_errors, retries
        with lock:
            busy_errors += 1
            retries += 1

    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="wallab_audit_", ignore_cleanup_errors=True) as tmp:
        db_path = Path(tmp) / "lab.db"
        init_db_pragmas(db_path, journal_mode="WAL", synchronous="FULL", busy_timeout_ms=5000, schema_sql=schema)
        audit_writer = _CommitSafeAuditWriter(db_path) if mode == "fixed" else None

        def worker(idx: int) -> None:
            tx_id = f"tx-{idx:02d}"
            actor = f"user-{idx:02d}"
            should_fail = idx not in succeed_indices
            conn = connect_sqlite(db_path, journal_mode="WAL", synchronous="FULL", busy_timeout_ms=5000)
            try:
                _wait_barrier(barrier)
                if mode == "broken":
                    def run_coupled_tx() -> None:
                        try:
                            conn.execute("BEGIN IMMEDIATE")
                            conn.execute(
                                "INSERT INTO transfers (tx_id, actor, amount) VALUES (?, ?, ?)",
                                (tx_id, actor, 5000),
                            )
                            conn.execute(
                                """
                                INSERT INTO audit_logs (tx_id, actor, event_type, outcome, detail)
                                VALUES (?, ?, 'HIGH_VALUE_TRANSFER', ?, ?)
                                """,
                                (
                                    tx_id,
                                    actor,
                                    "ROLLED_BACK" if should_fail else "COMMITTED",
                                    "policy violation" if should_fail else "approved",
                                ),
                            )
                            if should_fail:
                                raise ValueError("policy violation")
                            conn.execute("COMMIT")
                        except ValueError:
                            rollback_quietly(conn)
                        except Exception:
                            rollback_quietly(conn)
                            raise

                    retry_on_busy(run_coupled_tx, on_retry=inc_busy)
                else:
                    outcome = "COMMITTED"
                    detail = "approved"

                    def run_biz_tx() -> None:
                        try:
                            conn.execute("BEGIN IMMEDIATE")
                            conn.execute(
                                "INSERT INTO transfers (tx_id, actor, amount) VALUES (?, ?, ?)",
                                (tx_id, actor, 5000),
                            )
                            if should_fail:
                                raise ValueError("policy violation")
                            conn.execute("COMMIT")
                        except ValueError:
                            rollback_quietly(conn)
                            raise
                        except Exception:
                            rollback_quietly(conn)
                            raise

                    try:
                        retry_on_busy(run_biz_tx, on_retry=inc_busy)
                    except ValueError as exc:
                        outcome = "ROLLED_BACK"
                        detail = str(exc)
                    # Crucially, biz_conn has finished COMMIT/ROLLBACK before
                    # writing audit via the independent commit-safe writer.
                    assert audit_writer is not None
                    audit_writer.record(tx_id, actor, "HIGH_VALUE_TRANSFER", outcome, detail)
            except Exception as exc:
                _abort_barrier(barrier)
                with lock:
                    errors.append(f"{tx_id}: {type(exc).__name__}: {exc}")
            finally:
                conn.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_ops)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()

        if audit_writer is not None:
            audit_writer.close()
            busy_errors += audit_writer.busy_errors
            retries += audit_writer.retries

        check_conn = connect_sqlite(db_path, journal_mode="WAL", synchronous="FULL", busy_timeout_ms=5000)
        try:
            transfer_count = int(check_conn.execute("SELECT COUNT(*) AS cnt FROM transfers").fetchone()["cnt"])
            audit_total = int(check_conn.execute("SELECT COUNT(*) AS cnt FROM audit_logs").fetchone()["cnt"])
            audit_committed = int(
                check_conn.execute("SELECT COUNT(*) AS cnt FROM audit_logs WHERE outcome = 'COMMITTED'").fetchone()["cnt"]
            )
            audit_rolled_back = int(
                check_conn.execute("SELECT COUNT(*) AS cnt FROM audit_logs WHERE outcome = 'ROLLED_BACK'").fetchone()["cnt"]
            )
        finally:
            check_conn.close()

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    missing_audits = max(0, n_ops - audit_total)
    dirty_transfers = abs(transfer_count - expected_committed)
    defects = missing_audits + dirty_transfers + len(errors)

    return ScenarioOutcome(
        scenario="audit_rollback_loss",
        mode=mode,
        threads=n_ops,
        defects=defects,
        defect_label="missing audit rows",
        expected=f"transfers={expected_committed}, audit={n_ops} ({expected_committed} ok / {expected_rolled_back} rb)",
        actual=f"transfers={transfer_count}, audit={audit_total} ({audit_committed} ok / {audit_rolled_back} rb)",
        retries=retries,
        busy_errors=busy_errors,
        errors=errors,
        elapsed_ms=round(elapsed_ms, 2),
        passed=(
            defects == 0
            and transfer_count == expected_committed
            and audit_total == n_ops
            and audit_rolled_back == expected_rolled_back
        ),
        details={
            "total_ops": n_ops,
            "transfer_count": transfer_count,
            "expected_committed": expected_committed,
            "audit_total": audit_total,
            "audit_committed": audit_committed,
            "audit_rolled_back": audit_rolled_back,
            "missing_audits": missing_audits,
            "dirty_transfers": dirty_transfers,
        },
    )


# ---------------------------------------------------------------------------
# 5. refresh_replay_race
# ---------------------------------------------------------------------------

def _run_refresh_replay_race(mode: str) -> ScenarioOutcome:
    n_threads = 10
    root_jti = "tok-root-0"
    family_id = "fam-1"
    user_id = "u-42"
    schema = f"""
    CREATE TABLE refresh_tokens (
        jti TEXT PRIMARY KEY,
        family_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        status TEXT NOT NULL,
        parent_jti TEXT,
        replaced_by TEXT
    );
    CREATE TABLE issued_tokens (
        jti TEXT PRIMARY KEY,
        family_id TEXT NOT NULL,
        worker_id TEXT NOT NULL
    );
    CREATE TABLE security_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        family_id TEXT NOT NULL,
        jti TEXT NOT NULL,
        event TEXT NOT NULL,
        worker_id TEXT NOT NULL
    );
    INSERT INTO refresh_tokens (jti, family_id, user_id, status, parent_jti, replaced_by)
    VALUES ('{root_jti}', '{family_id}', '{user_id}', 'ACTIVE', NULL, NULL);
    """

    barrier = threading.Barrier(n_threads)
    lock = threading.Lock()
    replay_detections = 0
    retries = 0
    busy_errors = 0
    errors: list[str] = []

    def inc_busy() -> None:
        nonlocal busy_errors, retries
        with lock:
            busy_errors += 1
            retries += 1

    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="wallab_refresh_", ignore_cleanup_errors=True) as tmp:
        db_path = Path(tmp) / "lab.db"
        init_db_pragmas(db_path, journal_mode="WAL", synchronous="FULL", busy_timeout_ms=5000, schema_sql=schema)

        def worker(idx: int) -> None:
            nonlocal replay_detections
            worker_id = f"req-{idx:02d}"
            new_jti = f"tok-child-{idx:02d}"
            conn = connect_sqlite(db_path, journal_mode="WAL", synchronous="FULL", busy_timeout_ms=5000)
            try:
                if mode == "broken":
                    row = retry_on_busy(
                        lambda: conn.execute(
                            "SELECT status, family_id, user_id FROM refresh_tokens WHERE jti = ?",
                            (root_jti,),
                        ).fetchone(),
                        on_retry=inc_busy,
                    )
                    _wait_barrier(barrier)
                    if row is not None and row["status"] == "ACTIVE":
                        def rotate_naive() -> None:
                            try:
                                conn.execute("BEGIN IMMEDIATE")
                                conn.execute(
                                    "UPDATE refresh_tokens SET status = 'ROTATED', replaced_by = ? WHERE jti = ?",
                                    (new_jti, root_jti),
                                )
                                conn.execute(
                                    """
                                    INSERT INTO refresh_tokens (jti, family_id, user_id, status, parent_jti, replaced_by)
                                    VALUES (?, ?, ?, 'ACTIVE', ?, NULL)
                                    """,
                                    (new_jti, row["family_id"], row["user_id"], root_jti),
                                )
                                conn.execute(
                                    "INSERT INTO issued_tokens (jti, family_id, worker_id) VALUES (?, ?, ?)",
                                    (new_jti, row["family_id"], worker_id),
                                )
                                conn.execute("COMMIT")
                            except Exception:
                                rollback_quietly(conn)
                                raise

                        retry_on_busy(rotate_naive, on_retry=inc_busy)
                else:
                    _wait_barrier(barrier)

                    def rotate_atomic() -> str:
                        try:
                            conn.execute("BEGIN IMMEDIATE")
                            cur = conn.execute(
                                """
                                UPDATE refresh_tokens
                                   SET status = 'ROTATED', replaced_by = ?
                                 WHERE jti = ? AND status = 'ACTIVE'
                                """,
                                (new_jti, root_jti),
                            )
                            if cur.rowcount == 1:
                                conn.execute(
                                    """
                                    INSERT INTO refresh_tokens (jti, family_id, user_id, status, parent_jti, replaced_by)
                                    VALUES (?, ?, ?, 'ACTIVE', ?, NULL)
                                    """,
                                    (new_jti, family_id, user_id, root_jti),
                                )
                                conn.execute(
                                    "INSERT INTO issued_tokens (jti, family_id, worker_id) VALUES (?, ?, ?)",
                                    (new_jti, family_id, worker_id),
                                )
                                conn.execute("COMMIT")
                                return "ROTATED"

                            existing = conn.execute(
                                "SELECT status, family_id FROM refresh_tokens WHERE jti = ?",
                                (root_jti,),
                            ).fetchone()
                            if existing is not None and existing["status"] in ("ROTATED", "REVOKED"):
                                conn.execute(
                                    """
                                    UPDATE refresh_tokens
                                       SET status = 'REVOKED'
                                     WHERE family_id = ? AND status = 'ACTIVE'
                                    """,
                                    (existing["family_id"],),
                                )
                                conn.execute(
                                    """
                                    INSERT INTO security_events (family_id, jti, event, worker_id)
                                    VALUES (?, ?, 'REPLAY_FAMILY_REVOKED', ?)
                                    """,
                                    (existing["family_id"], root_jti, worker_id),
                                )
                                conn.execute("COMMIT")
                                return "REPLAY_REVOKED"

                            conn.execute("ROLLBACK")
                            return "INVALID"
                        except Exception:
                            rollback_quietly(conn)
                            raise

                    result = retry_on_busy(rotate_atomic, on_retry=inc_busy)
                    if result == "REPLAY_REVOKED":
                        with lock:
                            replay_detections += 1
            except Exception as exc:
                _abort_barrier(barrier)
                with lock:
                    errors.append(f"{worker_id}: {type(exc).__name__}: {exc}")
            finally:
                conn.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()

        check_conn = connect_sqlite(db_path, journal_mode="WAL", synchronous="FULL", busy_timeout_ms=5000)
        try:
            issued_count = int(check_conn.execute("SELECT COUNT(*) AS cnt FROM issued_tokens").fetchone()["cnt"])
            active_count = int(
                check_conn.execute(
                    "SELECT COUNT(*) AS cnt FROM refresh_tokens WHERE family_id = ? AND status = 'ACTIVE'",
                    (family_id,),
                ).fetchone()["cnt"]
            )
            revoked_events = int(
                check_conn.execute("SELECT COUNT(*) AS cnt FROM security_events").fetchone()["cnt"]
            )
        finally:
            check_conn.close()

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    parallel_reuses = max(0, issued_count - 1)
    unrevoked_family = 1 if active_count > 0 else 0
    defects = parallel_reuses + unrevoked_family + len(errors)

    return ScenarioOutcome(
        scenario="refresh_replay_race",
        mode=mode,
        threads=n_threads,
        defects=defects,
        defect_label="illegal rotations / unrevoked",
        expected="issued=1, active_after_replay=0, family_revoked=True",
        actual=f"issued={issued_count}, active_after_replay={active_count}, family_revoked={active_count == 0}",
        retries=retries,
        busy_errors=busy_errors,
        errors=errors,
        elapsed_ms=round(elapsed_ms, 2),
        passed=(defects == 0 and issued_count == 1 and active_count == 0 and replay_detections == n_threads - 1),
        details={
            "issued_count": issued_count,
            "active_after_replay": active_count,
            "replay_detections": replay_detections,
            "revoked_events": revoked_events,
            "parallel_reuses": parallel_reuses,
            "family_revoked": active_count == 0,
        },
    )


# ---------------------------------------------------------------------------
# 6. scd2_overlap
# ---------------------------------------------------------------------------

def audit_scd2_invariants(conn: sqlite3.Connection, customer_id: str) -> dict[str, Any]:
    """Audit SCD Type 2 history invariants for a single customer."""
    rows = conn.execute(
        """
        SELECT row_id, tier, valid_from, valid_to, is_current
          FROM customer_tier
         WHERE customer_id = ?
         ORDER BY valid_from ASC, row_id ASC
        """,
        (customer_id,),
    ).fetchall()

    current_rows = [r for r in rows if int(r["is_current"]) == 1]
    current_count = len(current_rows)
    multi_current = max(0, current_count - 1) if current_count > 1 else (1 if current_count == 0 else 0)

    open_ended_mismatch = 0
    invalid_range = 0
    for r in rows:
        is_cur = int(r["is_current"]) == 1
        vf = int(r["valid_from"])
        vt = r["valid_to"]
        if is_cur and vt is not None:
            open_ended_mismatch += 1
        elif not is_cur and vt is None:
            open_ended_mismatch += 1
        if vt is not None and int(vt) <= vf:
            invalid_range += 1

    overlaps = 0
    gaps = 0
    for i in range(len(rows) - 1):
        curr_end = rows[i]["valid_to"]
        next_start = int(rows[i + 1]["valid_from"])
        if curr_end is None:
            # An open interval followed by another row always overlaps.
            overlaps += 1
        elif int(curr_end) > next_start:
            overlaps += 1
        elif int(curr_end) < next_start:
            gaps += 1

    total_defects = multi_current + open_ended_mismatch + invalid_range + overlaps + gaps
    return {
        "row_count": len(rows),
        "current_count": current_count,
        "multi_current": multi_current,
        "open_ended_mismatch": open_ended_mismatch,
        "invalid_range": invalid_range,
        "overlaps": overlaps,
        "gaps": gaps,
        "total_defects": total_defects,
    }


def _run_scd2_overlap(mode: str) -> ScenarioOutcome:
    n_threads = 10
    customer_id = "cust-1"
    tiers = ["SILVER", "GOLD", "PLATINUM", "VIP", "GOLD", "DIAMOND", "VIP", "SILVER", "GOLD", "PLATINUM"]
    schema_broken = """
    CREATE TABLE customer_tier (
        row_id INTEGER PRIMARY KEY AUTOINCREMENT,
        customer_id TEXT NOT NULL,
        tier TEXT NOT NULL,
        valid_from INTEGER NOT NULL,
        valid_to INTEGER,
        is_current INTEGER NOT NULL
    );
    INSERT INTO customer_tier (customer_id, tier, valid_from, valid_to, is_current)
    VALUES ('cust-1', 'BRONZE', 1, NULL, 1);
    """
    schema_fixed = schema_broken + """
    CREATE UNIQUE INDEX idx_customer_current
        ON customer_tier (customer_id)
     WHERE is_current = 1;
    """

    barrier = threading.Barrier(n_threads)
    lock = threading.Lock()
    retries = 0
    busy_errors = 0
    errors: list[str] = []

    def inc_busy() -> None:
        nonlocal busy_errors, retries
        with lock:
            busy_errors += 1
            retries += 1

    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="wallab_scd2_", ignore_cleanup_errors=True) as tmp:
        db_path = Path(tmp) / "lab.db"
        init_db_pragmas(
            db_path,
            journal_mode="WAL",
            synchronous="FULL",
            busy_timeout_ms=5000,
            schema_sql=schema_broken if mode == "broken" else schema_fixed,
        )

        def worker(idx: int) -> None:
            new_tier = tiers[idx % len(tiers)]
            requested_ts = 10 + idx * 10
            conn = connect_sqlite(db_path, journal_mode="WAL", synchronous="FULL", busy_timeout_ms=5000)
            try:
                if mode == "broken":
                    row = retry_on_busy(
                        lambda: conn.execute(
                            "SELECT row_id FROM customer_tier WHERE customer_id = ? AND is_current = 1",
                            (customer_id,),
                        ).fetchone(),
                        on_retry=inc_busy,
                    )
                    target_id = int(row["row_id"])
                    _wait_barrier(barrier)

                    def write_naive() -> None:
                        try:
                            conn.execute("BEGIN IMMEDIATE")
                            conn.execute(
                                "UPDATE customer_tier SET valid_to = ?, is_current = 0 WHERE row_id = ?",
                                (requested_ts, target_id),
                            )
                            conn.execute(
                                """
                                INSERT INTO customer_tier (customer_id, tier, valid_from, valid_to, is_current)
                                VALUES (?, ?, ?, NULL, 1)
                                """,
                                (customer_id, new_tier, requested_ts),
                            )
                            conn.execute("COMMIT")
                        except Exception:
                            rollback_quietly(conn)
                            raise

                    retry_on_busy(write_naive, on_retry=inc_busy)
                else:
                    _wait_barrier(barrier)

                    def write_serialized() -> None:
                        try:
                            conn.execute("BEGIN IMMEDIATE")
                            current = conn.execute(
                                """
                                SELECT row_id, valid_from
                                  FROM customer_tier
                                 WHERE customer_id = ? AND is_current = 1
                                """,
                                (customer_id,),
                            ).fetchone()
                            if current is None:
                                raise RuntimeError(f"missing current SCD2 row for {customer_id}")
                            cur_id = int(current["row_id"])
                            cur_from = int(current["valid_from"])
                            effective_from = max(requested_ts, cur_from + 1)
                            conn.execute(
                                """
                                UPDATE customer_tier
                                   SET valid_to = ?, is_current = 0
                                 WHERE row_id = ? AND is_current = 1
                                """,
                                (effective_from, cur_id),
                            )
                            conn.execute(
                                """
                                INSERT INTO customer_tier (customer_id, tier, valid_from, valid_to, is_current)
                                VALUES (?, ?, ?, NULL, 1)
                                """,
                                (customer_id, new_tier, effective_from),
                            )
                            conn.execute("COMMIT")
                        except Exception:
                            rollback_quietly(conn)
                            raise

                    retry_on_busy(write_serialized, on_retry=inc_busy)
            except Exception as exc:
                _abort_barrier(barrier)
                with lock:
                    errors.append(f"upd-{idx}: {type(exc).__name__}: {exc}")
            finally:
                conn.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()

        check_conn = connect_sqlite(db_path, journal_mode="WAL", synchronous="FULL", busy_timeout_ms=5000)
        try:
            audit = audit_scd2_invariants(check_conn, customer_id)
        finally:
            check_conn.close()

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    defects = int(audit["total_defects"]) + len(errors)
    expected_rows = 1 + n_threads

    return ScenarioOutcome(
        scenario="scd2_overlap",
        mode=mode,
        threads=n_threads,
        defects=defects,
        defect_label="SCD2 invariant violations",
        expected=f"rows={expected_rows}, current=1, overlaps=0, gaps=0",
        actual=(
            f"rows={audit['row_count']}, current={audit['current_count']}, "
            f"overlaps={audit['overlaps']}, gaps={audit['gaps']}"
        ),
        retries=retries,
        busy_errors=busy_errors,
        errors=errors,
        elapsed_ms=round(elapsed_ms, 2),
        passed=(defects == 0 and audit["row_count"] == expected_rows),
        details=audit,
    )


# ---------------------------------------------------------------------------
# Registry & runner helpers
# ---------------------------------------------------------------------------

SCENARIO_SPECS: tuple[ScenarioSpec, ...] = (
    ScenarioSpec(
        name="lost_update",
        title="丢失更新 (Lost Update)",
        summary="12 个线程同时读取账户余额 (1000, v1) 并各自 +100 后覆盖写入。",
        invariant="final_balance == 2200 且 final_version == 13（0 次更新丢失）。",
        root_cause="无条件读-改-写（SELECT 后无版本校验 UPDATE）导致后写入覆盖先写入的结果。",
        fix_strategy="乐观锁 CAS：UPDATE ... SET balance=?, version=? WHERE id=? AND version=?，rowcount==0 时重试。",
        broken_code=(
            "# BROKEN: naive read-modify-write\n"
            "row = conn.execute(\n"
            "    'SELECT balance, version FROM accounts WHERE id = 1'\n"
            ").fetchone()\n"
            "# <-- concurrent readers see the same snapshot here\n"
            "conn.execute(\n"
            "    'UPDATE accounts SET balance = ?, version = ? WHERE id = 1',\n"
            "    (row['balance'] + delta, row['version'] + 1),\n"
            ")"
        ),
        fixed_code=(
            "# FIXED: optimistic locking CAS retry loop\n"
            "while True:\n"
            "    row = conn.execute(\n"
            "        'SELECT balance, version FROM accounts WHERE id = 1'\n"
            "    ).fetchone()\n"
            "    cur = conn.execute(\n"
            "        'UPDATE accounts SET balance = ?, version = ? '\n"
            "        'WHERE id = 1 AND version = ?',\n"
            "        (row['balance'] + delta, row['version'] + 1, row['version']),\n"
            "    )\n"
            "    if cur.rowcount == 1:\n"
            "        break  # winner; otherwise backoff and retry"
        ),
        runner=_run_lost_update,
    ),
    ScenarioSpec(
        name="flash_oversell",
        title="秒杀超卖 (Flash Oversell)",
        summary="初始库存 5，20 个并发线程同时下单扣减 1 件库存。",
        invariant="成功订单 == 5，最终库存 == 0，库存永不为负。",
        root_cause="先 SELECT 判断 stock >= 1，再独立开启写事务无条件扣减，检查与扣减非原子。",
        fix_strategy="BEGIN IMMEDIATE 内执行条件扣减 UPDATE ... WHERE sku=? AND stock>=?，并加 CHECK (stock >= 0) 兜底。",
        broken_code=(
            "# BROKEN: check-then-act outside write lock\n"
            "stock = conn.execute(\n"
            "    \"SELECT stock FROM inventory WHERE sku = 'SKU-001'\"\n"
            ").fetchone()['stock']\n"
            "if stock >= qty:\n"
            "    conn.execute('BEGIN IMMEDIATE')\n"
            "    conn.execute(\n"
            "        \"UPDATE inventory SET stock = stock - ? WHERE sku = 'SKU-001'\",\n"
            "        (qty,),\n"
            "    )\n"
            "    conn.execute('INSERT INTO orders ...')\n"
            "    conn.execute('COMMIT')"
        ),
        fixed_code=(
            "# FIXED: atomic conditional UPDATE + CHECK(stock >= 0)\n"
            "conn.execute('BEGIN IMMEDIATE')\n"
            "cur = conn.execute(\n"
            "    \"UPDATE inventory SET stock = stock - ? \"\n"
            "    \"WHERE sku = 'SKU-001' AND stock >= ?\",\n"
            "    (qty, qty),\n"
            ")\n"
            "if cur.rowcount == 1:\n"
            "    conn.execute('INSERT INTO orders ...')\n"
            "    conn.execute('COMMIT')\n"
            "else:\n"
            "    conn.execute('ROLLBACK')"
        ),
        runner=_run_flash_oversell,
    ),
    ScenarioSpec(
        name="outbox_double_claim",
        title="Outbox 重复消费 (Double Claim)",
        summary="10 条 PENDING 事件，8 个 Worker 并发抢占并投递。",
        invariant="总投递次数 == 唯一事件数 == 10（0 重复投递，0 遗漏）。",
        root_cause="无锁 SELECT PENDING 后再更新状态，多个 Worker 拿到同一条事件 ID 并重复投递。",
        fix_strategy="BEGIN IMMEDIATE 原子租约抢占（含 lease_until 过期回收）+ 完成阶段 worker_id/status 栅栏校验。",
        broken_code=(
            "# BROKEN: unserialized SELECT PENDING then UPDATE\n"
            "row = conn.execute(\n"
            "    \"SELECT id FROM outbox WHERE status = 'PENDING' ORDER BY id LIMIT 1\"\n"
            ").fetchone()\n"
            "conn.execute('BEGIN IMMEDIATE')\n"
            "conn.execute(\"UPDATE outbox SET status='CLAIMED', worker_id=? WHERE id=?\",\n"
            "             (worker_id, row['id']))\n"
            "conn.execute('INSERT INTO deliveries (event_id, worker_id) VALUES (?, ?)',\n"
            "             (row['id'], worker_id))\n"
            "conn.execute('COMMIT')"
        ),
        fixed_code=(
            "# FIXED: BEGIN IMMEDIATE lease claim + fenced completion\n"
            "conn.execute('BEGIN IMMEDIATE')\n"
            "row = conn.execute(\n"
            "    \"SELECT id FROM outbox \"\n"
            "    \"WHERE status='PENDING' OR (status='CLAIMED' AND lease_until < ?) \"\n"
            "    \"ORDER BY id LIMIT 1\", (now,)\n"
            ").fetchone()\n"
            "if row:\n"
            "    conn.execute(\"UPDATE outbox SET status='CLAIMED', worker_id=?, lease_until=? WHERE id=?\",\n"
            "                 (worker_id, now + 30, row['id']))\n"
            "    conn.execute('COMMIT')\n"
            "# later: UPDATE outbox SET status='DONE' WHERE id=? AND worker_id=? AND status='CLAIMED'"
        ),
        runner=_run_outbox_double_claim,
    ),
    ScenarioSpec(
        name="audit_rollback_loss",
        title="审计日志回滚蒸发 (Audit Rollback Loss)",
        summary="10 笔高危转账并发执行，其中 4 笔成功、6 笔触发策略校验回滚。",
        invariant="业务表 transfers == 4，且审计表 audit_logs == 10（4 COMMITTED + 6 ROLLED_BACK）。",
        root_cause="审计日志写入与业务事务绑定在同一连接与同一 BEGIN/ROLLBACK 边界内，失败回滚连带抹除审计证据。",
        fix_strategy="业务事务先行 COMMIT/ROLLBACK 释放写锁后，再经独立连接/单写线程提交 commit-safe 审计记录。",
        broken_code=(
            "# BROKEN: audit insert inside the failing business tx\n"
            "conn.execute('BEGIN IMMEDIATE')\n"
            "conn.execute('INSERT INTO transfers ...')\n"
            "conn.execute('INSERT INTO audit_logs ...')\n"
            "if policy_failed:\n"
            "    conn.execute('ROLLBACK')  # <-- evaporates the audit row too!\n"
            "else:\n"
            "    conn.execute('COMMIT')"
        ),
        fixed_code=(
            "# FIXED: finish business tx first, then independent audit writer\n"
            "try:\n"
            "    conn.execute('BEGIN IMMEDIATE')\n"
            "    conn.execute('INSERT INTO transfers ...')\n"
            "    if policy_failed:\n"
            "        raise ValueError('policy violation')\n"
            "    conn.execute('COMMIT')\n"
            "    outcome = 'COMMITTED'\n"
            "except ValueError:\n"
            "    conn.execute('ROLLBACK')  # lock released before audit write\n"
            "    outcome = 'ROLLED_BACK'\n"
            "audit_writer.record(tx_id, actor, 'HIGH_VALUE_TRANSFER', outcome, detail)"
        ),
        runner=_run_audit_rollback_loss,
    ),
    ScenarioSpec(
        name="refresh_replay_race",
        title="JWT Refresh 重放竞态 (Replay Race)",
        summary="10 个并发请求携带同一个有效 refresh token 同时发起轮换。",
        invariant="仅 1 个请求轮换成功；其余 9 个触发重放检测并吊销整个 token family（active == 0）。",
        root_cause="先查询 token 状态为 ACTIVE 再轮换签发，并行重放请求全部通过校验，签发多条有效子令牌。",
        fix_strategy="BEGIN IMMEDIATE 内条件更新 WHERE jti=? AND status='ACTIVE'；rowcount==0 且状态已轮换时吊销整族。",
        broken_code=(
            "# BROKEN: non-atomic read status then issue new token\n"
            "row = conn.execute(\n"
            "    'SELECT status, family_id FROM refresh_tokens WHERE jti = ?', (jti,)\n"
            ").fetchone()\n"
            "if row['status'] == 'ACTIVE':\n"
            "    conn.execute('BEGIN IMMEDIATE')\n"
            "    conn.execute(\"UPDATE refresh_tokens SET status='ROTATED' WHERE jti=?\", (jti,))\n"
            "    conn.execute('INSERT INTO refresh_tokens ...')  # minted N times!\n"
            "    conn.execute('COMMIT')"
        ),
        fixed_code=(
            "# FIXED: single-winner atomic rotation + family revoke on replay\n"
            "conn.execute('BEGIN IMMEDIATE')\n"
            "cur = conn.execute(\n"
            "    \"UPDATE refresh_tokens SET status='ROTATED', replaced_by=? \"\n"
            "    \"WHERE jti=? AND status='ACTIVE'\", (new_jti, jti),\n"
            ")\n"
            "if cur.rowcount == 1:\n"
            "    conn.execute('INSERT INTO refresh_tokens ...')  # single winner\n"
            "else:\n"
            "    conn.execute(\"UPDATE refresh_tokens SET status='REVOKED' \"\n"
            "                 \"WHERE family_id=? AND status='ACTIVE'\", (family_id,))\n"
            "conn.execute('COMMIT')"
        ),
        runner=_run_refresh_replay_race,
    ),
    ScenarioSpec(
        name="scd2_overlap",
        title="SCD2 历史区间重叠 (Interval Overlap)",
        summary="10 个并发线程同时更新同一客户的会员等级缓慢变化维 (SCD Type 2) 记录。",
        invariant="共 11 条版本行，仅 1 条 is_current=1，区间首尾衔接无重叠、无空洞。",
        root_cause="未串行化关闭旧版本与插入新版本，导致同一旧行被反复关闭且产生多条 current 记录和重叠区间。",
        fix_strategy="BEGIN IMMEDIATE 串行关闭+插入并强制 valid_from 单调递增，叠加 partial UNIQUE 索引兜底 + 审计器校验。",
        broken_code=(
            "# BROKEN: unserialized close + insert on stale current row_id\n"
            "row = conn.execute(\n"
            "    'SELECT row_id FROM customer_tier WHERE customer_id=? AND is_current=1'\n"
            ").fetchone()\n"
            "conn.execute('BEGIN IMMEDIATE')\n"
            "conn.execute('UPDATE customer_tier SET valid_to=?, is_current=0 WHERE row_id=?',\n"
            "             (ts, row['row_id']))\n"
            "conn.execute('INSERT INTO customer_tier (..., valid_from, valid_to, is_current) '\n"
            "             'VALUES (..., ?, NULL, 1)', (ts,))\n"
            "conn.execute('COMMIT')"
        ),
        fixed_code=(
            "# FIXED: BEGIN IMMEDIATE + monotonic valid_from + partial unique index\n"
            "# CREATE UNIQUE INDEX idx_customer_current ON customer_tier(customer_id) WHERE is_current = 1;\n"
            "conn.execute('BEGIN IMMEDIATE')\n"
            "cur = conn.execute('SELECT row_id, valid_from FROM customer_tier '\n"
            "                   'WHERE customer_id=? AND is_current=1', (cid,)).fetchone()\n"
            "eff = max(requested_ts, cur['valid_from'] + 1)\n"
            "conn.execute('UPDATE customer_tier SET valid_to=?, is_current=0 '\n"
            "             'WHERE row_id=? AND is_current=1', (eff, cur['row_id']))\n"
            "conn.execute('INSERT INTO customer_tier (..., valid_from, valid_to, is_current) '\n"
            "             'VALUES (..., ?, NULL, 1)', (eff,))\n"
            "conn.execute('COMMIT')"
        ),
        runner=_run_scd2_overlap,
    ),
)

SCENARIO_MAP: dict[str, ScenarioSpec] = {spec.name: spec for spec in SCENARIO_SPECS}
SCENARIO_NAMES: tuple[str, ...] = tuple(spec.name for spec in SCENARIO_SPECS)


def run_scenario(name: str, *, mode: str = "both") -> ScenarioComparison:
    """Run one scenario in ``broken``, ``fixed``, or ``both`` modes."""
    if name not in SCENARIO_MAP:
        raise ValueError(f"Unknown scenario '{name}'. Expected one of: {', '.join(SCENARIO_NAMES)}")
    if mode not in ("both", "broken", "fixed"):
        raise ValueError(f"Unknown mode '{mode}'. Expected 'both', 'broken', or 'fixed'.")
    spec = SCENARIO_MAP[name]
    broken_res = spec.runner("broken") if mode in ("both", "broken") else None
    fixed_res = spec.runner("fixed") if mode in ("both", "fixed") else None
    return ScenarioComparison(
        scenario=spec.name,
        title=spec.title,
        summary=spec.summary,
        invariant=spec.invariant,
        root_cause=spec.root_cause,
        fix_strategy=spec.fix_strategy,
        broken_code=spec.broken_code,
        fixed_code=spec.fixed_code,
        broken=broken_res,
        fixed=fixed_res,
    )


def run_all_scenarios(*, mode: str = "both") -> list[ScenarioComparison]:
    """Run all 6 registered concurrency scenarios in order."""
    return [run_scenario(name, mode=mode) for name in SCENARIO_NAMES]
