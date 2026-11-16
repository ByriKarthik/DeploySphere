
"""Read-only access to separately restored historical project records."""

import os
from datetime import datetime, timezone

from bson import ObjectId
from fastapi import APIRouter, HTTPException
from pymongo import MongoClient
from pymongo.errors import PyMongoError

router = APIRouter(prefix="/api/recovered", tags=["recovered history"])

# This connection is deliberately separate from the active DeploySphere DB.
MONGODB_URI = os.getenv("MONGODB_URI", "mongodb://127.0.0.1:27017")
RECOVERY_DATABASE_NAME = "deploysphere_recovery"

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


def _format_build(document):
    error = document.get("error")
    return {
        "id": str(document["_id"]),
        "status": document.get("status"),
        "commit_hash": document.get("commit_hash"),
        "image_tag": document.get("image_tag"),
        "build_duration": float(document.get("build_duration", 0.0)),
        "created_at": _as_utc(document.get("created_at")),
        "updated_at": _as_utc(document.get("updated_at")),
        "error": (
            {
                "code": error.get("code"),
                "message": error.get("message"),
            }
            if isinstance(error, dict)
            else None
        ),
    }


def _format_deployment(document):
    error = document.get("error")
    return {
        "id": str(document["_id"]),
        "status": document.get("status"),
        "image_build_id": (
            str(document["image_build_id"])
            if document.get("image_build_id") is not None
            else None
        ),
        "image_tag": document.get("docker_image"),
        "container_port": document.get("container_port"),
        "created_at": _as_utc(document.get("created_at")),
        "updated_at": _as_utc(document.get("updated_at")),
        "started_at": _as_utc(document.get("started_at")),
        "stopped_at": _as_utc(document.get("stopped_at")),
        "error": (
            {
                "code": error.get("code"),
                "message": error.get("message"),
            }
            if isinstance(error, dict)
            else None
        ),
    }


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
                    "name": project.get("name"),
                    "repository_url": project.get("repository_url"),
                    "branch": project.get("branch"),
                    "created_at": _as_utc(project.get("created_at")),
                    "workspace": (
                        {
                            "status": workspace.get("status"),
                            "commit_hash": workspace.get("commit_hash"),
                        }
                        if workspace
                        else None
                    ),
                    "detection": (
                        {
                            "status": detection.get("status"),
                            "application_type": detection.get(
                                "application_type"
                            ),
                            "build_method": detection.get("build_method"),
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
