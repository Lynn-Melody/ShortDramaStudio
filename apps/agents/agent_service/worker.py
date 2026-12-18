"""Run fixed or HTTP model calls without holding a transaction over the network."""

import json
import logging
from time import monotonic

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from . import context, image_producer, output_validation, queue, video_producer
from .adapters import AdapterUnavailable, Evidence, adapter_for, validated_result
from .errors import AgentError
from .models import Attempt, RequestReceipt, Run, unresolved_attempts
from .platform import PlatformClient, PlatformUnavailable


log = logging.getLogger(__name__)


class Inactive(Exception):
    pass


class PredecessorReopened(Exception):
    pass


class Worker:
    def __init__(self, platform=None, adapters=adapter_for):
        self.platform = platform or PlatformClient()
        self.adapters = adapters

    def tick(self):
        queue.expire_queue()
        self.register_jobs()
        if item := queue.claim():
            self.process(*item)
            return True
        return False

    def register_jobs(self):
        rows = Attempt.objects.filter(job_id__gt="", registered=False, registration_error="").select_related(
            "run__receipt",
        ).order_by("created_at")[:10]
        for row in rows:
            try:
                error = self.platform.register(row)
            except PlatformUnavailable:
                continue
            updates = {"registration_error": error} if error else {"registered": True}
            Attempt.objects.filter(pk=row.pk, job_id=row.job_id, registered=False, registration_error="").update(**updates)

    def process(self, run_id, generation):
        run = Run.objects.select_related("receipt__execution", "session").filter(pk=run_id).first()
        if run is None or not queue.owned(run, generation):
            return
        started = monotonic()
        queue_wait_ms = round((timezone.now() - run.created_at).total_seconds() * 1000) if generation == 1 else None
        try:
            self._process(run, generation)
        except (Run.DoesNotExist, Attempt.DoesNotExist):
            return
        except PlatformUnavailable:
            status = "reconciling" if run.attempts.filter(state__in=queue.UNSETTLED).exists() else "running"
            queue.defer(run.id, generation, status)
        except PredecessorReopened:
            status = "reconciling" if run.attempts.filter(state__in=queue.UNSETTLED).exists() else "queued"
            queue.defer(run.id, generation, status)
        except Inactive:
            self._inactive(run.id, generation)
        except context.ContextLimit:
            self._fail(run.id, generation, "context_limit", "Required model context exceeds the configured limit.")
        except AdapterUnavailable:
            if run.attempts.filter(state__in=queue.UNSETTLED).exists():
                queue.defer(run.id, generation, "reconciling")
            else:
                self._fail(run.id, generation, "model_unavailable", "The configured model connection is unavailable.")
        finally:
            log.info("agent_run project=%s task=%s execution=%s step=%s run=%s generation=%s queue_wait_ms=%s elapsed_ms=%s",
                     run.snapshot["scope"]["projectId"], run.snapshot["scope"]["taskId"], run.receipt.execution_id,
                     run.receipt.step_key, run.id, generation, queue_wait_ms, round((monotonic() - started) * 1000))

    def _process(self, run, generation):
        # Recover persisted answer evidence before assembling any new model input.
        answer = run.attempts.filter(phase="answer").first()
        if answer is not None and answer.state not in queue.UNSETTLED:
            self._settle_answer(run, generation, answer)
            return
        adapter = self.adapters(run.snapshot["model"])
        if answer is not None:
            answer = self._call(run, generation, adapter, "answer", existing=answer)
        else:
            payload, summary = context.plan(run)
            summary_attempt = run.attempts.filter(phase="summary").first()
            if summary_attempt is not None and summary_attempt.state in queue.UNSETTLED:
                summary_attempt = self._call(run, generation, adapter, "summary", existing=summary_attempt)
            elif summary_attempt is None and summary is not None:
                summary_attempt = self._call(run, generation, adapter, "summary", payload=summary["payload"],
                                             summary=summary)
            if summary_attempt is not None:
                if summary_attempt.state in queue.UNSETTLED:
                    queue.defer(run.id, generation, "reconciling")
                    return
                if summary is not None:
                    payload = context.with_summary(run, payload, summary, summary_attempt)
            role, version = run.snapshot["role"], run.snapshot["stepVersion"]
            if role == "image_reviewer" or (role, version) == ("image_producer", image_producer.CHECK_VERSION):
                payload = {**payload, "inputImages": self.platform.review_images(run)}
            elif role == "video_producer" and version in (video_producer.PLAN, video_producer.CHECK):
                payload = {**payload, **self.platform.production_media(run)}
            elif run.snapshot["inputRefs"] and "image" in run.snapshot["model"]["capabilities"] and (
                (run.snapshot["role"], run.snapshot["stepVersion"])
                in (
                    ("art_director", "art-asset-prompt-v1"),
                    ("storyboard_director", "shot-design-v1"),
                )
            ):
                payload = {**payload, "inputImages": self.platform.reference_images(run)}
            answer = self._call(run, generation, adapter, "answer", payload=payload)
        if answer is not None:
            self._settle_answer(run, generation, answer)

    def _settle_answer(self, run, generation, answer):
        if answer.state != "completed" or answer.response is not None or answer.raw_response is None:
            self._finish_answer(run, generation, answer)
            return
        phases = ("format_repair", "format_repair_2", "format_repair_3")
        repairs = {row.phase: row for row in run.attempts.filter(phase__in=phases)}
        if not repairs and not settings.AGENT_FORMAT_REPAIR:
            self._finish_answer(run, generation, answer)
            return
        schema_args = (run.snapshot["schema"], run.snapshot["role"], run.snapshot["stepVersion"])
        plan = output_validation.repair_plan(answer.raw_response, *schema_args)
        last = answer
        for number, phase in enumerate(phases, start=1):
            repair = repairs.get(phase)
            if repair is not None and repair.state not in queue.UNSETTLED:
                last = repair
                if last.state != "completed" or last.response is not None:
                    break
                continue
            payload = None
            if repair is None:
                if (number > settings.AGENT_FORMAT_REPAIR or plan is None
                        or run.attempts.filter(unresolved_attempts()).exists()):
                    break
                if last != answer and not output_validation.preserves_checks(plan, last.raw_response, *schema_args):
                    break
                _, detail = output_validation.assess(last.raw_response, *schema_args)
                payload = context.format_repair_payload(run, plan[0], detail)
                if payload is None:
                    break
            last = self._call(run, generation, self.adapters(run.snapshot["model"]), phase,
                              payload=payload, existing=repair, repair_plan=plan)
            if last.state != "completed" or last.response is not None:
                break
        self._finish_answer(run, generation, last)

    def _call(self, run, generation, adapter, phase, *, payload=None, summary=None, existing=None, repair_plan=None):
        remaining = (run.deadline - timezone.now()).total_seconds()
        if remaining <= 0 or run.receipt.execution.frozen:
            raise Inactive
        execution_id = run.receipt.execution_id
        try:
            granted = self.platform.context(
                execution_id, run.snapshot["scope"], timeout=min(4, remaining), reserve=existing is None,
            )
        except AgentError as exc:
            if exc.status_code != 404:
                raise
            raise Inactive from exc
        if not granted["active"] or granted["deadlineAt"] != run.deadline:
            raise Inactive
        manifest = context.manifest(run, payload, phase, summary) if existing is None else None
        attempt = queue.prepare_call(run.id, generation, execution_id, phase, manifest,
                                     existing=existing.pk if existing else None)
        if attempt is None:
            raise Inactive
        if existing is not None and attempt.state not in queue.UNSETTLED:
            return attempt
        deadline_at, predecessor_reopened = queue.call_authorization(run.id, generation) or (None, False)
        if predecessor_reopened:
            if existing is None:
                queue.cancel_unsent(attempt.pk, generation, retry=True)
            raise PredecessorReopened
        started = monotonic()
        remaining = (deadline_at - timezone.now()).total_seconds() if deadline_at else 0
        if remaining <= 0:
            if existing is None:
                queue.cancel_unsent(attempt.pk, generation)
            raise Inactive
        deadline = started + min(run.snapshot["model"]["timeoutSeconds"], remaining)
        wire_phase = "answer" if phase.startswith("format_repair") else phase
        evidence = (adapter.lookup(attempt.key, wire_phase, deadline) if existing is not None
                    else adapter.submit(attempt.key, wire_phase, payload, deadline))
        if evidence.state == "completed" and evidence.job_id:
            queue.store_evidence(attempt.pk, Evidence("submitted", evidence.job_id, usage=evidence.usage), None)
        value = None
        if evidence.state == "completed":
            if phase == "summary":
                value = validated_result(evidence, context.SUMMARY_SCHEMA)
            else:
                args = run.snapshot["schema"], run.snapshot["role"], run.snapshot["stepVersion"]
                value, _ = output_validation.assess(evidence.result, *args)
                if phase.startswith("format_repair") and not output_validation.preserves_checks(
                    repair_plan, evidence.result, *args,
                ):
                    value = None
        return queue.store_evidence(attempt.pk, evidence, value)

    @transaction.atomic
    def _finish_answer(self, run, generation, attempt):
        current = queue.locked_run(run.pk)
        if not queue.owned(current, generation):
            return
        if current.attempts.filter(unresolved_attempts()).exists():
            # Hold the workflow result until the platform knows its provider jobs.
            queue.defer(run.id, generation, "reconciling")
            return
        attempt = current.attempts.get(pk=attempt.pk)
        if attempt.state == "completed" and attempt.response is not None:
            result = {"schemaVersion": run.snapshot["stepVersion"], "data": attempt.response}
            reply = attempt.response.get("reply")
            if not isinstance(reply, str):
                reply = json.dumps(attempt.response, ensure_ascii=False, indent=2)
            queue.finish(current, "succeeded", result=result, reply=reply)
        elif attempt.state == "completed":
            _, detail = output_validation.assess(attempt.raw_response, run.snapshot["schema"], run.snapshot["role"],
                                                 run.snapshot["stepVersion"])
            error = queue.problem("invalid_model_output", detail or "格式修正改变了原回答的内容。")
            queue.finish(current, "failed", error=error)
        else:
            error = queue.problem("provider_rejected", "The model provider did not produce a result.")
            queue.finish(current, "failed", error=error)

    @staticmethod
    @transaction.atomic
    def _inactive(run_id, generation):
        run = queue.locked_run(run_id)
        if queue.owned(run, generation):
            if run.attempts.filter(state__in=queue.UNSETTLED).exists():
                queue.defer(run_id, generation, "reconciling")
            else:
                queue.expired(run)

    @staticmethod
    @transaction.atomic
    def _fail(run_id, generation, code, detail):
        run = queue.locked_run(run_id)
        if queue.owned(run, generation):
            queue.finish(run, "failed", error=queue.problem(code, detail))


def expire_receipts():
    RequestReceipt.objects.filter(deleted_at__isnull=False, expires_at__lte=timezone.now()).delete()
