---
name: samsung-health
description: Read one local Samsung Health sleep snapshot for an opted-in morning check. Use only when the effective health source is samsung_health.
---

# Samsung Health morning check

Resolve `[health].source` separately from `[data].source`. Apply this skill only when the effective
health source is `samsung_health`. Activity reads and workout routing follow `[data].source`.

- `off`: skip the morning check. Do not fetch any morning health data, report its status, or
  create or update the day's health file for it.
- `minimal`: report that Samsung Health readiness is unavailable in one line. Skip the sleep
  query, health file writes and health-derived training decisions.
- `full`: reuse a valid Samsung Health result for the requested wake date if one is already saved or
  returned by another agent in this run. Otherwise call
  `python3 scripts/arc_samsung_health.py health-day --date <D> --json` once. The helper is read-only.
  Use its observed duration and availability. A manual snapshot has unknown source freshness and
  completeness. HRV, resting heart rate, readiness and sleep score are unavailable. Skip Garmin
  and other provider health fetches, including weight, cycle and historical body battery backfill.
  Keep separately reported athlete information and use existing pain and training load safeguards.
  The snapshot alone does not establish recovery, sleep debt or readiness.

When `full` returns a non-null `arc`, persist that object as the Samsung Health measurement in
`medical/YYYY-MM-DD_health.md`, copy `unavailable` to `missing_reason`, preserve athlete-entered
fields and validate the file with `python3 scripts/arc_index.py --validate <file>`. If the existing
file already contains another provider's measurements, including legacy measurements without
`health_source`, leave it intact and report the conflict locally. A file holding only athlete
declarations has no measurement source to replace. Leave the file intact when the result is missing,
ambiguous or unavailable so a later check can retry. These cases never create a verdict-only
file or update a previous verdict. A successful new measurement may accompany a separate training
decision based on the athlete's reported condition, pain and training load. Preserve existing
restrictions. Use the standard `day-advice` workflow only for a verdict that can be written.

An interactive morning check can state the observed duration without quoting source IDs, original
timestamps or the raw payload. Headless summaries use availability and a brief snapshot caveat only.
Keep source IDs, sleep measurements, provenance and health-derived details out of remote summaries.
The runner sends a generic notification for Samsung Health daily sync runs.

## Set up the local source

Build the connector with the read-only `get_sleep` tool and import a batch into its local database.
The connector's synthetic sleep batch can be imported without a phone. Add
`source = "samsung_health"` to the existing `[health]` section of the ignored
`config/workspace.user.toml`. Use `morning_check = "full"` to enable sleep reads.

Set `ARC_SAMSUNG_HEALTH_MCP_BIN` to the absolute path of your trusted connector executable and
`ARC_SAMSUNG_HEALTH_WORKSPACE` to this workspace's absolute path in the environment that starts
the coach. For a database imported with `--data-dir`, also set `ARC_SAMSUNG_HEALTH_DATA_DIR` to the
same absolute directory. The helper checks the workspace binding before launching the connector.
Only the local operator configures these launch variables.

Shell exports apply to sessions launched from that shell. For scheduled sync, add the same
variables to the cron job's command environment or to the macOS LaunchAgent's
`EnvironmentVariables` dictionary and reload the agent. Reapply job environment entries after
the installer regenerates the schedule. The activity watcher does not poll Samsung Health.
Use a scheduled sync or initiate the morning check after importing a snapshot.

An installer rerun refreshes the workspace skill catalog. Existing Gemini command files are
preserved. If already installed, refresh or merge `coach.toml`, `medical.toml` and `today.toml`
from the updated engine's `config/gemini/commands/` into the workspace's `.gemini/commands/`,
keeping any local customizations.

The connector reads locally. The configured coach runner can receive the helper's results,
including the measurement and provenance. The existing `[sync].git_autocommit` opt-in may commit
and push health notes when a Git remote is present. For local-only storage, keep
`[sync].git_autocommit = false` and use a coach runner that keeps sensitive tool results local.
Push and Telegram summaries contain only a generic sync notice for this source.
Set `[health].source = "primary"` to restore the primary provider's morning check.
