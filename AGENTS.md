# AGENTS.md

Guidance for AI agents and human contributors working on **edge-history-mcp**.
Read this before making changes; it captures the architecture, conventions,
design decisions, and the build/test workflow.

## What this project is

A **stdio Model Context Protocol (MCP) server**, written in Python, that exposes
**Microsoft Edge browsing history** to MCP clients. It provides three tools:

- `list_profiles()` — list Edge browsing profiles (friendly names).
- `get_history(profile, date, start_time=None, end_time=None, limit=10000, offset=0)`
  — a paginated page of per-visit history entries for one profile on one day, with
  an optional intra-day time window.
- `get_history_summary(profile, date, start_time=None, end_time=None, group_by="hour", limit=10000, offset=0)`
  — a privacy-preserving, domain-only aggregation of the same window, bucketed by
  local hour (no full URLs, query strings or fragments; `http`/`https` only).

It is read-only with respect to Edge's data and targets **Windows + Edge**.

## Tech stack & conventions

- **Language:** Python, `requires-python = ">=3.12"`. Uses modern typing
  (`X | None`, `list[...]`) and `from __future__ import annotations`.
- **Package/run tool:** **uv** (Astral). Always use `uv` — `uv run`, `uv sync`,
  `uv add`. Do **not** call `pip`/`python` directly or hand-manage a venv.
- **MCP framework:** official MCP Python SDK, **FastMCP** (`mcp[cli]`). Tools are
  plain functions decorated with `@mcp.tool()`; FastMCP derives the JSON schema
  from type hints and the docstring (Args section matters — it surfaces to
  clients).
- **Build backend:** `uv_build`. Console script entry point
  `edge-history-mcp = "edge_history_mcp.server:main"`.
- **Style:** Comment only where clarification helps; rely on docstrings for the
  public API. Module-level docstrings explain the "why". Keep functions small and
  pure where possible (conversions are pure and unit-tested directly).
- **Errors:** Raise `EdgeHistoryError` for all expected, user-facing failures
  (unknown profile, bad date, unreadable DB). The server layer converts
  `EdgeHistoryError` to `ValueError` so FastMCP returns a clean tool error
  instead of leaking internals/tracebacks. Never let raw `sqlite3`/`OSError`
  escape `edge.py`.

## Project layout

```
edge-browser-mcp/
  .mcp.json                       # Copilot CLI workspace MCP definition (LOCAL DEV ONLY; runs from source)
  .github/workflows/ci.yml        # GitHub Actions: uv sync + uv run pytest
  LICENSE                         # MIT
  pyproject.toml                  # uv project; deps: mcp[cli]; dev: pytest; metadata + urls + classifiers
  uv.lock
  README.md                       # user-facing docs
  AGENTS.md                       # this file
  src/edge_history_mcp/
    __init__.py                   # re-exports public API
    edge.py                       # all core logic (discovery, DB access, conversions, query)
    server.py                     # FastMCP app + tool wrappers + main()
    py.typed                      # PEP 561 marker
  tests/
    __init__.py
    test_edge.py                  # unit tests using a synthetic SQLite fixture
```

`edge.py` holds the logic and is independently testable; `server.py` is a thin
MCP adapter. Keep that separation — put new behavior in `edge.py` with unit
tests, and only wire it through `server.py`.

## How Edge stores data (domain knowledge)

- Root: `%LOCALAPPDATA%\Microsoft\Edge\User Data` (override with
  `EDGE_USER_DATA_DIR`, used by tests).
- Profile friendly names live in `User Data\Local State` (JSON) under
  `profile.info_cache` — a map of **directory id → info** (e.g. `"Default"`,
  `"Profile 3"`), where `info.name` is the friendly name (`"Personal"`, etc.).
  Note: directory `"Default"` typically has friendly name like `"Profile 1"`.
- Each profile directory has a `History` **SQLite** database. Relevant schema:
  - `urls(id, url, title, visit_count, typed_count, last_visit_time, hidden)`
  - `visits(id, url, visit_time, from_visit, transition, …)` —
    `visits.url` is a FK to `urls.id`. History = `visits JOIN urls`.
- **Journal mode is `delete`** (rollback journal), **not WAL** (verified on a
  real install). Committed data lives in `History`; a hot `History-journal` only
  exists mid-transaction.
- **Timestamps** are microseconds since **1601-01-01T00:00:00 UTC** (Chromium
  epoch). Convert via `chrome_us / 1e6 - 11_644_473_600` seconds.
- **`transition`**: the low byte (`& 0xFF`) is the core page-transition type
  (link/typed/reload/…); higher bits are qualifiers and are masked off.
- Non-browsing profile dirs `Guest Profile` and `System Profile` are excluded.

