"""Tests for the fail-closed host Nginx application authorization route."""

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from bson import ObjectId
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from backend.routers import application_proxy, deployments
from backend.services import docker_runtime


DEPLOYMENT_ID = "6af4a61fa05c38e44da51b55"
PROJECT_ID = ObjectId("6af466ba7f1e6d2f280a5177")
CONTAINER_ID = "71bdb0da3226d107156414f19f2494c81afdc958e62ac61de265a183c936031f"


def _record(**overrides):
    result = {
        "_id": ObjectId(DEPLOYMENT_ID),
        "project_id": PROJECT_ID,
        "status": "running",
        "health_status": "ready",
        "container_id": CONTAINER_ID,
        "container_name": f"deploysphere-{DEPLOYMENT_ID}",
        "container_port": 8080,
        "allocated_port": 49152,
        "deployment_url": "http://127.0.0.1:49152",
        "created_at": datetime.now(timezone.utc),
    }
    result.update(overrides)
    return result


class _Deployments:
    def __init__(self, record):
        self.record = record

    def find_one(self, query):
        return self.record if self.record and self.record["_id"] == query["_id"] else None


@pytest.fixture
def client(monkeypatch):
    records = _Deployments(_record())
    database = SimpleNamespace(deployments=records)
    monkeypatch.setattr(application_proxy.connection, "database", database)
    app = FastAPI()
    app.include_router(application_proxy.router)
    app.include_router(deployments.router)
    return TestClient(app), records


def _verified_result(**overrides):
    values = {
        "operation": "inspect",
        "outcome": "succeeded",
        "container_id": CONTAINER_ID,
        "container_name": f"deploysphere-{DEPLOYMENT_ID}",
        "container_port": 8080,
        "allocated_port": 49152,
        "state": "running",
        "owned": True,
    }
    values.update(overrides)
    return docker_runtime.RuntimeResult(**values)


def test_authorized_running_deployment_returns_only_verified_numeric_port(client, monkeypatch):
    http, _records = client
    inspect = Mock(return_value=_verified_result())
    monkeypatch.setattr(application_proxy.docker_runtime, "verify_deploysphere_ownership", inspect)

    response = http.get(f"/api/internal/application-proxy/authorize/{DEPLOYMENT_ID}")

    assert response.status_code == 204
    assert response.headers["x-deploysphere-host"] == "127.0.0.1"
    assert response.headers["x-deploysphere-port"] == "49152"
    assert set(response.headers["x-deploysphere-port"]).issubset(set("0123456789"))
    inspect.assert_called_once_with(CONTAINER_ID, PROJECT_ID, ObjectId(DEPLOYMENT_ID))


class _KubernetesProxyProvider:
    name = "kubernetes"

    def __init__(self, target):
        self.target = target
        self.resolve_proxy_target = Mock(return_value=target)


def _kubernetes_record(**overrides):
    record = _record(
        provider="kubernetes",
        resource={
            "id": f"deploysphere/deploysphere-{DEPLOYMENT_ID}",
            "name": f"deploysphere-{DEPLOYMENT_ID}",
            "scope": "deploysphere",
        },
        allocated_port=30080,
        deployment_url="http://10.20.2.20:30080",
    )
    record.update(overrides)
    return record


def test_kubernetes_authorization_returns_configured_private_ip_and_nodeport(client, monkeypatch):
    http, records = client
    records.record = _kubernetes_record()
    provider = _KubernetesProxyProvider(
        application_proxy.deployment_provider.ApplicationProxyTarget("10.20.2.20", 30080)
    )
    monkeypatch.setitem(application_proxy.deployment_provider.PROVIDER_REGISTRY, "kubernetes", provider)
    monkeypatch.setenv("DEPLOYSPHERE_KUBERNETES_NODE_IP", "10.20.2.20")

    response = http.get(f"/api/internal/application-proxy/authorize/{DEPLOYMENT_ID}")

    assert response.status_code == 204
    assert response.headers["x-deploysphere-host"] == "10.20.2.20"
    assert response.headers["x-deploysphere-port"] == "30080"
    provider.resolve_proxy_target.assert_called_once()


def test_kubernetes_authorization_rejects_missing_node_ip(client, monkeypatch):
    http, records = client
    records.record = _kubernetes_record()
    provider = _KubernetesProxyProvider(
        application_proxy.deployment_provider.ApplicationProxyTarget("10.20.2.20", 30080)
    )
    monkeypatch.setitem(application_proxy.deployment_provider.PROVIDER_REGISTRY, "kubernetes", provider)
    monkeypatch.delenv("DEPLOYSPHERE_KUBERNETES_NODE_IP", raising=False)

    response = http.get(f"/api/internal/application-proxy/authorize/{DEPLOYMENT_ID}")

    assert response.status_code == 403
    assert "x-deploysphere-host" not in response.headers
    assert "x-deploysphere-port" not in response.headers


