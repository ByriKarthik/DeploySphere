
from pymongo import MongoClient

def main():
    client = None

    try:
        # 1. Connect to MongoDB
        client = MongoClient("mongodb://127.0.0.1:27017/")

        # Test connection
        client.admin.command("ping")
        print("MongoDB Connected Successfully!")

        # 2. Select database and collection
        db = client["CollegeDB"]
        students = db["pymongo_students"]

        # =================================
        # CREATE
        # =================================

        student = {
            "name": "Karthik",
            "age": 21,
            "branch": "CSE"
        }

        result = students.insert_one(student)

        student_id = result.inserted_id

        print("\nCREATE: Student inserted")
        print("Inserted ID:", student_id)

        # =================================
        # READ
        # =================================

        found_student = students.find_one({
            "_id": student_id
        })

        print("\nREAD: Student retrieved")
        print(found_student)

        # =================================
        # UPDATE
        # =================================

        update_result = students.update_one(
            {"_id": student_id},
            {"$set": {"age": 22}}
        )

        print("\nUPDATE: Student updated")
        print("Modified documents:", update_result.modified_count)

        updated_student = students.find_one({
            "_id": student_id
        })

        print(updated_student)

        # =================================
        # DELETE
        # =================================

        delete_result = students.delete_one({
            "_id": student_id
        })

        print("\nDELETE: Student deleted")
        print("Deleted documents:", delete_result.deleted_count)

        # =================================
        # VERIFY DELETION
        # =================================

        check_student = students.find_one({
            "_id": student_id
        })

        print("\nVERIFY DELETE:")

        if check_student is None:
            print("Student successfully deleted!")
        else:
            print("Student still exists.")

    except Exception as error:
        print("Error:", error)

    finally:
        if client is not None:
            client.close()
            print("\nMongoDB connection closed.")


if __name__ == "__main__":
    main()
