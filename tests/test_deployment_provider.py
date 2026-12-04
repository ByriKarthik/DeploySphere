"""Provider translation tests; no Docker or MongoDB daemon is used."""

from unittest.mock import Mock

from bson import ObjectId
import pytest

from backend.services import deployment_provider, docker_runtime


PROJECT_ID = ObjectId("6af466ba7f1e6d2f280a5177")
DEPLOYMENT_ID = ObjectId("6af4a61fa05c38e44da51b55")
CONTAINER_ID = "71bdb0da3226d107156414f19f2494c81afdc958e62ac61de265a183c936031f"
RESOURCE = deployment_provider.DeploymentResourceIdentity(
    "docker", CONTAINER_ID, f"deploysphere-{DEPLOYMENT_ID}"
)


def _runtime_result(**overrides):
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


def test_neutral_identity_and_proxy_target_validate_values():
    assert RESOURCE.is_valid()
    assert not deployment_provider.DeploymentResourceIdentity("bad provider", "x", "n").is_valid()
    assert not deployment_provider.DeploymentResourceIdentity("docker", "", "n").is_valid()
    assert deployment_provider.ApplicationProxyTarget("127.0.0.1", 49152).is_valid()
    assert not deployment_provider.ApplicationProxyTarget("127.0.0.1", 70000).is_valid()
    assert not deployment_provider.ApplicationProxyTarget("http://127.0.0.1", 49152).is_valid()


def test_deploy_and_start_translate_existing_docker_results(monkeypatch):
    provider = deployment_provider.DockerDeploymentProvider()
    create = Mock(return_value=_runtime_result(operation="create", state="created", allocated_port=None))
    start = Mock(return_value=_runtime_result(operation="start"))
    monkeypatch.setattr(docker_runtime, "create_container", create)
    monkeypatch.setattr(docker_runtime, "start_container", start)

    created = provider.deploy("image:test", PROJECT_ID, DEPLOYMENT_ID, 8080, 42)
    started = provider.start(RESOURCE, PROJECT_ID, DEPLOYMENT_ID, 42)

    assert created.resource == RESOURCE
    assert created.state == "created"
    assert created.proxy_target is None
    assert started.resource == RESOURCE
    assert started.proxy_target == deployment_provider.ApplicationProxyTarget("127.0.0.1", 49152)
    create.assert_called_once_with(
        image_tag="image:test", project_id=PROJECT_ID,
        deployment_id=DEPLOYMENT_ID, container_port=8080, timeout_seconds=42,
    )
    start.assert_called_once_with(
        container_id=CONTAINER_ID, project_id=PROJECT_ID,
        deployment_id=DEPLOYMENT_ID, timeout_seconds=42,
    )


def test_invalid_resource_identity_never_reaches_docker(monkeypatch):
    provider = deployment_provider.DockerDeploymentProvider()
    start = Mock()
    monkeypatch.setattr(docker_runtime, "start_container", start)
    invalid = deployment_provider.DeploymentResourceIdentity("kubernetes", "pod-uid", "app")

    result = provider.start(invalid, PROJECT_ID, DEPLOYMENT_ID, 30)

    assert result.outcome == "failed"
    assert result.error.code == "invalid_resource_identity"
    start.assert_not_called()


def test_readiness_translates_success_and_failure(monkeypatch):
    provider = deployment_provider.DockerDeploymentProvider()
    monkeypatch.setenv(docker_runtime.READINESS_PROBE_IMAGE_ENV, "probe:local")
    probe = Mock(side_effect=[True, False])
    fallback = Mock(return_value=False)
    monkeypatch.setattr(docker_runtime, "probe_container_readiness", probe)

    success = provider.readiness(
        49152, "/ready", resource=RESOURCE, project_id=PROJECT_ID,
        deployment_id=DEPLOYMENT_ID, application_port=8080, fallback=fallback,
    )
    failure = provider.readiness(
        49152, "/ready", resource=RESOURCE, project_id=PROJECT_ID,
        deployment_id=DEPLOYMENT_ID, application_port=8080, fallback=fallback,
    )

    assert success == deployment_provider.ReadinessResult(ready=True)
    assert failure == deployment_provider.ReadinessResult(ready=False)
    assert probe.call_count == 2
    fallback.assert_not_called()


@pytest.mark.parametrize(
    "runtime_result",
    [
        _runtime_result(outcome="failed"),
        _runtime_result(owned=False),
        _runtime_result(container_name="other"),
        _runtime_result(state="exited"),
        _runtime_result(container_port=9000),
        _runtime_result(allocated_port=9000),
    ],
)
def test_proxy_target_translation_fails_closed(monkeypatch, runtime_result):
    provider = deployment_provider.DockerDeploymentProvider()
    verify = Mock(return_value=runtime_result)
    monkeypatch.setattr(docker_runtime, "verify_deploysphere_ownership", verify)

    assert provider.resolve_proxy_target(
        RESOURCE, PROJECT_ID, DEPLOYMENT_ID, 8080, 49152
    ) is None


def test_proxy_target_translation_returns_neutral_target(monkeypatch):
    provider = deployment_provider.DockerDeploymentProvider()
    verify = Mock(return_value=_runtime_result())
    monkeypatch.setattr(docker_runtime, "verify_deploysphere_ownership", verify)

    target = provider.resolve_proxy_target(RESOURCE, PROJECT_ID, DEPLOYMENT_ID, 8080, 49152)

    assert target == deployment_provider.ApplicationProxyTarget("127.0.0.1", 49152)
    assert target.is_valid()
    verify.assert_called_once_with(CONTAINER_ID, PROJECT_ID, DEPLOYMENT_ID)


def test_startup_inspection_translates_docker_observation(monkeypatch):
    provider = deployment_provider.DockerDeploymentProvider()
    observation = docker_runtime.StartupContainerObservation(
        container_id=CONTAINER_ID,
        container_name=RESOURCE.name,
        managed_label="true",
        project_id_label=str(PROJECT_ID),
        deployment_id_label=str(DEPLOYMENT_ID),
        state="running",
        network_ports={"8080/tcp": [{"HostIp": "127.0.0.1", "HostPort": "49152"}]},
        port_bindings={"8080/tcp": [{"HostIp": "127.0.0.1", "HostPort": ""}]},
        identity_verified=True,
    )
    inspect = Mock(return_value=docker_runtime.StartupContainerInspection(observation=observation))
    monkeypatch.setattr(docker_runtime, "inspect_container_for_startup", inspect)

    result = provider.inspect_for_startup(RESOURCE, PROJECT_ID, DEPLOYMENT_ID, 8080, 49152, "http://127.0.0.1:49152")

    assert result.outcome == "succeeded"
    assert result.resource == RESOURCE
    assert result.state == "running"
    assert result.identity_verified is True
    assert result.proxy_target_verified is True
    assert result.proxy_target == deployment_provider.ApplicationProxyTarget("127.0.0.1", 49152)
