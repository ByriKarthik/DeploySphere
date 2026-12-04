#!/usr/bin/env python3
"""Install a narrow Docker-forwarding policy for EC2 IMDSv2."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys


CHAIN4 = "DEPLOYS_IMDS"
CHAIN6 = "DEPLOYS_IMDS6"
BACKEND_BRIDGE = "br-ds-imds"
IMDS4 = "169.254.169.254"
IMDS6 = "fd00:ec2::254"


class FirewallError(Exception):
    pass


def _run(arguments: list[str]) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(arguments, capture_output=True, text=True, check=False)
    except OSError as error:
        raise FirewallError("required firewall command is unavailable") from error


def _owned_rules(binary: str, chain: str) -> list[list[str]]:
    listed = _run([binary, "-w", "-S", chain])
    if listed.returncode != 0:
        raise FirewallError("could not inspect the owned firewall chain")
    return [line.split()[2:] for line in listed.stdout.splitlines() if line.startswith(f"-A {chain} ")]


def _install(binary: str, chain: str, rules: list[list[str]]) -> None:
    if _run([binary, "-w", "-S", "DOCKER-USER"]).returncode != 0:
        raise FirewallError("Docker DOCKER-USER chain is unavailable; refusing to select another firewall path")
    if _run([binary, "-w", "-N", chain]).returncode != 0:
        if _run([binary, "-w", "-S", chain]).returncode != 0:
            raise FirewallError("could not create or inspect the owned firewall chain")
    current_rules = _owned_rules(binary, chain)
    if current_rules != rules:
        if _run([binary, "-w", "-C", "DOCKER-USER", "-j", chain]).returncode == 0:
            raise FirewallError("owned firewall chain differs while active; refusing an unsafe live rewrite")
        if _run([binary, "-w", "-F", chain]).returncode != 0:
            raise FirewallError("could not refresh the owned firewall chain")
        for rule in rules:
            if _run([binary, "-w", "-A", chain, *rule]).returncode != 0:
                raise FirewallError("could not add a required metadata firewall rule")

    # Ensure our jump is the first effective DOCKER-USER rule. Only this
    # dedicated jump is moved; unrelated Docker/operator rules are preserved.
    listed = _run([binary, "-w", "-S", "DOCKER-USER"])
    lines = [line.split() for line in listed.stdout.splitlines() if line.startswith("-A DOCKER-USER ")]
    jump = ["-A", "DOCKER-USER", "-j", chain]
    if not lines or lines[0] != jump:
        while _run([binary, "-w", "-C", "DOCKER-USER", "-j", chain]).returncode == 0:
            if _run([binary, "-w", "-D", "DOCKER-USER", "-j", chain]).returncode != 0:
                raise FirewallError("could not reorder the owned Docker firewall jump")
        if _run([binary, "-w", "-I", "DOCKER-USER", "1", "-j", chain]).returncode != 0:
            raise FirewallError("could not attach the owned chain to DOCKER-USER")
    if _run([binary, "-w", "-C", "DOCKER-USER", "-j", chain]).returncode != 0:
        raise FirewallError("Docker firewall jump verification failed")


def apply() -> None:
    if shutil.which("docker") is None or shutil.which("iptables") is None:
        raise FirewallError("Docker CLI or iptables is unavailable")
    info = _run(["docker", "info"])
    if info.returncode != 0 or not re.search(
        r"^\s*Firewall Backend:\s*iptables\s*$", info.stdout, re.IGNORECASE | re.MULTILINE
    ):
        raise FirewallError("Docker did not confirm its iptables firewall backend; refusing to guess")
    # The reported backend and the live chain must agree. Native nftables or
    # disabled Docker firewalling is not silently treated as equivalent.
    _install(
        "iptables",
        CHAIN4,
        [
            ["-i", BACKEND_BRIDGE, "-d", IMDS4, "-p", "tcp", "--dport", "80", "-j", "ACCEPT"],
            ["-d", IMDS4, "-j", "DROP"],
        ],
    )
    if shutil.which("ip6tables") and _run(["ip6tables", "-w", "-S", "DOCKER-USER"]).returncode == 0:
        _install("ip6tables", CHAIN6, [["-d", IMDS6, "-j", "DROP"]])


def remove() -> None:
    for binary, chain in (("iptables", CHAIN4), ("ip6tables", CHAIN6)):
        if shutil.which(binary) is None:
            continue
        if _run([binary, "-w", "-S", "DOCKER-USER"]).returncode == 0:
            while _run([binary, "-w", "-C", "DOCKER-USER", "-j", chain]).returncode == 0:
                if _run([binary, "-w", "-D", "DOCKER-USER", "-j", chain]).returncode != 0:
                    raise FirewallError("could not remove the owned Docker firewall jump")
        if _run([binary, "-w", "-F", chain]).returncode == 0:
            if _run([binary, "-w", "-X", chain]).returncode != 0:
                raise FirewallError("could not remove the owned Docker firewall chain")


def main(argv=None) -> int:
    args = argv or sys.argv[1:]
    operation = args[0] if args else "apply"
    if operation not in {"apply", "remove"}:
        print("usage: control-plane-imds-firewall.py [apply|remove]", file=sys.stderr)
        return 2
    try:
        if os.name == "posix" and os.geteuid() != 0:
            raise FirewallError("must run as root")
        apply() if operation == "apply" else remove()
    except FirewallError as error:
        print(f"Control-plane IMDS firewall failed: {error}", file=sys.stderr)
        return 1
    except Exception:
        print("Control-plane IMDS firewall failed: unexpected error", file=sys.stderr)
        return 1
    print(f"Control-plane IMDS firewall {operation} completed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
