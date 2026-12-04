#!/usr/bin/env python3
"""Fetch the restricted kubeconfig from SSM and atomically publish it for Compose."""

from __future__ import annotations

import base64
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time


MAX_STANDARD_PARAMETER_BYTES = 4096
DEFAULT_OUTPUT = "/run/deploysphere/kubernetes/kubeconfig"
TOKEN_LINE = re.compile(r"^\s+token:\s*[^\s#]+\s*$", re.MULTILINE)
CA_LINE = re.compile(r"^\s+certificate-authority-data:\s*[A-Za-z0-9+/=]+\s*$", re.MULTILINE)
TOKEN_VALUE = re.compile(r"^\s+token:\s*([^\s#]+)\s*$", re.MULTILINE)


class SyncError(Exception):
    """Safe-to-log kubeconfig sync failure; messages never contain credentials."""


def validate_kubeconfig(value: str, workload_ip: str) -> bytes:
    try:
        address = ipaddress.ip_address(workload_ip)
    except ValueError as error:
        raise SyncError("invalid configured workload address") from error
    if (
        not isinstance(address, ipaddress.IPv4Address)
        or not address.is_private
        or address.is_loopback
        or address.is_link_local
    ):
        raise SyncError("invalid configured workload address")

    encoded = value.encode("utf-8")
    if not encoded or len(encoded) > MAX_STANDARD_PARAMETER_BYTES or b"\x00" in encoded:
        raise SyncError("parameter value is empty, invalid, or larger than Standard SecureString")
    if (
        "insecure-skip-tls-verify: true" in value.lower()
        or re.search(r"^\s+exec:", value, re.MULTILINE)
        or re.search(r"^\s+client-key-data:", value, re.MULTILINE)
    ):
        raise SyncError("kubeconfig disables TLS verification or uses an exec credential plugin")

    expected_server = f"server: https://{address}:6443"
    servers = re.findall(r"^\s+server:\s*\S+\s*$", value, re.MULTILINE)
    ca_lines = CA_LINE.findall(value)
    token_values = TOKEN_VALUE.findall(value)
    if (
        "apiVersion: v1" not in value
        or "kind: Config" not in value
        or len(servers) != 1
        or servers[0].strip() != expected_server
        or len(ca_lines) != 1
        or len(token_values) != 1
        or not TOKEN_LINE.search(value)
    ):
        raise SyncError("kubeconfig does not match the configured private API endpoint or token format")
    ca_data = ca_lines[0].split(":", 1)[1].strip()
    try:
        base64.b64decode(ca_data, validate=True)
        jwt_payload = token_values[0].split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(jwt_payload + "=" * (-len(jwt_payload) % 4)))
        expiration = int(claims["exp"])
    except (ValueError, IndexError, KeyError, TypeError, json.JSONDecodeError) as error:
        raise SyncError("kubeconfig CA or ServiceAccount token is invalid") from error
    if (
        claims.get("sub") != "system:serviceaccount:deploysphere:deploysphere-backend"
        or expiration <= int(time.time())
    ):
        raise SyncError("kubeconfig ServiceAccount identity is wrong or expired")
    return encoded


def write_atomically(value: bytes, destination: Path) -> bool:
    destination = Path(destination)
    parent = destination.parent
    staging_dir = parent.parent
    staging_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(staging_dir, 0o700)
    os.chmod(parent, 0o700)
    if os.name == "posix":
        os.chown(staging_dir, 0, 0)
        os.chown(parent, 0, 0)

    if destination.is_file() and destination.read_bytes() == value:
        os.chmod(destination, 0o600)
        if os.name == "posix":
            os.chown(destination, 0, 0)
        return False

    descriptor, temporary_name = tempfile.mkstemp(prefix=".kubeconfig-", dir=staging_dir)
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name == "posix":
            os.chown(temporary, 0, 0)
        os.replace(temporary, destination)
        os.chmod(destination, 0o600)
        return True
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def sync_kubeconfig(
    *,
    parameter_name: str,
    region: str,
    workload_ip: str,
    destination: str | Path = DEFAULT_OUTPUT,
    runner=subprocess.run,
) -> bool:
    if not parameter_name.startswith("/") or not region:
        raise SyncError("required non-secret SSM configuration is missing")
    result = runner(
        [
            "aws", "ssm", "get-parameter", "--name", parameter_name,
            "--with-decryption", "--query", "Parameter.Value", "--output", "text",
            "--region", region,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise SyncError("SSM parameter retrieval failed")
    content = validate_kubeconfig(result.stdout, workload_ip)
    return write_atomically(content, Path(destination))


def main() -> int:
    try:
        if os.name == "posix" and os.geteuid() != 0:
            raise SyncError("must run as root to protect the kubeconfig file")
        changed = sync_kubeconfig(
            parameter_name=os.environ.get(
                "DEPLOYSPHERE_KUBECONFIG_PARAMETER", "/deploysphere/k3s/control-plane-kubeconfig"
            ),
            region=os.environ.get("AWS_REGION", "ap-southeast-2"),
            workload_ip=os.environ.get("DEPLOYSPHERE_KUBERNETES_NODE_IP", ""),
            destination=os.environ.get("DEPLOYSPHERE_KUBECONFIG_OUTPUT", DEFAULT_OUTPUT),
        )
    except SyncError as error:
        print(f"DeploySphere kubeconfig sync failed: {error}", file=sys.stderr)
        return 1
    except Exception:
        print("DeploySphere kubeconfig sync failed: unexpected local or AWS error.", file=sys.stderr)
        return 1
    print("DeploySphere kubeconfig synchronized." if changed else "DeploySphere kubeconfig is current.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
