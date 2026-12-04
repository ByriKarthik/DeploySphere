"""Mocked API tests for bounded recovery-history endpoints."""

import base64
import json
from datetime import datetime, timezone

from bson import ObjectId
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pymongo.errors import PyMongoError
import pytest

from backend.routers import recovered_history


app = FastAPI()
app.include_router(recovered_history.router)
http = TestClient(app)
CREATED_AT = datetime(2026, 11, 16, 12, 0, tzinfo=timezone.utc)


def _matches(document, query):
    for field, condition in query.items():
        if field == "$or":
            if not any(_matches(document, clause) for clause in condition):
                return False
            continue
        if isinstance(condition, dict):
            value = document.get(field)
            for operator, expected in condition.items():
                if operator == "$in" and value not in expected:
                    return False
                if operator == "$type" and expected == "date":
                    if not isinstance(value, datetime):
                        return False
                if operator == "$lt" and not _mongo_date(value) < _mongo_date(expected):
                    return False
            continue
        actual = document.get(field)
        if _mongo_date(actual) != _mongo_date(condition):
            return False
    return True


def _project_document(document, projection):
    """Apply the inclusion projections used by the recovery endpoints."""
    if not projection:
        return document
    included = [field for field, enabled in projection.items() if enabled == 1]
    if not included:
        return document
    result = {}
    missing = object()
    if projection.get("_id", 1) != 0 and "_id" in document:
        result["_id"] = document["_id"]
    for path in included:
        value = document
        parts = path.split(".")
        for part in parts:
            if not isinstance(value, dict) or part not in value:
                value = missing
                break
            value = value[part]
        if value is missing:
            continue
        target = result
        for part in parts[:-1]:
            target = target.setdefault(part, {})
        target[parts[-1]] = value
    return result


def _mongo_date(value):
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        return value.replace(microsecond=(value.microsecond // 1000) * 1000)
    return value


class FakeCursor:
    def __init__(self, documents):
        self.documents = list(documents)
        self.sort_spec = None
        self.limit_value = None

    def sort(self, sort_spec):
        self.sort_spec = sort_spec
        for field, direction in reversed(sort_spec):
            self.documents.sort(
            key=lambda document: _mongo_date(document[field]),
                reverse=direction < 0,
            )
        return self

    def limit(self, value):
        self.limit_value = value
        self.documents = self.documents[:value]
        return self

    def __iter__(self):
        return iter(self.documents)


class FakeCollection:
    def __init__(self, documents=()):
        self.documents = list(documents)
        self.find_calls = []
        self.find_one_calls = []
        self.find_error = None
        self.find_one_error = None
        self.last_cursor = None
        self.find_count = 0

    def find(self, query=None, projection=None):
        self.find_count += 1
        self.find_calls.append((query, projection))
        if self.find_error is not None:
            raise self.find_error
        query = query or {}
        matching = [
            _project_document(document, projection)
            for document in self.documents
            if _matches(document, query)
        ]
        self.last_cursor = FakeCursor(matching)
        return self.last_cursor

    def find_one(self, query, projection=None):
        self.find_one_calls.append((query, projection))
        if self.find_one_error is not None:
            raise self.find_one_error
        document = next(
            (item for item in self.documents if _matches(item, query)), None
        )
        return _project_document(document, projection) if document else None


class FakeDatabase:
    def __init__(self):
        self.projects = FakeCollection()
        self.repository_workspaces = FakeCollection()
        self.application_detections = FakeCollection()
        self.image_builds = FakeCollection()
        self.deployments = FakeCollection()


def _project(project_id, created_at=CREATED_AT, **fields):
    document = {
        "_id": project_id,
        "name": "Archived project",
        "repository_url": "https://github.com/example/archive",
        "branch": "main",
        "created_at": created_at,
    }
    document.update(fields)
    return document


def _history_record(record_id, project_id, **fields):
    return {
        "_id": record_id,
        "project_id": project_id,
        "status": "failed",
        "created_at": CREATED_AT,
        **fields,
    }


def _encode_test_cursor(payload):
    encoded = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":")).encode("utf-8")
    )
    return encoded.decode("ascii").rstrip("=")