## Key design decisions (and why)

1. **stdio transport + FastMCP.** Simplest, most widely supported MCP setup;
   launched as a subprocess by clients. (`server.py:main` → `mcp.run()`.)

2. **uv for everything.** User preference and project standard; reproducible via
   `uv.lock`. The script entry point lets clients run `uv run edge-history-mcp`.

3. **Read a copy, never the live DB directly.** Edge locks `History`. The server
   copies `History` **plus any `-journal`/`-wal`/`-shm` sidecars** into a private
   `tempfile.mkdtemp` dir and opens the copy **read/write** (on the copy only) so
   SQLite can replay/roll back a hot journal and yield a consistent snapshot.
   - We deliberately **do not** use `immutable=1` — it suppresses journal
     recovery and can surface a torn/partial image as valid data.
   - We deliberately **do not** use the SQLite **online backup API**: it
     **livelocked** against Edge's actively-written live DB (the backup restarts
     on every source write). This was tried and reverted — do not reintroduce it
     without handling that.

4. **Friendly profile names as the primary identifier**, with directory id
   accepted as a fallback. `get_history` resolves either. Duplicate friendly
   names are disambiguated by appending the directory id.

5. **Local-timezone, DST-aware day boundaries.** A requested `date` (plus optional
   `start_time`/`end_time`) is turned into `[start, end)` by building **naive
   local** datetimes and calling `.astimezone()`, which applies the correct offset
   **for that date** (handles DST). Do **not** cache a single `now()` offset and
   reuse it — that was a bug (`_local_window_bounds`). Visit times are rendered with
   `.astimezone()` per-instant for the same reason.

6. **Per-visit granularity.** One row per `visits` row (not deduplicated by URL),
   including `transition`, so callers see the actual browsing sequence.

7. **Intra-day time window + pagination.** A whole day can be thousands of rows, so
   `get_history` accepts an optional `HH:MM` `start_time`/`end_time` window (end is
   **exclusive**; `start >= end` is an error) and pages via `limit`/`offset`. It
   returns a `HistoryPage(entries, offset, limit, has_more, next_offset)`. `has_more`
   is computed cheaply by fetching **`limit + 1`** rows (SQL `LIMIT ?+1 OFFSET ?`)
   and checking whether the extra row came back; `next_offset` advances by `limit`
   (the SQL window consumed), **not** the post-filter entry count, so a skipped
   malformed-timestamp row can't desync paging.

8. **Defensive limits and validation.**
   - `limit` defaults to `DEFAULT_HISTORY_LIMIT` (10k), capped at
     `MAX_HISTORY_LIMIT` (50k); non-positive → default. `offset` clamps to `>= 0`.
   - `date` must be `YYYY-MM-DD` (`_parse_date`); times must be `HH:MM`/`HH:MM:SS`
     (`_parse_time`).
   - Profile directory ids are validated by `_is_safe_profile_dir` (reject empty,
     `.`/`..`, path separators, absolute paths) and `get_history` asserts the
     resolved `History` path stays under the User Data dir (path-traversal
     defense for a tampered `Local State`).
   - Malformed per-row timestamps are caught and the row skipped, so one bad
     value can't fail the whole query.

## Public API surface (`edge.py`)

- `list_profiles() -> list[Profile]`
- `get_history(profile, date_str, start_time=None, end_time=None, limit=DEFAULT_HISTORY_LIMIT, offset=0) -> HistoryPage`
- `get_history_summary(profile, date_str, start_time=None, end_time=None, group_by="hour", limit=DEFAULT_HISTORY_LIMIT, offset=0) -> HistorySummary`
- Dataclasses `Profile(name, directory, is_default)`,
  `HistoryEntry(visit_time, url, title, visit_count, typed_count, transition, url_id, visit_id)`,
  `HistoryPage(entries, offset, limit, has_more, next_offset)`,
  `SiteVisits(domain, visits)`, `SummaryBucket(hour, label, total_web_visits, sites)`,
  and `HistorySummary(profile, date, group_by, timezone, entries_considered,
  web_entries, non_web_entries_skipped, buckets, offset, limit, has_more, next_offset)`
- `get_history`/`get_history_summary` share `_plan_query` (profile/date/window/paging
  resolution + path safety) and `_fetch_visit_rows` (snapshot + `LIMIT limit+1` page);
  put new query behavior there rather than duplicating it.
- Helpers (pure, unit-tested): `chrome_time_to_datetime`, `datetime_to_chrome_time`,
  `decode_transition`, `normalize_web_domain`, `_hour_label`, `_parse_time`,
  `_local_window_bounds`, `_is_safe_profile_dir`.
- `EdgeHistoryError` — the only exception type that should reach `server.py`.

