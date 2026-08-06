"""Stdio MCP server exposing Microsoft Edge browsing history.

Run with::

    uv run edge-history-mcp

Provides three tools:

* ``list_profiles`` -- list available Edge browsing profiles.
* ``get_history`` -- list per-visit history entries for a profile on a given day,
  with optional intra-day time window and pagination.
* ``get_history_summary`` -- aggregated, domain-only summary of a day's browsing,
  bucketed by local hour (no full URLs, query strings or fragments), with a
  bounded sample of page titles per domain.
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


@mcp.tool()
def get_history_summary(
    profile: str,
    date: str,
    start_time: str | None = None,
    end_time: str | None = None,
    group_by: str = "hour",
    limit: int = 10000,
    offset: int = 0,
    include_titles: bool = True,
    max_titles_per_site: int = 3,
) -> dict:
    """Summarize Edge browsing history for a profile on a day, by domain only.

    Prefer this tool over ``get_history`` for questions like "what did I browse
    today, hour by hour?": it returns far less data and never exposes full URLs,
    which can embed auth tokens, session ids or other secrets. It does include a
    small sample of page titles per domain for context. Only use ``get_history``
    when specific URLs are genuinely required.

    Only ``http``/``https`` visits are aggregated; ``file:``, ``edge:``,
    ``chrome:``, extension and other non-web URLs are skipped (and counted).

    Args:
        profile: Profile friendly name (from ``list_profiles``) or directory id.
        date: Day to summarize, formatted ``YYYY-MM-DD``. Day boundaries are
            interpreted in the local machine timezone.
        start_time: Optional lower bound within the day, ``HH:MM`` (24-hour,
            local time). Defaults to the start of the day (``00:00``).
        end_time: Optional upper bound within the day, ``HH:MM`` (exclusive,
            local time). Defaults to the end of the day. Must be later than
            ``start_time``.
        group_by: Bucket granularity. Currently only ``"hour"`` is supported.
        limit: Maximum number of underlying visit rows to aggregate per page
            (default 10000, capped at 50000). Non-positive values fall back to
            the default.
        offset: Number of visit rows to skip from the start of the window, for
            paging through large days (default 0).
        include_titles: Include a small sample of page titles per domain
            (default true). Set false to get domains and counts only.
        max_titles_per_site: Maximum sample titles per domain per bucket
            (default 3, capped at 10). Values <= 0 return no titles.

    Returns:
        A dict with:

        * ``profile``/``date``/``group_by``/``timezone``: the query context.
        * ``entries_considered``: visit rows examined in this page.
        * ``web_entries``: rows counted in the buckets.
        * ``non_web_entries_skipped``: rows skipped as non-web URLs.
        * ``buckets``: hour buckets ordered ascending, each with the local ISO
          ``hour``, a friendly ``label`` (e.g. ``8 AM``), ``total_web_visits``
          and ``sites`` (``domain`` + ``visits`` + ``sample_titles``, sorted by
          visits descending then domain ascending). Domains are normalized
          (``www.`` stripped); no full URLs, query strings or fragments are
          returned. ``sample_titles`` holds up to ``max_titles_per_site``
          deduplicated, truncated page titles in first-seen order.
        * ``offset``/``limit``/``has_more``/``next_offset``: paging metadata,
          with the same semantics as ``get_history``.
    """
    try:
        summary = edge.get_history_summary(
            profile,
            date,
            start_time,
            end_time,
            group_by,
            limit,
            offset,
            include_titles,
            max_titles_per_site,
        )
    except EdgeHistoryError as exc:
        raise ValueError(str(exc)) from exc
    return edge.summary_to_dict(summary)


def main() -> None:
    """Entry point: run the server over stdio."""
    mcp.run()


if __name__ == "__main__":
    main()
