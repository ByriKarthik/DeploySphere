#!/usr/bin/env python3
"""Refresh the DeploySphere ECR image-pull Secret without logging credentials."""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys


MANAGED_LABEL = "deploysphere.io/managed-by"
MANAGED_VALUE = "deploysphere"
SECRET_TYPE = "kubernetes.io/dockerconfigjson"
REGISTRY_PATTERN = re.compile(
    r"^[0-9]{12}\.dkr\.ecr\.[a-z0-9-]+\.amazonaws\.com(?:\.cn)?$"
)


class RefreshError(Exception):
    """Safe-to-log ECR refresh failure; never contains token or command output."""


def _command(runner, arguments, *, input_text=None):
    result = runner(
        arguments,
        input=input_text,
        capture_output=True,
        text=True,
        check=False,
    )
    return result


def _docker_config(registry: str, password: str) -> dict:
    auth = base64.b64encode(f"AWS:{password}".encode("utf-8")).decode("ascii")
    return {
        "auths": {
            registry: {
                "username": "AWS",
                "password": password,
                "auth": auth,
            }
        }
    }


def _secret_manifest(registry: str, password: str, namespace: str, secret_name: str) -> str:
    docker_config = json.dumps(_docker_config(registry, password), separators=(",", ":"))
    encoded_config = base64.b64encode(docker_config.encode("utf-8")).decode("ascii")
    manifest = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {
            "name": secret_name,
            "namespace": namespace,
            "labels": {MANAGED_LABEL: MANAGED_VALUE},
        },
        "type": SECRET_TYPE,
        "data": {".dockerconfigjson": encoded_config},
    }
    return json.dumps(manifest, separators=(",", ":"))


def refresh_secret(
    *,
    region: str,
    registry: str,
    namespace: str = "deploysphere",
    secret_name: str = "deploysphere-ecr",
    kubeconfig: str = "/etc/rancher/k3s/k3s.yaml",
    runner=None,
) -> None:
    runner = runner or subprocess.run
    if not region or not REGISTRY_PATTERN.fullmatch(registry):
        raise RefreshError("ECR region or registry configuration is invalid")
    if namespace != "deploysphere" or secret_name != "deploysphere-ecr":
        raise RefreshError("refresh target must match the configured DeploySphere namespace and Secret")

    aws = _command(
        runner,
        ["aws", "ecr", "get-login-password", "--region", region],
    )
    if aws.returncode != 0:
        raise RefreshError("AWS role could not obtain an ECR authorization token")
    password = aws.stdout.strip()
    if not password or "\n" in password or "\r" in password:
        raise RefreshError("ECR returned an invalid authorization token")

    kubectl_base = ["kubectl", "--kubeconfig", kubeconfig, "-n", namespace]
    existing = _command(
        runner,
        kubectl_base + ["get", "secret", secret_name, "-o", "json"],
    )
    if existing.returncode == 0:
        try:
            secret = json.loads(existing.stdout)
            metadata = secret["metadata"]
            if (
                metadata.get("name") != secret_name
                or metadata.get("namespace") != namespace
                or metadata.get("labels", {}).get(MANAGED_LABEL) != MANAGED_VALUE
                or secret.get("type") != SECRET_TYPE
            ):
                raise RefreshError("an existing Secret with this name is not DeploySphere-managed")
        except (KeyError, TypeError, json.JSONDecodeError) as error:
            raise RefreshError("existing Secret metadata could not be safely verified") from error
        verb = "apply"
        flags = ["--server-side", "--field-manager=deploysphere-ecr-refresh"]
    elif "notfound" in existing.stderr.replace(" ", "").lower() or "not found" in existing.stderr.lower():
        # Create is used for the absent case so a race cannot overwrite an
        # unrelated Secret created after the read.
        verb = "create"
        flags = []
    else:
        raise RefreshError("Kubernetes could not inspect the image-pull Secret")

    manifest = _secret_manifest(registry, password, namespace, secret_name)
    applied = _command(
        runner,
        kubectl_base + [verb] + flags + ["-f", "-"],
        input_text=manifest,
    )
    if applied.returncode != 0:
        raise RefreshError("Kubernetes did not accept the ECR Secret update")


def main(runner=None) -> int:
    try:
        refresh_secret(
            region=os.environ.get("AWS_REGION", "ap-southeast-2"),
            registry=os.environ.get("DEPLOYSPHERE_ECR_REGISTRY", ""),
            namespace=os.environ.get("DEPLOYSPHERE_KUBERNETES_NAMESPACE", "deploysphere"),
            secret_name=os.environ.get("DEPLOYSPHERE_KUBERNETES_IMAGE_PULL_SECRET", "deploysphere-ecr"),
            kubeconfig=os.environ.get("KUBECONFIG", "/etc/rancher/k3s/k3s.yaml"),
            runner=runner,
        )
    except RefreshError as error:
        print(f"DeploySphere ECR refresh failed: {error}", file=sys.stderr)
        return 1
    except Exception:
        print("DeploySphere ECR refresh failed: unexpected local or AWS error.", file=sys.stderr)
        return 1
    print("DeploySphere ECR image-pull Secret refreshed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
