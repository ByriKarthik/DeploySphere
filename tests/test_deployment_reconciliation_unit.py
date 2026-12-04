"""Mocked tests for verified deployment reconciliation and recovery claims."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from threading import Lock
from types import SimpleNamespace
from unittest.mock import Mock

from bson import ObjectId
import pytest

from backend.services import deployment_coordinator as coordinator
from backend.services import docker_runtime


PROJECT_ID = ObjectId("6af466ba7f1e6d2f280a5177")
DEPLOYMENT_ID = ObjectId("6af4a61fa05c38e44da51b55")
CONTAINER_ID = "71bdb0da3226d107156414f19f2494c81afdc958e62ac61de265a183c936031f"
ATTEMPT_ID = "a" * 32
NOW = datetime(2026, 11, 16, tzinfo=timezone.utc)


class FakeDeployments:
    """A compare-and-set fake that never connects to MongoDB."""

    def __init__(self, record):
        self.record = deepcopy(record)
        self.lock = Lock()
        self.filters = []

    def find_one(self, query):
        if _matches(self.record, query):
            return deepcopy(self.record)
        return None

    def find_one_and_update(self, query, update, *, return_document):
        assert return_document == coordinator.ReturnDocument.AFTER
        with self.lock:
            self.filters.append(deepcopy(query))
            if not _matches(self.record, query):
                return None
            self.record.update(deepcopy(update.get("$set", {})))
            for key in update.get("$unset", {}):
                self.record.pop(key, None)
            return deepcopy(self.record)


def _matches(document, query):
    for key, expected in query.items():
        if key == "$or":
            if not any(_matches(document, branch) for branch in expected):
                return False
            continue
        value = document
        exists = True
        for part in key.split("."):
            if not isinstance(value, dict) or part not in value:
                exists = False
                value = None
                break
            value = value[part]
        if isinstance(expected, dict):
            if "$exists" in expected and exists != expected["$exists"]:
                return False
            if "$in" in expected and value not in expected["$in"]:
                return False
        elif not exists or value != expected:
            return False
    return True


def _record(status="unknown", updated_at=NOW - timedelta(minutes=2), **overrides):
    record = {
        "_id": DEPLOYMENT_ID,
        "project_id": PROJECT_ID,
        "status": status,
        "container_id": CONTAINER_ID,
        "container_name": f"deploysphere-{DEPLOYMENT_ID}",
        "attempt_id": ATTEMPT_ID,
        "container_port": 8080,
        "allocated_port": 49152,
        "deployment_url": "http://127.0.0.1:49152",
        "health_path": "/health",
        "health_status": "unknown",
        "updated_at": updated_at,
    }
    record.update(overrides)
    return record


def _inspection(*, outcome="succeeded", state="exited", owned=True, error=None):
    return docker_runtime.RuntimeResult(
        operation="inspect",
        outcome=outcome,
        container_id=CONTAINER_ID,
        container_name=f"deploysphere-{DEPLOYMENT_ID}",
        state=state,
        allocated_port=49152 if state == "running" else None,
        owned=owned,
        error=error,
    )


def _database(record):
    deployments = FakeDeployments(record)
    return SimpleNamespace(deployments=deployments), deployments


def test_unknown_owned_exited_container_is_reconciled_with_full_identity_cas(monkeypatch):
    database, deployments = _database(_record())
    monkeypatch.setattr(coordinator, "_now", lambda: NOW)
    inspect = Mock(return_value=_inspection(state="exited"))
    monkeypatch.setattr(coordinator.docker_runtime, "inspect_container", inspect)

    result = coordinator.reconcile_unknown_deployment(database, PROJECT_ID, DEPLOYMENT_ID)

    assert result["status"] == "failed"
    assert deployments.record["status"] == "failed"
    assert deployments.filters[-1] == {
        "_id": DEPLOYMENT_ID,
        "project_id": PROJECT_ID,
        "status": "checking_ready",
        "provider": {"$exists": False},
        "container_id": CONTAINER_ID,
        "container_name": f"deploysphere-{DEPLOYMENT_ID}",
        "attempt_id": ATTEMPT_ID,
    }
    inspect.assert_called_once_with(
        CONTAINER_ID,
        PROJECT_ID,
        DEPLOYMENT_ID,
        timeout_seconds=docker_runtime.DEFAULT_COMMAND_TIMEOUT_SECONDS,
    )


def test_unknown_missing_exact_container_id_is_reconciled(monkeypatch):
    database, deployments = _database(_record())
    missing = _inspection(
        outcome="failed",
        state=None,
        owned=None,
        error=docker_runtime.RuntimeError("container_not_found", "safe"),
    )
    monkeypatch.setattr(coordinator.docker_runtime, "inspect_container", Mock(return_value=missing))

    result = coordinator.reconcile_unknown_deployment(database, PROJECT_ID, DEPLOYMENT_ID)

    assert result["status"] == "failed"
    assert deployments.record["container_id"] == CONTAINER_ID


def test_checking_ready_running_container_is_rechecked_before_running(monkeypatch):
    stale = NOW - timedelta(seconds=coordinator.CHECKING_READY_RECOVERY_SECONDS + 1)
    database, deployments = _database(_record(status="checking_ready", updated_at=stale))
    monkeypatch.setattr(coordinator, "_now", lambda: NOW)
    monkeypatch.setattr(coordinator.docker_runtime, "inspect_container", Mock(return_value=_inspection(state="running")))
    readiness = Mock(return_value=True)
    monkeypatch.setattr(coordinator, "_check_readiness", readiness)

    result = coordinator.reconcile_unknown_deployment(database, PROJECT_ID, DEPLOYMENT_ID)

    assert result["status"] == "running"
    assert result["health_status"] == "ready"
    readiness.assert_called_once_with(49152, "/health")
    assert deployments.record["status"] == "running"


def test_checking_ready_running_but_unready_remains_active_unknown(monkeypatch):
    stale = NOW - timedelta(seconds=coordinator.CHECKING_READY_RECOVERY_SECONDS + 1)
    database, deployments = _database(_record(status="checking_ready", updated_at=stale))
    monkeypatch.setattr(coordinator, "_now", lambda: NOW)
    monkeypatch.setattr(coordinator.docker_runtime, "inspect_container", Mock(return_value=_inspection(state="running")))
    monkeypatch.setattr(coordinator, "_check_readiness", lambda _port, _path: False)

    result = coordinator.reconcile_unknown_deployment(database, PROJECT_ID, DEPLOYMENT_ID)

    assert result["status"] == "unknown"
    assert result["health_status"] == "failed"
    assert deployments.record["container_id"] == CONTAINER_ID


@pytest.mark.parametrize("inspection", [
    _inspection(outcome="indeterminate", state=None, owned=None),
    _inspection(outcome="failed", state=None, owned=None,
                error=docker_runtime.RuntimeError("docker_unavailable", "safe")),
    _inspection(owned=False),
    docker_runtime.RuntimeResult(
        operation="inspect", outcome="succeeded", container_id="a" * 64,
        container_name=f"deploysphere-{DEPLOYMENT_ID}", state="exited", owned=True,
    ),
])
def test_ambiguous_or_mismatched_inspection_keeps_active_unknown(monkeypatch, inspection):
    database, deployments = _database(_record(status="checking_ready"))
    monkeypatch.setattr(coordinator, "_now", lambda: NOW)
    monkeypatch.setattr(coordinator.docker_runtime, "inspect_container", Mock(return_value=inspection))

    result = coordinator.reconcile_unknown_deployment(database, PROJECT_ID, DEPLOYMENT_ID)

    assert result["status"] == "unknown"
    assert deployments.record["status"] == "unknown"
    assert deployments.record["container_id"] == CONTAINER_ID


def test_recent_checking_ready_is_not_claimed_by_recovery(monkeypatch):
    database, deployments = _database(_record(status="checking_ready", updated_at=NOW - timedelta(seconds=1)))
    monkeypatch.setattr(coordinator, "_now", lambda: NOW)
    inspect = Mock()
    monkeypatch.setattr(coordinator.docker_runtime, "inspect_container", inspect)

    with pytest.raises(coordinator.DeploymentConflictError) as error:
        coordinator.reconcile_unknown_deployment(database, PROJECT_ID, DEPLOYMENT_ID)

    assert error.value.code == "readiness_check_in_progress"
    assert deployments.record["status"] == "checking_ready"
    inspect.assert_not_called()


def test_recovery_cas_rejects_concurrent_identity_or_status_change(monkeypatch):
    database, deployments = _database(_record())
    monkeypatch.setattr(coordinator, "_now", lambda: NOW)
    inspect = Mock(return_value=_inspection(state="exited"))
    monkeypatch.setattr(coordinator.docker_runtime, "inspect_container", inspect)
    original = deployments.find_one_and_update

    def concurrent_update(query, update, *, return_document):
        if query.get("status") == "checking_ready":
            deployments.record["status"] = "running"
        return original(query, update, return_document=return_document)

    deployments.find_one_and_update = concurrent_update
    with pytest.raises(coordinator.DeploymentConflictError):
        coordinator.reconcile_unknown_deployment(database, PROJECT_ID, DEPLOYMENT_ID)

    assert deployments.record["status"] == "running"
