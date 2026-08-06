"""Edge browsing history MCP server."""

from .edge import (
    EdgeHistoryError,
    HistoryEntry,
    HistoryPage,
    HistorySummary,
    Profile,
    SiteVisits,
    SummaryBucket,
    get_history,
    get_history_summary,
    list_profiles,
    local_timezone,
    normalize_web_domain,
)

__all__ = [
    "EdgeHistoryError",
    "HistoryEntry",
    "HistoryPage",
    "HistorySummary",
    "Profile",
    "SiteVisits",
    "SummaryBucket",
    "get_history",
    "get_history_summary",
    "list_profiles",
    "local_timezone",
    "normalize_web_domain",
]
