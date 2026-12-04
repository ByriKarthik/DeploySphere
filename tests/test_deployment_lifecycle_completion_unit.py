"""MongoDB-independent tests for deployment readiness and reconciliation."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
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


@pytest.mark.parametrize("path", [None, "/", "/health", "/ready/check?full=1"])
def test_health_path_accepts_local_origin_paths(path):
    assert coordinator._validate_health_path(path) == (path or "/")


@pytest.mark.parametrize("path", ["https://example.test/health", "//example.test", "health", "/x#fragment", "/x\\y", "/x\ny", "/%ZZ", "/café"])
def test_health_path_rejects_external_or_unsafe_values(path):
    with pytest.raises(coordinator.DeploymentRequestError) as error:
        coordinator._validate_health_path(path)
    assert error.value.code == "invalid_health_path"


def test_readiness_polls_loopback_port_and_path_until_success(monkeypatch):
    requests = []
    replies = iter([False, True])
    monkeypatch.setattr(coordinator, "_readiness_request", lambda port, path: requests.append((port, path)) or next(replies))
    monkeypatch.setattr(coordinator.time, "sleep", lambda _seconds: None)

    assert coordinator._check_readiness(49152, "/health") is True
    assert requests == [(49152, "/health"), (49152, "/health")]


def test_compose_readiness_selects_verified_container_probe(monkeypatch):
    deployment = {
        "_id": DEPLOYMENT_ID,
        "project_id": PROJECT_ID,
        "container_id": CONTAINER_ID,
        "container_port": 8080,
    }
    monkeypatch.setenv(docker_runtime.READINESS_PROBE_IMAGE_ENV, "deploysphere-backend:local")
    probe = Mock(return_value=True)
    monkeypatch.setattr(docker_runtime, "probe_container_readiness", probe)

    assert coordinator._check_deployment_readiness(deployment, 49152, "/ready")
    probe.assert_called_once_with(
        CONTAINER_ID, PROJECT_ID, DEPLOYMENT_ID, 8080, "/ready"
    )


def test_readiness_failure_is_bounded(monkeypatch):
    requests = []
    monkeypatch.setattr(coordinator, "READINESS_ATTEMPTS", 3)
    monkeypatch.setattr(coordinator, "_readiness_request", lambda port, path: requests.append((port, path)) or False)
    monkeypatch.setattr(coordinator.time, "sleep", lambda _seconds: None)

    assert coordinator._check_readiness(49152, "/") is False
    assert len(requests) == 3


def test_readiness_timeout_is_retried_and_reported_as_not_ready(monkeypatch):
    calls = []
    def timeout(_port, _path):
        calls.append(True)
        raise TimeoutError("local readiness request timed out")
    monkeypatch.setattr(coordinator, "READINESS_ATTEMPTS", 2)
    monkeypatch.setattr(coordinator, "_readiness_request", timeout)
    monkeypatch.setattr(coordinator.time, "sleep", lambda _seconds: None)

    assert coordinator._check_readiness(49152, "/health") is False
    assert len(calls) == 2


@pytest.mark.parametrize(
    ("status", "expected"),
    [(200, True), (204, True), (404, False)],
)
def test_readiness_request_http_status(monkeypatch, status, expected):
    connection = Mock()
    connection.getresponse.return_value.status = status
    http_connection = Mock(return_value=connection)
    monkeypatch.setattr(coordinator, "HTTPConnection", http_connection)

    result = coordinator._readiness_request(49152, "/health")

    assert result is expected
    http_connection.assert_called_once_with(
        "127.0.0.1",
        49152,
        timeout=coordinator.READINESS_REQUEST_TIMEOUT_SECONDS,
    )
    connection.request.assert_called_once_with(
        "GET", "/health", headers={"Connection": "close"}
    )
    connection.close.assert_called_once()


@pytest.mark.parametrize(
    "request_error",
    [ConnectionRefusedError("connection refused"), TimeoutError("request timed out")],
    ids=["connection-refused", "request-timeout"],
)
def test_readiness_request_transport_errors_fail_safely(
    monkeypatch, request_error
):
    connection = Mock()
    connection.request.side_effect = request_error
    polling_connection = Mock()
    polling_connection.request.side_effect = request_error
    http_connection = Mock(side_effect=[connection, polling_connection])
    monkeypatch.setattr(coordinator, "HTTPConnection", http_connection)

    with pytest.raises(type(request_error)):
        coordinator._readiness_request(49152, "/health")
    connection.close.assert_called_once()

    # The polling layer translates transport exceptions into an unsuccessful
    # readiness result rather than allowing them to escape deployment handling.
    monkeypatch.setattr(coordinator, "READINESS_ATTEMPTS", 1)
    assert coordinator._check_readiness(49152, "/health") is False
    assert http_connection.call_count == 2
    connection.close.assert_called_once()
    polling_connection.close.assert_called_once()


class _DeploymentFlowCollection:
    """Small in-memory collection fake for coordinator lifecycle tests."""

    def __init__(self):
        self.records = {}
        self.transitions = []

    def find_one(self, query):
        for record in self.records.values():
            if _matches(record, query):
                return deepcopy(record)
        return None

    def insert_one(self, record):
        self.records[record["_id"]] = deepcopy(record)

    def find_one_and_update(self, query, update, *, return_document):
        assert return_document == coordinator.ReturnDocument.AFTER
        record = self.records.get(query.get("_id"))
        if record is None:
            return None
        if not _matches(record, query):
            return None
        record.update(deepcopy(update.get("$set", {})))
        self.transitions.append(record["status"])
        for key in update.get("$unset", {}):
            record.pop(key, None)
        return deepcopy(record)

    def update_one(self, query, update):
        self.find_one_and_update(query, update, return_document=coordinator.ReturnDocument.AFTER)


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
            if "$in" in expected and value not in expected["$in"]:
                return False
            if "$exists" in expected and exists != expected["$exists"]:
                return False
        elif not exists or value != expected:
            return False
    return True


def _deployment_database():
    build_id = ObjectId("6af4a61fa05c38e44da51b56")
    project = {"_id": PROJECT_ID}
    build = {
        "_id": build_id,
        "project_id": PROJECT_ID,
        "status": "succeeded",
        "image_tag": "deploysphere/build:" + "b" * 32,
        "workspace_id": ObjectId("6af4a61fa05c38e44da51b57"),
        "detection_id": ObjectId("6af4a61fa05c38e44da51b58"),
        "commit_hash": "c" * 40,
    }
    deployments = _DeploymentFlowCollection()
    return SimpleNamespace(
        projects=SimpleNamespace(find_one=lambda _query: deepcopy(project)),
        image_builds=SimpleNamespace(find_one=lambda _query: deepcopy(build)),
        deployments=deployments,
    )


def _mock_docker_start(monkeypatch):
    monkeypatch.setattr(
        coordinator.docker_runtime,
        "create_container",
        lambda **_kwargs: docker_runtime.RuntimeResult(
            operation="create", outcome="succeeded", container_id=CONTAINER_ID
        ),
    )
    monkeypatch.setattr(
        coordinator.docker_runtime,
        "start_container",
        lambda **kwargs: docker_runtime.RuntimeResult(
            operation="start", outcome="succeeded", container_id=CONTAINER_ID,
            container_name=f"deploysphere-{kwargs['deployment_id']}",
            state="running", allocated_port=49152, owned=True,
        ),
    )


def test_deployment_reaches_running_only_after_readiness_success(monkeypatch):
    database = _deployment_database()
    _mock_docker_start(monkeypatch)
    monkeypatch.setattr(coordinator, "_check_readiness", lambda port, path: (port, path) == (49152, "/health"))

    document, replay = coordinator.deploy_project(
        database, PROJECT_ID, "6af4a61fa05c38e44da51b56", 8080, "request-one", health_path="/health"
    )

    assert replay is False
    assert document["status"] == "running"
    assert document["health_path"] == "/health"
    assert document["health_status"] == "ready"
    assert document["health_checked_at"]
    assert document["container_port"] == 8080
    assert document["allocated_port"] == 49152
    assert "checking_ready" in database.deployments.transitions


def _running_result(operation="start", deployment_id=DEPLOYMENT_ID):
    return docker_runtime.RuntimeResult(
        operation=operation,
        outcome="succeeded",
        container_id=CONTAINER_ID,
        container_name=f"deploysphere-{deployment_id}",
        state="running",
        allocated_port=49152,
        owned=True,
    )


def test_nonzero_start_with_verified_running_container_checks_readiness(monkeypatch):
    database = _deployment_database()
    _mock_docker_start(monkeypatch)
    monkeypatch.setattr(
        coordinator.docker_runtime,
        "start_container",
        lambda **_kwargs: docker_runtime.RuntimeResult(
            operation="start", outcome="failed", container_id=CONTAINER_ID,
            error=docker_runtime.RuntimeError("docker_command_failed", "safe"),
        ),
    )
    monkeypatch.setattr(
        coordinator.docker_runtime,
        "inspect_container",
        lambda _container_id, _project_id, deployment_id, **_kwargs: _running_result(
            "inspect", deployment_id
        ),
    )
    monkeypatch.setattr(coordinator, "_check_readiness", lambda _port, _path: True)

    document, _ = coordinator.deploy_project(
        database, PROJECT_ID, "6af4a61fa05c38e44da51b56", 8080, "start-nonzero-running", health_path="/health"
    )

    assert document["status"] == "running"
    assert document["health_status"] == "ready"


def test_nonzero_start_with_verified_exited_container_is_failed(monkeypatch):
    database = _deployment_database()
    _mock_docker_start(monkeypatch)
    monkeypatch.setattr(
        coordinator.docker_runtime,
        "start_container",
        lambda **_kwargs: docker_runtime.RuntimeResult(
            operation="start", outcome="failed", container_id=CONTAINER_ID,
            error=docker_runtime.RuntimeError("docker_command_failed", "safe"),
        ),
    )
    monkeypatch.setattr(
        coordinator.docker_runtime,
        "inspect_container",
        lambda _container_id, _project_id, deployment_id, **_kwargs: docker_runtime.RuntimeResult(
            operation="inspect", outcome="succeeded", container_id=CONTAINER_ID,
            container_name=f"deploysphere-{deployment_id}", state="exited", owned=True,
        ),
    )

    document, _ = coordinator.deploy_project(
        database, PROJECT_ID, "6af4a61fa05c38e44da51b56", 8080, "start-nonzero-exited"
    )

    assert document["status"] == "failed"


def test_nonzero_start_with_ambiguous_inspection_keeps_unknown_reservation(monkeypatch):
    database = _deployment_database()
    _mock_docker_start(monkeypatch)
    monkeypatch.setattr(
        coordinator.docker_runtime,
        "start_container",
        lambda **_kwargs: docker_runtime.RuntimeResult(
            operation="start", outcome="failed", container_id=CONTAINER_ID,
        ),
    )
    monkeypatch.setattr(
        coordinator.docker_runtime,
        "inspect_container",
        lambda *_args, **_kwargs: docker_runtime.RuntimeResult(
            operation="inspect", outcome="indeterminate", container_id=CONTAINER_ID,
        ),
    )

    document, _ = coordinator.deploy_project(
        database, PROJECT_ID, "6af4a61fa05c38e44da51b56", 8080, "start-nonzero-unknown"
    )

    assert document["status"] == "unknown"
    assert document["container_id"] == CONTAINER_ID


def test_readiness_failure_keeps_active_unknown_reservation(monkeypatch):
    database = _deployment_database()
    _mock_docker_start(monkeypatch)
    monkeypatch.setattr(coordinator, "_check_readiness", lambda _port, _path: False)

    document, _replay = coordinator.deploy_project(
        database, PROJECT_ID, "6af4a61fa05c38e44da51b56", 8080, "request-failed", health_path="/health"
    )

    assert document["status"] == "unknown"
    assert document["health_status"] == "failed"
    assert document["container_id"] == CONTAINER_ID
    assert document["allocated_port"] == 49152
    assert document["error"]["code"] == "readiness_check_failed"


def test_idempotency_replay_requires_same_health_path_and_never_recreates(monkeypatch):
    database = _deployment_database()
    _mock_docker_start(monkeypatch)
    readiness = Mock(return_value=True)
    monkeypatch.setattr(coordinator, "_check_readiness", readiness)
    build_id = "6af4a61fa05c38e44da51b56"

    original, replay = coordinator.deploy_project(
        database, PROJECT_ID, build_id, 8080, "same-key", health_path="/health"
    )
    repeated, is_replay = coordinator.deploy_project(
        database, PROJECT_ID, build_id, 8080, "same-key", health_path="/health"
    )

    assert replay is False
    assert is_replay is True
    assert repeated == original
    assert len(database.deployments.records) == 1
    readiness.assert_called_once()


def test_idempotency_conflict_does_not_mutate_or_recreate(monkeypatch):
    database = _deployment_database()
    _mock_docker_start(monkeypatch)
    monkeypatch.setattr(coordinator, "_check_readiness", lambda _port, _path: True)

    original, _ = coordinator.deploy_project(
        database, PROJECT_ID, "6af4a61fa05c38e44da51b56", 8080, "same-key", health_path="/health"
    )
    before = deepcopy(original)
    with pytest.raises(coordinator.DeploymentConflictError) as error:
        coordinator.deploy_project(
            database, PROJECT_ID, "6af4a61fa05c38e44da51b56", 8080, "same-key", health_path="/ready"
        )

    assert error.value.code == "idempotency_conflict"
    assert database.deployments.records[original["_id"]] == before
    assert len(database.deployments.records) == 1


@pytest.mark.parametrize("changed", [
    {"container_port": 8081},
    {"image_build_id": ObjectId("6af4a61fa05c38e44da51b59")},
])
def test_idempotency_replay_conflicts_on_other_build_parameters(changed):
    build_id = ObjectId("6af4a61fa05c38e44da51b56")
    existing = {
        "_id": DEPLOYMENT_ID,
        "project_id": PROJECT_ID,
        "image_build_id": build_id,
        "container_port": 8080,
        "health_path": "/",
    }
    database = SimpleNamespace(
        deployments=SimpleNamespace(
            find_one=lambda _query: existing,
        )
    )
    request_build = {"_id": changed.get("image_build_id", build_id)}
    request_port = changed.get("container_port", 8080)

    with pytest.raises(coordinator.DeploymentConflictError) as error:
        coordinator._reserve_deployment(
            database, PROJECT_ID, request_build, request_port, "existing-key", "/"
        )
    assert error.value.code == "idempotency_conflict"


@pytest.mark.parametrize("readiness_result, expected_status", [(True, "running"), (False, "unknown")])
def test_restart_success_requires_application_readiness(monkeypatch, readiness_result, expected_status):
    database = _deployment_database()
    record = {
        "_id": DEPLOYMENT_ID,
        "project_id": PROJECT_ID,
        "status": "stopped",
        "attempt_id": ATTEMPT_ID,
        "container_id": CONTAINER_ID,
        "container_name": f"deploysphere-{DEPLOYMENT_ID}",
        "container_port": 8080,
        "health_path": "/health",
        "created_at": NOW,
        "updated_at": NOW,
    }
    database.deployments.records[DEPLOYMENT_ID] = deepcopy(record)
    monkeypatch.setattr(coordinator.docker_runtime, "restart_container", lambda **_kwargs: _running_result("restart"))
    readiness = Mock(return_value=readiness_result)
    monkeypatch.setattr(coordinator, "_check_readiness", readiness)

    result = coordinator.restart_deployment(database, PROJECT_ID, DEPLOYMENT_ID)

    assert result["status"] == expected_status
    assert result["health_status"] == ("ready" if readiness_result else "failed")
    readiness.assert_called_once_with(49152, "/health")
    assert "checking_ready" in database.deployments.transitions


@pytest.mark.parametrize("readiness_result, expected_status", [(True, "running"), (False, "unknown")])
def test_nonzero_restart_inspected_running_container_checks_readiness(
    monkeypatch, readiness_result, expected_status
):
    database = _deployment_database()
    database.deployments.records[DEPLOYMENT_ID] = {
        "_id": DEPLOYMENT_ID,
        "project_id": PROJECT_ID,
        "status": "stopped",
        "attempt_id": ATTEMPT_ID,
        "container_id": CONTAINER_ID,
        "container_name": f"deploysphere-{DEPLOYMENT_ID}",
        "container_port": 8080,
        "health_path": "/health",
        "created_at": NOW,
        "updated_at": NOW,
    }
    monkeypatch.setattr(
        coordinator.docker_runtime,
        "restart_container",
        lambda **_kwargs: docker_runtime.RuntimeResult(
            operation="restart", outcome="failed", container_id=CONTAINER_ID,
            error=docker_runtime.RuntimeError("docker_command_failed", "safe"),
        ),
    )
    monkeypatch.setattr(
        coordinator.docker_runtime,
        "inspect_container",
        lambda _container_id, _project_id, deployment_id, **_kwargs: _running_result(
            "inspect", deployment_id
        ),
    )
    readiness = Mock(return_value=readiness_result)
    monkeypatch.setattr(coordinator, "_check_readiness", readiness)

    result = coordinator.restart_deployment(database, PROJECT_ID, DEPLOYMENT_ID)

    assert result["status"] == expected_status
    assert result["health_status"] == ("ready" if readiness_result else "failed")
    readiness.assert_called_once_with(49152, "/health")


@pytest.mark.parametrize(
    ("changed_field", "replacement"),
    [
        ("container_id", "a" * 64),
        ("container_name", "deploysphere-another-deployment"),
        ("project_id", ObjectId("6af466ba7f1e6d2f280a5178")),
        ("attempt_id", "b" * 32),
    ],
)
def test_restart_final_cas_rejects_changed_deployment_identity(
    monkeypatch, changed_field, replacement
):
    database = _deployment_database()
    original = {
        "_id": DEPLOYMENT_ID,
        "project_id": PROJECT_ID,
        "status": "stopped",
        "attempt_id": ATTEMPT_ID,
        "container_id": CONTAINER_ID,
        "container_name": f"deploysphere-{DEPLOYMENT_ID}",
        "container_port": 8080,
        "health_path": "/health",
        "created_at": NOW,
        "updated_at": NOW,
    }
    database.deployments.records[DEPLOYMENT_ID] = deepcopy(original)
    monkeypatch.setattr(
        coordinator.docker_runtime,
        "restart_container",
        lambda **_kwargs: docker_runtime.RuntimeResult(
            operation="restart",
            outcome="failed",
            container_id=CONTAINER_ID,
            error=docker_runtime.RuntimeError("docker_command_failed", "safe"),
        ),
    )
    monkeypatch.setattr(
        coordinator.docker_runtime,
        "inspect_container",
        lambda *_args, **_kwargs: docker_runtime.RuntimeResult(
            operation="inspect",
            outcome="succeeded",
            container_id=CONTAINER_ID,
            container_name=f"deploysphere-{DEPLOYMENT_ID}",
            state="exited",
            owned=True,
        ),
    )

    collection = database.deployments
    original_update = collection.find_one_and_update
    attempted_filter = {}
    changed_snapshot = {}

    def change_identity_before_final_cas(query, update, *, return_document):
        if query.get("status") == "restarting":
            attempted_filter.update(deepcopy(query))
            collection.records[DEPLOYMENT_ID][changed_field] = replacement
            changed_snapshot.update(deepcopy(collection.records[DEPLOYMENT_ID]))
        return original_update(query, update, return_document=return_document)

    monkeypatch.setattr(collection, "find_one_and_update", change_identity_before_final_cas)

    with pytest.raises(coordinator.DeploymentConflictError):
        coordinator.restart_deployment(database, PROJECT_ID, DEPLOYMENT_ID)

    assert attempted_filter["project_id"] == PROJECT_ID
    assert attempted_filter["container_id"] == CONTAINER_ID
    assert attempted_filter["container_name"] == f"deploysphere-{DEPLOYMENT_ID}"
    assert attempted_filter["attempt_id"] == ATTEMPT_ID
    assert collection.records[DEPLOYMENT_ID] == changed_snapshot
    assert collection.records[DEPLOYMENT_ID]["status"] == "restarting"


def _unknown_record(**overrides):
    record = {
        "_id": DEPLOYMENT_ID,
        "project_id": PROJECT_ID,
        "status": "unknown",
        "container_id": CONTAINER_ID,
        "container_name": f"deploysphere-{DEPLOYMENT_ID}",
        "attempt_id": ATTEMPT_ID,
    }
    record.update(overrides)
    return record


class _DeploymentCollection:
    def __init__(self, record):
        self.record = deepcopy(record)
        self.last_filter = None

    def find_one(self, query):
        if query.get("_id") == self.record["_id"] and query.get("project_id") == self.record["project_id"]:
            return deepcopy(self.record)
        return None

    def find_one_and_update(self, query, update, *, return_document):
        self.last_filter = query
        assert return_document == coordinator.ReturnDocument.AFTER
        if not _matches(self.record, query):
            return None
        self.record.update(deepcopy(update["$set"]))
        return deepcopy(self.record)


def _inspection(*, outcome="succeeded", state="exited", owned=True, container_id=CONTAINER_ID, name=None, error=None):
    return docker_runtime.RuntimeResult(
        operation="inspect",
        outcome=outcome,
        container_id=container_id,
        container_name=name or f"deploysphere-{DEPLOYMENT_ID}",
        state=state,
        owned=owned,
        error=error,
    )


def test_reconcile_releases_only_after_owned_stopped_inspection(monkeypatch):
    deployments = _DeploymentCollection(_unknown_record())
    database = SimpleNamespace(deployments=deployments)
    inspect = Mock(return_value=_inspection())
    monkeypatch.setattr(coordinator.docker_runtime, "inspect_container", inspect)
    monkeypatch.setattr(coordinator, "_now", lambda: NOW)

    result = coordinator.reconcile_unknown_deployment(database, PROJECT_ID, DEPLOYMENT_ID)

    assert result["status"] == "failed"
    assert deployments.last_filter == {
        "_id": DEPLOYMENT_ID,
        "project_id": PROJECT_ID,
        "status": "checking_ready",
        "provider": {"$exists": False},
        "container_id": CONTAINER_ID,
        "container_name": f"deploysphere-{DEPLOYMENT_ID}",
        "attempt_id": ATTEMPT_ID,
    }
    inspect.assert_called_once_with(CONTAINER_ID, PROJECT_ID, DEPLOYMENT_ID, timeout_seconds=docker_runtime.DEFAULT_COMMAND_TIMEOUT_SECONDS)


@pytest.mark.parametrize("inspection", [
    _inspection(state="running"),
    _inspection(owned=False),
    _inspection(name="deploysphere-other"),
    _inspection(container_id="a" * 64),
    _inspection(outcome="indeterminate", state=None, owned=None),
    _inspection(outcome="failed", state=None, owned=None, error=docker_runtime.RuntimeError("docker_unavailable", "safe")),
])
def test_reconcile_keeps_reservation_when_stopped_state_is_unconfirmed(monkeypatch, inspection):
    deployments = _DeploymentCollection(_unknown_record())
    monkeypatch.setattr(coordinator.docker_runtime, "inspect_container", Mock(return_value=inspection))

    result = coordinator.reconcile_unknown_deployment(
        SimpleNamespace(deployments=deployments), PROJECT_ID, DEPLOYMENT_ID
    )

    assert result["status"] == "unknown"
    assert deployments.record["status"] == "unknown"
    assert deployments.last_filter["status"] == "checking_ready"


def test_reconcile_can_release_exact_container_id_confirmed_missing(monkeypatch):
    deployments = _DeploymentCollection(_unknown_record())
    missing = _inspection(
        outcome="failed", state=None, owned=None,
        error=docker_runtime.RuntimeError("container_not_found", "Docker did not find the requested container."),
    )
    monkeypatch.setattr(coordinator.docker_runtime, "inspect_container", Mock(return_value=missing))

    result = coordinator.reconcile_unknown_deployment(SimpleNamespace(deployments=deployments), PROJECT_ID, DEPLOYMENT_ID)

    assert result["status"] == "failed"


def test_stale_checking_ready_exited_container_is_reconciled(monkeypatch):
    stale = NOW - timedelta(seconds=coordinator.CHECKING_READY_RECOVERY_SECONDS + 1)
    deployments = _DeploymentCollection(
        _unknown_record(status="checking_ready", updated_at=stale)
    )
    monkeypatch.setattr(coordinator, "_now", lambda: NOW)
    monkeypatch.setattr(
        coordinator.docker_runtime,
        "inspect_container",
        Mock(return_value=_inspection(state="exited")),
    )

    result = coordinator.reconcile_unknown_deployment(
        SimpleNamespace(deployments=deployments), PROJECT_ID, DEPLOYMENT_ID
    )

    assert result["status"] == "failed"
    assert deployments.record["status"] == "failed"
    assert deployments.last_filter["status"] == "checking_ready"
    assert deployments.last_filter["container_id"] == CONTAINER_ID


def test_stale_checking_ready_exact_container_missing_is_reconciled(monkeypatch):
    stale = NOW - timedelta(seconds=coordinator.CHECKING_READY_RECOVERY_SECONDS + 1)
    deployments = _DeploymentCollection(
        _unknown_record(status="checking_ready", updated_at=stale)
    )
    missing = _inspection(
        outcome="failed",
        state=None,
        owned=None,
        error=docker_runtime.RuntimeError("container_not_found", "safe"),
    )
    monkeypatch.setattr(coordinator, "_now", lambda: NOW)
    monkeypatch.setattr(
        coordinator.docker_runtime, "inspect_container", Mock(return_value=missing)
    )

    result = coordinator.reconcile_unknown_deployment(
        SimpleNamespace(deployments=deployments), PROJECT_ID, DEPLOYMENT_ID
    )

    assert result["status"] == "failed"
    assert deployments.record["container_id"] == CONTAINER_ID


def test_ambiguous_recovery_can_be_retried_safely(monkeypatch):
    stale = NOW - timedelta(seconds=coordinator.CHECKING_READY_RECOVERY_SECONDS + 1)
    deployments = _DeploymentCollection(
        _unknown_record(status="checking_ready", updated_at=stale)
    )
    ambiguous = _inspection(outcome="indeterminate", state=None, owned=None)
    exited = _inspection(state="exited")
    inspect = Mock(side_effect=[ambiguous, exited])
    monkeypatch.setattr(coordinator, "_now", lambda: NOW)
    monkeypatch.setattr(coordinator.docker_runtime, "inspect_container", inspect)
    database = SimpleNamespace(deployments=deployments)

    first = coordinator.reconcile_unknown_deployment(database, PROJECT_ID, DEPLOYMENT_ID)
    assert first["status"] == "unknown"
    assert deployments.record["status"] == "unknown"

    second = coordinator.reconcile_unknown_deployment(database, PROJECT_ID, DEPLOYMENT_ID)

    assert second["status"] == "failed"
    assert deployments.record["status"] == "failed"
    assert inspect.call_count == 2


def test_reconcile_rejects_inconsistent_stored_deterministic_name(monkeypatch):
    deployments = _DeploymentCollection(_unknown_record(container_name="deploysphere-wrong"))
    inspect = Mock()
    monkeypatch.setattr(coordinator.docker_runtime, "inspect_container", inspect)

    with pytest.raises(coordinator.DeploymentConflictError):
        coordinator.reconcile_unknown_deployment(SimpleNamespace(deployments=deployments), PROJECT_ID, DEPLOYMENT_ID)
    inspect.assert_not_called()


def test_reconcile_refuses_record_that_is_no_longer_unknown(monkeypatch):
    deployments = _DeploymentCollection(_unknown_record(status="running"))
    inspect = Mock()
    monkeypatch.setattr(coordinator.docker_runtime, "inspect_container", inspect)

    with pytest.raises(coordinator.DeploymentConflictError):
        coordinator.reconcile_unknown_deployment(SimpleNamespace(deployments=deployments), PROJECT_ID, DEPLOYMENT_ID)
    inspect.assert_not_called()


def test_reconcile_compare_and_set_rejects_concurrent_status_change(monkeypatch):
    deployments = _DeploymentCollection(_unknown_record())
    original_update = deployments.find_one_and_update

    def concurrent_change(query, update, *, return_document):
        deployments.record["status"] = "running"
        return original_update(query, update, return_document=return_document)

    deployments.find_one_and_update = concurrent_change
    monkeypatch.setattr(coordinator.docker_runtime, "inspect_container", Mock(return_value=_inspection()))

    with pytest.raises(coordinator.DeploymentConflictError):
        coordinator.reconcile_unknown_deployment(SimpleNamespace(deployments=deployments), PROJECT_ID, DEPLOYMENT_ID)
    assert deployments.record["status"] == "running"

