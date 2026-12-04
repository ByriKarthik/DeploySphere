"""Provider selection and neutral persistence tests using in-memory fakes only."""

from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

from bson import ObjectId
from fastapi import Response
import pytest

from backend.database.initialize import COLLECTION_VALIDATORS, NEW_DEPLOYMENT_REQUIRED_FIELDS
from backend.routers import application_proxy, deployments as deployment_routes
from backend.routers.deployments import DeploymentCreate
from backend.services import deployment_coordinator as coordinator
from backend.services import deployment_inspector, deployment_provider


PROJECT_ID = ObjectId("6af466ba7f1e6d2f280a5177")
BUILD_ID = ObjectId("6af4a61fa05c38e44da51b56")
DEPLOYMENT_ID = ObjectId("6af4a61fa05c38e44da51b55")
RESOURCE = deployment_provider.DeploymentResourceIdentity(
    "kubernetes", "namespace/deployment/service", f"deploysphere-{DEPLOYMENT_ID}", "namespace"
)
IMAGE = "deploysphere/build:" + "a" * 32
IMAGE_ID = "sha256:" + "b" * 64
ECR_REFERENCE = "123456789012.dkr.ecr.ap-southeast-2.amazonaws.com/deploysphere@" + IMAGE_ID
NOW = datetime.now(timezone.utc)


class FakeCollection:
    def __init__(self, record=None):
        self.record = deepcopy(record)

    def find_one(self, query, projection=None):
        if self.record is None or not _matches(self.record, query):
            return None
        return deepcopy(self.record)

    def insert_one(self, record):
        self.record = deepcopy(record)
        return SimpleNamespace(inserted_id=record["_id"])

    def find_one_and_update(self, query, update, *, return_document):
        del return_document
        if self.record is None:
            return None
        if not _matches(self.record, query):
            return None
        self.record.update(deepcopy(update.get("$set", {})))
        for key in update.get("$unset", {}):
            self.record.pop(key, None)
        return deepcopy(self.record)


def _nested_value(document, path):
    value = document
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            return False, None
        value = value[part]
    return True, value


def _matches(document, query):
    for key, expected in query.items():
        if key == "$or":
            if not any(_matches(document, alternative) for alternative in expected):
                return False
            continue
        exists, actual = _nested_value(document, key)
        if isinstance(expected, dict):
            if "$exists" in expected and exists != expected["$exists"]:
                return False
            if "$in" in expected and actual not in expected["$in"]:
                return False
            if not set(expected).intersection({"$exists", "$in"}) and actual != expected:
                return False
        elif not exists or actual != expected:
            return False
    return True


class FakeProvider:
    name = "kubernetes"
    available = True

    def __init__(self):
        self.deploy = Mock(return_value=deployment_provider.DeploymentInspection(
            "succeeded", RESOURCE, "created", True, application_port=8080
        ))
        self.start = Mock(return_value=deployment_provider.DeploymentInspection(
            "succeeded", RESOURCE, "running", True, application_port=8080,
            proxy_target=deployment_provider.ApplicationProxyTarget("10.20.2.20", 30080),
            proxy_target_verified=True,
        ))
        self.inspect = Mock(return_value=deployment_provider.DeploymentInspection(
            "succeeded", RESOURCE, "running", True, application_port=8080,
            proxy_target=deployment_provider.ApplicationProxyTarget("10.20.2.20", 30080),
            proxy_target_verified=True,
        ))
        self.inspect_for_startup = Mock(return_value=self.inspect.return_value)
        self.stop = Mock(return_value=deployment_provider.DeploymentInspection(
            "succeeded", RESOURCE, "stopped", True, application_port=8080
        ))
        self.restart = Mock(return_value=self.start.return_value)
        self.readiness = Mock(return_value=deployment_provider.ReadinessResult(True))
        self.resolve_proxy_target = Mock(return_value=None)

    def readiness_requires_resource(self):
        return True


def _provider_record(status="running", **extra):
    value = {
        "_id": DEPLOYMENT_ID,
        "project_id": PROJECT_ID,
        "provider": "kubernetes",
        "resource": {"id": RESOURCE.resource_id, "name": RESOURCE.name, "scope": RESOURCE.scope},
        "container_port": 8080,
        "allocated_port": 30080,
        "deployment_url": "http://10.20.2.20:30080",
        "image_reference": "123456789012.dkr.ecr.ap-southeast-2.amazonaws.com/apps@sha256:" + "b" * 64,
        "attempt_id": "c" * 32,
        "status": status,
        "health_path": "/health",
        "health_status": "unknown",
        "created_at": NOW,
        "updated_at": NOW,
    }
    value.update(extra)
    return value


