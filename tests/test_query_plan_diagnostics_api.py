"""Fake-only tests for the fixed MongoDB query-plan diagnostics endpoint."""

from copy import deepcopy

from bson import ObjectId
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pymongo.errors import OperationFailure
import pytest

from backend.database import connection
from backend.routers.query_plan_diagnostics import router


class FakeProjects:
    def __init__(self):
        self.documents = {}
        self.find_one_calls = []

    def find_one(self, query):
        self.find_one_calls.append(deepcopy(query))
        return self.documents.get(query["_id"])


class FakeDatabase:
    def __init__(self):
        self.projects = FakeProjects()
        self.command_calls = []
        self.explain_result = {
            "queryPlanner": {
                "winningPlan": {
                    "queryPlan": {
                        "stage": "LIMIT",
                        "inputStage": {
                            "stage": "FETCH",
                            "inputStage": {
                                "stage": "IXSCAN",
                                "indexName": "project_id_1_created_at_-1",
                            },
                        },
                    },
                    "slotBasedPlan": {"stages": "fake internal plan"},
                }
            },
            "executionStats": {
                "nReturned": 2,
                "totalKeysExamined": 2,
                "totalDocsExamined": 2,
                "executionTimeMillis": 1,
            },
        }
        self.command_error = None

    def command(self, command):
        self.command_calls.append(deepcopy(command))
        if self.command_error is not None:
            raise self.command_error
        return deepcopy(self.explain_result)


@pytest.fixture
def api(monkeypatch):
    database = FakeDatabase()
    monkeypatch.setattr(connection, "database", database)
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        yield client, database


