"""Unit tests for edge_history_mcp.edge.

These tests build a synthetic Edge-shaped SQLite database and ``Local State``
file in a temp directory, then exercise profile discovery and history queries
without touching the real Edge installation.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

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

    # Use a fixed timezone for reproducible tests regardless of host machine.
    tz = ZoneInfo("America/New_York")
    monkeypatch.setenv("EDGE_HISTORY_TIMEZONE", "America/New_York")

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
    page = edge.get_history("Personal", "2024-03-15")
    entries = page.entries
    assert len(entries) == 2
    assert page.has_more is False
    assert page.next_offset is None
    assert page.offset == 0
    urls = [e.url for e in entries]
    assert urls == ["https://example.com/a", "https://example.com/b"]
    first = entries[0]
    assert first.title == "A"
    assert first.transition == "typed"
    assert first.visit_count == 5
    # Ordered ascending by visit time.
    assert entries[0].visit_time < entries[1].visit_time


def test_get_history_accepts_directory_id(edge_env: Path) -> None:
    page = edge.get_history("Default", "2024-03-15")
    assert len(page.entries) == 2


def test_get_history_respects_limit(edge_env: Path) -> None:
    page = edge.get_history("Personal", "2024-03-15", limit=1)
    assert len(page.entries) == 1
    # Limit keeps the earliest visits (ascending order).
    assert page.entries[0].url == "https://example.com/a"
    assert page.has_more is True
    assert page.next_offset == 1


def test_get_history_limit_non_positive_uses_default(edge_env: Path) -> None:
    assert len(edge.get_history("Personal", "2024-03-15", limit=0).entries) == 2
    assert len(edge.get_history("Personal", "2024-03-15", limit=-5).entries) == 2


def test_get_history_start_time_window(edge_env: Path) -> None:
    # Excludes the 09:00 visit, keeps the 18:30 one.
    page = edge.get_history("Personal", "2024-03-15", start_time="12:00")
    assert [e.url for e in page.entries] == ["https://example.com/b"]


def test_get_history_end_time_window(edge_env: Path) -> None:
    # Keeps the 09:00 visit, excludes the 18:30 one (end is exclusive).
    page = edge.get_history("Personal", "2024-03-15", end_time="12:00")
    assert [e.url for e in page.entries] == ["https://example.com/a"]


def test_get_history_both_time_bounds(edge_env: Path) -> None:
    page = edge.get_history(
        "Personal", "2024-03-15", start_time="08:00", end_time="19:00"
    )
    assert len(page.entries) == 2


def test_get_history_invalid_time(edge_env: Path) -> None:
    with pytest.raises(edge.EdgeHistoryError):
        edge.get_history("Personal", "2024-03-15", start_time="9am")


def test_get_history_bad_time_range(edge_env: Path) -> None:
    with pytest.raises(edge.EdgeHistoryError):
        edge.get_history(
            "Personal", "2024-03-15", start_time="18:00", end_time="09:00"
        )


def test_get_history_pagination(edge_env: Path) -> None:
    page1 = edge.get_history("Personal", "2024-03-15", limit=1, offset=0)
    assert [e.url for e in page1.entries] == ["https://example.com/a"]
    assert page1.has_more is True
    assert page1.next_offset == 1

    page2 = edge.get_history("Personal", "2024-03-15", limit=1, offset=page1.next_offset)
    assert [e.url for e in page2.entries] == ["https://example.com/b"]
    assert page2.has_more is False
    assert page2.next_offset is None
    assert page2.offset == 1


def test_get_history_offset_past_end(edge_env: Path) -> None:
    page = edge.get_history("Personal", "2024-03-15", offset=99)
    assert page.entries == []
    assert page.has_more is False
    assert page.next_offset is None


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
    page = edge.get_history("Personal", "2024-03-14")
    assert page.entries == []
    assert page.has_more is False
    assert page.next_offset is None


# ---------------------------------------------------------------------------
# Timezone-specific tests: simulate Python process-local TZ being wrong
# ---------------------------------------------------------------------------


@pytest.fixture()
def pacific_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Simulate a Windows machine where OS TZ is Pacific but Python's process TZ is wrong.

    We set EDGE_HISTORY_TIMEZONE=America/Los_Angeles to emulate the OS reporting
    Pacific, regardless of what Python's process-local TZ thinks.
    We also set TZ=Europe/London to make the process-local TZ wrong (simulates
    the bug scenario where .astimezone() would use +01:00).
    """
    monkeypatch.setenv("TZ", "Europe/London")
    # Force libc to pick up TZ change (only affects non-Windows, but harmless).
    try:
        import time as _time
        _time.tzset()
    except AttributeError:
        pass

    monkeypatch.setenv("EDGE_HISTORY_TIMEZONE", "America/Los_Angeles")

    base = tmp_path / "User Data"
    (base / "Default").mkdir(parents=True)

    local_state = {
        "profile": {"info_cache": {"Default": {"name": "Personal"}}}
    }
    (base / "Local State").write_text(json.dumps(local_state), encoding="utf-8")

    # Create visits on Aug 5, 2026 PDT (UTC-7).
    # 2026-08-05 10:00 PDT = 2026-08-05 17:00 UTC
    # 2026-08-05 22:00 PDT = 2026-08-06 05:00 UTC  (would appear as Aug 6 if TZ is +01:00)
    pdt = ZoneInfo("America/Los_Angeles")
    t1 = edge.datetime_to_chrome_time(datetime(2026, 8, 5, 10, 0, tzinfo=pdt))
    t2 = edge.datetime_to_chrome_time(datetime(2026, 8, 5, 22, 0, tzinfo=pdt))

    _make_history_db(
        base / "Default" / "History",
        [
            (1, 10, t1, 1, "https://morning.example.com", "Morning", 1, 0),
            (2, 11, t2, 0, "https://evening.example.com", "Evening", 1, 0),
        ],
    )

    monkeypatch.setenv("EDGE_USER_DATA_DIR", str(base))
    return base


