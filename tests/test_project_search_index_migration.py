"""Unit tests for the narrowly scoped project text-index migration."""

import importlib.util
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

import backend.database
import backend.database.initialize as database_initialize
from backend.database.initialize import (
    PROJECT_SEARCH_TEXT_INDEX_KEYS,
    PROJECT_SEARCH_TEXT_INDEX_NAME,
    PROJECT_SEARCH_TEXT_INDEX_OPTIONS,
    ensure_project_search_text_index,
)


def _expected_text_index() -> dict:
    return {
        "key": [("_fts", "text"), ("_ftsx", 1)],
        "name": PROJECT_SEARCH_TEXT_INDEX_NAME,
        "v": 2,
        "weights": deepcopy(PROJECT_SEARCH_TEXT_INDEX_OPTIONS["weights"]),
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
        self.create_calls = []
        self.drop_calls = []

    def index_information(self) -> dict:
        return deepcopy(self.indexes)

    def create_index(self, keys, **options) -> str:
        self.create_calls.append((deepcopy(keys), deepcopy(options)))
        self.indexes[options["name"]] = {
            **_expected_text_index(),
            "weights": deepcopy(options["weights"]),
            "default_language": options["default_language"],
        }
        return options["name"]

    def drop_index(self, name: str) -> None:
        self.drop_calls.append(name)
        self.indexes.pop(name, None)


class FakeDatabase:
    def __init__(self, project_indexes: dict | None = None):
        self.projects = FakeProjectCollection(project_indexes)

    def __getitem__(self, collection_name: str) -> FakeProjectCollection:
        if collection_name != "projects":
            raise KeyError(collection_name)
        return self.projects


def test_exact_expected_index_is_an_idempotent_no_op():
    database = FakeDatabase(
        {PROJECT_SEARCH_TEXT_INDEX_NAME: _expected_text_index()}
    )

    result = ensure_project_search_text_index(database)

    assert result == "already_present"
    assert database.projects.create_calls == []


def test_missing_text_index_is_created():
    database = FakeDatabase()

    result = ensure_project_search_text_index(database)

    assert result == "created"
    assert database.projects.create_calls == [
        (PROJECT_SEARCH_TEXT_INDEX_KEYS, PROJECT_SEARCH_TEXT_INDEX_OPTIONS)
    ]


def test_conflicting_text_index_aborts_without_changes():
    existing_index = {
        **_expected_text_index(),
        "key": [("scope", 1), ("_fts", "text"), ("_ftsx", 1)],
    }
    database = FakeDatabase({"project_search_text": existing_index})
    before = database.projects.index_information()

    with pytest.raises(RuntimeError, match="conflicting text index"):
        ensure_project_search_text_index(database)

    assert database.projects.create_calls == []
    assert database.projects.index_information() == before


def test_conflicting_text_index_with_different_name_aborts_without_changes():
    existing_index = {
        **_expected_text_index(),
        "name": "legacy_project_search",
    }
    database = FakeDatabase({"legacy_project_search": existing_index})
    before = database.projects.index_information()

    with pytest.raises(RuntimeError, match="conflicting text index"):
        ensure_project_search_text_index(database)

    assert database.projects.create_calls == []
    assert database.projects.drop_calls == []
    assert database.projects.index_information() == before


def test_retry_after_creation_is_a_no_op():
    database = FakeDatabase()

    first_result = ensure_project_search_text_index(database)
    second_result = ensure_project_search_text_index(database)

    assert first_result == "created"
    assert second_result == "already_present"
    assert len(database.projects.create_calls) == 1


class FakeClient:
    def __init__(self):
        self.close_calls = 0

    def close(self) -> None:
        self.close_calls += 1


def _load_apply_script(monkeypatch, connection_stub, migration_function):
    monkeypatch.setattr(backend.database, "connection", connection_stub)
    monkeypatch.setattr(
        database_initialize,
        "ensure_project_search_text_index",
        migration_function,
    )
    script_path = (
        Path(__file__).resolve().parents[1]
        / "scripts"
        / "apply_project_search_index_migration.py"
    )
    spec = importlib.util.spec_from_file_location(
        "_project_search_index_migration_under_test",
        script_path,
    )
    assert spec is not None
    assert spec.loader is not None
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    return script


def test_apply_script_refuses_wrong_configured_database_name(monkeypatch):
    client = FakeClient()
    database = SimpleNamespace(name="deploysphere")
    connection_stub = SimpleNamespace(
        client=client,
        database=database,
        DATABASE_NAME="not_deploysphere",
    )
    migration_calls = []

    def migration_function(selected_database):
        migration_calls.append(selected_database)
        return "created"

    script = _load_apply_script(
        monkeypatch, connection_stub, migration_function
    )

    assert migration_calls == []
    assert client.close_calls == 0
    assert script.main() == 2
    assert migration_calls == []
    assert client.close_calls == 1


def test_apply_script_refuses_wrong_selected_database_name(monkeypatch):
    client = FakeClient()
    database = SimpleNamespace(name="not_deploysphere")
    connection_stub = SimpleNamespace(
        client=client,
        database=database,
        DATABASE_NAME="deploysphere",
    )
    migration_calls = []

    def migration_function(selected_database):
        migration_calls.append(selected_database)
        return "created"

    script = _load_apply_script(
        monkeypatch, connection_stub, migration_function
    )

    assert migration_calls == []
    assert client.close_calls == 0
    assert script.main() == 2
    assert migration_calls == []
    assert client.close_calls == 1
