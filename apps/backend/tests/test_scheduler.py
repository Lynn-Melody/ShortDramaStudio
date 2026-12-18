from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Barrier, Event
from uuid import uuid4

import pytest
from django.db import OperationalError, connections, transaction
from django.db.models.functions import Now
from django.utils import timezone

from scheduler.examples import BatchTask, ValueTask
from scheduler.locks import decision_lock
from scheduler.models import Dependency, Dispatch, DispatchKind, Execution, ExecutionState, Schedule, Task, TaskState
from scheduler.service import INVALID_WORKFLOW_RESULT, PROVIDER_CHECK, Scheduler, StateConflict
from scheduler.tasks import AwaitReview, BaseTask, Completed, Failed, InvokeWorkflow, PlanError, RetryPolicy, TaskRegistry
from scheduler.worker import DeliveryError, Worker


pytestmark = pytest.mark.django_db(transaction=True)


class WorkflowTask(BaseTask):
    task_type = "test.workflow"
    timeout = timedelta(minutes=1)
    retry_policy = RetryPolicy(max_attempts=2, retryable_error_codes=frozenset({"provider_busy"}))

    def on_processing(self):
        return self.invoke_workflow("render_fixture", self.input)

    def on_workflow_result(self, result):
        if isinstance(result, Completed):
            return self.finish({"artifact": result.output["result"], "input": self.input["name"]})
        return result


class LimitedValue(ValueTask):
    task_type = "test.limited"
    max_running_per_project = 1


class NewValue(ValueTask):
    definition_version = "2"

    def on_processing(self):
        return self.finish({"value": self.input["value"] * 10})


class CannotRestore(ValueTask):
    task_type = "test.cannot_restore"

    def __init__(self, input, *, checkpoint=None, **context):
        if checkpoint is not None:
            raise TypeError("Cannot restore this task")
        super().__init__(input, checkpoint=checkpoint, **context)


class InvalidWorkflow(WorkflowTask):
    task_type = "test.invalid_workflow"
    retry_policy = RetryPolicy(retryable_error_codes=frozenset({INVALID_WORKFLOW_RESULT}))

    def on_workflow_result(self, result):
        kind = self.input["kind"]
        if kind == "exception":
            raise KeyError("missing output field")
        if kind == "outcome":
            return None
        return Completed({"invalid": object()})


@pytest.fixture
def scheduler():
    return Scheduler(TaskRegistry(BatchTask, ValueTask, NewValue, WorkflowTask, LimitedValue, CannotRestore, InvalidWorkflow))


def schedule_task(scheduler, root_class=BatchTask, payload=None):
    schedule, task = scheduler.create_schedule(root_class, payload or {"seed": 7})
    scheduler.set_enabled(schedule.id, True)
    return schedule, task


def claim_local(scheduler, schedule):
    execution = scheduler.claim_next(schedule_id=schedule.id)
    assert execution is not None
    dispatch = scheduler.lease_dispatch([DispatchKind.LOCAL], duration=timedelta(seconds=30))
    assert dispatch.execution_id == execution.id
    return execution, dispatch


def expire(scheduler, execution):
    Execution.objects.filter(pk=execution.id).update(deadline_at=Now())
    assert scheduler.reap_one() == execution.id


def allow_retry(task):
    Task.objects.filter(pk=task.id).update(retry_at=Now())


def run_in_connection(function):
    try:
        return function()
    finally:
        connections.close_all()


