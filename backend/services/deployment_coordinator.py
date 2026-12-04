"""Coordinate deployment reservations, provider operations, and MongoDB persistence."""

from datetime import datetime, timezone
from http.client import HTTPConnection
import re
import time
from typing import Literal
from uuid import uuid4
from urllib.parse import urlsplit

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError, PyMongoError

from backend.database.initialize import ACTIVE_DEPLOYMENT_STATUSES
from backend.services import deployment_provider, docker_runtime  # legacy test patch point
from backend.services.deployment_provider import (
    ApplicationProxyTarget,
    DeploymentInspection,
    DeploymentResourceIdentity,
    ProviderError,
)

IMAGE_TAG_PATTERN = re.compile(r"^deploysphere/build:[a-f0-9]{32}$")
IMAGE_ID_PATTERN = re.compile(r"^sha256:[a-f0-9]{64}$")
ECR_IMAGE_REFERENCE_PATTERN = re.compile(
    r"^[0-9]{12}\.dkr\.ecr\.[a-z0-9-]+\.amazonaws\.com(?:\.cn)?/[a-z0-9._/-]+@sha256:[a-f0-9]{64}$"
)
ERROR_CODE_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")
ATTEMPT_ID_PATTERN = re.compile(r"^[a-f0-9]{32}$")
RECONCILIATION_ERROR_CODE = "deployment_reconciled_failed"
RECONCILIATION_ERROR_MESSAGE = (
    "Manually reconciled as failed after the deployment container was verified as not running."
)
READINESS_ATTEMPTS = 5
DEFAULT_PROVIDER_TIMEOUT_SECONDS = 60
READINESS_REQUEST_TIMEOUT_SECONDS = 1
READINESS_RETRY_DELAY_SECONDS = 1
CHECKING_READY_RECOVERY_SECONDS = 60
HEALTH_PATH_PATTERN = re.compile(r"^/(?!/)[^\\\s\r\n\x00-\x1f\x7f#]{0,254}$")


class DeploymentRequestError(Exception):
    """A safe validation or state error suitable for an HTTP response."""

    def __init__(self, code: str, message: str, status_code: int):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


class DeploymentConflictError(Exception):
    """Another deployment owns the project reservation or an idempotency key conflict occurred."""

    def __init__(self, code: str, message: str, status_code: int = 409):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


class DeploymentStoreError(Exception):
    """MongoDB could not reserve or persist a deployment record."""


def _now() -> datetime:
    """Return a timezone-aware UTC timestamp."""
    return datetime.now(timezone.utc)


def _normalize_object_id(value: object, field_name: str, status_code: int = 400) -> ObjectId:
    if isinstance(value, ObjectId):
        return value
    if isinstance(value, str) and ObjectId.is_valid(value):
        return ObjectId(value)
    raise DeploymentRequestError(
        f"invalid_{field_name}",
        f"{field_name} must be a valid ObjectId.",
        status_code,
    )


def _validate_port(port: object) -> int:
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        raise DeploymentRequestError(
            "invalid_container_port",
            "container_port must be an integer from 1 to 65535.",
            422,
        )
    return port


def _validate_health_path(path: object) -> str:
    """Accept one bounded origin-form HTTP path, defaulting to the app root."""
    if path is None:
        return "/"
    if not isinstance(path, str) or len(path) > 255 or not HEALTH_PATH_PATTERN.fullmatch(path):
        raise DeploymentRequestError(
            "invalid_health_path",
            "health_path must be a local URL path beginning with one slash and no fragment or control characters.",
            422,
        )
    parsed = urlsplit(path)
    if (
        parsed.scheme
        or parsed.netloc
        or re.search(r"%(?![0-9a-fA-F]{2})", path)
        or not path.isascii()
    ):
        raise DeploymentRequestError(
            "invalid_health_path",
            "health_path must be a well-formed local URL path.",
            422,
        )
    return path


def _readiness_request(allocated_port: int, health_path: str) -> bool:
    """Make one bounded HTTP readiness request for local Docker mode."""
    connection = HTTPConnection(
        "127.0.0.1", allocated_port, timeout=READINESS_REQUEST_TIMEOUT_SECONDS
    )
    try:
        connection.request("GET", health_path, headers={"Connection": "close"})
        return 200 <= connection.getresponse().status < 300
    finally:
        connection.close()


def _check_readiness(
    allocated_port: int,
    health_path: str,
    *,
    resource: DeploymentResourceIdentity | None = None,
    project_id: ObjectId | None = None,
    deployment_id: ObjectId | None = None,
    container_port: int | None = None,
    provider=None,
) -> bool:
    """Poll readiness through the selected runtime provider."""
    for attempt in range(READINESS_ATTEMPTS):
        try:
            selected_provider = provider or deployment_provider.get_provider()
            result = selected_provider.readiness(
                allocated_port, health_path, resource=resource,
                project_id=project_id, deployment_id=deployment_id,
                application_port=container_port,
                fallback=_readiness_request,
            )
            if result.ready:
                return True
        except Exception:
            # Startup races and transient HTTP errors are retried within a fixed bound.
            pass
        if attempt + 1 < READINESS_ATTEMPTS:
            time.sleep(READINESS_RETRY_DELAY_SECONDS)
    return False


def _check_deployment_readiness(deployment: dict, allocated_port: int, health_path: str) -> bool:
    """Pass the stored runtime identity to provider readiness checks."""
    provider = _provider_for_deployment(deployment)
    if not provider.readiness_requires_resource():
        return _check_readiness(allocated_port, health_path)
    return _check_readiness(
        allocated_port, health_path,
        resource=_resource_identity(deployment),
        project_id=deployment.get("project_id"),
        deployment_id=deployment.get("_id"),
        container_port=deployment.get("container_port"),
        provider=provider,
    )


def _provider_for_name(provider_name: str):
    if provider_name == "docker":
        return deployment_provider.get_provider()
    return deployment_provider.get_provider(provider_name)


def _provider_for_deployment(deployment: dict):
    provider_name = deployment.get("provider", "docker")
    if not isinstance(provider_name, str):
        raise ValueError("Invalid stored deployment provider.")
    return _provider_for_name(provider_name)