@pytest.mark.parametrize(
    "target, configured_ip",
    [
        ("10.20.2.21", "10.20.2.20"),
        ("10.20.2.20", ""),
    ],
)
def test_kubernetes_authorization_rejects_unexpected_or_unconfigured_ip(
    client, monkeypatch, target, configured_ip
):
    http, records = client
    records.record = _kubernetes_record()
    provider = _KubernetesProxyProvider(
        application_proxy.deployment_provider.ApplicationProxyTarget(target, 30080)
    )
    monkeypatch.setitem(application_proxy.deployment_provider.PROVIDER_REGISTRY, "kubernetes", provider)
    monkeypatch.setenv("DEPLOYSPHERE_KUBERNETES_NODE_IP", configured_ip)

    response = http.get(f"/api/internal/application-proxy/authorize/{DEPLOYMENT_ID}")

    assert response.status_code == 403
    assert "x-deploysphere-host" not in response.headers


@pytest.mark.parametrize("node_port", [29999, 32768, 80])
def test_kubernetes_authorization_rejects_ports_outside_nodeport_range(client, monkeypatch, node_port):
    http, records = client
    records.record = _kubernetes_record(allocated_port=node_port)
    provider = _KubernetesProxyProvider(
        application_proxy.deployment_provider.ApplicationProxyTarget("10.20.2.20", node_port)
    )
    monkeypatch.setitem(application_proxy.deployment_provider.PROVIDER_REGISTRY, "kubernetes", provider)
    monkeypatch.setenv("DEPLOYSPHERE_KUBERNETES_NODE_IP", "10.20.2.20")

    response = http.get(f"/api/internal/application-proxy/authorize/{DEPLOYMENT_ID}")

    assert response.status_code == 403
    assert "x-deploysphere-port" not in response.headers


def test_kubernetes_provider_refusal_for_unowned_service_denies_authorization(client, monkeypatch):
    http, records = client
    records.record = _kubernetes_record()
    provider = _KubernetesProxyProvider(None)
    monkeypatch.setitem(application_proxy.deployment_provider.PROVIDER_REGISTRY, "kubernetes", provider)
    monkeypatch.setenv("DEPLOYSPHERE_KUBERNETES_NODE_IP", "10.20.2.20")

    response = http.get(f"/api/internal/application-proxy/authorize/{DEPLOYMENT_ID}")

    assert response.status_code == 403
    assert "x-deploysphere-host" not in response.headers
    provider.resolve_proxy_target.assert_called_once()


def test_unknown_provider_is_denied(client):
    http, records = client
    records.record = _kubernetes_record(provider="unknown")

    response = http.get(f"/api/internal/application-proxy/authorize/{DEPLOYMENT_ID}")

    assert response.status_code == 403


def test_client_routing_headers_do_not_change_authorized_target(client, monkeypatch):
    http, records = client
    records.record = _kubernetes_record()
    provider = _KubernetesProxyProvider(
        application_proxy.deployment_provider.ApplicationProxyTarget("10.20.2.20", 30080)
    )
    monkeypatch.setitem(application_proxy.deployment_provider.PROVIDER_REGISTRY, "kubernetes", provider)
    monkeypatch.setenv("DEPLOYSPHERE_KUBERNETES_NODE_IP", "10.20.2.20")

    response = http.get(
        f"/api/internal/application-proxy/authorize/{DEPLOYMENT_ID}",
        headers={"X-DeploySphere-Host": "169.254.169.254", "X-DeploySphere-Port": "80"},
    )

    assert response.status_code == 204
    assert response.headers["x-deploysphere-host"] == "10.20.2.20"
    assert response.headers["x-deploysphere-port"] == "30080"


@pytest.mark.parametrize("deployment_id", ["bad", "6af4a61fa05c38e44da51b5z"])
def test_invalid_deployment_id_is_denied_without_docker_inspection(client, monkeypatch, deployment_id):
    http, _records = client
    inspect = Mock()
    monkeypatch.setattr(application_proxy.docker_runtime, "verify_deploysphere_ownership", inspect)

    response = http.get(f"/api/internal/application-proxy/authorize/{deployment_id}")

    assert response.status_code == 403
    assert "x-deploysphere-port" not in response.headers
    inspect.assert_not_called()


def test_unknown_deployment_is_denied(client, monkeypatch):
    http, records = client
    records.record = None
    inspect = Mock()
    monkeypatch.setattr(application_proxy.docker_runtime, "verify_deploysphere_ownership", inspect)

    response = http.get(f"/api/internal/application-proxy/authorize/{DEPLOYMENT_ID}")

    assert response.status_code == 403
    inspect.assert_not_called()


