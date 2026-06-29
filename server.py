"""FastMCP server exposing local vector memory tools over MCP."""

from __future__ import annotations

import textwrap

from fastmcp import FastMCP

from memory_engine import BlacklistedContentError, MemoryEngine

# ---------------------------------------------------------------------------
# Single shared engine — created once at import time, reused by all tool calls
# ---------------------------------------------------------------------------

_engine = MemoryEngine()

mcp: FastMCP = FastMCP("Local-Memory-Engine")


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@mcp.tool()
def store_memory(
    content: str,
    metadata: str = "",
    project_tag: str = "global",
) -> str:
    """Store a piece of text as a semantic memory in the local vector database.

    Call this tool whenever the user explicitly asks you to remember something,
    or whenever you observe context that should survive the current session:
    - Architectural decisions or design rationale
    - User preferences and working-style notes
    - Frequently-referenced file paths or API endpoints
    - Summaries of long conversations or research findings

    One focused idea per memory retrieves better than a large wall of text.

    Args:
        content:     The raw text to remember.
        metadata:    Optional free-text or JSON annotation (source URL,
                     category, author).  Stored verbatim; not searched.
        project_tag: Logical namespace, e.g. "my-api", "dotfiles", "global".
                     Defaults to "global" for cross-project context.

    Returns:
        Markdown confirmation with the assigned memory ID and a content preview.
        If the content matches a blacklisted term (configured by the user in the
        desktop app), it is refused and nothing is stored.
    """
    try:
        memory_id = _engine.store(content, metadata, project_tag)
    except BlacklistedContentError as exc:
        _engine.log_activity("store_memory", project_tag, content, f"blocked: {exc.term}")
        return (
            f"Refused to store this memory: it matches the blacklisted term "
            f"`{exc.term}`. The user has forbidden memorizing content like this "
            f"(e.g. secrets, credentials). Nothing was saved."
        )

    preview = content[:140] + ("…" if len(content) > 140 else "")
    _engine.log_activity("store_memory", project_tag, content, f"stored #{memory_id}")
    return (
        f"Memory stored successfully.\n\n"
        f"- **ID**: {memory_id}\n"
        f"- **Project**: `{project_tag}`\n"
        f"- **Preview**: {preview}"
    )


@mcp.tool()
def search_memory(
    query: str,
    project_tag: str = "global",
    limit: int = 5,
) -> str:
    """Search local vector memory for context semantically similar to *query*.

    Call this at the **start of a task** to surface relevant context from past
    sessions before you begin reasoning or writing code.  The search is
    embedding-based (not keyword-based), so natural-language questions work
    better than exact terms.

    Example queries:
    - "how does authentication work in this project?"
    - "user's preferred code style and formatting rules"
    - "database schema decisions"

    Args:
        query:       A natural-language description of what you are looking for.
        project_tag: Restrict results to this namespace.  Must match the tag
                     used when storing.  Defaults to "global".
        limit:       Maximum results to return (1–20).  Defaults to 5.

    Returns:
        A markdown-formatted ranked list of matching memories with relevance
        scores, or a friendly message if nothing was found.
    """
    limit = max(1, min(limit, 20))
    results = _engine.search(query, project_tag, limit)
    _engine.log_activity("search_memory", project_tag, query, f"{len(results)} hits")

    if not results:
        return (
            f"No memories found in project `{project_tag}` for: *{query}*\n\n"
            "Suggestions: try a broader query, check the `project_tag`, or store "
            "relevant context first with `store_memory`."
        )

    lines: list[str] = [
        f"## Memory Search Results\n",
        f"**Query**: {query}  |  **Project**: `{project_tag}`  |  "
        f"**Hits**: {len(results)}\n",
        "---\n",
    ]
    for i, r in enumerate(results, start=1):
        # L2 distance on unit-norm vectors: similarity ≈ 1 − distance (heuristic)
        score = max(0.0, 1.0 - float(r["distance"]))
        meta_line = f"\n> *Metadata*: {r['metadata']}" if r["metadata"] else ""
        body = textwrap.indent(r["content"], "> ")
        lines.append(
            f"### {i}. Memory #{r['id']}  ·  relevance {score:.2f}\n"
            f"*Stored {r['created_at']}  ·  project `{r['project_tag']}`*"
            f"{meta_line}\n\n"
            f"{body}\n"
        )

    return "\n".join(lines)


@mcp.tool()
def wipe_project_memories(project_tag: str) -> str:
    """Permanently delete **all** memories stored under *project_tag*.

    This action is **irreversible** — vectors and metadata are removed from
    disk immediately.  Only call this when the user has explicitly asked to
    clear or reset memory for a project.  When in doubt, confirm with the
    user before calling.

    Args:
        project_tag: The namespace to wipe (e.g. "my-api").  Passing "global"
                     clears cross-project memories.

    Returns:
        Confirmation string with the number of memories permanently deleted.
    """
    count = _engine.wipe_project(project_tag)
    _engine.log_activity(
        "wipe_project_memories", project_tag, f"wipe project '{project_tag}'",
        f"{count} removed",
    )
    if count == 0:
        return f"No memories found for project `{project_tag}` — nothing deleted."
    noun = "memory" if count == 1 else "memories"
    return f"Permanently wiped **{count}** {noun} from project `{project_tag}`."


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    """Console-script entry point. Runs on stdio, as MCP clients expect."""
    mcp.run()


if __name__ == "__main__":
    main()
