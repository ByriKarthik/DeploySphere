"""Kubernetes adapter for DeploySphere's provider-neutral lifecycle contract."""

from datetime import datetime, timezone
from http.client import HTTPConnection
import ipaddress
import os
from pathlib import Path
import re
from threading import Lock
import time
from typing import Callable

from bson import ObjectId

from backend.services.deployment_provider import (
    ApplicationProxyTarget,
    DeploymentInspection,
    DeploymentResourceIdentity,
    ProviderError,
    ReadinessResult,
)


PROVIDER_NAME = "kubernetes"
DEFAULT_NAMESPACE = "deploysphere"
DEFAULT_IMAGE_PULL_SECRET = "deploysphere-ecr"
MANAGED_LABEL = "deploysphere.io/managed-by"
PROJECT_LABEL = "deploysphere.io/project-id"
DEPLOYMENT_LABEL = "deploysphere.io/deployment-id"
MANAGED_VALUE = "deploysphere"
NODE_PORT_MIN = 30000
NODE_PORT_MAX = 32767
ECR_DIGEST_PATTERN = re.compile(
    r"^[0-9]{12}\.dkr\.ecr\.[a-z0-9-]+\.amazonaws\.com(?:\.cn)?/"
    r"[a-z0-9]+(?:[._/-][a-z0-9]+)*@sha256:[a-f0-9]{64}$"
)
DNS_LABEL_PATTERN = re.compile(r"^[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?$")
HEALTH_PATH_PATTERN = re.compile(r"^/(?!/)[^\\\s\r\n\x00-\x1f\x7f#]{0,254}$")


class _KubernetesFailure(Exception):
    def __init__(self, code: str, message: str, *, outcome: str = "failed"):
        super().__init__(message)
        self.code = code
        self.message = message
        self.outcome = outcome


def _field(value, name: str, default=None):
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


def _api_status(error: Exception) -> int | None:
    status = getattr(error, "status", None)
    return status if isinstance(status, int) else None


def _api_failure(error: Exception, action: str) -> _KubernetesFailure:
    status = _api_status(error)
    if status in {401, 403}:
        return _KubernetesFailure(
            "kubernetes_access_denied",
            f"The configured Kubernetes identity is not permitted to {action}.",
        )
    if status == 404:
        return _KubernetesFailure(
            "kubernetes_resource_not_found",
            f"The Kubernetes resource required to {action} was not found.",
        )
    if status is None or status >= 500:
        return _KubernetesFailure(
            "kubernetes_api_unavailable",
            f"The Kubernetes API could not confirm the operation to {action}.",
            outcome="indeterminate",
        )
    return _KubernetesFailure(
        "kubernetes_api_error",
        f"The Kubernetes API rejected the operation to {action}.",
    )


def _labels(project_id: ObjectId, deployment_id: ObjectId) -> dict[str, str]:
    return {
        MANAGED_LABEL: MANAGED_VALUE,
        PROJECT_LABEL: str(project_id),
        DEPLOYMENT_LABEL: str(deployment_id),
    }


def _is_owned(resource, namespace: str, name: str, labels: dict[str, str]) -> bool:
    metadata = _field(resource, "metadata")
    actual_labels = _field(metadata, "labels", {})
    return (
        _field(metadata, "name") == name
        and _field(metadata, "namespace", namespace) == namespace
        and isinstance(actual_labels, dict)
        and all(actual_labels.get(key) == value for key, value in labels.items())
    )


def _valid_node_port(port) -> bool:
    return (
        isinstance(port, int)
        and not isinstance(port, bool)
        and NODE_PORT_MIN <= port <= NODE_PORT_MAX
    )


