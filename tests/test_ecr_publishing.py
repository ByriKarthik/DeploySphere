"""Mock-only tests for ECR publishing and image-build persistence."""

import base64
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

from bson import ObjectId
from fastapi import Response
import pytest

from backend.database.initialize import COLLECTION_VALIDATORS
from backend.routers import project_builds
from backend.services import ecr_publisher, image_builds


PROJECT_ID = ObjectId("6af466ba7f1e6d2f280a5177")
BUILD_ID = ObjectId("6af4a61fa05c38e44da51b56")
LOCAL_TAG = "deploysphere/build:" + "a" * 32
REPOSITORY = "123456789012.dkr.ecr.ap-southeast-2.amazonaws.com/deploysphere"
DIGEST = "sha256:" + "b" * 64
TOKEN_PASSWORD = "mock-ecr-password-not-a-real-secret"
NOW = datetime.now(timezone.utc)


class FakeECR:
    def __init__(self):
        self.images = {}
        self.describe_repository_calls = []
        self.auth_calls = []
        self.describe_image_calls = []

    def describe_repositories(self, **kwargs):
        self.describe_repository_calls.append(kwargs)
        return {
            "repositories": [{
                "repositoryUri": REPOSITORY,
                "imageTagMutability": "IMMUTABLE",
            }]
        }

    def get_authorization_token(self, **kwargs):
        self.auth_calls.append(kwargs)
        encoded = base64.b64encode(f"AWS:{TOKEN_PASSWORD}".encode()).decode()
        return {"authorizationData": [{
            "authorizationToken": encoded,
            "proxyEndpoint": "https://123456789012.dkr.ecr.ap-southeast-2.amazonaws.com",
        }]}

    def describe_images(self, **kwargs):
        self.describe_image_calls.append(kwargs)
        tag = kwargs["imageIds"][0]["imageTag"]
        digest = self.images.get(tag)
        return {"imageDetails": [{"imageDigest": digest}] if digest else []}


def _configure(monkeypatch):
    monkeypatch.setenv("DEPLOYSPHERE_ECR_REGION", "ap-southeast-2")
    monkeypatch.setenv("DEPLOYSPHERE_ECR_REPOSITORY_URI", REPOSITORY)


