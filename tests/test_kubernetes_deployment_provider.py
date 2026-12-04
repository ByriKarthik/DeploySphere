"""Kubernetes provider tests using in-memory Kubernetes API fakes."""

from copy import deepcopy
from bson import ObjectId

from backend.services.kubernetes_deployment_provider import (
    DEPLOYMENT_LABEL,
    MANAGED_LABEL,
    MANAGED_VALUE,
    NODE_PORT_MAX,
    NODE_PORT_MIN,
    PROJECT_LABEL,
    KubernetesDeploymentProvider,
)
from backend.services.deployment_provider import DeploymentResourceIdentity


PROJECT_ID = ObjectId("6af466ba7f1e6d2f280a5177")
DEPLOYMENT_ID = ObjectId("6af4a61fa05c38e44da51b55")
IMAGE = "123456789012.dkr.ecr.ap-southeast-2.amazonaws.com/deploysphere@sha256:" + "a" * 64
NAMESPACE = "deploysphere"
NODE_IP = "10.20.2.20"
NODE_PORT = 30080


class ApiError(Exception):
    def __init__(self, status):
        super().__init__(f"HTTP {status}")
        self.status = status


class FakeCoreApi:
    def __init__(self):
        self.namespaces = {NAMESPACE}
        self.services = {}
        self.pods = {}
        self.create_service_calls = 0

    def read_namespace(self, *, name, **_kwargs):
        if name not in self.namespaces:
            raise ApiError(404)
        return {"metadata": {"name": name}}

    def create_namespaced_service(self, *, namespace, body, **_kwargs):
        self.create_service_calls += 1
        if namespace not in self.namespaces:
            raise ApiError(404)
        key = (namespace, body["metadata"]["name"])
        if key in self.services:
            raise ApiError(409)
        service = deepcopy(body)
        service["metadata"]["namespace"] = namespace
        service["spec"]["ports"][0]["nodePort"] = NODE_PORT
        self.services[key] = service
        return deepcopy(service)

    def read_namespaced_service(self, *, name, namespace, **_kwargs):
        service = self.services.get((namespace, name))
        if service is None:
            raise ApiError(404)
        return deepcopy(service)

    def list_namespaced_pod(self, *, namespace, label_selector, **_kwargs):
        del label_selector
        return {"items": deepcopy(self.pods.get(namespace, []))}


class FakeAppsApi:
    def __init__(self, core):
        self.core = core
        self.deployments = {}
        self.create_deployment_calls = 0
        self.scale_calls = []
        self.restart_calls = 0

    def create_namespaced_deployment(self, *, namespace, body, **_kwargs):
        self.create_deployment_calls += 1
        key = (namespace, body["metadata"]["name"])
        if key in self.deployments:
            raise ApiError(409)
        deployment = deepcopy(body)
        deployment["metadata"]["namespace"] = namespace
        deployment["metadata"]["generation"] = 1
        deployment["status"] = {
            "replicas": 0,
            "available_replicas": 0,
            "observed_generation": 1,
        }
        self.deployments[key] = deployment
        return deepcopy(deployment)

    def read_namespaced_deployment(self, *, name, namespace, **_kwargs):
        deployment = self.deployments.get((namespace, name))
        if deployment is None:
            raise ApiError(404)
        return deepcopy(deployment)

    def patch_namespaced_deployment_scale(self, *, name, namespace, body, **_kwargs):
        deployment = self.deployments[(namespace, name)]
        replicas = body["spec"]["replicas"]
        deployment["spec"]["replicas"] = replicas
        deployment["status"]["replicas"] = replicas
        deployment["status"]["available_replicas"] = replicas
        deployment["status"]["observed_generation"] = deployment["metadata"]["generation"]
        self.scale_calls.append(replicas)
        self._set_pod_state(namespace, deployment, replicas > 0)
        return deepcopy(deployment)

    def patch_namespaced_deployment(self, *, name, namespace, body, **_kwargs):
        deployment = self.deployments[(namespace, name)]
        template_meta = body["spec"]["template"]["metadata"]
        deployment["spec"]["replicas"] = body["spec"].get("replicas", 1)
        deployment["spec"]["template"]["metadata"].setdefault("annotations", {}).update(
            template_meta.get("annotations", {})
        )
        deployment["metadata"]["generation"] += 1
        deployment["status"]["replicas"] = 1
        deployment["status"]["available_replicas"] = 1
        deployment["status"]["observed_generation"] = deployment["metadata"]["generation"]
        self.restart_calls += 1
        self._set_pod_state(namespace, deployment, True)
        return deepcopy(deployment)

    def _set_pod_state(self, namespace, deployment, ready):
        labels = deployment["spec"]["template"]["metadata"]["labels"]
        pod = {
            "metadata": {
                "name": f"{deployment['metadata']['name']}-pod",
                "namespace": namespace,
                "labels": deepcopy(labels),
            },
            "status": {"conditions": [{"type": "Ready", "status": "True" if ready else "False"}]},
        }
        self.core.pods[namespace] = [pod] if ready else []