def _resource_identity(deployment: dict) -> DeploymentResourceIdentity | None:
    """Read neutral identity first, falling back to legacy Docker fields."""
    has_provider = "provider" in deployment
    stored = deployment.get("resource") if has_provider else None
    if isinstance(stored, dict):
        resource_id = stored.get("id")
        name = stored.get("name")
        scope = stored.get("scope")
    elif deployment.get("provider", "docker") == "docker":
        resource_id = deployment.get("container_id")
        expected_name = f"deploysphere-{deployment.get('_id')}"
        name = deployment.get("container_name") or expected_name
        if name != expected_name:
            return None
        scope = None
    else:
        return None
    if not isinstance(resource_id, str) or not isinstance(name, str):
        return None
    identity = DeploymentResourceIdentity(
        provider=deployment.get("provider", "docker"),
        resource_id=resource_id,
        name=name,
        scope=scope,
    )
    try:
        selected_provider = _provider_for_name(identity.provider)
    except (ValueError, TypeError):
        return None
    return identity if identity.is_valid() and identity.provider == selected_provider.name else None


def _stored_resource(resource: DeploymentResourceIdentity) -> dict:
    value = {"id": resource.resource_id, "name": resource.name}
    if resource.scope is not None:
        value["scope"] = resource.scope
    return value


def _deployment_identity_filter(
    deployment: dict,
    *,
    expected_resources: tuple[DeploymentResourceIdentity | None, ...] | None = None,
) -> dict:
    """Build an atomic identity predicate, preferring neutral fields over legacy aliases."""
    query = {
        "_id": deployment.get("_id"),
        "project_id": deployment.get("project_id"),
        "attempt_id": deployment.get("attempt_id"),
    }
    provider_name = deployment.get("provider")
    if provider_name is None and "provider" not in deployment:
        # Old documents have no provider/resource and remain Docker records.
        query["provider"] = {"$exists": False}
        name = deployment.get("container_name")
        if isinstance(name, str):
            query["container_name"] = name
        else:
            query["container_name"] = {"$exists": False}
        container_id = deployment.get("container_id")
        query["container_id"] = (
            container_id if isinstance(container_id, str) else {"$exists": False}
        )
        return query

    if provider_name not in {"docker", "kubernetes"}:
        # An unknown provider can never match an operation's identity predicate.
        query["provider"] = "__invalid_provider__"
        return query
    query["provider"] = provider_name

    stored_resource = deployment.get("resource")
    if expected_resources is None:
        if isinstance(stored_resource, dict):
            expected_resources = (
                DeploymentResourceIdentity(
                    provider_name,
                    stored_resource.get("id"),
                    stored_resource.get("name"),
                    stored_resource.get("scope"),
                ),
            )
        else:
            query["resource"] = {"$exists": False}
            return query

    alternatives = []
    for resource in expected_resources:
        if resource is None:
            alternatives.append({"resource": {"$exists": False}})
            continue
        if not resource.is_valid() or resource.provider != provider_name:
            continue
        fields = {
            "resource.id": resource.resource_id,
            "resource.name": resource.name,
            "resource.scope": resource.scope
            if resource.scope is not None
            else {"$exists": False},
        }
        alternatives.append(fields)
    if not alternatives:
        query["resource.id"] = "__invalid_resource__"
    elif len(alternatives) == 1:
        query.update(alternatives[0])
    else:
        query["$or"] = alternatives
    return query


def _verified_runtime_identity(
    result: DeploymentInspection,
    project_id: ObjectId,
    deployment_id: ObjectId,
    resource: DeploymentResourceIdentity,
) -> bool:
    """Require the exact provider resource and its verified ownership."""
    try:
        selected_name = _provider_for_name(resource.provider).name
    except (ValueError, TypeError):
        return False
    return (
        result.outcome == "succeeded"
        and result.resource == resource
        and resource.provider == selected_name
        and result.identity_verified is True
    )


def _inspect_stored_container(
    deployment: dict,
    project_id: ObjectId,
    deployment_id: ObjectId,
    timeout_seconds: int,
) -> DeploymentInspection:
    """Inspect the stored provider resource; convert unexpected errors safely."""
    provider = _provider_for_deployment(deployment)
    resource = _resource_identity(deployment)
    if resource is None or not resource.is_valid():
        return DeploymentInspection(
            outcome="failed", resource=resource, identity_verified=False,
            error=ProviderError("missing_identity", "The stored deployment resource identity is invalid."),
        )
    try:
        return provider.inspect(
            resource, project_id, deployment_id, timeout_seconds
        )
    except Exception:
        return DeploymentInspection(
            outcome="indeterminate",
            resource=resource,
            error=ProviderError(
                "inspection_inconclusive",
                "The provider could not confirm the stored resource state.",
            ),
        )