def test_concurrent_schedule_replays_initialize_the_same_root_once():
    initializations = []

    class CountingRoot(BatchTask):
        def on_init(self):
            initializations.append(self.input)
            super().on_init()

    scheduler = Scheduler(TaskRegistry(CountingRoot))
    schedule_id = uuid4()
    payload = {"seed": 7}
    barrier = Barrier(2, timeout=5)

    def create_schedule():
        barrier.wait()
        return scheduler.create_schedule(CountingRoot, payload, schedule_id=schedule_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(run_in_connection, create_schedule)
        replay = pool.submit(run_in_connection, create_schedule)
        schedule, root = first.result(timeout=10)
        replay_schedule, replay_root = replay.result(timeout=10)

    assert replay_schedule.id == schedule.id == schedule_id
    assert replay_root.id == root.id
    assert root.slots.count() == 3 and initializations == [payload]
    with pytest.raises(StateConflict, match="different root definition"):
        scheduler.create_schedule(CountingRoot, {"seed": 8}, schedule_id=schedule_id)
    assert initializations == [payload]


def test_workflow_of_local_tasks_resumes_with_fixed_slots_and_equal_progress(scheduler):
    schedule, task = scheduler.create_schedule(BatchTask, {"seed": 7, "skip_right": True})
    worker = Worker(scheduler)
    assert not worker.tick()
    assert task.child_total == 3 and task.children.count() == 0
    assert task.slots.count() == 3
    scheduler.set_enabled(schedule.id, True)
    assert worker.tick()
    task.refresh_from_db()
    assert task.state == TaskState.WAITING
    assert task.checkpoint == {"step": 1}
    assert task.children.count() == 1
    assert worker.tick()
    task.refresh_from_db()
    assert abs(task.progress - Decimal(1) / 3) < Decimal("1e-26")

    # No worker memory survives; the new process's registry and stored snapshots are sufficient.
    worker = Worker(Scheduler(TaskRegistry(BatchTask, ValueTask)))
    assert worker.tick()
    assert task.children.count() == 3
    left = scheduler.claim_next(schedule_id=schedule.id)
    right = scheduler.claim_next(schedule_id=schedule.id)
    assert {left.task.slot.key, right.task.slot.key} == {"left", "right"}
    assert scheduler.claim_next(schedule_id=schedule.id) is None
    assert worker.tick() and worker.tick()
    task.refresh_from_db()
    assert task.progress == 1
    assert task.state == TaskState.WAITING
    assert task.children.get(slot__key="right").completion_reason == "No value requested"
    assert worker.tick()
    task.refresh_from_db()
    assert task.state == TaskState.COMPLETED
    assert task.output == {"first": {"value": 7}, "left": {"value": 8}, "right": {}}
    assert not worker.tick()


def test_pause_stops_claim_but_allows_already_claimed_work_to_finish(scheduler):
    schedule, task = schedule_task(scheduler)
    execution = scheduler.claim_next()
    assert execution.task_id == task.id
    started_at = scheduler.set_enabled(schedule.id, False).started_at
    assert scheduler.claim_next() is None
    worker = Worker(scheduler)
    assert worker.tick()
    assert task.children.count() == 1
    assert not worker.tick()
    assert scheduler.set_enabled(schedule.id, True).started_at == started_at
    assert worker.tick()


def test_wait_and_dependencies_are_atomic_and_scheduler_reads_child_output(scheduler):
    schedule, root = schedule_task(scheduler)
    execution, dispatch = claim_local(scheduler, schedule)
    task = scheduler.task_instance(execution)
    outcome = task.wait_for_children(
        [
            task.child("first", ValueTask, {"value": 1}),
            task.child("left", ValueTask, {"value": 2}, ["first"]),
        ],
        ["left"],
        next_step=1,
    )
    assert scheduler.submit_local(execution.id, dispatch.lease_id, outcome) == "applied"
    assert scheduler.submit_local(execution.id, dispatch.lease_id, outcome) == "already_processed"
    assert Dependency.objects.count() == 1
    first, lease = claim_local(scheduler, schedule)
    assert first.task.slot.key == "first"
    assert scheduler.claim_next() is None
    assert scheduler.submit_local(first.id, lease.lease_id, Completed({"value": 1})) == "applied"
    left, lease = claim_local(scheduler, schedule)
    assert left.task.slot.key == "left"
    instance = scheduler.task_instance(left)
    assert instance.get_parent_task().id == root.id
    assert instance.dependency_outputs == {str(first.task_id): {"value": 1}}
    assert scheduler.submit_local(left.id, lease.lease_id, Completed({"value": 2})) == "applied"
    resumed, lease = claim_local(scheduler, schedule)
    assert resumed.task_id == root.id
    assert resumed.id != execution.id
    assert scheduler.task_instance(resumed).child_output("first") == {"value": 1}
    with pytest.raises(PlanError, match="All child slots"):
        scheduler.submit_local(resumed.id, lease.lease_id, Completed())
    resumed.refresh_from_db()
    assert resumed.state == ExecutionState.ACCEPTED


@pytest.mark.parametrize("violation", ["foreign", "cycle", "unreserved", "undefined_wait"])
def test_rejected_plan_leaves_no_partial_graph_or_checkpoint(scheduler, violation):
    _, unrelated = scheduler.create_schedule(ValueTask, {"value": 9})
    schedule, root = schedule_task(scheduler)
    execution, dispatch = claim_local(scheduler, schedule)
    task = scheduler.task_instance(execution)
    key, dependencies, wait_for = "first", [], ["first"]
    if violation == "foreign":
        dependencies = [unrelated.id]
    if violation == "cycle":
        dependencies = [root.id]  # Implicit deadlock arises only when combined with the wait.
    if violation == "unreserved":
        key = "fourth"
    if violation == "undefined_wait":
        wait_for = ["right"]
    outcome = task.wait_for_children([task.child(key, ValueTask, {"value": 3}, dependencies)], wait_for, 1)
    with pytest.raises(PlanError):
        scheduler.submit_local(execution.id, dispatch.lease_id, outcome)
    root.refresh_from_db()
    assert root.children.count() == 0
    assert not root.waits.exists()
    assert not Dependency.objects.exists()
    assert root.state == TaskState.RUNNING and root.checkpoint == {}


def test_reusing_a_slot_requires_the_same_definition(scheduler):
    schedule, root = schedule_task(scheduler)
    worker = Worker(scheduler)
    assert worker.tick() and worker.tick()
    resumed, lease = claim_local(scheduler, schedule)
    task = scheduler.task_instance(resumed)
    outcome = task.wait_for_children([task.child("first", ValueTask, {"value": 987})], ["first"], 4)
    with pytest.raises(PlanError, match="Conflicting definition"):
        scheduler.submit_local(resumed.id, lease.lease_id, outcome)
    existing = root.children.get()
    same = task.wait_for_children([task.child("first", ValueTask, existing.input)], ["first"], 5)
    assert scheduler.submit_local(resumed.id, lease.lease_id, same) == "applied"
    assert root.children.get().id == existing.id
    assert scheduler.claim_next().snapshot["checkpoint"] == {"step": 5}


def test_unawaited_child_still_cannot_depend_on_its_parents_completion(scheduler):
    schedule, root = schedule_task(scheduler)
    execution, lease = claim_local(scheduler, schedule)
    task = scheduler.task_instance(execution)
    outcome = task.wait_for_children(
        [
            task.child("first", ValueTask, {"value": 1}, [root.id]),
            task.child("left", ValueTask, {"value": 2}),
        ],
        ["left"], 1,
    )
    with pytest.raises(PlanError, match="acyclic"):
        scheduler.submit_local(execution.id, lease.lease_id, outcome)
    assert not root.children.exists()


def test_two_connections_cannot_claim_the_same_task(scheduler):
    schedule, root = schedule_task(scheduler)
    start = Barrier(2, timeout=5)

    def claim():
        start.wait()
        return scheduler.claim_next(schedule_id=schedule.id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: run_in_connection(claim), range(2)))
    assert sum(result is not None for result in results) == 1
    assert root.executions.count() == 1
    assert Dispatch.objects.count() == 1


