"""Fake-database tests for the read-only project-index preflight."""

import importlib.util
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

import backend.database
from backend.database.initialize import (
    PROJECT_SEARCH_TEXT_INDEX_NAME,
    PROJECT_SEARCH_TEXT_INDEX_OPTIONS,
)


def _text_index(
    name: str,
    *,
    key_pattern: list[tuple[str, object]] | None = None,
    weights: dict | None = None,
) -> dict:
    return {
        "key": key_pattern or [("_fts", "text"), ("_ftsx", 1)],
        "name": name,
        "v": 2,
        "weights": deepcopy(
            weights
            if weights is not None
            else PROJECT_SEARCH_TEXT_INDEX_OPTIONS["weights"]
        ),
        "default_language": "none",
        "language_override": "language",
        "textIndexVersion": 3,
    }


class FakeProjectCollection:
    def __init__(self, indexes: dict | None = None):
        self.indexes = {
            "_id_": {"key": [("_id", 1)], "name": "_id_", "v": 2},
            **(indexes or {}),
        }
        self.index_information_calls = 0

    def index_information(self) -> dict:
        self.index_information_calls += 1
        return deepcopy(self.indexes)


class FakeDatabase:
    def __init__(self, project_indexes: dict | None = None):
        self.projects = FakeProjectCollection(project_indexes)
        self.collection_accesses = []

    def __getitem__(self, collection_name: str) -> FakeProjectCollection:
        self.collection_accesses.append(collection_name)
        if collection_name != "projects":
            raise KeyError(collection_name)
        return self.projects


class FakeClient:
    def __init__(self):
        self.close_calls = 0

    def close(self) -> None:
        self.close_calls += 1


def _load_preflight_script(monkeypatch, connection_stub):
    monkeypatch.setattr(backend.database, "connection", connection_stub)
    script_path = (
        Path(__file__).resolve().parents[1]
        / "scripts"
        / "preflight_project_search_index_migration.py"
    )
    spec = importlib.util.spec_from_file_location(
        "_project_search_index_preflight_under_test",
        script_path,
    )
    assert spec is not None
    assert spec.loader is not None
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    return script


def test_preflight_reports_expected_index_details(monkeypatch):
    database = FakeDatabase(
        {
            PROJECT_SEARCH_TEXT_INDEX_NAME: _text_index(
                PROJECT_SEARCH_TEXT_INDEX_NAME
            )
        }
    )
    database.name = "deploysphere"
    client = FakeClient()
    script = _load_preflight_script(
        monkeypatch,
        SimpleNamespace(
            client=client,
            database=database,
            DATABASE_NAME="deploysphere",
        ),
    )
    assert database.projects.index_information_calls == 0

    report = script.inspect_project_search_index(database)

    assert report["status"] == "already_present"
    assert report["text_indexes"] == [
        {
            "name": PROJECT_SEARCH_TEXT_INDEX_NAME,
            "key_pattern": [("_fts", "text"), ("_ftsx", 1)],
            "weights": {"name": 10, "repository_url": 5, "branch": 2},
            "options": {
                "weights": {"name": 10, "repository_url": 5, "branch": 2},
                "default_language": "none",
                "language_override": "language",
                "textIndexVersion": 3,
            },
        }
    ]
    assert database.collection_accesses == ["projects"]
    assert database.projects.index_information_calls == 1
    assert client.close_calls == 0


def test_preflight_reports_missing_index_without_other_collection_access(
    monkeypatch,
):
    database = FakeDatabase()
    database.name = "deploysphere"
    client = FakeClient()
    script = _load_preflight_script(
        monkeypatch,
        SimpleNamespace(
            client=client,
            database=database,
            DATABASE_NAME="deploysphere",
        ),
    )
    report = script.inspect_project_search_index(database)

    assert report == {
        "status": "missing",
        "text_indexes": [],
        "name_conflict": None,
    }
    assert database.collection_accesses == ["projects"]
    assert database.projects.index_information_calls == 1
    assert client.close_calls == 0


def test_preflight_reports_all_text_indexes_and_classifies_conflict(monkeypatch):
    database = FakeDatabase(
        {
            "legacy_search": _text_index(
                "legacy_search", weights={"name": 1}
            ),
            "compound_search": _text_index(
                "compound_search",
                key_pattern=[
                    ("scope", 1),
                    ("_fts", "text"),
                    ("_ftsx", 1),
                ],
            ),
        }
    )
    database.name = "deploysphere"
    client = FakeClient()
    script = _load_preflight_script(
        monkeypatch,
        SimpleNamespace(
            client=client,
            database=database,
            DATABASE_NAME="deploysphere",
        ),
    )
    report = script.inspect_project_search_index(database)

    assert report["status"] == "conflict"
    assert {item["name"] for item in report["text_indexes"]} == {
        "legacy_search",
        "compound_search",
    }
    assert report["text_indexes"][1]["key_pattern"] == [
        ("scope", 1),
        ("_fts", "text"),
        ("_ftsx", 1),
    ]
    assert database.collection_accesses == ["projects"]
    assert database.projects.index_information_calls == 1
    assert client.close_calls == 0


@pytest.mark.parametrize(
    ("configured_name", "selected_name"),
    [
        ("not_deploysphere", "deploysphere"),
        ("deploysphere", "not_deploysphere"),
    ],
)
def test_preflight_refuses_wrong_database_names_without_inspection(
    monkeypatch, configured_name, selected_name
):
    client = FakeClient()
    database = FakeDatabase()
    database.name = selected_name
    connection_stub = SimpleNamespace(
        client=client,
        database=database,
        DATABASE_NAME=configured_name,
    )
    script = _load_preflight_script(monkeypatch, connection_stub)

    assert client.close_calls == 0
    assert script.main() == 2
    assert client.close_calls == 1
    assert database.collection_accesses == []
    assert database.projects.index_information_calls == 0
