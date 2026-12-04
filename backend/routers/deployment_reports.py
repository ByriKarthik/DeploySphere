"""Deployment reporting endpoints."""

from datetime import datetime, timedelta, timezone
import math
from typing import Literal

from bson import ObjectId
from bson.decimal128 import Decimal128
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel
from pymongo.errors import PyMongoError

from backend.database import connection
from backend.database.initialize import (
    DEPLOYMENT_STATUSES,
    LEGACY_DEPLOYMENT_STATUSES,
)
from backend.services import deployment_coordinator as coordinator


router = APIRouter(prefix="/api/deployments", tags=["deployments"])
analytics_router = APIRouter(prefix="/api/analytics", tags=["analytics"])


class DeploymentStatusCount(BaseModel):
    """Count of deployments in one status."""

    status: str
    count: int


class DeploymentStatusCountsResponse(BaseModel):
    """Deployment status totals for all projects or one selected project."""

    project_id: str | None
    total: int
    status_counts: list[DeploymentStatusCount]


class BuildStatusCount(BaseModel):
    """Count of image builds in one lifecycle status."""

    status: str
    count: int


class BuildFailureCount(BaseModel):
    """Count of known failed builds grouped by structured error code."""

    error_code: str
    count: int


class RecentFailure(BaseModel):
    """Compact, project-associated record of a known failed operation."""

    id: str
    kind: Literal["build", "deployment"]
    project_id: str | None
    project_name: str | None
    status: Literal["failed"]
    created_at: datetime
    error_code: str | None
    error_message: str | None


class BuildAnalyticsResponse(BaseModel):
    """Build metrics and recent known failures for a bounded time window."""

    project_id: str | None
    period_days: int
    period_start: datetime
    period_end: datetime
    total_builds: int
    succeeded_builds: int
    failed_builds: int
    resolved_builds: int
    success_rate_percent: float | None
    average_duration_seconds: float | None
    status_counts: list[BuildStatusCount]
    failure_counts: list[BuildFailureCount]
    recent_failures: list[RecentFailure]


def _as_utc(value: datetime) -> datetime:
    """Treat MongoDB's naive UTC dates as UTC for API serialization."""
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _as_optional_float(value: object) -> float | None:
    """Convert supported BSON numeric values while ignoring missing or invalid data."""
    if isinstance(value, Decimal128):
        converted = float(value.to_decimal())
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        converted = float(value)
    else:
        return None
    return converted if math.isfinite(converted) else None


def _build_analytics_pipeline(match: dict) -> list[dict]:
    """Summarize build outcomes without counting nonterminal states as failures."""
    return [
        {"$match": match},
        {
            "$facet": {
                "summary": [
                    {
                        "$group": {
                            "_id": None,
                            "total_builds": {"$sum": 1},
                            "succeeded_builds": {
                                "$sum": {
                                    "$cond": [
                                        {"$eq": ["$status", "succeeded"]},
                                        1,
                                        0,
                                    ]
                                }
                            },
                            "failed_builds": {
                                "$sum": {
                                    "$cond": [
                                        {"$eq": ["$status", "failed"]},
                                        1,
                                        0,
                                    ]
                                }
                            },
                            "average_duration_seconds": {
                                "$avg": {
                                    "$cond": [
                                        {
                                            "$in": [
                                                "$status",
                                                ["succeeded", "failed"],
                                            ]
                                        },
                                        "$build_duration",
                                        None,
                                    ]
                                }
                            },
                        }
                    }
                ],
                "status_counts": [
                    {"$group": {"_id": "$status", "count": {"$sum": 1}}},
                    {"$sort": {"_id": 1}},
                    {
                        "$project": {
                            "_id": 0,
                            "status": "$_id",
                            "count": 1,
                        }
                    },
                ],
                "failure_counts": [
                    {"$match": {"status": "failed"}},
                    {
                        "$group": {
                            "_id": {
                                "$cond": [
                                    {
                                        "$eq": [
                                            {"$type": "$error.code"},
                                            "string",
                                        ]
                                    },
                                    "$error.code",
                                    "unspecified",
                                ]
                            },
                            "count": {"$sum": 1},
                        }
                    },
                    {"$sort": {"count": -1, "_id": 1}},
                    {"$limit": 20},
                    {
                        "$project": {
                            "_id": 0,
                            "error_code": "$_id",
                            "count": 1,
                        }
                    },
                ],
            }
        },
    ]


def _recent_failures_pipeline(match: dict, limit: int) -> list[dict]:
    """Return a bounded page of known failures without exposing build logs."""
    return [
        {"$match": {**match, "status": "failed"}},
        {"$sort": {"created_at": -1}},
        {"$limit": limit},
        {
            "$project": {
                "_id": 1,
                "project_id": 1,
                "status": 1,
                "created_at": 1,
                "error": 1,
            }
        },
    ]


