"""Regression tests for ownership of MinIO download responses."""

import asyncio
from collections.abc import Callable
from unittest.mock import Mock, call

import pytest
from minio import Minio
from minio.error import S3Error
from urllib3.response import HTTPResponse

from ontokit.services import storage as storage_module
from ontokit.services.storage import StorageError, StorageService


@pytest.fixture
def minio_client() -> Mock:
    return Mock(spec=Minio)


@pytest.fixture
def storage(minio_client: Mock, monkeypatch: pytest.MonkeyPatch) -> StorageService:
    monkeypatch.setattr(storage_module, "Minio", Mock(return_value=minio_client))
    service = StorageService()
    service.bucket = "test-bucket"
    return service


@pytest.fixture(autouse=True)
async def controlled_executor(monkeypatch: pytest.MonkeyPatch) -> None:
    def submit(_executor: object, work: Callable[[], object]) -> asyncio.Future[object]:
        async def run() -> object:
            return work()

        # Model a running executor job that continues when its waiter is cancelled.
        return asyncio.shield(asyncio.create_task(run()))

    monkeypatch.setattr(asyncio.get_running_loop(), "run_in_executor", submit)


async def test_cancelled_download_releases_slot_for_next_download(
    storage: StorageService, minio_client: Mock
) -> None:
    first = Mock(spec=HTTPResponse)
    second = Mock(spec=HTTPResponse)
    first.read.return_value = b"cancelled download"
    second.read.return_value = b"next download"
    slot_available = True

    def release() -> None:
        nonlocal slot_available
        slot_available = True

    first.release_conn.side_effect = release
    second.release_conn.side_effect = release

    def acquire(*, bucket_name: str, object_name: str) -> Mock:
        nonlocal slot_available
        assert bucket_name == "test-bucket"
        assert slot_available, "the previous download still owns the response slot"
        slot_available = False
        if object_name == "cancelled":
            # The caller is awaiting the executor result when this response is acquired.
            download.cancel()
            return first
        assert object_name == "next"
        return second

    minio_client.get_object.side_effect = acquire
    download = asyncio.create_task(storage.download_file("cancelled"))
    with pytest.raises(asyncio.CancelledError):
        await download

    assert first.mock_calls == [call.read(), call.close(), call.release_conn()]
    assert await storage.download_file("next") == b"next download"
    assert second.mock_calls == [call.read(), call.close(), call.release_conn()]
    assert slot_available


@pytest.mark.parametrize("failing_operation", ["read", "close"])
@pytest.mark.parametrize("s3_failure", [False, True], ids=["os-error", "s3-error"])
async def test_download_releases_response_when_read_or_close_fails(
    storage: StorageService, minio_client: Mock, failing_operation: str, s3_failure: bool
) -> None:
    response = Mock(spec=HTTPResponse)
    response.read.return_value = b"data"
    error: Exception = OSError("download failed")
    if s3_failure:
        error = S3Error(response, "TestError", "download failed", "object", "request", "host")

    getattr(response, failing_operation).side_effect = error
    minio_client.get_object.return_value = response

    if s3_failure:
        with pytest.raises(StorageError, match="^Failed to download file:") as exc:
            await storage.download_file("object")
        assert exc.value.__cause__ is error
    else:
        with pytest.raises(OSError) as exc:
            await storage.download_file("object")
        assert exc.value is error

    assert response.mock_calls == [call.read(), call.close(), call.release_conn()]
