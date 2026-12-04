"""Credential bootstrap tests use temporary files and subprocess fakes only."""

import base64
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import time
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).parents[1]


def _load_script(name, relative_path):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sync = _load_script("deploysphere_sync_kubeconfig", "scripts/kubernetes/sync-kubeconfig.py")
ecr = _load_script(
    "deploysphere_ecr_refresh", "terraform/user_data/deploysphere-ecr-refresh.py"
)
builder = _load_script("deploysphere_build_kubeconfig", "scripts/kubernetes/build-kubeconfig.py")


WORKLOAD_IP = "10.20.2.20"
_claims = base64.urlsafe_b64encode(
    json.dumps({
        "exp": int(time.time()) + 86400,
        "sub": "system:serviceaccount:deploysphere:deploysphere-backend",
    }).encode("utf-8")
).decode("ascii").rstrip("=")
SYNC_TOKEN = f"header.{_claims}.signature"
VALID_KUBECONFIG = f"""apiVersion: v1
kind: Config
clusters:
- cluster:
    certificate-authority-data: Y2EtZGF0YQ==
    server: https://{WORKLOAD_IP}:6443
  name: workload
contexts:
- context:
    cluster: workload
    user: deploysphere-backend
  name: deploysphere
current-context: deploysphere
users:
- name: deploysphere-backend
  user:
    token: {SYNC_TOKEN}
"""


class FakeEcrRunner:
    def __init__(self, *, password="ecr-private-token", existing=None, apply_rc=0, aws_rc=0):
        self.password = password
        self.existing = existing
        self.apply_rc = apply_rc
        self.aws_rc = aws_rc
        self.calls = []
        self.manifest = None

    def __call__(self, args, *, input=None, **_kwargs):
        self.calls.append((args, input))
        if args[:3] == ["aws", "ecr", "get-login-password"]:
            return subprocess.CompletedProcess(args, self.aws_rc, self.password if not self.aws_rc else "", "safe aws failure")
        if "get" in args and "secret" in args:
            if self.existing is None:
                return subprocess.CompletedProcess(args, 1, "", "Error from server (NotFound): secrets not found")
            return subprocess.CompletedProcess(args, 0, json.dumps(self.existing), "")
        if args[0] == "kubectl" and args[-2:] == ["-f", "-"]:
            self.manifest = input
            return subprocess.CompletedProcess(args, self.apply_rc, "", "safe apply failure")
        raise AssertionError(f"Unexpected command form: {args}")


def test_rbac_manifest_is_namespace_scoped_and_excludes_secrets_and_cluster_admin():
    manifest = (ROOT / "kubernetes/bootstrap/deploysphere-rbac.yaml").read_text(encoding="utf-8")

    for expected in (
        "kind: Namespace\nmetadata:\n  name: deploysphere",
        "kind: ServiceAccount\nmetadata:\n  name: deploysphere-backend\n  namespace: deploysphere",
        "automountServiceAccountToken: false",
        'resources: ["deployments"]\n    verbs: ["get", "create", "patch"]',
        'resources: ["deployments/scale"]\n    verbs: ["get", "patch"]',
        'resources: ["services"]\n    verbs: ["get", "create"]',
        'resources: ["pods"]\n    verbs: ["list"]',
    ):
        assert expected in manifest
    assert "cluster-admin" not in manifest
    assert 'resources: ["secrets"]' not in manifest
    assert "kind: ClusterRole" not in manifest


def test_provider_avoids_cluster_scope_namespace_read_and_disables_pod_token_automount():
    source = (ROOT / "backend/services/kubernetes_deployment_provider.py").read_text(encoding="utf-8")
    assert "core.read_namespace(" not in source
    assert '"automountServiceAccountToken": False' in source
    assert '"serviceAccountName": "deploysphere-backend"' not in source


def test_kubeconfig_sync_replaces_file_atomically_with_restrictive_mode(tmp_path, monkeypatch):
    destination = tmp_path / "run" / "kubernetes" / "kubeconfig"
    old = b"previous-valid-kubeconfig"
    destination.parent.mkdir(parents=True)
    destination.write_bytes(old)
    chmod_calls = []
    chown_calls = []
    real_chmod = sync.os.chmod

    def observe_chmod(path, mode):
        chmod_calls.append((Path(path), mode))
        return real_chmod(path, mode)

    monkeypatch.setattr(sync.os, "chmod", observe_chmod)
    if hasattr(sync.os, "chown"):
        monkeypatch.setattr(sync.os, "chown", lambda path, uid, gid: chown_calls.append((Path(path), uid, gid)))
    runner = lambda *_args, **_kwargs: subprocess.CompletedProcess([], 0, VALID_KUBECONFIG, "")

    assert sync.sync_kubeconfig(
        parameter_name="/deploysphere/k3s/control-plane-kubeconfig",
        region="ap-southeast-2",
        workload_ip=WORKLOAD_IP,
        destination=destination,
        runner=runner,
    ) is True
    assert destination.read_text(encoding="utf-8") == VALID_KUBECONFIG
    assert (destination, 0o600) in chmod_calls
    if os.name == "posix":
        assert destination.stat().st_mode & 0o777 == 0o600
        assert (destination, 0, 0) in chown_calls
    assert not list(tmp_path.glob(".kubeconfig-*"))