def test_claim_skips_locked_schedules_and_leaves_the_paused_one_waiting(scheduler):
    first, root = schedule_task(scheduler)
    other, other_root = schedule_task(scheduler, ValueTask, {"value": 6})
    locked, release = Event(), Event()

    def pause():
        with transaction.atomic():
            scheduler.set_enabled(first.id, False)
            locked.set()
            assert release.wait(timeout=10)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(run_in_connection, pause)
        try:
            assert locked.wait(timeout=5)
            assert scheduler.claim_next().task_id == other_root.id
        finally:
            release.set()
        future.result(timeout=5)
    assert scheduler.claim_next(schedule_id=first.id) is None
    root.refresh_from_db()
    assert root.state == TaskState.WAITING
    assert Schedule.objects.get(pk=other.id).enabled


def test_concurrency_limit_applies_only_within_type_and_schedule(scheduler):
    schedule, root = schedule_task(scheduler)
    execution, lease = claim_local(scheduler, schedule)
    task = scheduler.task_instance(execution)
    outcome = task.wait_for_children(
        [
            task.child("first", LimitedValue, {"value": 1}),
            task.child("left", LimitedValue, {"value": 2}),
            task.child("right", ValueTask, {"value": 3}),
        ],
        ["first", "left", "right"], 1,
    )
    scheduler.submit_local(execution.id, lease.lease_id, outcome)
    first = scheduler.claim_next(schedule_id=schedule.id)
    second = scheduler.claim_next(schedule_id=schedule.id)
    assert {first.task.task_type, second.task.task_type} == {LimitedValue.task_type, ValueTask.task_type}
    assert scheduler.claim_next(schedule_id=schedule.id) is None
    another, another_root = schedule_task(scheduler, LimitedValue, {"value": 4})
    assert scheduler.claim_next(schedule_id=another.id).task_id == another_root.id
    worker = Worker(scheduler)
    assert worker.tick()
    assert scheduler.claim_next(schedule_id=schedule.id) is not None


def test_local_outbox_recovery_fences_the_old_lease(scheduler):
    schedule, root = schedule_task(scheduler, ValueTask, {"value": 11})
    execution, first = claim_local(scheduler, schedule)
    assert scheduler.lease_dispatch([DispatchKind.LOCAL], duration=timedelta(seconds=30)) is None
    Dispatch.objects.filter(pk=first.pk).update(lease_until=Now())
    second = scheduler.lease_dispatch([DispatchKind.LOCAL], duration=timedelta(seconds=30))
    assert second.execution_id == execution.id and second.lease_id != first.lease_id
    assert scheduler.submit_local(execution.id, first.lease_id, Completed({"value": 99})) == "stale_lease"
    assert scheduler.submit_local(execution.id, second.lease_id, Completed({"value": 11})) == "applied"
    root.refresh_from_db()
    assert root.output == {"value": 11}


def test_expired_lease_is_preserved_while_its_local_decision_is_running(scheduler):
    schedule, root = schedule_task(scheduler, ValueTask, {"value": 11})
    execution, first = claim_local(scheduler, schedule)
    Dispatch.objects.filter(pk=first.pk).update(lease_until=Now())
    worker = Worker(scheduler)
    with decision_lock(execution.id) as acquired:
        assert acquired
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert not pool.submit(run_in_connection, worker.tick).result(timeout=5)
        assert Dispatch.objects.get(pk=first.pk).lease_id == first.lease_id
        assert scheduler.submit_local(execution.id, first.lease_id, Completed({"value": 11})) == "applied"
    root.refresh_from_db()
    assert root.state == TaskState.COMPLETED
    assert root.output == {"value": 11}


@pytest.mark.parametrize("expired", [False, True])
def test_older_worker_ignores_another_versions_claimed_execution(scheduler, expired):
    schedule, new_root = schedule_task(scheduler, NewValue, {"value": 3})
    execution = scheduler.claim_next(schedule_id=schedule.id)
    if expired:
        Execution.objects.filter(pk=execution.id).update(deadline_at=Now())
    _, old_root = schedule_task(scheduler, ValueTask, {"value": 4})
    assert Worker(Scheduler(TaskRegistry(ValueTask))).tick()
    old_root.refresh_from_db()
    new_root.refresh_from_db()
    execution.refresh_from_db()
    assert old_root.state == TaskState.COMPLETED
    assert new_root.state == TaskState.RUNNING and execution.state == ExecutionState.QUEUED
    assert execution.dispatches.get().lease_id is None
    if expired:
        assert scheduler.reap_one() == execution.id
    else:
        assert Worker(scheduler).tick()
        new_root.refresh_from_db()
        assert new_root.output == {"value": 30}


def test_worker_blocks_a_task_it_cannot_restore_and_continues(scheduler):
    _, broken = schedule_task(scheduler, CannotRestore, {"value": 1})
    _, healthy = schedule_task(scheduler, ValueTask, {"value": 2})
    worker = Worker(scheduler)
    assert worker.tick() and worker.tick()
    broken.refresh_from_db()
    healthy.refresh_from_db()
    assert broken.state == TaskState.WAITING and broken.blocked_reason == "handler_failed"
    assert broken.current_execution.state == ExecutionState.FAILED and broken.retry_at is None
    assert healthy.state == TaskState.COMPLETED


