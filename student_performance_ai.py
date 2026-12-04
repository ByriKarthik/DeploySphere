
from pymongo import MongoClient
from sklearn.ensemble import RandomForestRegressor
from sklearn.model_selection import train_test_split
from sklearn.metrics import mean_absolute_error, r2_score
from datetime import datetime, timezone


def main():
    client = None

    try:
        # 1. Connect to MongoDB
        client = MongoClient("mongodb://127.0.0.1:27017/")
        client.admin.command("ping")

        print("MongoDB Connected Successfully!")

        # 2. Select database and collections
        db = client["CollegeDB"]

        students = db["student_performance_ai_demo"]
        predictions_collection = db["student_predictions_demo"]

        print("Training collection:", students.name)
        print("Prediction collection:", predictions_collection.name)

        # 3. Historical synthetic training data
        historical_data = [
            {"study_hours": 1, "attendance": 55, "assignment_score": 50, "final_score": 48},
            {"study_hours": 2, "attendance": 60, "assignment_score": 55, "final_score": 53},
            {"study_hours": 2, "attendance": 70, "assignment_score": 65, "final_score": 60},
            {"study_hours": 3, "attendance": 65, "assignment_score": 60, "final_score": 59},
            {"study_hours": 3, "attendance": 75, "assignment_score": 70, "final_score": 68},
            {"study_hours": 4, "attendance": 70, "assignment_score": 68, "final_score": 67},
            {"study_hours": 4, "attendance": 80, "assignment_score": 75, "final_score": 75},
            {"study_hours": 5, "attendance": 75, "assignment_score": 72, "final_score": 74},
            {"study_hours": 5, "attendance": 85, "assignment_score": 80, "final_score": 82},
            {"study_hours": 6, "attendance": 80, "assignment_score": 78, "final_score": 81},
            {"study_hours": 6, "attendance": 90, "assignment_score": 85, "final_score": 88},
            {"study_hours": 7, "attendance": 85, "assignment_score": 82, "final_score": 86},
            {"study_hours": 7, "attendance": 95, "assignment_score": 90, "final_score": 94},
            {"study_hours": 8, "attendance": 90, "assignment_score": 88, "final_score": 93},
            {"study_hours": 8, "attendance": 98, "assignment_score": 95, "final_score": 98},
            {"study_hours": 9, "attendance": 95, "assignment_score": 92, "final_score": 99},
        ]

        # 4. Insert training data if collection is empty
        if students.count_documents({}) == 0:
            result = students.insert_many(historical_data)
            print("Historical records inserted:", len(result.inserted_ids))
        else:
            print("Historical records already exist:",
                  students.count_documents({}))

        # 5. Retrieve data from MongoDB
        records = list(
            students.find(
                {},
                {
                    "_id": 0,
                    "study_hours": 1,
                    "attendance": 1,
                    "assignment_score": 1,
                    "final_score": 1
                }
            )
        )

        print("\nRecords retrieved:", len(records))

        if len(records) < 5:
            raise ValueError("At least 5 records are required.")

        # 6. Prepare features and target
        feature_names = [
            "study_hours",
            "attendance",
            "assignment_score"
        ]

        X = [
            [record[field] for field in feature_names]
            for record in records
        ]

        y = [record["final_score"] for record in records]

        # 7. Split data
        X_train, X_test, y_train, y_test = train_test_split(
            X,
            y,
            test_size=0.25,
            random_state=42
        )

        print("\nTraining records:", len(X_train))
        print("Testing records:", len(X_test))

        # 8. Train Random Forest
        model = RandomForestRegressor(
            n_estimators=100,
            random_state=42
        )

        model.fit(X_train, y_train)

        print("\nRandom Forest model trained successfully!")

        # 9. Evaluate model
        test_predictions = model.predict(X_test)

        mae = mean_absolute_error(y_test, test_predictions)
        r2 = r2_score(y_test, test_predictions)

        print("\n--- MODEL EVALUATION ---")
        print("Mean Absolute Error:", round(float(mae), 2))
        print("R2 Score:", round(float(r2), 3))

        # 10. Train final model using all historical records
        model.fit(X, y)

        # 11. Predict performance for a new student
        new_student = {
            "study_hours": 6,
            "attendance": 88,
            "assignment_score": 85
        }

        input_data = [[
            new_student["study_hours"],
            new_student["attendance"],
            new_student["assignment_score"]
        ]]

        predicted_score = float(model.predict(input_data)[0])

        print("\n--- STUDENT PERFORMANCE PREDICTION ---")
        print("Study hours:", new_student["study_hours"])
        print("Attendance:", new_student["attendance"], "%")
        print("Assignment score:", new_student["assignment_score"])
        print("Predicted final score:", round(predicted_score, 2))

        # 12. Save prediction in a separate MongoDB collection
        prediction_record = {
            "student_inputs": new_student,
            "predicted_final_score": round(predicted_score, 2),
            "model": "RandomForestRegressor",
            "training_records": len(records),
            "mae": round(float(mae), 2),
            "r2_score": round(float(r2), 3),
            "created_at": datetime.now(timezone.utc)
        }

        save_result = predictions_collection.insert_one(
            prediction_record
        )

        print("\nPrediction saved successfully!")
        print("Prediction document ID:", save_result.inserted_id)

        # 13. Verify saved prediction
        saved_prediction = predictions_collection.find_one(
            {"_id": save_result.inserted_id}
        )

        if saved_prediction is not None:
            print("Prediction verified in MongoDB!")

        print(
            "Total saved predictions:",
            predictions_collection.count_documents({})
        )

    except Exception as error:
        print("\nError:", error)

    finally:
        if client is not None:
            client.close()
            print("\nMongoDB connection closed.")


if __name__ == "__main__":
    main()