def make_provider(tmp_path, *, http_probe=lambda *_args: True):
    kubeconfig = tmp_path / "restricted-kubeconfig"
    kubeconfig.write_text("test-only fake kubeconfig", encoding="utf-8")
    core = FakeCoreApi()
    apps = FakeAppsApi(core)
    env = {
        "DEPLOYSPHERE_KUBECONFIG": str(kubeconfig),
        "DEPLOYSPHERE_KUBERNETES_NAMESPACE": NAMESPACE,
        "DEPLOYSPHERE_KUBERNETES_NODE_IP": NODE_IP,
        "DEPLOYSPHERE_KUBERNETES_IMAGE_PULL_SECRET": "deploysphere-ecr",
    }
    provider = KubernetesDeploymentProvider(
        client_loader=lambda _path: (apps, core),
        http_probe=http_probe,
        environ=env,
    )
    return provider, apps, core, kubeconfig


def resource():
    name = f"deploysphere-{DEPLOYMENT_ID}"
    return DeploymentResourceIdentity("kubernetes", f"{NAMESPACE}/{name}", name, NAMESPACE)


def deploy(provider):
    return provider.deploy(IMAGE, PROJECT_ID, DEPLOYMENT_ID, 8080, 5)


def test_deploy_creates_owned_deployment_and_nodeport_service(tmp_path):
    provider, apps, core, _ = make_provider(tmp_path)

    result = deploy(provider)

    assert result.outcome == "succeeded"
    assert result.resource == resource()
    deployment = apps.deployments[(NAMESPACE, resource().name)]
    service = core.services[(NAMESPACE, resource().name)]
    labels = deployment["metadata"]["labels"]
    assert labels[MANAGED_LABEL] == MANAGED_VALUE
    assert labels[PROJECT_LABEL] == str(PROJECT_ID)
    assert labels[DEPLOYMENT_LABEL] == str(DEPLOYMENT_ID)
    assert deployment["spec"]["template"]["spec"]["containers"][0]["image"] == IMAGE
    assert deployment["spec"]["template"]["spec"]["imagePullSecrets"] == [{"name": "deploysphere-ecr"}]
    assert deployment["spec"]["template"]["spec"]["automountServiceAccountToken"] is False
    assert service["spec"]["type"] == "NodePort"
    assert service["spec"]["ports"][0]["nodePort"] == NODE_PORT
    assert NODE_PORT_MIN <= NODE_PORT <= NODE_PORT_MAX


def test_deploy_retry_is_idempotent_and_does_not_duplicate_resources(tmp_path):
    provider, apps, core, _ = make_provider(tmp_path)

    first = deploy(provider)
    second = deploy(provider)

    assert first.resource == second.resource == resource()
    assert len(apps.deployments) == 1
    assert len(core.services) == 1
    assert apps.create_deployment_calls == 2  # second call receives 409 and verifies the owned object
    assert core.create_service_calls == 2


def test_missing_kubeconfig_returns_safe_configuration_error(tmp_path):
    provider, _apps, _core, kubeconfig = make_provider(tmp_path)
    kubeconfig.unlink()

    result = deploy(provider)

    assert result.outcome == "failed"
    assert result.error.code == "kubernetes_configuration_missing"
    assert "test-only" not in result.error.message


def test_missing_namespace_fails_at_namespaced_create_without_cluster_scope_read(tmp_path):
    provider, _apps, core, _ = make_provider(tmp_path)
    core.namespaces.clear()

    result = deploy(provider)

    assert result.outcome == "failed"
    assert result.error.code == "kubernetes_resource_not_found"
    assert "namespace deploysphere" in result.error.message


def test_missing_or_mutable_image_reference_is_rejected(tmp_path):
    provider, _apps, _core, _ = make_provider(tmp_path)

    result = provider.deploy("", PROJECT_ID, DEPLOYMENT_ID, 8080, 5)
    tagged = provider.deploy(IMAGE.rsplit("@", 1)[0] + ":latest", PROJECT_ID, DEPLOYMENT_ID, 8080, 5)

    assert result.error.code == "invalid_image_reference"
    assert tagged.error.code == "invalid_image_reference"


def test_inspect_start_and_readiness_verify_nodeport_and_pod(tmp_path):
    provider, _apps, _core, _ = make_provider(tmp_path)
    deploy(provider)

    started = provider.start(resource(), PROJECT_ID, DEPLOYMENT_ID, 5)
    inspected = provider.inspect(resource(), PROJECT_ID, DEPLOYMENT_ID, 5)
    ready = provider.readiness(
        NODE_PORT, "/health", resource=resource(), project_id=PROJECT_ID,
        deployment_id=DEPLOYMENT_ID, application_port=8080, fallback=lambda *_: False,
    )

    assert started.state == "running"
    assert started.proxy_target.host == NODE_IP
    assert inspected.identity_verified is True
    assert inspected.proxy_target.port == NODE_PORT
    assert ready.ready is True


