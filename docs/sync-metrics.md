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
