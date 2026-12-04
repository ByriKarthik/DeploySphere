
from pymongo import MongoClient, ASCENDING


def find_stages(plan):
    stages = []

    if isinstance(plan, dict):
        if "stage" in plan:
            stages.append(plan["stage"])

        for value in plan.values():
            stages.extend(find_stages(value))

    elif isinstance(plan, list):
        for item in plan:
            stages.extend(find_stages(item))

    return stages


def analyze_query(collection, query, title):
    explanation = collection.database.command({
        "explain": {
            "find": collection.name,
            "filter": query
        },
        "verbosity": "executionStats"
    })

    execution_stats = explanation["executionStats"]
    winning_plan = explanation["queryPlanner"]["winningPlan"]

    stages = find_stages(winning_plan)

    print(f"\n--- {title} ---")
    print("Documents returned:",
          execution_stats["nReturned"])
    print("Documents examined:",
          execution_stats["totalDocsExamined"])
    print("Index keys examined:",
          execution_stats["totalKeysExamined"])
    print("Execution time (ms):",
          execution_stats["executionTimeMillis"])
    print("Execution stages:", stages)

    if "COLLSCAN" in stages:
        print("Diagnosis: Collection scan detected.")
    elif "IXSCAN" in stages:
        print("Diagnosis: Index scan detected.")
    else:
        print("Diagnosis: Inspect the execution plan.")

    return execution_stats, stages


def main():
    client = None

    try:
        # 1. Connect to MongoDB
        client = MongoClient("mongodb://127.0.0.1:27017/")
        client.admin.command("ping")

        print("MongoDB Connected Successfully!")

        # 2. Select database and collection
        db = client["CollegeDB"]
        deployments = db["query_optimization_demo"]

        print("Database:", db.name)
        print("Collection:", deployments.name)

        if deployments.count_documents({}) == 0:
            raise ValueError("Demo collection is empty. Run Step 2 first.")

        # 3. Define the query
        query = {
            "project_id": "PROJECT-005",
            "status": "success"
        }

        print("\nQuery:", query)

        # 4. Analyze query before indexing
        before_stats, before_stages = analyze_query(
            deployments,
            query,
            "BEFORE OPTIMIZATION"
        )

        # 5. Create compound index
        index_name = deployments.create_index(
            [
                ("project_id", ASCENDING),
                ("status", ASCENDING)
            ],
            name="project_status_idx"
        )

        print("\nCompound index created:", index_name)

        # 6. Analyze the same query after indexing
        after_stats, after_stages = analyze_query(
            deployments,
            query,
            "AFTER OPTIMIZATION"
        )

        # 7. Compare results
        print("\n--- OPTIMIZATION COMPARISON ---")

        print(
            "Documents examined before:",
            before_stats["totalDocsExamined"]
        )

        print(
            "Documents examined after:",
            after_stats["totalDocsExamined"]
        )

        print(
            "Index keys examined after:",
            after_stats["totalKeysExamined"]
        )

        print(
            "Execution stages before:",
            before_stages
        )

        print(
            "Execution stages after:",
            after_stages
        )

        if "IXSCAN" in after_stages:
            print("\nSUCCESS: MongoDB is using the compound index!")
        else:
            print(
                "\nMongoDB did not select IXSCAN automatically. "
                "Inspect the plan before drawing conclusions."
            )

    except Exception as error:
        print("\nError:", error)

    finally:
        if client is not None:
            client.close()
            print("\nMongoDB connection closed.")


if __name__ == "__main__":
    main()
