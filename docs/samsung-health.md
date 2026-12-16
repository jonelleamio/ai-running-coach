# Samsung Health sleep for the morning check

Samsung Health can supply sleep already imported into a local Samsung Health MCP database.
Activity imports, calendars and workout pushes continue to use `[data].source`.

The connector is now developed as [OpenHealth](https://github.com/jonelleamio/OpenHealth)
(formerly Samsung Health MCP), released as v1.0.0. Only the project and repository names changed.
Its executables (`samsung-health-mcp-*`), default data directory, Android application and the
`ARC_SAMSUNG_HEALTH_*` settings below keep their v1 names, so existing installs need no change.
If you move or rename your local connector checkout, update only the path prefix in
`ARC_SAMSUNG_HEALTH_MCP_BIN` and in your MCP client command.

## Enable the local source

Build the Samsung Health MCP connector with the read-only `get_sleep` tool and import a batch
into its local database. The connector's import guide uses a synthetic fixture that works without
a phone. The coach does not connect to Samsung Health or transfer records from a phone.

Add the following setting to the existing `[health]` section of the ignored
`config/workspace.user.toml` in your coach workspace:

```toml
[health]
source = "samsung_health"
morning_check = "full"
```

Set `ARC_SAMSUNG_HEALTH_MCP_BIN` to the absolute path of your trusted connector executable and
`ARC_SAMSUNG_HEALTH_WORKSPACE` to the absolute path of this workspace in the environment that
starts your coach or daily sync service. Configure the local database in the connector's launch
environment. For a separate synthetic database, set `ARC_SAMSUNG_HEALTH_DATA_DIR` to the same
absolute directory you passed to the importer with `--data-dir`. The workspace binding makes the
helper unavailable in other household workspaces.
You can return to the usual health source by setting `source = "primary"`.

From the coach workspace, query a local wake date:

```sh
python3 scripts/arc_samsung_health.py health-day --date 2000-01-01 --json
```

The result distinguishes an unavailable connector, no successful import, an empty date, ambiguous
records and missing observed duration. The helper reads via local MCP stdio. It does not update the
connector database or coach files.

The [installed Samsung Health skill](../skills/samsung-health/SKILL.md) covers scheduled sync,
existing Gemini commands and morning check persistence. The selected coach runner receives the
returned measures and provenance. Configured ntfy and Telegram destinations receive a generic
sync notice without Samsung values or IDs. The existing `[sync].git_autocommit` setting can
publish persisted health notes to the workspace's Git remote when enabled. Leave it off and use
a runner that keeps tool results local for a local-only setup.

## Use the result

- At `full`, call the helper once per wake date when a check is needed. Use the end of the sleep
  episode in its source offset, including a sleep episode that began the prior evening. Only a
  single dated sleep record with an observed duration yields a total. Multiple records
  for the same date, a truncated result or records whose local date could match without an
  established offset leave the total unavailable.
- Report the observed sleep together with the snapshot caveat in `warnings`. The successful
  import timestamp tells you when the local snapshot was imported. Its source freshness and
  completeness are unknown. HRV, resting heart rate and readiness are unavailable. The connector's
  Samsung sleep score scale is unverified, so a sleep score is unavailable too. The coach does
  not use these snapshots to derive sleep debt or readiness.
- Persist a returned `arc` object as the morning check's Samsung Health fields in
  `medical/YYYY-MM-DD_health.md`. Copy `unavailable` to `missing_reason`. Validate the file with
  `python3 scripts/arc_index.py --validate <file>`. Preserve athlete-entered fields such as pain.
  Keep any existing measurements from a previous health source intact and report the current
  result separately if the date is already occupied by those measurements. Reuse a valid persisted
  Samsung Health result. If `arc` is null, give the reason and leave that day's file as it is so
  a later run can retry.
- At `minimal`, say Samsung Health readiness is unavailable in one line and skip the sleep query.
  At `off`, skip both the query and health output. A missing result never relaxes an existing
  restriction. Keep the athlete's reported feeling, pain and training load in the normal check.

The coach preserves the original start and end timestamps, source record and app identifiers,
optional source update time and offset, schema version and last successful import time with the
sleep duration in seconds. Device and source client identifiers are excluded from the coach result.

## Connector interface

The adapter expects `get_sleep` to return `structuredContent` over MCP stdio. The request uses
`start_date` and exclusive `end_date` as ISO dates by source-local wake day. The result must carry
`schema_version: 1`, `status` (`ok` or `no_import`), `last_successful_import_at`, `truncated`,
`unattributed_count` and `records`. Records contain the original sleep observation fields for
source, timestamps, offset and duration. The unattributed count covers records that could match the
requested range but have no established wake date. A result without this metadata is unavailable.
This interface must be confirmed by a synthetic import and query against the connector build.
