# Changelog

All notable changes to this project are documented in this file.

## [0.1.1]

- Fixed Windows timezone handling so history filtering and returned timestamps
  use the correct local timezone.
- Pinned `mcp[cli]` to `<2.0.0` because the server currently uses the MCP 1.x
  `FastMCP` API.

## [0.1.0]

- Initial release: stdio MCP server exposing Microsoft Edge browsing history
  with `list_profiles` and `get_history` tools.