def test_timezone_override_aug5_includes_pdt_entries(pacific_env: Path) -> None:
    """Querying 2026-08-05 with Pacific TZ returns both PDT entries."""
    page = edge.get_history("Personal", "2026-08-05")
    urls = [e.url for e in page.entries]
    assert "https://morning.example.com" in urls
    assert "https://evening.example.com" in urls


def test_timezone_override_aug6_excludes_pdt_entries(pacific_env: Path) -> None:
    """Querying 2026-08-06 with Pacific TZ must NOT include Aug 5 PDT entries."""
    page = edge.get_history("Personal", "2026-08-06")
    assert page.entries == []


def test_timezone_override_visit_time_has_pdt_offset(pacific_env: Path) -> None:
    """Returned visit_time strings should use the PDT offset (-07:00) for Aug 5."""
    page = edge.get_history("Personal", "2026-08-05")
    for entry in page.entries:
        assert "-07:00" in entry.visit_time, (
            f"Expected PDT offset (-07:00) in visit_time, got: {entry.visit_time}"
        )


def test_local_timezone_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """EDGE_HISTORY_TIMEZONE env var should be respected."""
    monkeypatch.setenv("EDGE_HISTORY_TIMEZONE", "Asia/Tokyo")
    tz = edge.local_timezone()
    # Verify it produces the Tokyo offset for a known date.
    dt = datetime(2024, 6, 15, 12, 0, tzinfo=timezone.utc).astimezone(tz)
    assert dt.utcoffset() == timedelta(hours=9)


