# Sync metrics

The Sync tab displays observed file counts and job health from a separate,
trusted local collector. Mission Control neither scans source disks nor runs
backup jobs. The optional `mctrld --sync-metrics /path/to/metrics.json` option
(or the NixOS `services.mission-control.syncMetricsPath` setting) reads an
atomically published aggregate document, at most 512 KiB. Give the web service
only read access to this projection, never to source files, credentials or
journals. Missing/malformed/future documents are unavailable; last-known
snapshots older than 45 minutes are visibly stale.

## Renderer-neutral v1 contract

A JSON object with `schema_version: "mission-control.sync-metrics/v1"`,
`generated_at` (RFC3339 timestamp with timezone), `sources` (1–12 rows),
`jobs` (0–12 rows), and `history` (0–672 time-ordered observations).

Each row has unique lowercase hyphenated `id`, short display `label`,
`status` (ok, idle, never-seen, error, unknown, running) and nullable
`last_success` / `last_attempt` timestamps. Source rows additionally have
nullable nonnegative integer `files`, `bytes`, `partials`, `verified`,
`expected`. Null is unknown, never silently replaced by zero; labels and IDs
are static, not source filenames. A history observation contains `timestamp`
and `files` mapping source IDs to nullable aggregate counts. Counts are
observed receipts, not a claim of unique media or completed backup. No
credentials, paths, raw error text, media names, or file contents should be
included. Additional fields are discarded by the application reader.

Collector scheduling, OS/service checks, and privacy boundaries belong to the
deployment repository. Reasonable idle/unknown states must not be presented
as confirmed sync success or failure. This v1 represents file counts; future
job types may extend the contract separately.


## Prometheus exposition

`GET /metrics` exposes the current validated projection in standard
Prometheus text exposition format 0.0.4; JSON chart history stays internal
at `/api/sync-metrics`. The endpoint inherits Mission Control's same network
exposure boundary. It is read-only and does not trigger collection or jobs.
No Prometheus server or remote push is required.

Export rows opt in with an optional `metric_id`, a stable non-personal
machine key (unique across sources and jobs, lowercase hyphenated ID).
For example, use `camera-1`, `camera-2`, `takeout-1`, `restore-1`;
do not use names, filenames, usernames, IP addresses or paths. Display
labels and internal UI IDs are never emitted. Rows without a metric ID
are not exported, so older local projections remain usable without
leaking their labels. The deployment owns this stable mapping.

All series are gauges, including current receipt counts (which may decrease);
there is no history or invented monotonic counter. The
`mission_control_sync_projection_status{state="ok|stale|unavailable|disabled"}`
series is one-hot; `mission_control_sync_projection_timestamp_seconds`
is the Unix time of the last validated projection. When stale, known values
are last observed, not live. Disabled/unavailable projections emit only
the projection-state family. For example, a freshness-aware scrape query
can require the "ok" projection-state gauge to be 1.

Per-source families include `mission_control_sync_source_files`,
`_bytes`, `_partial_files`, `_verified_files`, `_expected_files`,
`_last_success_timestamp_seconds`, `_last_attempt_timestamp_seconds`;
per-job families have `mission_control_sync_job_last_success_timestamp_seconds`
and `_last_attempt_timestamp_seconds`. `_source_status` / `_job_status`
are one-hot observed states. Unknown measurements are omitted and their
`_source_value_known` / `_job_value_known` gauge is zero; actual zero is
known and exported as zero. All timestamp gauges use Unix seconds.
