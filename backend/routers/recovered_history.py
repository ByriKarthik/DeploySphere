
"""Read-only access to separately restored historical project records."""

import base64
import binascii
import json
import math
import os
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

from bson import ObjectId
from bson.decimal128 import Decimal128
from fastapi import APIRouter, HTTPException, Query
from pymongo import MongoClient
from pymongo.errors import PyMongoError

router = APIRouter(prefix="/api/recovered", tags=["recovered history"])

# This connection is deliberately separate from the active DeploySphere DB.
MONGODB_URI = os.getenv("MONGODB_URI", "mongodb://127.0.0.1:27017")
RECOVERY_DATABASE_NAME = "deploysphere_recovery"
PROJECT_PAGE_DEFAULT_LIMIT = 20
HISTORY_DEFAULT_LIMIT = 10
MAX_PAGE_LIMIT = 50
_CURSOR_VERSION = 1
_CURSOR_MAX_LENGTH = 512
_PAGE_SORT = [("created_at", -1), ("_id", -1)]
_MAX_TEXT_LENGTH = 1000
_MAX_ERROR_LENGTH = 500
_ABSOLUTE_PATH = re.compile(
    r"(?:[A-Za-z]:[\\/][^\s]*|\\\\[^\s]+|(?<![:\w])/(?:[^\s/]+/)+[^\s]*)"
)

_recovery_client = MongoClient(
    MONGODB_URI,
    serverSelectionTimeoutMS=5000,
    connect=False,
)
_recovery_database = _recovery_client[RECOVERY_DATABASE_NAME]


def _as_utc(value):
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _safe_text(value):
    if not isinstance(value, str) or len(value) > _MAX_TEXT_LENGTH:
        return None
    if (
        "\n" in value
        or "\r" in value
        or "traceback" in value.lower()
        or _ABSOLUTE_PATH.search(value)
    ):
        return None
    return value


def _safe_repository_url(value):
    if not isinstance(value, str) or len(value) > _MAX_TEXT_LENGTH:
        return None
    try:
        parsed = urlsplit(value)
        segments = [segment for segment in parsed.path.split("/") if segment]
        if (
            parsed.scheme != "https"
            or parsed.hostname != "github.com"
            or parsed.username is not None
            or parsed.password is not None
            or len(segments) < 2
            or ".." in segments
            or "\n" in value
            or "\r" in value
        ):
            return None
    except ValueError:
        return None
    return value


def _safe_error_message(value):
    """Keep bounded human-readable errors without exposing host paths."""
    if not isinstance(value, str) or len(value) > _MAX_ERROR_LENGTH:
        return None
    return _safe_text(value)


def _safe_optional_int(value):
    if not isinstance(value, int) or isinstance(value, bool):
        return None
    return value if 1 <= value <= 65535 else None


def _safe_identifier(value):
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value):
        return value
    return None


def _serialized_id(document):
    value = document.get("_id")
    return str(value) if isinstance(value, ObjectId) else None


def _safe_error(error):
    if not isinstance(error, dict):
        return None
    return {
        "code": _safe_text(error.get("code")),
        "message": _safe_error_message(error.get("message")),
    }


def _association_sort_key(document):
    """Sort duplicate associations deterministically; unique indexes are expected."""
    identifier = document.get("_id")
    return identifier.binary if isinstance(identifier, ObjectId) else b""


def _latest_associations(documents, key_function):
    """Choose the greatest ObjectId when restored data has duplicate associations."""
    result = {}
    for document in sorted(documents, key=_association_sort_key, reverse=True):
        key = key_function(document)
        if key is not None:
            result.setdefault(key, document)
    return result


def _format_workspace(workspace):
    if workspace is None:
        return None
    return {
        "status": _safe_text(workspace.get("status")),
        "commit_hash": _safe_text(workspace.get("commit_hash")),
    }


def _format_detection(detection):
    if detection is None:
        return None
    return {
        "status": _safe_text(detection.get("status")),
        "application_type": _safe_text(detection.get("application_type")),
        "build_method": _safe_text(detection.get("build_method")),
    }


def _safe_build_duration(document):
    value = document.get("build_duration", 0.0)
    if not isinstance(value, (int, float, Decimal128)) or isinstance(value, bool):
        return None
    try:
        duration = (
            float(value.to_decimal())
            if isinstance(value, Decimal128)
            else float(value)
        )
    except (OverflowError, ValueError):
        return None
    return duration if math.isfinite(duration) else None