def _save_readiness_result(
    database: Database,
    deployment: dict,
    *,
    expected_status: str,
    resource: DeploymentResourceIdentity,
    allocated_port: int,
    proxy_target: ApplicationProxyTarget,
    health_path: str,
) -> dict:
    """Persist checking_ready, run bounded HTTP polling, and CAS the final state."""
    deployment_id = deployment["_id"]
    project_id = deployment["project_id"]
    attempt_id = deployment["attempt_id"]
    now = _now()
    try:
        identity_filter = _deployment_identity_filter(deployment)
        identity_filter["status"] = expected_status
        checking = database.deployments.find_one_and_update(
            identity_filter,
            {"$set": {
                "status": "checking_ready",
                "allocated_port": allocated_port,
                "deployment_url": f"{proxy_target.scheme}://{proxy_target.host}:{proxy_target.port}",
                "health_path": health_path,
                "health_status": "pending",
                "updated_at": now,
            }},
            return_document=ReturnDocument.AFTER,
        )
    except PyMongoError as error:
        _emergency_mark_unknown(
            database.deployments,
            identity_document=deployment,
            expected_resources=(resource,),
            expected_statuses=(expected_status, "checking_ready"),
            code="mongodb_persistence_failed",
            message="Failed to persist readiness-check state after container start.",
        )
        raise DeploymentStoreError("MongoDB could not persist readiness-check state.") from error
    if checking is None:
        raise DeploymentConflictError(
            "deployment_superseded",
            "The deployment changed before readiness could be checked.",
        )

    try:
        ready = _check_deployment_readiness(deployment, allocated_port, health_path)
    except Exception:
        ready = False

    checked_at = _now()
    if ready:
        fields = {
            "status": "running",
            "health_status": "ready",
            "health_checked_at": checked_at,
            "started_at": checked_at,
            "updated_at": checked_at,
        }
        update = {"$set": fields, "$unset": {"error": ""}}
    else:
        fields = {
            "status": "unknown",
            "health_status": "failed",
            "health_checked_at": checked_at,
            "updated_at": checked_at,
            "error": {
                "code": "readiness_check_failed",
                "message": "The container is running, but its application did not pass the readiness check. The deployment remains reserved until it is reconciled.",
                "occurred_at": checked_at,
            },
        }
        update = {"$set": fields}

    try:
        identity_filter = _deployment_identity_filter(deployment)
        identity_filter["status"] = "checking_ready"
        completed = database.deployments.find_one_and_update(
            identity_filter,
            update,
            return_document=ReturnDocument.AFTER,
        )
    except PyMongoError as error:
        _emergency_mark_unknown(
            database.deployments,
            identity_document=deployment,
            expected_resources=(resource,),
            expected_statuses=("checking_ready", "unknown"),
            code="mongodb_persistence_failed",
            message="The readiness result could not be saved; deployment state remains reserved.",
        )
        raise DeploymentStoreError("MongoDB could not persist the readiness result.") from error
    if completed is None:
        raise DeploymentConflictError(
            "deployment_superseded",
            "The deployment changed while readiness was being checked.",
        )
    return completed


def _validate_idempotency_key(key: object) -> str:
    if not isinstance(key, str) or not (1 <= len(key) <= 128):
        raise DeploymentRequestError(
            "invalid_idempotency_key",
            "idempotency_key must be a non-empty string up to 128 characters.",
            422,
        )
    return key


def _validate_timeout(timeout: object) -> int:
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, int)
        or not (1 <= timeout <= 300)
    ):
        raise DeploymentRequestError(
            "invalid_timeout",
            "timeout_seconds must be an integer from 1 to 300.",
            422,
        )
    return timeout


def _safe_error(
    error: ProviderError | None,
    *,
    default_code: str,
    default_message: str,
    occurred_at: datetime,
) -> dict:
    if error is not None:
        raw_code = getattr(error, "code", default_code)
        code = raw_code if ERROR_CODE_PATTERN.fullmatch(str(raw_code)) and len(str(raw_code)) <= 64 else default_code
        message = str(getattr(error, "message", default_message))[:500]
    else:
        code = default_code
        message = default_message[:500]
    return {
        "code": code,
        "message": message,
        "occurred_at": occurred_at,
    }


def _emergency_mark_unknown(
    collection,
    *,
    identity_document: dict,
    expected_resources: tuple[DeploymentResourceIdentity | None, ...],
    expected_statuses: tuple[str, ...],
    code: str,
    message: str,
) -> None:
    """Best-effort update to record uncertainty without masking primary exceptions."""
    try:
        now = _now()
        fields: dict = {
            "status": "unknown",
            "error": {
                "code": code,
                "message": message[:500],
                "occurred_at": now,
            },
            "updated_at": now,
        }
        identity_filter = _deployment_identity_filter(
            identity_document, expected_resources=expected_resources
        )
        identity_filter["status"] = {"$in": expected_statuses}
        resource = next((item for item in expected_resources if item is not None), None)
        if resource is not None:
            fields["resource"] = _stored_resource(resource)
            if resource.provider == "docker":
                fields["container_id"] = resource.resource_id
                fields["container_name"] = resource.name
        collection.update_one(
            identity_filter,
            {"$set": fields},
        )
    except Exception:
        # If the emergency write fails, leave existing active state intact
        pass


def _update_status(
    collection,
    *,
    identity_document: dict,
    expected_status: str,
    target_status: str,
    extra_fields: dict | None = None,
    unset_fields: tuple[str, ...] = (),
    now: datetime,
) -> dict:
    """Change lifecycle status only while the complete stored identity matches."""
    fields = {"status": target_status, "updated_at": now}
    if extra_fields:
        fields.update(extra_fields)
    try:
        update = {"$set": fields}
        if unset_fields:
            update["$unset"] = {field: "" for field in unset_fields}
        identity_filter = _deployment_identity_filter(identity_document)
        identity_filter["status"] = expected_status
        updated = collection.find_one_and_update(
            identity_filter,
            update,
            return_document=ReturnDocument.AFTER,
        )
    except PyMongoError as error:
        raise DeploymentStoreError(
            f"MongoDB could not transition deployment to {target_status}."
        ) from error
    if updated is None:
        raise DeploymentConflictError(
            "deployment_superseded",
            f"The deployment attempt was superseded before reaching {target_status}.",
            409,
        )
    return updated


def _load_deployment_inputs(
    database: Database,
    project_id: ObjectId,
    image_build_id: ObjectId,
) -> tuple[dict, dict]:
    """Validate project and image build existence, ownership, and metadata."""
    try:
        project = database.projects.find_one({"_id": project_id})
    except PyMongoError as error:
        raise DeploymentStoreError("MongoDB could not load the project.") from error

    if project is None:
        raise DeploymentRequestError("project_not_found", "Project not found.", 404)

    try:
        build = database.image_builds.find_one({
            "_id": image_build_id,
            "project_id": project_id,
        })
    except PyMongoError as error:
        raise DeploymentStoreError("MongoDB could not load the image build.") from error

    if build is None:
        try:
            other_build = database.image_builds.find_one({"_id": image_build_id})
        except PyMongoError as error:
            raise DeploymentStoreError("MongoDB could not load the image build.") from error

        if other_build is not None:
            raise DeploymentRequestError(
                "image_build_mismatch",
                "The image build belongs to a different project.",
                409,
            )
        raise DeploymentRequestError("image_build_not_found", "Image build not found.", 404)

    if build.get("status") != "succeeded":
        raise DeploymentRequestError(
            "image_build_not_succeeded",
            "Only successfully built images can be deployed.",
            409,
        )

    image_tag = build.get("image_tag")
    if not isinstance(image_tag, str) or not IMAGE_TAG_PATTERN.fullmatch(image_tag):
        raise DeploymentRequestError(
            "invalid_image_tag",
            "The image build tag is invalid or corrupted.",
            409,
        )

    workspace_id = build.get("workspace_id")
    detection_id = build.get("detection_id")
    if not isinstance(workspace_id, ObjectId) or not isinstance(detection_id, ObjectId):
        raise DeploymentRequestError(
            "missing_build_metadata",
            "The image build lacks required workspace or detection metadata.",
            409,
        )

    return project, build