def test_explain_uses_fixed_command_and_returns_sanitized_execution_stats(api):
    client, database = api
    project_id = ObjectId()
    database.projects.documents[project_id] = {"_id": project_id}

    response = client.get(
        "/api/diagnostics/query-plans/deployment-history",
        params={
            "project_id": str(project_id),
            "collection": "projects",
            "filter": '{"status": "sensitive"}',
            "sort": "created_at:1",
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "query_name": "deployment_history_by_project",
        "uses_index": True,
        "winning_plan_stages": ["LIMIT", "FETCH", "IXSCAN"],
        "index_name": "project_id_1_created_at_-1",
        "nReturned": 2,
        "totalKeysExamined": 2,
        "totalDocsExamined": 2,
        "executionTimeMillis": 1,
    }
    assert database.projects.find_one_calls == [{"_id": project_id}]
    assert database.command_calls == [
        {
            "explain": {
                "find": "deployments",
                "filter": {"project_id": project_id},
                "sort": {"created_at": -1},
                "limit": 20,
            },
            "verbosity": "executionStats",
        }
    ]
    assert "sensitive" not in response.text
    assert "filter" not in response.json()


def test_collection_scan_plan_does_not_report_index_usage(api):
    client, database = api
    project_id = ObjectId()
    database.projects.documents[project_id] = {"_id": project_id}
    database.explain_result["queryPlanner"]["winningPlan"] = {
        "stage": "COLLSCAN",
        "direction": "forward",
    }

    response = client.get(
        "/api/diagnostics/query-plans/deployment-history",
        params={"project_id": str(project_id)},
    )

    assert response.status_code == 200
    assert response.json()["uses_index"] is False
    assert response.json()["winning_plan_stages"] == ["COLLSCAN"]
    assert response.json()["index_name"] is None


def test_covered_query_uses_fixed_projection_and_reports_coverage(api):
    client, database = api
    project_id = ObjectId()
    database.projects.documents[project_id] = {"_id": project_id}
    database.explain_result["queryPlanner"]["winningPlan"] = {
        "queryPlan": {
            "stage": "PROJECTION_COVERED",
            "inputStage": {
                "stage": "IXSCAN",
                "indexName": "project_id_1_created_at_-1",
            },
        },
        "slotBasedPlan": {"stages": "fake internal plan"},
    }
    database.explain_result["executionStats"]["totalDocsExamined"] = 0

    response = client.get(
        "/api/diagnostics/query-plans/deployment-history-covered",
        params={
            "project_id": str(project_id),
            "collection": "projects",
            "filter": '{"status": "sensitive"}',
            "projection": '{"secret": 1}',
            "sort": "created_at:1",
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "query_name": "deployment_history_covered_by_project",
        "uses_index": True,
        "is_covered": True,
        "winning_plan_stages": ["PROJECTION_COVERED", "IXSCAN"],
        "index_name": "project_id_1_created_at_-1",
        "nReturned": 2,
        "totalKeysExamined": 2,
        "totalDocsExamined": 0,
        "executionTimeMillis": 1,
    }
    assert database.command_calls == [
        {
            "explain": {
                "find": "deployments",
                "filter": {"project_id": project_id},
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
    ]
    assert "sensitive" not in response.text


def test_covered_query_with_fetch_stage_is_not_covered(api):
    client, database = api
    project_id = ObjectId()
    database.projects.documents[project_id] = {"_id": project_id}
    database.explain_result["queryPlanner"]["winningPlan"] = {
        "stage": "PROJECTION_DEFAULT",
        "inputStage": {
            "stage": "FETCH",
            "inputStage": {
                "stage": "IXSCAN",
                "indexName": "project_id_1_created_at_-1",
            },
        },
    }
    database.explain_result["executionStats"]["totalDocsExamined"] = 0

    response = client.get(
        "/api/diagnostics/query-plans/deployment-history-covered",
        params={"project_id": str(project_id)},
    )

    assert response.status_code == 200
    assert response.json()["uses_index"] is True
    assert response.json()["is_covered"] is False
    assert response.json()["winning_plan_stages"] == [
        "PROJECTION_DEFAULT",
        "FETCH",
        "IXSCAN",
    ]


def test_covered_query_with_collection_scan_is_not_covered(api):
    client, database = api
    project_id = ObjectId()
    database.projects.documents[project_id] = {"_id": project_id}
    database.explain_result["queryPlanner"]["winningPlan"] = {
        "stage": "COLLSCAN",
        "direction": "forward",
    }
    database.explain_result["executionStats"]["totalDocsExamined"] = 0

    response = client.get(
        "/api/diagnostics/query-plans/deployment-history-covered",
        params={"project_id": str(project_id)},
    )

    assert response.status_code == 200
    assert response.json()["uses_index"] is False
    assert response.json()["is_covered"] is False
    assert response.json()["winning_plan_stages"] == ["COLLSCAN"]


def test_covered_query_with_document_reads_is_not_covered(api):
    client, database = api
    project_id = ObjectId()
    database.projects.documents[project_id] = {"_id": project_id}
    database.explain_result["queryPlanner"]["winningPlan"] = {
        "stage": "PROJECTION_COVERED",
        "inputStage": {
            "stage": "IXSCAN",
            "indexName": "project_id_1_created_at_-1",
        },
    }
    database.explain_result["executionStats"]["totalDocsExamined"] = 1

    response = client.get(
        "/api/diagnostics/query-plans/deployment-history-covered",
        params={"project_id": str(project_id)},
    )

    assert response.status_code == 200
    assert response.json()["uses_index"] is True
    assert response.json()["is_covered"] is False
    assert response.json()["totalDocsExamined"] == 1


def test_invalid_project_id_does_not_query_or_explain(api):
    client, database = api

    response = client.get(
        "/api/diagnostics/query-plans/deployment-history",
        params={"project_id": "not-an-object-id"},
    )

    assert response.status_code == 400
    assert database.projects.find_one_calls == []
    assert database.command_calls == []


def test_invalid_project_id_does_not_run_covered_query_explain(api):
    client, database = api

    response = client.get(
        "/api/diagnostics/query-plans/deployment-history-covered",
        params={"project_id": "not-an-object-id"},
    )

    assert response.status_code == 400
    assert database.projects.find_one_calls == []
    assert database.command_calls == []


def test_nonexistent_project_does_not_run_explain(api):
    client, database = api
    project_id = ObjectId()

    response = client.get(
        "/api/diagnostics/query-plans/deployment-history",
        params={"project_id": str(project_id)},
    )

    assert response.status_code == 404
    assert database.projects.find_one_calls == [{"_id": project_id}]
    assert database.command_calls == []


def test_nonexistent_project_does_not_run_covered_query_explain(api):
    client, database = api
    project_id = ObjectId()

    response = client.get(
        "/api/diagnostics/query-plans/deployment-history-covered",
        params={"project_id": str(project_id)},
    )

    assert response.status_code == 404
    assert database.projects.find_one_calls == [{"_id": project_id}]
    assert database.command_calls == []


def test_mongodb_command_failure_returns_sanitized_503(api):
    client, database = api
    project_id = ObjectId()
    database.projects.documents[project_id] = {"_id": project_id}
    database.command_error = OperationFailure(
        "sensitive server detail: private-index-name"
    )

    response = client.get(
        "/api/diagnostics/query-plans/deployment-history",
        params={"project_id": str(project_id)},
    )

    assert response.status_code == 503
    assert response.json()["detail"] == {
        "code": "query_plan_unavailable",
        "message": "MongoDB could not generate query-plan diagnostics.",
    }
    assert "private-index-name" not in response.text


def test_covered_query_mongodb_failure_returns_sanitized_503(api):
    client, database = api
    project_id = ObjectId()
    database.projects.documents[project_id] = {"_id": project_id}
    database.command_error = OperationFailure(
        "sensitive server detail: private-index-name"
    )

    response = client.get(
        "/api/diagnostics/query-plans/deployment-history-covered",
        params={"project_id": str(project_id)},
    )

    assert response.status_code == 503
    assert response.json()["detail"] == {
        "code": "query_plan_unavailable",
        "message": "MongoDB could not generate query-plan diagnostics.",
    }
    assert "private-index-name" not in response.text
