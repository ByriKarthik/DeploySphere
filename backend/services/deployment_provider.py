"""Runtime-neutral deployment contracts and the current Docker adapter."""

from dataclasses import dataclass
import ipaddress
import os
import re
from typing import Callable, Literal, Protocol

from bson import ObjectId

from backend.services import docker_runtime


@dataclass(frozen=True)
class ProviderError:
    """Safe, provider-neutral error details."""

    code: str
    message: str


@dataclass(frozen=True)
class DeploymentResourceIdentity:
    """Identity of a provider-managed workload resource."""

    provider: str
    resource_id: str
    name: str
    scope: str | None = None

    def is_valid(self) -> bool:
        return (
            isinstance(self.provider, str)
            and bool(re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", self.provider))
            and isinstance(self.resource_id, str)
            and 1 <= len(self.resource_id) <= 256
            and isinstance(self.name, str)
            and 1 <= len(self.name) <= 253
            and (
                self.scope is None
                or (isinstance(self.scope, str) and 1 <= len(self.scope) <= 253)
            )
        )


@dataclass(frozen=True)
class ApplicationProxyTarget:
    """Validated network destination selected by a deployment provider."""

    host: str
    port: int
    scheme: str = "http"

    def is_valid(self) -> bool:
        if (
            not isinstance(self.host, str)
            or not self.host
            or any(character in self.host for character in "/\\?#@ \t\r\n")
            or isinstance(self.port, bool)
            or not isinstance(self.port, int)
            or not 1 <= self.port <= 65535
            or not isinstance(self.scheme, str)
            or self.scheme not in {"http", "https"}
        ):
            return False
        try:
            ipaddress.ip_address(self.host)
            return True
        except ValueError:
            return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", self.host))


@dataclass(frozen=True)
class ReadinessResult:
    """Outcome of one provider readiness attempt."""

    ready: bool
    error: ProviderError | None = None


@dataclass(frozen=True)
class DeploymentInspection:
    """Provider-neutral result for deploy, lifecycle and inspection operations."""

    outcome: Literal["succeeded", "failed", "indeterminate"]
    resource: DeploymentResourceIdentity | None = None
    state: str | None = None
    identity_verified: bool | None = None
    application_port: int | None = None
    proxy_target: ApplicationProxyTarget | None = None
    proxy_target_verified: bool = False
    error: ProviderError | None = None


class DeploymentProvider(Protocol):
    """Runtime operations used by deployment coordination and application proxying."""

    @property
    def name(self) -> str: ...

    def deploy(self, image_reference: str, project_id: ObjectId, deployment_id: ObjectId,
               application_port: int, timeout_seconds: int) -> DeploymentInspection: ...

    def start(self, resource: DeploymentResourceIdentity, project_id: ObjectId,
              deployment_id: ObjectId, timeout_seconds: int) -> DeploymentInspection: ...

    def inspect(self, resource: DeploymentResourceIdentity, project_id: ObjectId,
                deployment_id: ObjectId, timeout_seconds: int) -> DeploymentInspection: ...

    def inspect_for_startup(self, resource: DeploymentResourceIdentity | None,
                            project_id: ObjectId, deployment_id: ObjectId,
                            application_port: int | None, allocated_port: int | None,
                            deployment_url: str | None) -> DeploymentInspection: ...

    def readiness(self, allocated_port: int, health_path: str, *, resource: DeploymentResourceIdentity | None = None,
                  project_id: ObjectId | None = None, deployment_id: ObjectId | None = None,
                  application_port: int | None = None,
                  fallback: Callable[[int, str], bool]) -> ReadinessResult: ...

    def readiness_requires_resource(self) -> bool: ...

    def stop(self, resource: DeploymentResourceIdentity, project_id: ObjectId,
             deployment_id: ObjectId, timeout_seconds: int) -> DeploymentInspection: ...

    def restart(self, resource: DeploymentResourceIdentity, project_id: ObjectId,
                deployment_id: ObjectId, timeout_seconds: int) -> DeploymentInspection: ...

    def resolve_proxy_target(self, resource: DeploymentResourceIdentity, project_id: ObjectId,
                             deployment_id: ObjectId, application_port: int,
                             allocated_port: int) -> ApplicationProxyTarget | None: ...


def _provider_error(error: object | None) -> ProviderError | None:
    if error is None:
        return None
    code = getattr(error, "code", None)
    message = getattr(error, "message", None)
    if isinstance(code, str) and isinstance(message, str):
        return ProviderError(code=code, message=message)
    return ProviderError("runtime_error", "The deployment provider operation failed safely.")


def _docker_resource(container_id: str | None, container_name: str | None) -> DeploymentResourceIdentity | None:
    if not isinstance(container_id, str) or not isinstance(container_name, str):
        return None
    return DeploymentResourceIdentity("docker", container_id, container_name)


def _from_docker_result(
    result: docker_runtime.RuntimeResult,
    deployment_id: ObjectId | None = None,
) -> DeploymentInspection:
    container_name = result.container_name
    if container_name is None and result.container_id is not None and deployment_id is not None:
        container_name = f"deploysphere-{deployment_id}"
    resource = _docker_resource(result.container_id, container_name)
    proxy_target = None
    if isinstance(result.allocated_port, int) and not isinstance(result.allocated_port, bool):
        candidate = ApplicationProxyTarget("127.0.0.1", result.allocated_port)
        if candidate.is_valid():
            proxy_target = candidate
    return DeploymentInspection(
        outcome=result.outcome,
        resource=resource,
        state=result.state,
        identity_verified=result.owned,
        application_port=result.container_port,
        proxy_target=proxy_target,
        proxy_target_verified=proxy_target is not None,
        error=_provider_error(result.error),
    )


class DockerDeploymentProvider:
    """Translate the existing Docker runtime into provider-neutral results."""

    name = "docker"

    @staticmethod
    def _container_id(resource: DeploymentResourceIdentity) -> str | None:
        if (
            not resource.is_valid()
            or resource.provider != "docker"
            or not docker_runtime.CONTAINER_ID_PATTERN.fullmatch(resource.resource_id)
        ):
            return None
        return resource.resource_id

    def deploy(self, image_reference: str, project_id: ObjectId, deployment_id: ObjectId,
               application_port: int, timeout_seconds: int) -> DeploymentInspection:
        result = docker_runtime.create_container(
            image_tag=image_reference, project_id=project_id, deployment_id=deployment_id,
            container_port=application_port, timeout_seconds=timeout_seconds,
        )
        return _from_docker_result(result, deployment_id)

    def start(self, resource: DeploymentResourceIdentity, project_id: ObjectId,
              deployment_id: ObjectId, timeout_seconds: int) -> DeploymentInspection:
        container_id = self._container_id(resource)
        if container_id is None:
            return DeploymentInspection("failed", resource=resource, identity_verified=False,
                                        error=ProviderError("invalid_resource_identity", "The Docker resource identity is invalid."))
        return _from_docker_result(docker_runtime.start_container(
            container_id=container_id, project_id=project_id, deployment_id=deployment_id,
            timeout_seconds=timeout_seconds,
        ), deployment_id)

    def inspect(self, resource: DeploymentResourceIdentity, project_id: ObjectId,
                deployment_id: ObjectId, timeout_seconds: int) -> DeploymentInspection:
        container_id = self._container_id(resource)
        if container_id is None:
            return DeploymentInspection("failed", resource=resource, identity_verified=False,
                                        error=ProviderError("invalid_resource_identity", "The Docker resource identity is invalid."))
        return _from_docker_result(docker_runtime.inspect_container(
            container_id, project_id, deployment_id, timeout_seconds=timeout_seconds
        ), deployment_id)

    def inspect_for_startup(self, resource: DeploymentResourceIdentity | None,
                            project_id: ObjectId, deployment_id: ObjectId,
                            application_port: int | None, allocated_port: int | None,
                            deployment_url: str | None) -> DeploymentInspection:
        if resource is not None and self._container_id(resource) is None:
            return DeploymentInspection(
                "failed", resource=resource, identity_verified=False,
                error=ProviderError("invalid_resource_identity", "The Docker resource identity is invalid."),
            )
        resource_id = resource.resource_id if resource and resource.provider == self.name else None
        resource_name = resource.name if resource else f"deploysphere-{deployment_id}"
        result = docker_runtime.inspect_container_for_startup(
            container_id=resource_id, container_name=resource_name,
            project_id=project_id, deployment_id=deployment_id,
        )
        if result.error is not None or result.observation is None:
            return DeploymentInspection(
                "failed", resource=resource,
                error=_provider_error(result.error) or ProviderError("inspection_inconclusive", "Docker returned no observation."),
            )

        observation = result.observation
        identity_matches = (
            observation.identity_verified
            and observation.container_name == resource_name
            and (resource is None or observation.container_id == resource.resource_id)
        )
        expected_key = f"{application_port}/tcp"
        configured = observation.port_bindings.get(expected_key) if isinstance(observation.port_bindings, dict) else None
        configured_ok = (
            isinstance(configured, list) and len(configured) == 1
            and configured[0].get("HostIp") == "127.0.0.1"
            and configured[0].get("HostPort") == ""
        )
        network = observation.network_ports.get(expected_key) if isinstance(observation.network_ports, dict) else None
        target = None
        if isinstance(network, list) and len(network) == 1 and isinstance(network[0], dict):
            binding = network[0]
            host_port = binding.get("HostPort")
            if (
                binding.get("HostIp") == "127.0.0.1"
                and isinstance(host_port, str)
                and host_port.isascii()
                and host_port.isdigit()
                and len(host_port) <= 5
            ):
                candidate = ApplicationProxyTarget("127.0.0.1", int(host_port))
                if candidate.is_valid():
                    target = candidate
        url_matches = bool(
            target and target.port == allocated_port
            and deployment_url == f"http://127.0.0.1:{allocated_port}"
        )
        return DeploymentInspection(
            outcome="succeeded" if identity_matches else "failed",
            resource=_docker_resource(observation.container_id, observation.container_name),
            state=observation.state,
            identity_verified=identity_matches,
            application_port=application_port,
            proxy_target=target,
            proxy_target_verified=configured_ok and url_matches,
            error=None if identity_matches else ProviderError("identity_mismatch", "Docker identity or ownership labels did not match."),
        )

    def readiness(self, allocated_port: int, health_path: str, *, resource: DeploymentResourceIdentity | None = None,
                  project_id: ObjectId | None = None, deployment_id: ObjectId | None = None,
                  application_port: int | None = None,
                  fallback: Callable[[int, str], bool]) -> ReadinessResult:
        probe_image = os.getenv(docker_runtime.READINESS_PROBE_IMAGE_ENV)
        container_id = self._container_id(resource) if resource is not None else None
        if probe_image and container_id and project_id and deployment_id and application_port:
            ready = docker_runtime.probe_container_readiness(
                container_id, project_id, deployment_id, application_port, health_path
            )
        else:
            ready = fallback(allocated_port, health_path)
        return ReadinessResult(ready=ready)

    def readiness_requires_resource(self) -> bool:
        return bool(os.getenv(docker_runtime.READINESS_PROBE_IMAGE_ENV))

    def stop(self, resource: DeploymentResourceIdentity, project_id: ObjectId,
             deployment_id: ObjectId, timeout_seconds: int) -> DeploymentInspection:
        container_id = self._container_id(resource)
        if container_id is None:
            return DeploymentInspection("failed", resource=resource, identity_verified=False,
                                        error=ProviderError("invalid_resource_identity", "The Docker resource identity is invalid."))
        return _from_docker_result(docker_runtime.stop_container(
            container_id=container_id, project_id=project_id, deployment_id=deployment_id,
            timeout_seconds=timeout_seconds,
        ), deployment_id)

    def restart(self, resource: DeploymentResourceIdentity, project_id: ObjectId,
                deployment_id: ObjectId, timeout_seconds: int) -> DeploymentInspection:
        container_id = self._container_id(resource)
        if container_id is None:
            return DeploymentInspection("failed", resource=resource, identity_verified=False,
                                        error=ProviderError("invalid_resource_identity", "The Docker resource identity is invalid."))
        return _from_docker_result(docker_runtime.restart_container(
            container_id=container_id, project_id=project_id, deployment_id=deployment_id,
            timeout_seconds=timeout_seconds,
        ), deployment_id)

    def resolve_proxy_target(self, resource: DeploymentResourceIdentity, project_id: ObjectId,
                             deployment_id: ObjectId, application_port: int,
                             allocated_port: int) -> ApplicationProxyTarget | None:
        container_id = self._container_id(resource)
        if container_id is None:
            return None
        result = docker_runtime.verify_deploysphere_ownership(
            container_id, project_id, deployment_id
        )
        if (
            result.outcome != "succeeded" or result.owned is not True
            or result.container_id != resource.resource_id
            or result.container_name != resource.name
            or result.state != "running"
            or result.container_port != application_port
            or result.allocated_port != allocated_port
        ):
            return None
        target = ApplicationProxyTarget("127.0.0.1", result.allocated_port)
        return target if target.is_valid() else None


PROVIDER_REGISTRY: dict[str, DeploymentProvider] = {
    "docker": DockerDeploymentProvider(),
}


def get_provider(provider_name: str = "docker") -> DeploymentProvider:
    """Select a registered provider explicitly; legacy callers default to Docker."""
    if not isinstance(provider_name, str):
        raise ValueError("Unsupported deployment provider.")
    if provider_name == "kubernetes" and provider_name not in PROVIDER_REGISTRY:
        # Import here to keep Kubernetes SDK loading lazy and avoid a module cycle:
        # the adapter uses the shared result structures defined above.
        from backend.services.kubernetes_deployment_provider import KubernetesDeploymentProvider

        PROVIDER_REGISTRY[provider_name] = KubernetesDeploymentProvider()
    if provider_name not in PROVIDER_REGISTRY:
        raise ValueError("Unsupported deployment provider.")
    return PROVIDER_REGISTRY[provider_name]
