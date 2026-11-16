"""Deployment reporting endpoints."""

from bson import ObjectId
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


class DeploymentStatusCount(BaseModel):
    """Count of deployments in one status."""

    status: str
    count: int


class DeploymentStatusCountsResponse(BaseModel):
    """Deployment status totals for all projects or one selected project."""

    project_id: str | None
    total: int
    status_counts: list[DeploymentStatusCount]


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
