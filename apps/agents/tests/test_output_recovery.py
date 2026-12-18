import json
from copy import deepcopy

import pytest
from django.utils import timezone

from agent_service import context
from agent_service.adapters import Evidence
from agent_service.models import Run
from agent_service.output_schemas import (
    ART_ASSET_PROMPT, ROLE_VERSIONS, SCRIPT_REVISION_WITH_HANDOFF, TEXT, items, record,
)
from agent_service.output_validation import assess, repair_plan, safe_evidence
from agent_service.worker import Worker
from test_agent_runtime import activate, harness, post_run, request


ROLE = "art_director"
VERSION = "art-asset-prompt-v1"
VIEW = {"view": "front", "prompt": "正面", "baseView": "none", "checks": ["颜色"]}
RESULT = {"views": [VIEW]}
WRAPPED = {"views": VIEW}


def test_optional_null_and_raw_evidence_are_distinct():
    raw = {"views": [{**VIEW, "referenceVersionId": None}]}
    assert assess(raw, ART_ASSET_PROMPT, ROLE, VERSION) == (RESULT, "")
    assert "referenceVersionId" in raw["views"][0]
    schema = deepcopy(ART_ASSET_PROMPT)
    schema["properties"]["views"]["items"]["required"].append("referenceVersionId")
    assert assess(raw, schema, ROLE, VERSION)[0] is None
    for invalid in ("wrong-private-identifier", 42):
        raw["views"][0]["referenceVersionId"] = invalid
        value, detail = assess(raw, ART_ASSET_PROMPT, ROLE, VERSION)
        assert value is None and "$.views[0].referenceVersionId" in detail
        assert str(invalid) not in detail
        assert repair_plan(raw, ART_ASSET_PROMPT, ROLE, VERSION) is None


@pytest.mark.parametrize("wrapped", [WRAPPED, {"data": RESULT}, json.dumps(RESULT), [RESULT],
                                     {"views": [{**VIEW, "checks": "颜色"}]}])
def test_local_repairs_preserve_fields_and_reject_media_roles(wrapped):
    assert assess(wrapped, ART_ASSET_PROMPT, ROLE, VERSION) == (RESULT, "")
    assert assess(wrapped, ART_ASSET_PROMPT, "video_producer", VERSION)[0] is None


def test_numeric_format_and_unknown_fields():
    schema = {"type": "object", "properties": {"count": {"type": "integer"}}, "additionalProperties": False}
    assert assess({"count": "123"}, schema, ROLE, VERSION)[0] == {"count": 123}
    assert assess({"count": "0123"}, schema, ROLE, VERSION)[0] is None
    value, detail = assess({"private-content": "private-value"}, schema, ROLE, VERSION)
    assert value is None and "private" not in detail
    assert repair_plan({"private-content": "private-value"}, schema, ROLE, VERSION) is None


REVIEW_ISSUE = {"view": "prop", "evidence": "碎片朝向不符", "location": "杯体右前方",
                "acceptance": "调整最大碎片朝向", "criterion": "最大片尖端指向玄关柜"}


def test_a_misspelled_field_with_one_close_contract_match_is_renamed():
    schema = ROLE_VERSIONS["image_reviewer"]["global-image-review-v2"]
    issue = {key: value for key, value in REVIEW_ISSUE.items() if key != "acceptance"}
    raw = {"decision": "revise", "issues": [{**issue, "acceptage": REVIEW_ISSUE["acceptance"]}]}
    expected = {"decision": "revise", "issues": [REVIEW_ISSUE]}
    assert assess(raw, schema, "image_reviewer", "global-image-review-v2") == (expected, "")
    assert "acceptage" in raw["issues"][0]
    # Producers keep strict validation, and unrelated or ambiguous names are never guessed.
    assert assess(raw, schema, "video_producer", "global-image-review-v2")[0] is None
    unrelated = {"decision": "revise", "issues": [{**issue, "proposal": REVIEW_ISSUE["acceptance"]}]}
    assert assess(unrelated, schema, "image_reviewer", "global-image-review-v2")[0] is None
    duplicate = {"decision": "revise", "issues": [{**REVIEW_ISSUE, "acceptage": "另一条"}]}
    assert assess(duplicate, schema, "image_reviewer", "global-image-review-v2")[0] is None
    assert assess({"decision": "pass", "issues": []}, schema, "image_reviewer", "global-image-review-v2")[0] == {
        "decision": "pass", "issues": [],
    }