def test_local_timezone_invalid_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Invalid EDGE_HISTORY_TIMEZONE should raise EdgeHistoryError."""
    monkeypatch.setenv("EDGE_HISTORY_TIMEZONE", "Not/A/Timezone")
    with pytest.raises(edge.EdgeHistoryError):
        edge.local_timezone()


def test_dst_boundary_spring_forward(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that DST spring-forward (America/New_York 2024-03-10) is handled."""
    monkeypatch.setenv("EDGE_HISTORY_TIMEZONE", "America/New_York")
    tz = ZoneInfo("America/New_York")

    base = tmp_path / "User Data"
    (base / "Default").mkdir(parents=True)
    local_state = {"profile": {"info_cache": {"Default": {"name": "Personal"}}}}
    (base / "Local State").write_text(json.dumps(local_state), encoding="utf-8")

    # Visit at 2024-03-10 01:30 EST (before spring forward at 02:00)
    # and one at 2024-03-10 03:30 EDT (after spring forward).
    t1 = edge.datetime_to_chrome_time(datetime(2024, 3, 10, 1, 30, tzinfo=tz))
    t2 = edge.datetime_to_chrome_time(datetime(2024, 3, 10, 3, 30, tzinfo=tz))
    _make_history_db(
        base / "Default" / "History",
        [
            (1, 10, t1, 0, "https://before.example.com", "Before", 1, 0),
            (2, 11, t2, 0, "https://after.example.com", "After", 1, 0),
        ],
    )
    monkeypatch.setenv("EDGE_USER_DATA_DIR", str(base))

    page = edge.get_history("Personal", "2024-03-10")
    urls = [e.url for e in page.entries]
    assert "https://before.example.com" in urls
    assert "https://after.example.com" in urls
    # The two entries should have different UTC offsets.
    offsets = {e.visit_time[-6:] for e in page.entries}
    assert "-05:00" in offsets  # EST
    assert "-04:00" in offsets  # EDT


# ---------------------------------------------------------------------------
# get_history_summary: privacy-preserving, domain-only aggregation
# ---------------------------------------------------------------------------


def test_normalize_web_domain_strips_www_query_and_fragment() -> None:
    assert edge.normalize_web_domain("https://www.github.com/a?b=c#d") == "github.com"
    assert edge.normalize_web_domain("http://GitHub.COM/path") == "github.com"
    assert edge.normalize_web_domain("https://sub.example.com:8443/x") == "sub.example.com"
    # Credentials in the userinfo component are dropped along with the path.
    assert edge.normalize_web_domain("https://alice@example.com/x?t=1") == "example.com"
    assert edge.normalize_web_domain("https://example.com./") == "example.com"


def test_normalize_web_domain_rejects_non_web() -> None:
    assert edge.normalize_web_domain("") is None
    assert edge.normalize_web_domain("file:///C:/tmp/a.txt") is None
    assert edge.normalize_web_domain("edge://settings") is None
    assert edge.normalize_web_domain("chrome://newtab") is None
    assert edge.normalize_web_domain("extension://abcdef/page.html") is None
    assert edge.normalize_web_domain("about:blank") is None
    assert edge.normalize_web_domain("https://") is None
    assert edge.normalize_web_domain("https://[oops") is None


def test_hour_label() -> None:
    assert edge._hour_label(0) == "12 AM"
    assert edge._hour_label(8) == "8 AM"
    assert edge._hour_label(12) == "12 PM"
    assert edge._hour_label(23) == "11 PM"


