"""MongoDB-independent tests for deployment status reporting."""

from copy import deepcopy

from bson import ObjectId
from fastapi.testclient import TestClient
import pytest

from backend.database import connection
from backend.database.initialize import (
    DEPLOYMENT_STATUSES,
    LEGACY_DEPLOYMENT_STATUSES,
)
from backend.main import app


http = TestClient(app)


class FakeProjects:
    def __init__(self):
        self.documents = {}
        self.find_one_calls = []

    def find_one(self, query):
        self.find_one_calls.append(deepcopy(query))
        return self.documents.get(query["_id"])


class FakeDeployments:
    def __init__(self):
        self.results = []
        self.pipelines = []

    def aggregate(self, pipeline):
        self.pipelines.append(deepcopy(pipeline))
        return deepcopy(self.results)


class FakeDatabase:
    def __init__(self):
        self.projects = FakeProjects()
        self.deployments = FakeDeployments()


@pytest.fixture
def fake_database(monkeypatch):
    database = FakeDatabase()
    monkeypatch.setattr(connection, "database", database)
    return database


def _known_counts(**counts):
    expected = {
        status: 0
        for status in (*DEPLOYMENT_STATUSES, *LEGACY_DEPLOYMENT_STATUSES)
    }
    expected.update(counts)
    return [
        {"status": status, "count": count}
        for status, count in sorted(expected.items())
    ]


def test_global_status_counts_aggregates_all_and_preserves_extra_statuses(
    fake_database,
):
    fake_database.deployments.results = [
        {"status": "complete", "count": 2},
        {"status": "running", "count": 3},
        {"status": "future_status", "count": 4},
    ]

    response = http.get("/api/deployments/status-counts")

    assert response.status_code == 200
    assert response.json() == {
        "project_id": None,
        "total": 9,
        "status_counts": _known_counts(
            complete=2,
            running=3,
            future_status=4,
        ),
    }
    assert fake_database.deployments.pipelines == [
        [
            {"$group": {"_id": "$status", "count": {"$sum": 1}}},
            {"$sort": {"_id": 1}},
            {"$project": {"_id": 0, "status": "$_id", "count": 1}},
        ]
    ]
    assert fake_database.projects.find_one_calls == []


def test_project_status_counts_match_project_and_return_grouped_results(
    fake_database,
):
    project_id = ObjectId()
    fake_database.projects.documents[project_id] = {"_id": project_id}
    fake_database.deployments.results = [
        {"status": "failed", "count": 1},
        {"status": "running", "count": 2},
    ]

    response = http.get(
        f"/api/deployments/status-counts?project_id={project_id}"
    )

    assert response.status_code == 200
    assert response.json() == {
        "project_id": str(project_id),
        "total": 3,
        "status_counts": _known_counts(failed=1, running=2),
    }
    assert fake_database.deployments.pipelines == [
        [
            {"$match": {"project_id": project_id}},
            {"$group": {"_id": "$status", "count": {"$sum": 1}}},
            {"$sort": {"_id": 1}},
            {"$project": {"_id": 0, "status": "$_id", "count": 1}},
        ]
    ]
    assert fake_database.projects.find_one_calls == [{"_id": project_id}]


def test_project_without_deployments_returns_zero_for_known_statuses(
    fake_database,
):
    project_id = ObjectId()
    fake_database.projects.documents[project_id] = {"_id": project_id}

    response = http.get(
        f"/api/deployments/status-counts?project_id={project_id}"
    )

    assert response.status_code == 200
    assert response.json() == {
        "project_id": str(project_id),
        "total": 0,
        "status_counts": _known_counts(),
    }
    assert fake_database.deployments.pipelines == [
        [
            {"$match": {"project_id": project_id}},
            {"$group": {"_id": "$status", "count": {"$sum": 1}}},
            {"$sort": {"_id": 1}},
            {"$project": {"_id": 0, "status": "$_id", "count": 1}},
        ]
    ]


def test_invalid_project_id_does_not_query_project_or_deployments(fake_database):
    response = http.get(
        "/api/deployments/status-counts?project_id=not-an-object-id"
    )

    assert response.status_code == 400
    assert fake_database.projects.find_one_calls == []
    assert fake_database.deployments.pipelines == []


def test_missing_project_does_not_aggregate_deployments(fake_database):
    project_id = ObjectId()

    response = http.get(
        f"/api/deployments/status-counts?project_id={project_id}"
    )

    assert response.status_code == 404
    assert fake_database.projects.find_one_calls == [{"_id": project_id}]
    assert fake_database.deployments.pipelines == []