def test_dispatch_persistence_failure_leaves_its_lease_and_other_work_continues(scheduler, monkeypatch):
    _, broken = schedule_task(scheduler, ValueTask, {"value": 1})
    _, healthy = schedule_task(scheduler, ValueTask, {"value": 2})
    submit = scheduler.submit_local

    def fail_one(execution_id, lease_id, outcome):
        if Execution.objects.get(pk=execution_id).task_id == broken.id:
            raise OperationalError("Could not commit this decision")
        return submit(execution_id, lease_id, outcome)

    monkeypatch.setattr(scheduler, "submit_local", fail_one)
    worker = Worker(scheduler)
    assert worker.tick() and worker.tick()
    broken.refresh_from_db()
    healthy.refresh_from_db()
    leased = broken.current_execution.dispatches.get()
    assert leased.lease_id and leased.delivered_at is None
    assert healthy.state == TaskState.COMPLETED


def make_external(scheduler, root_name="first"):
    schedule, task = schedule_task(scheduler, WorkflowTask, {"name": root_name})
    assert Worker(scheduler).tick()
    task.refresh_from_db()
    return schedule, task, task.current_execution


def test_worker_delivers_backlog_before_claiming_new_work(scheduler):
    _, _, execution = make_external(scheduler)
    _, waiting = schedule_task(scheduler, ValueTask, {"value": 9})
    sent = []
    worker = Worker(scheduler, dispatch_workflow=lambda request: sent.append(request.execution_id))
    assert worker.tick()
    waiting.refresh_from_db()
    assert sent == [execution.id]
    assert waiting.state == TaskState.WAITING and not waiting.executions.exists()
    assert worker.tick()
    waiting.refresh_from_db()
    assert waiting.state == TaskState.COMPLETED


def test_delivery_retries_same_execution_until_workflow_accepts(scheduler):
    _, task, execution = make_external(scheduler)
    sent = []

    def send(request):
        sent.append(request)
        if len(sent) == 1:
            raise DeliveryError("response_lost")
        assert scheduler.accept_workflow(request.execution_id).payload == {"name": "first"}
        # The sender never received a response, but accept committed and sent the payload already.
        raise DeliveryError("response_lost")

    worker = Worker(scheduler, dispatch_workflow=send)
    assert worker.tick()
    assert not worker.tick()
    workflow = execution.dispatches.get(kind=DispatchKind.WORKFLOW)
    Dispatch.objects.filter(pk=workflow.pk).update(available_at=Now())
    assert worker.tick()
    assert not worker.tick()
    assert sent[0] == sent[1]
    assert sent[0].idempotency_key == str(execution.id)
    assert scheduler.accept_workflow(execution.id).status == "already_accepted"
    assert scheduler.workflow_is_current(execution.id)
    recorded = []

    def record_outputs(execution, output):
        recorded.append(execution.id)
        return {**output, "asset_ref": "artifact-1"}

    outcome = Completed({"result": "raw"})
    assert scheduler.submit_workflow_result(execution.id, outcome, record_outputs=record_outputs) == "applied"
    assert scheduler.submit_workflow_result(execution.id, outcome, record_outputs=record_outputs) == "already_processed"
    assert recorded == [execution.id]
    task.refresh_from_db()
    assert task.output == {"artifact": "raw", "input": "first", "asset_ref": "artifact-1"}
    assert not scheduler.workflow_is_current(execution.id)


@pytest.mark.parametrize("error_type", [RuntimeError, PlanError])
def test_output_registration_rolls_back_with_workflow_completion(scheduler, error_type):
    _, task, execution = make_external(scheduler)
    scheduler.accept_workflow(execution.id)

    def register_then_fail(attempt, output):
        Task.objects.filter(pk=attempt.task_id).update(output={"partial": True})
        raise error_type("storage metadata failed")

    outcome = Completed({"result": "ready"})
    with pytest.raises(error_type, match="storage metadata"):
        scheduler.submit_workflow_result(execution.id, outcome, record_outputs=register_then_fail)
    task.refresh_from_db()
    assert task.state == TaskState.RUNNING and task.output is None
    assert scheduler.submit_workflow_result(execution.id, outcome) == "applied"


@pytest.mark.parametrize("kind", ["exception", "outcome", "output"])
def test_invalid_workflow_mapping_blocks_without_automatic_retry(scheduler, kind):
    _, task = schedule_task(scheduler, InvalidWorkflow, {"kind": kind})
    assert Worker(scheduler).tick()
    task.refresh_from_db()
    execution_id = task.current_execution_id
    assert scheduler.accept_workflow(execution_id).status == "accepted"
    outcome = Completed({"result": "rendered"})
    assert scheduler.submit_workflow_result(execution_id, outcome) == "applied"
    assert scheduler.submit_workflow_result(execution_id, outcome) == "already_processed"
    task.refresh_from_db()
    assert task.blocked_reason == INVALID_WORKFLOW_RESULT and task.state == TaskState.WAITING
    assert task.retry_at is None and task.current_execution.state == ExecutionState.FAILED
    assert scheduler.claim_next() is None


@pytest.mark.parametrize("claim_retry", [False, True])
def test_late_workflow_success_only_applies_before_next_execution(scheduler, claim_retry):
    schedule, task, execution = make_external(scheduler)
    assert scheduler.accept_workflow(execution.id).status == "accepted"
    expire(scheduler, execution)
    assert not scheduler.workflow_is_current(execution.id)
    assert scheduler.submit_workflow_result(execution.id, Failed("provider_busy")) == "expired"
    task.refresh_from_db()
    assert task.state == TaskState.TIMED_OUT and task.blocked_reason == PROVIDER_CHECK
    assert task.retry_at is None
    assert scheduler.claim_next(schedule_id=schedule.id) is None
    if claim_retry:
        scheduler.confirm_provider_jobs_inactive(execution.id, jobs={})
        allow_retry(task)
        retry = scheduler.claim_next(schedule_id=schedule.id)
        assert retry.id != execution.id and retry.task_id == task.id
    result = scheduler.submit_workflow_result(execution.id, Completed({"result": "late"}))
    task.refresh_from_db()
    if claim_retry:
        assert result == "expired" and task.current_execution_id == retry.id and task.output is None
    else:
        assert result == "applied" and task.state == TaskState.COMPLETED and task.retry_at is None
        assert scheduler.claim_next(schedule_id=schedule.id) is None


