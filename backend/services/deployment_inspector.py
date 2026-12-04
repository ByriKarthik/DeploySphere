"""Read-only startup inspection of active deployment/container state."""

import logging
import re
from collections import Counter

from bson import ObjectId
from pymongo.errors import PyMongoError

from backend.database.initialize import ACTIVE_DEPLOYMENT_STATUSES
from backend.services import deployment_provider, docker_runtime  # legacy test patch point
from backend.services.deployment_provider import (
    DeploymentInspection,
    DeploymentResourceIdentity,
    ProviderError,
)


logger = logging.getLogger(__name__)
ATTEMPT_ID_PATTERN = re.compile(r"^[a-f0-9]{32}$")
INSPECTION_PROJECTION = {
    "_id": 1,
    "project_id": 1,
    "status": 1,
    "provider": 1,
    "resource": 1,
    "image_reference": 1,
    "container_id": 1,
    "container_name": 1,
    "attempt_id": 1,
    "container_port": 1,
    "allocated_port": 1,
    "deployment_url": 1,
}
SNAPSHOT_FIELDS = tuple(INSPECTION_PROJECTION)
CLASSIFICATIONS = (
    "running_verified",
    "exited_verified",
    "created_verified",
    "container_not_found",
    "resource_not_found",
    "docker_unavailable",
    "provider_unavailable",
    "identity_mismatch",
    "ambiguous_lookup",
    "missing_identity",
    "unsupported_state",
    "state_mismatch",
    "inspection_inconclusive",
    "stale_database_snapshot",
)
VERIFIED_CLASSIFICATIONS = frozenset(
    {"running_verified", "exited_verified", "created_verified"}
)


def _result(
    document: dict,
    classification: str,
    reason: str,
    inspection: DeploymentInspection | None = None,
) -> dict:
    resource = inspection.resource if inspection else None
    provider_name = document.get("provider", "docker")
    result = {
        "deployment_id": str(document.get("_id", "")),
        "status": document.get("status"),
        "provider": document.get("provider", "docker"),
        "resource": document.get("resource"),
        "classification": classification,
        "reason": reason,
        # Retain this response key for existing diagnostics clients.
        "docker_state": inspection.state if inspection else None,
    }
    if resource is not None:
        result["resource"] = {
            "id": resource.resource_id,
            "name": resource.name,
            "scope": resource.scope,
        }
    if provider_name == "docker":
        result["container_id"] = resource.resource_id if resource else document.get("container_id")
        result["container_name"] = resource.name if resource else document.get("container_name")
    return result


def _valid_port(value: object) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 1 <= value <= 65535
    )


def _snapshot_is_current(database, document: dict) -> bool:
    deployment_id = document.get("_id")
    if not isinstance(deployment_id, ObjectId):
        return False
    current = database.deployments.find_one(
        {"_id": deployment_id},
        projection=INSPECTION_PROJECTION,
    )
    return current is not None and all(
        current.get(field) == document.get(field) for field in SNAPSHOT_FIELDS
    )


def _observation_classification(
    document: dict,
    inspection: DeploymentInspection,
) -> tuple[str, str, DeploymentInspection | None]:
    error = inspection.error
    if error is not None:
        if error.code in {
            "container_not_found",
            "resource_not_found",
            "docker_unavailable",
            "provider_unavailable",
            "identity_mismatch",
            "ambiguous_lookup",
            "missing_identity",
        }:
            return error.code, error.message, None
        return "inspection_inconclusive", error.message, None

    resource = inspection.resource
    if resource is None:
        return "inspection_inconclusive", "The provider returned no resource identity.", None
    provider_name = document.get("provider", "docker")
    stored_resource = document.get("resource") if "provider" in document else None
    if "resource" in document and not isinstance(stored_resource, dict):
        return "missing_identity", "The stored deployment resource identity is invalid.", None
    legacy_id = document.get("container_id") if not isinstance(stored_resource, dict) else None
    legacy_name = document.get("container_name") if not isinstance(stored_resource, dict) else None
    if (
        inspection.identity_verified is not True
        or resource.provider != provider_name
        or (
            isinstance(stored_resource, dict)
            and (
                resource.resource_id != stored_resource.get("id")
                or resource.name != stored_resource.get("name")
                or resource.scope != stored_resource.get("scope")
            )
        )
        or (legacy_id is not None and resource.resource_id != legacy_id)
        or (legacy_name is not None and resource.name != legacy_name)
        or (not isinstance(stored_resource, dict) and legacy_id is None
            and legacy_name is not None and resource.name != f"deploysphere-{document['_id']}")
    ):
        return "identity_mismatch", "Provider resource identity or ownership did not match.", inspection

    state = inspection.state
    status = document.get("status")
    if state == "running":
        if status != "running":
            return "state_mismatch", "The provider reports a running resource while the deployment record is not running.", inspection
        expected_port = document.get("container_port")
        if (
            not _valid_port(expected_port)
            or inspection.application_port != expected_port
            or inspection.proxy_target_verified is not True
        ):
            return "state_mismatch", "The provider's application port or binding does not match the deployment record.", inspection
        target = inspection.proxy_target
        if (
            not _valid_port(document.get("allocated_port"))
            or target is None
            or not target.is_valid()
            or (document.get("provider", "docker") == "docker" and target.host != "127.0.0.1")
            or target.port != document.get("allocated_port")
            or document.get("deployment_url")
            != f"{target.scheme}://{target.host}:{target.port}"
        ):
            return "state_mismatch", "The provider target does not agree with the persisted port and URL.", inspection
        return (
            "running_verified",
            "Provider identity and runtime binding are verified; application health is not implied.",
            inspection,
        )

    if state in {"exited", "stopped"}:
        if status in {
            "queued",
            "creating",
            "starting",
            "running",
            "restarting",
            "checking_ready",
        }:
            return "state_mismatch", "The provider reports an exited resource while the deployment record indicates another state.", inspection
        return "exited_verified", "The provider reports the identity-verified resource as exited.", inspection

    if state == "created":
        if status in {"queued", "running", "stopping", "restarting", "checking_ready"}:
            return "state_mismatch", "The provider reports a created resource while the deployment record indicates another state.", inspection
        return "created_verified", "The provider reports the identity-verified resource as created.", inspection

    return "unsupported_state", "The provider reported an unsupported resource state.", inspection


