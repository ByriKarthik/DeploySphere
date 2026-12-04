pipeline {
    agent any

    options {
        disableConcurrentBuilds()
    }

    stages {
        stage('Checkout') {
            steps {
                checkout scm
            }
        }

        stage('Backend Tests') {
            steps {
                sh 'python3 -m venv .jenkins-venv'
                sh '.jenkins-venv/bin/python -m pip install -r requirements.txt pytest'
                withEnv([
                    'MONGODB_URI=mongodb://127.0.0.1:1/deploysphere_ci_safety_guard',
                    'MONGODB_DATABASE=deploysphere_ci'
                ]) {
                    sh '.jenkins-venv/bin/python -m pytest -q tests/test_application_detector.py tests/test_docker_image_builder.py tests/test_docker_runtime.py'
                }
            }
        }

        stage('Frontend Build') {
            steps {
                sh '''
                    set -eu
                    container="deploysphere-frontend-ci-${BUILD_NUMBER}"
                    cleanup() {
                        docker rm -f "$container" >/dev/null 2>&1 || true
                    }
                    trap cleanup EXIT

                    docker create --name "$container" node:22-alpine sh -c 'cd /tmp && npm ci && npm run build'
                    docker cp frontend/. "$container":/tmp
                    docker start --attach "$container"
                    docker cp "$container":/tmp/dist frontend/
                '''
            }
        }
    }
}