def test_ecr_auth_tag_push_and_digest_extraction(monkeypatch):
    _configure(monkeypatch)
    client = FakeECR()
    calls = []

    def runner(command, **kwargs):
        calls.append((command, kwargs))
        if command[1] == "push":
            return SimpleNamespace(returncode=0, stdout=f"digest: {DIGEST}\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    result = ecr_publisher.publish_image(LOCAL_TAG, BUILD_ID, ecr_client=client, docker_runner=runner)

    expected_tag = f"build-{BUILD_ID}"
    assert result.image_tag == expected_tag
    assert result.digest == DIGEST
    assert result.image_reference == f"{REPOSITORY}@{DIGEST}"
    assert [call[0][1] for call in calls] == ["login", "tag", "push"]
    assert calls[1][0][-2:] == [LOCAL_TAG, f"{REPOSITORY}:{expected_tag}"]
    assert calls[2][0][-1] == f"{REPOSITORY}:{expected_tag}"
    assert calls[0][0] == [
        "docker", "login", "--username", "AWS", "--password-stdin",
        "123456789012.dkr.ecr.ap-southeast-2.amazonaws.com",
    ]
    assert calls[0][1]["input"] == TOKEN_PASSWORD
    assert TOKEN_PASSWORD not in " ".join(calls[0][0])
    assert calls[0][1]["env"]["DOCKER_CONFIG"]
    assert client.auth_calls == [{"registryIds": ["123456789012"]}]


def test_authentication_failure_is_reported_without_docker_login(monkeypatch):
    _configure(monkeypatch)

    class NoCredentialsError(Exception):
        pass

    client = FakeECR()
    client.get_authorization_token = Mock(side_effect=NoCredentialsError())
    runner = Mock()
    with pytest.raises(ecr_publisher.ECRPublishError) as error:
        ecr_publisher.publish_image(LOCAL_TAG, BUILD_ID, ecr_client=client, docker_runner=runner)
    assert error.value.code == "ecr_authentication_failed"
    runner.assert_not_called()


def test_docker_login_failure_is_reported_without_tag_or_push(monkeypatch):
    _configure(monkeypatch)
    client = FakeECR()
    runner = Mock(return_value=SimpleNamespace(returncode=1, stdout="", stderr="hidden"))
    with pytest.raises(ecr_publisher.ECRPublishError) as error:
        ecr_publisher.publish_image(LOCAL_TAG, BUILD_ID, ecr_client=client, docker_runner=runner)
    assert error.value.code == "ecr_authentication_failed"
    assert runner.call_count == 1


def test_tag_failure_and_push_failure_are_distinguished(monkeypatch):
    _configure(monkeypatch)
    client = FakeECR()
    tag_failure = Mock(side_effect=[
        SimpleNamespace(returncode=0, stdout="", stderr=""),
        SimpleNamespace(returncode=1, stdout="", stderr="hidden"),
    ])
    with pytest.raises(ecr_publisher.ECRPublishError) as error:
        ecr_publisher.publish_image(LOCAL_TAG, BUILD_ID, ecr_client=client, docker_runner=tag_failure)
    assert error.value.code == "ecr_tag_failed"

    push_failure = Mock(side_effect=[
        SimpleNamespace(returncode=0, stdout="", stderr=""),
        SimpleNamespace(returncode=0, stdout="", stderr=""),
        SimpleNamespace(returncode=1, stdout="", stderr="hidden"),
    ])
    with pytest.raises(ecr_publisher.ECRPublishError) as error:
        ecr_publisher.publish_image(LOCAL_TAG, BUILD_ID, ecr_client=client, docker_runner=push_failure)
    assert error.value.code == "ecr_push_failed"


def test_registry_network_failure_has_a_clear_error_code(monkeypatch):
    _configure(monkeypatch)
    client = FakeECR()
    runner = Mock(side_effect=[
        SimpleNamespace(returncode=0, stdout="", stderr=""),
        SimpleNamespace(returncode=0, stdout="", stderr=""),
        SimpleNamespace(returncode=1, stdout="", stderr="dial tcp: connection reset"),
    ])
    with pytest.raises(ecr_publisher.ECRPublishError) as error:
        ecr_publisher.publish_image(LOCAL_TAG, BUILD_ID, ecr_client=client, docker_runner=runner)
    assert error.value.code == "ecr_network_error"


def test_missing_or_mismatched_configuration_fails_before_aws(monkeypatch):
    monkeypatch.delenv("DEPLOYSPHERE_ECR_REGION", raising=False)
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
    monkeypatch.delenv("DEPLOYSPHERE_ECR_REPOSITORY_URI", raising=False)
    with pytest.raises(ecr_publisher.ECRPublishError) as error:
        ecr_publisher.publish_image(LOCAL_TAG, BUILD_ID, ecr_client=Mock())
    assert error.value.code == "ecr_configuration_missing"

    monkeypatch.setenv("DEPLOYSPHERE_ECR_REGION", "us-east-1")
    monkeypatch.setenv("DEPLOYSPHERE_ECR_REPOSITORY_URI", REPOSITORY)
    with pytest.raises(ecr_publisher.ECRPublishError) as error:
        ecr_publisher.publish_image(LOCAL_TAG, BUILD_ID, ecr_client=Mock())
    assert error.value.code == "ecr_region_mismatch"


def test_repository_must_exist_and_have_immutable_tags(monkeypatch):
    _configure(monkeypatch)
    client = FakeECR()
    client.describe_repositories = Mock(return_value={"repositories": [{
        "repositoryUri": REPOSITORY,
        "imageTagMutability": "MUTABLE",
    }]})
    with pytest.raises(ecr_publisher.ECRPublishError) as error:
        ecr_publisher.publish_image(LOCAL_TAG, BUILD_ID, ecr_client=client, docker_runner=Mock())
    assert error.value.code == "ecr_repository_not_immutable"


def test_existing_build_tag_recovers_digest_without_duplicate_push(monkeypatch):
    _configure(monkeypatch)
    client = FakeECR()
    client.images[f"build-{BUILD_ID}"] = DIGEST
    runner = Mock()
    result = ecr_publisher.publish_image(LOCAL_TAG, BUILD_ID, ecr_client=client, docker_runner=runner)
    assert result.already_published
    assert result.digest == DIGEST
    runner.assert_not_called()


class FakeBuildCollection:
    def __init__(self, record):
        self.record = deepcopy(record)
        self.update_query = None

    def find_one(self, query):
        if self.record and all(self.record.get(key) == value for key, value in query.items()):
            return deepcopy(self.record)
        return None

    def find_one_and_update(self, query, update, *, return_document):
        del return_document
        self.update_query = deepcopy(query)
        if not self.record or any(self.record.get(key) != value for key, value in query.items()):
            return None
        self.record.update(deepcopy(update["$set"]))
        return deepcopy(self.record)


def _build_record(**extra):
    result = {
        "_id": BUILD_ID,
        "project_id": PROJECT_ID,
        "attempt_id": "c" * 32,
        "commit_hash": "f" * 40,
        "status": "succeeded",
        "image_tag": LOCAL_TAG,
        "image_id": "sha256:" + "d" * 64,
        "dockerfile_path": "Dockerfile",
        "build_duration": 1.0,
        "created_at": NOW,
        "updated_at": NOW,
    }
    result.update(extra)
    return result


def test_publish_persists_repository_digest_reference_and_retry_is_cached():
    collection = FakeBuildCollection(_build_record())
    database = SimpleNamespace(image_builds=collection)
    published = ecr_publisher.ECRPublishResult(
        REPOSITORY, f"build-{BUILD_ID}", DIGEST, f"{REPOSITORY}@{DIGEST}"
    )
    publisher = Mock(return_value=published)

    record, cached = image_builds.publish_image_build(
        database, PROJECT_ID, BUILD_ID, publisher=publisher
    )
    assert not cached
    assert record["ecr_repository_uri"] == REPOSITORY
    assert record["ecr_image_tag"] == f"build-{BUILD_ID}"
    assert record["ecr_image_digest"] == DIGEST
    assert record["ecr_image_reference"] == f"{REPOSITORY}@{DIGEST}"
    assert collection.update_query["attempt_id"] == "c" * 32

    retry, cached = image_builds.publish_image_build(
        database, PROJECT_ID, BUILD_ID, publisher=publisher
    )
    assert cached
    assert retry["ecr_image_reference"] == f"{REPOSITORY}@{DIGEST}"
    publisher.assert_called_once_with(LOCAL_TAG, BUILD_ID)


def test_failed_publish_does_not_change_existing_successful_reference():
    old_reference = f"{REPOSITORY}@sha256:{'e' * 64}"
    collection = FakeBuildCollection(_build_record(
        ecr_repository_uri=REPOSITORY,
        ecr_image_tag=f"build-{BUILD_ID}",
        ecr_image_digest="sha256:" + "e" * 64,
        ecr_image_reference=old_reference,
    ))
    publisher = Mock(side_effect=ecr_publisher.ECRPublishError("ecr_push_failed", "safe"))
    record, cached = image_builds.publish_image_build(
        SimpleNamespace(image_builds=collection), PROJECT_ID, BUILD_ID, publisher=publisher
    )
    assert cached
    assert record["ecr_image_reference"] == old_reference
    publisher.assert_not_called()


def test_failed_first_push_does_not_persist_partial_ecr_metadata():
    original = _build_record()
    collection = FakeBuildCollection(original)
    publisher = Mock(side_effect=ecr_publisher.ECRPublishError("ecr_push_failed", "safe"))
    with pytest.raises(ecr_publisher.ECRPublishError):
        image_builds.publish_image_build(
            SimpleNamespace(image_builds=collection), PROJECT_ID, BUILD_ID, publisher=publisher
        )
    assert collection.record == original
    assert collection.update_query is None
    publisher.assert_called_once_with(LOCAL_TAG, BUILD_ID)


def test_ecr_validator_fields_are_optional_and_digest_is_validated():
    properties = COLLECTION_VALIDATORS["image_builds"]["$jsonSchema"]["properties"]
    assert "ecr_image_reference" not in COLLECTION_VALIDATORS["image_builds"]["$jsonSchema"]["required"]
    assert properties["ecr_image_digest"]["pattern"] == "^sha256:[a-f0-9]{64}$"
    assert properties["ecr_image_tag"]["pattern"] == "^build-[a-f0-9]{24}$"


def test_publish_api_returns_immutable_metadata(monkeypatch):
    document = _build_record(
        ecr_repository_uri=REPOSITORY,
        ecr_image_tag=f"build-{BUILD_ID}",
        ecr_image_digest=DIGEST,
        ecr_image_reference=f"{REPOSITORY}@{DIGEST}",
    )
    monkeypatch.setattr(project_builds, "_project_object_id", lambda _value: PROJECT_ID)
    monkeypatch.setattr(
        project_builds,
        "publish_image_build",
        Mock(return_value=(document, False)),
    )
    response = project_builds.publish_project_image(str(PROJECT_ID), str(BUILD_ID))
    assert response.ecr_image_digest == DIGEST
    assert response.ecr_image_reference == f"{REPOSITORY}@{DIGEST}"

