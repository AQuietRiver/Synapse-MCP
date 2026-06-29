"""Feature test for activity log, blacklist, access/decay scoring, and nuke.

Run with:  uv run python test_features.py
Uses a throwaway temp database so it never touches real ~/.config memory.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from memory_engine import BlacklistedContentError, MemoryEngine, compute_decay_score


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        eng = MemoryEngine(db_path=Path(tmp) / "feat.db")

        # --- Blacklist enforcement ---
        print("\n=== Blacklist ===")
        assert eng.add_blacklist_term("password") is True
        assert eng.add_blacklist_term("password") is False  # dup ignored
        eng.add_blacklist_term(".env")
        ok_id = eng.store("The build uses Rust and Tauri.", project_tag="proj")
        print(f"clean store ok -> #{ok_id}")
        try:
            eng.store("the db PASSWORD is hunter2", project_tag="proj")
            raise AssertionError("expected BlacklistedContentError")
        except BlacklistedContentError as e:
            print(f"blocked as expected on term: {e.term!r}")
        assert eng.match_blacklist("cat .env") == ".env"

        # --- Activity log + redaction ---
        print("\n=== Activity log ===")
        eng.log_activity("store_memory", "proj", "The build uses Rust.", "stored #1")
        eng.log_activity("store_memory", "proj", "leaked password = hunter2", "blocked")
        rows = eng._conn.execute(
            "SELECT tool, detail, result FROM activity_log ORDER BY id"
        ).fetchall()
        for r in rows:
            print(f"  {r['tool']:14} | {r['result']:12} | {r['detail'][:50]}")
        redacted = [r for r in rows if "redacted" in r["detail"]]
        assert redacted, "blacklisted detail should be redacted in the log"
        print("redaction OK")

        # --- Access tracking + decay score ---
        print("\n=== Access tracking & decay ===")
        before = eng._conn.execute(
            "SELECT access_count FROM memories WHERE id=?", (ok_id,)
        ).fetchone()[0]
        hits = eng.search("rust tauri build", project_tag="proj", limit=5)
        after = eng._conn.execute(
            "SELECT access_count FROM memories WHERE id=?", (ok_id,)
        ).fetchone()[0]
        print(f"access_count {before} -> {after}; search returned score={hits[0]['score']}")
        assert after == before + 1, "search should reinforce access_count"
        assert hits[0]["score"] >= 95, "fresh memory should score near 100"

        # decay sanity: a 90-day-old, never-accessed memory should score low
        old_score = compute_decay_score("2000-01-01 00:00:00", None, 0)
        print(f"ancient memory score = {old_score}")
        assert old_score < 5

        # --- Nuke ---
        print("\n=== Nuke ===")
        eng.store("another fact", project_tag="other")
        total = eng._conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
        removed = eng.wipe_all()
        remaining = eng._conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
        vec_remaining = eng._conn.execute(
            "SELECT COUNT(*) FROM vec_memories"
        ).fetchone()[0]
        print(f"had {total}, nuked {removed}, remaining {remaining}, vectors {vec_remaining}")
        assert remaining == 0 and vec_remaining == 0, "nuke must clear both tables"

        eng.close()
    print("\nALL FEATURE TESTS PASSED")


if __name__ == "__main__":
    main()