@pytest.fixture()
def summary_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Fake Edge install with a mix of web and non-web visits across two hours."""
    monkeypatch.setenv("EDGE_HISTORY_TIMEZONE", "America/Los_Angeles")
    tz = ZoneInfo("America/Los_Angeles")

    base = tmp_path / "User Data"
    (base / "Default").mkdir(parents=True)
    local_state = {"profile": {"info_cache": {"Default": {"name": "Personal"}}}}
    (base / "Local State").write_text(json.dumps(local_state), encoding="utf-8")

    def ts(hour: int, minute: int) -> int:
        return edge.datetime_to_chrome_time(
            datetime(2026, 8, 5, hour, minute, tzinfo=tz)
        )

    _make_history_db(
        base / "Default" / "History",
        [
            (1, 10, ts(8, 0), 0, "https://www.github.com/a?token=secret#frag", "A", 1, 0),
            (2, 11, ts(8, 10), 0, "https://github.com/b", "B", 1, 0),
            (3, 12, ts(8, 20), 0, "https://map.pscleanair.org/", "Map", 1, 0),
            (4, 13, ts(8, 30), 0, "edge://settings", "Settings", 1, 0),
            (5, 14, ts(8, 40), 0, "file:///C:/tmp/notes.txt", "Notes", 1, 0),
            (6, 15, ts(9, 5), 0, "https://example.com/x", "X", 1, 0),
        ],
    )
    monkeypatch.setenv("EDGE_USER_DATA_DIR", str(base))
    return base


def test_summary_groups_by_hour_and_redacts_urls(summary_env: Path) -> None:
    summary = edge.get_history_summary("Personal", "2026-08-05")

    assert summary.profile == "Personal"
    assert summary.date == "2026-08-05"
    assert summary.group_by == "hour"
    assert summary.timezone == "America/Los_Angeles"
    assert summary.entries_considered == 6
    assert summary.web_entries == 4
    assert summary.non_web_entries_skipped == 2

    assert [b.label for b in summary.buckets] == ["8 AM", "9 AM"]
    assert [b.hour for b in summary.buckets] == [
        "2026-08-05T08:00:00-07:00",
        "2026-08-05T09:00:00-07:00",
    ]

    first = summary.buckets[0]
    assert first.total_web_visits == 3
    # Sorted by visits descending, then domain ascending; www. is normalized away.
    assert [(s.domain, s.visits) for s in first.sites] == [
        ("github.com", 2),
        ("map.pscleanair.org", 1),
    ]
    assert summary.buckets[1].total_web_visits == 1

    # No URL detail anywhere in the serialized output.
    serialized = json.dumps(edge.summary_to_dict(summary))
    assert "token=secret" not in serialized
    assert "https://" not in serialized
    assert "frag" not in serialized


def test_summary_time_window(summary_env: Path) -> None:
    summary = edge.get_history_summary(
        "Personal", "2026-08-05", start_time="09:00"
    )
    assert [b.label for b in summary.buckets] == ["9 AM"]
    assert summary.entries_considered == 1
    assert summary.web_entries == 1


def test_summary_pagination_metadata(summary_env: Path) -> None:
    page1 = edge.get_history_summary("Personal", "2026-08-05", limit=2)
    assert page1.limit == 2
    assert page1.offset == 0
    assert page1.has_more is True
    assert page1.next_offset == 2
    assert page1.entries_considered == 2
    assert [(s.domain, s.visits) for s in page1.buckets[0].sites] == [
        ("github.com", 2)
    ]

    page2 = edge.get_history_summary(
        "Personal", "2026-08-05", limit=2, offset=page1.next_offset
    )
    assert page2.offset == 2
    assert page2.has_more is True
    assert page2.next_offset == 4
    # Rows 3 and 4: one web (map) and one edge:// URL.
    assert page2.web_entries == 1
    assert page2.non_web_entries_skipped == 1

    page3 = edge.get_history_summary(
        "Personal", "2026-08-05", limit=2, offset=page2.next_offset
    )
    assert page3.has_more is False
    assert page3.next_offset is None


def test_summary_empty_day(summary_env: Path) -> None:
    summary = edge.get_history_summary("Personal", "2026-08-04")
    assert summary.buckets == []
    assert summary.entries_considered == 0
    assert summary.web_entries == 0
    assert summary.non_web_entries_skipped == 0
    assert summary.has_more is False
    assert summary.next_offset is None


def test_summary_invalid_group_by(summary_env: Path) -> None:
    with pytest.raises(edge.EdgeHistoryError):
        edge.get_history_summary("Personal", "2026-08-05", group_by="day")


def test_summary_unknown_profile(summary_env: Path) -> None:
    with pytest.raises(edge.EdgeHistoryError):
        edge.get_history_summary("Nonexistent", "2026-08-05")


def test_summary_invalid_date(summary_env: Path) -> None:
    with pytest.raises(edge.EdgeHistoryError):
        edge.get_history_summary("Personal", "05-08-2026")


def test_summary_dst_boundary_buckets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Hour buckets across a DST spring-forward keep the correct local offsets."""
    monkeypatch.setenv("EDGE_HISTORY_TIMEZONE", "America/New_York")
    tz = ZoneInfo("America/New_York")

    base = tmp_path / "User Data"
    (base / "Default").mkdir(parents=True)
    local_state = {"profile": {"info_cache": {"Default": {"name": "Personal"}}}}
    (base / "Local State").write_text(json.dumps(local_state), encoding="utf-8")

    t1 = edge.datetime_to_chrome_time(datetime(2024, 3, 10, 1, 30, tzinfo=tz))
    t2 = edge.datetime_to_chrome_time(datetime(2024, 3, 10, 3, 30, tzinfo=tz))
    _make_history_db(
        base / "Default" / "History",
        [
            (1, 10, t1, 0, "https://before.example.com/a", "Before", 1, 0),
            (2, 11, t2, 0, "https://after.example.com/b", "After", 1, 0),
        ],
    )
    monkeypatch.setenv("EDGE_USER_DATA_DIR", str(base))

    summary = edge.get_history_summary("Personal", "2024-03-10")
    assert [b.hour for b in summary.buckets] == [
        "2024-03-10T01:00:00-05:00",  # EST, before spring forward
        "2024-03-10T03:00:00-04:00",  # EDT, after spring forward
    ]
    assert [b.label for b in summary.buckets] == ["1 AM", "3 AM"]
    assert summary.web_entries == 2


