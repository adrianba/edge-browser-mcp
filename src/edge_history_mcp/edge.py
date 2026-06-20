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
from dataclasses import dataclass, asdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

# Microseconds between 1601-01-01 (Chromium epoch) and 1970-01-01 (Unix epoch).
_CHROME_EPOCH_OFFSET_US = 11_644_473_600 * 1_000_000

# Default and hard cap on the number of history entries returned per query.
DEFAULT_HISTORY_LIMIT = 10_000
MAX_HISTORY_LIMIT = 50_000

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


def user_data_dir() -> Path:
    """Return the Edge ``User Data`` directory, honoring an override env var."""
    override = os.environ.get("EDGE_USER_DATA_DIR")
    if override:
        return Path(override)
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        raise EdgeHistoryError("LOCALAPPDATA is not set; cannot locate Edge data.")
    return Path(local) / "Microsoft" / "Edge" / "User Data"


def chrome_time_to_datetime(chrome_us: int, tz: timezone | None = None) -> datetime:
    """Convert a Chromium microsecond timestamp to an aware ``datetime``.

    ``tz`` defaults to the local machine timezone.
    """
    unix_us = chrome_us - _CHROME_EPOCH_OFFSET_US
    dt_utc = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=unix_us)
    return dt_utc.astimezone(tz)


def datetime_to_chrome_time(dt: datetime) -> int:
    """Convert an aware ``datetime`` to a Chromium microsecond timestamp."""
    unix_us = int((dt - datetime(1970, 1, 1, tzinfo=timezone.utc)).total_seconds() * 1_000_000)
    return unix_us + _CHROME_EPOCH_OFFSET_US


def decode_transition(transition: int) -> str:
    """Decode the core page-transition type from a ``visits.transition`` value."""
    return _TRANSITION_CORE_TYPES.get(transition & _TRANSITION_CORE_MASK, "unknown")


def _local_day_bounds(day: date) -> tuple[datetime, datetime]:
    """Return DST-correct local [start, end) datetimes for ``day``.

    Building naive local datetimes and calling ``.astimezone()`` lets the OS
    apply the correct UTC offset for that specific date, rather than reusing a
    single cached offset that may be wrong across a DST boundary.
    """
    start = datetime(day.year, day.month, day.day).astimezone()
    end = (datetime(day.year, day.month, day.day) + timedelta(days=1)).astimezone()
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


def get_history(
    profile: str, date_str: str, limit: int = DEFAULT_HISTORY_LIMIT
) -> list[HistoryEntry]:
    """Return per-visit history entries for ``profile`` on the given day.

    The day's boundaries are computed in the local machine timezone (DST-aware).
    At most ``limit`` entries are returned (capped at ``MAX_HISTORY_LIMIT``).
    """
    resolved = _resolve_profile(profile)
    day = _parse_date(date_str)

    if not limit or limit <= 0:
        limit = DEFAULT_HISTORY_LIMIT
    limit = min(limit, MAX_HISTORY_LIMIT)

    start, end = _local_day_bounds(day)
    start_us = datetime_to_chrome_time(start)
    end_us = datetime_to_chrome_time(end)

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

    query = """
        SELECT v.id, v.visit_time, v.transition,
               u.id, u.url, u.title, u.visit_count, u.typed_count
        FROM visits v
        JOIN urls u ON v.url = u.id
        WHERE v.visit_time >= ? AND v.visit_time < ?
        ORDER BY v.visit_time ASC
        LIMIT ?
    """

    entries: list[HistoryEntry] = []
    with _open_history_snapshot(history_path) as conn:
        try:
            rows = conn.execute(query, (start_us, end_us, limit)).fetchall()
        except sqlite3.Error as exc:
            raise EdgeHistoryError(f"Failed to query Edge history: {exc}") from exc

        for row in rows:
            visit_id, visit_time, transition, url_id, url, title, visit_count, typed_count = row
            try:
                visit_iso = chrome_time_to_datetime(visit_time).isoformat()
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
    return entries


def profile_to_dict(profile: Profile) -> dict:
    return asdict(profile)


def entry_to_dict(entry: HistoryEntry) -> dict:
    return asdict(entry)