def test_retry_and_late_success_are_serialized(scheduler):
    schedule, task, execution = make_external(scheduler)
    scheduler.accept_workflow(execution.id)
    expire(scheduler, execution)
    scheduler.confirm_provider_jobs_inactive(execution.id, jobs={})
    allow_retry(task)
    barrier = Barrier(2, timeout=5)

    def run(action):
        barrier.wait()
        return action()

    with ThreadPoolExecutor(max_workers=2) as pool:
        claim = pool.submit(run_in_connection, lambda: run(lambda: scheduler.claim_next(schedule_id=schedule.id)))
        callback = pool.submit(run_in_connection, lambda: run(
            lambda: scheduler.submit_workflow_result(execution.id, Completed({"result": "late"}))))
        claimed, status = claim.result(timeout=10), callback.result(timeout=10)
    task.refresh_from_db()
    if status == "applied":
        assert claimed is None and task.state == TaskState.COMPLETED
    else:
        assert status == "expired" and claimed is not None and task.current_execution_id == claimed.id


def test_automatic_retry_exhaustion_and_manual_retry_preserve_task_state_data(scheduler):
    schedule, task, first = make_external(scheduler)
    scheduler.accept_workflow(first.id)
    assert scheduler.submit_workflow_result(first.id, Failed("provider_busy")) == "applied"
    task.refresh_from_db()
    assert task.retry_at > timezone.now()
    allow_retry(task)
    assert Worker(scheduler).tick()
    task.refresh_from_db()
    second = task.current_execution
    assert second.id != first.id
    assert second.snapshot == first.snapshot
    expire(scheduler, second)
    task.refresh_from_db()
    assert task.state == TaskState.TIMED_OUT and task.attempt_count == 2
    scheduler.retry(schedule.id, task.id)
    task.refresh_from_db()
    assert task.state == TaskState.WAITING and task.attempt_count == 0
    scheduler.claim_next(schedule_id=schedule.id)
    with pytest.raises(StateConflict, match="Only failed or timed-out"):
        scheduler.retry(schedule.id, task.id)


def test_business_failure_blocks_immediately_and_provider_job_blocks_uncertain_retry(scheduler):
    schedule, task, first = make_external(scheduler)
    scheduler.accept_workflow(first.id)
    assert scheduler.submit_workflow_result(first.id, Failed("business_rule")) == "applied"
    task.refresh_from_db()
    assert task.blocked_reason == "business_rule" and task.retry_at is None
    scheduler.retry(schedule.id, task.id)
    assert Worker(scheduler).tick()
    task.refresh_from_db()
    execution = task.current_execution
    scheduler.accept_workflow(execution.id)
    scheduler.register_provider_job(execution.id, "render", "example", "remote-1")
    scheduler.register_provider_job(execution.id, "render", "example", "remote-1")
    with pytest.raises(StateConflict, match="different job"):
        scheduler.register_provider_job(execution.id, "render", "example", "remote-2")
    expire(scheduler, execution)
    task.refresh_from_db()
    assert task.blocked_reason == PROVIDER_CHECK
    assert scheduler.claim_next() is None
    with pytest.raises(StateConflict, match="Verify"):
        scheduler.retry(schedule.id, task.id)
    with pytest.raises(StateConflict, match="no longer match"):
        scheduler.confirm_provider_jobs_inactive(execution.id, jobs={})
    execution.refresh_from_db()
    scheduler.confirm_provider_jobs_inactive(execution.id, jobs=execution.provider_jobs)
    task.refresh_from_db()
    assert task.blocked_reason == "" and task.retry_at is not None


def test_non_retryable_failure_with_provider_job_requires_check_before_manual_retry(scheduler):
    schedule, task, execution = make_external(scheduler)
    scheduler.accept_workflow(execution.id)
    scheduler.register_provider_job(execution.id, "render", "example", "remote-1")
    assert scheduler.submit_workflow_result(execution.id, Failed("business_rule")) == "applied"

    task.refresh_from_db()
    assert task.blocked_reason == PROVIDER_CHECK and task.retry_at is None
    with pytest.raises(StateConflict, match="Verify"):
        scheduler.retry(schedule.id, task.id)

    execution.refresh_from_db()
    scheduler.confirm_provider_jobs_inactive(execution.id, jobs=execution.provider_jobs)
    task.refresh_from_db()
    # Confirming the provider check must not turn a non-retryable failure into an automatic retry.
    assert task.state == TaskState.WAITING
    assert task.blocked_reason == "business_rule" and task.retry_at is None
    assert scheduler.claim_next(schedule_id=schedule.id) is None
    scheduler.retry(schedule.id, task.id)
    assert scheduler.claim_next(schedule_id=schedule.id).id != execution.id


def test_timeout_blocks_retry_while_provider_job_registration_is_in_flight(scheduler):
    schedule, task, execution = make_external(scheduler)
    scheduler.accept_workflow(execution.id)
    assert scheduler.workflow_is_current(execution.id)
    expire(scheduler, execution)

    task.refresh_from_db()
    assert task.state == TaskState.TIMED_OUT and task.blocked_reason == PROVIDER_CHECK
    assert scheduler.claim_next(schedule_id=schedule.id) is None
    with pytest.raises(StateConflict, match="Verify"):
        scheduler.retry(schedule.id, task.id)

    scheduler.register_provider_job(execution.id, "render", "example", "late-job-id")
    execution.refresh_from_db()
    assert execution.provider_jobs == {"render": {"provider": "example", "job_id": "late-job-id"}}
    with pytest.raises(StateConflict, match="no longer match"):
        scheduler.confirm_provider_jobs_inactive(execution.id, jobs={})
    assert scheduler.claim_next(schedule_id=schedule.id) is None

    scheduler.confirm_provider_jobs_inactive(execution.id, jobs=execution.provider_jobs)
    allow_retry(task)
    assert scheduler.claim_next(schedule_id=schedule.id).id != execution.id