def test_readiness_fails_when_http_probe_fails(tmp_path):
    provider, _apps, _core, _ = make_provider(tmp_path, http_probe=lambda *_args: False)
    deploy(provider)
    provider.start(resource(), PROJECT_ID, DEPLOYMENT_ID, 5)

    result = provider.readiness(
        NODE_PORT, "/health", resource=resource(), project_id=PROJECT_ID,
        deployment_id=DEPLOYMENT_ID, application_port=8080, fallback=lambda *_: True,
    )

    assert result.ready is False


def test_stop_scale_to_zero_start_and_restart_preserve_resources(tmp_path):
    provider, apps, core, _ = make_provider(tmp_path)
    deploy(provider)
    provider.start(resource(), PROJECT_ID, DEPLOYMENT_ID, 5)

    stopped = provider.stop(resource(), PROJECT_ID, DEPLOYMENT_ID, 5)
    started = provider.start(resource(), PROJECT_ID, DEPLOYMENT_ID, 5)
    restarted = provider.restart(resource(), PROJECT_ID, DEPLOYMENT_ID, 5)

    assert stopped.state == "stopped"
    assert started.state == restarted.state == "running"
    assert apps.scale_calls == [1, 0, 1]
    assert apps.restart_calls == 1
    assert len(apps.deployments) == len(core.services) == 1


def test_wrong_provider_or_resource_identity_is_never_modified(tmp_path):
    provider, apps, core, _ = make_provider(tmp_path)
    deploy(provider)
    invalid = DeploymentResourceIdentity("docker", resource().resource_id, resource().name, NAMESPACE)

    result = provider.stop(invalid, PROJECT_ID, DEPLOYMENT_ID, 5)

    assert result.error.code == "invalid_resource_identity"
    assert apps.scale_calls == []
    assert len(core.services) == 1


def test_foreign_ownership_labels_are_refused_for_lifecycle(tmp_path):
    provider, apps, _core, _ = make_provider(tmp_path)
    deploy(provider)
    apps.deployments[(NAMESPACE, resource().name)]["metadata"]["labels"][PROJECT_LABEL] = str(ObjectId())

    result = provider.stop(resource(), PROJECT_ID, DEPLOYMENT_ID, 5)

    assert result.error.code == "identity_mismatch"
    assert apps.scale_calls == []


def test_invalid_nodeport_is_rejected_for_inspection_and_proxy(tmp_path):
    provider, apps, core, _ = make_provider(tmp_path)
    deploy(provider)
    provider.start(resource(), PROJECT_ID, DEPLOYMENT_ID, 5)
    core.services[(NAMESPACE, resource().name)]["spec"]["ports"][0]["nodePort"] = 29999

    inspected = provider.inspect(resource(), PROJECT_ID, DEPLOYMENT_ID, 5)
    target = provider.resolve_proxy_target(resource(), PROJECT_ID, DEPLOYMENT_ID, 8080, NODE_PORT)

    assert inspected.error.code == "invalid_node_port"
    assert target is None


def test_proxy_target_is_fixed_private_ip_and_verified_nodeport(tmp_path):
    provider, _apps, _core, _ = make_provider(tmp_path)
    deploy(provider)
    provider.start(resource(), PROJECT_ID, DEPLOYMENT_ID, 5)

    target = provider.resolve_proxy_target(resource(), PROJECT_ID, DEPLOYMENT_ID, 8080, NODE_PORT)
    wrong_port = provider.resolve_proxy_target(resource(), PROJECT_ID, DEPLOYMENT_ID, 8080, NODE_PORT + 1)

    assert target.host == NODE_IP
    assert target.port == NODE_PORT
    assert wrong_port is None


def test_startup_inspection_compares_persisted_target(tmp_path):
    provider, _apps, _core, _ = make_provider(tmp_path)
    deploy(provider)
    provider.start(resource(), PROJECT_ID, DEPLOYMENT_ID, 5)

    result = provider.inspect_for_startup(
        resource(), PROJECT_ID, DEPLOYMENT_ID, 8080, NODE_PORT,
        f"http://{NODE_IP}:{NODE_PORT}",
    )
    stale = provider.inspect_for_startup(
        resource(), PROJECT_ID, DEPLOYMENT_ID, 8080, NODE_PORT + 1,
        f"http://{NODE_IP}:{NODE_PORT}",
    )

    assert result.proxy_target_verified is True
    assert stale.proxy_target_verified is False
