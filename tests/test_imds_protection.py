"""Source-level and mocked firewall tests; no host networking is changed."""

import importlib.util
from pathlib import Path
import subprocess


ROOT = Path(__file__).parents[1]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


control = _load("control_plane_imds_firewall", "scripts/security/control-plane-imds-firewall.py")
workload = _load(
    "workload_pod_imds_firewall", "terraform/user_data/deploysphere-pod-imds-firewall.py"
)


class FakeFirewall:
    def __init__(self):
        self.docker_backend = "iptables"
        self.chains = {
            ("iptables", "DOCKER-USER"): [],
            ("ip6tables", "DOCKER-USER"): [],
            ("iptables", "FORWARD"): [],
            ("ip6tables", "FORWARD"): [],
        }
        self.calls = []

    def __call__(self, args, **_kwargs):
        args = list(args)
        binary = args.pop(0)
        if args and args[0] == "-w":
            args.pop(0)
        self.calls.append((binary, args))
        if binary == "docker" and args == ["info"]:
            return subprocess.CompletedProcess(
                [], 0, f" Firewall Backend: {self.docker_backend}\n", ""
            )
        if args[0] == "-S":
            chain = args[1]
            rules = self.chains.get((binary, chain))
            if rules is None:
                return subprocess.CompletedProcess([], 1, "", "missing")
            prefix = "-N" if chain not in {"DOCKER-USER", "FORWARD"} else "-N"
            rendered = [f"{prefix} {chain}"]
            rendered += [f"-A {chain} {' '.join(rule)}" for rule in rules]
            return subprocess.CompletedProcess([], 0, "\n".join(rendered) + "\n", "")
        if args[0] == "-N":
            chain = args[1]
            if (binary, chain) in self.chains:
                return subprocess.CompletedProcess([], 1, "", "exists")
            self.chains[(binary, chain)] = []
            return subprocess.CompletedProcess([], 0, "", "")
        if args[0] == "-F":
            self.chains[(binary, args[1])] = []
            return subprocess.CompletedProcess([], 0, "", "")
        if args[0] == "-A":
            self.chains[(binary, args[1])].append(args[2:])
            return subprocess.CompletedProcess([], 0, "", "")
        if args[0] == "-C":
            return subprocess.CompletedProcess(
                [], 0 if args[2:] in self.chains[(binary, args[1])] else 1, "", ""
            )
        if args[0] == "-I":
            chain = args[1]
            self.chains[(binary, chain)].insert(int(args[2]) - 1, args[3:])
            return subprocess.CompletedProcess([], 0, "", "")
        if args[0] == "-D":
            chain = args[1]
            self.chains[(binary, chain)].remove(args[2:])
            return subprocess.CompletedProcess([], 0, "", "")
        if args[0] == "-X":
            del self.chains[(binary, args[1])]
            return subprocess.CompletedProcess([], 0, "", "")
        raise AssertionError(f"Unexpected firewall command: {binary} {args}")


def test_control_plane_policy_allows_only_metadata_bridge_and_blocks_other_forwarded_ipv4(monkeypatch):
    fake = FakeFirewall()
    monkeypatch.setattr(control.subprocess, "run", fake)
    monkeypatch.setattr(control.shutil, "which", lambda _binary: "available")

    control.apply()

    rules = fake.chains[("iptables", control.CHAIN4)]
    assert rules == [
        ["-i", "br-ds-imds", "-d", "169.254.169.254", "-p", "tcp", "--dport", "80", "-j", "ACCEPT"],
        ["-d", "169.254.169.254", "-j", "DROP"],
    ]
    assert fake.chains[("iptables", "DOCKER-USER")][0] == ["-j", control.CHAIN4]
    assert fake.chains[("ip6tables", control.CHAIN6)] == [
        ["-d", "fd00:ec2::254", "-j", "DROP"]
    ]


def test_control_plane_firewall_is_idempotent_and_does_not_flush_unrelated_chains(monkeypatch):
    fake = FakeFirewall()
    fake.chains[("iptables", "DOCKER-USER")].append(["-j", "EXISTING_OPERATOR_CHAIN"])
    fake.chains[("iptables", "EXISTING_OPERATOR_CHAIN")] = [["-j", "RETURN"]]
    monkeypatch.setattr(control.subprocess, "run", fake)
    monkeypatch.setattr(control.shutil, "which", lambda _binary: "available")

    control.apply()
    control.apply()

    assert fake.chains[("iptables", "DOCKER-USER")][:2] == [
        ["-j", control.CHAIN4], ["-j", "EXISTING_OPERATOR_CHAIN"]
    ]
    assert fake.chains[("iptables", "EXISTING_OPERATOR_CHAIN")] == [["-j", "RETURN"]]
    assert all(args[0] != "-F" or args[1] in {control.CHAIN4, control.CHAIN6}
               for _binary, args in fake.calls)