def test_worker_command_uses_registered_task_version(scheduler, settings):
    from django.core.management import call_command

    # Paths are resolved by Django settings, just as the production worker does.
    settings.SCHEDULER_TASK_CLASSES = ("scheduler.examples.ValueTask",)
    old, old_root = schedule_task(scheduler, ValueTask, {"value": 5})
    new, new_root = schedule_task(scheduler, NewValue, {"value": 5})
    call_command("run_scheduler", once=True)
    old_root.refresh_from_db()
    new_root.refresh_from_db()
    assert old_root.output == {"value": 5} and old.definition_version == "1"
    assert new_root.state == TaskState.WAITING and new.definition_version == "2"
    assert Worker(scheduler).tick()
    new_root.refresh_from_db()
    assert new_root.output == {"value": 50}


class HeldWorkflow(BaseTask):
    task_type = "test.held_workflow"
    timeout = timedelta(minutes=1)
    holds = []

    @staticmethod
    def hold_handler(execution, review):
        if review.get("invalid"):
            raise PlanError("Rejected review")
        HeldWorkflow.holds.append((execution.id, review))

    def on_processing(self):
        return self.invoke_workflow("held_fixture", self.input, managed=True)


def held_advance(request, inputs, checkpoint):
    if checkpoint.get("decision"):
        return Completed({"approved": checkpoint["decision"]})
    if checkpoint.get("drafted"):
        return AwaitReview({**checkpoint, "awaiting": True}, {"kind": inputs.get("kind", "story")})
    return {"drafted": True}


@pytest.fixture
def held_scheduler():
    HeldWorkflow.holds = []
    return Scheduler(TaskRegistry(HeldWorkflow, WorkflowTask))


def run_until_idle(worker):
    for _ in range(20):
        if not worker.tick():
            pending = Dispatch.objects.filter(delivered_at__isnull=True, available_at__gt=Now())
            if not pending.update(available_at=Now()):
                return
    pytest.fail("Worker did not reach idle")


def test_review_hold_parks_the_task_and_release_resumes_its_workflow_checkpoint(held_scheduler):
    schedule, task = schedule_task(held_scheduler, HeldWorkflow, {"kind": "story"})
    worker = Worker(held_scheduler, advance_workflow=held_advance)
    run_until_idle(worker)

    task.refresh_from_db()
    held = task.current_execution
    assert (task.state, task.hold_reason, task.blocked_reason) == (TaskState.WAITING, "human_review", "")
    assert held.state == ExecutionState.SUCCEEDED and held.result["outcome"] == "awaiting_review"
    assert task.checkpoint["workflowResume"] == {"drafted": True, "awaiting": True}
    assert HeldWorkflow.holds == [(held.id, {"kind": "story"})]
    assert held_scheduler.claim_next(schedule_id=schedule.id) is None
    assert held_scheduler.reap_one() is None
    with pytest.raises(StateConflict, match="review_pending"):
        held_scheduler.retry(schedule.id, task.id)
    with pytest.raises(StateConflict):
        held_scheduler.release_hold(schedule.id, task.id, execution_id=uuid4())

    # The domain records its decision in the resume checkpoint before releasing.
    Task.objects.filter(pk=task.id).update(
        checkpoint={**task.checkpoint, "workflowResume": {**task.checkpoint["workflowResume"], "decision": "yes"}},
    )
    held_scheduler.release_hold(schedule.id, task.id, execution_id=held.id)
    task.refresh_from_db()
    assert task.hold_reason == "" and task.attempt_count == 0
    with pytest.raises(StateConflict):
        held_scheduler.release_hold(schedule.id, task.id, execution_id=held.id)
    run_until_idle(worker)

    task.refresh_from_db()
    assert task.state == TaskState.COMPLETED and task.output == {"approved": "yes"}
    assert task.executions.count() == 2 and task.current_execution_id != held.id


def test_paused_project_keeps_a_released_task_waiting_until_resume(held_scheduler):
    schedule, task = schedule_task(held_scheduler, HeldWorkflow)
    worker = Worker(held_scheduler, advance_workflow=held_advance)
    run_until_idle(worker)
    task.refresh_from_db()
    held_scheduler.set_enabled(schedule.id, False)
    held_scheduler.release_hold(schedule.id, task.id, execution_id=task.current_execution_id)
    assert held_scheduler.claim_next(schedule_id=schedule.id) is None
    held_scheduler.set_enabled(schedule.id, True)
    assert held_scheduler.claim_next(schedule_id=schedule.id) is not None


@pytest.mark.parametrize("problem", ["handler", "provider", "no_handler"])
def test_invalid_review_hold_blocks_without_parking(held_scheduler, problem):
    task_class = WorkflowTask if problem == "no_handler" else HeldWorkflow
    schedule, task = schedule_task(held_scheduler, task_class, {"name": "x", "invalid": problem == "handler"})
    execution = held_scheduler.claim_next(schedule_id=schedule.id)
    local = held_scheduler.lease_dispatch([DispatchKind.LOCAL], duration=timedelta(seconds=30))
    held_scheduler.submit_local(execution.id, local.lease_id, InvokeWorkflow("held_fixture", {}, True))
    managed = held_scheduler.lease_dispatch([DispatchKind.MANAGED], duration=timedelta(seconds=30))
    assert held_scheduler.begin_managed_workflow(managed)
    if problem == "provider":
        assert held_scheduler.reserve_provider_request(execution.id)
    outcome = AwaitReview({"step": 1}, {"invalid": problem == "handler"})
    assert held_scheduler.submit_workflow_hold(execution.id, outcome, managed_lease=uuid4()) == "not_accepted"
    assert held_scheduler.submit_workflow_hold(execution.id, outcome, managed_lease=managed.lease_id) == "applied"

    task.refresh_from_db()
    assert task.hold_reason == "" and "workflowResume" not in task.checkpoint
    expected = PROVIDER_CHECK if problem == "provider" else INVALID_WORKFLOW_RESULT
    assert (task.state, task.blocked_reason) == (TaskState.WAITING, expected)
    assert HeldWorkflow.holds == []
    assert held_scheduler.submit_workflow_hold(execution.id, outcome, managed_lease=managed.lease_id) == "already_processed"


