"""Open session watches survive a daemon restart.

Every reload and redeploy replaces the daemon under live sessions, and a planned
restart terminates the old daemon before its drain reaches `SessionWatchService.stop`.
So the flush-as-notice that stop performed never ran: on 2026-12-20 an orchestrator's
watch on a session that redeployed three times was armed before the first restart
and never heard from again. The service now mirrors open watches to disk whenever
they change, and the next daemon restores them.

A "restart" here is a second service built over the same store, without calling
`stop()` on the first - which is exactly what a terminated daemon does.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from swe_mux.session_watch import SETTLE_HOLD_SECONDS
from swe_mux.session_watch_store import SessionWatchStore
from tests.test_session_watch import FakeClock, build, make_session

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class CountingStore(SessionWatchStore):
    def __init__(self, data_dir: Path, *, fail: bool = False) -> None:
        super().__init__(data_dir)
        self.saves = 0
        self.fail = fail

    def save(self, watches: list[dict[str, Any]], closed_batches: list[list[str]]) -> bool:
        self.saves += 1
        if self.fail:
            return False
        return super().save(watches, closed_batches)


def restart(*entries: Any, store: SessionWatchStore, clock: FakeClock) -> Any:
    """The next daemon: same sessions, same data directory, a fresh queue."""
    return build(*entries, clock=clock, store=store)


async def test_a_watch_survives_a_restart_that_never_reached_stop(tmp_path: Path) -> None:
    watcher = make_session("w")
    target = make_session("t", state="working")
    store = SessionWatchStore(tmp_path)
    first, first_queue, clock, _ = build(watcher, target, store=store)
    armed = await first.watch(watcher, target="t", timeout_minutes=60)

    # The old daemon is terminated here: no stop(), no flush.
    second, queue, _, _ = restart(watcher, target, store=store, clock=clock)
    assert second.status()["open"] == 1
    assert second.status()["restored"] == 1
    assert first_queue.messages == []

    target.record.state = "idle"
    await second.tick()
    clock.advance(SETTLE_HOLD_SECONDS + 1)
    resolved = await second.tick()

    assert [item["case"] for item in resolved] == ["settled"]
    assert [item["watch_id"] for item in resolved] == [armed["watch_id"]]
    assert len(queue.messages) == 1
    assert queue.messages[0]["correlation_id"] == armed["watch_id"]
    assert queue.messages[0]["armed"] is True
    # Resolved and written away: the daemon after that restores nothing.
    third, _, _, _ = restart(watcher, target, store=store, clock=clock)
    assert third.status()["open"] == 0


async def test_a_group_watch_keeps_its_members_results_and_threshold(tmp_path: Path) -> None:
    """The incident's own shape: a group watch on a session that redeployed."""
    watcher, a, b = make_session("w"), make_session("a"), make_session("b")
    store = SessionWatchStore(tmp_path)
    first, _, clock, _ = build(watcher, a, b, store=store)
    view = await first.watch_sessions(watcher, ["a", "b"], timeout_minutes=60)
    assert first.report_result(a, "completed")["matched"] == 1
    await first.tick()  # The sweep after a report is what writes it.

    second, queue, _, _ = restart(watcher, a, b, store=store, clock=clock)
    b.record.state = "idle"
    await second.tick()
    clock.advance(SETTLE_HOLD_SECONDS + 1)
    resolved = await second.tick()

    assert [item["case"] for item in resolved] == ["threshold"]
    assert resolved[0]["watch_id"] == view["watch_id"]
    body = queue.messages[-1]["body"]
    assert "completed" in body
    assert "settled (idle, outcome unknown)" in body


async def test_the_settle_hold_restarts_across_a_restart(tmp_path: Path) -> None:
    """Nothing observed the target while no daemon ran, so a hold measured across
    the gap could call settled a session that worked and stopped inside it."""
    watcher = make_session("w")
    target = make_session("t", state="working")
    store = SessionWatchStore(tmp_path)
    first, _, clock, _ = build(watcher, target, store=store)
    await first.watch(watcher, target="t", timeout_minutes=60)
    await first.tick()
    target.record.state = "idle"
    await first.tick()
    clock.advance(SETTLE_HOLD_SECONDS - 5)

    second, queue, _, _ = restart(watcher, target, store=store, clock=clock)
    clock.advance(10)
    assert await second.tick() == []  # The hold starts again here...
    clock.advance(SETTLE_HOLD_SECONDS + 1)
    assert [item["case"] for item in await second.tick()] == ["settled"]
    assert len(queue.messages) == 1


