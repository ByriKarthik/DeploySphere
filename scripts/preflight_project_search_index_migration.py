"""Read-only preflight for the project-search text-index migration."""

from pathlib import Path
from pprint import pformat
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from pymongo.errors import PyMongoError

from backend.database import connection
from backend.database.initialize import (
    PROJECT_SEARCH_TEXT_INDEX_NAME,
    _is_expected_project_search_index,
    _is_text_index,
)


TARGET_DATABASE = "deploysphere"
INDEX_METADATA_FIELDS = {"key", "name", "v", "ns"}


def _describe_index(name: str, index_info: dict) -> dict:
    return {
        "name": name,
        "key_pattern": index_info.get("key"),
        "weights": index_info.get("weights"),
        "options": {
            key: value
            for key, value in index_info.items()
            if key not in INDEX_METADATA_FIELDS
        },
    }


def inspect_project_search_index(db) -> dict:
    """Inspect project indexes and classify the intended text index."""
    indexes = db["projects"].index_information()
    text_indexes = [
        (name, index_info)
        for name, index_info in indexes.items()
        if _is_text_index(index_info)
    ]
    report = {
        "status": "missing",
        "text_indexes": [
            _describe_index(name, index_info)
            for name, index_info in text_indexes
        ],
        "name_conflict": None,
    }

    if text_indexes:
        if (
            len(text_indexes) == 1
            and _is_expected_project_search_index(*text_indexes[0])
        ):
            report["status"] = "already_present"
        else:
            report["status"] = "conflict"
    elif PROJECT_SEARCH_TEXT_INDEX_NAME in indexes:
        report["status"] = "conflict"
        report["name_conflict"] = _describe_index(
            PROJECT_SEARCH_TEXT_INDEX_NAME,
            indexes[PROJECT_SEARCH_TEXT_INDEX_NAME],
        )

    return report


def main() -> int:
    client = connection.client
    try:
        db = connection.database
        print(f"selected_database: {db.name}")
        if (
            connection.DATABASE_NAME != TARGET_DATABASE
            or db.name != TARGET_DATABASE
        ):
            print(
                "Refusing preflight: both configured and selected database "
                "names must equal 'deploysphere'.",
                file=sys.stderr,
            )
            return 2

        report = inspect_project_search_index(db)
        print("read_only: yes")
        print("inspected_collection: projects")
        print("existing_text_indexes:")
        if report["text_indexes"]:
            for index in report["text_indexes"]:
                print(pformat(index, sort_dicts=False))
        else:
            print("none")
        if report["name_conflict"] is not None:
            print("conflicting_index_name:")
            print(pformat(report["name_conflict"], sort_dicts=False))
        print(
            f"{PROJECT_SEARCH_TEXT_INDEX_NAME}_status: {report['status']}"
        )
        return 1 if report["status"] == "conflict" else 0
    except PyMongoError as error:
        print(
            "Project search index preflight failed "
            f"({type(error).__name__}); MongoDB error details suppressed.",
            file=sys.stderr,
        )
        return 1
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