def test_provider_value_validation_and_default_api_selection():
    assert DeploymentCreate(image_build_id=str(BUILD_ID), container_port=8080).provider == "docker"
    assert DeploymentCreate(
        image_build_id=str(BUILD_ID), container_port=8080, provider="kubernetes"
    ).provider == "kubernetes"
    with pytest.raises(ValueError):
        DeploymentCreate(image_build_id=str(BUILD_ID), container_port=8080, provider="unknown")
    assert not deployment_provider.DeploymentResourceIdentity(
        "kubernetes", "id", "name", scope="x" * 254
    ).is_valid()


def test_legacy_and_neutral_resource_identity_readers():
    legacy = {"_id": DEPLOYMENT_ID, "container_id": "d" * 64}
    assert coordinator._resource_identity(legacy) == deployment_provider.DeploymentResourceIdentity(
        "docker", "d" * 64, f"deploysphere-{DEPLOYMENT_ID}"
    )
    assert coordinator._provider_for_deployment(legacy).name == "docker"
    assert coordinator._resource_identity(_provider_record()) == RESOURCE


def test_neutral_docker_identity_overrides_compatibility_aliases():
    identity = deployment_provider.DeploymentResourceIdentity(
        "docker", "e" * 64, f"deploysphere-{DEPLOYMENT_ID}"
    )
    record = {
        **_provider_record(),
        "provider": "docker",
        "resource": {"id": identity.resource_id, "name": identity.name},
        "container_id": "f" * 64,
        "container_name": f"deploysphere-{DEPLOYMENT_ID}",
    }
    assert coordinator._resource_identity(record) == identity
    query = coordinator._deployment_identity_filter(record)
    assert query["resource.id"] == identity.resource_id
    assert "container_id" not in query


def test_legacy_identity_cas_requires_absent_provider_and_exact_aliases():
    record = {
        "_id": DEPLOYMENT_ID,
        "project_id": PROJECT_ID,
        "attempt_id": "c" * 32,
        "container_id": "d" * 64,
        "container_name": f"deploysphere-{DEPLOYMENT_ID}",
    }
    query = coordinator._deployment_identity_filter(record)
    assert query["provider"] == {"$exists": False}
    assert query["container_id"] == record["container_id"]
    assert query["container_name"] == record["container_name"]


def test_missing_provider_uses_legacy_docker_identity_even_if_resource_is_present():
    legacy_id = "d" * 64
    legacy_name = f"deploysphere-{DEPLOYMENT_ID}"
    record = {
        "_id": DEPLOYMENT_ID,
        "provider": None,
        "container_id": legacy_id,
        "container_name": legacy_name,
        "resource": {"id": "different", "name": "different"},
    }
    record.pop("provider")
    assert coordinator._resource_identity(record) == deployment_provider.DeploymentResourceIdentity(
        "docker", legacy_id, legacy_name
    )


def test_new_docker_reservation_keeps_legacy_fields_and_adds_neutral_fields():
    build = {
        "_id": BUILD_ID, "workspace_id": ObjectId(), "detection_id": ObjectId(),
        "image_tag": IMAGE, "image_id": IMAGE_ID,
    }
    deployments = FakeCollection()
    database = SimpleNamespace(deployments=deployments)

    record, replay = coordinator._reserve_deployment(
        database, PROJECT_ID, build, 8080, "docker-reservation-test"
    )

    assert not replay
    assert record["provider"] == "docker"
    assert record["image_reference"] == IMAGE_ID
    assert record["docker_image"] == IMAGE
    assert "container_id" not in record


def test_validator_adds_optional_neutral_fields_without_changing_old_requirements():
    schema = COLLECTION_VALIDATORS["deployments"]["$jsonSchema"]
    assert "provider" not in NEW_DEPLOYMENT_REQUIRED_FIELDS
    assert "resource" not in NEW_DEPLOYMENT_REQUIRED_FIELDS
    assert "image_reference" not in NEW_DEPLOYMENT_REQUIRED_FIELDS
    assert schema["properties"]["provider"]["enum"] == ["docker", "kubernetes"]
    assert schema["properties"]["resource"]["required"] == ["id", "name"]
    assert "container_name" not in NEW_DEPLOYMENT_REQUIRED_FIELDS


