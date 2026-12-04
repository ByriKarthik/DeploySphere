
const mongoose = require("mongoose");

async function main() {
    try {
        // 1. Connect to MongoDB
        await mongoose.connect(
            "mongodb://127.0.0.1:27017/CollegeDB"
        );

        console.log("MongoDB Connected Successfully!");

        // 2. Define schema
        const studentSchema = new mongoose.Schema({
            name: {
                type: String,
                required: true
            },
            age: {
                type: Number,
                required: true,
                min: 18
            },
            branch: {
                type: String,
                required: true
            }
        });

        // 3. Create model
        const Student = mongoose.model(
            "Student",
            studentSchema
        );

        // =================================
        // CREATE
        // =================================

        const student = new Student({
            name: "Karthik",
            age: 21,
            branch: "CSE"
        });

        await student.save();

        console.log("\nCREATE: Student inserted");
        console.log(student);

        // Store the automatically generated ID
        const studentId = student._id;

        // =================================
        // READ
        // =================================

        const foundStudent = await Student.findById(studentId);

        console.log("\nREAD: Student retrieved");
        console.log(foundStudent);

        // =================================
        // UPDATE
        // =================================

        const updatedStudent = await Student.findByIdAndUpdate(
            studentId,
            { age: 22 },
            {
                returnDocument: "after",
                runValidators: true
            }
        );

        console.log("\nUPDATE: Student updated");
        console.log(updatedStudent);

        // =================================
        // DELETE
        // =================================

        const deletedStudent = await Student.findByIdAndDelete(
            studentId
        );

        console.log("\nDELETE: Student deleted");
        console.log(deletedStudent);

        // =================================
        // VERIFY DELETION
        // =================================

        const checkStudent = await Student.findById(studentId);

        console.log("\nVERIFY DELETE:");

        if (checkStudent === null) {
            console.log("Student successfully deleted!");
        } else {
            console.log("Student still exists.");
        }

    } catch (error) {
        console.log("Error:", error.message);
    } finally {
        await mongoose.disconnect();
        console.log("\nMongoDB connection closed.");
    }
}

main();
