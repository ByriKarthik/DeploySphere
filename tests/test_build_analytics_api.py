"""MongoDB-independent API tests for bounded build and failure analytics."""

from copy import deepcopy
from datetime import datetime, timezone

from bson import ObjectId
from fastapi.testclient import TestClient
from pymongo.errors import PyMongoError

from backend.database import connection
from backend.main import app


http = TestClient(app)
NOW = datetime(2026, 11, 16, 12, 0, tzinfo=timezone.utc)


class FakeProjects:
    def __init__(self):
        self.documents = {}
        self.find_one_calls = []
        self.find_calls = []

    def find_one(self, query):
        self.find_one_calls.append(deepcopy(query))
        return self.documents.get(query["_id"])

    def find(self, query, projection):
        self.find_calls.append((deepcopy(query), deepcopy(projection)))
        ids = query["_id"]["$in"]
        return [
            {"_id": project_id, "name": self.documents[project_id]["name"]}
            for project_id in ids
            if project_id in self.documents
        ]


class FakeAnalyticsCollection:
    def __init__(self):
        self.analytics_result = []
        self.recent_results = []
        self.average_documents = None
        self.pipelines = []
        self.error = None

    def aggregate(self, pipeline):
        self.pipelines.append(deepcopy(pipeline))
        if self.error is not None:
            raise self.error
        if any("$facet" in stage for stage in pipeline):
            result = deepcopy(self.analytics_result)
            if self.average_documents is not None:
                match = pipeline[0]["$match"]
                average_expression = pipeline[1]["$facet"]["summary"][0][
                    "$group"
                ]["average_duration_seconds"]["$avg"]
                condition = average_expression["$cond"]
                eligible_statuses = condition[0]["$in"][1]
                duration_field = condition[1][1:]
                start = match["created_at"]["$gte"]
                end = match["created_at"]["$lte"]
                durations = [
                    document.get(duration_field)
                    for document in self.average_documents
                    if document.get("status") in eligible_statuses
                    and isinstance(document.get("created_at"), datetime)
                    and start <= document["created_at"] <= end
                    and isinstance(document.get(duration_field), (int, float))
                    and not isinstance(document.get(duration_field), bool)
                ]
                if result and result[0].get("summary"):
                    result[0]["summary"][0]["average_duration_seconds"] = (
                        sum(durations) / len(durations) if durations else None
                    )
            return result
        return deepcopy(self.recent_results)


class FakeDatabase:
    def __init__(self):
        self.projects = FakeProjects()
        self.image_builds = FakeAnalyticsCollection()
        self.deployments = FakeAnalyticsCollection()


def _failure(project_id, at, *, kind_id=None, error=None, status="failed"):
    return {
        "_id": kind_id or ObjectId(),
        "project_id": project_id,
        "status": status,
        "created_at": at,
        **({"error": error} if error is not None else {}),
    }


def _stored_build(project_id, status, created_at, *, duration=None):
    document = {
        "_id": ObjectId(),
        "project_id": project_id,
        "workspace_id": ObjectId(),
        "detection_id": ObjectId(),
        "commit_hash": "a" * 40,
        "attempt_id": ObjectId().binary.hex(),
        "status": status,
        "image_tag": "deploysphere:test",
        "build_context": ".",
        "dockerfile_path": "Dockerfile",
        "created_at": created_at,
        "updated_at": created_at,
    }
    if duration is not None:
        document["build_duration"] = duration
    return document


def _analytics(summary, statuses=(), failures=()):
    return [
        {
            "summary": [summary] if summary else [],
            "status_counts": list(statuses),
            "failure_counts": list(failures),
        }
    ]


