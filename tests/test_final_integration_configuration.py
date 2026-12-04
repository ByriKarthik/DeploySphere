"""Static regression checks for the EC2 Compose and Kubernetes startup gates."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import stat
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]


def _load_kubeconfig_checker():
    path = ROOT / "scripts/kubernetes/check-kubeconfig-ready.py"
    spec = spec_from_file_location("kubeconfig_ready_checker", path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_aws_backend_port_is_loopback_only():
    compose = (ROOT / "docker-compose.aws.yml").read_text(encoding="utf-8")
    backend = compose.split("  backend:\n", 1)[1].split("\n  frontend:", 1)[0]
    assert '"127.0.0.1:8001:8001"' in backend
    assert '"0.0.0.0:8001:8001"' not in backend
    assert '"8001:8001"' not in backend


def test_docker_only_systemd_start_does_not_require_kubernetes_credentials():
    unit = (ROOT / "systemd/deploysphere-compose.service").read_text(encoding="utf-8")
    docker_hook = (ROOT / "systemd/docker.service.d/20-deploysphere-imds.conf").read_text(encoding="utf-8")
    assert "Requires=docker.service" in unit
    assert "After=docker.service network-online.target" in unit
    assert "ExecStartPre=/usr/local/sbin/deploysphere-control-plane-imds-firewall.py apply" in unit
    assert "ExecStartPost=/usr/local/sbin/deploysphere-control-plane-imds-firewall.py apply" in docker_hook
    assert "docker-compose.yml -f /home/ubuntu/deploysphere/docker-compose.monitoring.yml -f /home/ubuntu/deploysphere/docker-compose.aws.yml" in unit
    assert "docker-compose.kubernetes.yml" not in unit
    assert "kubeconfig-sync" not in unit
    assert "deploysphere-check-kubeconfig.py" not in unit


def test_kubernetes_systemd_start_waits_for_sync_and_checks_file_before_compose():
    unit = (ROOT / "systemd/deploysphere-kubernetes.service").read_text(encoding="utf-8")
    firewall = unit.index("ExecStartPre=/usr/local/sbin/deploysphere-control-plane-imds-firewall.py apply")
    credential_check = unit.index("ExecStartPre=/usr/bin/python3 /usr/local/sbin/deploysphere-check-kubeconfig.py")
    compose_start = unit.index("ExecStart=/usr/bin/docker compose")
    assert "Requires=docker.service deploysphere-kubeconfig-sync.service" in unit
    assert "After=docker.service network-online.target deploysphere-kubeconfig-sync.service deploysphere-compose.service" in unit
    assert "Conflicts=deploysphere-compose.service" in unit
    assert "ExecStartPre=/usr/local/sbin/deploysphere-control-plane-imds-firewall.py apply" in unit
    assert "Environment=DEPLOYSPHERE_KUBECONFIG_HOST_PATH=/run/deploysphere/kubernetes" in unit
    assert firewall < credential_check < compose_start
    assert "docker-compose.monitoring.yml" in unit
    assert "docker-compose.aws.yml" in unit
    assert "docker-compose.kubernetes.yml" in unit
    assert " up -d\n" in unit
    assert " down" not in unit
    assert " stop\n" in unit


def test_kubeconfig_checker_requires_root_owned_directories_and_file_modes():
    checker = _load_kubeconfig_checker()
    path = Path("/run/deploysphere/kubernetes/kubeconfig")
    entries = {
        path.parent.parent: SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_uid=0),
        path.parent: SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_uid=0),
        path: SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_uid=0),
    }

    def fake_stat(target, *, follow_symlinks):
        assert follow_symlinks is False
        return entries[Path(target)]

    assert checker.kubeconfig_is_ready(path, stat_func=fake_stat)
    entries[path] = SimpleNamespace(st_mode=stat.S_IFREG | 0o644, st_uid=0)
    assert not checker.kubeconfig_is_ready(path, stat_func=fake_stat)
    entries[path] = SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_uid=0)
    assert not checker.kubeconfig_is_ready(path, stat_func=fake_stat)
    entries[path] = SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_uid=1000)
    assert not checker.kubeconfig_is_ready(path, stat_func=fake_stat)


def test_manual_kubernetes_documentation_matches_api_and_sync_configuration():
    docs = (ROOT / "docs/DOCKER_DEPLOYMENT.md").read_text(encoding="utf-8")
    aws_docs = (ROOT / "docs/AWS_INFRASTRUCTURE.md").read_text(encoding="utf-8")
    env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
    provider = (ROOT / "backend/services/deployment_coordinator.py").read_text(encoding="utf-8")
    frontend = (ROOT / "frontend/src/DeploymentPanel.jsx").read_text(encoding="utf-8")
    assert "Manual Kubernetes API demonstration (not available in the webpage)" in docs
    for route in (
        "POST /api/projects/{project_id}/build",
        "POST /api/projects/{project_id}/builds/{build_id}/publish",
        "POST /api/projects/{project_id}/deployments",
        "POST /api/projects/{project_id}/deployments/{deployment_id}/stop",
        "POST /api/projects/{project_id}/deployments/{deployment_id}/restart",
    ):
        assert route in docs
    for setting in (
        "DEPLOYSPHERE_ECR_REGION",
        "DEPLOYSPHERE_ECR_REPOSITORY_URI",
        "DEPLOYSPHERE_KUBECONFIG_HOST_PATH",
        "DEPLOYSPHERE_KUBERNETES_NODE_IP",
        "DEPLOYSPHERE_KUBERNETES_NAMESPACE",
        "DEPLOYSPHERE_KUBERNETES_IMAGE_PULL_SECRET",
        "DEPLOYSPHERE_PUBLIC_BASE_URL",
    ):
        assert setting in docs and setting in env_example
    assert "DEPLOYSPHERE_KUBECONFIG_OUTPUT=/run/deploysphere/kubernetes/kubeconfig" in docs
    assert '"provider":"kubernetes"' in docs
    assert "deploysphere-kubeconfig-sync.service" in aws_docs
    assert "deploysphere-check-kubeconfig.py" in aws_docs
    assert "deploysphere-kubernetes.service" in aws_docs
    assert 'option value="kubernetes" disabled' in frontend
    assert 'provider must be docker or kubernetes' in provider