def _format_build(document):
    return {
        "id": _serialized_id(document),
        "status": _safe_text(document.get("status")),
        "commit_hash": _safe_text(document.get("commit_hash")),
        "image_tag": _safe_text(document.get("image_tag")),
        "build_duration": _safe_build_duration(document),
        "created_at": _as_utc(document.get("created_at")),
        "updated_at": _as_utc(document.get("updated_at")),
        "error": _safe_error(document.get("error")),
    }


def _invalid_cursor():
    return HTTPException(status_code=400, detail="The cursor is invalid.")


def _encode_cursor(kind, document, scope=None):
    created_at = _as_utc(document.get("created_at"))
    document_id = document.get("_id")
    if created_at is None:
        raise HTTPException(
            status_code=500,
            detail="Recovered history contains an invalid pagination timestamp.",
        )
    if not isinstance(document_id, ObjectId):
        raise HTTPException(
            status_code=500,
            detail="Recovered history contains an unsupported document identifier.",
        )

    payload = {
        "version": _CURSOR_VERSION,
        "kind": kind,
        "scope": scope,
        "created_at": created_at.astimezone(timezone.utc).isoformat(
            timespec="microseconds"
        ),
        "id": str(document_id),
    }
    encoded = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    return encoded.decode("ascii").rstrip("=")


def _decode_cursor(cursor, kind, scope=None):
    if cursor is None:
        return None
    if (
        not isinstance(cursor, str)
        or not cursor
        or len(cursor) > _CURSOR_MAX_LENGTH
        or re.fullmatch(r"[A-Za-z0-9_-]+", cursor) is None
    ):
        raise _invalid_cursor()

    try:
        padded_cursor = cursor + "=" * (-len(cursor) % 4)
        decoded = base64.b64decode(
            padded_cursor,
            altchars=b"-_",
            validate=True,
        )
        if base64.urlsafe_b64encode(decoded).decode("ascii").rstrip("=") != cursor:
            raise _invalid_cursor()
        payload = json.loads(decoded.decode("utf-8"))
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        raise _invalid_cursor() from None

    if (
        not isinstance(payload, dict)
        or set(payload) != {"version", "kind", "scope", "created_at", "id"}
        or type(payload.get("version")) is not int
        or payload["version"] != _CURSOR_VERSION
        or payload.get("kind") != kind
        or payload.get("scope") != scope
    ):
        raise _invalid_cursor()

    raw_id = payload.get("id")
    raw_created_at = payload.get("created_at")
    if (
        not isinstance(raw_id, str)
        or not ObjectId.is_valid(raw_id)
        or str(ObjectId(raw_id)) != raw_id
        or not isinstance(raw_created_at, str)
    ):
        raise _invalid_cursor()

    try:
        created_at = datetime.fromisoformat(raw_created_at)
        normalized_created_at = created_at.astimezone(timezone.utc)
    except (OverflowError, ValueError):
        raise _invalid_cursor() from None
    if (
        created_at.tzinfo is None
        or created_at.utcoffset() is None
        or normalized_created_at.isoformat(timespec="microseconds") != raw_created_at
    ):
        raise _invalid_cursor()

    return {
        "created_at": normalized_created_at,
        "_id": ObjectId(raw_id),
    }


def _add_cursor_filter(query, cursor):
    if cursor is not None:
        query["$or"] = [
            {"created_at": {"$lt": cursor["created_at"]}},
            {
                "created_at": cursor["created_at"],
                "_id": {"$lt": cursor["_id"]},
            },
        ]
    return query


def _fetch_page(collection, query, projection, limit, kind, scope=None):
    documents = list(
        collection.find(query, projection).sort(_PAGE_SORT).limit(limit + 1)
    )
    if any(not isinstance(document.get("_id"), ObjectId) for document in documents):
        raise HTTPException(
            status_code=500,
            detail="Recovered history contains an unsupported document identifier.",
        )
    has_more = len(documents) > limit
    page = documents[:limit]
    next_cursor = (
        _encode_cursor(kind, page[-1], scope=scope)
        if has_more and page
        else None
    )
    return page, has_more, next_cursor


