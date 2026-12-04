"""Private authorization endpoint for the host-level application proxy."""

import ipaddress
import os
import re
from urllib.parse import urlsplit

from bson import ObjectId
from fastapi import APIRouter, Response
from pymongo.errors import PyMongoError

from backend.database import connection
from backend.services import deployment_provider, docker_runtime
from backend.services.deployment_provider import (
    ApplicationProxyTarget,
    DeploymentResourceIdentity,
)


router = APIRouter(prefix="/api/internal/application-proxy", tags=["internal"])
OBJECT_ID_PATTERN = re.compile(r"^[0-9a-fA-F]{24}$")
KUBERNETES_NODE_PORT_MIN = 30000
KUBERNETES_NODE_PORT_MAX = 32767


def _configured_kubernetes_node_ip() -> str | None:
    """Return only a configured private IPv4 workload-node address."""
    value = os.getenv("DEPLOYSPHERE_KUBERNETES_NODE_IP", "").strip()
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return None
    if (
        not isinstance(address, ipaddress.IPv4Address)
        or not address.is_private
        or address.is_loopback
        or address.is_link_local
    ):
        return None
    return str(address)


def verified_application_target(deployment_id: str) -> ApplicationProxyTarget | None:
    """Return a provider-verified, policy-constrained proxy target."""
    if not isinstance(deployment_id, str) or not OBJECT_ID_PATTERN.fullmatch(deployment_id):
        return None

    try:
        document = connection.database.deployments.find_one({"_id": ObjectId(deployment_id)})
    except PyMongoError:
        return None
    if not document:
        return None

    project_id = document.get("project_id")
    provider_name = document.get("provider", "docker")
    stored_resource = document.get("resource") if "provider" in document else None
    if "resource" in document and not isinstance(stored_resource, dict):
        return None
    if isinstance(stored_resource, dict):
        resource_id = stored_resource.get("id")
        resource_name = stored_resource.get("name")
        resource_scope = stored_resource.get("scope")
    elif provider_name == "docker":
        resource_id = document.get("container_id")
        expected_name = f"deploysphere-{ObjectId(deployment_id)}"
        resource_name = document.get("container_name") or expected_name
        if resource_name != expected_name:
            return None
        resource_scope = None
    else:
        return None
    container_port = document.get("container_port")
    allocated_port = document.get("allocated_port")
    if (
        document.get("status") != "running"
        or document.get("health_status") != "ready"
        or not isinstance(project_id, ObjectId)
        or not isinstance(resource_id, str)
        or not isinstance(resource_name, str)
        or isinstance(container_port, bool)
        or not isinstance(container_port, int)
        or not 1 <= container_port <= 65535
        or isinstance(allocated_port, bool)
        or not isinstance(allocated_port, int)
        or not 1 <= allocated_port <= 65535
    ):
        return None

    try:
        provider = deployment_provider.get_provider(provider_name)
        resource = DeploymentResourceIdentity(
            provider=provider_name,
            resource_id=resource_id,
            name=resource_name,
            scope=resource_scope,
        )
        if not resource.is_valid() or resource.provider != provider.name:
            return None
    except (ValueError, TypeError):
        return None
    try:
        target = provider.resolve_proxy_target(
            resource, project_id, ObjectId(deployment_id), container_port, allocated_port
        )
    except Exception:
        # Authorization must fail closed if a provider cannot verify its target.
        return None
    if target is None or not target.is_valid() or target.port != allocated_port:
        return None

    if provider_name == "docker":
        if target.host != "127.0.0.1":
            return None
    elif provider_name == "kubernetes":
        configured_node_ip = _configured_kubernetes_node_ip()
        if (
            configured_node_ip is None
            or target.host != configured_node_ip
            or not KUBERNETES_NODE_PORT_MIN <= target.port <= KUBERNETES_NODE_PORT_MAX
        ):
            return None
    else:
        return None
    return target


def verified_application_port(deployment_id: str) -> int | None:
    """Compatibility helper returning the port from an authorized target."""
    target = verified_application_target(deployment_id)
    return target.port if target is not None else None


@router.get("/authorize/{deployment_id}")
def authorize_application_proxy(deployment_id: str, response: Response) -> Response:
    """Respond for Nginx auth_request; never accepts a caller-supplied target."""
    target = verified_application_target(deployment_id)
    if target is None:
        # auth_request treats 401 and 403 as access denial; other codes become 500.
        response.status_code = 403
        return response
    response.headers["X-DeploySphere-Host"] = target.host
    response.headers["X-DeploySphere-Port"] = str(target.port)
    response.status_code = 204
    return response


def configured_application_url(deployment_id: str) -> str | None:
    """Build an external link only from the explicit operator configuration."""
    base_url = os.getenv("DEPLOYSPHERE_PUBLIC_BASE_URL", "").strip().rstrip("/")
    if not base_url or not OBJECT_ID_PATTERN.fullmatch(deployment_id):
        return None
    try:
        parsed = urlsplit(base_url)
    except ValueError:
        return None
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        return None
    origin = f"{parsed.scheme}://{parsed.netloc}"
    return f"{origin}/apps/{ObjectId(deployment_id)}/"