@pytest.mark.parametrize(
    "overrides",
    [
        {"status": "stopped"},
        {"health_status": "failed"},
        {"container_id": "a" * 64},
        {"container_name": "other-container"},
        {"container_port": 9000},
        {"allocated_port": 9000},
    ],
)
def test_database_state_or_identity_mismatch_is_denied(client, monkeypatch, overrides):
    http, records = client
    records.record = _record(**overrides)
    inspect = Mock(return_value=_verified_result())
    monkeypatch.setattr(application_proxy.docker_runtime, "verify_deploysphere_ownership", inspect)

    response = http.get(f"/api/internal/application-proxy/authorize/{DEPLOYMENT_ID}")

    assert response.status_code == 403
    assert "x-deploysphere-port" not in response.headers
    if overrides.keys() & {"status", "health_status", "container_name"}:
        inspect.assert_not_called()


@pytest.mark.parametrize(
    "runtime_result",
    [
        _verified_result(outcome="failed"),
        _verified_result(owned=False),
        _verified_result(container_id="a" * 64),
        _verified_result(container_name="wrong-name"),
        _verified_result(state="exited"),
        _verified_result(container_port=9000),
        _verified_result(allocated_port=9000),
    ],
)
def test_docker_inspection_mismatch_is_denied(client, monkeypatch, runtime_result):
    http, _records = client
    monkeypatch.setattr(
        application_proxy.docker_runtime,
        "verify_deploysphere_ownership",
        Mock(return_value=runtime_result),
    )

    response = http.get(f"/api/internal/application-proxy/authorize/{DEPLOYMENT_ID}")

    assert response.status_code == 403
    assert "x-deploysphere-port" not in response.headers


def test_non_loopback_or_unavailable_docker_port_mapping_is_denied(client, monkeypatch):
    http, _records = client
    failure = _verified_result(
        outcome="failed",
        owned=None,
        allocated_port=None,
        error=docker_runtime.RuntimeError(
            "invalid_port_binding", "The runtime host binding is not loopback."
        ),
    )
    monkeypatch.setattr(
        application_proxy.docker_runtime,
        "verify_deploysphere_ownership",
        Mock(return_value=failure),
    )

    response = http.get(f"/api/internal/application-proxy/authorize/{DEPLOYMENT_ID}")

    assert response.status_code == 403
    assert "x-deploysphere-port" not in response.headers


def test_external_url_uses_only_configured_public_base(monkeypatch):
    monkeypatch.setenv("DEPLOYSPHERE_PUBLIC_BASE_URL", "https://deploy.example.test/")
    assert application_proxy.configured_application_url(DEPLOYMENT_ID) == (
        f"https://deploy.example.test/apps/{DEPLOYMENT_ID}/"
    )
    monkeypatch.delenv("DEPLOYSPHERE_PUBLIC_BASE_URL")
    assert application_proxy.configured_application_url(DEPLOYMENT_ID) is None
    monkeypatch.setenv("DEPLOYSPHERE_PUBLIC_BASE_URL", "https://user:pass@deploy.example.test")
    assert application_proxy.configured_application_url(DEPLOYMENT_ID) is None
    monkeypatch.setenv("DEPLOYSPHERE_PUBLIC_BASE_URL", "https://deploy.example.test/path")
    assert application_proxy.configured_application_url(DEPLOYMENT_ID) is None


def test_api_keeps_internal_lifecycle_url_and_adds_external_url(client, monkeypatch):
    _http, records = client
    monkeypatch.setenv("DEPLOYSPHERE_PUBLIC_BASE_URL", "http://demo.example.test")
    response = deployments._format_deployment(records.record)
    assert response.deployment_url == "http://127.0.0.1:49152"
    assert response.application_url == f"http://demo.example.test/apps/{DEPLOYMENT_ID}/"


def test_nginx_proxy_uses_auth_port_and_preserves_path_query_and_websockets():
    config = (Path(__file__).parents[1] / "nginx" / "deploysphere.conf").read_text()
    assert "auth_request /_deploysphere_auth;" in config
    assert "auth_request_set $deploysphere_host $upstream_http_x_deploysphere_host;" in config
    assert "auth_request_set $deploysphere_port $upstream_http_x_deploysphere_port;" in config
    assert "proxy_pass http://$deploysphere_host:$deploysphere_port$deployment_app_uri$is_args$args;" in config
    assert "$is_args$args" in config
    assert "map $uri $deployment_app_uri" in config
    assert "proxy_set_header Upgrade $http_upgrade;" in config
    assert "proxy_set_header Connection $connection_upgrade;" in config
    assert "location ^~ /api/internal/application-proxy/" in config
    assert "proxy_set_header Host deploysphere-app;" in config
    assert 'proxy_set_header X-DeploySphere-Host "";' in config
    assert 'proxy_set_header X-DeploySphere-Port "";' in config
    assert "proxy_pass http://127.0.0.1:8001/api/internal/application-proxy/authorize/$auth_deployment_id;" in config
    assert "127.0.0.1:8001" in config
    assert "proxy_pass http://$host" not in config
