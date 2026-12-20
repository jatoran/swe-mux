"""Disk waits on a worker must not interrupt unrelated daemon requests."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any

import pytest

from swe_mux import git_projects, project_files
from swe_mux.event_bus import EventBus
from swe_mux.git_projects import ProjectIdentity
from swe_mux.provider_accounts import ProviderAccountManager


async def test_cancelled_save_keeps_revision_check_and_write_serial(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = ProjectIdentity("id", "p", str(tmp_path), "test")
    note = await project_files.initialize_note(tmp_path, "project", "Title", project=project)
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    write = project_files._atomic_write
    owner = threading.get_ident()

    def slow_write(path: Path, data: bytes) -> None:
        assert threading.get_ident() != owner
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(10)
        write(path, data)

    monkeypatch.setattr(project_files, "_atomic_write", slow_write)

    async def save(text: str) -> dict[str, Any]:
        return await project_files.write_note(
            tmp_path, "project", text, note["revision"], project=project
        )

    first = asyncio.create_task(save("first"))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        second = asyncio.create_task(save("second"))
        # The loop can answer other clients before the blocked write returns.
        old = await project_files.read_note(tmp_path, "project", project=project)
        assert old["revision"] == note["revision"]
    finally:
        release.set()
    with pytest.raises(ValueError, match="changed externally"):
        await second
    saved = await project_files.read_note(tmp_path, "project", project=project)
    assert saved["markdown"] == "first"


async def test_project_resolution_offloads_realpath_even_on_cache_hit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = threading.get_ident()
    resolve = Path.resolve
    calls = 0

    def guarded(path: Path, strict: bool = False) -> Path:
        if path == tmp_path:
            assert threading.get_ident() != owner
        return resolve(path, strict=strict)

    async def git(cwd: Path, *args: str) -> str | None:
        nonlocal calls
        calls += 1
        return str(tmp_path) if args[0] == "rev-parse" else None

    monkeypatch.setattr(Path, "resolve", guarded)
    monkeypatch.setattr(git_projects, "_git", git)
    first = await git_projects.resolve_project(tmp_path)
    assert await git_projects.resolve_project(tmp_path) == first
    assert calls == 3


async def test_refresh_and_codex_protocol_keep_disk_and_spawn_off_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = ProviderAccountManager(tmp_path / "mux", EventBus(), home=tmp_path / "home")
    loop = asyncio.get_running_loop()
    owner = threading.get_ident()
    threads: list[int] = []
    original = manager._reconcile_current

    def reconcile(*, write: bool = True) -> None:
        threads.append(threading.get_ident())
        original(write=write)

    def command(*args: object) -> list[str]:
        assert asyncio.get_running_loop() is not loop
        return ["test-codex"]

    async def spawn(*args: object, **kwargs: object) -> None:
        assert asyncio.get_running_loop() is not loop
        assert args == ("test-codex",)
        raise OSError("fake CLI unavailable")

    monkeypatch.setattr(manager, "_reconcile_current", reconcile)
    monkeypatch.setattr(manager, "_spawn_command", command)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    await manager.refresh()
    assert threads and owner not in threads
    assert await manager._fetch_codex_rpc({}, "test") == (None, None)


async def test_cancelled_reconcile_holds_account_lock_until_worker_finishes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = ProviderAccountManager(tmp_path / "mux", EventBus(), home=tmp_path / "home")
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()

    def wait_for_disk() -> None:
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(10)

    monkeypatch.setattr(manager, "_reconcile_current", wait_for_disk)
    task = asyncio.create_task(manager.reconcile_current())
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        task.cancel()
        await asyncio.sleep(0)
        assert manager._mutation_lock.locked()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not manager._mutation_lock.locked()