def test_build_analytics_aggregates_known_outcomes_and_recent_failures(monkeypatch):
    database = FakeDatabase()
    project_id = ObjectId()
    database.projects.documents[project_id] = {
        "_id": project_id,
        "name": "DeploySphere",
    }
    database.image_builds.analytics_result = _analytics(
        {
            "total_builds": 5,
            "succeeded_builds": 2,
            "failed_builds": 1,
            "average_duration_seconds": 18.25,
        },
        statuses=[
            {"status": "building", "count": 1},
            {"status": "cancelled", "count": 1},
            {"status": "failed", "count": 1},
            {"status": "succeeded", "count": 2},
        ],
        failures=[
            {"error_code": "docker_build_failed", "count": 1},
        ],
    )
    build_failure = _failure(
        project_id,
        datetime(2026, 11, 15, tzinfo=timezone.utc),
        error={"code": "docker_build_failed", "message": "Build failed"},
    )
    deployment_failure = _failure(
        project_id,
        datetime(2026, 11, 14, tzinfo=timezone.utc),
        error={"code": "container_start_failed", "message": "Start failed"},
    )
    unknown_deployment = _failure(
        project_id,
        datetime(2026, 11, 16, tzinfo=timezone.utc),
        status="unknown",
        error={"code": "outcome_unknown", "message": "Outcome unknown"},
    )
    database.image_builds.recent_results = [build_failure]
    database.deployments.recent_results = [
        unknown_deployment,
        deployment_failure,
    ]
    monkeypatch.setattr(connection, "database", database)

    response = http.get("/api/analytics/builds?days=30&limit=5")

    assert response.status_code == 200
    result = response.json()
    assert result["total_builds"] == 5
    assert result["project_id"] is None
    assert result["succeeded_builds"] == 2
    assert result["failed_builds"] == 1
    assert result["resolved_builds"] == 3
    assert result["success_rate_percent"] == 66.7
    assert result["average_duration_seconds"] == 18.25
    assert result["status_counts"] == [
        {"status": "building", "count": 1},
        {"status": "cancelled", "count": 1},
        {"status": "failed", "count": 1},
        {"status": "succeeded", "count": 2},
    ]
    assert result["failure_counts"] == [
        {"error_code": "docker_build_failed", "count": 1}
    ]
    assert [item["kind"] for item in result["recent_failures"]] == [
        "build",
        "deployment",
    ]
    assert all(item["status"] == "failed" for item in result["recent_failures"])
    assert all(
        item["project_name"] == "DeploySphere"
        for item in result["recent_failures"]
    )
    assert result["recent_failures"][0]["project_id"] == str(project_id)

    build_pipeline = database.image_builds.pipelines[0]
    assert build_pipeline[0]["$match"]["created_at"]["$gte"]
    assert build_pipeline[0]["$match"]["created_at"]["$lte"]
    assert build_pipeline[0]["$match"]["created_at"]["$type"] == "date"
    assert build_pipeline[1]["$facet"]["failure_counts"][0] == {
        "$match": {"status": "failed"}
    }
    assert database.image_builds.pipelines[1][0]["$match"]["status"] == "failed"
    assert database.deployments.pipelines[0][0]["$match"]["status"] == "failed"


def test_build_analytics_returns_requested_project_filter(monkeypatch):
    database = FakeDatabase()
    project_id = ObjectId()
    database.projects.documents[project_id] = {
        "_id": project_id,
        "name": "DeploySphere",
    }
    database.image_builds.analytics_result = _analytics(None)
    monkeypatch.setattr(connection, "database", database)

    response = http.get(
        "/api/analytics/builds",
        params={"project_id": str(project_id)},
    )

    assert response.status_code == 200
    assert response.json()["project_id"] == str(project_id)
    assert database.image_builds.pipelines[0][0]["$match"]["project_id"] == project_id


def test_build_analytics_handles_empty_history(monkeypatch):
    database = FakeDatabase()
    database.image_builds.analytics_result = _analytics(None)
    monkeypatch.setattr(connection, "database", database)

    response = http.get("/api/analytics/builds")

    assert response.status_code == 200
    result = response.json()
    assert result["total_builds"] == 0
    assert result["succeeded_builds"] == 0
    assert result["failed_builds"] == 0
    assert result["resolved_builds"] == 0
    assert result["success_rate_percent"] is None
    assert result["average_duration_seconds"] is None
    assert result["status_counts"] == []
    assert result["failure_counts"] == []
    assert result["recent_failures"] == []


def test_build_analytics_handles_missing_error_and_duration_fields(monkeypatch):
    database = FakeDatabase()
    project_id = ObjectId()
    database.image_builds.analytics_result = _analytics(
        {
            "total_builds": 1,
            "succeeded_builds": 0,
            "failed_builds": 1,
            "average_duration_seconds": None,
        },
        statuses=[{"status": "failed", "count": 1}],
        failures=[{"error_code": "unspecified", "count": 1}],
    )
    database.image_builds.recent_results = [
        _failure(project_id, datetime(2026, 11, 15, tzinfo=timezone.utc))
    ]
    monkeypatch.setattr(connection, "database", database)

    response = http.get("/api/analytics/builds")

    assert response.status_code == 200
    result = response.json()
    assert result["average_duration_seconds"] is None
    assert result["failure_counts"] == [
        {"error_code": "unspecified", "count": 1}
    ]
    assert result["recent_failures"][0]["error_code"] is None
    assert result["recent_failures"][0]["error_message"] is None
    assert database.image_builds.pipelines[0][1]["$facet"]["failure_counts"][1][
        "$group"
    ]["_id"]["$cond"][0]["$eq"][1] == "string"


def test_build_average_uses_persisted_build_duration_documents(monkeypatch):
    database = FakeDatabase()
    project_id = ObjectId()
    now = datetime.now(timezone.utc)
    database.image_builds.analytics_result = _analytics(
        {
            "total_builds": 4,
            "succeeded_builds": 1,
            "failed_builds": 2,
            "average_duration_seconds": None,
        }
    )
    database.image_builds.average_documents = [
        _stored_build(project_id, "succeeded", now, duration=12.5),
        _stored_build(project_id, "failed", now, duration=7.5),
        _stored_build(project_id, "building", now, duration=900.0),
        _stored_build(project_id, "failed", now),
    ]
    monkeypatch.setattr(connection, "database", database)

    response = http.get("/api/analytics/builds")

    assert response.status_code == 200
    assert response.json()["average_duration_seconds"] == 10.0
    average_expression = database.image_builds.pipelines[0][1]["$facet"][
        "summary"
    ][0]["$group"]["average_duration_seconds"]["$avg"]
    assert average_expression["$cond"][1] == "$build_duration"
    assert "build_duration" in database.image_builds.average_documents[0]
    assert "build_duration" not in database.image_builds.average_documents[3]


