"""FastAPI route tests using in-memory records and mocked Docker inspection."""

import os

# Keep importing the connection module from loading a local .env during this test.
_previous_dotenv_disabled = os.environ.get("PYTHON_DOTENV_DISABLED")
os.environ["PYTHON_DOTENV_DISABLED"] = "1"

from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

from bson import ObjectId
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from backend.routers import deployments as deployment_routes
from backend.services import deployment_coordinator as coordinator
from backend.services import docker_runtime

if _previous_dotenv_disabled is None:
    os.environ.pop("PYTHON_DOTENV_DISABLED", None)
else:
    os.environ["PYTHON_DOTENV_DISABLED"] = _previous_dotenv_disabled
del _previous_dotenv_disabled


PROJECT_ID = "6af466ba7f1e6d2f280a5177"
DEPLOYMENT_ID = "6af4a61fa05c38e44da51b55"
CONTAINER_ID = "71bdb0da3226d107156414f19f2494c81afdc958e62ac61de265a183c936031f"


class _FakeDeployments:
    def __init__(self, document):
        self.document = deepcopy(document)

    def find_one(self, query):
        if self.document.get("_id") == query.get("_id") and self.document.get("project_id") == query.get("project_id"):
            return deepcopy(self.document)
        return None

    def find_one_and_update(self, query, update, *, return_document):
        del return_document
        if not _matches(self.document, query):
            return None
        self.document.update(deepcopy(update["$set"]))
        return deepcopy(self.document)


def _matches(document, query):
    for key, expected in query.items():
        value = document
        exists = True
        for part in key.split("."):
            if not isinstance(value, dict) or part not in value:
                exists = False
                value = None
                break
            value = value[part]
        if isinstance(expected, dict) and "$exists" in expected:
            if exists != expected["$exists"]:
                return False
        elif not exists or value != expected:
            return False
    return True


def _record(status="unknown"):
    return {
        "_id": ObjectId(DEPLOYMENT_ID),
        "project_id": ObjectId(PROJECT_ID),
        "status": status,
        "container_id": CONTAINER_ID,
        "container_name": f"deploysphere-{DEPLOYMENT_ID}",
        "attempt_id": "a" * 32,
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
        "health_path": "/health",
        "health_status": "failed",
    }


@pytest.fixture
def api(monkeypatch):
    document = _record()
    deployments = _FakeDeployments(document)
    database = SimpleNamespace(
        projects=SimpleNamespace(find_one=lambda query: {"_id": query["_id"]}),
        deployments=deployments,
    )
    monkeypatch.setattr(deployment_routes.connection, "database", database)
    app = FastAPI()
    app.include_router(deployment_routes.router)
    return TestClient(app), deployments


def test_reconcile_api_succeeds_after_verified_stopped_inspection(api, monkeypatch):
    client, deployments = api
    monkeypatch.setattr(
        coordinator.docker_runtime,
        "inspect_container",
        Mock(return_value=docker_runtime.RuntimeResult(
            operation="inspect", outcome="succeeded", container_id=CONTAINER_ID,
            container_name=f"deploysphere-{DEPLOYMENT_ID}", state="exited", owned=True,
        )),
    )

    response = client.post(f"/api/projects/{PROJECT_ID}/deployments/{DEPLOYMENT_ID}/reconcile")

    assert response.status_code == 200
    assert response.json()["status"] == "failed"
    assert response.json()["health_path"] == "/health"
    assert "container_id" not in response.json()
    assert deployments.document["status"] == "failed"


def test_reconcile_api_refuses_running_container_without_releasing_reservation(api, monkeypatch):
    client, deployments = api
    monkeypatch.setattr(coordinator, "_check_readiness", lambda _port, _path: False)
    monkeypatch.setattr(
        coordinator.docker_runtime,
        "inspect_container",
        Mock(return_value=docker_runtime.RuntimeResult(
            operation="inspect", outcome="succeeded", container_id=CONTAINER_ID,
            container_name=f"deploysphere-{DEPLOYMENT_ID}", state="running",
            allocated_port=49152, owned=True,
        )),
    )

    response = client.post(f"/api/projects/{PROJECT_ID}/deployments/{DEPLOYMENT_ID}/reconcile")

    assert response.status_code == 200
    assert response.json()["status"] == "unknown"
    assert deployments.document["status"] == "unknown"


def test_deploy_api_returns_readiness_fields_and_safe_conflict(monkeypatch):
    deployment = _record(status="running")
    deployment.update({"health_status": "ready", "allocated_port": 49152, "container_port": 8080})
    monkeypatch.setattr(deployment_routes, "_require_project", lambda _project_id: None)
    monkeypatch.setattr(
        coordinator,
        "deploy_project",
        lambda *_args, **_kwargs: (deployment, False),
    )
    app = FastAPI()
    app.include_router(deployment_routes.router)
    client = TestClient(app)

    response = client.post(
        f"/api/projects/{PROJECT_ID}/deployments",
        json={"image_build_id": "6af4a61fa05c38e44da51b56", "container_port": 8080, "health_path": "/health"},
        headers={"Idempotency-Key": "api-test"},
    )
    assert response.status_code == 201
    assert response.json()["health_status"] == "ready"
    assert response.json()["container_port"] == 8080
    assert response.json()["allocated_port"] == 49152
    assert "attempt_id" not in response.json()

    monkeypatch.setattr(
        coordinator,
        "deploy_project",
        Mock(side_effect=coordinator.DeploymentConflictError(
            "idempotency_conflict", "The idempotency key was already used with different deployment parameters."
        )),
    )
    conflict = client.post(
        f"/api/projects/{PROJECT_ID}/deployments",
        json={"image_build_id": "6af4a61fa05c38e44da51b56", "container_port": 8080, "health_path": "/other"},
        headers={"Idempotency-Key": "api-test"},
    )
    assert conflict.status_code == 409
    assert "different deployment parameters" in conflict.json()["detail"]
