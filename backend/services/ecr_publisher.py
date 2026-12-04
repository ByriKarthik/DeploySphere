"""Publish an existing local DeploySphere image to a configured ECR repository."""

import base64
from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Callable
from urllib.parse import urlsplit

from bson import ObjectId


LOCAL_IMAGE_TAG_PATTERN = re.compile(r"^deploysphere/build:[a-f0-9]{32}$")
BUILD_TAG_PATTERN = re.compile(r"^build-[a-f0-9]{24}$")
DIGEST_PATTERN = re.compile(r"^sha256:[a-f0-9]{64}$")
REPOSITORY_URI_PATTERN = re.compile(
    r"^(?P<registry>[0-9]{12}\.dkr\.ecr\.(?P<region>[a-z0-9-]+)\.amazonaws\.com(?:\.cn)?)/"
    r"(?P<repository>[a-z0-9]+(?:[._/-][a-z0-9]+)*)$"
)
PUSH_DIGEST_PATTERN = re.compile(r"(?m)^\s*digest:\s*(sha256:[a-f0-9]{64})\s*$")


class ECRPublishError(Exception):
    """A safe ECR publishing failure with a stable code for API responses."""

    def __init__(self, code: str, message: str, *, status_code: int = 502):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True)
class ECRPublishResult:
    repository_uri: str
    image_tag: str
    digest: str
    image_reference: str
    already_published: bool = False


def _configuration() -> tuple[str, str, re.Match]:
    region = (
        os.getenv("DEPLOYSPHERE_ECR_REGION", "").strip()
        or os.getenv("AWS_REGION", "").strip()
        or os.getenv("AWS_DEFAULT_REGION", "").strip()
    )
    repository_uri = os.getenv("DEPLOYSPHERE_ECR_REPOSITORY_URI", "").strip().rstrip("/")
    match = REPOSITORY_URI_PATTERN.fullmatch(repository_uri)
    if not region or not repository_uri or match is None:
        raise ECRPublishError(
            "ecr_configuration_missing",
            "Configure DEPLOYSPHERE_ECR_REGION and a valid DEPLOYSPHERE_ECR_REPOSITORY_URI.",
            status_code=503,
        )
    if match.group("region") != region:
        raise ECRPublishError(
            "ecr_region_mismatch",
            "The ECR repository URI region does not match the configured ECR region.",
            status_code=503,
        )
    return region, repository_uri, match


def _client_for_region(region: str):
    try:
        import boto3
    except ImportError as error:
        raise ECRPublishError(
            "ecr_sdk_unavailable",
            "The AWS SDK is not installed in the backend runtime.",
            status_code=503,
        ) from error
    try:
        return boto3.Session().client("ecr", region_name=region)
    except Exception as error:
        raise _aws_error(error, "ecr_authentication_failed") from error


def _aws_error(error: Exception, default_code: str) -> ECRPublishError:
    name = type(error).__name__
    response = getattr(error, "response", None)
    error_code = (
        response.get("Error", {}).get("Code")
        if isinstance(response, dict)
        else None
    )
    if name in {"NoCredentialsError", "PartialCredentialsError", "InvalidConfigError"}:
        return ECRPublishError(
            "ecr_authentication_failed",
            "AWS credentials could not be resolved from the configured credential chain.",
            status_code=503,
        )
    if name in {"EndpointConnectionError", "ConnectTimeoutError", "ReadTimeoutError", "ConnectionClosedError"}:
        return ECRPublishError(
            "ecr_network_error",
            "The backend could not reach the ECR service.",
            status_code=502,
        )
    if error_code == "RepositoryNotFoundException":
        return ECRPublishError(
            "ecr_repository_not_found",
            "The configured ECR repository does not exist or is not accessible.",
            status_code=503,
        )
    if error_code in {"ImageNotFoundException", "ImageNotFound"}:
        return ECRPublishError(
            "ecr_image_not_found",
            "The requested image tag is not present in ECR.",
            status_code=404,
        )
    return ECRPublishError(
        default_code,
        "The ECR operation failed. Check the repository, IAM policy, and network access.",
        status_code=502,
    )


