"""Read-only, fixed-query MongoDB explain diagnostics."""

from dataclasses import dataclass
from typing import Literal, NoReturn

from bson import ObjectId
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from pymongo.errors import PyMongoError

from backend.database import connection


router = APIRouter(prefix="/api/diagnostics", tags=["diagnostics"])

QUERY_NAME = "deployment_history_by_project"
COVERED_QUERY_NAME = "deployment_history_covered_by_project"
INDEX_SCAN_STAGES = frozenset({"IXSCAN", "EXPRESS_IXSCAN", "DISTINCT_SCAN"})


class QueryPlanResponse(BaseModel):
    """Sanitized execution statistics for the fixed deployment-history query."""

    query_name: Literal["deployment_history_by_project"]
    uses_index: bool
    winning_plan_stages: list[str]
    index_name: str | None
    n_returned: int = Field(serialization_alias="nReturned")
    total_keys_examined: int = Field(serialization_alias="totalKeysExamined")
    total_docs_examined: int = Field(serialization_alias="totalDocsExamined")
    execution_time_millis: int = Field(serialization_alias="executionTimeMillis")


class CoveredQueryPlanResponse(BaseModel):
    """Sanitized execution statistics and coverage result for a fixed query."""

    query_name: Literal["deployment_history_covered_by_project"]
    uses_index: bool
    is_covered: bool
    winning_plan_stages: list[str]
    index_name: str | None
    n_returned: int = Field(serialization_alias="nReturned")
    total_keys_examined: int = Field(serialization_alias="totalKeysExamined")
    total_docs_examined: int = Field(serialization_alias="totalDocsExamined")
    execution_time_millis: int = Field(serialization_alias="executionTimeMillis")


class ExplainResponseError(ValueError):
    """MongoDB returned an explain document without the expected statistics."""


@dataclass(frozen=True)
class ParsedExplain:
    winning_plan_stages: list[str]
    index_name: str | None
    uses_index: bool
    n_returned: int
    total_keys_examined: int
    total_docs_examined: int
    execution_time_millis: int


def _winning_plan_summary(plan: object) -> tuple[list[str], str | None]:
    if not isinstance(plan, (dict, list)):
        raise ExplainResponseError("The winning plan is missing.")

    stages: list[str] = []
    seen_stages: set[str] = set()
    index_names: list[str] = []

    def visit(node: object) -> None:
        if isinstance(node, dict):
            stage = node.get("stage")
            if isinstance(stage, str) and stage not in seen_stages:
                stages.append(stage)
                seen_stages.add(stage)
            if isinstance(stage, str) and stage in INDEX_SCAN_STAGES:
                index_name = node.get("indexName")
                if isinstance(index_name, str) and index_name not in index_names:
                    index_names.append(index_name)
            for value in node.values():
                visit(value)
        elif isinstance(node, list):
            for value in node:
                visit(value)

    visit(plan)
    if not stages:
        raise ExplainResponseError("The winning plan has no recognizable stages.")
    return stages, index_names[0] if index_names else None


def _execution_stat(stats: object, key: str) -> int:
    if not isinstance(stats, dict):
        raise ExplainResponseError("Execution statistics are missing.")
    value = stats.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ExplainResponseError("An execution statistic is invalid.")
    return value


def _parse_explain(explain: object) -> ParsedExplain:
    if not isinstance(explain, dict):
        raise ExplainResponseError("The explain response is invalid.")
    query_planner = explain.get("queryPlanner")
    if not isinstance(query_planner, dict):
        raise ExplainResponseError("The query planner result is missing.")

    stages, index_name = _winning_plan_summary(
        query_planner.get("winningPlan")
    )
    stats = explain.get("executionStats")
    uses_index = index_name is not None or any(
        stage in INDEX_SCAN_STAGES for stage in stages
    )
    return ParsedExplain(
        winning_plan_stages=stages,
        index_name=index_name,
        uses_index=uses_index,
        n_returned=_execution_stat(stats, "nReturned"),
        total_keys_examined=_execution_stat(stats, "totalKeysExamined"),
        total_docs_examined=_execution_stat(stats, "totalDocsExamined"),
        execution_time_millis=_execution_stat(stats, "executionTimeMillis"),
    )