def test_summary_shares_get_history_window(edge_env: Path) -> None:
    """The summary sees exactly the same visits get_history returns."""
    page = edge.get_history("Personal", "2024-03-15")
    summary = edge.get_history_summary("Personal", "2024-03-15")
    assert summary.entries_considered == len(page.entries)
    assert sum(b.total_web_visits for b in summary.buckets) == len(page.entries)
    assert [(s.domain, s.visits) for b in summary.buckets for s in b.sites] == [
        ("example.com", 1),
        ("example.com", 1),
    ]


# ---------------------------------------------------------------------------
# get_history_summary: bounded page-title samples
# ---------------------------------------------------------------------------


def test_clean_title_trims_skips_empty_and_truncates() -> None:
    assert edge._clean_title("  Pull requests  ") == "Pull requests"
    assert edge._clean_title(None) is None
    assert edge._clean_title("") is None
    assert edge._clean_title("   ") is None

    long_title = "x" * (edge.MAX_TITLE_LENGTH + 50)
    cleaned = edge._clean_title(long_title)
    assert cleaned is not None
    assert len(cleaned) == edge.MAX_TITLE_LENGTH
    assert cleaned.endswith("\u2026")


@pytest.fixture()
def titles_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Fake Edge install with repeated, empty and over-long page titles."""
    monkeypatch.setenv("EDGE_HISTORY_TIMEZONE", "America/Los_Angeles")
    tz = ZoneInfo("America/Los_Angeles")

    base = tmp_path / "User Data"
    (base / "Default").mkdir(parents=True)
    local_state = {"profile": {"info_cache": {"Default": {"name": "Personal"}}}}
    (base / "Local State").write_text(json.dumps(local_state), encoding="utf-8")

    def ts(hour: int, minute: int) -> int:
        return edge.datetime_to_chrome_time(
            datetime(2026, 8, 5, hour, minute, tzinfo=tz)
        )

    long_title = "L" * (edge.MAX_TITLE_LENGTH + 40)
    _make_history_db(
        base / "Default" / "History",
        [
            (1, 10, ts(8, 0), 0, "https://github.com/pulls", "Pull requests", 1, 0),
            # Same title again (different URL): must be deduplicated.
            (2, 11, ts(8, 5), 0, "https://www.github.com/other", "Pull requests", 1, 0),
            (3, 12, ts(8, 10), 0, "https://github.com/issues", "  Issues  ", 1, 0),
            (4, 13, ts(8, 15), 0, "https://github.com/actions", "Actions", 1, 0),
            (5, 14, ts(8, 20), 0, "https://github.com/wiki", "Wiki", 1, 0),
            # Empty and whitespace-only titles must be skipped.
            (6, 15, ts(8, 25), 0, "https://example.com/a", "", 1, 0),
            (7, 16, ts(8, 30), 0, "https://example.com/b", "   ", 1, 0),
            (8, 17, ts(9, 0), 0, "https://longtitle.example.com/x", long_title, 1, 0),
        ],
    )
    monkeypatch.setenv("EDGE_USER_DATA_DIR", str(base))
    return base


def test_summary_includes_sample_titles_by_default(titles_env: Path) -> None:
    summary = edge.get_history_summary("Personal", "2026-08-05")
    sites = {s.domain: s for s in summary.buckets[0].sites}

    github = sites["github.com"]
    assert github.visits == 5
    # Deduplicated, first-seen order, trimmed, capped at the default of 3.
    assert github.sample_titles == ["Pull requests", "Issues", "Actions"]

    # Empty/whitespace-only titles are skipped entirely.
    assert sites["example.com"].visits == 2
    assert sites["example.com"].sample_titles == []


def test_summary_titles_are_truncated(titles_env: Path) -> None:
    summary = edge.get_history_summary("Personal", "2026-08-05", start_time="09:00")
    site = summary.buckets[0].sites[0]
    assert site.domain == "longtitle.example.com"
    assert len(site.sample_titles) == 1
    assert len(site.sample_titles[0]) == edge.MAX_TITLE_LENGTH
    assert site.sample_titles[0].endswith("\u2026")


def test_summary_include_titles_false_omits_titles(titles_env: Path) -> None:
    summary = edge.get_history_summary(
        "Personal", "2026-08-05", include_titles=False
    )
    assert all(
        s.sample_titles == [] for b in summary.buckets for s in b.sites
    )
    # Counts are unaffected.
    sites = {s.domain: s.visits for s in summary.buckets[0].sites}
    assert sites["github.com"] == 5

    serialized = edge.summary_to_dict(summary)
    assert serialized["buckets"][0]["sites"][0]["sample_titles"] == []


def test_summary_max_titles_per_site_limits_and_clamps(titles_env: Path) -> None:
    summary = edge.get_history_summary(
        "Personal", "2026-08-05", max_titles_per_site=1
    )
    github = {s.domain: s for s in summary.buckets[0].sites}["github.com"]
    assert github.sample_titles == ["Pull requests"]

    # Non-positive values behave like include_titles=False.
    zero = edge.get_history_summary("Personal", "2026-08-05", max_titles_per_site=0)
    assert all(s.sample_titles == [] for b in zero.buckets for s in b.sites)

    # Values above the hard cap are clamped, not honored verbatim.
    many = edge.get_history_summary("Personal", "2026-08-05", max_titles_per_site=100)
    github_many = {s.domain: s for s in many.buckets[0].sites}["github.com"]
    assert len(github_many.sample_titles) <= edge.MAX_TITLES_PER_SITE
    assert github_many.sample_titles == ["Pull requests", "Issues", "Actions", "Wiki"]


def test_summary_titles_do_not_leak_urls(summary_env: Path) -> None:
    summary = edge.get_history_summary("Personal", "2026-08-05")
    serialized = json.dumps(edge.summary_to_dict(summary))
    assert "token=secret" not in serialized
    assert "https://" not in serialized
    assert "frag" not in serialized
    assert "/a" not in serialized
    # Titles are still present.
    assert "A" in [t for b in summary.buckets for s in b.sites for t in s.sample_titles]
