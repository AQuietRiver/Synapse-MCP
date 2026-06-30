"""Core database and embedding engine for the Synapse-MCP server.

Owns the SQLite schema shared with the companion desktop UI:
  - memories       : metadata + access tracking for each stored fact
  - vec_memories   : sqlite_vec virtual table holding the 384-dim embeddings
  - activity_log   : append-only audit trail of every tool invocation
  - blacklist      : terms the agent is forbidden from memorizing
"""

from __future__ import annotations

import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import sqlite_vec
from sentence_transformers import SentenceTransformer

EMBED_DIM: int = 384
DEFAULT_DB_PATH: Path = Path.home() / ".config" / "local_memory_mcp" / "memory.db"
_MODEL_NAME: str = "all-MiniLM-L6-v2"

# Decay/importance scoring knobs (see compute_decay_score).
_DECAY_HALFLIFE_DAYS: float = 30.0
_ACCESS_BOOST_PER_HIT: float = 0.05
_ACCESS_BOOST_CAP: float = 0.5

# Search ranking blend: how much fused relevance (vector + keyword) vs.
# importance/recency decides final order (see MemoryEngine.search). Sum to 1.0.
_SEMANTIC_WEIGHT: float = 0.8
_IMPORTANCE_WEIGHT: float = 0.2

# Reciprocal Rank Fusion constant. Larger flattens the contribution of rank
# position; 60 is the value from the original RRF paper and a common default.
_RRF_K: int = 60


class BlacklistedContentError(ValueError):
    """Raised when content matches a blacklisted term and must not be stored."""

    def __init__(self, term: str) -> None:
        self.term = term
        super().__init__(f"content matches blacklisted term: {term!r}")


def compute_decay_score(
    created_at: str,
    last_accessed_at: str | None,
    access_count: int,
) -> int:
    """Return a 0-100 importance score.

    Recency drives the score via exponential decay (30-day half-life), measured
    from the most recent access if any, else creation. Frequently-recalled
    memories get a bounded reinforcement boost so useful facts decay slower.
    """
    basis = last_accessed_at or created_at
    try:
        ts = datetime.fromisoformat(basis)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
    except ValueError:
        return 0
    age_days = max(0.0, (datetime.now(timezone.utc) - ts).total_seconds() / 86400.0)
    base = 0.5 ** (age_days / _DECAY_HALFLIFE_DAYS)
    boost = min(_ACCESS_BOOST_CAP, _ACCESS_BOOST_PER_HIT * access_count)
    return int(round(100 * min(1.0, base + boost)))