def _inspect_one(database, document: dict) -> dict:
    deployment_id = document.get("_id")
    project_id = document.get("project_id")
    if (
        not isinstance(deployment_id, ObjectId)
        or not isinstance(project_id, ObjectId)
        or not isinstance(document.get("status"), str)
        or not isinstance(document.get("attempt_id"), str)
        or not ATTEMPT_ID_PATTERN.fullmatch(document["attempt_id"])
    ):
        return _result(document, "missing_identity", "Required deployment identity fields are missing or invalid.")
    provider_name = document.get("provider", "docker")
    if not isinstance(provider_name, str):
        return _result(document, "missing_identity", "The stored provider is invalid.")
    stored_resource = document.get("resource") if "provider" in document else None
    if "resource" in document and not isinstance(stored_resource, dict):
        return _result(document, "missing_identity", "The stored provider resource identity is invalid.")
    resource = None
    if isinstance(stored_resource, dict):
        resource = DeploymentResourceIdentity(
            provider_name,
            stored_resource.get("id"),
            stored_resource.get("name"),
            stored_resource.get("scope"),
        )
    elif provider_name == "docker":
        container_id = document.get("container_id")
        resource_name = document.get("container_name")
        expected_name = f"deploysphere-{deployment_id}"
        if resource_name != expected_name:
            return _result(document, "identity_mismatch", "The legacy Docker name does not match the deployment record.")
        if container_id is not None:
            resource = DeploymentResourceIdentity(provider_name, container_id, resource_name)
    if resource is not None and not resource.is_valid():
        return _result(document, "missing_identity", "The stored provider resource identity is invalid.")

    try:
        provider = (
            deployment_provider.get_provider()
            if provider_name == "docker"
            else deployment_provider.get_provider(provider_name)
        )
        inspection = provider.inspect_for_startup(
            resource, project_id, deployment_id,
            document.get("container_port"), document.get("allocated_port"),
            document.get("deployment_url"),
        )
    except Exception:
        logger.exception(
            "Startup inspection raised unexpectedly for deployment.",
            extra={"deployment_id": str(deployment_id)},
        )
        inspection = DeploymentInspection(
            outcome="indeterminate",
            resource=resource,
            error=ProviderError(
                "inspection_inconclusive",
                "The provider inspection raised an unexpected error.",
            ),
        )

    try:
        if not _snapshot_is_current(database, document):
            return _result(
                document,
                "stale_database_snapshot",
                "The deployment record changed or disappeared during provider inspection.",
                inspection,
            )
    except PyMongoError:
        return _result(
            document,
            "inspection_inconclusive",
            "MongoDB could not verify the deployment snapshot after Docker inspection.",
            inspection,
        )

    classification, reason, inspection = _observation_classification(
        document, inspection
    )
    return _result(document, classification, reason, inspection)


def inspect_active_deployments(database) -> dict:
    """Inspect active deployment records without changing MongoDB or Docker."""
    query = {"status": {"$in": list(ACTIVE_DEPLOYMENT_STATUSES)}}
    try:
        documents = list(
            database.deployments.find(
                query,
                projection=INSPECTION_PROJECTION,
            )
        )
    except PyMongoError as error:
        summary = {
            "candidate_count": 0,
            "classification_counts": {},
            "results": [],
            "database_error": type(error).__name__,
            "outcome": "unavailable",
        }
        logger.error(
            "Startup deployment inspection could not retrieve MongoDB records; continuing without inspection.",
            extra={"startup_inspection_summary": summary},
        )
        return summary

    results = []
    for document in documents:
        try:
            result = _inspect_one(database, document)
        except Exception:
            logger.exception(
                "Startup deployment inspection failed for one record.",
                extra={"deployment_id": str(document.get("_id", ""))},
            )
            result = _result(
                document,
                "inspection_inconclusive",
                "Inspection failed unexpectedly; no state was changed.",
            )
        results.append(result)
        if result["classification"] in {
            "docker_unavailable",
            "inspection_inconclusive",
        }:
            logger.warning(
                "Startup deployment inspection is unresolved.",
                extra={"deployment_inspection": result},
            )

    counts = Counter(result["classification"] for result in results)
    summary = {
        "candidate_count": len(results),
        "classification_counts": {
            classification: counts.get(classification, 0)
            for classification in CLASSIFICATIONS
            if counts.get(classification, 0)
        },
        "results": results,
        "database_error": None,
        "outcome": (
            "completed"
            if all(
                result["classification"] in VERIFIED_CLASSIFICATIONS
                for result in results
            )
            else "partial"
        ),
    }
    logger.info(
        "Startup deployment inspection completed.",
        extra={"startup_inspection_summary": summary},
    )
    return summary
