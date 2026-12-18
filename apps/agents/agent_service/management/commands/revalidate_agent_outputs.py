"""Import an existing gateway response, never submit or change an ended run."""

from time import monotonic
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from agent_service.adapters import AdapterUnavailable, adapter_for
from agent_service.models import Run, unresolved_attempts
from agent_service.recovery import answer_attempt, settled, validation
from agent_service.output_validation import safe_evidence


def failed_answer(execution_id, project_id, *, lock=False):
    runs = Run.objects.filter(
        receipt__execution_id=execution_id, receipt__execution__project_id=project_id,
        receipt__execution__caller="workflow", receipt__deleted_at__isnull=True,
    ).order_by("-created_at", "-id")
    if lock:
        runs = runs.select_for_update(of=("self",))
    run = runs.select_related("receipt__execution").first()
    if (not run or not run.receipt.execution.frozen or run.lease_until or not run.finished_at
            or run.status != "failed" or (run.error or {}).get("code") != "invalid_model_output"
            or run.attempts.filter(unresolved_attempts()).exists()):
        raise CommandError(f"{execution_id}: expected a frozen invalid-output run with settled attempts")
    attempt = answer_attempt(run)
    if not settled(attempt):
        raise CommandError(f"{execution_id}: unconfirmed provider job")
    return run, attempt


def get_raw(run, attempt):
    if attempt.raw_response is not None:
        return attempt.raw_response
    model = run.snapshot["model"]
    if model.get("adapter") != "http" or not model.get("lookup"):
        raise CommandError("This model cannot look up a previous job.")
    try:
        evidence = adapter_for(model).lookup(attempt.key, "answer", monotonic() + 10)
    except AdapterUnavailable as exc:
        raise CommandError("Gateway unavailable") from exc
    if evidence.state != "completed" or evidence.job_id != attempt.job_id or not isinstance(evidence.result, dict):
        raise CommandError(f"{attempt.key}: no matching completed response")
    return safe_evidence(evidence.result)


class Command(BaseCommand):
    help = "Revalidate frozen Agent results via lookup only. Default is a read-only preview."

    def add_arguments(self, parser):
        parser.add_argument("--project", type=UUID, required=True)
        parser.add_argument("--execution", type=UUID, required=True, action="append")
        parser.add_argument("--apply", action="store_true")

    def handle(self, *args, **options):
        project = options["project"]
        candidates = {}
        for eid in sorted(set(options["execution"])):
            run, attempt = failed_answer(eid, project)
            raw = get_raw(run, attempt)
            value, detail = validation(raw, run.snapshot)
            if value is None:
                raise CommandError(f"{eid}: {detail}")
            candidates[eid] = (attempt.key, attempt.job_id, raw)
            self.stdout.write(f"{eid}: validated {run.snapshot['stepVersion']} from {attempt.phase}")
        if options["apply"]:
            # Provider reads happen outside the transaction. Recheck identity under the run lock.
            with transaction.atomic():
                for eid, (key, job, raw) in candidates.items():
                    run, attempt = failed_answer(eid, project, lock=True)
                    if (attempt.key != key or attempt.job_id != job
                            or attempt.raw_response is not None and attempt.raw_response != raw):
                        raise CommandError(f"{eid}: evidence changed")
                    if attempt.raw_response is None:
                        attempt.raw_response = raw
                        attempt.save(update_fields=["raw_response"])
        self.stdout.write(f"{'staged' if options['apply'] else 'preview'}: {len(candidates)}")