def test_resource_identity_compare_and_set_is_provider_neutral_and_rejects_stale_records():
    record = _provider_record("stopped")
    query = coordinator._deployment_identity_filter(record)
    assert query["provider"] == "kubernetes"
    assert query["resource.id"] == RESOURCE.resource_id
    assert query["resource.name"] == RESOURCE.name
    assert query["resource.scope"] == RESOURCE.scope
    deployments = FakeCollection(record)
    assert deployments.find_one_and_update(
        query, {"$set": {"status": "restarting"}},
        return_document=None,
    )["status"] == "restarting"

    stale_query = coordinator._deployment_identity_filter(record)
    stale_query["status"] = "stopped"
    assert deployments.find_one_and_update(
        stale_query, {"$set": {"status": "running"}},
        return_document=None,
    ) is None


def test_resource_identity_provider_mismatch_is_rejected():
    record = _provider_record("stopped")
    record["resource"]["id"] = "docker-container-id"
    assert coordinator._resource_identity(record) == RESOURCE.__class__(
        "kubernetes", "docker-container-id", RESOURCE.name, RESOURCE.scope
    )
    mismatch = deployment_provider.DeploymentResourceIdentity(
        "docker", "docker-container-id", RESOURCE.name, RESOURCE.scope
    )
    assert not coordinator._verified_runtime_identity(
        deployment_provider.DeploymentInspection("succeeded", mismatch, "running", True),
        PROJECT_ID, DEPLOYMENT_ID, RESOURCE,
    )


def test_kubernetes_deploy_selection_dispatches_and_persists_neutral_identity(monkeypatch):
    provider = FakeProvider()
    monkeypatch.setitem(deployment_provider.PROVIDER_REGISTRY, "kubernetes", provider)

    def fake_deploy(_image, _project_id, deployment_id, _port, _timeout):
        provider.resource = deployment_provider.DeploymentResourceIdentity(
            "kubernetes", f"ns/{deployment_id}/deployment/service",
            f"deploysphere-{deployment_id}", "namespace",
        )
        target = deployment_provider.ApplicationProxyTarget("10.20.2.20", 30080)
        provider.start.return_value = deployment_provider.DeploymentInspection(
            "succeeded", provider.resource, "running", True, 8080, target, True
        )
        return deployment_provider.DeploymentInspection(
            "succeeded", provider.resource, "created", True, application_port=8080
        )

    provider.deploy.side_effect = fake_deploy
    build = {
        "_id": BUILD_ID, "project_id": PROJECT_ID, "status": "succeeded",
        "image_tag": IMAGE, "image_id": IMAGE_ID,
        "ecr_image_reference": ECR_REFERENCE, "ecr_image_digest": IMAGE_ID,
        "workspace_id": ObjectId(), "detection_id": ObjectId(),
        "commit_hash": "deadbeef",
    }
    database = SimpleNamespace(
        projects=FakeCollection({"_id": PROJECT_ID}),
        image_builds=FakeCollection(build),
        deployments=FakeCollection(),
    )

    result, replay = coordinator.deploy_project(
        database, PROJECT_ID, BUILD_ID, 8080, "provider-test",
        provider="kubernetes", health_path="/health",
    )

    assert not replay
    assert result["provider"] == "kubernetes"
    assert result["resource"] == {
        "id": provider.resource.resource_id,
        "name": provider.resource.name,
        "scope": "namespace",
    }
    assert result["image_reference"] == ECR_REFERENCE
    assert result["resource"]["id"] == provider.resource.resource_id
    assert "container_id" not in result
    assert "container_name" not in result
    provider.deploy.assert_called_once_with(ECR_REFERENCE, PROJECT_ID, result["_id"], 8080, coordinator.DEFAULT_PROVIDER_TIMEOUT_SECONDS)
    provider.start.assert_called_once()
    provider.readiness.assert_called_once()


def test_kubernetes_provider_is_registered_without_replacing_docker_default():
    provider = deployment_provider.get_provider("kubernetes")

    assert provider.name == "kubernetes"
    assert provider.available is True
    assert deployment_provider.get_provider().name == "docker"