def _reserve_deployment(
    database: Database,
    project_id: ObjectId,
    build: dict,
    container_port: int,
    idempotency_key: str,
    health_path: str = "/",
    provider_name: str = "docker",
) -> tuple[dict, bool]:
    """Reserve a new deployment record or return an idempotent replay."""
    try:
        existing = database.deployments.find_one({
            "project_id": project_id,
            "idempotency_key": idempotency_key,
        })
    except PyMongoError as error:
        raise DeploymentStoreError("MongoDB could not check idempotency key.") from error

    if existing is not None:
        if (
            existing.get("image_build_id") == build["_id"]
            and existing.get("container_port") == container_port
            and existing.get("health_path", "/") == health_path
            and existing.get("provider", "docker") == provider_name
        ):
            return existing, True
        raise DeploymentConflictError(
            "idempotency_conflict",
            "The idempotency key was already used with different deployment parameters.",
            409,
        )

    deployment_id = ObjectId()
    attempt_id = uuid4().hex
    now = _now()
    if provider_name == "kubernetes":
        image_reference = build.get("ecr_image_reference")
        image_digest = build.get("ecr_image_digest")
        if (
            not isinstance(image_reference, str)
            or not ECR_IMAGE_REFERENCE_PATTERN.fullmatch(image_reference)
            or not isinstance(image_digest, str)
            or not IMAGE_ID_PATTERN.fullmatch(image_digest)
            or not image_reference.endswith(f"@{image_digest}")
        ):
            raise DeploymentRequestError(
                "ecr_image_required",
                "Kubernetes deployments require an image published to ECR by immutable digest.",
                409,
            )
    else:
        image_reference = build.get("image_id")
        if not isinstance(image_reference, str) or not IMAGE_ID_PATTERN.fullmatch(image_reference):
            # Older Docker builds may not have retained a local image ID.
            # Their unique generated tag remains the compatibility fallback.
            image_reference = build["image_tag"]
    record = {
        "_id": deployment_id,
        "project_id": project_id,
        "image_build_id": build["_id"],
        "workspace_id": build["workspace_id"],
        "detection_id": build["detection_id"],
        "attempt_id": attempt_id,
        "idempotency_key": idempotency_key,
        "status": "queued",
        "provider": provider_name,
        "commit_hash": build.get("commit_hash"),
        "image_reference": image_reference,
        "container_port": container_port,
        "health_path": health_path,
        "health_status": "pending",
        "created_at": now,
        "updated_at": now,
    }
    if provider_name == "docker":
        record["docker_image"] = build["image_tag"]

    try:
        database.deployments.insert_one(record)
        return record, False
    except DuplicateKeyError as error:
        try:
            existing = database.deployments.find_one({
                "project_id": project_id,
                "idempotency_key": idempotency_key,
            })
        except PyMongoError as store_error:
            raise DeploymentStoreError("MongoDB could not re-check idempotency key.") from store_error

        if existing is not None:
            if (
                existing.get("image_build_id") == build["_id"]
                and existing.get("container_port") == container_port
                and existing.get("health_path", "/") == health_path
                and existing.get("provider", "docker") == provider_name
            ):
                return existing, True
            raise DeploymentConflictError(
                "idempotency_conflict",
                "The idempotency key was already used with different deployment parameters.",
                409,
            ) from error

        raise DeploymentConflictError(
            "active_deployment_exists",
            "An active deployment already exists for this project.",
            409,
        ) from error
    except PyMongoError as error:
        raise DeploymentStoreError("MongoDB could not insert deployment reservation.") from error


