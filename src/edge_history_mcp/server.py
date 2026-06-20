"""Stdio MCP server exposing Microsoft Edge browsing history.

Run with::

    uv run edge-history-mcp

Provides two tools:

* ``list_profiles`` -- list available Edge browsing profiles.
* ``get_history`` -- list per-visit history entries for a profile on a given day.
"""

from __future__ import annotations

from mcp.server.fastmcp import FastMCP

from . import edge
from .edge import EdgeHistoryError

mcp = FastMCP("edge-history")


@mcp.tool()
def list_profiles() -> list[dict]:
    """List available Microsoft Edge browsing profiles.

    Returns one entry per profile with its friendly ``name``, on-disk
    ``directory`` id, and whether it is the default profile. Use the ``name``
    (or ``directory``) value as the ``profile`` argument to ``get_history``.
    """
    return [edge.profile_to_dict(p) for p in edge.list_profiles()]


@mcp.tool()
def get_history(profile: str, date: str, limit: int = 10000) -> list[dict]:
    """Get Edge browsing history for a profile on a specific day.

    Args:
        profile: Profile friendly name (from ``list_profiles``) or directory id.
        date: Day to fetch, formatted ``YYYY-MM-DD``. Day boundaries are
            interpreted in the local machine timezone.
        limit: Maximum number of entries to return (default 10000, capped at
            50000). Non-positive values fall back to the default.

    Returns:
        One entry per page visit, ordered by visit time ascending. Each entry
        includes the local ISO ``visit_time``, ``url``, ``title``,
        ``visit_count``, ``typed_count``, ``transition`` type, and the
        ``url_id``/``visit_id`` identifiers.
    """
    try:
        entries = edge.get_history(profile, date, limit)
    except EdgeHistoryError as exc:
        raise ValueError(str(exc)) from exc
    return [edge.entry_to_dict(e) for e in entries]


def main() -> None:
    """Entry point: run the server over stdio."""
    mcp.run()


if __name__ == "__main__":
    main()