@pytest.mark.parametrize(("wrong", "right"), [
    ("allocation", "location"),  # a different word that merely contains the field name
    ("nonacceptance", "acceptance"),  # the opposite meaning
    ("locationId", "location"),  # an identifier, not the location text
])
def test_words_that_only_resemble_a_field_are_not_renamed(wrong, right):
    schema = ROLE_VERSIONS["image_reviewer"]["global-image-review-v2"]
    issue = {**{key: value for key, value in REVIEW_ISSUE.items() if key != right}, wrong: REVIEW_ISSUE[right]}
    assert assess({"decision": "revise", "issues": [issue]}, schema, "image_reviewer", "global-image-review-v2")[0] is None


@pytest.mark.parametrize("wrong", ["estimatedDurationS", "estimatedDuration", "estimatedDurationSec"])
def test_a_rename_never_adds_drops_or_changes_a_unit(wrong):
    # 5 seconds must not become 5 milliseconds: the unit is meaning a value cannot show.
    schema = record(estimatedDurationMs=TEXT, sourceOutMs=TEXT)
    assert assess({wrong: "5", "sourceOutMs": "1"}, schema, "director", "test-v1")[0] is None
    # Only the letter case of the same unit differs, so the value keeps its meaning and is corrected.
    assert assess({"estimatedDurationMs": "5", "sourceOutMS": "1"}, schema, "director", "test-v1") == (
        {"estimatedDurationMs": "5", "sourceOutMs": "1"}, "",
    )
    # A misspelling that keeps the unit is still corrected.
    assert assess({"estimatedDuratonMs": "5", "sourceOutMs": "1"}, schema, "director", "test-v1") == (
        {"estimatedDurationMs": "5", "sourceOutMs": "1"}, "",
    )


DIRECTOR = ("director", "episode-breakdown-v4")
SHOT = {"sceneId": "store", "description": "店内", "estimatedDurationMs": 5000, "assetKeys": ["store"],
        "dialogue": [], "sound": [], "transition": "cut", "sourceParagraphs": [1]}


def director_output(**shot):
    return {"shots": [{**SHOT, **shot}], "assets": []}


@pytest.mark.parametrize("wrong", ["estimatedDurationS", "estimatedDuration", "estimatedDurationSec", "estimatedDurationMS"])
def test_the_director_contract_never_turns_another_unit_into_milliseconds(wrong):
    schema = ROLE_VERSIONS[DIRECTOR[0]][DIRECTOR[1]]
    shot = {key: value for key, value in SHOT.items() if key != "estimatedDurationMs"}
    raw = {"shots": [{**shot, wrong: 5}], "assets": []}
    if wrong == "estimatedDurationMS":
        # Only the letter case of the same unit differs, so the value keeps its meaning and is corrected.
        assert assess(raw, schema, *DIRECTOR) == (director_output(estimatedDurationMs=5), "")
    else:
        assert assess(raw, schema, *DIRECTOR)[0] is None
    misspelt = {"shots": [{**shot, "estimatedDuratonMs": 5}], "assets": []}
    assert assess(misspelt, schema, *DIRECTOR) == (director_output(estimatedDurationMs=5), "")


@pytest.mark.parametrize("wrong", ["locationID", "locationid", "locationIds", "locationIDs"])
def test_an_identifier_never_becomes_the_text_it_identifies(wrong):
    schema = ROLE_VERSIONS["image_reviewer"]["global-image-review-v2"]
    issue = {**{key: value for key, value in REVIEW_ISSUE.items() if key != "location"}, wrong: "loc-42"}
    assert assess({"decision": "revise", "issues": [issue]}, schema, "image_reviewer", "global-image-review-v2")[0] is None


def test_field_names_are_matched_within_their_own_object():
    asset = record(assetKey=TEXT, title=TEXT)
    schema = record(assets=items(asset), episode=record(assetKeys=items(TEXT), summary=TEXT))
    # assetKeys is valid in another object, but the asset object only declares assetKey.
    raw = {"assets": [{"assetKeys": "door", "title": "门"}], "episode": {"assetKeys": ["door"], "summary": "门外"}}
    expected = {"assets": [{"assetKey": "door", "title": "门"}], "episode": {"assetKeys": ["door"], "summary": "门外"}}
    assert assess(raw, schema, "director", "test-v1") == (expected, "")
    # Two misspellings competing for the same field, or one spelling close to two fields, stay invalid.
    competing = {"assets": [{"assetKy": "door", "assetKe": "door", "title": "门"}], "episode": expected["episode"]}
    assert assess(competing, schema, "director", "test-v1")[0] is None
    close_to_two = record(caption=TEXT, captain=TEXT, other=TEXT)
    assert assess({"captan": "x", "other": "y"}, close_to_two, "director", "test-v1")[0] is None