def deploy_project(
    database: Database,
    project_id: ObjectId | str,
    image_build_id: ObjectId | str,
    container_port: int,
    idempotency_key: str,
    *,
    timeout_seconds: int = DEFAULT_PROVIDER_TIMEOUT_SECONDS,
    health_path: str = "/",
    provider: str = "docker",
) -> tuple[dict, bool]:
    """Validate, reserve, create, start, and persist one container deployment."""
    p_id = _normalize_object_id(project_id, "project_id", 400)
    b_id = _normalize_object_id(
        image_build_id, "image_build_id", 422 if image_build_id is None else 400
    )
    port = _validate_port(container_port)
    key = _validate_idempotency_key(idempotency_key)
    timeout = _validate_timeout(timeout_seconds)
    validated_health_path = _validate_health_path(health_path)
    if provider not in {"docker", "kubernetes"}:
        raise DeploymentRequestError("invalid_provider", "provider must be docker or kubernetes.", 422)
    selected_provider = _provider_for_name(provider)
    if not getattr(selected_provider, "available", True):
        raise DeploymentRequestError(
            "provider_unavailable",
            "Kubernetes deployment is an integration in progress and is not available yet.",
            501,
        )

    _, build = _load_deployment_inputs(database, p_id, b_id)
    reservation, is_replay = _reserve_deployment(
        database, p_id, build, port, key, validated_health_path, provider
    )
    if is_replay:
        return reservation, True

    deployment_id = reservation["_id"]
    attempt_id = reservation["attempt_id"]
    image_tag = build["image_tag"]
    provider_image_reference = (
        reservation["image_reference"] if provider == "kubernetes" else image_tag
    )

    # Stage A: Begin creation (queued -> creating)
    now = _now()
    try:
        identity_filter = _deployment_identity_filter(reservation)
        identity_filter["status"] = "queued"
        creating_doc = database.deployments.find_one_and_update(
            identity_filter,
            {"$set": {"status": "creating", "updated_at": now}},
            return_document=ReturnDocument.AFTER,
        )
    except PyMongoError as error:
        raise DeploymentStoreError("MongoDB could not transition deployment to creating state.") from error

    if creating_doc is None:
        raise DeploymentConflictError(
            "deployment_superseded",
            "The queued deployment attempt was superseded.",
            409,
        )

    # Stage B: Create container
    try:
        create_result = selected_provider.deploy(
            provider_image_reference, p_id, deployment_id, port, timeout
        )
    except Exception:
        create_result = DeploymentInspection(
            outcome="indeterminate",
            resource=None,
            application_port=port,
            error=ProviderError(
                "docker_outcome_indeterminate",
                "The deployment resource creation ended unexpectedly; its outcome is unknown.",
            ),
        )

    if create_result.outcome == "failed":
        now = _now()
        error_info = _safe_error(
            create_result.error,
            default_code="docker_command_failed",
            default_message="Docker could not create the container.",
            occurred_at=now,
        )
        return _update_status(
            database.deployments,
            identity_document=creating_doc,
            expected_status="creating",
            target_status="failed",
            extra_fields={"error": error_info},
            now=now,
        ), False

    if create_result.outcome == "indeterminate":
        now = _now()
        error_info = _safe_error(
            create_result.error,
            default_code="docker_outcome_indeterminate",
            default_message="The Docker container creation outcome is unknown.",
            occurred_at=now,
        )
        extra = {"error": error_info}
        if (
            create_result.resource
            and create_result.resource.is_valid()
            and create_result.resource.provider == provider
        ):
            extra["resource"] = _stored_resource(create_result.resource)
            if provider == "docker":
                extra["container_id"] = create_result.resource.resource_id
                extra["container_name"] = create_result.resource.name
        return _update_status(
            database.deployments,
            identity_document=creating_doc,
            expected_status="creating",
            target_status="unknown",
            extra_fields=extra,
            now=now,
        ), False

    # Stage C: Persist container identity before start (creating -> starting)
    resource = create_result.resource
    if resource is None or not resource.is_valid() or resource.provider != selected_provider.name:
        now = _now()
        error_info = {
            "code": "invalid_provider_response",
            "message": "The provider reported success but returned no valid resource identity.",
            "occurred_at": now,
        }
        return _update_status(
            database.deployments,
            identity_document=creating_doc,
            expected_status="creating",
            target_status="unknown",
            extra_fields={"error": error_info},
            now=now,
        ), False

    now = _now()
    try:
        identity_filter = _deployment_identity_filter(creating_doc)
        identity_filter["status"] = "creating"
        identity_fields = {"status": "starting", "resource": _stored_resource(resource), "updated_at": now}
        if provider == "docker":
            identity_fields["container_id"] = resource.resource_id
            identity_fields["container_name"] = resource.name
        starting_doc = database.deployments.find_one_and_update(
            identity_filter,
            {"$set": identity_fields},
            return_document=ReturnDocument.AFTER,
        )
    except PyMongoError as error:
        _emergency_mark_unknown(
            database.deployments,
            identity_document=creating_doc,
            expected_resources=(None, resource),
            expected_statuses=("creating", "starting"),
            code="mongodb_persistence_failed",
            message="Failed to persist provider resource identity before starting.",
        )
        raise DeploymentStoreError("MongoDB could not persist provider resource identity before start.") from error

    if starting_doc is None:
        raise DeploymentConflictError(
            "deployment_superseded",
            "The deployment attempt was superseded before start.",
            409,
        )

    # Stage D: Start container
    try:
        start_result = selected_provider.start(
            resource, p_id, deployment_id, timeout
        )
    except Exception:
        start_result = DeploymentInspection(
            outcome="indeterminate",
            resource=resource,
            application_port=port,
            error=ProviderError(
                "docker_outcome_indeterminate",
                "The deployment resource start operation ended unexpectedly; its outcome is unknown.",
            ),
        )

    exact_running_result = (
        _verified_runtime_identity(start_result, p_id, deployment_id, resource)
        and start_result.state == "running"
        and start_result.proxy_target is not None
        and start_result.proxy_target.is_valid()
    )
    if not exact_running_result:
        # A nonzero/uncertain CLI result may still have been accepted by Docker.
        # Inspect the stored full ID before deciding whether the reservation can
        # be released or the application should be checked for readiness.
        inspected = _inspect_stored_container(starting_doc, p_id, deployment_id, timeout)
        exact_inspection = _verified_runtime_identity(
            inspected, p_id, deployment_id, resource
        )
        if exact_inspection and inspected.state == "running" and inspected.proxy_target is not None and inspected.proxy_target.is_valid():
            start_result = inspected
        elif exact_inspection and inspected.state in {"created", "exited"}:
            now = _now()
            error_info = _safe_error(
                start_result.error,
                default_code="docker_command_failed",
                default_message="Docker did not start the verified container.",
                occurred_at=now,
            )
            return _update_status(
                database.deployments,
                identity_document=starting_doc,
                expected_status="starting",
                target_status="failed",
                extra_fields={"error": error_info},
                now=now,
            ), False
        else:
            now = _now()
            error_info = _safe_error(
                inspected.error or start_result.error,
                default_code="docker_outcome_indeterminate",
                default_message="Docker could not confirm the container start state.",
                occurred_at=now,
            )
            return _update_status(
                database.deployments,
                identity_document=starting_doc,
                expected_status="starting",
                target_status="unknown",
                extra_fields={"error": error_info, "health_status": "unknown"},
                now=now,
            ), False

    # Docker confirmed the exact owned container is running; only readiness can
    # now make the deployment running in MongoDB.
    if start_result.proxy_target is None or not start_result.proxy_target.is_valid():
        now = _now()
        error_info = {
            "code": "port_binding_unavailable",
            "message": "The running container's loopback port could not be verified.",
            "occurred_at": now,
        }
        return _update_status(
            database.deployments,
            identity_document=starting_doc,
            expected_status="starting",
            target_status="unknown",
            extra_fields={"error": error_info, "health_status": "unknown"},
            now=now,
        ), False

    return _save_readiness_result(
        database,
        starting_doc,
        expected_status="starting",
        resource=resource,
        allocated_port=start_result.proxy_target.port,
        proxy_target=start_result.proxy_target,
        health_path=validated_health_path,
    ), False