def test_control_plane_firewall_fails_closed_without_docker_user_chain(monkeypatch):
    fake = FakeFirewall()
    del fake.chains[("iptables", "DOCKER-USER")]
    monkeypatch.setattr(control.subprocess, "run", fake)
    monkeypatch.setattr(control.shutil, "which", lambda _binary: "available")

    try:
        control.apply()
    except control.FirewallError as error:
        assert "DOCKER-USER" in str(error)
    else:
        raise AssertionError("Expected missing Docker firewall chain to fail closed")


def test_control_plane_firewall_refuses_unverified_or_nft_backend(monkeypatch):
    fake = FakeFirewall()
    fake.docker_backend = "nftables"
    monkeypatch.setattr(control.subprocess, "run", fake)
    monkeypatch.setattr(control.shutil, "which", lambda _binary: "available")

    try:
        control.apply()
    except control.FirewallError as error:
        assert "refusing to guess" in str(error)
    else:
        raise AssertionError("Expected non-iptables Docker backend to fail closed")


def test_control_plane_remove_deletes_only_owned_chains_and_jumps(monkeypatch):
    fake = FakeFirewall()
    fake.chains[("iptables", "DOCKER-USER")].append(["-j", "EXISTING_OPERATOR_CHAIN"])
    fake.chains[("iptables", "EXISTING_OPERATOR_CHAIN")] = [["-j", "RETURN"]]
    monkeypatch.setattr(control.subprocess, "run", fake)
    monkeypatch.setattr(control.shutil, "which", lambda _binary: "available")
    control.apply()

    control.remove()

    assert ("iptables", control.CHAIN4) not in fake.chains
    assert ("ip6tables", control.CHAIN6) not in fake.chains
    assert fake.chains[("iptables", "DOCKER-USER")] == [["-j", "EXISTING_OPERATOR_CHAIN"]]
    assert fake.chains[("iptables", "EXISTING_OPERATOR_CHAIN")] == [["-j", "RETURN"]]


def test_workload_policy_drops_ipv4_pod_cidr_and_ipv6_forwarding_to_metadata(monkeypatch):
    fake = FakeFirewall()
    monkeypatch.setattr(workload.subprocess, "run", fake)
    workload.POD_CIDR = "10.42.0.0/16"

    workload.apply()

    assert fake.chains[("iptables", workload.CHAIN4)] == [
        ["-s", "10.42.0.0/16", "-d", "169.254.169.254", "-j", "DROP"]
    ]
    assert fake.chains[("iptables", "FORWARD")][0] == ["-j", workload.CHAIN4]
    assert fake.chains[("ip6tables", workload.CHAIN6)] == [
        ["-d", "fd00:ec2::254", "-j", "DROP"]
    ]
    assert fake.chains[("ip6tables", "FORWARD")][0] == ["-j", workload.CHAIN6]


def test_workload_rules_are_idempotent_and_invalid_cidr_fails_closed(monkeypatch):
    fake = FakeFirewall()
    monkeypatch.setattr(workload.subprocess, "run", fake)
    workload.POD_CIDR = "10.42.0.0/16"
    workload.apply()
    workload.apply()
    assert fake.chains[("iptables", "FORWARD")] == [["-j", workload.CHAIN4]]
    assert fake.chains[("ip6tables", "FORWARD")] == [["-j", workload.CHAIN6]]

    workload.POD_CIDR = "0.0.0.0/0"
    try:
        workload.apply()
    except workload.FirewallError as error:
        assert "CIDR" in str(error)
    else:
        raise AssertionError("Expected invalid/default Pod CIDR to fail closed")


def test_workload_remove_deletes_only_owned_chains_and_jumps(monkeypatch):
    fake = FakeFirewall()
    fake.chains[("iptables", "FORWARD")].append(["-j", "EXISTING_CHAIN"])
    fake.chains[("iptables", "EXISTING_CHAIN")] = [["-j", "RETURN"]]
    monkeypatch.setattr(workload.subprocess, "run", fake)
    workload.POD_CIDR = "10.42.0.0/16"
    workload.apply()

    workload.remove()

    assert ("iptables", workload.CHAIN4) not in fake.chains
    assert ("ip6tables", workload.CHAIN6) not in fake.chains
    assert fake.chains[("iptables", "FORWARD")] == [["-j", "EXISTING_CHAIN"]]
    assert fake.chains[("iptables", "EXISTING_CHAIN")] == [["-j", "RETURN"]]


