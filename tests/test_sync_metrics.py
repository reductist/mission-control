from datetime import UTC, datetime, timedelta
import json

from mission_control.database import Database
from mission_control.server import MissionControlApplication
from mission_control.sync_metrics import read_sync_metrics, SCHEMA
from test_server import running_server, request_json


def fixture(now):
    return {
        "schema_version": SCHEMA,
        "generated_at": now.isoformat(),
        "sources": [
            {"id": "camera-a", "label": "Camera A", "status": "idle", "files": 3,
             "bytes": 1000, "partials": 0, "last_success": now.isoformat(),
             "ignored": "never expose this field"},
            {"id": "camera-b", "label": "Camera B", "status": "never-seen",
             "files": 0, "bytes": 0, "partials": 0},
        ],
        "jobs": [{"id": "backup", "label": "Backup", "status": "error",
                  "last_success": (now - timedelta(days=1)).isoformat()}],
        "history": [{"timestamp": (now-timedelta(minutes=15)).isoformat(),
                     "files": {"camera-a": 1, "camera-b": 0}},
                    {"timestamp": now.isoformat(), "files": {"camera-a": 3, "camera-b": 0}}],
    }


def test_sync_metrics_api(tmp_path):
    path = tmp_path / "metrics.json"
    now = datetime.now(UTC)
    path.write_text(json.dumps(fixture(now)))
    app = MissionControlApplication(Database(tmp_path / "mc.db"), sync_metrics_path=path)
    with running_server(app) as base:
        status, result = request_json(f"{base}/api/sync-metrics")
        assert status == 200 and result["status"] == "ok"
        assert result["sources"][0]["files"] == 3
        assert result["sources"][1]["status"] == "never-seen"
        assert result["jobs"][0]["status"] == "error"
        assert "ignored" not in result["sources"][0]
        assert result["history"][-1]["files"]["camera-a"] == 3
        path.unlink()
        assert request_json(f"{base}/api/sync-metrics")[1] == {"status": "unavailable"}
        assert request_json(f"{base}/api/health")[0] == 200


def test_stale_bad_future_and_disabled(tmp_path):
    path = tmp_path / "metrics.json"
    now = datetime.now(UTC)
    path.write_text(json.dumps(fixture(now-timedelta(hours=1))))
    result = read_sync_metrics(path, now=now)
    assert result["status"] == "stale" and result["sources"][0]["files"] == 3
    path.write_text(json.dumps(fixture(now+timedelta(hours=1))))
    assert read_sync_metrics(path, now=now) == {"status": "unavailable"}
    for bad in ("not json", "{}", "[]" , "x" * (512*1024+1)):
        path.write_text(bad)
        assert read_sync_metrics(path, now=now) == {"status": "unavailable"}
    assert read_sync_metrics(None) == {"status": "disabled"}


def test_invalid_counts_and_duplicate_source(tmp_path):
    path = tmp_path / "metrics.json"
    now = datetime.now(UTC)
    doc = fixture(now)
    doc["sources"][0]["files"] = -3
    path.write_text(json.dumps(doc))
    assert read_sync_metrics(path) == {"status": "unavailable"}
    doc = fixture(now)
    doc["sources"][1]["id"] = doc["sources"][0]["id"]
    path.write_text(json.dumps(doc))
    assert read_sync_metrics(path) == {"status": "unavailable"}