def _format_deployment(document, include_allocated_port=False):
    result = {
        "id": _serialized_id(document),
        "status": _safe_text(document.get("status")),
        "image_build_id": _safe_identifier(document.get("image_build_id")),
        "image_tag": _safe_text(document.get("docker_image")),
        "container_port": _safe_optional_int(document.get("container_port")),
        "created_at": _as_utc(document.get("created_at")),
        "updated_at": _as_utc(document.get("updated_at")),
        "started_at": _as_utc(document.get("started_at")),
        "stopped_at": _as_utc(document.get("stopped_at")),
        "error": _safe_error(document.get("error")),
    }
    if include_allocated_port:
        result["allocated_port"] = _safe_optional_int(
            document.get("allocated_port")
        )
    return result


@router.get("/projects")
def get_recovered_projects():
    """Return historical project records and their build/deployment history."""
    try:
        projects = list(
            _recovery_database.projects.find().sort("created_at", -1)
        )

        results = []
        for project in projects:
            project_id = project["_id"]

            workspace = _recovery_database.repository_workspaces.find_one(
                {"project_id": project_id}
            )
            detection = _recovery_database.application_detections.find_one(
                {"project_id": project_id}
            )

            builds = list(
                _recovery_database.image_builds.find(
                    {"project_id": project_id}
                ).sort("created_at", -1)
            )

            deployments = list(
                _recovery_database.deployments.find(
                    {"project_id": project_id}
                ).sort("created_at", -1)
            )

            results.append(
                {
                    "id": str(project_id),
                    "name": _safe_text(project.get("name")),
                    "repository_url": _safe_repository_url(
                        project.get("repository_url")
                    ),
                    "branch": _safe_text(project.get("branch")),
                    "created_at": _as_utc(project.get("created_at")),
                    "workspace": (
                        {
                            "status": _safe_text(workspace.get("status")),
                            "commit_hash": _safe_text(workspace.get("commit_hash")),
                        }
                        if workspace
                        else None
                    ),
                    "detection": (
                        {
                            "status": _safe_text(detection.get("status")),
                            "application_type": _safe_text(detection.get("application_type")),
                            "build_method": _safe_text(detection.get("build_method")),
                        }
                        if detection
                        else None
                    ),
                    "builds": [_format_build(item) for item in builds],
                    "deployments": [
                        _format_deployment(item) for item in deployments
                    ],
                }
            )

        return {
            "source": RECOVERY_DATABASE_NAME,
            "read_only": True,
            "projects": results,
        }

    except PyMongoError as error:
        raise HTTPException(
            status_code=503,
            detail="Recovered history database is unavailable.",
        ) from error


@router.get("/projects/page")
def get_recovered_projects_page(
    limit: int = Query(
        default=PROJECT_PAGE_DEFAULT_LIMIT,
        ge=1,
        le=MAX_PAGE_LIMIT,
    ),
    cursor: str | None = Query(default=None),
):
    """Return one bounded project page; records without BSON dates are excluded."""
    decoded_cursor = _decode_cursor(cursor, "projects")
    query = _add_cursor_filter(
        {"created_at": {"$type": "date"}},
        decoded_cursor,
    )
    project_projection = {
        "_id": 1,
        "name": 1,
        "repository_url": 1,
        "branch": 1,
        "created_at": 1,
    }

    try:
        projects, has_more, next_cursor = _fetch_page(
            _recovery_database.projects,
            query,
            project_projection,
            limit,
            "projects",
        )
        project_ids = [project["_id"] for project in projects]
        workspace_by_project = {}
        detection_by_pair = {}

        if project_ids:
            workspaces = list(
                _recovery_database.repository_workspaces.find(
                    {"project_id": {"$in": project_ids}},
                    {
                        "_id": 1,
                        "project_id": 1,
                        "status": 1,
                        "commit_hash": 1,
                    },
                )
            )
            if any(not isinstance(item.get("_id"), ObjectId) for item in workspaces):
                raise HTTPException(
                    status_code=500,
                    detail="Recovered history contains an unsupported workspace identifier.",
                )
            workspace_by_project = _latest_associations(
                workspaces,
                lambda item: item.get("project_id")
                if isinstance(item.get("project_id"), ObjectId)
                else None,
            )

            detection_pairs = [
                {
                    "project_id": workspace["project_id"],
                    "workspace_id": workspace["_id"],
                }
                for workspace in workspaces
                if workspace.get("project_id") is not None
                and workspace.get("_id") is not None
            ]
            if detection_pairs:
                detections = list(
                    _recovery_database.application_detections.find(
                        {"$or": detection_pairs},
                        {
                            "_id": 1,
                            "project_id": 1,
                            "workspace_id": 1,
                            "status": 1,
                            "application_type": 1,
                            "build_method": 1,
                        },
                    )
                )
                detection_by_pair = _latest_associations(
                    detections,
                    lambda item: (
                        (item.get("project_id"), item.get("workspace_id"))
                        if isinstance(item.get("project_id"), ObjectId)
                        and isinstance(item.get("workspace_id"), ObjectId)
                        else None
                    ),
                )
    except PyMongoError as error:
        raise HTTPException(
            status_code=503,
            detail="Recovered history database is unavailable.",
        ) from error

    page_projects = []
    for project in projects:
        project_id = project["_id"]
        workspace = workspace_by_project.get(project_id)
        detection = (
            detection_by_pair.get((project_id, workspace["_id"]))
            if workspace is not None and workspace.get("_id") is not None
            else None
        )
        page_projects.append(
            {
                "id": str(project_id),
                "name": _safe_text(project.get("name")),
                "repository_url": _safe_repository_url(
                    project.get("repository_url")
                ),
                "branch": _safe_text(project.get("branch")),
                "created_at": _as_utc(project.get("created_at")),
                "workspace": _format_workspace(workspace),
                "detection": _format_detection(detection),
            }
        )

    return {
        "source": RECOVERY_DATABASE_NAME,
        "read_only": True,
        "limit": limit,
        "has_more": has_more,
        "next_cursor": next_cursor,
        "projects": page_projects,
    }


