"""Apply the narrowly scoped project-search text-index migration."""

from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from pymongo.errors import PyMongoError

from backend.database import connection
from backend.database.initialize import ensure_project_search_text_index


TARGET_DATABASE = "deploysphere"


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
                "Refusing migration: both configured and selected database "
                "names must equal 'deploysphere'.",
                file=sys.stderr,
            )
            return 2

        result = ensure_project_search_text_index(db)
        if result == "created":
            print("Created project_search_text on projects.")
        else:
            print("project_search_text already matches the expected definition.")
        return 0
    except PyMongoError as error:
        print(
            "Project search index migration failed "
            f"({type(error).__name__}); MongoDB error details suppressed.",
            file=sys.stderr,
        )
        return 1
    except RuntimeError as error:
        print(f"Project search index migration refused: {error}", file=sys.stderr)
        return 2
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