class KubernetesDeploymentProvider:
    """Manage one DeploySphere Deployment and NodePort Service per deployment."""

    name = PROVIDER_NAME
    available = True

    def __init__(
        self,
        *,
        client_loader: Callable | None = None,
        http_probe: Callable[[str, int, str, int], bool] | None = None,
        environ=None,
    ):
        self._client_loader = client_loader
        self._http_probe = http_probe or self._probe_http
        self._environ = environ
        self._client_lock = Lock()
        self._client_signature = None
        self._client_pair = None
        self._api_client = None

    def _env(self, key: str, default: str = "") -> str:
        source = os.environ if self._environ is None else self._environ
        return source.get(key, default).strip()

    def _settings(self, *, require_node_ip: bool = True) -> tuple[str, str, str, str]:
        kubeconfig = self._env("DEPLOYSPHERE_KUBECONFIG")
        if not kubeconfig:
            raise _KubernetesFailure(
                "kubernetes_configuration_missing",
                "Set DEPLOYSPHERE_KUBECONFIG to a restricted Kubernetes kubeconfig file.",
            )
        if not Path(kubeconfig).is_file():
            raise _KubernetesFailure(
                "kubernetes_configuration_missing",
                "The configured restricted Kubernetes kubeconfig file is unavailable.",
            )

        namespace = self._env("DEPLOYSPHERE_KUBERNETES_NAMESPACE", DEFAULT_NAMESPACE)
        if not DNS_LABEL_PATTERN.fullmatch(namespace):
            raise _KubernetesFailure(
                "kubernetes_configuration_invalid",
                "DEPLOYSPHERE_KUBERNETES_NAMESPACE must be a DNS label.",
            )

        image_pull_secret = self._env(
            "DEPLOYSPHERE_KUBERNETES_IMAGE_PULL_SECRET", DEFAULT_IMAGE_PULL_SECRET
        )
        if not DNS_LABEL_PATTERN.fullmatch(image_pull_secret):
            raise _KubernetesFailure(
                "kubernetes_configuration_invalid",
                "The configured Kubernetes image pull secret name is invalid.",
            )

        node_ip = self._env("DEPLOYSPHERE_KUBERNETES_NODE_IP")
        if require_node_ip:
            try:
                address = ipaddress.ip_address(node_ip)
            except ValueError as error:
                raise _KubernetesFailure(
                    "kubernetes_configuration_missing",
                    "Set DEPLOYSPHERE_KUBERNETES_NODE_IP to the workload node's private IP.",
                ) from error
            if (
                not isinstance(address, ipaddress.IPv4Address)
                or not address.is_private
                or address.is_loopback
                or address.is_link_local
            ):
                raise _KubernetesFailure(
                    "kubernetes_configuration_invalid",
                    "The Kubernetes workload address must be a private IPv4 address.",
                )
        return kubeconfig, namespace, image_pull_secret, node_ip

    def _client_apis(self, kubeconfig: str):
        if self._client_loader is not None:
            return self._client_loader(kubeconfig)

        try:
            stat = Path(kubeconfig).stat()
            signature = (stat.st_mtime_ns, stat.st_size)
        except OSError as error:
            raise _KubernetesFailure(
                "kubernetes_configuration_missing",
                "The configured restricted Kubernetes kubeconfig file is unavailable.",
            ) from error
        with self._client_lock:
            if self._client_pair is not None and self._client_signature == signature:
                return self._client_pair
            if self._api_client is not None:
                self._api_client.close()
        try:
            from kubernetes import client, config
        except ImportError as error:
            raise _KubernetesFailure(
                "kubernetes_sdk_unavailable",
                "Install the official Kubernetes Python client to use this provider.",
            ) from error

        try:
            api_client = config.new_client_from_config(
                config_file=kubeconfig,
                persist_config=False,
            )
        except Exception as error:
            raise _KubernetesFailure(
                "kubernetes_configuration_invalid",
                "The restricted Kubernetes kubeconfig could not be loaded.",
            ) from error

        if not getattr(api_client.configuration, "verify_ssl", True):
            api_client.close()
            raise _KubernetesFailure(
                "kubernetes_tls_verification_disabled",
                "The Kubernetes kubeconfig must verify the API server certificate.",
            )
        pair = (client.AppsV1Api(api_client), client.CoreV1Api(api_client))
        with self._client_lock:
            self._client_signature = signature
            self._client_pair = pair
            self._api_client = api_client
        return pair

    @staticmethod
    def _identity(namespace: str, deployment_id: ObjectId) -> DeploymentResourceIdentity:
        name = f"deploysphere-{deployment_id}"
        return DeploymentResourceIdentity(
            provider=PROVIDER_NAME,
            resource_id=f"{namespace}/{name}",
            name=name,
            scope=namespace,
        )

    def _validate_identity(
        self,
        resource: DeploymentResourceIdentity,
        namespace: str,
        deployment_id: ObjectId,
    ) -> bool:
        expected = self._identity(namespace, deployment_id)
        return resource.is_valid() and resource == expected

    @staticmethod
    def _target(node_ip: str, service, application_port: int) -> ApplicationProxyTarget | None:
        spec = _field(service, "spec")
        if _field(spec, "type") != "NodePort":
            return None
        ports = _field(spec, "ports", [])
        if not isinstance(ports, list) or len(ports) != 1:
            return None
        service_port = ports[0]
        node_port = _field(service_port, "node_port", _field(service_port, "nodePort"))
        service_value = _field(service_port, "port")
        target_port = _field(service_port, "target_port", _field(service_port, "targetPort"))
        if (
            not _valid_node_port(node_port)
            or service_value != application_port
            or target_port != application_port
        ):
            return None
        return ApplicationProxyTarget(node_ip, node_port)

    @staticmethod
    def _state(deployment) -> str:
        spec = _field(deployment, "spec")
        status = _field(deployment, "status")
        desired = _field(spec, "replicas", 0) or 0
        ready = _field(status, "available_replicas", 0) or 0
        replicas = _field(status, "replicas", 0) or 0
        generation = _field(_field(deployment, "metadata"), "generation", 0) or 0
        observed = _field(status, "observed_generation", 0) or 0
        if desired == 0 and replicas == 0 and ready == 0:
            return "stopped"
        if desired >= 1 and ready >= desired and observed >= generation:
            return "running"
        return "starting"

    def _read_resources(
        self,
        apps,
        core,
        resource: DeploymentResourceIdentity,
        project_id: ObjectId,
        deployment_id: ObjectId,
        timeout_seconds: int,
    ):
        namespace = resource.scope
        labels = _labels(project_id, deployment_id)
        if (
            not isinstance(namespace, str)
            or not self._validate_identity(resource, namespace, deployment_id)
        ):
            raise _KubernetesFailure(
                "invalid_resource_identity",
                "The Kubernetes resource identity does not match this deployment.",
            )
        try:
            deployment = apps.read_namespaced_deployment(
                name=resource.name,
                namespace=namespace,
                _request_timeout=timeout_seconds,
            )
            service = core.read_namespaced_service(
                name=resource.name,
                namespace=namespace,
                _request_timeout=timeout_seconds,
            )
        except Exception as error:
            raise _api_failure(error, "inspect the deployment") from error

        if not _is_owned(deployment, namespace, resource.name, labels):
            raise _KubernetesFailure(
                "identity_mismatch",
                "The Kubernetes Deployment is not owned by this DeploySphere deployment.",
            )
        if not _is_owned(service, namespace, resource.name, labels):
            raise _KubernetesFailure(
                "identity_mismatch",
                "The Kubernetes Service is not owned by this DeploySphere deployment.",
            )

        deployment_spec = _field(deployment, "spec")
        selector = _field(deployment_spec, "selector")
        deployment_selector = _field(
            selector,
            "match_labels",
            _field(selector, "matchLabels"),
        )
        service_selector = _field(_field(service, "spec"), "selector")
        if deployment_selector != labels or service_selector != labels:
            raise _KubernetesFailure(
                "identity_mismatch",
                "The Kubernetes Deployment or Service selector does not match its ownership labels.",
            )

        template_metadata = _field(_field(deployment_spec, "template"), "metadata")
        pod_template_labels = _field(template_metadata, "labels", {})
        if not isinstance(pod_template_labels, dict) or pod_template_labels != labels:
            raise _KubernetesFailure(
                "identity_mismatch",
                "The Kubernetes pod template ownership labels do not match.",
            )
        return deployment, service

    def _inspection(
        self,
        deployment,
        service,
        resource: DeploymentResourceIdentity,
        node_ip: str,
        application_port: int,
        *,
        allocated_port: int | None = None,
        deployment_url: str | None = None,
    ) -> DeploymentInspection:
        target = self._target(node_ip, service, application_port)
        if target is None:
            return DeploymentInspection(
                outcome="failed",
                resource=resource,
                state=self._state(deployment),
                identity_verified=True,
                application_port=application_port,
                error=ProviderError(
                    "invalid_node_port",
                    "The Kubernetes Service does not have a valid DeploySphere NodePort mapping.",
                ),
            )
        state = self._state(deployment)
        target_verified = (
            state != "running"
            or (
                target.port == allocated_port
                and deployment_url == f"http://{target.host}:{target.port}"
                if allocated_port is not None or deployment_url is not None
                else True
            )
        )
        return DeploymentInspection(
            outcome="succeeded",
            resource=resource,
            state=state,
            identity_verified=True,
            application_port=application_port,
            proxy_target=target if state == "running" else None,
            proxy_target_verified=target_verified,
        )

    @staticmethod
    def _failed(
        error: _KubernetesFailure,
        resource: DeploymentResourceIdentity | None = None,
        *,
        identity_verified: bool | None = False,
    ) -> DeploymentInspection:
        return DeploymentInspection(
            outcome=error.outcome,
            resource=resource,
            identity_verified=identity_verified,
            error=ProviderError(error.code, error.message),
        )

    def deploy(
        self,
        image_reference: str,
        project_id: ObjectId,
        deployment_id: ObjectId,
        application_port: int,
        timeout_seconds: int,
    ) -> DeploymentInspection:
        resource = None
        try:
            if not isinstance(image_reference, str) or not ECR_DIGEST_PATTERN.fullmatch(image_reference):
                raise _KubernetesFailure(
                    "invalid_image_reference",
                    "Kubernetes deployments require an immutable ECR image digest reference.",
                )
            if (
                isinstance(application_port, bool)
                or not isinstance(application_port, int)
                or not 1 <= application_port <= 65535
            ):
                raise _KubernetesFailure("invalid_application_port", "The application port is invalid.")
            kubeconfig, namespace, image_pull_secret, node_ip = self._settings()
            resource = self._identity(namespace, deployment_id)
            labels = _labels(project_id, deployment_id)
            selector = {key: labels[key] for key in (MANAGED_LABEL, PROJECT_LABEL, DEPLOYMENT_LABEL)}
            apps, core = self._client_apis(kubeconfig)

            service_body = {
                "apiVersion": "v1",
                "kind": "Service",
                "metadata": {"name": resource.name, "labels": labels},
                "spec": {
                    "type": "NodePort",
                    "selector": selector,
                    "ports": [{
                        "name": "http",
                        "protocol": "TCP",
                        "port": application_port,
                        "targetPort": application_port,
                    }],
                },
            }
            try:
                service = core.create_namespaced_service(
                    namespace=namespace, body=service_body,
                    _request_timeout=timeout_seconds,
                )
            except Exception as error:
                if _api_status(error) != 409:
                    raise _api_failure(
                        error, f"create the Service in namespace {namespace}"
                    ) from error
                service = core.read_namespaced_service(
                    name=resource.name, namespace=namespace,
                    _request_timeout=timeout_seconds,
                )
                if not _is_owned(service, namespace, resource.name, labels):
                    raise _KubernetesFailure(
                        "identity_mismatch", "A same-name Kubernetes Service is not owned by this deployment."
                    )
                if self._target(node_ip, service, application_port) is None:
                    raise _KubernetesFailure(
                        "resource_conflict", "The existing DeploySphere Service has incompatible ports."
                    )

            deployment_body = {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "metadata": {"name": resource.name, "labels": labels},
                "spec": {
                    "replicas": 0,
                    "selector": {"matchLabels": selector},
                    "template": {
                        "metadata": {"labels": labels},
                        "spec": {
                            "imagePullSecrets": [{"name": image_pull_secret}],
                            # User workloads must not inherit Kubernetes API credentials.
                            "automountServiceAccountToken": False,
                            "securityContext": {
                                "runAsNonRoot": True,
                                "seccompProfile": {"type": "RuntimeDefault"},
                            },
                            "containers": [{
                                "name": "application",
                                "image": image_reference,
                                "imagePullPolicy": "IfNotPresent",
                                "ports": [{"name": "http", "containerPort": application_port, "protocol": "TCP"}],
                                "securityContext": {
                                    "allowPrivilegeEscalation": False,
                                    "capabilities": {"drop": ["ALL"]},
                                    "seccompProfile": {"type": "RuntimeDefault"},
                                },
                            }],
                        },
                    },
                },
            }
            try:
                deployment = apps.create_namespaced_deployment(
                    namespace=namespace, body=deployment_body,
                    _request_timeout=timeout_seconds,
                )
            except Exception as error:
                if _api_status(error) != 409:
                    raise _api_failure(error, "create the Deployment") from error
                deployment = apps.read_namespaced_deployment(
                    name=resource.name, namespace=namespace,
                    _request_timeout=timeout_seconds,
                )
                if not _is_owned(deployment, namespace, resource.name, labels):
                    raise _KubernetesFailure(
                        "identity_mismatch", "A same-name Kubernetes Deployment is not owned by this deployment."
                    )
                spec = _field(deployment, "spec")
                containers = _field(_field(_field(spec, "template"), "spec"), "containers", [])
                if (
                    not isinstance(containers, list)
                    or len(containers) != 1
                    or _field(containers[0], "image") != image_reference
                    or _field(_field(containers[0], "ports", [{}])[0], "container_port",
                                  _field(_field(containers[0], "ports", [{}])[0], "containerPort")) != application_port
                ):
                    raise _KubernetesFailure(
                        "resource_conflict", "The existing DeploySphere Deployment has incompatible image or port settings."
                    )

            inspection = self._inspection(deployment, service, resource, node_ip, application_port)
            if inspection.outcome != "succeeded":
                return inspection
            return inspection
        except _KubernetesFailure as error:
            return self._failed(error, resource)
        except Exception as error:
            failure = _api_failure(error, "create the deployment")
            return self._failed(failure, resource, identity_verified=None)

    def _inspect_with_clients(
        self,
        resource: DeploymentResourceIdentity,
        project_id: ObjectId,
        deployment_id: ObjectId,
        timeout_seconds: int,
        *,
        allocated_port: int | None = None,
        deployment_url: str | None = None,
    ) -> DeploymentInspection:
        try:
            _kubeconfig, namespace, _pull_secret, node_ip = self._settings()
            apps, core = self._client_apis(_kubeconfig)
            deployment, service = self._read_resources(
                apps, core, resource, project_id, deployment_id, timeout_seconds
            )
            container_port = _field(
                _field(_field(_field(deployment, "spec"), "template"), "spec"),
                "containers", [{}],
            )[0]
            application_port = _field(
                _field(container_port, "ports", [{}])[0],
                "container_port",
                _field(_field(container_port, "ports", [{}])[0], "containerPort"),
            )
            if (
                isinstance(application_port, bool)
                or not isinstance(application_port, int)
                or not 1 <= application_port <= 65535
            ):
                raise _KubernetesFailure(
                    "invalid_application_port", "The stored Kubernetes application port is invalid."
                )
            return self._inspection(
                deployment, service, resource, node_ip, application_port,
                allocated_port=allocated_port, deployment_url=deployment_url,
            )
        except _KubernetesFailure as error:
            return self._failed(error, resource)
        except Exception as error:
            return self._failed(_api_failure(error, "inspect the deployment"), resource,
                                identity_verified=None)

    def inspect(
        self,
        resource: DeploymentResourceIdentity,
        project_id: ObjectId,
        deployment_id: ObjectId,
        timeout_seconds: int,
    ) -> DeploymentInspection:
        return self._inspect_with_clients(resource, project_id, deployment_id, timeout_seconds)

    def inspect_for_startup(
        self,
        resource: DeploymentResourceIdentity | None,
        project_id: ObjectId,
        deployment_id: ObjectId,
        application_port: int | None,
        allocated_port: int | None,
        deployment_url: str | None,
    ) -> DeploymentInspection:
        try:
            _kubeconfig, namespace, _pull_secret, _node_ip = self._settings()
            if resource is None:
                resource = self._identity(namespace, deployment_id)
            result = self._inspect_with_clients(
                resource, project_id, deployment_id, 30,
                allocated_port=allocated_port, deployment_url=deployment_url,
            )
            if application_port is not None and result.application_port != application_port:
                return DeploymentInspection(
                    outcome="failed", resource=result.resource, state=result.state,
                    identity_verified=result.identity_verified,
                    application_port=result.application_port,
                    proxy_target=result.proxy_target,
                    proxy_target_verified=False,
                    error=ProviderError("identity_mismatch", "The Kubernetes application port did not match the deployment record."),
                )
            return result
        except _KubernetesFailure as error:
            return self._failed(error, resource)

    def readiness(
        self,
        allocated_port: int,
        health_path: str,
        *,
        resource: DeploymentResourceIdentity | None = None,
        project_id: ObjectId | None = None,
        deployment_id: ObjectId | None = None,
        application_port: int | None = None,
        fallback: Callable[[int, str], bool],
    ) -> ReadinessResult:
        del fallback  # Kubernetes readiness is checked against its verified Service.
        if (
            resource is None
            or project_id is None
            or deployment_id is None
            or application_port is None
            or not _valid_node_port(allocated_port)
            or not isinstance(health_path, str)
            or not HEALTH_PATH_PATTERN.fullmatch(health_path)
        ):
            return ReadinessResult(
                False,
                ProviderError("invalid_readiness_request", "The Kubernetes readiness request is incomplete or invalid."),
            )
        try:
            _kubeconfig, _namespace, _pull_secret, node_ip = self._settings()
            apps, core = self._client_apis(self._env("DEPLOYSPHERE_KUBECONFIG"))
            deployment, service = self._read_resources(
                apps, core, resource, project_id, deployment_id, 10
            )
            inspection = self._inspection(deployment, service, resource, node_ip, application_port)
            if (
                inspection.outcome != "succeeded"
                or inspection.state != "running"
                or inspection.proxy_target is None
                or inspection.proxy_target.port != allocated_port
            ):
                return ReadinessResult(
                    False,
                    inspection.error or ProviderError(
                        "kubernetes_not_ready", "The Kubernetes Deployment or Service is not ready."
                    ),
                )

            selector = ",".join(f"{key}={value}" for key, value in _labels(project_id, deployment_id).items())
            pods = core.list_namespaced_pod(
                namespace=resource.scope,
                label_selector=selector,
                _request_timeout=10,
            )
            pod_items = _field(pods, "items", [])
            if not isinstance(pod_items, list) or not any(
                _is_owned(pod, resource.scope, _field(_field(pod, "metadata"), "name", ""),
                          _labels(project_id, deployment_id))
                and any(
                    _field(condition, "type") == "Ready"
                    and str(_field(condition, "status")).lower() == "true"
                    for condition in (_field(_field(pod, "status"), "conditions", []) or [])
                )
                for pod in pod_items
            ):
                return ReadinessResult(False, ProviderError(
                    "kubernetes_pod_not_ready", "No ownership-verified application pod is Ready."
                ))

            target = inspection.proxy_target
            return ReadinessResult(self._http_probe(target.host, target.port, health_path, 3))
        except _KubernetesFailure as error:
            return ReadinessResult(False, ProviderError(error.code, error.message))
        except Exception as error:
            failure = _api_failure(error, "check application readiness")
            return ReadinessResult(False, ProviderError(failure.code, failure.message))

    @staticmethod
    def _probe_http(host: str, port: int, path: str, timeout: int) -> bool:
        connection = HTTPConnection(host, port, timeout=timeout)
        try:
            connection.request("GET", path, headers={"Connection": "close"})
            return 200 <= connection.getresponse().status < 300
        except OSError:
            return False
        finally:
            connection.close()

    def readiness_requires_resource(self) -> bool:
        return True

    def _scale(
        self,
        resource: DeploymentResourceIdentity,
        project_id: ObjectId,
        deployment_id: ObjectId,
        replicas: int,
        timeout_seconds: int,
    ) -> DeploymentInspection:
        try:
            _kubeconfig, _namespace, _pull_secret, _node_ip = self._settings()
            apps, core = self._client_apis(self._env("DEPLOYSPHERE_KUBECONFIG"))
            deployment, service = self._read_resources(
                apps, core, resource, project_id, deployment_id, timeout_seconds
            )
            try:
                apps.patch_namespaced_deployment_scale(
                    name=resource.name,
                    namespace=resource.scope,
                    body={"spec": {"replicas": replicas}},
                    _request_timeout=timeout_seconds,
                )
            except Exception as error:
                raise _api_failure(error, "scale the Deployment") from error
            return self._wait_for_state(
                apps, core, resource, project_id, deployment_id, timeout_seconds,
                desired_state="running" if replicas else "stopped",
                initial=(deployment, service),
            )
        except _KubernetesFailure as error:
            return self._failed(error, resource)
        except Exception as error:
            return self._failed(_api_failure(error, "scale the Deployment"), resource,
                                identity_verified=None)

    def _wait_for_state(
        self, apps, core, resource, project_id, deployment_id, timeout_seconds,
        *, desired_state: str, initial=None,
    ) -> DeploymentInspection:
        deadline = time.monotonic() + max(1, timeout_seconds)
        last = None
        while True:
            try:
                deployment, service = self._read_resources(
                    apps, core, resource, project_id, deployment_id,
                    max(1, min(10, int(deadline - time.monotonic()))),
                )
                last = self._inspection(
                    deployment, service, resource,
                    self._settings()[3],
                    self._application_port(deployment),
                )
                if last.error is not None:
                    return last
                if last.state == desired_state:
                    return last
            except _KubernetesFailure as error:
                return self._failed(error, resource)
            if time.monotonic() >= deadline:
                return DeploymentInspection(
                    outcome="indeterminate",
                    resource=resource,
                    state=last.state if last else None,
                    identity_verified=True if last else None,
                    application_port=last.application_port if last else None,
                    proxy_target=last.proxy_target if last else None,
                    error=ProviderError(
                        "kubernetes_rollout_timeout",
                        "Kubernetes did not confirm the requested Deployment state before timeout.",
                    ),
                )
            time.sleep(0.25)

    @staticmethod
    def _application_port(deployment) -> int:
        containers = _field(
            _field(_field(_field(deployment, "spec"), "template"), "spec"),
            "containers", [],
        )
        if not isinstance(containers, list) or len(containers) != 1:
            raise _KubernetesFailure("invalid_application_port", "The Deployment container definition is invalid.")
        ports = _field(containers[0], "ports", [])
        if not isinstance(ports, list) or len(ports) != 1:
            raise _KubernetesFailure("invalid_application_port", "The Deployment container port is invalid.")
        port = _field(ports[0], "container_port", _field(ports[0], "containerPort"))
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise _KubernetesFailure("invalid_application_port", "The Deployment container port is invalid.")
        return port

    def start(self, resource, project_id, deployment_id, timeout_seconds) -> DeploymentInspection:
        return self._scale(resource, project_id, deployment_id, 1, timeout_seconds)

    def stop(self, resource, project_id, deployment_id, timeout_seconds) -> DeploymentInspection:
        return self._scale(resource, project_id, deployment_id, 0, timeout_seconds)

    def restart(self, resource, project_id, deployment_id, timeout_seconds) -> DeploymentInspection:
        try:
            _kubeconfig, _namespace, _pull_secret, _node_ip = self._settings()
            apps, core = self._client_apis(self._env("DEPLOYSPHERE_KUBECONFIG"))
            deployment, service = self._read_resources(
                apps, core, resource, project_id, deployment_id, timeout_seconds
            )
            labels = _labels(project_id, deployment_id)
            metadata = _field(deployment, "metadata")
            actual_labels = _field(metadata, "labels", {})
            if not isinstance(actual_labels, dict) or any(actual_labels.get(k) != v for k, v in labels.items()):
                raise _KubernetesFailure("identity_mismatch", "The Deployment ownership labels do not match.")
            restarted_at = datetime.now(timezone.utc).isoformat()
            try:
                apps.patch_namespaced_deployment(
                    name=resource.name,
                    namespace=resource.scope,
                    body={"spec": {
                        "replicas": 1,
                        "template": {"metadata": {"annotations": {"deploysphere.io/restarted-at": restarted_at}}},
                    }},
                    _request_timeout=timeout_seconds,
                )
            except Exception as error:
                raise _api_failure(error, "restart the Deployment") from error
            return self._wait_for_state(
                apps, core, resource, project_id, deployment_id, timeout_seconds,
                desired_state="running", initial=(deployment, service),
            )
        except _KubernetesFailure as error:
            return self._failed(error, resource)
        except Exception as error:
            return self._failed(_api_failure(error, "restart the Deployment"), resource,
                                identity_verified=None)

    def resolve_proxy_target(
        self,
        resource: DeploymentResourceIdentity,
        project_id: ObjectId,
        deployment_id: ObjectId,
        application_port: int,
        allocated_port: int,
    ) -> ApplicationProxyTarget | None:
        result = self.inspect(resource, project_id, deployment_id, 10)
        target = result.proxy_target
        if (
            result.outcome != "succeeded"
            or result.identity_verified is not True
            or result.state != "running"
            or result.application_port != application_port
            or result.proxy_target_verified is not True
            or target is None
            or target.port != allocated_port
            or not target.is_valid()
        ):
            return None
        return target