def test_a_discriminated_branch_supplies_the_only_candidates():
    schema = {"type": "object", "oneOf": [
        record(action={"const": "create"}, assetKey=TEXT),
        record(action={"const": "update"}, assetKeys=items(TEXT, 1)),
    ]}
    # action selects the create branch, so the update branch's assetKeys does not hide the misspelling.
    assert assess({"action": "create", "assetKeys": "door"}, schema, "director", "test-v1")[0] == {
        "action": "create", "assetKey": "door",
    }
    assert assess({"action": "update", "assetKeys": ["door"]}, schema, "director", "test-v1")[0] == {
        "action": "update", "assetKeys": ["door"],
    }


def test_referenced_definitions_guide_the_rename():
    schema = {"$defs": {"issue": record(evidence=TEXT, severity=TEXT)},
              "type": "object", "additionalProperties": False, "required": ["issues"],
              "properties": {"issues": items({"$ref": "#/$defs/issue"})}}
    raw = {"issues": [{"evidance": "门缝透光", "severity": "minor"}]}
    assert assess(raw, schema, "script_reviewer", "test-v1")[0] == {
        "issues": [{"evidence": "门缝透光", "severity": "minor"}],
    }


def spawn_run(harness):
    platform, manage, runner = harness
    data = post_run(runner, request(activate(manage, ROLE), platform, role=ROLE, stepVersion=VERSION))
    return Run.objects.get(pk=data["id"])


class Provider:
    def __init__(self, results):
        self.results = iter(results)
        self.submissions = []

    def submit(self, key, phase, payload, deadline):
        assert phase == "answer"
        self.submissions.append(key)
        if len(self.submissions) > 1:
            assert payload["fixedInput"]["previousAnswer"] == BAD.result
            assert payload["inputRefs"] == [] and payload["history"] == []
            assert "inputImages" not in payload
        return next(self.results)


CLAUSES = ["红" * 160 + "。", "蓝" * 160 + "。"]
BAD = Evidence("completed", result={"views": [{**VIEW, "checks": ["".join(CLAUSES)]}]})
GOOD = Evidence("completed", result={"views": [{**VIEW, "checks": CLAUSES}]})


@pytest.mark.parametrize(("limit", "responses", "status", "count"), [
    (0, [BAD], "failed", 1),
    (1, [BAD, BAD], "failed", 2),
    (1, [BAD, GOOD], "succeeded", 2),
    (3, [BAD, BAD, BAD, GOOD], "succeeded", 4),
    (3, [BAD] * 4, "failed", 4),
    (3, [BAD, Evidence("completed", result={"data": GOOD.result})], "succeeded", 2),
    (3, [BAD, Evidence("completed", result={"views": [{**VIEW, "prompt": "改写", "checks": CLAUSES}]})], "failed", 2),
])
def test_format_repair_limits_and_content_guard(harness, settings, limit, responses, status, count):
    settings.AGENT_FORMAT_REPAIR = limit
    run = spawn_run(harness)
    provider = Provider(responses)
    assert Worker(adapters=lambda model: provider).tick()
    run.refresh_from_db()
    assert run.status == status
    assert run.attempts.count() == len(set(provider.submissions)) == count
    assert list(run.attempts.order_by("created_at").values_list("phase", flat=True)) == [
        "answer", "format_repair", "format_repair_2", "format_repair_3",
    ][:count]
    assert run.attempts.get(phase="answer").raw_response == BAD.result
    if status == "succeeded":
        assert run.result["data"] == GOOD.result
    else:
        assert run.error["code"] == "invalid_model_output"


def test_pending_repair_is_looked_up_after_restart_and_registered(harness, settings):
    settings.AGENT_FORMAT_REPAIR = 3
    run = spawn_run(harness)
    provider = Provider([BAD, Evidence("submitted", "mock-repair-job")])
    Worker(adapters=lambda model: provider).tick()
    repair = run.attempts.get(phase="format_repair")
    assert repair.job_id == "mock-repair-job" and repair.state == "submitted"
    run.refresh_from_db()
    assert run.status == "reconciling"
    queried = []

    class Restarted:
        def lookup(self, key, phase, deadline):
            queried.append((key, phase))
            return Evidence("completed", repair.job_id, result=GOOD.result)

    settings.AGENT_FORMAT_REPAIR = 0
    Run.objects.filter(pk=run.pk).update(next_action_at=timezone.now())
    Worker(adapters=lambda model: Restarted()).tick()
    run.refresh_from_db()
    repair.refresh_from_db()
    assert run.status == "succeeded" and repair.registered
    assert queried == [(repair.key, "answer")]
    assert repair.key != run.attempts.get(phase="answer").key
    assert run.attempts.count() == 2