@router.get("/projects/{project_id}/history")
def get_recovered_project_history(
    project_id: str,
    build_limit: int = Query(default=HISTORY_DEFAULT_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    deployment_limit: int = Query(
        default=HISTORY_DEFAULT_LIMIT,
        ge=1,
        le=MAX_PAGE_LIMIT,
    ),
    build_cursor: str | None = Query(default=None),
    deployment_cursor: str | None = Query(default=None),
):
    """Return independent bounded build and deployment history pages."""
    if not ObjectId.is_valid(project_id):
        raise HTTPException(status_code=400, detail="The project ID is invalid.")
    project_object_id = ObjectId(project_id)
    scope = str(project_object_id)
    decoded_build_cursor = _decode_cursor(build_cursor, "builds", scope=scope)
    decoded_deployment_cursor = _decode_cursor(
        deployment_cursor,
        "deployments",
        scope=scope,
    )

    try:
        project = _recovery_database.projects.find_one(
            {"_id": project_object_id},
            {"_id": 1},
        )
        if project is None:
            raise HTTPException(status_code=404, detail="Project not found.")

        build_query = _add_cursor_filter(
            {
                "project_id": project_object_id,
                "created_at": {"$type": "date"},
            },
            decoded_build_cursor,
        )
        deployment_query = _add_cursor_filter(
            {
                "project_id": project_object_id,
                "created_at": {"$type": "date"},
            },
            decoded_deployment_cursor,
        )
        builds, builds_have_more, next_build_cursor = _fetch_page(
            _recovery_database.image_builds,
            build_query,
            {
                "_id": 1,
                "status": 1,
                "commit_hash": 1,
                "image_tag": 1,
                "build_duration": 1,
                "created_at": 1,
                "updated_at": 1,
                "error.code": 1,
                "error.message": 1,
            },
            build_limit,
            "builds",
            scope=scope,
        )
        deployments, deployments_have_more, next_deployment_cursor = _fetch_page(
            _recovery_database.deployments,
            deployment_query,
            {
                "_id": 1,
                "status": 1,
                "image_build_id": 1,
                "docker_image": 1,
                "container_port": 1,
                "allocated_port": 1,
                "created_at": 1,
                "updated_at": 1,
                "started_at": 1,
                "stopped_at": 1,
                "error.code": 1,
                "error.message": 1,
            },
            deployment_limit,
            "deployments",
            scope=scope,
        )
    except HTTPException:
        raise
    except PyMongoError as error:
        raise HTTPException(
            status_code=503,
            detail="Recovered history database is unavailable.",
        ) from error

    return {
        "source": RECOVERY_DATABASE_NAME,
        "read_only": True,
        "project_id": scope,
        "builds": {
            "items": [_format_build(item) for item in builds],
            "limit": build_limit,
            "has_more": builds_have_more,
            "next_cursor": next_build_cursor,
        },
        "deployments": {
            "items": [
                _format_deployment(item, include_allocated_port=True)
                for item in deployments
            ],
            "limit": deployment_limit,
            "has_more": deployments_have_more,
            "next_cursor": next_deployment_cursor,
        },
    }