@analytics_router.get(
    "/builds",
    response_model=BuildAnalyticsResponse,
)
def get_build_analytics(
    days: int = Query(default=30, ge=1, le=365),
    limit: int = Query(default=10, ge=1, le=50),
    project_id: str | None = Query(default=None),
) -> BuildAnalyticsResponse:
    """Return bounded build summaries and recent known build/deployment failures."""
    database = connection.database
    requested_project_object_id = None
    if project_id is not None:
        if not ObjectId.is_valid(project_id):
            raise HTTPException(status_code=400, detail="The project ID is invalid.")
        requested_project_object_id = ObjectId(project_id)
        try:
            project = database.projects.find_one(
                {"_id": requested_project_object_id}
            )
        except PyMongoError as error:
            raise HTTPException(
                status_code=503,
                detail="MongoDB could not load the project.",
            ) from error
        if project is None:
            raise HTTPException(status_code=404, detail="Project not found.")

    period_end = datetime.now(timezone.utc)
    period_start = period_end - timedelta(days=days)
    match = {
        "created_at": {
            "$gte": period_start,
            "$lte": period_end,
            "$type": "date",
        },
    }
    if requested_project_object_id is not None:
        match["project_id"] = requested_project_object_id

    try:
        analytics_rows = list(
            database.image_builds.aggregate(_build_analytics_pipeline(match))
        )
        analytics = analytics_rows[0] if analytics_rows else {}
        summary_rows = analytics.get("summary", [])
        summary = summary_rows[0] if summary_rows else {}

        recent_builds = list(
            database.image_builds.aggregate(
                _recent_failures_pipeline(match, limit)
            )
        )
        recent_deployments = list(
            database.deployments.aggregate(
                _recent_failures_pipeline(match, limit)
            )
        )
        recent_documents = [
            ("build", document)
            for document in recent_builds
            if document.get("status") == "failed"
            and isinstance(document.get("created_at"), datetime)
        ] + [
            ("deployment", document)
            for document in recent_deployments
            if document.get("status") == "failed"
            and isinstance(document.get("created_at"), datetime)
        ]
        recent_documents.sort(
            key=lambda item: _as_utc(item[1]["created_at"]),
            reverse=True,
        )
        recent_documents = recent_documents[:limit]

        project_ids = {
            document["project_id"]
            for _, document in recent_documents
            if isinstance(document.get("project_id"), ObjectId)
        }
        project_names = {}
        if project_ids:
            projects = database.projects.find(
                {"_id": {"$in": list(project_ids)}},
                {"name": 1},
            )
            project_names = {
                project["_id"]: project.get("name")
                for project in projects
            }
    except PyMongoError as error:
        raise HTTPException(
            status_code=503,
            detail="MongoDB could not load build and failure analytics.",
        ) from error

    succeeded = int(summary.get("succeeded_builds", 0))
    failed = int(summary.get("failed_builds", 0))
    resolved = succeeded + failed
    average_duration = _as_optional_float(
        summary.get("average_duration_seconds")
    )
    status_counts = [
        BuildStatusCount(**item)
        for item in analytics.get("status_counts", [])
    ]
    failure_counts = [
        BuildFailureCount(**item)
        for item in analytics.get("failure_counts", [])
    ]
    recent_failures = []
    for kind, document in recent_documents:
        error = document.get("error")
        error = error if isinstance(error, dict) else {}
        error_code = error.get("code")
        error_message = error.get("message")
        created_at = document["created_at"]
        project_id_value = document.get("project_id")
        failure_project_object_id = (
            project_id_value if isinstance(project_id_value, ObjectId) else None
        )
        recent_failures.append(
            RecentFailure(
                id=str(document["_id"]),
                kind=kind,
                project_id=(
                    str(failure_project_object_id)
                    if failure_project_object_id is not None
                    else None
                ),
                project_name=project_names.get(failure_project_object_id),
                status="failed",
                created_at=_as_utc(created_at),
                error_code=error_code if isinstance(error_code, str) else None,
                error_message=(
                    error_message[:500]
                    if isinstance(error_message, str)
                    else None
                ),
            )
        )

    return BuildAnalyticsResponse(
        project_id=(
            str(requested_project_object_id)
            if requested_project_object_id is not None
            else None
        ),
        period_days=days,
        period_start=period_start,
        period_end=period_end,
        total_builds=int(summary.get("total_builds", 0)),
        succeeded_builds=succeeded,
        failed_builds=failed,
        resolved_builds=resolved,
        success_rate_percent=(
            round(succeeded * 100.0 / resolved, 1) if resolved else None
        ),
        average_duration_seconds=average_duration,
        status_counts=status_counts,
        failure_counts=failure_counts,
        recent_failures=recent_failures,
    )


@router.get(
    "/status-counts",
    response_model=DeploymentStatusCountsResponse,
)
def get_deployment_status_counts(
    project_id: str | None = Query(default=None),
) -> DeploymentStatusCountsResponse:
    """Return deployment totals grouped by status."""
    project_object_id = None
    if project_id is not None:
        if not ObjectId.is_valid(project_id):
            raise HTTPException(status_code=400, detail="The project ID is invalid.")
        project_object_id = ObjectId(project_id)
        try:
            project = connection.database.projects.find_one(
                {"_id": project_object_id}
            )
        except PyMongoError as error:
            raise HTTPException(
                status_code=503,
                detail="MongoDB could not load the project.",
            ) from error
        if project is None:
            raise HTTPException(status_code=404, detail="Project not found.")

    try:
        counts = coordinator.aggregate_deployment_status_counts(
            connection.database,
            project_object_id,
        )
    except coordinator.DeploymentRequestError as error:
        raise HTTPException(
            status_code=error.status_code,
            detail=error.message,
        ) from error
    except coordinator.DeploymentStoreError as error:
        raise HTTPException(
            status_code=503,
            detail="MongoDB could not load deployment status counts.",
        ) from error

    status_totals = {
        status: 0
        for status in (*DEPLOYMENT_STATUSES, *LEGACY_DEPLOYMENT_STATUSES)
    }
    for item in counts:
        status_totals[item["status"]] = item["count"]

    status_counts = [
        DeploymentStatusCount(status=status, count=count)
        for status, count in sorted(status_totals.items())
    ]
    return DeploymentStatusCountsResponse(
        project_id=str(project_object_id) if project_object_id is not None else None,
        total=sum(item.count for item in status_counts),
        status_counts=status_counts,
    )