def get_deployment(
    database: Database,
    project_id: ObjectId | str,
    deployment_id: ObjectId | str,
) -> dict | None:
    """Load a deployment only when it belongs to the requested project."""
    try:
        p_id = _normalize_object_id(project_id, "project_id")
        d_id = _normalize_object_id(deployment_id, "deployment_id")
    except DeploymentRequestError:
        return None

    try:
        return database.deployments.find_one({"_id": d_id, "project_id": p_id})
    except PyMongoError as error:
        raise DeploymentStoreError("MongoDB query failed.") from error


def list_deployments(
    database: Database,
    project_id: ObjectId | str,
    skip: int = 0,
    limit: int = 50,
) -> list[dict]:
    """Return a bounded, newest-first page of deployment history."""
    p_id = _normalize_object_id(project_id, "project_id")
    if not isinstance(skip, int) or isinstance(skip, bool) or not (0 <= skip <= 10_000):
        raise DeploymentRequestError(
            "invalid_pagination", "skip must be an integer between 0 and 10000.", 422
        )
    if not isinstance(limit, int) or isinstance(limit, bool) or not (1 <= limit <= 100):
        raise DeploymentRequestError(
            "invalid_pagination", "limit must be an integer between 1 and 100.", 422
        )

    try:
        return list(
            database.deployments.find({"project_id": p_id})
            .sort("created_at", -1)
            .skip(skip)
            .limit(limit)
        )
    except PyMongoError as error:
        raise DeploymentStoreError("MongoDB query failed.") from error


def aggregate_deployment_status_counts(
    database: Database,
    project_id: ObjectId | str | None = None,
) -> list[dict]:
    """Count deployments by status, optionally limited to one project."""
    pipeline = []
    if project_id is not None:
        p_id = _normalize_object_id(project_id, "project_id")
        pipeline.append({"$match": {"project_id": p_id}})

    pipeline.extend(
        [
            {"$group": {"_id": "$status", "count": {"$sum": 1}}},
            {"$sort": {"_id": 1}},
            {"$project": {"_id": 0, "status": "$_id", "count": 1}},
        ]
    )

    try:
        return list(database.deployments.aggregate(pipeline))
    except PyMongoError as error:
        raise DeploymentStoreError("MongoDB query failed.") from error


def get_active_deployment(
    database: Database,
    project_id: ObjectId | str,
) -> dict | None:
    """Return the active deployment for a project, if one exists."""
    try:
        p_id = _normalize_object_id(project_id, "project_id")
    except DeploymentRequestError:
        return None

    try:
        return database.deployments.find_one({
            "project_id": p_id,
            "status": {"$in": list(ACTIVE_DEPLOYMENT_STATUSES)},
        })
    except PyMongoError as error:
        raise DeploymentStoreError("MongoDB query failed.") from error


def reconcile_unknown_deployment(
    database: Database,
    project_id: ObjectId | str,
    deployment_id: ObjectId | str,
    *,
    timeout_seconds: int = DEFAULT_PROVIDER_TIMEOUT_SECONDS,
) -> dict:
    """Safely reconcile unknown or crash-stuck readiness records after inspection."""
    p_id = _normalize_object_id(project_id, "project_id")
    d_id = _normalize_object_id(deployment_id, "deployment_id")
    timeout = _validate_timeout(timeout_seconds)
    try:
        deployment = database.deployments.find_one({"_id": d_id, "project_id": p_id})
    except PyMongoError as error:
        raise DeploymentStoreError("MongoDB could not load the deployment.") from error
    if deployment is None:
        raise DeploymentRequestError("deployment_not_found", "Deployment not found.", 404)
    current_status = deployment.get("status")
    if current_status not in {"unknown", "checking_ready"}:
        raise DeploymentConflictError(
            "deployment_reconciliation_conflict",
            "Only an unknown or interrupted readiness deployment can be reconciled.",
        )

    attempt_id = deployment.get("attempt_id")
    resource = _resource_identity(deployment)
    if (
        resource is None
        or not resource.is_valid()
        or not isinstance(attempt_id, str)
        or not ATTEMPT_ID_PATTERN.fullmatch(attempt_id)
    ):
        raise DeploymentConflictError(
            "deployment_identity_unavailable",
            "The stored deployment identity is incomplete or inconsistent; it remains reserved.",
        )

    now = _now()
    identity_filter = _deployment_identity_filter(deployment)
    identity_filter["status"] = current_status
    if current_status == "checking_ready":
        updated_at = deployment.get("updated_at")
        if isinstance(updated_at, datetime):
            comparable_updated_at = (
                updated_at.replace(tzinfo=timezone.utc)
                if updated_at.tzinfo is None
                else updated_at
            )
            if (now - comparable_updated_at).total_seconds() < CHECKING_READY_RECOVERY_SECONDS:
                raise DeploymentConflictError(
                    "readiness_check_in_progress",
                    "The readiness check was updated recently and may still be running. Try recovery again later.",
                )
        elif "updated_at" in deployment:
            raise DeploymentConflictError(
                "deployment_identity_unavailable",
                "The readiness record timestamp is invalid; its reservation remains active.",
            )
        identity_filter["updated_at"] = updated_at if "updated_at" in deployment else {"$exists": False}
        claim_update = {"$set": {"updated_at": now}}
    else:
        claim_update = {"$set": {
            "status": "checking_ready",
            "health_status": "pending",
            "updated_at": now,
        }}

    # This compare-and-set claims one recovery attempt. The age bound is only
    # used to avoid racing a live readiness request; Docker inspection, never
    # elapsed time, determines whether a container is safe to release.
    try:
        claimed = database.deployments.find_one_and_update(
            identity_filter,
            claim_update,
            return_document=ReturnDocument.AFTER,
        )
    except PyMongoError as error:
        raise DeploymentStoreError("MongoDB could not reserve deployment recovery.") from error
    if claimed is None:
        raise DeploymentConflictError(
            "deployment_reconciliation_conflict",
            "The deployment changed before recovery could be reserved.",
        )

    inspection = _inspect_stored_container(deployment, p_id, d_id, timeout)
    verified = _verified_runtime_identity(inspection, p_id, d_id, resource)
    if verified and inspection.state == "running" and inspection.proxy_target is not None and inspection.proxy_target.is_valid():
        try:
            health_path = _validate_health_path(claimed.get("health_path", "/"))
        except DeploymentRequestError:
            health_path = None
        if health_path is not None:
            return _save_readiness_result(
                database,
                claimed,
                expected_status="checking_ready",
                resource=resource,
                allocated_port=inspection.proxy_target.port,
                proxy_target=inspection.proxy_target,
                health_path=health_path,
            )

    confirmed_stopped = verified and inspection.state in {"created", "exited", "stopped"}
    confirmed_missing = (
        inspection.outcome == "failed"
        and inspection.error is not None
        and inspection.error.code in {"container_not_found", "resource_not_found"}
    )
    if confirmed_stopped or confirmed_missing:
        now = _now()
        try:
            identity_filter = _deployment_identity_filter(claimed)
            identity_filter["status"] = "checking_ready"
            reconciled = database.deployments.find_one_and_update(
                identity_filter,
                {
                    "$set": {
                        "status": "failed",
                        "health_status": "unknown",
                        "updated_at": now,
                        "error": {
                            "code": RECONCILIATION_ERROR_CODE,
                            "message": RECONCILIATION_ERROR_MESSAGE,
                            "occurred_at": now,
                        },
                    }
                },
                return_document=ReturnDocument.AFTER,
            )
        except PyMongoError as error:
            raise DeploymentStoreError("MongoDB could not reconcile the deployment.") from error
        if reconciled is None:
            raise DeploymentConflictError(
                "deployment_reconciliation_conflict",
                "The deployment changed during recovery; its reservation remains active.",
            )
        return reconciled

    now = _now()
    try:
        identity_filter = _deployment_identity_filter(claimed)
        identity_filter["status"] = "checking_ready"
        retained = database.deployments.find_one_and_update(
            identity_filter,
            {"$set": {
                "status": "unknown",
                "health_status": "unknown",
                "updated_at": now,
                "error": {
                    "code": "reconciliation_inconclusive",
                    "message": "Docker could not verify a safe deployment state. The active reservation remains in place.",
                    "occurred_at": now,
                },
            }},
            return_document=ReturnDocument.AFTER,
        )
    except PyMongoError as error:
        raise DeploymentStoreError("MongoDB could not retain the uncertain deployment state.") from error
    if retained is None:
        raise DeploymentConflictError(
            "deployment_reconciliation_conflict",
            "The deployment changed during recovery; its reservation remains active.",
        )
    return retained


