"""Read-only, bounded host metrics projection; never run host jobs in MC."""
from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path

SCHEMA = "mission-control.sync-metrics/v1"
MAX_BYTES = 512 * 1024
MAX_SAMPLES = 672
MAX_SOURCES = 12
STALE_SECONDS = 45 * 60
STATES = {"ok", "idle", "never-seen", "error", "unknown", "running"}
ID = re.compile(r"^[a-z][a-z0-9-]{0,47}$")
LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._()/-]{0,59}$")


def timestamp(value):
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError("invalid time")
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("missing time zone")
    return dt.astimezone(UTC)


def count(value):
    if value is None:
        return None
    if type(value) is not int or not 0 <= value <= 2**53 - 1:
        raise ValueError("invalid count")
    return value


def project(document):
    """Validate and project only whitelisted aggregate fields."""
    if not isinstance(document, dict) or document.get("schema_version") != SCHEMA:
        raise ValueError("wrong schema")
    generated = timestamp(document.get("generated_at"))
    if generated is None:
        raise ValueError("missing generated time")
    sources = document.get("sources")
    jobs = document.get("jobs")
    history = document.get("history")
    if not isinstance(sources, list) or not 1 <= len(sources) <= MAX_SOURCES:
        raise ValueError("source count")
    if not isinstance(jobs, list) or len(jobs) > MAX_SOURCES:
        raise ValueError("job count")
    if not isinstance(history, list) or len(history) > MAX_SAMPLES:
        raise ValueError("history count")
    ids = set()
    metric_ids = set()

    def row(item, *, source):
        if not isinstance(item, dict):
            raise ValueError("invalid row")
        key, label, state = (item.get(k) for k in ("id", "label", "status"))
        if not isinstance(key, str) or not ID.fullmatch(key) or key in ids:
            raise ValueError("invalid/duplicate ID")
        if not isinstance(label, str) or not LABEL.fullmatch(label) or state not in STATES:
            raise ValueError("invalid label or status")
        ids.add(key)
        result = {"id": key, "label": label, "status": state}
        metric_id = item.get("metric_id")
        if metric_id is not None:
            if not isinstance(metric_id, str) or not ID.fullmatch(metric_id) or metric_id in metric_ids:
                raise ValueError("invalid/duplicate anonymous metric ID")
            metric_ids.add(metric_id)
            result["metric_id"] = metric_id
        for field in ("last_success", "last_attempt"):
            dt = timestamp(item.get(field))
            result[field] = dt.isoformat() if dt else None
        if source:
            for field in ("files", "bytes", "partials", "verified", "expected"):
                result[field] = count(item.get(field))
        return result

    projected_sources = [row(x, source=True) for x in sources]
    source_ids = set(ids)
    projected_jobs = [row(x, source=False) for x in jobs]
    samples = []
    last = None
    for item in history:
        if not isinstance(item, dict):
            raise ValueError("invalid history row")
        dt = timestamp(item.get("timestamp"))
        files = item.get("files")
        if dt is None or dt > generated or (last and dt <= last):
            raise ValueError("invalid history time")
        if not isinstance(files, dict) or not set(files) <= source_ids:
            raise ValueError("unknown history source")
        samples.append({"timestamp": dt.isoformat(), "files": {k: count(v) for k, v in files.items()}})
        last = dt
    return {"schema_version": SCHEMA, "generated_at": generated.isoformat(),
            "sources": projected_sources, "jobs": projected_jobs, "history": samples}


def read_sync_metrics(path: Path | None, *, now=None):
    if path is None:
        return {"status": "disabled"}
    try:
        with path.open("rb") as stream:
            content = stream.read(MAX_BYTES + 1)
        if len(content) > MAX_BYTES:
            raise ValueError("oversized metrics")
        result = project(json.loads(content))
        age = ((now or datetime.now(UTC)) - timestamp(result["generated_at"])).total_seconds()
        if age < -300:
            raise ValueError("future metrics")
        return {"status": "stale" if age > STALE_SECONDS else "ok", **result}
    except (OSError, ValueError, TypeError, OverflowError):
        return {"status": "unavailable"}


def prometheus_sync_metrics(projection):
    """Prometheus 0.0.4; expose only validated anonymous metric IDs, not UI labels."""
    lines = []

    def family(name, help_text, samples):
        if not samples:
            return
        full = "mission_control_sync_" + name
        lines.extend((f"# HELP {full} {help_text}", f"# TYPE {full} gauge"))
        for labels, value in samples:
            label_text = ",".join(f'{k}="{v}"' for k, v in labels.items())
            suffix = "{" + label_text + "}" if labels else ""
            lines.append(f"{full}{suffix} {value}")

    status = projection["status"]
    family("projection_status", "Current state of the metrics projection (one-hot).",
           [({"state": state}, int(status == state)) for state in ("ok", "stale", "unavailable", "disabled")])
    if status not in {"ok", "stale"}:
        return "\n".join(lines) + "\n"
    family("projection_timestamp_seconds", "Unix time of the last collected projection.",
           [({}, timestamp(projection["generated_at"]).timestamp())])

    def rows(kind):
        return [row for row in projection[kind] if row.get("metric_id")]

    sources = rows("sources")
    jobs = rows("jobs")
    source_fields = {
        "files": ("files", "Current number of finalized files received from this source."),
        "bytes": ("bytes", "Current number of bytes received from this source."),
        "partials": ("partial_files", "Current number of incomplete or partial files."),
        "verified": ("verified_files", "Current number of independently verified files."),
        "expected": ("expected_files", "Expected file count when known."),
        "last_success": ("last_success_timestamp_seconds", "Unix time of the latest successful source observation."),
        "last_attempt": ("last_attempt_timestamp_seconds", "Unix time of the latest source attempt or contact."),
    }
    job_fields = {
        "last_success": ("last_success_timestamp_seconds", "Unix time of the last successful job."),
        "last_attempt": ("last_attempt_timestamp_seconds", "Unix time of the latest job attempt."),
    }

    for kind, current, fields in (("source", sources, source_fields), ("job", jobs, job_fields)):
        family(kind + "_status", f"Current observed {kind} state (one-hot).",
               [({kind: row["metric_id"], "state": state}, int(row["status"] == state))
                for row in current for state in sorted(STATES)])
        family(kind + "_value_known", f"Whether this {kind} measurement is known (one means known).",
               [({kind: row["metric_id"], "field": exposed}, int(row[field] is not None))
                for row in current for field, (exposed, _) in fields.items()])
        for field, (exposed, help_text) in fields.items():
            samples = []
            for row in current:
                value = row[field]
                if value is None:
                    continue
                if field in {"last_success", "last_attempt"}:
                    value = timestamp(value).timestamp()
                samples.append(({kind: row["metric_id"]}, value))
            family(kind + "_" + exposed, help_text, samples)

    return "\n".join(lines) + "\n"
