"""Core logic for reading Microsoft Edge browsing history.

Edge stores per-profile data under ``%LOCALAPPDATA%\\Microsoft\\Edge\\User Data``.
Each profile directory contains a ``History`` SQLite database. Profile friendly
names are stored in the ``Local State`` JSON file (``profile.info_cache``).

Because Edge keeps the live ``History`` database locked while running, this
module copies the database (plus any rollback-journal/WAL sidecars) to a private
temporary directory and opens the copy, so it can read history even while Edge is
running. Edge's own data is never modified.

Chromium timestamps are stored as microseconds since 1601-01-01T00:00:00 UTC.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, asdict, field
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Iterator
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from tzlocal import get_localzone

# Microseconds between 1601-01-01 (Chromium epoch) and 1970-01-01 (Unix epoch).
_CHROME_EPOCH_OFFSET_US = 11_644_473_600 * 1_000_000

# Default and hard cap on the number of history entries returned per query.
DEFAULT_HISTORY_LIMIT = 10_000
MAX_HISTORY_LIMIT = 50_000

# Bounds on the page-title samples included in a summary. Titles are text only
# (never URLs), and are capped so summaries stay small and predictable.
DEFAULT_MAX_TITLES_PER_SITE = 3
MAX_TITLES_PER_SITE = 10
MAX_TITLE_LENGTH = 160

# Profile directories that are not real browsing profiles.
_NON_BROWSING_PROFILES = {"Guest Profile", "System Profile"}

# Core page-transition types: the low byte of ``visits.transition``.
# https://source.chromium.org/chromium/chromium/src/+/main:ui/base/page_transition_types.h
_TRANSITION_CORE_MASK = 0xFF
_TRANSITION_CORE_TYPES = {
    0: "link",
    1: "typed",
    2: "auto_bookmark",
    3: "auto_subframe",
    4: "manual_subframe",
    5: "generated",
    6: "auto_toplevel",
    7: "form_submit",
    8: "reload",
    9: "keyword",
    10: "keyword_generated",
}


class EdgeHistoryError(Exception):
    """Raised for expected, user-facing errors (e.g. unknown profile)."""


def local_timezone() -> tzinfo:
    """Resolve the local timezone explicitly, without relying on Python's process-local TZ.

    Resolution order:
    1. ``EDGE_HISTORY_TIMEZONE`` env var (IANA name, e.g. ``America/Los_Angeles``).
    2. OS-level timezone via ``tzlocal.get_localzone()`` (maps Windows timezone IDs
       to IANA on Windows; reads ``/etc/localtime`` or ``TZ`` on Linux/macOS).

    Raises :class:`EdgeHistoryError` if resolution fails.
    """
    override = os.environ.get("EDGE_HISTORY_TIMEZONE")
    if override:
        try:
            return ZoneInfo(override)
        except (KeyError, ValueError) as exc:
            raise EdgeHistoryError(
                f"Invalid EDGE_HISTORY_TIMEZONE={override!r}: {exc}"
            ) from exc

    try:
        # tzlocal>=5.0 on Python 3.9+ returns zoneinfo-compatible objects,
        # so datetime.combine(..., tzinfo=tz) works correctly (no pytz anti-pattern).
        return get_localzone()
    except Exception as exc:
        raise EdgeHistoryError(
            f"Unable to determine local timezone: {exc}. "
            "Set EDGE_HISTORY_TIMEZONE to an IANA timezone (e.g. America/Los_Angeles)."
        ) from exc


@dataclass(frozen=True)
class Profile:
    """An Edge browsing profile."""

    name: str
    directory: str
    is_default: bool


@dataclass(frozen=True)
class HistoryEntry:
    """A single page visit."""

    visit_time: str  # ISO-8601 local time
    url: str
    title: str
    visit_count: int
    typed_count: int
    transition: str
    url_id: int
    visit_id: int


@dataclass(frozen=True)
class HistoryPage:
    """A page of history entries plus pagination metadata."""

    entries: list[HistoryEntry]
    offset: int
    limit: int
    has_more: bool
    next_offset: int | None


@dataclass(frozen=True)
class SiteVisits:
    """Aggregated visit count for a single domain within a bucket."""

    domain: str
    visits: int
    sample_titles: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class SummaryBucket:
    """A time bucket of aggregated, domain-only browsing activity."""

    hour: str  # ISO-8601 local time of the start of the bucket
    label: str  # human-friendly hour label, e.g. "8 AM"
    total_web_visits: int
    sites: list[SiteVisits]


@dataclass(frozen=True)
class HistorySummary:
    """A privacy-preserving, domain-only summary of a page of history."""

    profile: str
    date: str
    group_by: str
    timezone: str
    entries_considered: int
    web_entries: int
    non_web_entries_skipped: int
    buckets: list[SummaryBucket]
    offset: int
    limit: int
    has_more: bool
    next_offset: int | None


def user_data_dir() -> Path:
    """Return the Edge ``User Data`` directory, honoring an override env var."""
    override = os.environ.get("EDGE_USER_DATA_DIR")
    if override:
        return Path(override)
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        raise EdgeHistoryError("LOCALAPPDATA is not set; cannot locate Edge data.")
    return Path(local) / "Microsoft" / "Edge" / "User Data"


def chrome_time_to_datetime(chrome_us: int, tz: tzinfo | None = None) -> datetime:
    """Convert a Chromium microsecond timestamp to an aware ``datetime``.

    ``tz`` defaults to the resolved local timezone (see :func:`local_timezone`).
    """
    unix_us = chrome_us - _CHROME_EPOCH_OFFSET_US
    dt_utc = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=unix_us)
    if tz is None:
        tz = local_timezone()
    return dt_utc.astimezone(tz)


def datetime_to_chrome_time(dt: datetime) -> int:
    """Convert an aware ``datetime`` to a Chromium microsecond timestamp."""
    unix_us = int((dt - datetime(1970, 1, 1, tzinfo=timezone.utc)).total_seconds() * 1_000_000)
    return unix_us + _CHROME_EPOCH_OFFSET_US


def decode_transition(transition: int) -> str:
    """Decode the core page-transition type from a ``visits.transition`` value."""
    return _TRANSITION_CORE_TYPES.get(transition & _TRANSITION_CORE_MASK, "unknown")


def normalize_web_domain(url: str) -> str | None:
    """Return the normalized domain of a web URL, or ``None`` if it is not one.

    Only ``http``/``https`` URLs are considered web URLs; ``file:``, ``edge:``,
    ``chrome:``, extension and other schemes yield ``None``. The host is
    lower-cased, stripped of any ``www.`` prefix, trailing dot, port and
    credentials. Query strings and fragments are discarded entirely, so no URL
    detail beyond the domain survives.
    """
    if not url:
        return None
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        # Malformed URL (e.g. invalid IPv6 literal): skip it explicitly.
        return None
    if parts.scheme.lower() not in {"http", "https"} or not host:
        return None
    host = host.strip().lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    return host or None


def _clean_title(title: str | None) -> str | None:
    """Normalize a page title for inclusion in a summary, or ``None`` to skip it.

    Surrounding whitespace is trimmed, empty/whitespace-only titles are skipped,
    and overly long titles are truncated to :data:`MAX_TITLE_LENGTH` characters
    with a trailing ellipsis so buckets stay compact.
    """
    if not title:
        return None
    cleaned = title.strip()
    if not cleaned:
        return None
    if len(cleaned) > MAX_TITLE_LENGTH:
        cleaned = cleaned[: MAX_TITLE_LENGTH - 1].rstrip() + "\u2026"
    return cleaned


def _hour_label(hour: int) -> str:
    """Format an hour-of-day (0-23) as a friendly 12-hour label, e.g. ``8 AM``."""
    suffix = "AM" if hour < 12 else "PM"
    display = hour % 12 or 12
    return f"{display} {suffix}"


def _parse_time(value: str) -> time:
    """Parse an ``HH:MM`` (or ``HH:MM:SS``) clock string into a ``time``."""
    for fmt in ("%H:%M", "%H:%M:%S"):
        try:
            return datetime.strptime(value, fmt).time()
        except ValueError:
            continue
    raise EdgeHistoryError(
        f"Invalid time {value!r}; expected format HH:MM (24-hour) or HH:MM:SS."
    )


def _local_window_bounds(
    day: date, start_time: str | None, end_time: str | None,
    tz: tzinfo | None = None,
) -> tuple[datetime, datetime]:
    """Return DST-correct local [start, end) datetimes for a sub-window of ``day``.

    ``start_time``/``end_time`` are optional ``HH:MM`` strings. Defaults span the
    whole day: start at ``00:00`` and end at the next day's ``00:00`` (exclusive).
    Aware datetimes are constructed directly with ``tz`` so that Python's
    process-local timezone is never consulted.
    """
    if tz is None:
        tz = local_timezone()

    if start_time is None:
        start = datetime.combine(day, time.min, tzinfo=tz)
    else:
        t = _parse_time(start_time)
        start = datetime.combine(day, t, tzinfo=tz)

    if end_time is None:
        next_day = day + timedelta(days=1)
        end = datetime.combine(next_day, time.min, tzinfo=tz)
    else:
        t = _parse_time(end_time)
        end = datetime.combine(day, t, tzinfo=tz)

    if start >= end:
        raise EdgeHistoryError(
            "Invalid time range: start_time must be earlier than end_time."
        )
    return start, end


def _is_safe_profile_dir(directory: str) -> bool:
    """Reject profile directory ids that could escape the User Data dir."""
    if not directory or directory in {".", ".."}:
        return False
    if "/" in directory or "\\" in directory:
        return False
    if os.path.isabs(directory):
        return False
    return True


def list_profiles() -> list[Profile]:
    """List Edge browsing profiles using friendly names from ``Local State``."""
    base = user_data_dir()
    local_state = base / "Local State"
    info_cache: dict[str, dict] = {}
    if local_state.is_file():
        try:
            data = json.loads(local_state.read_text(encoding="utf-8"))
            info_cache = data.get("profile", {}).get("info_cache", {}) or {}
        except (json.JSONDecodeError, OSError):
            info_cache = {}

    profiles: list[Profile] = []
    seen_names: dict[str, int] = {}

    for directory, info in sorted(info_cache.items()):
        if directory in _NON_BROWSING_PROFILES:
            continue
        if not _is_safe_profile_dir(directory):
            continue
        if not (base / directory / "History").is_file():
            continue
        name = (info.get("name") or directory).strip() or directory
        seen_names[name] = seen_names.get(name, 0) + 1
        profiles.append(
            Profile(name=name, directory=directory, is_default=(directory == "Default"))
        )

    # Disambiguate duplicate friendly names by appending the directory id.
    if any(count > 1 for count in seen_names.values()):
        profiles = [
            Profile(
                name=p.name if seen_names[p.name] == 1 else f"{p.name} ({p.directory})",
                directory=p.directory,
                is_default=p.is_default,
            )
            for p in profiles
        ]

    return profiles


def _resolve_profile(profile: str) -> Profile:
    """Resolve a friendly name or directory id to a :class:`Profile`."""
    profiles = list_profiles()
    for p in profiles:
        if p.name == profile or p.directory == profile:
            return p
    available = ", ".join(f"{p.name!r}" for p in profiles) or "(none found)"
    raise EdgeHistoryError(
        f"Unknown profile {profile!r}. Available profiles: {available}."
    )


@contextmanager
def _open_history_snapshot(history_path: Path) -> Iterator[sqlite3.Connection]:
    """Open a consistent, read-only snapshot of a History DB.

    Edge keeps the live database locked and may be mid-write, so we copy it to a
    private temporary directory and open the copy there. To stay consistent if
    the copy is taken mid-transaction, any rollback-journal/WAL sidecar files are
    copied alongside it, and the copy is opened read/write so SQLite can replay
    or roll back a hot journal before we read. We never write to Edge's own data.

    The previous ``immutable=1`` approach is intentionally avoided: it tells
    SQLite the file cannot change and suppresses journal recovery, which can
    surface a torn/partial image as valid data.
    """
    tmp_dir = tempfile.mkdtemp(prefix="edge_history_")
    tmp_path = Path(tmp_dir) / "History"
    try:
        try:
            shutil.copy2(history_path, tmp_path)
            # Copy any hot journal / WAL sidecars so recovery is possible.
            for suffix in ("-journal", "-wal", "-shm"):
                sidecar = history_path.with_name(history_path.name + suffix)
                if sidecar.is_file():
                    shutil.copy2(sidecar, tmp_path.with_name(tmp_path.name + suffix))
        except OSError as exc:
            raise EdgeHistoryError(
                f"Unable to copy Edge history database: {exc}"
            ) from exc

        try:
            conn = sqlite3.connect(str(tmp_path), timeout=5.0)
            conn.execute("PRAGMA busy_timeout = 5000")
        except sqlite3.Error as exc:
            raise EdgeHistoryError(
                f"Unable to read Edge history database: {exc}"
            ) from exc

        try:
            yield conn
        finally:
            conn.close()
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _parse_date(date_str: str) -> date:
    try:
        return datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError as exc:
        raise EdgeHistoryError(
            f"Invalid date {date_str!r}; expected format YYYY-MM-DD."
        ) from exc


@dataclass(frozen=True)
class _QueryPlan:
    """Resolved, validated inputs shared by the history query entry points."""

    profile: Profile
    tz: tzinfo
    start_us: int
    end_us: int
    history_path: Path
    limit: int
    offset: int


_VISITS_QUERY = """
    SELECT v.id, v.visit_time, v.transition,
           u.id, u.url, u.title, u.visit_count, u.typed_count
    FROM visits v
    JOIN urls u ON v.url = u.id
    WHERE v.visit_time >= ? AND v.visit_time < ?
    ORDER BY v.visit_time ASC
    LIMIT ? OFFSET ?