def _complete_restart(
    database: Database,
    deployment: dict,
    runtime_result: DeploymentInspection,
    *,
    timeout_seconds: int,
) -> dict:
    """Resolve restart outcome from Docker and require application readiness."""
    deployment_id = deployment["_id"]
    project_id = deployment["project_id"]
    resource = _resource_identity(deployment)
    if resource is None or not resource.is_valid():
        raise DeploymentConflictError(
            "deployment_identity_unavailable",
            "The deployment does not have a valid stored container ID.",
        )

    result = runtime_result
    running_and_owned = (
        _verified_runtime_identity(result, project_id, deployment_id, resource)
        and result.state == "running"
        and result.proxy_target is not None
        and result.proxy_target.is_valid()
    )
    if not running_and_owned:
        # A failed CLI result is not evidence that restart was not accepted.
        result = _inspect_stored_container(
            deployment, project_id, deployment_id, timeout_seconds
        )
        inspection_owned = _verified_runtime_identity(
            result, project_id, deployment_id, resource
        )
        if inspection_owned and result.state in {"created", "exited", "stopped"}:
            now = _now()
            error = _safe_error(
                runtime_result.error,
                default_code="container_not_running",
                default_message="Docker confirmed the container is not running after restart.",
                occurred_at=now,
            )
            try:
                return _update_status(
                    database.deployments,
                    identity_document=deployment,
                    expected_status="restarting",
                    target_status="stopped",
                    extra_fields={
                        "stopped_at": now,
                        "health_status": "unknown",
                        "error": error,
                    },
                    unset_fields=("allocated_port", "deployment_url"),
                    now=now,
                )
            except DeploymentStoreError:
                _emergency_mark_unknown(
                    database.deployments,
                    identity_document=deployment,
                    expected_resources=(resource,),
                    expected_statuses=("restarting",),
                    code="mongodb_persistence_failed",
                    message=(
                        "Docker confirmed the container stopped after restart, but MongoDB "
                        "could not persist that result."
                    ),
                )
                raise

    if not (
        _verified_runtime_identity(result, project_id, deployment_id, resource)
        and result.state == "running"
        and result.proxy_target is not None
        and result.proxy_target.is_valid()
    ):
        now = _now()
        error = _safe_error(
            result.error or runtime_result.error,
            default_code="docker_outcome_indeterminate",
            default_message="Docker could not confirm the container state after restart.",
            occurred_at=now,
        )
        try:
            return _update_status(
                database.deployments,
                identity_document=deployment,
                expected_status="restarting",
                target_status="unknown",
                extra_fields={"error": error, "health_status": "unknown"},
                now=now,
            )
        except DeploymentStoreError:
            _emergency_mark_unknown(
                database.deployments,
                identity_document=deployment,
                expected_resources=(resource,),
                expected_statuses=("restarting",),
                code="mongodb_persistence_failed",
                message=(
                    "Docker could not confirm the restart outcome, and MongoDB could not "
                    "persist the uncertain state."
                ),
            )
            raise

    try:
        health_path = _validate_health_path(deployment.get("health_path", "/"))
    except DeploymentRequestError:
        now = _now()
        try:
            return _update_status(
                database.deployments,
                identity_document=deployment,
                expected_status="restarting",
                target_status="unknown",
                extra_fields={
                    "health_status": "unknown",
                    "error": {
                        "code": "invalid_stored_health_path",
                        "message": "The stored readiness path is invalid; the running container remains reserved.",
                        "occurred_at": now,
                    },
                },
                now=now,
            )
        except DeploymentStoreError:
            _emergency_mark_unknown(
                database.deployments,
                identity_document=deployment,
                expected_resources=(resource,),
                expected_statuses=("restarting",),
                code="mongodb_persistence_failed",
                message=(
                    "The running container has an invalid readiness path, and MongoDB "
                    "could not persist the uncertain deployment state."
                ),
            )
            raise

    return _save_readiness_result(
        database,
        deployment,
        expected_status="restarting",
        resource=resource,
        allocated_port=result.proxy_target.port,
        proxy_target=result.proxy_target,
        health_path=health_path,
    )


