"""Unit tests for edge_history_mcp.edge.

These tests build a synthetic Edge-shaped SQLite database and ``Local State``
file in a temp directory, then exercise profile discovery and history queries
without touching the real Edge installation.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from edge_history_mcp import edge


def _make_history_db(path: Path, rows: list[tuple]) -> None:
    """Create a minimal Edge-shaped History DB.

    ``rows`` are tuples of (visit_id, url_id, visit_time_us, transition,
    url, title, visit_count, typed_count).
    """
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE urls (
            id INTEGER PRIMARY KEY, url LONGVARCHAR, title LONGVARCHAR,
            visit_count INTEGER, typed_count INTEGER, last_visit_time INTEGER,
            hidden INTEGER DEFAULT 0
        );
        CREATE TABLE visits (
            id INTEGER PRIMARY KEY, url INTEGER, visit_time INTEGER,
            from_visit INTEGER, transition INTEGER
        );
        """
    )
    seen_urls: dict[int, tuple] = {}
    for visit_id, url_id, visit_time, transition, url, title, vc, tc in rows:
        if url_id not in seen_urls:
            conn.execute(
                "INSERT INTO urls (id, url, title, visit_count, typed_count, last_visit_time)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (url_id, url, title, vc, tc, visit_time),
            )
            seen_urls[url_id] = (url, title)
        conn.execute(
            "INSERT INTO visits (id, url, visit_time, from_visit, transition)"
            " VALUES (?, ?, ?, 0, ?)",
            (visit_id, url_id, visit_time, transition),
        )
    conn.commit()
    conn.close()


@pytest.fixture()
def edge_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Set up a fake Edge User Data dir and point the module at it."""
    base = tmp_path / "User Data"
    (base / "Default").mkdir(parents=True)
    (base / "Profile 1").mkdir(parents=True)
    (base / "Guest Profile").mkdir(parents=True)

    local_state = {
        "profile": {
            "info_cache": {
                "Default": {"name": "Personal"},
                "Profile 1": {"name": "Work"},
                "Guest Profile": {"name": "Guest"},
                "../evil": {"name": "Evil"},
            }
        }
    }
    (base / "Local State").write_text(json.dumps(local_state), encoding="utf-8")

    tz = datetime.now().astimezone().tzinfo
    # Two visits on 2024-03-15 local, one just after midnight on 2024-03-16.
    t1 = edge.datetime_to_chrome_time(datetime(2024, 3, 15, 9, 0, tzinfo=tz))
    t2 = edge.datetime_to_chrome_time(datetime(2024, 3, 15, 18, 30, tzinfo=tz))
    t3 = edge.datetime_to_chrome_time(datetime(2024, 3, 16, 0, 5, tzinfo=tz))
    _make_history_db(
        base / "Default" / "History",
        [
            (1, 10, t1, 1, "https://example.com/a", "A", 5, 2),
            (2, 11, t2, 0, "https://example.com/b", "B", 1, 0),
            (3, 10, t3, 8, "https://example.com/a", "A", 5, 2),
        ],
    )
    # Profile 1 has an empty History DB.
    _make_history_db(base / "Profile 1" / "History", [])

    monkeypatch.setenv("EDGE_USER_DATA_DIR", str(base))
    return base


def test_chrome_time_roundtrip() -> None:
    dt = datetime(2024, 3, 15, 12, 0, 0, tzinfo=timezone.utc)
    us = edge.datetime_to_chrome_time(dt)
    assert edge.chrome_time_to_datetime(us, timezone.utc) == dt


def test_decode_transition() -> None:
    assert edge.decode_transition(0) == "link"
    assert edge.decode_transition(1) == "typed"
    # High bits (qualifiers) should be masked off.
    assert edge.decode_transition(0x08000008) == "reload"
    assert edge.decode_transition(805306368) == "link"
    assert edge.decode_transition(99) == "unknown"


def test_list_profiles_skips_guest_and_uses_friendly_names(edge_env: Path) -> None:
    profiles = edge.list_profiles()
    names = {p.name for p in profiles}
    assert names == {"Personal", "Work"}
    assert "Evil" not in names  # unsafe directory id is excluded
    default = next(p for p in profiles if p.directory == "Default")
    assert default.name == "Personal"
    assert default.is_default is True


def test_get_history_filters_to_day(edge_env: Path) -> None:
    entries = edge.get_history("Personal", "2024-03-15")
    assert len(entries) == 2
    urls = [e.url for e in entries]
    assert urls == ["https://example.com/a", "https://example.com/b"]
    first = entries[0]
    assert first.title == "A"
    assert first.transition == "typed"
    assert first.visit_count == 5
    # Ordered ascending by visit time.
    assert entries[0].visit_time < entries[1].visit_time


def test_get_history_accepts_directory_id(edge_env: Path) -> None:
    entries = edge.get_history("Default", "2024-03-15")
    assert len(entries) == 2


def test_get_history_respects_limit(edge_env: Path) -> None:
    entries = edge.get_history("Personal", "2024-03-15", limit=1)
    assert len(entries) == 1
    # Limit keeps the earliest visits (ascending order).
    assert entries[0].url == "https://example.com/a"


def test_get_history_limit_non_positive_uses_default(edge_env: Path) -> None:
    assert len(edge.get_history("Personal", "2024-03-15", limit=0)) == 2
    assert len(edge.get_history("Personal", "2024-03-15", limit=-5)) == 2


def test_is_safe_profile_dir() -> None:
    assert edge._is_safe_profile_dir("Default")
    assert edge._is_safe_profile_dir("Profile 3")
    assert not edge._is_safe_profile_dir("")
    assert not edge._is_safe_profile_dir("..")
    assert not edge._is_safe_profile_dir("../evil")
    assert not edge._is_safe_profile_dir("a/b")
    assert not edge._is_safe_profile_dir("a\\b")
    assert not edge._is_safe_profile_dir("C:\\Windows")


def test_get_history_unknown_profile(edge_env: Path) -> None:
    with pytest.raises(edge.EdgeHistoryError):
        edge.get_history("Nonexistent", "2024-03-15")


def test_get_history_invalid_date(edge_env: Path) -> None:
    with pytest.raises(edge.EdgeHistoryError):
        edge.get_history("Personal", "15-03-2024")


def test_get_history_empty_day(edge_env: Path) -> None:
    assert edge.get_history("Personal", "2024-03-14") == []
