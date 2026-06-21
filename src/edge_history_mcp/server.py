"""Stdio MCP server exposing Microsoft Edge browsing history.

Run with::

    uv run edge-history-mcp

Provides two tools:

* ``list_profiles`` -- list available Edge browsing profiles.
* ``get_history`` -- list per-visit history entries for a profile on a given day,
  with optional intra-day time window and pagination.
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
def get_history(
    profile: str,
    date: str,
    start_time: str | None = None,
    end_time: str | None = None,
    limit: int = 10000,
    offset: int = 0,
) -> dict:
    """Get Edge browsing history for a profile on a specific day.

    A whole day can hold thousands of visits, so the result is paginated and the
    day can be narrowed to a time window.

    Args:
        profile: Profile friendly name (from ``list_profiles``) or directory id.
        date: Day to fetch, formatted ``YYYY-MM-DD``. Day boundaries are
            interpreted in the local machine timezone.
        start_time: Optional lower bound within the day, ``HH:MM`` (24-hour,
            local time). Defaults to the start of the day (``00:00``).
        end_time: Optional upper bound within the day, ``HH:MM`` (exclusive,
            local time). Defaults to the end of the day. Must be later than
            ``start_time``.
        limit: Maximum number of entries to return per page (default 10000,
            capped at 50000). Non-positive values fall back to the default.
        offset: Number of entries to skip from the start of the window, for
            paging through large results (default 0).

    Returns:
        A dict with:

        * ``entries``: list of page visits in the window, ordered by visit time
          ascending. Each entry has the local ISO ``visit_time``, ``url``,
          ``title``, ``visit_count``, ``typed_count``, ``transition`` type, and
          the ``url_id``/``visit_id`` identifiers.
        * ``offset``/``limit``: the paging window that was applied.
        * ``has_more``: whether more entries follow this page.
        * ``next_offset``: the ``offset`` to pass to fetch the next page, or
          ``null`` when ``has_more`` is false.
    """
    try:
        page = edge.get_history(profile, date, start_time, end_time, limit, offset)
    except EdgeHistoryError as exc:
        raise ValueError(str(exc)) from exc
    return edge.page_to_dict(page)


def main() -> None:
    """Entry point: run the server over stdio."""
    mcp.run()


if __name__ == "__main__":
    main()