def _repository_name(client, repository_uri: str, repository_match: re.Match) -> None:
    try:
        response = client.describe_repositories(
            repositoryNames=[repository_match.group("repository")]
        )
    except Exception as error:
        raise _aws_error(error, "ecr_repository_unavailable") from error
    repositories = response.get("repositories", [])
    if not repositories or repositories[0].get("repositoryUri") != repository_uri:
        raise ECRPublishError(
            "ecr_repository_mismatch",
            "The configured ECR repository URI did not match the repository returned by AWS.",
            status_code=503,
        )
    if repositories[0].get("imageTagMutability") != "IMMUTABLE":
        raise ECRPublishError(
            "ecr_repository_not_immutable",
            "Configure the ECR repository with immutable image tags before publishing.",
            status_code=503,
        )


def _existing_digest(client, repository: str, image_tag: str) -> str | None:
    try:
        response = client.describe_images(
            repositoryName=repository,
            imageIds=[{"imageTag": image_tag}],
        )
    except Exception as error:
        if type(error).__name__ == "ClientError":
            response_error = getattr(error, "response", {})
            code = response_error.get("Error", {}).get("Code")
            if code in {"ImageNotFoundException", "ImageNotFound"}:
                return None
        raise _aws_error(error, "ecr_image_lookup_failed") from error
    details = response.get("imageDetails", [])
    if not details:
        return None
    digest = details[0].get("imageDigest")
    if not isinstance(digest, str) or not DIGEST_PATTERN.fullmatch(digest):
        raise ECRPublishError(
            "ecr_invalid_digest",
            "ECR returned an invalid image digest.",
            status_code=502,
        )
    return digest


def _docker_environment(config_directory: str) -> dict[str, str]:
    allowed = {
        "PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "WINDIR", "COMSPEC",
        "TEMP", "TMP", "DOCKER_HOST",
    }
    environment = {key: value for key, value in os.environ.items() if key in allowed}
    environment["DOCKER_CONFIG"] = config_directory
    return environment


def _docker_run(
    command: list[str],
    *,
    environment: dict[str, str],
    runner: Callable | None,
    input_text: str | None = None,
) -> subprocess.CompletedProcess:
    run = runner or subprocess.run
    try:
        return run(
            command,
            input=input_text,
            text=True,
            capture_output=True,
            timeout=300,
            check=False,
            env=environment,
        )
    except FileNotFoundError as error:
        raise ECRPublishError(
            "docker_unavailable", "The Docker CLI is not available to the backend.", status_code=503
        ) from error
    except subprocess.TimeoutExpired as error:
        raise ECRPublishError(
            "ecr_network_error", "The Docker registry operation timed out.", status_code=502
        ) from error
    except OSError as error:
        raise ECRPublishError(
            "docker_unavailable", "The Docker CLI could not be started safely.", status_code=503
        ) from error


def _docker_failure_code(output: object) -> tuple[str, str]:
    details = output if isinstance(output, str) else ""
    lowered = details.lower()
    network_markers = (
        "timeout", "connection refused", "connection reset", "network is unreachable",
        "no such host", "temporary failure", "tls handshake", "i/o timeout",
        "unexpected eof", "context deadline exceeded", "error during connect",
        "failed to connect", "cannot connect",
    )
    if any(marker in lowered for marker in network_markers):
        return "ecr_network_error", "The Docker client could not reach the ECR registry."
    return "ecr_push_failed", "Docker could not push the image to ECR."


