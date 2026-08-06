# Changelog

All notable changes to this project are documented in this file.

## [0.2.1]

- `get_history_summary` now includes a bounded, deduplicated sample of page
  titles (`sample_titles`) for each domain in each hour bucket, giving textual
  context without exposing URLs. New `include_titles` (default `true`) and
  `max_titles_per_site` (default 3, capped at 10) parameters control this;
  titles are trimmed, empty titles skipped, and long titles truncated.
- URL redaction is unchanged: summaries still return normalized domains only.

## [0.2.0]

- Added a `get_history_summary` tool that returns an hour-by-hour, **domain-only**
  summary of a day's browsing. It reuses the same profile/date/timezone/snapshot
  and pagination logic as `get_history`, aggregates only `http`/`https` visits,
  and never returns full URLs, query strings or fragments.
- Added `normalize_web_domain()` to `edge.py`.

## [0.1.1]

- Fixed Windows timezone handling so history filtering and returned timestamps
  use the correct local timezone.
- Pinned `mcp[cli]` to `<2.0.0` because the server currently uses the MCP 1.x
  `FastMCP` API.

## [0.1.0]

- Initial release: stdio MCP server exposing Microsoft Edge browsing history
  with `list_profiles` and `get_history` tools.