def test_a_reservation_after_settlement_blocks_the_hold(held_scheduler):
    schedule, task = schedule_task(held_scheduler, HeldWorkflow)
    execution = held_scheduler.claim_next(schedule_id=schedule.id)
    local = held_scheduler.lease_dispatch([DispatchKind.LOCAL], duration=timedelta(seconds=30))
    held_scheduler.submit_local(execution.id, local.lease_id, InvokeWorkflow("held_fixture", {}, True))
    managed = held_scheduler.lease_dispatch([DispatchKind.MANAGED], duration=timedelta(seconds=30))
    assert held_scheduler.begin_managed_workflow(managed)
    assert held_scheduler.reserve_provider_request(execution.id)
    held_scheduler.settle_provider_requests(execution.id, jobs={})
    # A second request is authorized after settling, so the earlier settlement no longer covers it.
    assert held_scheduler.reserve_provider_request(execution.id)
    outcome = AwaitReview({"step": 1}, {"kind": "story"})
    assert held_scheduler.submit_workflow_hold(execution.id, outcome, managed_lease=managed.lease_id) == "applied"
    task.refresh_from_db()
    assert (task.hold_reason, task.blocked_reason) == ("", PROVIDER_CHECK)
    assert HeldWorkflow.holds == []


def managed_hold_setup(held_scheduler):
    schedule, task = schedule_task(held_scheduler, HeldWorkflow)
    execution = held_scheduler.claim_next(schedule_id=schedule.id)
    local = held_scheduler.lease_dispatch([DispatchKind.LOCAL], duration=timedelta(seconds=30))
    held_scheduler.submit_local(execution.id, local.lease_id, InvokeWorkflow("held_fixture", {}, True))
    managed = held_scheduler.lease_dispatch([DispatchKind.MANAGED], duration=timedelta(seconds=30))
    assert held_scheduler.begin_managed_workflow(managed)
    return schedule, task, execution, managed


def test_a_hold_after_the_deadline_expires_instead(held_scheduler):
    _, task, execution, managed = managed_hold_setup(held_scheduler)
    Execution.objects.filter(pk=execution.id).update(deadline_at=Now())
    outcome = AwaitReview({"step": 1}, {"kind": "story"})
    assert held_scheduler.submit_workflow_hold(execution.id, outcome, managed_lease=managed.lease_id) == "expired"
    task.refresh_from_db()
    assert task.state == TaskState.TIMED_OUT and task.hold_reason == "" and HeldWorkflow.holds == []


def test_a_hold_with_an_expired_lease_is_not_accepted(held_scheduler):
    _, task, execution, managed = managed_hold_setup(held_scheduler)
    Dispatch.objects.filter(pk=managed.pk).update(lease_until=Now())
    outcome = AwaitReview({"step": 1}, {"kind": "story"})
    assert held_scheduler.submit_workflow_hold(execution.id, outcome, managed_lease=managed.lease_id) == "not_accepted"
    task.refresh_from_db()
    assert task.state == TaskState.RUNNING and task.hold_reason == ""


def test_a_late_result_after_a_hold_is_already_processed(held_scheduler):
    _, task, execution, managed = managed_hold_setup(held_scheduler)
    outcome = AwaitReview({"step": 1}, {"kind": "story"})
    assert held_scheduler.submit_workflow_hold(execution.id, outcome, managed_lease=managed.lease_id) == "applied"
    late = held_scheduler.submit_workflow_result(execution.id, Completed({"late": True}), managed_lease=managed.lease_id)
    assert late == "already_processed"
    task.refresh_from_db()
    assert task.state == TaskState.WAITING and task.hold_reason == "human_review" and task.output is None


def test_a_manual_retry_after_a_resumed_failure_continues_from_the_hold(held_scheduler):
    schedule, task = schedule_task(held_scheduler, HeldWorkflow)
    resumed = []

    def advance(request, inputs, checkpoint):
        if checkpoint.get("awaiting"):
            resumed.append(dict(checkpoint))
            return Failed("provider_down")
        return held_advance(request, inputs, checkpoint)

    worker = Worker(held_scheduler, advance_workflow=advance)
    run_until_idle(worker)
    task.refresh_from_db()
    held_scheduler.release_hold(schedule.id, task.id, execution_id=task.current_execution_id)
    run_until_idle(worker)
    task.refresh_from_db()
    assert task.blocked_reason == "provider_down" and len(resumed) == 1

    held_scheduler.retry(schedule.id, task.id)
    run_until_idle(worker)
    task.refresh_from_db()
    # Both executions after the hold start from the saved checkpoint instead of drafting again.
    assert resumed == [{"drafted": True, "awaiting": True}] * 2
    assert task.checkpoint["workflowResume"] == {"drafted": True, "awaiting": True}