def _operate_deployment(
    database: Database,
    project_id: ObjectId | str,
    deployment_id: ObjectId | str,
    *,
    operation: Literal["stop", "restart"],
    timeout_seconds: int = DEFAULT_PROVIDER_TIMEOUT_SECONDS,
) -> dict:
    """Run one safe lifecycle operation on a project-owned deployment."""
    deployment = get_deployment(database, project_id, deployment_id)
    if deployment is None:
        raise DeploymentRequestError("deployment_not_found", "Deployment not found.", 404)

    original_status = deployment.get("status")
    allowed_statuses = {
        "stop": ("running",),
        "restart": ("running", "stopped"),
    }
    if operation not in allowed_statuses:
        raise ValueError("Unsupported deployment operation.")
    if original_status not in allowed_statuses[operation]:
        action = "stopped" if operation == "stop" else "restarted"
        raise DeploymentConflictError(
            "invalid_deployment_state",
            f"A deployment in {original_status!r} state cannot be {action}.",
        )

    attempt_id = deployment.get("attempt_id")
    resource = _resource_identity(deployment)
    if (
        not isinstance(attempt_id, str)
        or not attempt_id
        or resource is None
        or not resource.is_valid()
    ):
        raise DeploymentConflictError(
            "deployment_identity_unavailable",
            "The deployment does not have a valid persisted container identity.",
        )

    transitional_status = "stopping" if operation == "stop" else "restarting"
    deployment_id_value = deployment["_id"]
    project_id_value = deployment["project_id"]
    now = _now()
    try:
        _update_status(
            database.deployments,
            identity_document=deployment,
            expected_status=original_status,
            target_status=transitional_status,
            now=now,
        )
    except DeploymentStoreError as error:
        if isinstance(error.__cause__, DuplicateKeyError):
            raise DeploymentConflictError(
                "active_deployment_exists",
                "Another active deployment already exists for this project.",
            ) from error
        raise

    try:
        provider = _provider_for_deployment(deployment)
        if operation == "stop":
            result = provider.stop(
                resource, project_id_value, deployment_id_value, timeout_seconds
            )
        else:
            result = provider.restart(
                resource, project_id_value, deployment_id_value, timeout_seconds
            )
    except Exception:
        result = DeploymentInspection(
            outcome="indeterminate",
            resource=resource,
            error=ProviderError(
                "docker_outcome_indeterminate",
                f"The deployment provider {operation} outcome could not be confirmed.",
            ),
        )

    if operation == "restart":
        return _complete_restart(
            database,
            deployment,
            result,
            timeout_seconds=timeout_seconds,
        )

    succeeded = (
        result.outcome == "succeeded"
        and result.identity_verified is True
        and result.resource == resource
        and (
            result.state in {"exited", "stopped"}
            if operation == "stop"
            else result.state == "running"
        )
        and (
            operation == "stop"
            or (result.proxy_target is not None and result.proxy_target.is_valid())
        )
    )
    outcome_known_failed = result.outcome == "failed" and result.identity_verified is not False
    if succeeded:
        target_status = "stopped" if operation == "stop" else "running"
        extra_fields = (
            {"stopped_at": _now()}
            if operation == "stop"
            else {
                "allocated_port": result.proxy_target.port,
                "deployment_url": f"{result.proxy_target.scheme}://{result.proxy_target.host}:{result.proxy_target.port}",
                "started_at": _now(),
            }
        )
        unset_fields = (
            ("allocated_port", "deployment_url", "error")
            if operation == "stop"
            else ("stopped_at", "error")
        )
    elif outcome_known_failed:
        target_status = original_status
        extra_fields = {
            "error": _safe_error(
                result.error,
                default_code="docker_command_failed",
                default_message=f"Docker could not {operation} the container.",
                occurred_at=_now(),
            )
        }
        unset_fields = ()
    else:
        target_status = "unknown"
        extra_fields = {
            "error": _safe_error(
                result.error,
                default_code="docker_outcome_indeterminate",
                default_message=f"The Docker {operation} outcome is unknown.",
                occurred_at=_now(),
            )
        }
        unset_fields = ("allocated_port", "deployment_url")

    try:
        return _update_status(
            database.deployments,
            identity_document=deployment,
            expected_status=transitional_status,
            target_status=target_status,
            extra_fields=extra_fields,
            unset_fields=unset_fields,
            now=_now(),
        )
    except DeploymentStoreError:
        _emergency_mark_unknown(
            database.deployments,
            identity_document=deployment,
            expected_resources=(resource,),
            expected_statuses=(transitional_status,),
            code="mongodb_persistence_failed",
            message=f"Failed to persist deployment state after Docker {operation}.",
        )
        raise


def stop_deployment(
    database: Database,
    project_id: ObjectId | str,
    deployment_id: ObjectId | str,
    *,
    timeout_seconds: int = DEFAULT_PROVIDER_TIMEOUT_SECONDS,
) -> dict:
    """Stop a running deployment without removing its container."""
    return _operate_deployment(
        database,
        project_id,
        deployment_id,
        operation="stop",
        timeout_seconds=timeout_seconds,
    )


def restart_deployment(
    database: Database,
    project_id: ObjectId | str,
    deployment_id: ObjectId | str,
    *,
    timeout_seconds: int = DEFAULT_PROVIDER_TIMEOUT_SECONDS,
) -> dict:
    """Restart a running or stopped deployment without recreating its container."""
    return _operate_deployment(
        database,
        project_id,
        deployment_id,
        operation="restart",
        timeout_seconds=timeout_seconds,
    )
