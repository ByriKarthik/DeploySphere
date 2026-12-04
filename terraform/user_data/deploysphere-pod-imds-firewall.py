#!/usr/bin/env python3
"""Fail closed unless Kubernetes Pod traffic is blocked from IPv4/IPv6 IMDS."""

from __future__ import annotations

import ipaddress
import os
import subprocess
import sys


POD_CIDR = os.environ.get("DEPLOYSPHERE_K3S_POD_CIDR", "")
IPV4_IMDS = "169.254.169.254"
IPV6_IMDS = "fd00:ec2::254"
CHAIN4 = "DEPLOYS_POD_IMDS"
CHAIN6 = "DEPLOYS_POD_IMDS6"


class FirewallError(Exception):
    pass


def _run(arguments: list[str], *, tolerate_missing=False) -> subprocess.CompletedProcess:
    try:
        result = subprocess.run(arguments, capture_output=True, text=True, check=False)
    except OSError as error:
        if tolerate_missing:
            return subprocess.CompletedProcess(arguments, 127, "", "")
        raise FirewallError("required firewall command is unavailable") from error
    return result


def _ensure_first_jump(binary: str, chain: str) -> None:
    listed = _run([binary, "-w", "-S", "FORWARD"])
    if listed.returncode != 0:
        raise FirewallError("could not inspect the host forwarding chain")
    rules = [line.split() for line in listed.stdout.splitlines() if line.startswith("-A FORWARD ")]
    expected = ["-A", "FORWARD", "-j", chain]
    if rules and rules[0] == expected:
        return
    while _run([binary, "-w", "-C", "FORWARD", "-j", chain]).returncode == 0:
        if _run([binary, "-w", "-D", "FORWARD", "-j", chain]).returncode != 0:
            raise FirewallError("could not reorder the owned forwarding-chain jump")
    if _run([binary, "-w", "-I", "FORWARD", "1", "-j", chain]).returncode != 0:
        raise FirewallError("could not attach the metadata deny chain")
    if _run([binary, "-w", "-C", "FORWARD", "-j", chain]).returncode != 0:
        raise FirewallError("metadata deny-chain jump verification failed")


def _owned_rules(binary: str, chain: str) -> list[list[str]]:
    listed = _run([binary, "-w", "-S", chain])
    if listed.returncode != 0:
        raise FirewallError("could not inspect the owned Pod firewall chain")
    return [line.split()[2:] for line in listed.stdout.splitlines() if line.startswith(f"-A {chain} ")]


def _ensure_owned_chain(binary: str, chain: str, rules: list[list[str]]) -> None:
    if _run([binary, "-w", "-N", chain]).returncode != 0:
        if _run([binary, "-w", "-S", chain]).returncode != 0:
            raise FirewallError("could not create or inspect the owned Pod firewall chain")
    if _owned_rules(binary, chain) == rules:
        return
    if _run([binary, "-w", "-C", "FORWARD", "-j", chain]).returncode == 0:
        raise FirewallError("owned Pod firewall chain differs while active; refusing an unsafe live rewrite")
    if _run([binary, "-w", "-F", chain]).returncode != 0:
        raise FirewallError("could not refresh the owned Pod firewall chain")
    for rule in rules:
        if _run([binary, "-w", "-A", chain, *rule]).returncode != 0:
            raise FirewallError("could not add the Pod metadata deny rule")


def apply() -> None:
    try:
        network = ipaddress.ip_network(POD_CIDR, strict=True)
    except ValueError as error:
        raise FirewallError("configured Kubernetes Pod CIDR is invalid") from error
    if not isinstance(network, ipaddress.IPv4Network) or network.prefixlen == 0:
        raise FirewallError("configured Kubernetes Pod CIDR must be a non-default IPv4 network")

    _ensure_owned_chain("iptables", CHAIN4, [["-s", str(network), "-d", IPV4_IMDS, "-j", "DROP"]])
    _ensure_first_jump("iptables", CHAIN4)

    # IPv6 metadata is disabled in Terraform. When the IPv6 firewall frontend is
    # present, deny forwarded requests to its link-local endpoint as defense in depth.
    version = _run(["ip6tables", "-w", "-S", "FORWARD"], tolerate_missing=True)
    if version.returncode == 0:
        _ensure_owned_chain("ip6tables", CHAIN6, [["-d", IPV6_IMDS, "-j", "DROP"]])
        _ensure_first_jump("ip6tables", CHAIN6)


def remove() -> None:
    for binary, chain in (("iptables", CHAIN4), ("ip6tables", CHAIN6)):
        if _run([binary, "-w", "-S", "FORWARD"], tolerate_missing=True).returncode != 0:
            continue
        while _run([binary, "-w", "-C", "FORWARD", "-j", chain]).returncode == 0:
            if _run([binary, "-w", "-D", "FORWARD", "-j", chain]).returncode != 0:
                raise FirewallError("could not remove the owned forwarding-chain jump")
        if _run([binary, "-w", "-F", chain], tolerate_missing=True).returncode == 0:
            if _run([binary, "-w", "-X", chain]).returncode != 0:
                raise FirewallError("could not remove the owned firewall chain")


def main(argv=None) -> int:
    operation = (argv or sys.argv[1:] or ["apply"])[0]
    if operation not in {"apply", "remove"}:
        print("usage: deploysphere-pod-imds-firewall.py [apply|remove]", file=sys.stderr)
        return 2
    try:
        if os.name == "posix" and os.geteuid() != 0:
            raise FirewallError("must run as root")
        apply() if operation == "apply" else remove()
    except FirewallError as error:
        print(f"Pod IMDS firewall failed: {error}", file=sys.stderr)
        return 1
    except Exception:
        print("Pod IMDS firewall failed: unexpected error", file=sys.stderr)
        return 1
    print(f"Pod IMDS firewall {operation} completed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