def persist_checkpoint(held_scheduler, managed, checkpoint):
    """A workflow step finishes: its checkpoint, and the provider requests known then, are persisted."""
    held_scheduler.continue_managed_workflow(managed, checkpoint)
    Dispatch.objects.filter(pk=managed.pk).update(available_at=Now())
    again = held_scheduler.lease_dispatch([DispatchKind.MANAGED], duration=timedelta(seconds=30))
    assert again.pk == managed.pk and held_scheduler.begin_managed_workflow(again)
    return again


HOLD = AwaitReview({"step": 1}, {"kind": "story"})


def test_a_hold_settles_exactly_the_requests_known_at_its_last_checkpoint(held_scheduler):
    _, task, execution, managed = managed_hold_setup(held_scheduler)
    assert held_scheduler.reserve_provider_request(execution.id)
    managed = persist_checkpoint(held_scheduler, managed, {"generated": True})
    assert held_scheduler.submit_workflow_hold(execution.id, HOLD, managed_lease=managed.lease_id) == "applied"
    task.refresh_from_db()
    execution.refresh_from_db()
    assert task.hold_reason == "human_review" and execution.provider_jobs_checked_at is not None


@pytest.mark.parametrize("settled_elsewhere", [False, True])
def test_a_request_reserved_after_the_last_checkpoint_fails_the_hold_for_a_provider_check(
    held_scheduler, settled_elsewhere,
):
    _, task, execution, managed = managed_hold_setup(held_scheduler)
    assert held_scheduler.reserve_provider_request(execution.id)
    managed = persist_checkpoint(held_scheduler, managed, {"generated": True})
    assert held_scheduler.reserve_provider_request(execution.id)
    if settled_elsewhere:
        # Even a settlement recorded by another path cannot vouch for a request the workflow never saw.
        held_scheduler.settle_provider_requests(execution.id, jobs={})
    assert held_scheduler.submit_workflow_hold(execution.id, HOLD, managed_lease=managed.lease_id) == "applied"
    task.refresh_from_db()
    execution.refresh_from_db()
    assert (task.hold_reason, task.blocked_reason) == ("", PROVIDER_CHECK)
    assert execution.state == ExecutionState.FAILED and execution.result["error_code"] == "review_hold_unsettled"
    assert execution.provider_jobs_checked_at is None
    assert Dispatch.objects.get(pk=managed.pk).delivered_at is not None
    assert HeldWorkflow.holds == []


def test_a_retried_step_keeps_the_snapshot_of_its_last_checkpoint(held_scheduler):
    _, task, execution, managed = managed_hold_setup(held_scheduler)
    managed = persist_checkpoint(held_scheduler, managed, {"generated": True})
    assert held_scheduler.reserve_provider_request(execution.id)
    # A retryable delivery failure re-saves the same checkpoint; it must not adopt the new reservation.
    held_scheduler.continue_managed_workflow(managed, {"generated": True}, retry=True)
    Dispatch.objects.filter(pk=managed.pk).update(available_at=Now())
    again = held_scheduler.lease_dispatch([DispatchKind.MANAGED], duration=timedelta(seconds=30))
    assert held_scheduler.begin_managed_workflow(again)
    assert held_scheduler.submit_workflow_hold(execution.id, HOLD, managed_lease=again.lease_id) == "applied"
    task.refresh_from_db()
    assert (task.hold_reason, task.blocked_reason) == ("", PROVIDER_CHECK)


def test_a_stale_worker_cannot_end_the_execution_of_the_new_lease_holder(held_scheduler):
    _, task, execution, stale = managed_hold_setup(held_scheduler)
    assert held_scheduler.reserve_provider_request(execution.id)
    # The first worker stalls past its lease; another worker takes the same dispatch over.
    Dispatch.objects.filter(pk=stale.pk).update(lease_until=Now())
    current = held_scheduler.lease_dispatch([DispatchKind.MANAGED], duration=timedelta(seconds=30))
    assert current.pk == stale.pk and current.lease_id != stale.lease_id
    assert held_scheduler.begin_managed_workflow(current)

    assert held_scheduler.submit_workflow_hold(execution.id, HOLD, managed_lease=stale.lease_id) == "not_accepted"
    task.refresh_from_db()
    execution.refresh_from_db()
    current.refresh_from_db()
    # Nothing changed for the worker that holds the lease now.
    assert execution.state == ExecutionState.ACCEPTED and execution.provider_jobs_checked_at is None
    assert current.delivered_at is None and current.lease_until is not None
    assert task.blocked_reason == "" and HeldWorkflow.holds == []


def test_a_reservation_after_the_hold_decision_survives_a_lease_expiry_and_redelivery(held_scheduler, monkeypatch):
    from production import human_review_workflow
    from production.models import HumanReview

    schedule, task = schedule_task(held_scheduler, HeldWorkflow)
    raced = []

    def advance(request, inputs, checkpoint):
        if not checkpoint.get("drafted"):
            return {"drafted": True}
        outcome = human_review_workflow.hold(request.execution_id, checkpoint, "series_story",
                                             subject={}, context={}, round=1)
        if not raced:
            # A request is reserved after the workflow decided to hold, and the lease runs out before it reports.
            raced.append(held_scheduler.reserve_provider_request(request.execution_id))
            Dispatch.objects.filter(execution_id=request.execution_id, kind=DispatchKind.MANAGED).update(
                lease_until=Now())
        return outcome

    run_until_idle(Worker(held_scheduler, advance_workflow=advance))
    task.refresh_from_db()
    execution = task.current_execution
    assert raced == [True]
    # The redelivered step compared against the persisted snapshot, not a fresh read: no person is asked.
    assert task.hold_reason == "" and not HumanReview.objects.exists() and HeldWorkflow.holds == []
    assert (task.blocked_reason, execution.result["error_code"]) == (PROVIDER_CHECK, "review_hold_unsettled")
    assert execution.provider_jobs_checked_at is None