class MemoryEngine:
    """Manages vector storage and retrieval using SQLite + sqlite_vec.

    A single instance is safe to share within one process. The companion Tauri
    UI opens its own connection; WAL mode plus a busy timeout lets both read and
    write the same file without blocking each other.
    """

    def __init__(self, db_path: Path = DEFAULT_DB_PATH) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        # One connection is shared across the process. FastMCP can dispatch tool
        # calls from multiple threads, so every access to the connection is
        # serialized through this reentrant lock (reentrant because some public
        # methods call others, e.g. store -> match_blacklist).
        self._lock = threading.RLock()
        self._conn = self._open_connection()
        self._init_schema()
        self._model: SentenceTransformer | None = None  # lazy-loaded on first encode

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _open_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.enable_load_extension(False)  # re-disable: defence-in-depth
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")  # wait up to 5s for the other writer
        return conn

    def _init_schema(self) -> None:
        self._conn.executescript("""
            CREATE TABLE IF NOT EXISTS memories (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                content          TEXT    NOT NULL,
                metadata         TEXT    NOT NULL DEFAULT '',
                project_tag      TEXT    NOT NULL DEFAULT 'global',
                created_at       TEXT    NOT NULL DEFAULT (datetime('now')),
                access_count     INTEGER NOT NULL DEFAULT 0,
                last_accessed_at TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_memories_project_tag
                ON memories (project_tag);

            CREATE VIRTUAL TABLE IF NOT EXISTS vec_memories USING vec0(
                embedding float[384]
            );

            -- Full-text index over content, kept in sync with `memories` via the
            -- triggers below. Used alongside vector search for hybrid retrieval.
            CREATE VIRTUAL TABLE IF NOT EXISTS fts_memories USING fts5(
                content,
                content='memories',
                content_rowid='id',
                tokenize='unicode61'
            );

            CREATE TRIGGER IF NOT EXISTS memories_fts_ai
            AFTER INSERT ON memories BEGIN
                INSERT INTO fts_memories(rowid, content) VALUES (new.id, new.content);
            END;

            CREATE TRIGGER IF NOT EXISTS memories_fts_ad
            AFTER DELETE ON memories BEGIN
                INSERT INTO fts_memories(fts_memories, rowid, content)
                VALUES ('delete', old.id, old.content);
            END;

            CREATE TRIGGER IF NOT EXISTS memories_fts_au
            AFTER UPDATE ON memories BEGIN
                INSERT INTO fts_memories(fts_memories, rowid, content)
                VALUES ('delete', old.id, old.content);
                INSERT INTO fts_memories(rowid, content) VALUES (new.id, new.content);
            END;

            CREATE TABLE IF NOT EXISTS activity_log (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                ts          TEXT    NOT NULL DEFAULT (datetime('now')),
                tool        TEXT    NOT NULL,
                project_tag TEXT    NOT NULL DEFAULT '',
                detail      TEXT    NOT NULL DEFAULT '',
                result      TEXT    NOT NULL DEFAULT ''
            );

            CREATE INDEX IF NOT EXISTS idx_activity_ts ON activity_log (ts DESC);

            CREATE TABLE IF NOT EXISTS blacklist (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                term       TEXT    NOT NULL UNIQUE COLLATE NOCASE,
                created_at TEXT    NOT NULL DEFAULT (datetime('now'))
            );
        """)
        self._migrate()
        self._conn.commit()

    def _migrate(self) -> None:
        """Add columns introduced after the first release to pre-existing DBs."""
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(memories)").fetchall()}
        if "access_count" not in cols:
            self._conn.execute(
                "ALTER TABLE memories ADD COLUMN access_count INTEGER NOT NULL DEFAULT 0"
            )
        if "last_accessed_at" not in cols:
            self._conn.execute("ALTER TABLE memories ADD COLUMN last_accessed_at TEXT")

        # Backfill the full-text index for databases created before hybrid search
        # existed: if there are memories but the index holds no documents, rebuild
        # it from the content table. Cheap and idempotent for the sizes involved.
        # NOTE: count(*) on an external-content FTS5 table proxies to the content
        # table, so the true indexed-document count comes from the docsize shadow.
        mem_count = self._conn.execute("SELECT count(*) FROM memories").fetchone()[0]
        idx_count = self._conn.execute(
            "SELECT count(*) FROM fts_memories_docsize"
        ).fetchone()[0]
        if mem_count and not idx_count:
            self._conn.execute("INSERT INTO fts_memories(fts_memories) VALUES ('rebuild')")

    def _get_model(self) -> SentenceTransformer:
        if self._model is None:
            self._model = SentenceTransformer(_MODEL_NAME)
        return self._model

    def _encode(self, text: str) -> bytes:
        """Return a 384-dim normalized float32 embedding as raw bytes for sqlite_vec."""
        vec: np.ndarray = self._get_model().encode(
            text, normalize_embeddings=True, show_progress_bar=False
        )
        return vec.astype(np.float32).tobytes()

    # ------------------------------------------------------------------
    # Blacklist
    # ------------------------------------------------------------------

    def blacklist_terms(self) -> list[str]:
        """Return all blacklisted terms (lowercased by the NOCASE collation)."""
        with self._lock:
            return [
                r[0] for r in self._conn.execute("SELECT term FROM blacklist").fetchall()
            ]

    def match_blacklist(self, text: str) -> str | None:
        """Return the first blacklisted term found in *text*, else None."""
        lowered = text.lower()
        for term in self.blacklist_terms():
            if term.lower() in lowered:
                return term
        return None

    def add_blacklist_term(self, term: str) -> bool:
        """Add a forbidden term. Returns False if it already existed."""
        term = term.strip()
        if not term:
            return False
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO blacklist (term) VALUES (?)", (term,)
            )
            self._conn.commit()
        return cur.rowcount > 0

    def remove_blacklist_term(self, term: str) -> int:
        with self._lock:
            cur = self._conn.execute("DELETE FROM blacklist WHERE term = ?", (term,))
            self._conn.commit()
        return cur.rowcount

    # ------------------------------------------------------------------
    # Activity log
    # ------------------------------------------------------------------

    def log_activity(
        self, tool: str, project_tag: str, detail: str, result: str
    ) -> None:
        """Append an audit record. Detail is redacted if it hits the blacklist."""
        safe_detail = detail
        hit = self.match_blacklist(detail)
        if hit is not None:
            safe_detail = f"[redacted — matched blacklisted term '{hit}']"
        with self._lock:
            self._conn.execute(
                "INSERT INTO activity_log (tool, project_tag, detail, result) "
                "VALUES (?, ?, ?, ?)",
                (tool, project_tag, safe_detail[:2000], result),
            )
            self._conn.commit()

    # ------------------------------------------------------------------
    # Core memory API
    # ------------------------------------------------------------------

    def store(
        self,
        content: str,
        metadata: str = "",
        project_tag: str = "global",
    ) -> int:
        """Embed and persist *content*; return the new memory id.

        Raises BlacklistedContentError if the content matches a forbidden term.
        """
        hit = self.match_blacklist(content)
        if hit is not None:
            raise BlacklistedContentError(hit)

        embedding = self._encode(content)
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO memories (content, metadata, project_tag) VALUES (?, ?, ?)",
                (content, metadata, project_tag),
            )
            memory_id = cur.lastrowid
            self._conn.execute(
                "INSERT INTO vec_memories(rowid, embedding) VALUES (?, ?)",
                (memory_id, embedding),
            )
            self._conn.commit()
        return memory_id  # type: ignore[return-value]

    @staticmethod
    def _fts_query(text: str) -> str:
        """Turn free text into a safe FTS5 MATCH expression.

        Each word token is quoted and OR-joined so punctuation in the user's
        query can never be parsed as FTS5 operators. Returns "" when there is
        nothing to match on (caller then skips the keyword leg).
        """
        tokens = re.findall(r"\w+", text)
        return " OR ".join(f'"{t}"' for t in tokens)

    def search(
        self,
        query: str,
        project_tag: str = "global",
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        """Return the *limit* best memories for *query* within *project_tag*.

        Hybrid retrieval: candidates are gathered from both vector similarity
        (semantic) and FTS5/BM25 (exact keywords — file paths, identifiers,
        error codes), fused with Reciprocal Rank Fusion, then blended with the
        importance/decay score so that frequently recalled, recent facts outrank
        stale one-off matches (see _SEMANTIC_WEIGHT / _IMPORTANCE_WEIGHT).

        Recalled rows have their access_count incremented and last_accessed_at
        refreshed, which reinforces their decay score.
        """
        embedding = self._encode(query)
        pool = max(limit * 10, 50)
        fts_match = self._fts_query(query)

        with self._lock:
            # Vector leg: K-nearest neighbours by L2 distance, scoped to project.
            vec_ids = [
                r[0]
                for r in self._conn.execute(
                    """
                    SELECT m.id
                    FROM (
                        SELECT rowid, distance
                        FROM   vec_memories
                        WHERE  embedding MATCH ?
                        ORDER  BY distance
                        LIMIT  ?
                    ) v
                    JOIN memories m ON m.id = v.rowid
                    WHERE m.project_tag = ?
                    ORDER BY v.distance
                    """,
                    (embedding, pool, project_tag),
                ).fetchall()
            ]

            # Keyword leg: BM25 ranking (most negative = best), scoped to project.
            fts_ids: list[int] = []
            if fts_match:
                fts_ids = [
                    r[0]
                    for r in self._conn.execute(
                        """
                        SELECT m.id
                        FROM fts_memories f
                        JOIN memories m ON m.id = f.rowid
                        WHERE f.fts_memories MATCH ? AND m.project_tag = ?
                        ORDER BY bm25(f.fts_memories)
                        LIMIT ?
                        """,
                        (fts_match, project_tag, pool),
                    ).fetchall()
                ]

            # Reciprocal Rank Fusion of the two ranked id lists.
            rrf: dict[int, float] = {}
            for rank, mid in enumerate(vec_ids):
                rrf[mid] = rrf.get(mid, 0.0) + 1.0 / (_RRF_K + rank + 1)
            for rank, mid in enumerate(fts_ids):
                rrf[mid] = rrf.get(mid, 0.0) + 1.0 / (_RRF_K + rank + 1)

            if not rrf:
                return []

            # Hydrate the fused candidate set with full rows and a real L2
            # distance (sqlite-vec scalar, so even keyword-only hits get one).
            ids = list(rrf.keys())
            placeholders = ",".join("?" * len(ids))
            rows = self._conn.execute(
                f"""
                SELECT m.id, m.content, m.metadata, m.project_tag, m.created_at,
                       m.access_count, m.last_accessed_at,
                       vec_distance_L2(vm.embedding, ?) AS distance
                FROM memories m
                JOIN vec_memories vm ON vm.rowid = m.id
                WHERE m.id IN ({placeholders})
                """,
                (embedding, *ids),
            ).fetchall()

            max_rrf = max(rrf.values())
            candidates = [dict(r) for r in rows]
            for r in candidates:
                r["score"] = compute_decay_score(
                    r["created_at"], r["last_accessed_at"], r["access_count"]
                )
                # Fused relevance normalised to [0, 1] for a stable blend/display.
                r["relevance"] = rrf[r["id"]] / max_rrf
                r["rank"] = (
                    _SEMANTIC_WEIGHT * r["relevance"]
                    + _IMPORTANCE_WEIGHT * (r["score"] / 100.0)
                )
            candidates.sort(key=lambda r: r["rank"], reverse=True)
            results = candidates[:limit]

            if results:
                result_ids = [r["id"] for r in results]
                ph = ",".join("?" * len(result_ids))
                self._conn.execute(
                    f"UPDATE memories SET access_count = access_count + 1, "
                    f"last_accessed_at = datetime('now') WHERE id IN ({ph})",
                    result_ids,
                )
                self._conn.commit()
        return results

    def wipe_project(self, project_tag: str) -> int:
        """Delete all memories for *project_tag*; return the count removed."""
        with self._lock:
            ids = [
                r[0]
                for r in self._conn.execute(
                    "SELECT id FROM memories WHERE project_tag = ?", (project_tag,)
                ).fetchall()
            ]
            return self._delete_ids(ids)

    def wipe_all(self) -> int:
        """Nuke every memory and its vector; return the count removed."""
        with self._lock:
            ids = [
                r[0] for r in self._conn.execute("SELECT id FROM memories").fetchall()
            ]
            return self._delete_ids(ids)

    def _delete_ids(self, ids: list[int]) -> int:
        if not ids:
            return 0
        placeholders = ",".join("?" * len(ids))
        with self._lock:
            self._conn.execute(
                f"DELETE FROM vec_memories WHERE rowid IN ({placeholders})", ids
            )
            self._conn.execute(
                f"DELETE FROM memories WHERE id IN ({placeholders})", ids
            )
            self._conn.commit()
        return len(ids)

    def close(self) -> None:
        self._conn.close()