"""


def _plan_query(
    profile: str,
    date_str: str,
    start_time: str | None,
    end_time: str | None,
    limit: int,
    offset: int,
) -> _QueryPlan:
    """Resolve the profile, window bounds, paging and History path for a query."""
    resolved = _resolve_profile(profile)
    day = _parse_date(date_str)

    if not limit or limit <= 0:
        limit = DEFAULT_HISTORY_LIMIT
    limit = min(limit, MAX_HISTORY_LIMIT)

    if not offset or offset < 0:
        offset = 0

    tz = local_timezone()
    start, end = _local_window_bounds(day, start_time, end_time, tz=tz)

    base = user_data_dir()
    history_path = base / resolved.directory / "History"

    # Defense in depth: ensure the resolved path stays under the User Data dir.
    try:
        if not history_path.resolve().is_relative_to(base.resolve()):
            raise EdgeHistoryError("Resolved history path escapes the Edge data directory.")
    except OSError as exc:
        raise EdgeHistoryError(f"Unable to access history database: {exc}") from exc

    if not history_path.is_file():
        raise EdgeHistoryError(
            f"History database not found for profile {resolved.name!r}."
        )

    return _QueryPlan(
        profile=resolved,
        tz=tz,
        start_us=datetime_to_chrome_time(start),
        end_us=datetime_to_chrome_time(end),
        history_path=history_path,
        limit=limit,
        offset=offset,
    )


def _fetch_visit_rows(plan: _QueryPlan) -> tuple[list[tuple], bool]:
    """Fetch one page of visit rows, plus whether more rows follow.

    One extra row beyond ``plan.limit`` is fetched to detect ``has_more``
    cheaply; it is dropped from the returned rows.
    """
    with _open_history_snapshot(plan.history_path) as conn:
        try:
            rows = conn.execute(
                _VISITS_QUERY,
                (plan.start_us, plan.end_us, plan.limit + 1, plan.offset),
            ).fetchall()
        except sqlite3.Error as exc:
            raise EdgeHistoryError(f"Failed to query Edge history: {exc}") from exc

    has_more = len(rows) > plan.limit
    return rows[: plan.limit], has_more


def get_history(
    profile: str,
    date_str: str,
    start_time: str | None = None,
    end_time: str | None = None,
    limit: int = DEFAULT_HISTORY_LIMIT,
    offset: int = 0,
) -> HistoryPage:
    """Return a page of per-visit history entries for ``profile`` on a day.

    The day's boundaries are computed in the local timezone as resolved by
    :func:`local_timezone` (DST-aware). Override with the
    ``EDGE_HISTORY_TIMEZONE`` environment variable (IANA name).

    Optional ``start_time``/``end_time`` (``HH:MM``, local) narrow the query to a
    sub-window of the day; by default the whole day is used.

    Results are paginated: at most ``limit`` entries (capped at
    ``MAX_HISTORY_LIMIT``) starting at ``offset`` are returned, wrapped in a
    :class:`HistoryPage` carrying ``has_more`` and ``next_offset``.
    """
    plan = _plan_query(profile, date_str, start_time, end_time, limit, offset)
    rows, has_more = _fetch_visit_rows(plan)

    entries: list[HistoryEntry] = []
    for row in rows:
        visit_id, visit_time, transition, url_id, url, title, visit_count, typed_count = row
        try:
            visit_iso = chrome_time_to_datetime(visit_time, tz=plan.tz).isoformat()
        except (OverflowError, OSError, ValueError, TypeError):
            # Skip rows with a malformed/out-of-range timestamp.
            continue
        entries.append(
            HistoryEntry(
                visit_time=visit_iso,
                url=url or "",
                title=title or "",
                visit_count=visit_count,
                typed_count=typed_count,
                transition=decode_transition(transition),
                url_id=url_id,
                visit_id=visit_id,
            )
        )

    # Advance by the SQL window consumed (``limit``), not the post-filter entry
    # count, so a rare skipped malformed-timestamp row cannot desync paging.
    next_offset = plan.offset + plan.limit if has_more else None
    return HistoryPage(
        entries=entries,
        offset=plan.offset,
        limit=plan.limit,
        has_more=has_more,
        next_offset=next_offset,
    )


@dataclass
class _SiteAccumulator:
    """Mutable per-domain aggregation state used while building a summary."""

    visits: int = 0
    titles: list[str] = field(default_factory=list)

    def add_title(self, title: str | None, cap: int) -> None:
        """Record a cleaned title, deduplicated and capped, in first-seen order."""
        if title is None or len(self.titles) >= cap:
            return
        if title in self.titles:
            return
        self.titles.append(title)


def get_history_summary(
    profile: str,
    date_str: str,
    start_time: str | None = None,
    end_time: str | None = None,
    group_by: str = "hour",
    limit: int = DEFAULT_HISTORY_LIMIT,
    offset: int = 0,
    include_titles: bool = True,
    max_titles_per_site: int = DEFAULT_MAX_TITLES_PER_SITE,
) -> HistorySummary:
    """Return a privacy-preserving, domain-only summary of a page of history.

    Uses exactly the same profile resolution, date/time parsing, DST-aware local
    window bounds, database snapshot and pagination semantics as
    :func:`get_history`, but aggregates the visits instead of returning them:

    * Only ``http``/``https`` URLs are counted; other schemes (``file:``,
      ``edge:``, ``chrome:``, extensions, …) are skipped and merely counted.
    * Full URLs, query strings and fragments are never returned — only
      normalized domains (see :func:`normalize_web_domain`).

    ``group_by`` currently supports ``"hour"`` only: visits are bucketed by the
    local hour they occurred in, ordered ascending, and the domains inside each
    bucket are sorted by visit count descending then domain ascending.

    Each site entry also carries up to ``max_titles_per_site`` deduplicated page
    titles (``sample_titles``, in first-seen order) to give textual context
    without exposing URLs. Set ``include_titles=False`` (or a non-positive
    ``max_titles_per_site``) to get empty title lists; the per-site cap is
    clamped to :data:`MAX_TITLES_PER_SITE`.
    """
    group = (group_by or "hour").strip().lower()
    if group != "hour":
        raise EdgeHistoryError(
            f"Unsupported group_by {group_by!r}; supported values: 'hour'."
        )

    if not include_titles or max_titles_per_site <= 0:
        title_cap = 0
    else:
        title_cap = min(max_titles_per_site, MAX_TITLES_PER_SITE)

    plan = _plan_query(profile, date_str, start_time, end_time, limit, offset)
    rows, has_more = _fetch_visit_rows(plan)

    entries_considered = 0
    web_entries = 0
    non_web_entries_skipped = 0
    # hour start -> domain -> _SiteAccumulator
    buckets: dict[datetime, dict[str, _SiteAccumulator]] = {}

    for row in rows:
        visit_time, url, title = row[1], row[4], row[5]
        try:
            visited_at = chrome_time_to_datetime(visit_time, tz=plan.tz)
        except (OverflowError, OSError, ValueError, TypeError):
            # Skip rows with a malformed/out-of-range timestamp.
            continue
        entries_considered += 1

        domain = normalize_web_domain(url or "")
        if domain is None:
            non_web_entries_skipped += 1
            continue
        web_entries += 1

        hour_start = visited_at.replace(minute=0, second=0, microsecond=0)
        sites = buckets.setdefault(hour_start, {})
        site = sites.get(domain)
        if site is None:
            site = _SiteAccumulator()
            sites[domain] = site
        site.visits += 1
        if title_cap:
            site.add_title(_clean_title(title), title_cap)

    summary_buckets = [
        SummaryBucket(
            hour=hour_start.isoformat(),
            label=_hour_label(hour_start.hour),
            total_web_visits=sum(site.visits for site in sites.values()),
            sites=[
                SiteVisits(
                    domain=domain,
                    visits=site.visits,
                    sample_titles=list(site.titles),
                )
                for domain, site in sorted(
                    sites.items(), key=lambda item: (-item[1].visits, item[0])
                )
            ],
        )
        for hour_start, sites in sorted(buckets.items())
    ]

    next_offset = plan.offset + plan.limit if has_more else None
    return HistorySummary(
        profile=plan.profile.name,
        date=date_str,
        group_by=group,
        timezone=str(plan.tz),
        entries_considered=entries_considered,
        web_entries=web_entries,
        non_web_entries_skipped=non_web_entries_skipped,
        buckets=summary_buckets,
        offset=plan.offset,
        limit=plan.limit,
        has_more=has_more,
        next_offset=next_offset,
    )


def profile_to_dict(profile: Profile) -> dict:
    return asdict(profile)


def entry_to_dict(entry: HistoryEntry) -> dict:
    return asdict(entry)


def page_to_dict(page: HistoryPage) -> dict:
    return {
        "entries": [entry_to_dict(e) for e in page.entries],
        "offset": page.offset,
        "limit": page.limit,
        "has_more": page.has_more,
        "next_offset": page.next_offset,
    }


def summary_to_dict(summary: HistorySummary) -> dict:
    return {
        "profile": summary.profile,
        "date": summary.date,
        "group_by": summary.group_by,
        "timezone": summary.timezone,
        "entries_considered": summary.entries_considered,
        "web_entries": summary.web_entries,
        "non_web_entries_skipped": summary.non_web_entries_skipped,
        "buckets": [
            {
                "hour": b.hour,
                "label": b.label,
                "total_web_visits": b.total_web_visits,
                "sites": [
                    {
                        "domain": s.domain,
                        "visits": s.visits,
                        "sample_titles": list(s.sample_titles),
                    }
                    for s in b.sites
                ],
            }
            for b in summary.buckets
        ],
        "offset": summary.offset,
        "limit": summary.limit,
        "has_more": summary.has_more,
        "next_offset": summary.next_offset,
    }