def test_credentials_filtered_and_budget_checked_before_repair(harness, settings, monkeypatch):
    settings.AGENT_FORMAT_REPAIR = 1
    run = spawn_run(harness)
    first = Evidence("completed", result={"views": [{**BAD.result["views"][0], "prompt": "Bearer secret-token"}]})
    provider = Provider([first])
    monkeypatch.setattr(context, "format_repair_payload", lambda *args: None)
    Worker(adapters=lambda model: provider).tick()
    run.refresh_from_db()
    assert run.status == "failed" and len(provider.submissions) == 1
    assert run.attempts.get().raw_response["views"][0]["prompt"] == "Bearer [redacted]"
    assert "secret-token" not in str(run.error)


def test_registration_precedes_any_repair_and_rejection_stops_it(harness, settings):
    settings.AGENT_FORMAT_REPAIR = 3
    run = spawn_run(harness)
    provider = Provider([Evidence("completed", "answer-job", result=BAD.result), Evidence("rejected")])
    worker = Worker(adapters=lambda model: provider)
    assert worker.tick()
    run.refresh_from_db()
    assert run.status == "reconciling" and run.attempts.count() == 1
    Run.objects.filter(pk=run.pk).update(next_action_at=timezone.now())
    assert worker.tick()
    run.refresh_from_db()
    assert run.attempts.get(phase="answer").registered
    assert run.status == "failed" and run.error["code"] == "provider_rejected"
    assert run.attempts.count() == 2


def test_text_that_looks_like_json_stays_text():
    wrapped = {**VIEW, "prompt": '{"data":"原文"}'}
    assert assess({"views": [wrapped]}, ART_ASSET_PROMPT, ROLE, VERSION)[0]["views"][0] == wrapped


def test_encoded_credentials_and_ambiguous_text_arrays():
    assert "private-token" not in safe_evidence('{"authorization":"private-token"}')
    literal = {"views": [{**VIEW, "checks": '["原文"]'}]}
    assert assess(literal, ART_ASSET_PROMPT, ROLE, VERSION)[0] is None
    assert repair_plan(literal, ART_ASSET_PROMPT, ROLE, VERSION) is None


@pytest.mark.parametrize("text", ['{"password":"private-token"', '{"api_key":"private-token","api_key":"x"}'])
def test_malformed_json_evidence_does_not_leak_credentials(text):
    assert "private-token" not in str(safe_evidence({"nested": [text]}))


def test_revision_reports_failed_branch_field():
    raw = {"action": "revise", "rationale": "Fix", "draft": {"script": "Edited"}}
    args = SCRIPT_REVISION_WITH_HANDOFF, "screenwriter", "episode-script-revision-v2"
    assert "$.draft.nextEpisodeHandoff" in assess(raw, *args)[1]
    assert "$.action" in assess({**raw, "action": "private"}, *args)[1]
    assert "$.action" in assess({}, *args)[1]


@pytest.mark.parametrize("invalid", [float("nan"), float("inf"), "\ud800"])
def test_unstorable_evidence_does_not_reach_jsonb(invalid):
    assert safe_evidence({"invalid": invalid}) is None
    assert assess({"views": [{**VIEW, "prompt": invalid}]}, ART_ASSET_PROMPT, ROLE, VERSION)[0] is None


@pytest.mark.parametrize("raw", [r'{"a":"\ud800"}', '{"a":1e999}', r'{"\u0070assword":"private-token"'])
def test_invalid_encoded_envelopes_fail_closed(raw):
    assert safe_evidence(raw) is None
    assert safe_evidence({"nested": [raw]}) is None
    assert assess(raw, ART_ASSET_PROMPT, ROLE, VERSION)[0] is None
    assert repair_plan(raw, ART_ASSET_PROMPT, ROLE, VERSION) is None


def test_bracketed_stage_directions_are_not_json_envelopes():
    script = {"script": "[夜晚] 火车进站。"}
    assert safe_evidence(script) == script
