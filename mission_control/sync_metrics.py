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