def _cursor_payload(kind="projects", scope=None, **overrides):
    payload = {
        "version": 1,
        "kind": kind,
        "scope": scope,
        "created_at": CREATED_AT.isoformat(timespec="microseconds"),
        "id": "000000000000000000000001",
    }
    payload.update(overrides)
    return payload


def _use_database(monkeypatch, database):
    monkeypatch.setattr(recovered_history, "_recovery_database", database)


def test_project_page_default_and_maximum_limits(monkeypatch):
    database = FakeDatabase()
    database.projects.documents = [
        _project(ObjectId(), CREATED_AT.replace(microsecond=index))
        for index in range(51)
    ]
    _use_database(monkeypatch, database)

    default_response = http.get("/api/recovered/projects/page")

    assert default_response.status_code == 200
    assert default_response.json()["limit"] == 20
    assert len(default_response.json()["projects"]) == 20
    assert default_response.json()["has_more"] is True
    assert database.projects.last_cursor.limit_value == 21

    max_response = http.get("/api/recovered/projects/page?limit=50")

    assert max_response.status_code == 200
    assert max_response.json()["limit"] == 50
    assert len(max_response.json()["projects"]) == 50
    assert database.projects.last_cursor.limit_value == 51
    assert http.get("/api/recovered/projects/page?limit=51").status_code == 422


def test_project_cursor_pages_tie_break_equal_timestamps_by_id(monkeypatch):
    database = FakeDatabase()
    project_ids = [
        ObjectId("000000000000000000000001"),
        ObjectId("000000000000000000000002"),
        ObjectId("000000000000000000000003"),
    ]
    database.projects.documents = [
        _project(project_id) for project_id in project_ids
    ]
    _use_database(monkeypatch, database)

    first_page = http.get("/api/recovered/projects/page?limit=2").json()

    assert [item["id"] for item in first_page["projects"]] == [
        str(project_ids[2]),
        str(project_ids[1]),
    ]
    assert first_page["has_more"] is True
    assert first_page["next_cursor"]
    assert database.projects.last_cursor.sort_spec == [
        ("created_at", -1),
        ("_id", -1),
    ]

    second_page = http.get(
        "/api/recovered/projects/page",
        params={"limit": 2, "cursor": first_page["next_cursor"]},
    ).json()

    assert [item["id"] for item in second_page["projects"]] == [
        str(project_ids[0])
    ]
    assert second_page["has_more"] is False
    assert second_page["next_cursor"] is None
    cursor_filter = database.projects.find_calls[-1][0]["$or"]
    assert cursor_filter == [
        {"created_at": {"$lt": CREATED_AT}},
        {
            "created_at": CREATED_AT,
            "_id": {"$lt": project_ids[1]},
        },
    ]