def test_recent_failures_safely_handles_malformed_optional_fields(monkeypatch):
    database = FakeDatabase()
    missing_project_and_error = {
        "_id": ObjectId(),
        "status": "failed",
        "created_at": datetime(2026, 11, 15, tzinfo=timezone.utc),
        "error": "malformed error document",
    }
    malformed_project_and_error_fields = _failure(
        "not-an-object-id",
        datetime(2026, 11, 14, tzinfo=timezone.utc),
        error={"code": 42, "message": ["not", "text"]},
    )
    missing_date = _failure(
        ObjectId(),
        datetime(2026, 11, 13, tzinfo=timezone.utc),
        error={"code": "missing_date"},
    )
    missing_date.pop("created_at")
    malformed_date = _failure(
        ObjectId(),
        "not-a-date",
        error={"code": "malformed_date"},
    )
    database.image_builds.recent_results = [
        missing_project_and_error,
        missing_date,
    ]
    database.deployments.recent_results = [
        malformed_project_and_error_fields,
        malformed_date,
    ]
    monkeypatch.setattr(connection, "database", database)

    response = http.get("/api/analytics/builds")

    assert response.status_code == 200
    failures = response.json()["recent_failures"]
    assert {item["id"] for item in failures} == {
        str(missing_project_and_error["_id"]),
        str(malformed_project_and_error_fields["_id"]),
    }
    assert all(item["project_id"] is None for item in failures)
    assert all(item["project_name"] is None for item in failures)
    assert all(item["error_code"] is None for item in failures)
    assert all(item["error_message"] is None for item in failures)


def test_recent_failure_error_message_is_capped_without_mutating_document(
    monkeypatch,
):
    database = FakeDatabase()
    original_message = "x" * 700
    failure = _failure(
        ObjectId(),
        datetime(2026, 11, 15, tzinfo=timezone.utc),
        error={"code": "build_failed", "message": original_message},
    )
    database.image_builds.recent_results = [failure]
    monkeypatch.setattr(connection, "database", database)

    response = http.get("/api/analytics/builds")

    assert response.status_code == 200
    assert len(response.json()["recent_failures"][0]["error_message"]) == 500
    assert failure["error"]["message"] == original_message


def test_build_analytics_does_not_convert_unknown_deployments_to_failures(
    monkeypatch,
):
    database = FakeDatabase()
    database.image_builds.analytics_result = _analytics(
        {
            "total_builds": 1,
            "succeeded_builds": 0,
            "failed_builds": 0,
            "average_duration_seconds": None,
        },
        statuses=[{"status": "building", "count": 1}],
    )
    database.deployments.recent_results = [
        _failure(
            ObjectId(),
            datetime(2026, 11, 15, tzinfo=timezone.utc),
            status="unknown",
            error={"code": "outcome_unknown", "message": "Not confirmed"},
        )
    ]
    monkeypatch.setattr(connection, "database", database)

    response = http.get("/api/analytics/builds")

    assert response.status_code == 200
    result = response.json()
    assert result["failed_builds"] == 0
    assert result["success_rate_percent"] is None
    assert result["recent_failures"] == []


def test_build_analytics_rejects_invalid_project_id():
    response = http.get(
        "/api/analytics/builds",
        params={"project_id": "not-an-object-id"},
    )

    assert response.status_code == 400


def test_build_analytics_returns_404_for_missing_project(monkeypatch):
    database = FakeDatabase()
    monkeypatch.setattr(connection, "database", database)

    response = http.get(
        "/api/analytics/builds",
        params={"project_id": str(ObjectId())},
    )

    assert response.status_code == 404


def test_build_analytics_returns_503_when_aggregation_fails(monkeypatch):
    database = FakeDatabase()
    database.image_builds.error = PyMongoError("database unavailable")
    monkeypatch.setattr(connection, "database", database)

    response = http.get("/api/analytics/builds")

    assert response.status_code == 503


def test_build_analytics_returns_503_when_project_lookup_fails(monkeypatch):
    database = FakeDatabase()

    def fail_project_lookup(query):
        raise PyMongoError("database unavailable")

    monkeypatch.setattr(database.projects, "find_one", fail_project_lookup)
    monkeypatch.setattr(connection, "database", database)

    response = http.get(
        "/api/analytics/builds",
        params={"project_id": str(ObjectId())},
    )

    assert response.status_code == 503


def test_build_analytics_validates_days_and_limit():
    invalid_params = [
        {"days": 0},
        {"days": 366},
        {"limit": 0},
        {"limit": 51},
    ]

    for params in invalid_params:
        response = http.get("/api/analytics/builds", params=params)
        assert response.status_code == 422, params
