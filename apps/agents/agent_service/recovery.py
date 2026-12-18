"""Revalidate completed answers on an authorized retry without reopening the failed run."""

import json

from .models import Attempt, Run, unresolved_attempts
from .output_validation import assess


def validation(raw, snapshot):
    return assess(raw, snapshot["schema"], snapshot["role"], snapshot["stepVersion"])


def answer_attempt(run):
    # A failed correction may have changed content. Only revalidate the original answer.
    return run.attempts.filter(phase="answer").first()


def settled(attempt):
    return bool(attempt and attempt.state == "completed" and attempt.job_id and attempt.registered
                and not attempt.registration_error and not attempt.conflicting_job_ids)


def _matches(snapshot, source, turns):
    original = source.snapshot
    # A JSON fingerprint distinguishes booleans, numbers and strings even when Python equality does not.
    original = {key: value for key, value in original.items() if key != "recoveredFrom"}
    if original.get("preserveTurns") and turns:
        # Only remap the workflow's leading, structured turn reference. The rest
        # of the prompt (including numbers in user content) must match verbatim.
        field = {"revise": "draftTurn", "art-revise": "draftTurn", "recheck": "reviewTurn"}.get(
            source.receipt.step_key.split(".")[-1],
        )
        if not field or len(original["preserveTurns"]) != 1:
            return False
        old = original["preserveTurns"][0]
        new = turns.get(old)
        instruction, _, context = original["prompt"].partition("\n")
        start = '{"' + field + '":'
        tail = context.removeprefix(start + str(old))
        if new is None or tail == context or not tail.startswith(","):
            return False
        original.update(prompt=instruction + "\n" + start + str(new) + tail, preserveTurns=[new])
    return json.dumps(snapshot, sort_keys=True) == json.dumps(original, sort_keys=True)


def reusable(session, fence, step, snapshot):
    """Replay the unchanged prefix of the last frozen execution up to its failed Agent step."""
    # Never cache a media submission, review of a candidate upload or a business rejection.
    if snapshot["role"] not in {"screenwriter", "script_reviewer", "director", "art_director",
                                "image_prompt_reviewer", "storyboard_director"}:
        return None
    if not (step.startswith(("series-plan.", "episode-script.", "episode-breakdown.", "asset-prompt.0."))
            or step == "shot-design.0"):
        return None
    previous = Run.objects.filter(
        receipt__execution__project_id=fence.project_id, receipt__execution__task_id=fence.task_id,
        receipt__execution__caller=fence.caller,
    ).exclude(receipt__execution=fence).order_by("-created_at", "-id").values_list(
        "receipt__execution_id", "receipt__execution__frozen",
    ).first()
    if previous is None or not previous[1]:
        return None
    rows = list(Run.objects.filter(receipt__execution_id=previous[0]).select_related(
        "receipt__execution",
    ).select_for_update(of=("self",)).order_by("created_at", "id"))
    if not rows or not rows[-1].receipt.execution.frozen or rows[-1].status != "failed":
        return None
    if any(row.status != "succeeded" for row in rows[:-1]):
        return None
    if any(row.receipt.deleted_at or row.lease_until or not row.finished_at for row in rows):
        return None
    if Attempt.objects.filter(run__in=rows).filter(unresolved_attempts()).exists():
        return None
    # A changed preceding step invalidates every later result, even if its own prompt happens to match.
    prefix = list(Run.objects.filter(receipt__execution=fence).order_by("created_at", "id")
                  .values_list("snapshot__recoveredFrom", "turn_no", "status"))
    if len(prefix) >= len(rows) or any(
        recovered != str(row.id) or status != "succeeded"
        for row, (recovered, _, status) in zip(rows, prefix)
    ):
        return None
    source = rows[len(prefix)]
    turns = {row.turn_no: turn for row, (_, turn, _) in zip(rows, prefix) if row.session_id == session.id}
    if source.receipt.step_key != step or source.session_id != session.id or not _matches(snapshot, source, turns):
        return None
    if source.status == "succeeded":
        if not source.result or source.result.get("schemaVersion") != snapshot["stepVersion"]:
            return None
        raw = source.result.get("data")
    elif source == rows[-1] and (source.error or {}).get("code") == "invalid_model_output":
        attempt = answer_attempt(source)
        if not settled(attempt):
            return None
        raw = attempt.raw_response
    else:
        return None
    value, _ = validation(raw, snapshot)
    if value is not None:
        return str(source.id), value
    return None
