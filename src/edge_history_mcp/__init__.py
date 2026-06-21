"""Edge browsing history MCP server."""

from .edge import (
    EdgeHistoryError,
    HistoryEntry,
    HistoryPage,
    Profile,
    get_history,
    list_profiles,
)

__all__ = [
    "EdgeHistoryError",
    "HistoryEntry",
    "HistoryPage",
    "Profile",
    "get_history",
    "list_profiles",
]