def test_docker_runtime_has_no_user_controlled_host_network_or_sensitive_mount_options():
    source = (ROOT / "backend/services/docker_runtime.py").read_text(encoding="utf-8")
    section = source.split("def create_container(", 1)[1].split("def verify_deploysphere_ownership(", 1)[0]
    for forbidden in ('"--privileged"', '"--network"', '"--pid"', '"--ipc"', '"--device"', '"--mount"', '"-v"'):
        assert forbidden not in section
    assert '"--cap-drop", "ALL"' in section
    assert '"--security-opt", "no-new-privileges"' in section


def test_kubernetes_namespace_and_generated_pod_use_restricted_security_defaults():
    namespace = (ROOT / "kubernetes/bootstrap/deploysphere-rbac.yaml").read_text(encoding="utf-8")
    provider = (ROOT / "backend/services/kubernetes_deployment_provider.py").read_text(encoding="utf-8")
    for label in (
        "pod-security.kubernetes.io/enforce: restricted",
    ):
        assert label in namespace
    for setting in (
        '"runAsNonRoot": True',
        '"allowPrivilegeEscalation": False',
        '"drop": ["ALL"]',
        '"type": "RuntimeDefault"',
        '"automountServiceAccountToken": False',
    ):
        assert setting in provider
    for forbidden in ('"hostNetwork": True', '"hostPID": True', '"hostIPC": True', '"hostPath"'):
        assert forbidden not in provider


def test_terraform_requires_imdsv2_and_disables_ipv6_metadata_for_both_instances():
    source = (ROOT / "terraform/main.tf").read_text(encoding="utf-8")
    blocks = source.split('resource "aws_instance"')
    assert len(blocks) >= 3
    for block in blocks[1:3]:
        metadata = block.split("metadata_options {", 1)[1].split("}", 1)[0]
        assert 'http_tokens                 = "required"' in metadata
        assert 'http_protocol_ipv6          = "disabled"' in metadata


def test_workload_bootstrap_orders_firewall_before_k3s_and_persists_configuration():
    source = (ROOT / "terraform/main.tf").read_text(encoding="utf-8")
    service = (ROOT / "terraform/user_data/deploysphere-pod-imds-firewall.service").read_text(encoding="utf-8")
    assert "--cluster-cidr 10.42.0.0/16" in source
    assert "Requires=deploysphere-pod-imds-firewall.service" in source
    assert "After=deploysphere-pod-imds-firewall.service" in source
    assert "ExecStartPre=/usr/local/sbin/deploysphere-pod-imds-firewall.py apply" in source
    assert "Before=k3s.service" in service
    assert "WantedBy=multi-user.target" in service
    assert "pod-security.kubernetes.io/enforce: restricted" in source


def test_control_plane_systemd_hook_reapplies_firewall_after_docker_start():
    dropin = (ROOT / "systemd/docker.service.d/20-deploysphere-imds.conf").read_text(encoding="utf-8")
    compose_unit = (ROOT / "systemd/deploysphere-compose.service").read_text(encoding="utf-8")
    aws_overlay = (ROOT / "docker-compose.aws.yml").read_text(encoding="utf-8")
    assert "ExecStartPost=/usr/local/sbin/deploysphere-control-plane-imds-firewall.py apply" in dropin
    assert "DOCKER-USER" in dropin
    assert "Requires=docker.service" in compose_unit
    assert "After=docker.service network-online.target" in compose_unit
    assert "ExecStartPre=/usr/local/sbin/deploysphere-control-plane-imds-firewall.py apply" in compose_unit
    assert compose_unit.index("docker-compose.monitoring.yml") < compose_unit.index("docker-compose.aws.yml")
    assert " up -d --no-recreate" in compose_unit
    for service in ("mongodb", "backend", "frontend", "prometheus", "grafana", "node-exporter"):
        service_block = aws_overlay.split(f"  {service}:\n", 1)[1].split("\n  ", 1)[0]
        assert 'restart: "no"' in service_block


def test_compose_unit_stops_only_compose_project_services():
    compose_unit = (ROOT / "systemd/deploysphere-compose.service").read_text(encoding="utf-8")
    assert "compose" in compose_unit and " stop" in compose_unit
    assert "down" not in compose_unit
    assert "--remove-orphans" not in compose_unit