`server.py` exposes `list_profiles`, `get_history`, and `get_history_summary` as
`@mcp.tool()` wrappers returning plain dicts (via `profile_to_dict` /
`page_to_dict` / `summary_to_dict`). `get_history` returns the `HistoryPage`
shape as a dict (`entries` + paging metadata); `get_history_summary` returns the
`HistorySummary` shape (metadata + `buckets` + paging metadata).

## Build, run, and test

```sh
# Install/refresh dependencies (creates .venv, respects uv.lock)
uv sync

# Run the server on stdio (normally launched by an MCP client)
uv run edge-history-mcp

# Run the test suite
uv run pytest -q

# Build distribution artifacts (sdist + wheel into dist/)
uv build

# Add a dependency / dev dependency
uv add <pkg>
uv add --dev <pkg>
```

There is currently **no linter or type-checker configured**; do not add one
unless asked. If you add tooling, run it via `uv run`.

**CI:** `.github/workflows/ci.yml` runs `uv sync` + `uv run pytest` on push/PR
(ubuntu-latest; the suite is OS-agnostic even though the server targets Windows).

**Releasing:** bump `version` in `pyproject.toml`, commit, and tag `vX.Y.Z` so
users can pin `uvx --from git+<url>@vX.Y.Z`. Not published to PyPI yet, but the
`pyproject.toml` metadata (license, urls, classifiers) is publish-ready.

### Testing approach

- Tests live in `tests/test_edge.py` and **never touch the real Edge install**.
  They build a synthetic Edge-shaped SQLite DB and a fake `Local State` in a
  `tmp_path`, then set `EDGE_USER_DATA_DIR` via `monkeypatch` (see the `edge_env`
  fixture). Reuse/extend this fixture for new behavior.
- Cover both the pure helpers (timestamp round-trip, transition decode,
  `_is_safe_profile_dir`) and end-to-end `get_history`/`list_profiles` paths
  (day filtering, time window, limit, pagination, unknown profile, invalid date,
  invalid time, empty day, unsafe dir).
- Manual smoke test against real data (Windows + Edge): call
  `edge.get_history("Profile 1", "<today>").entries`, or drive the stdio server
  with an MCP `ClientSession` (`mcp.client.stdio.stdio_client`) and call the tools.

## MCP client / Copilot CLI integration

- **Primary (end users): no-clone `uvx`-from-git.** Register in the user config:
  `copilot mcp add edge-history -- uvx --from git+https://github.com/adrianba/edge-browser-mcp edge-history-mcp`.
  `uvx --from <source> <command>` builds/installs on demand; the trailing
  `edge-history-mcp` is the console-script command (dist name), while
  `…edge-browser-mcp` is the git **source** (repo name). Pin with `@v<tag>`.
- Generic JSON clients: `mcpServers` entry with `command: "uvx"`,
  `args: ["--from", "git+https://github.com/adrianba/edge-browser-mcp", "edge-history-mcp"]`.
  A from-source variant uses `command: uv`, `args: ["run", "edge-history-mcp"]`,
  `cwd` = repo.
- **Workspace `.mcp.json` is LOCAL DEV ONLY.** Copilot CLI auto-loads it when run
  from the repo dir; it runs the server from source (`uv run edge-history-mcp`).
  Do not present it as the install path for end users.
- Config sources (precedence as reported): Workspace (`.mcp.json` /
  `.github/mcp.json`), User (`~/.copilot/mcp-config.json`), Plugin. A stdio entry
  uses `"type": "local"` with `command`/`args`/`tools`.
- Useful CLI commands: `copilot mcp list`, `copilot mcp get <name>`,
  `copilot mcp add <name> -- <command> [args...]`. See README for the full
  testing walkthrough.

## Privacy & security (do not regress)

- Browsing history is sensitive PII; the server surfaces **all profiles** to the
  client with no access control. Don't broaden exposure without explicit intent.
- URLs are returned **verbatim** and may contain secrets. If asked to harden,
  add opt-in redaction rather than changing defaults silently.
- A plaintext copy of `History` is written to temp during a query and removed
  after. Keep that lifetime minimal and don't leave copies around.
- Keep all DB access read-only with respect to Edge's own files.

## Gotchas / lessons learned

- **SQLite backup API livelocks** against the live Edge DB — see decision #3.
- **`immutable=1` hides corruption/torn reads** — avoid it.
- **Fixed-offset timezones break across DST** — always derive the offset from the
  specific date (decision #5).
- On Windows, use backslash paths; `uv` must be on `PATH`.
- FastMCP logs informational lines to **stderr** (e.g. "Processing request…");
  this is normal and must not be written to **stdout**, which carries the MCP
  protocol.
- The repo is a git repository but commits have not been made by the agent unless
  explicitly requested.