def publish_image(
    local_image_tag: str,
    build_id: ObjectId | str,
    *,
    ecr_client=None,
    docker_runner: Callable | None = None,
) -> ECRPublishResult:
    """Tag and push one already-built local image, returning its ECR digest ref.

    AWS credentials are resolved only by the boto3 default credential chain.
    Docker login receives its password on stdin and uses a temporary config
    directory, which is removed after this operation.
    """
    if not isinstance(local_image_tag, str) or not LOCAL_IMAGE_TAG_PATTERN.fullmatch(local_image_tag):
        raise ECRPublishError("invalid_local_image", "The local image tag is invalid.", status_code=422)
    build_value = str(build_id)
    if not re.fullmatch(r"[a-f0-9]{24}", build_value):
        raise ECRPublishError("invalid_build_id", "The image-build ID is invalid.", status_code=422)

    region, repository_uri, parsed = _configuration()
    client = ecr_client or _client_for_region(region)
    repository = parsed.group("repository")
    registry = parsed.group("registry")
    _repository_name(client, repository_uri, parsed)

    tag = f"build-{build_value}"
    if not BUILD_TAG_PATTERN.fullmatch(tag):
        raise ECRPublishError("invalid_build_id", "The image-build ID is invalid.", status_code=422)
    existing_digest = _existing_digest(client, repository, tag)
    if existing_digest:
        return ECRPublishResult(
            repository_uri, tag, existing_digest,
            f"{repository_uri}@{existing_digest}", already_published=True,
        )

    try:
        auth_data = client.get_authorization_token(registryIds=[registry.split(".", 1)[0]])
        authorization = auth_data.get("authorizationData", [])[0]
        decoded = base64.b64decode(authorization["authorizationToken"], validate=True).decode("utf-8")
        username, password = decoded.split(":", 1)
        endpoint = urlsplit(authorization["proxyEndpoint"])
        if username != "AWS" or endpoint.hostname != registry or not password:
            raise ValueError("unexpected ECR authorization response")
    except ECRPublishError:
        raise
    except Exception as error:
        raise _aws_error(error, "ecr_authentication_failed") from error

    remote_tag = f"{repository_uri}:{tag}"
    try:
        with tempfile.TemporaryDirectory(prefix="deploysphere-ecr-") as docker_config:
            environment = _docker_environment(docker_config)
            login = _docker_run(
                ["docker", "login", "--username", username, "--password-stdin", registry],
                environment=environment,
                runner=docker_runner,
                input_text=password,
            )
            if login.returncode != 0:
                failure_code, failure_message = _docker_failure_code(
                    f"{login.stderr or ''}\n{login.stdout or ''}"
                )
                if failure_code == "ecr_push_failed":
                    failure_code, failure_message = (
                        "ecr_authentication_failed",
                        "Docker could not authenticate to the configured ECR registry.",
                    )
                raise ECRPublishError(
                    failure_code,
                    failure_message,
                    status_code=502,
                )

            tag_result = _docker_run(
                ["docker", "tag", local_image_tag, remote_tag],
                environment=environment,
                runner=docker_runner,
            )
            if tag_result.returncode != 0:
                raise ECRPublishError(
                    "ecr_tag_failed", "Docker could not tag the existing local image for ECR."
                )

            push = _docker_run(
                ["docker", "push", remote_tag],
                environment=environment,
                runner=docker_runner,
            )
            if push.returncode != 0:
                # A previous attempt may have completed the immutable push
                # before the client lost its response. Recover by its unique tag.
                recovered_digest = _existing_digest(client, repository, tag)
                if recovered_digest:
                    return ECRPublishResult(
                        repository_uri, tag, recovered_digest,
                        f"{repository_uri}@{recovered_digest}", already_published=True,
                    )
                failure_code, failure_message = _docker_failure_code(
                    f"{push.stderr or ''}\n{push.stdout or ''}"
                )
                raise ECRPublishError(
                    failure_code, failure_message
                )
            digest = None
            output = f"{push.stdout or ''}\n{push.stderr or ''}"
            match = PUSH_DIGEST_PATTERN.search(output)
            if match:
                digest = match.group(1)
            digest = digest or _existing_digest(client, repository, tag)
            if digest is None:
                raise ECRPublishError(
                    "ecr_digest_unavailable",
                    "The push completed, but ECR did not return an immutable image digest.",
                )
            return ECRPublishResult(
                repository_uri, tag, digest,
                f"{repository_uri}@{digest}",
            )
    except ECRPublishError:
        raise
