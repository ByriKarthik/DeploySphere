#!/usr/bin/env python3
"""Build a restricted kubeconfig from operator-provided token and public CA files."""

from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
import ipaddress
import json
import os
from pathlib import Path
import re
import sys
import time


TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9._~-]+$")
BASE64_PATTERN = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")


class KubeconfigBuildError(Exception):
    pass


def build_kubeconfig(token: str, ca_data: str, workload_ip: str, *, now: int | None = None) -> tuple[str, int]:
    try:
        address = ipaddress.ip_address(workload_ip)
    except ValueError as error:
        raise KubeconfigBuildError("workload API address must be a private IPv4 address") from error
    if (
        not isinstance(address, ipaddress.IPv4Address)
        or not address.is_private
        or address.is_loopback
        or address.is_link_local
    ):
        raise KubeconfigBuildError("workload API address must be a private IPv4 address")

    token = token.strip()
    ca_data = "".join(ca_data.split())
    if not TOKEN_PATTERN.fullmatch(token) or not BASE64_PATTERN.fullmatch(ca_data):
        raise KubeconfigBuildError("token or Kubernetes CA data has an invalid format")
    try:
        claims = token.split(".")[1]
        payload = json.loads(base64.urlsafe_b64decode(claims + "=" * (-len(claims) % 4)))
        expiration = int(payload["exp"])
    except (IndexError, KeyError, ValueError, TypeError, json.JSONDecodeError) as error:
        raise KubeconfigBuildError("service-account token does not contain a valid expiration") from error
    current_time = int(time.time()) if now is None else now
    if payload.get("sub") != "system:serviceaccount:deploysphere:deploysphere-backend":
        raise KubeconfigBuildError("token does not belong to the DeploySphere backend ServiceAccount")
    if expiration <= current_time:
        raise KubeconfigBuildError("service-account token is already expired")
    try:
        base64.b64decode(ca_data, validate=True)
    except ValueError as error:
        raise KubeconfigBuildError("Kubernetes CA data is invalid") from error

    server = f"https://{address}:6443"
    config = f"""apiVersion: v1
kind: Config
clusters:
- name: deploysphere-k3s
  cluster:
    certificate-authority-data: {ca_data}
    server: {server}
contexts:
- name: deploysphere
  context:
    cluster: deploysphere-k3s
    user: deploysphere-backend
    namespace: deploysphere
current-context: deploysphere
users:
- name: deploysphere-backend
  user:
    token: {token}
"""
    return config, expiration


def write_restricted_file(path: Path, content: str) -> None:
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(path.parent, 0o700)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
    finally:
        if os.name == "posix":
            os.chmod(path, 0o600)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--token-file", required=True)
    parser.add_argument("--ca-data-file", required=True)
    parser.add_argument("--workload-private-ip", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args(argv)
    try:
        config, expiration = build_kubeconfig(
            Path(args.token_file).read_text(encoding="utf-8"),
            Path(args.ca_data_file).read_text(encoding="ascii"),
            args.workload_private_ip,
        )
        write_restricted_file(Path(args.output), config)
    except (OSError, UnicodeError, KubeconfigBuildError):
        print("Restricted kubeconfig generation failed; credential contents were not displayed.", file=sys.stderr)
        return 1
    expiry_text = datetime.fromtimestamp(expiration, timezone.utc).isoformat()
    print(f"Restricted kubeconfig created. Token expires at {expiry_text} UTC.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
