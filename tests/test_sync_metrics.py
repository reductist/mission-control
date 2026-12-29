from datetime import UTC, datetime, timedelta
import json

from mission_control.database import Database
from mission_control.server import MissionControlApplication
from mission_control.sync_metrics import prometheus_sync_metrics, read_sync_metrics, SCHEMA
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



def test_prometheus_metrics_endpoint(tmp_path):
    from urllib.request import urlopen

    path=tmp_path/"metrics.json"
    now=datetime.now(UTC)
    doc=fixture(now)
    doc["sources"][0].update(metric_id="camera-1", id="private-person-camera", label="Private Person Camera", bytes=16702955362)
    doc["sources"][1].update(metric_id="camera-2", files=0, bytes=None)
    for sample in doc["history"]:
        sample["files"]["private-person-camera"]=sample["files"].pop("camera-a")
    doc["jobs"][0].update(metric_id="backup-1")
    path.write_text(json.dumps(doc))
    app=MissionControlApplication(Database(tmp_path/"mc.db"), sync_metrics_path=path)
    with running_server(app) as base:
        with urlopen(f"{base}/metrics") as response:
            assert response.status==200
            assert response.headers["Content-Type"]=="text/plain; version=0.0.4; charset=utf-8"
            text=response.read().decode()
        assert text.endswith("\n")
        assert "# HELP mission_control_sync_source_files " in text
        assert "# TYPE mission_control_sync_source_files gauge" in text
        assert 'mission_control_sync_source_files{source="camera-1"} 3' in text
        assert 'mission_control_sync_source_bytes{source="camera-1"} 16702955362' in text
        assert 'mission_control_sync_source_files{source="camera-2"} 0' in text
        assert 'mission_control_sync_source_bytes{source="camera-2"}' not in text
        assert 'mission_control_sync_source_value_known{source="camera-2",field="bytes"} 0' in text
        assert 'mission_control_sync_source_value_known{source="camera-2",field="files"} 1' in text
        assert 'mission_control_sync_job_status{job="backup-1",state="error"} 1' in text
        assert f'mission_control_sync_projection_timestamp_seconds {now.timestamp()}' in text
        for private in ("Private Person", "private-person-camera", "camera-b", "never expose this field"):
            assert private not in text
        assert "NaN" not in text and "+Inf" not in text
        path.unlink()
        with urlopen(f"{base}/metrics") as response:
            absent=response.read().decode()
        assert 'mission_control_sync_projection_status{state="unavailable"} 1' in absent
        assert "mission_control_sync_source_files" not in absent


def test_prometheus_stale_and_nonexported_legacy_rows(tmp_path):
    path=tmp_path/"metrics.json"
    now=datetime.now(UTC)
    doc=fixture(now-timedelta(hours=1))
    doc["sources"][0]["metric_id"]="source-1"
    path.write_text(json.dumps(doc))
    text=prometheus_sync_metrics(read_sync_metrics(path, now=now))
    assert 'mission_control_sync_projection_status{state="stale"} 1' in text
    assert 'mission_control_sync_source_files{source="source-1"} 3' in text
    assert "camera-b" not in text and "Camera B" not in text
    assert 'mission_control_sync_projection_status{state="disabled"} 1' in prometheus_sync_metrics(read_sync_metrics(None))
    doc["sources"][1]["metric_id"]="source-1"
    path.write_text(json.dumps(doc))
    assert read_sync_metrics(path)["status"]=="unavailable"
    doc["sources"][1]["metric_id"]='invalid"label'
    path.write_text(json.dumps(doc))
    assert read_sync_metrics(path)["status"]=="unavailable"



def test_successful_scrapes_do_not_refresh_frozen_observation(tmp_path):
    path=tmp_path/"metrics.json"
    observed=datetime.now(UTC)-timedelta(hours=2)
    doc=fixture(observed)
    doc["sources"][0]["metric_id"]="camera-1"
    path.write_text(json.dumps(doc))
    app=MissionControlApplication(Database(tmp_path/"mc.db"), sync_metrics_path=path)
    from urllib.request import urlopen
    with running_server(app) as base:
        for _ in range(2):
            with urlopen(f"{base}/metrics") as response:
                assert response.status==200
                text=response.read().decode()
            assert 'mission_control_sync_projection_status{state="stale"} 1' in text
            assert 'mission_control_sync_projection_status{state="ok"} 0' in text
            assert f"mission_control_sync_projection_timestamp_seconds {observed.timestamp()}" in text
            assert f'mission_control_sync_source_last_success_timestamp_seconds{{source="camera-1"}} {observed.timestamp()}' in text
