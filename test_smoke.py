"""Smoke test for the local memory engine and MCP tool layer.

Run with:  uv run python test_smoke.py
Uses a throwaway temp database so it never touches real ~/.config memory.
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

from memory_engine import MemoryEngine


def test_engine() -> None:
    """Layer 1: exercise store / search / wipe directly."""
    print("\n=== Layer 1: MemoryEngine ===")
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "test.db"
        eng = MemoryEngine(db_path=db)

        ids = [
            eng.store("The auth service uses JWT tokens signed with RS256.", project_tag="api"),
            eng.store("We deploy to Fly.io every Friday afternoon.", project_tag="api"),
            eng.store("User prefers tabs over spaces and 100-char lines.", project_tag="prefs"),
        ]
        print(f"stored ids: {ids}")
        assert all(isinstance(i, int) for i in ids)

        # Semantic search: query about login should rank the JWT note first.
        hits = eng.search("how do users log in?", project_tag="api", limit=5)
        print(f"search 'how do users log in?' (api) -> {len(hits)} hits")
        for h in hits:
            print(f"   #{h['id']} dist={h['distance']:.3f}  {h['content'][:50]}")
        assert hits, "expected at least one hit"
        assert "JWT" in hits[0]["content"], "JWT note should rank first"

        # project_tag isolation: 'prefs' query must not return 'api' rows.
        pref_hits = eng.search("formatting style", project_tag="prefs", limit=5)
        assert all(h["project_tag"] == "prefs" for h in pref_hits)
        print(f"tag isolation OK: prefs query returned only prefs rows ({len(pref_hits)})")

        # Wipe.
        removed = eng.wipe_project("api")
        print(f"wiped 'api' -> {removed} removed")
        assert removed == 2
        assert eng.search("jwt", project_tag="api", limit=5) == []
        eng.close()
    print("Layer 1 PASSED")


async def test_mcp() -> None:
    """Layer 2: drive the real FastMCP tool layer via the in-memory client."""
    print("\n=== Layer 2: FastMCP tools ===")
    from fastmcp import Client

    # Import here so the engine's default DB isn't created until needed.
    import server

    async with Client(server.mcp) as client:
        tools = {t.name for t in await client.list_tools()}
        print(f"exposed tools: {sorted(tools)}")
        assert tools == {"store_memory", "search_memory", "wipe_project_memories"}

        tag = "__smoketest__"
        r = await client.call_tool(
            "store_memory",
            {"content": "Smoke test marker fact about pelican migration.", "project_tag": tag},
        )
        print("store_memory ->", r.data.splitlines()[0])

        r = await client.call_tool(
            "search_memory", {"query": "bird migration", "project_tag": tag}
        )
        assert "pelican" in r.data.lower()
        print("search_memory -> found the marker fact")

        r = await client.call_tool("wipe_project_memories", {"project_tag": tag})
        print("wipe ->", r.data)
    print("Layer 2 PASSED")


if __name__ == "__main__":
    test_engine()
    asyncio.run(test_mcp())
    print("\nALL TESTS PASSED")