async def test_a_restored_watch_whose_watcher_is_gone_is_dropped_without_a_notice(
    tmp_path: Path,
) -> None:
    watcher = make_session("w")
    target = make_session("t", state="working")
    store = SessionWatchStore(tmp_path)
    first, _, clock, _ = build(watcher, target, store=store)
    await first.watch(watcher, target="t")

    watcher.record.state = "exited"
    second, queue, _, _ = restart(watcher, target, store=store, clock=clock)
    assert await second.tick() == []
    assert queue.messages == []
    assert second.status()["open"] == 0
    assert second.status()["dropped"] == {"watcher_ended": 1}


async def test_a_watch_whose_deadline_passed_while_no_daemon_ran_times_out(
    tmp_path: Path,
) -> None:
    watcher = make_session("w")
    target = make_session("t", state="working")
    store = SessionWatchStore(tmp_path)
    first, _, clock, _ = build(watcher, target, store=store)
    await first.watch(watcher, target="t", timeout_minutes=5)

    clock.advance(10 * 60)
    second, queue, _, _ = restart(watcher, target, store=store, clock=clock)
    assert [item["case"] for item in await second.tick()] == ["timeout"]
    assert len(queue.messages) == 1


async def test_an_orderly_stop_saves_rather_than_flushing(tmp_path: Path) -> None:
    """With a mirror the successor carries on, so a notice saying the watch was
    dropped would be false - and would leave the watcher re-arming for nothing."""
    watcher = make_session("w")
    target = make_session("t", state="working")
    store = SessionWatchStore(tmp_path)
    first, queue, clock, _ = build(watcher, target, store=store)
    await first.watch(watcher, target="t")

    await first.stop()

    assert queue.messages == []
    second, _, _, _ = restart(watcher, target, store=store, clock=clock)
    assert second.status()["open"] == 1


async def test_a_stop_that_cannot_save_flushes_notices_instead(tmp_path: Path) -> None:
    watcher = make_session("w")
    target = make_session("t", state="working")
    store = CountingStore(tmp_path, fail=True)
    first, queue, _, _ = build(watcher, target, store=store)
    await first.watch(watcher, target="t")

    await first.stop()

    assert len(queue.messages) == 1
    assert "could not save this watch" in queue.messages[0]["body"]


async def test_a_sweep_that_changed_nothing_writes_nothing(tmp_path: Path) -> None:
    watcher = make_session("w")
    target = make_session("t", state="working")
    store = CountingStore(tmp_path)
    service, _, clock, _ = build(watcher, target, store=store)
    await service.watch(watcher, target="t", timeout_minutes=60)
    after_arming = store.saves

    for _ in range(5):
        clock.advance(5)
        await service.tick()

    # `observed_working` flips on the first sweep, which is one write; the rest
    # change nothing the mirror carries.
    assert store.saves <= after_arming + 1


async def test_a_failed_write_is_retried_on_the_next_sweep(tmp_path: Path) -> None:
    watcher = make_session("w")
    target = make_session("t", state="working")
    store = CountingStore(tmp_path, fail=True)
    service, _, clock, _ = build(watcher, target, store=store)
    await service.watch(watcher, target="t", timeout_minutes=60)
    store.fail = False

    await service.tick()

    restored, _, _, _ = restart(watcher, target, store=store, clock=clock)
    assert restored.status()["open"] == 1


async def test_an_unreadable_mirror_costs_the_watches_and_not_the_start(tmp_path: Path) -> None:
    watcher = make_session("w")
    target = make_session("t", state="working")
    (tmp_path / "session_watches.json").write_text("{not json", encoding="utf-8")
    service, _, _, _ = build(watcher, target, store=SessionWatchStore(tmp_path))
    assert service.status()["open"] == 0

    valid = {
        "id": "watch_ok",
        "watcher_session_id": "w",
        "target_session_id": "t",
        "timeout_minutes": 30,
        "created_at": 1000.0,
        "deadline": 2800.0,
    }
    (tmp_path / "session_watches.json").write_text(
        json.dumps({"watches": [valid, {"id": "broken"}, "nonsense"], "closed_batches": []}),
        encoding="utf-8",
    )
    service, _, _, _ = build(watcher, target, store=SessionWatchStore(tmp_path))
    assert service.status()["open"] == 1
    assert service.watches_for("w")[0]["watch_id"] == "watch_ok"
