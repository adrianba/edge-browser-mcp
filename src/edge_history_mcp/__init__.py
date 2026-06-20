"""Edge browsing history MCP server."""

from .edge import (
    EdgeHistoryError,
    HistoryEntry,
    Profile,
    get_history,
    list_profiles,
)

__all__ = [
    "EdgeHistoryError",
    "HistoryEntry",
    "Profile",
    "get_history",
    "list_profiles",
]
