"""MongoDB-independent API tests for project text search."""

from datetime import datetime, timezone

from bson import ObjectId
from fastapi.testclient import TestClient
from pymongo.errors import PyMongoError

from backend.database import connection
from backend.main import app


http = TestClient(app)


class FakeSearchCursor:
    def __init__(self, documents):
        self.documents = documents
        self.sort_spec = None
        self.limit_value = None

    def sort(self, sort_spec):
        self.sort_spec = sort_spec
        return self

    def limit(self, limit):
        self.limit_value = limit
        return self

    def __iter__(self):
        return iter(self.documents[: self.limit_value])


class FakeProjects:
    def __init__(self):
        self.documents = []
        self.query = None
        self.projection = None
        self.cursor = None
        self.error = None

    def find(self, query, projection):
        self.query = query
        self.projection = projection
        if self.error is not None:
            raise self.error
        self.cursor = FakeSearchCursor(self.documents)
        return self.cursor


class FakeDatabase:
    def __init__(self):
        self.projects = FakeProjects()


def _project_document(name="Searchable project", score=3.5):
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return {
        "_id": ObjectId(),
        "name": name,
        "repository_url": "https://github.com/example/searchable",
        "branch": "main",
        "project_type": "unknown",
        "deployment_config": {},
        "created_at": now,
        "updated_at": now,
        "score": score,
    }


def test_project_search_returns_ranked_project_api_results(monkeypatch):
    database = FakeDatabase()
    document = _project_document()
    database.projects.documents = [document]
    monkeypatch.setattr(connection, "database", database)

    response = http.get(
        "/api/projects/search",
        params={"q": "  searchable   project ", "limit": 4},
    )

    assert response.status_code == 200
    assert response.json()[0]["id"] == str(document["_id"])
    assert response.json()[0]["text_score"] == 3.5
    assert database.projects.query == {
        "$text": {"$search": "searchable project"}
    }
    assert database.projects.projection == {
        "score": {"$meta": "textScore"}
    }
    assert database.projects.cursor.sort_spec == [
        ("score", {"$meta": "textScore"})
    ]
    assert database.projects.cursor.limit_value == 4


def test_project_search_returns_empty_results(monkeypatch):
    database = FakeDatabase()
    monkeypatch.setattr(connection, "database", database)

    response = http.get(
        "/api/projects/search",
        params={"q": "not-found"},
    )

    assert response.status_code == 200
    assert response.json() == []


def test_project_search_reports_mongodb_errors_without_details(monkeypatch):
    database = FakeDatabase()
    database.projects.error = PyMongoError("private database detail")
    monkeypatch.setattr(connection, "database", database)

    response = http.get(
        "/api/projects/search",
        params={"q": "searchable"},
    )

    assert response.status_code == 503
    assert "private database detail" not in response.text