@pytest.mark.parametrize(
    "payload, node_ip",
    [
        ("", WORKLOAD_IP),
        (VALID_KUBECONFIG.replace(WORKLOAD_IP, "10.20.2.21"), WORKLOAD_IP),
        (VALID_KUBECONFIG.replace("certificate-authority-data:", "insecure-skip-tls-verify: true\n    certificate-authority-data:"), WORKLOAD_IP),
        (VALID_KUBECONFIG + "x" * 4097, WORKLOAD_IP),
    ],
)
def test_kubeconfig_validation_rejects_invalid_or_unexpected_content(payload, node_ip):
    with pytest.raises(sync.SyncError):
        sync.validate_kubeconfig(payload, node_ip)


def test_kubeconfig_retrieval_failure_preserves_previous_file(tmp_path):
    destination = tmp_path / "run" / "kubernetes" / "kubeconfig"
    destination.parent.mkdir(parents=True)
    destination.write_text("old-valid-file", encoding="utf-8")
    runner = lambda *_args, **_kwargs: subprocess.CompletedProcess([], 1, "", "not printed")

    with pytest.raises(sync.SyncError):
        sync.sync_kubeconfig(
            parameter_name="/deploysphere/k3s/control-plane-kubeconfig",
            region="ap-southeast-2",
            workload_ip=WORKLOAD_IP,
            destination=destination,
            runner=runner,
        )
    assert destination.read_text(encoding="utf-8") == "old-valid-file"


def test_kubeconfig_validation_failure_preserves_previous_file(tmp_path):
    destination = tmp_path / "run" / "kubernetes" / "kubeconfig"
    destination.parent.mkdir(parents=True)
    destination.write_text("old-valid-file", encoding="utf-8")
    runner = lambda *_args, **_kwargs: subprocess.CompletedProcess([], 0, "wrong endpoint", "")

    with pytest.raises(sync.SyncError):
        sync.sync_kubeconfig(
            parameter_name="/deploysphere/k3s/control-plane-kubeconfig",
            region="ap-southeast-2",
            workload_ip=WORKLOAD_IP,
            destination=destination,
            runner=runner,
        )
    assert destination.read_text(encoding="utf-8") == "old-valid-file"


def _service_account_token(expiration=2_000_000_000, subject="system:serviceaccount:deploysphere:deploysphere-backend"):
    payload = base64.urlsafe_b64encode(
        json.dumps({"exp": expiration, "sub": subject}).encode("utf-8")
    ).decode("ascii").rstrip("=")
    return f"header.{payload}.signature"


def test_kubeconfig_builder_uses_private_api_endpoint_ca_and_reports_actual_expiry():
    token = _service_account_token()
    config, expiration = builder.build_kubeconfig(
        token, "Y2EtZGF0YQ==", WORKLOAD_IP, now=1_900_000_000
    )

    assert expiration == 2_000_000_000
    assert f"server: https://{WORKLOAD_IP}:6443" in config
    assert "certificate-authority-data: Y2EtZGF0YQ==" in config
    assert f"token: {token}" in config
    assert "insecure-skip-tls-verify" not in config


@pytest.mark.parametrize(
    "expiration, subject",
    [
        (1_800_000_000, "system:serviceaccount:deploysphere:deploysphere-backend"),
        (2_000_000_000, "system:serviceaccount:default:default"),
    ],
)
def test_kubeconfig_builder_rejects_expired_or_wrong_service_account_token(expiration, subject):
    with pytest.raises(builder.KubeconfigBuildError):
        builder.build_kubeconfig(
            _service_account_token(expiration, subject), "Y2EtZGF0YQ==", WORKLOAD_IP,
            now=1_900_000_000,
        )


def test_successful_ecr_refresh_creates_expected_secret_without_token_in_args():
    runner = FakeEcrRunner()

    ecr.refresh_secret(
        region="ap-southeast-2",
        registry="123456789012.dkr.ecr.ap-southeast-2.amazonaws.com",
        runner=runner,
    )

    manifest = json.loads(runner.manifest)
    assert manifest["metadata"]["name"] == "deploysphere-ecr"
    assert manifest["metadata"]["namespace"] == "deploysphere"
    assert manifest["metadata"]["labels"][ecr.MANAGED_LABEL] == ecr.MANAGED_VALUE
    assert manifest["type"] == "kubernetes.io/dockerconfigjson"
    docker_config = json.loads(base64.b64decode(manifest["data"][".dockerconfigjson"]))
    auth = docker_config["auths"]["123456789012.dkr.ecr.ap-southeast-2.amazonaws.com"]
    assert auth["username"] == "AWS"
    assert auth["password"] == runner.password
    assert "--server-side" not in runner.calls[1][0]  # absent Secret uses create, not update
    assert all(runner.password not in " ".join(args) for args, _ in runner.calls)