def _format_explain_response(explain: object) -> QueryPlanResponse:
    parsed = _parse_explain(explain)
    return QueryPlanResponse(
        query_name=QUERY_NAME,
        uses_index=parsed.uses_index,
        winning_plan_stages=parsed.winning_plan_stages,
        index_name=parsed.index_name,
        n_returned=parsed.n_returned,
        total_keys_examined=parsed.total_keys_examined,
        total_docs_examined=parsed.total_docs_examined,
        execution_time_millis=parsed.execution_time_millis,
    )


def _format_covered_explain_response(
    explain: object,
) -> CoveredQueryPlanResponse:
    parsed = _parse_explain(explain)
    return CoveredQueryPlanResponse(
        query_name=COVERED_QUERY_NAME,
        uses_index=parsed.uses_index,
        is_covered=(
            parsed.uses_index
            and "FETCH" not in parsed.winning_plan_stages
            and parsed.total_docs_examined == 0
        ),
        winning_plan_stages=parsed.winning_plan_stages,
        index_name=parsed.index_name,
        n_returned=parsed.n_returned,
        total_keys_examined=parsed.total_keys_examined,
        total_docs_examined=parsed.total_docs_examined,
        execution_time_millis=parsed.execution_time_millis,
    )


def _validated_project_id(project_id: str) -> ObjectId:
    if not ObjectId.is_valid(project_id):
        raise HTTPException(status_code=400, detail="The project ID is invalid.")
    return ObjectId(project_id)


def _require_project(database, project_id: ObjectId) -> None:
    try:
        project = database.projects.find_one({"_id": project_id})
    except PyMongoError as error:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "query_plan_unavailable",
                "message": "MongoDB could not load the project for query-plan diagnostics.",
            },
        ) from error
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found.")


def _run_explain(database, command: dict) -> object:
    try:
        return database.command(command)
    except PyMongoError as error:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "query_plan_unavailable",
                "message": "MongoDB could not generate query-plan diagnostics.",
            },
        ) from error


def _raise_unsupported_explain(error: ExplainResponseError) -> NoReturn:
    raise HTTPException(
        status_code=503,
        detail={
            "code": "query_plan_unavailable",
            "message": "MongoDB returned unsupported query-plan diagnostics.",
        },
    ) from error


@router.get(
    "/query-plans/deployment-history",
    response_model=QueryPlanResponse,
)
def explain_deployment_history(
    project_id: str = Query(...),
) -> QueryPlanResponse:
    """Explain a bounded project deployment-history query."""
    project_object_id = _validated_project_id(project_id)
    database = connection.database
    _require_project(database, project_object_id)

    command = {
        "explain": {
            "find": "deployments",
            "filter": {"project_id": project_object_id},
            "sort": {"created_at": -1},
            "limit": 20,
        },
        "verbosity": "executionStats",
    }
    explain = _run_explain(database, command)
    try:
        return _format_explain_response(explain)
    except ExplainResponseError as error:
        _raise_unsupported_explain(error)


@router.get(
    "/query-plans/deployment-history-covered",
    response_model=CoveredQueryPlanResponse,
)
def explain_covered_deployment_history(
    project_id: str = Query(...),
) -> CoveredQueryPlanResponse:
    """Explain a fixed deployment-history query projecting only indexed fields."""
    project_object_id = _validated_project_id(project_id)
    database = connection.database
    _require_project(database, project_object_id)

    command = {
        "explain": {
            "find": "deployments",
            "filter": {"project_id": project_object_id},
            "projection": {
                "_id": 0,
                "project_id": 1,
                "created_at": 1,
            },
            "sort": {"created_at": -1},
            "limit": 20,
        },
        "verbosity": "executionStats",
    }
    explain = _run_explain(database, command)
    try:
        return _format_covered_explain_response(explain)
    except ExplainResponseError as error:
        _raise_unsupported_explain(error)