def test_project_page_rejects_malformed_cursor_without_querying(monkeypatch):
    database = FakeDatabase()
    _use_database(monkeypatch, database)

    response = http.get(
        "/api/recovered/projects/page",
        params={"cursor": "not/a/valid/cursor"},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "The cursor is invalid."
    assert database.projects.find_calls == []


@pytest.mark.parametrize(
    "payload",
    [
        _cursor_payload(version=2),
        _cursor_payload(id="not-an-object-id"),
        _cursor_payload(created_at="not-a-timestamp"),
        _cursor_payload(created_at="2026-11-16T12:00:00"),
        {
            "version": 1,
            "kind": "projects",
            "scope": None,
            "created_at": CREATED_AT.isoformat(),
        },
        _cursor_payload(kind="builds"),
        _cursor_payload(**{"$where": "this.status == 'failed'"}),
    ],
    ids=[
        "version",
        "object-id",
        "timestamp",
        "timezone",
        "missing-field",
        "endpoint",
        "operator-injection",
    ],
)
def test_project_cursor_validation_categories_return_400(monkeypatch, payload):
    database = FakeDatabase()
    _use_database(monkeypatch, database)

    response = http.get(
        "/api/recovered/projects/page",
        params={"cursor": _encode_test_cursor(payload)},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "The cursor is invalid."
    assert database.projects.find_calls == []


@pytest.mark.parametrize(
    "cursor",
    [
        "%%%not-base64%%%",
        base64.urlsafe_b64encode(b"{invalid json").decode("ascii").rstrip("="),
    ],
    ids=["base64", "json"],
)
def test_project_cursor_rejects_malformed_encoding_and_json(monkeypatch, cursor):
    database = FakeDatabase()
    _use_database(monkeypatch, database)

    response = http.get("/api/recovered/projects/page", params={"cursor": cursor})

    assert response.status_code == 400
    assert database.projects.find_calls == []


def test_history_cursor_rejects_other_project_scope(monkeypatch):
    database = FakeDatabase()
    project_id = ObjectId("000000000000000000000061")
    other_project_id = ObjectId("000000000000000000000062")
    database.projects.documents = [_project(project_id)]
    _use_database(monkeypatch, database)
    cursor = _encode_test_cursor(
        _cursor_payload("builds", scope=str(other_project_id))
    )

    response = http.get(
        f"/api/recovered/projects/{project_id}/history",
        params={"build_cursor": cursor},
    )

    assert response.status_code == 400
    assert database.projects.find_one_calls == []


def test_project_page_is_empty_when_no_valid_timestamped_projects_exist(
    monkeypatch,
):
    database = FakeDatabase()
    database.projects.documents = [
        _project(ObjectId(), created_at=None),
        _project(ObjectId(), created_at="not-a-date"),
    ]
    _use_database(monkeypatch, database)

    response = http.get("/api/recovered/projects/page")

    assert response.status_code == 200
    assert response.json()["projects"] == []
    assert response.json()["has_more"] is False
    assert response.json()["next_cursor"] is None
    assert database.projects.find_calls[0][0]["created_at"] == {
        "$type": "date"
    }
    assert database.repository_workspaces.find_calls == []
    assert database.application_detections.find_calls == []


def test_project_page_batches_workspace_and_detection_association(monkeypatch):
    database = FakeDatabase()
    project_one = ObjectId("000000000000000000000011")
    project_two = ObjectId("000000000000000000000012")
    workspace_one = ObjectId("000000000000000000000021")
    workspace_two = ObjectId("000000000000000000000022")
    database.projects.documents = [
        _project(project_one),
        _project(project_two),
    ]
    database.repository_workspaces.documents = [
        {
            "_id": workspace_one,
            "project_id": project_one,
            "status": "cloned",
            "commit_hash": "commit-one",
        },
        {
            "_id": workspace_two,
            "project_id": project_two,
            "status": "cloned",
            "commit_hash": "commit-two",
        },
    ]
    database.application_detections.documents = [
        {
            "project_id": project_one,
            "workspace_id": workspace_one,
            "status": "completed",
            "application_type": "nodejs",
            "build_method": "npm",
        },
        {
            "project_id": project_two,
            "workspace_id": workspace_two,
            "status": "completed",
            "application_type": "python",
            "build_method": "pip",
        },
    ]
    _use_database(monkeypatch, database)

    response = http.get("/api/recovered/projects/page?limit=2")

    assert response.status_code == 200
    results = {item["id"]: item for item in response.json()["projects"]}
    assert results[str(project_one)]["workspace"]["commit_hash"] == "commit-one"
    assert results[str(project_one)]["detection"]["application_type"] == "nodejs"
    assert results[str(project_two)]["workspace"]["commit_hash"] == "commit-two"
    assert results[str(project_two)]["detection"]["application_type"] == "python"
    assert len(database.repository_workspaces.find_calls) == 1
    assert len(database.application_detections.find_calls) == 1
    detection_query, detection_projection = (
        database.application_detections.find_calls[0]
    )
    assert detection_query["$or"] == [
        {"project_id": project_one, "workspace_id": workspace_one},
        {"project_id": project_two, "workspace_id": workspace_two},
    ]
    assert "workspace_id" in detection_projection
    assert "builds" not in results[str(project_one)]
    assert "deployments" not in results[str(project_one)]


def test_project_page_uses_deterministic_duplicate_associations_and_safe_fields(
    monkeypatch,
):
    database = FakeDatabase()
    project_id = ObjectId("000000000000000000000071")
    old_workspace_id = ObjectId("000000000000000000000072")
    new_workspace_id = ObjectId("000000000000000000000073")
    database.projects.documents = [
        _project(project_id, name={"unexpected": "document"}, repository_url=12)
    ]
    database.repository_workspaces.documents = [
        {
            "_id": old_workspace_id,
            "project_id": project_id,
            "status": "old",
            "commit_hash": "old-commit",
        },
        {
            "_id": new_workspace_id,
            "project_id": project_id,
            "status": {"unexpected": True},
            "commit_hash": 99,
        },
    ]
    database.application_detections.documents = [
        {
            "_id": ObjectId("000000000000000000000074"),
            "project_id": project_id,
            "workspace_id": new_workspace_id,
            "status": "completed",
            "application_type": "python",
            "build_method": "dockerfile",
        },
        {
            "_id": ObjectId("000000000000000000000075"),
            "project_id": project_id,
            "workspace_id": new_workspace_id,
            "status": {"unexpected": True},
            "application_type": 4,
            "build_method": ["malformed"],
        },
    ]
    _use_database(monkeypatch, database)

    response = http.get("/api/recovered/projects/page?limit=1")

    assert response.status_code == 200
    project = response.json()["projects"][0]
    assert project["name"] is None
    assert project["repository_url"] is None
    assert project["workspace"] == {"status": None, "commit_hash": None}
    assert project["detection"] == {
        "status": None,
        "application_type": None,
        "build_method": None,
    }


def test_project_metadata_query_count_stays_constant_as_page_grows(monkeypatch):
    database = FakeDatabase()
    project_ids = [ObjectId(f"{index:024x}") for index in range(1, 41)]
    workspace_ids = [ObjectId(f"{index + 100:024x}") for index in range(1, 41)]
    database.projects.documents = [_project(project_id) for project_id in project_ids]
    database.repository_workspaces.documents = [
        {
            "_id": workspace_id,
            "project_id": project_id,
            "status": "cloned",
        }
        for project_id, workspace_id in zip(project_ids, workspace_ids)
    ]
    database.application_detections.documents = [
        {
            "_id": ObjectId(f"{index + 200:024x}"),
            "project_id": project_id,
            "workspace_id": workspace_id,
            "status": "completed",
        }
        for index, (project_id, workspace_id) in enumerate(
            zip(project_ids, workspace_ids), start=1
        )
    ]
    _use_database(monkeypatch, database)

    response = http.get("/api/recovered/projects/page?limit=40")

    assert response.status_code == 200
    assert len(response.json()["projects"]) == 40
    assert database.projects.find_count == 1
    assert database.repository_workspaces.find_count == 1
    assert database.application_detections.find_count == 1


def test_project_page_handles_missing_workspace_and_detection(monkeypatch):
    database = FakeDatabase()
    project_with_workspace = ObjectId()
    project_without_workspace = ObjectId()
    workspace_id = ObjectId()
    database.projects.documents = [
        _project(project_with_workspace),
        _project(project_without_workspace),
    ]
    database.repository_workspaces.documents = [
        {
            "_id": workspace_id,
            "project_id": project_with_workspace,
            "status": "cloned",
        }
    ]
    _use_database(monkeypatch, database)

    response = http.get("/api/recovered/projects/page?limit=2")

    assert response.status_code == 200
    results = {item["id"]: item for item in response.json()["projects"]}
    assert results[str(project_with_workspace)]["workspace"]["status"] == "cloned"
    assert results[str(project_with_workspace)]["detection"] is None
    assert results[str(project_without_workspace)]["workspace"] is None
    assert results[str(project_without_workspace)]["detection"] is None
    assert len(database.application_detections.find_calls) == 1
    assert database.application_detections.find_calls[0][0]["$or"] == [
        {"project_id": project_with_workspace, "workspace_id": workspace_id}
    ]


def test_history_pages_have_independent_build_and_deployment_cursors(monkeypatch):
    database = FakeDatabase()
    project_id = ObjectId("000000000000000000000031")
    database.projects.documents = [_project(project_id)]
    build_ids = [
        ObjectId("000000000000000000000041"),
        ObjectId("000000000000000000000042"),
    ]
    deployment_ids = [
        ObjectId("000000000000000000000051"),
        ObjectId("000000000000000000000052"),
        ObjectId("000000000000000000000053"),
    ]
    database.image_builds.documents = [
        _history_record(build_id, project_id, build_duration=1.5)
        for build_id in build_ids
    ]
    database.deployments.documents = [
        _history_record(deployment_id, project_id, docker_image="archive:test")
        for deployment_id in deployment_ids
    ]
    _use_database(monkeypatch, database)

    first = http.get(
        f"/api/recovered/projects/{project_id}/history",
        params={"build_limit": 1, "deployment_limit": 2},
    ).json()

    assert first["builds"]["items"][0]["id"] == str(build_ids[1])
    assert first["deployments"]["items"][0]["id"] == str(deployment_ids[2])
    assert first["builds"]["has_more"] is True
    assert first["deployments"]["has_more"] is True
    assert first["builds"]["next_cursor"]
    assert first["deployments"]["next_cursor"]

    next_build_page = http.get(
        f"/api/recovered/projects/{project_id}/history",
        params={
            "build_limit": 1,
            "deployment_limit": 2,
            "build_cursor": first["builds"]["next_cursor"],
        },
    ).json()
    assert next_build_page["builds"]["items"][0]["id"] == str(build_ids[0])
    assert next_build_page["deployments"]["items"][0]["id"] == str(
        deployment_ids[2]
    )

    next_deployment_page = http.get(
        f"/api/recovered/projects/{project_id}/history",
        params={
            "build_limit": 1,
            "deployment_limit": 2,
            "deployment_cursor": first["deployments"]["next_cursor"],
        },
    ).json()
    assert next_deployment_page["builds"]["items"][0]["id"] == str(build_ids[1])
    assert next_deployment_page["deployments"]["items"][0]["id"] == str(
        deployment_ids[0]
    )
    assert database.image_builds.last_cursor.sort_spec == [
        ("created_at", -1),
        ("_id", -1),
    ]
    assert database.image_builds.last_cursor.limit_value == 2
    assert database.deployments.last_cursor.limit_value == 3


def test_history_default_and_maximum_limits(monkeypatch):
    database = FakeDatabase()
    project_id = ObjectId()
    database.projects.documents = [_project(project_id)]
    _use_database(monkeypatch, database)

    default_response = http.get(
        f"/api/recovered/projects/{project_id}/history"
    )

    assert default_response.status_code == 200
    assert default_response.json()["builds"]["limit"] == 10
    assert default_response.json()["deployments"]["limit"] == 10
    assert database.image_builds.last_cursor.limit_value == 11
    assert database.deployments.last_cursor.limit_value == 11

    max_response = http.get(
        f"/api/recovered/projects/{project_id}/history",
        params={"build_limit": 50, "deployment_limit": 50},
    )

    assert max_response.status_code == 200
    assert max_response.json()["builds"]["limit"] == 50
    assert max_response.json()["deployments"]["limit"] == 50
    assert database.image_builds.last_cursor.limit_value == 51
    assert database.deployments.last_cursor.limit_value == 51
    assert http.get(
        f"/api/recovered/projects/{project_id}/history?build_limit=51"
    ).status_code == 422


def test_history_returns_controlled_integrity_error_for_non_object_id_record(
    monkeypatch,
):
    database = FakeDatabase()
    project_id = ObjectId()
    database.projects.documents = [_project(project_id)]
    database.image_builds.documents = [
        _history_record("legacy-string-id", project_id)
    ]
    _use_database(monkeypatch, database)

    response = http.get(f"/api/recovered/projects/{project_id}/history")

    assert response.status_code == 500
    assert response.json()["detail"] == (
        "Recovered history contains an unsupported document identifier."
    )


def test_history_normalizes_malformed_nested_values_and_suppresses_paths(
    monkeypatch,
):
    database = FakeDatabase()
    project_id = ObjectId()
    database.projects.documents = [_project(project_id)]
    database.image_builds.documents = [
        _history_record(
            ObjectId(),
            project_id,
            status={"invalid": True},
            commit_hash="C:\\Users\\me\\workspace\\commit",
            image_tag=ObjectId(),
            build_duration=float("inf"),
            updated_at="not-a-date",
            error={"code": {"invalid": True}, "message": "Failure at C:\\Users\\me\\src"},
        )
    ]
    database.deployments.documents = [
        _history_record(
            ObjectId(),
            project_id,
            status=object(),
            image_build_id={"unexpected": "document"},
            docker_image="/home/me/private/image",
            container_port=True,
            allocated_port=True,
            started_at="not-a-date",
            error={"code": 4, "message": "Traceback (most recent call last): secret"},
        )
    ]
    _use_database(monkeypatch, database)

    response = http.get(f"/api/recovered/projects/{project_id}/history")

    assert response.status_code == 200
    result = response.json()
    build = result["builds"]["items"][0]
    assert build["status"] is None
    assert build["commit_hash"] is None
    assert build["image_tag"] is None
    assert build["build_duration"] is None
    assert build["updated_at"] is None
    assert build["error"] == {"code": None, "message": None}
    deployment = result["deployments"]["items"][0]
    assert deployment["status"] is None
    assert deployment["image_build_id"] is None
    assert deployment["image_tag"] is None
    assert deployment["container_port"] is None
    assert deployment["allocated_port"] is None
    assert deployment["started_at"] is None
    assert deployment["error"] == {"code": None, "message": None}
    assert "C:\\Users\\me" not in response.text
    assert "Traceback" not in response.text
    assert http.get(
        f"/api/recovered/projects/{project_id}/history?deployment_limit=51"
    ).status_code == 422


def test_empty_history_pages_and_invalid_build_durations(monkeypatch):
    database = FakeDatabase()
    project_id = ObjectId()
    database.projects.documents = [_project(project_id)]
    database.image_builds.documents = [
        _history_record(ObjectId(), project_id, build_duration=None),
        _history_record(ObjectId(), project_id, build_duration="not numeric"),
        _history_record(ObjectId(), project_id, build_duration=float("nan")),
        _history_record(ObjectId(), project_id, build_duration=2.25),
    ]
    _use_database(monkeypatch, database)

    response = http.get(
        f"/api/recovered/projects/{project_id}/history?build_limit=10"
    )

    assert response.status_code == 200
    result = response.json()
    assert [item["build_duration"] for item in result["builds"]["items"]] == [
        2.25,
        None,
        None,
        None,
    ]
    assert result["builds"]["has_more"] is False
    assert result["builds"]["next_cursor"] is None
    assert result["deployments"]["items"] == []
    assert result["deployments"]["has_more"] is False
    assert result["deployments"]["next_cursor"] is None
    assert "build_duration" in database.image_builds.find_calls[0][1]
    assert "docker_image" in database.deployments.find_calls[0][1]


def test_history_rejects_invalid_project_and_unknown_project(monkeypatch):
    database = FakeDatabase()
    _use_database(monkeypatch, database)

    invalid_id_response = http.get(
        "/api/recovered/projects/not-an-object-id/history"
    )
    assert invalid_id_response.status_code == 400
    assert database.projects.find_one_calls == []

    unknown_project_response = http.get(
        f"/api/recovered/projects/{ObjectId()}/history"
    )
    assert unknown_project_response.status_code == 404
    assert database.image_builds.find_calls == []
    assert database.deployments.find_calls == []


def test_recovery_database_errors_return_service_unavailable(monkeypatch):
    database = FakeDatabase()
    database.projects.find_error = PyMongoError("private database detail")
    _use_database(monkeypatch, database)

    page_response = http.get("/api/recovered/projects/page")

    assert page_response.status_code == 503
    assert "private database detail" not in page_response.text

    database.projects.find_error = None
    database.projects.find_one_error = PyMongoError("private database detail")
    history_response = http.get(
        f"/api/recovered/projects/{ObjectId()}/history"
    )

    assert history_response.status_code == 503
    assert "private database detail" not in history_response.text


@pytest.mark.parametrize(
    "collection_name",
    ["repository_workspaces", "application_detections"],
)
def test_project_page_metadata_database_errors_return_service_unavailable(
    monkeypatch, collection_name
):
    database = FakeDatabase()
    project_id = ObjectId()
    database.projects.documents = [_project(project_id)]
    if collection_name == "application_detections":
        database.repository_workspaces.documents = [
            {
                "_id": ObjectId(),
                "project_id": project_id,
                "status": "cloned",
            }
        ]
    getattr(database, collection_name).find_error = PyMongoError(
        "private database detail"
    )
    _use_database(monkeypatch, database)

    response = http.get("/api/recovered/projects/page")

    assert response.status_code == 503
    assert "private database detail" not in response.text