def test_existing_unrelated_secret_is_not_overwritten():
    unrelated = {
        "metadata": {"name": "deploysphere-ecr", "namespace": "deploysphere", "labels": {"owner": "someone-else"}},
        "type": "kubernetes.io/dockerconfigjson",
        "data": {".dockerconfigjson": "old-value"},
    }
    runner = FakeEcrRunner(existing=unrelated)

    with pytest.raises(ecr.RefreshError, match="not DeploySphere-managed"):
        ecr.refresh_secret(
            region="ap-southeast-2",
            registry="123456789012.dkr.ecr.ap-southeast-2.amazonaws.com",
            runner=runner,
        )
    assert runner.manifest is None
    assert unrelated["data"][".dockerconfigjson"] == "old-value"


def test_existing_managed_secret_uses_server_side_apply_without_token_annotation():
    current = {
        "metadata": {
            "name": "deploysphere-ecr",
            "namespace": "deploysphere",
            "labels": {ecr.MANAGED_LABEL: ecr.MANAGED_VALUE},
        },
        "type": "kubernetes.io/dockerconfigjson",
        "data": {".dockerconfigjson": "old-value"},
    }
    runner = FakeEcrRunner(existing=current)

    ecr.refresh_secret(
        region="ap-southeast-2",
        registry="123456789012.dkr.ecr.ap-southeast-2.amazonaws.com",
        runner=runner,
    )

    args = runner.calls[-1][0]
    manifest = json.loads(runner.manifest)
    assert "apply" in args and "--server-side" in args
    assert "--force-conflicts" not in args
    assert "kubectl.kubernetes.io/last-applied-configuration" not in manifest["metadata"].get("annotations", {})
    assert runner.password not in " ".join(args)


def test_failed_ecr_authentication_does_not_attempt_secret_update():
    runner = FakeEcrRunner(aws_rc=1)

    with pytest.raises(ecr.RefreshError, match="could not obtain"):
        ecr.refresh_secret(
            region="ap-southeast-2",
            registry="123456789012.dkr.ecr.ap-southeast-2.amazonaws.com",
            runner=runner,
        )
    assert len(runner.calls) == 1
    assert runner.manifest is None


def test_failed_secret_update_logs_no_ecr_token(monkeypatch, capsys):
    runner = FakeEcrRunner(apply_rc=1)
    monkeypatch.setenv("AWS_REGION", "ap-southeast-2")
    monkeypatch.setenv("DEPLOYSPHERE_ECR_REGISTRY", "123456789012.dkr.ecr.ap-southeast-2.amazonaws.com")
    assert ecr.main(runner=runner) == 1
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert runner.password not in output
    assert "failed" in output.lower()


def test_refresh_service_timer_and_compose_mount_contracts():
    timer = (ROOT / "terraform/user_data/deploysphere-ecr-refresh.timer").read_text(encoding="utf-8")
    service = (ROOT / "terraform/user_data/deploysphere-ecr-refresh.service").read_text(encoding="utf-8")
    sync_timer = (ROOT / "scripts/kubernetes/deploysphere-kubeconfig-sync.timer").read_text(encoding="utf-8")
    compose = (ROOT / "docker-compose.kubernetes.yml").read_text(encoding="utf-8")

    assert "OnUnitActiveSec=6h" in timer
    assert "Restart=on-failure" in service
    assert "OnUnitActiveSec=5min" in sync_timer
    assert "target: /run/secrets/kubernetes" in compose
    assert "DEPLOYSPHERE_KUBECONFIG: /run/secrets/kubernetes/kubeconfig" in compose
    assert "read_only: true" in compose
    assert "create_host_path: false" in compose


def test_terraform_grants_only_parameter_read_and_key_decrypt_to_existing_role():
    iam = (ROOT / "terraform/iam_ecr.tf").read_text(encoding="utf-8")
    key = (ROOT / "terraform/kubernetes_credentials.tf").read_text(encoding="utf-8")
    main = (ROOT / "terraform/main.tf").read_text(encoding="utf-8")

    assert 'resource "aws_iam_role_policy" "control_plane_kubeconfig_read"' in iam
    assert 'Action   = ["ssm:GetParameter"]' in iam
    assert 'Action   = ["kms:Decrypt"]' in iam
    assert "kms:EncryptionContext:PARAMETER_ARN" in iam
    policy = iam.split('resource "aws_iam_role_policy" "control_plane_kubeconfig_read"')[1].split("\nresource ", 1)[0]
    assert "aws_iam_role.k3s_workload" not in policy
    assert "ssm:PutParameter" not in iam
    assert "aws_kms_key" in key and "enable_key_rotation     = true" in key
    assert "aws_ecr_repository.deploysphere_apps.repository_url" in main
    assert "DEPLOYSPHERE_ECR_CONFIG" in main
    assert "token" not in (ROOT / "terraform/outputs.tf").read_text(encoding="utf-8").lower()
