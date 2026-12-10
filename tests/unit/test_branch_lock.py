"""Offline contracts for branch and pull request write locks."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from contextlib import AbstractAsyncContextManager
from typing import cast
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ontokit.services.branch_lock import (
    branch_write_lock,
    branch_write_locks,
    pull_request_write_locks,
)

_TEST_TIMEOUT = 5


class RecordingSession:
    """Record advisory calls without serializing writers at the database boundary."""

    def __init__(self, on_execute: Callable[[str], Awaitable[None]] | None = None) -> None:
        self.keys: list[str] = []
        self.on_execute = on_execute

    async def execute(self, _statement: object, params: dict[str, str]) -> None:
        key = params["lock_key"]
        self.keys.append(key)
        if self.on_execute is not None:
            await self.on_execute(key)


class ReverseIterationSet(set[str]):
    """Ensure iterating the incoming set would acquire branches out of order."""

    def __iter__(self) -> Iterator[str]:
        return iter(sorted(super().__iter__(), reverse=True))


async def _compete_for_lock(
    lock: AbstractAsyncContextManager[None], started: asyncio.Event, entered: asyncio.Event
) -> None:
    started.set()
    async with lock:
        entered.set()


@pytest.mark.asyncio
async def test_branch_write_lock_excludes_same_branch_writer_until_exit() -> None:
    project_id = uuid4()
    holder = RecordingSession()
    writer = RecordingSession()
    started = asyncio.Event()
    entered = asyncio.Event()

    async with asyncio.timeout(_TEST_TIMEOUT), asyncio.TaskGroup() as tasks:
        async with branch_write_lock(cast(AsyncSession, holder), project_id, "main"):
            assert holder.keys == [f"suggestion:{project_id}:main"]
            tasks.create_task(
                _compete_for_lock(
                    branch_write_lock(cast(AsyncSession, writer), project_id, "main"),
                    started,
                    entered,
                )
            )
            await started.wait()
            assert not entered.is_set()
            assert writer.keys == []

        await entered.wait()
        assert writer.keys == holder.keys


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("acquire", "includes_project_key"),
    [(branch_write_locks, False), (pull_request_write_locks, True)],
    ids=["branches", "pull-request"],
)
async def test_write_locks_acquire_advisory_keys_in_order(
    acquire: Callable[[AsyncSession, UUID, set[str]], AbstractAsyncContextManager[None]],
    includes_project_key: bool,
) -> None:
    project_id = uuid4()
    db = RecordingSession()
    branches = ReverseIterationSet({"zulu", "alpha"})
    expected = [f"suggestion:{project_id}:alpha", f"suggestion:{project_id}:zulu"]
    if includes_project_key:
        expected.insert(0, f"project:{project_id}:pull-request-allocation")

    async with asyncio.timeout(_TEST_TIMEOUT):
        async with acquire(cast(AsyncSession, db), project_id, branches):
            assert db.keys == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("branch", ["alpha", "zulu", None], ids=["first", "failing", "project"])
async def test_partial_pull_request_acquisition_releases_local_locks(branch: str | None) -> None:
    project_id = uuid4()
    failing_key = f"suggestion:{project_id}:zulu"
    acquisition_paused = asyncio.Event()
    fail_acquisition = asyncio.Event()
    error = RuntimeError("advisory lock acquisition failed")

    async def fail_at_second_branch(key: str) -> None:
        if key == failing_key:
            acquisition_paused.set()
            await fail_acquisition.wait()
            raise error

    failing_session = cast(AsyncSession, RecordingSession(fail_at_second_branch))

    async def acquire_and_fail() -> None:
        with pytest.raises(RuntimeError) as raised:
            async with pull_request_write_locks(failing_session, project_id, {"zulu", "alpha"}):
                pytest.fail("the protected section ran after an advisory lock failure")
        assert raised.value is error

    competing_session = cast(AsyncSession, RecordingSession())
    if branch is None:
        competing_lock = pull_request_write_locks(competing_session, project_id, {"disjoint"})
    else:
        competing_lock = branch_write_lock(competing_session, project_id, branch)
    started = asyncio.Event()
    entered = asyncio.Event()

    async with asyncio.timeout(_TEST_TIMEOUT), asyncio.TaskGroup() as tasks:
        failing_writer = tasks.create_task(acquire_and_fail())
        await acquisition_paused.wait()

        # A waiter must hold a reference before the failure unwinds the weakly held lock.
        tasks.create_task(_compete_for_lock(competing_lock, started, entered))
        await started.wait()
        assert not entered.is_set()

        fail_acquisition.set()
        await failing_writer
        await entered.wait()