def test_deployment_api_forwards_requested_provider_without_database_access(monkeypatch):
    document = _provider_record("running")
    document.update({"health_status": "ready", "image_build_id": BUILD_ID})
    deploy = Mock(return_value=(document, False))
    monkeypatch.setattr(deployment_routes, "_project_object_id", lambda _value: PROJECT_ID)
    monkeypatch.setattr(deployment_routes.coordinator, "deploy_project", deploy)

    response = deployment_routes.create_project_deployment(
        str(PROJECT_ID),
        DeploymentCreate(image_build_id=str(BUILD_ID), container_port=8080, provider="kubernetes"),
        Response(),
        idempotency_key="provider-api-test",
    )

    assert response.provider == "kubernetes"
    assert deploy.call_args.kwargs["provider"] == "kubernetes"


def test_proxy_authorization_uses_provider_from_deployment_record(monkeypatch):
    provider = FakeProvider()
    provider.resolve_proxy_target.return_value = deployment_provider.ApplicationProxyTarget(
        "10.20.2.20", 30080
    )
    monkeypatch.setitem(deployment_provider.PROVIDER_REGISTRY, "kubernetes", provider)
    monkeypatch.setenv("DEPLOYSPHERE_KUBERNETES_NODE_IP", "10.20.2.20")
    record = _provider_record("running", health_status="ready")
    database = SimpleNamespace(deployments=FakeCollection(record))
    monkeypatch.setattr(application_proxy.connection, "database", database)

    assert application_proxy.verified_application_target(str(DEPLOYMENT_ID)) == (
        deployment_provider.ApplicationProxyTarget("10.20.2.20", 30080)
    )
    provider.resolve_proxy_target.assert_called_once_with(
        RESOURCE, PROJECT_ID, DEPLOYMENT_ID, 8080, 30080
    )


def test_proxy_rejects_remote_or_unavailable_provider_target(monkeypatch):
    provider = FakeProvider()
    provider.resolve_proxy_target.return_value = deployment_provider.ApplicationProxyTarget(
        "10.20.2.20", 30080
    )
    monkeypatch.setitem(deployment_provider.PROVIDER_REGISTRY, "kubernetes", provider)
    monkeypatch.setattr(
        application_proxy.connection,
        "database",
        SimpleNamespace(deployments=FakeCollection(_provider_record("running", health_status="ready"))),
    )
    assert application_proxy.verified_application_port(str(DEPLOYMENT_ID)) is None


def test_stop_restart_and_reconciliation_dispatch_using_record_provider(monkeypatch):
    provider = FakeProvider()
    monkeypatch.setitem(deployment_provider.PROVIDER_REGISTRY, "kubernetes", provider)
    deployments = FakeCollection(_provider_record("running"))
    database = SimpleNamespace(deployments=deployments)

    stopped = coordinator.stop_deployment(database, PROJECT_ID, DEPLOYMENT_ID)
    assert stopped["status"] == "stopped"
    provider.stop.assert_called_once_with(RESOURCE, PROJECT_ID, DEPLOYMENT_ID, coordinator.DEFAULT_PROVIDER_TIMEOUT_SECONDS)

    deployments.record["status"] = "stopped"
    restarted = coordinator.restart_deployment(database, PROJECT_ID, DEPLOYMENT_ID)
    assert restarted["status"] == "running"
    provider.restart.assert_called_once_with(RESOURCE, PROJECT_ID, DEPLOYMENT_ID, coordinator.DEFAULT_PROVIDER_TIMEOUT_SECONDS)

    deployments.record.update(_provider_record("unknown"))
    deployments.record["updated_at"] = NOW
    inspected = coordinator.reconcile_unknown_deployment(
        database, PROJECT_ID, DEPLOYMENT_ID
    )
    assert inspected["status"] == "running"
    assert provider.inspect.call_count == 1


def test_startup_reconciliation_selects_provider_stored_on_record(monkeypatch):
    provider = FakeProvider()
    monkeypatch.setitem(deployment_provider.PROVIDER_REGISTRY, "kubernetes", provider)
    record = _provider_record("running")

    class StartupCollection(FakeCollection):
        def find(self, query, *, projection):
            del query
            return [{key: value for key, value in record.items() if key in projection}]

    database = SimpleNamespace(deployments=StartupCollection(record))
    summary = deployment_inspector.inspect_active_deployments(database)

    provider.inspect_for_startup.assert_called_once()
    assert summary["candidate_count"] == 1
    assert summary["results"][0]["classification"] == "running_verified"
