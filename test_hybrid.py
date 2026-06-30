"""Tests for hybrid (vector + keyword) retrieval, FTS sync, and thread safety.

Run with:  uv run python test_hybrid.py
Uses throwaway temp databases so it never touches real ~/.config memory.
"""

from __future__ import annotations

import tempfile
import threading
from pathlib import Path

from memory_engine import MemoryEngine


def test_keyword_recall() -> None:
    """An exact identifier should be found via the BM25 leg and rank first."""
    print("\n=== Hybrid: keyword recall ===")
    with tempfile.TemporaryDirectory() as tmp:
        eng = MemoryEngine(db_path=Path(tmp) / "kw.db")
        try:
            eng.store("Customer onboarding flow uses a three-step wizard.", project_tag="kw")
            eng.store("We deploy to production on Friday afternoons.", project_tag="kw")
            eng.store(
                "Feature flag NEON_PULSE_4417 controls the new dashboard rollout.",
                project_tag="kw",
            )

            # A bag-of-symbols query with no natural-language overlap — the case
            # pure embeddings tend to fumble and exact keyword search nails.
            hits = eng.search("NEON_PULSE_4417", project_tag="kw", limit=3)
            for h in hits:
                print(f"   #{h['id']}  rel={h['relevance']:.2f}  {h['content'][:48]}")
            assert hits, "expected a keyword hit"
            assert "NEON_PULSE_4417" in hits[0]["content"], "exact token should rank first"
            assert "relevance" in hits[0], "results must expose fused relevance"
        finally:
            eng.close()
    print("keyword recall OK")


def test_fts_sync_on_delete() -> None:
    """Deleting a memory must also drop it from the full-text index."""
    print("\n=== Hybrid: FTS sync on delete ===")
    with tempfile.TemporaryDirectory() as tmp:
        eng = MemoryEngine(db_path=Path(tmp) / "sync.db")
        try:
            eng.store(
                "Grafana dashboard URL is dashboards.internal/observability.",
                project_tag="ops",
            )
            assert eng.search("observability", project_tag="ops", limit=5), "find before wipe"
            eng.wipe_project("ops")
            # True indexed-doc count lives in the FTS5 docsize shadow table.
            indexed = eng._conn.execute(
                "SELECT count(*) FROM fts_memories_docsize"
            ).fetchone()[0]
            print(f"indexed docs after wipe: {indexed}")
            assert indexed == 0, "FTS index must be emptied by the delete trigger"
            assert eng.search("observability", project_tag="ops", limit=5) == []
        finally:
            eng.close()
    print("FTS sync OK")


def test_migration_backfill() -> None:
    """Re-opening a DB whose FTS index is empty rebuilds it from content."""
    print("\n=== Hybrid: FTS backfill on open ===")
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "legacy.db"
        eng = MemoryEngine(db_path=db)
        try:
            eng.store("The canary endpoint lives at /api/v2/canary.", project_tag="legacy")
            # Simulate a database created before FTS existed: empty the index only,
            # leaving the content rows in place.
            eng._conn.execute("INSERT INTO fts_memories(fts_memories) VALUES ('delete-all')")
            eng._conn.commit()
            assert (
                eng._conn.execute("SELECT count(*) FROM fts_memories_docsize").fetchone()[0]
                == 0
            )
        finally:
            eng.close()

        # A fresh engine over the same file should backfill the index on init.
        eng2 = MemoryEngine(db_path=db)
        try:
            rebuilt = eng2._conn.execute(
                "SELECT count(*) FROM fts_memories_docsize"
            ).fetchone()[0]
            print(f"indexed docs after re-open: {rebuilt}")
            assert rebuilt == 1, "migration should rebuild the FTS index"
            assert eng2.search("canary", project_tag="legacy", limit=5), "recall restored"
        finally:
            eng2.close()
    print("backfill OK")


def test_concurrent_access() -> None:
    """Many threads storing and searching at once must not error or corrupt."""
    print("\n=== Thread safety: concurrent store/search ===")
    with tempfile.TemporaryDirectory() as tmp:
        eng = MemoryEngine(db_path=Path(tmp) / "concurrent.db")
        try:
            eng.store("warm up the lazy model before the threads start", project_tag="t")

            errors: list[Exception] = []

            def worker(n: int) -> None:
                try:
                    for i in range(10):
                        eng.store(f"thread {n} fact number {i}", project_tag="t")
                        eng.search("fact number", project_tag="t", limit=3)
                except Exception as exc:  # noqa: BLE001 - record and fail the test
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            assert not errors, f"concurrent access raised: {errors[:3]}"
            total = eng._conn.execute(
                "SELECT count(*) FROM memories WHERE project_tag = 't'"
            ).fetchone()[0]
            vecs = eng._conn.execute("SELECT count(*) FROM vec_memories").fetchone()[0]
            print(f"stored {total} memories across 8 threads; vectors={vecs}")
            assert total == 1 + 8 * 10, "every concurrent write should have landed"
            assert vecs == total, "vector rows must match memory rows"
        finally:
            eng.close()
    print("concurrency OK")


if __name__ == "__main__":
    test_keyword_recall()
    test_fts_sync_on_delete()
    test_migration_backfill()
    test_concurrent_access()
    print("\nALL HYBRID TESTS PASSED")
