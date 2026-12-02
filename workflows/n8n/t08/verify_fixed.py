"""Set up fixed Agents and exercise the planning workflow through the public API."""

import argparse
import json
from http.cookiejar import CookieJar
from pathlib import Path
from os import environ
from time import monotonic, sleep
from urllib.request import HTTPCookieProcessor, Request, build_opener

from generate import WORKFLOWS
from graph import ROOT
import series_plan

TEMPLATES = ROOT.parent.parent / "production-templates"
TEMPLATE_BY_SLOT = {"writer": "短剧编剧", "reviewer": "剧本审核", "artDirector": "美术总监"}
ADDITIONAL_SLOTS = {
    "episodeWriter": "短剧编剧", "director": "导演", "imageProducer": "图片制作",
    "storyboardDirector": "分镜导演", "soundDirector": "声音导演",
    "videoProducer": "视频制作", "editor": "后期剪辑",
}
WORKFLOW_SLOTS = {
    "series_plan": tuple(TEMPLATE_BY_SLOT),
    "episode_script": ("episodeWriter", "reviewer"),
    "episode_breakdown": ("director",),
    "visual_asset": ("imageProducer",),
    "shot_image": ("storyboardDirector", "imageProducer"),
    "shot_audio": ("soundDirector",),
    "shot_video": ("storyboardDirector", "videoProducer"),
    "episode_edit": ("editor",),
}


def template(name):
    return (TEMPLATES / f"{name}.md").read_text(encoding="utf-8").split("---", 2)[2].strip()


class Workbench:
    def __init__(self, url, username, password):
        self.base = url.rstrip("/") + "/api/v1"
        self.session = build_opener(HTTPCookieProcessor(CookieJar()))
        self.csrf = self.request("/session")["csrfToken"]
        self.csrf = self.request("/session", {"username": username, "password": password})["csrfToken"]

    def request(self, path, data=None):
        body = None if data is None else json.dumps(data).encode()
        headers = {} if data is None else {"Content-Type": "application/json", "X-CSRFToken": self.csrf}
        with self.session.open(Request(self.base + path, data=body, headers=headers), timeout=10) as response:
            return json.load(response)

    def project(self, idea):
        project = self.request("/projects", {"idea": idea})
        self.request(f"/projects/{project['id']}/resume", {})
        return project["id"]


def configure(client, output, full=False):
    skill_name = "场记与连续性"
    skill = client.request("/skills", {"name": skill_name, "description": "", "content": template(skill_name)})
    ids = {}
    templates = {**TEMPLATE_BY_SLOT, **ADDITIONAL_SLOTS} if full else TEMPLATE_BY_SLOT
    for slot, name in templates.items():
        agent = client.request("/agents", {
            "name": f"T08 联调 {name}", "modelId": f"t08-{slot}",
            "prompt": template(name), "skillIds": [skill["id"]],
        })
        client.request(f"/agents/{agent['id']}/start", {})
        ids[slot] = agent["id"]
    if full:
        output.mkdir(parents=True, exist_ok=True)
        for name, build in WORKFLOWS.items():
            configured = {slot: ids[slot] for slot in WORKFLOW_SLOTS[name]}
            if name == "episode_script":
                configured["writer"] = configured.pop("episodeWriter")
            path = output / f"t08-{name.replace('_', '-')}.json"
            path.write_text(json.dumps(build(configured), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    else:
        output.write_text(json.dumps(series_plan.build(ids), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(ids))


def verify_duplicate(webhook, project_id, task):
    token = environ["STUDIO_N8N_DISPATCH_TOKEN"]
    execution = task["executions"][0]
    body = {
        "projectId": project_id, "taskId": task["id"], "executionId": execution["id"],
        "schemaVersion": "1", "taskType": "series_plan", "deadlineAt": execution["deadlineAt"],
    }
    headers = {"Content-Type": "application/json", "X-Studio-Dispatch-Token": token,
               "Idempotency-Key": execution["id"]}
    with build_opener().open(Request(webhook, data=json.dumps(body).encode(), headers=headers), timeout=5) as response:
        replay = json.load(response)
    assert replay == {"status": "already_processed"}, replay


def verify_runs(client, execution_id, expected_roles):
    agents = client.request("/agents")["items"]
    runs = {}
    for slot, role in TEMPLATE_BY_SLOT.items():
        name = f"{execution_id}/{slot}"
        for agent in (agent for agent in agents if agent["name"] == f"T08 联调 {role}"):
            sessions = client.request(f"/agents/{agent['id']}/sessions")["items"]
            for session in (session for session in sessions if session["name"] == name):
                turns = client.request(f"/agents/{agent['id']}/sessions/{session['id']}/turns")["items"]
                assert role not in runs, runs
                runs[role] = [(turn["status"], turn["runId"]) for turn in turns]
    assert {role: [status for status, _ in items] for role, items in runs.items()} == expected_roles, runs
    return runs


def smoke(client, expected, webhook):
    project = client.project("A ghost train returns.")
    root = f"/projects/{project}"
    deadline = monotonic() + 90
    while monotonic() < deadline:
        tasks = client.request(f"{root}/tasks?taskType=series_plan")["results"]
        if tasks:
            planning = client.request(f"{root}/tasks/{tasks[0]['id']}")
            progressed = client.request(f"{root}/tasks?taskType=global_assets")["results"]
            if planning["state"] == "completed" and progressed:
                assert expected == "completed", planning
                detail = client.request(root)
                assert detail["name"] == "Night Service", detail
                episodes = client.request(f"{root}/episodes")["results"]
                assert episodes[0]["outline"], episodes
                if webhook:
                    verify_duplicate(webhook, project, planning)
                roles = verify_runs(client, planning["executions"][0]["id"],
                                    dict.fromkeys(TEMPLATE_BY_SLOT.values(), ["succeeded"]))
                print(json.dumps({"projectId": project, "taskId": planning["id"],
                                  "execution": planning["executions"][0], "runs": roles,
                                  "title": detail["name"], "episodes": episodes,
                                  "nextTask": progressed[0]["taskType"]}))
                return
            if planning.get("blockedReason"):
                assert expected == "failed" and planning["executions"][0]["errorCode"] == "agent_step_failed", planning
                print(json.dumps({"projectId": project, "taskId": planning["id"],
                                  "execution": planning["executions"][0]}))
                return
        sleep(1)
    raise RuntimeError(f"Planning did not reach {expected} for project {project}")


def smoke_full(client):
    project = client.project("A ghost train returns.")
    root = f"/projects/{project}"
    print(json.dumps({"projectId": project}), flush=True)
    deadline = monotonic() + 180
    while monotonic() < deadline:
        detail = client.request(root)
        if detail["blockedCount"]:
            raise RuntimeError(client.request(f"{root}/tasks?blocked=true"))
        if detail["status"] == "completed":
            episodes = client.request(f"{root}/episodes")["results"]
            assert len(episodes) == 2 and all(ep["shotCount"] == 2 and ep["delivered"] for ep in episodes), episodes
            print(json.dumps({"projectId": project, "episodes": episodes, "progress": detail["progress"]}))
            return
        sleep(1)
    raise RuntimeError(f"Production did not complete for project {project}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--username", default="t08-smoke")
    parser.add_argument("--webhook", help="Replay the completed execution and verify it is deduplicated.")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--configure", type=Path)
    action.add_argument("--configure-all", type=Path)
    action.add_argument("--full", action="store_true")
    action.add_argument("--smoke", choices=("completed", "failed"))
    args = parser.parse_args()
    client = Workbench(args.url, args.username, environ["T08_WORKBENCH_PASSWORD"])
    if args.configure:
        configure(client, args.configure)
    elif args.configure_all:
        configure(client, args.configure_all, full=True)
    elif args.full:
        smoke_full(client)
    else:
        smoke(client, args.smoke, args.webhook)


if __name__ == "__main__":
    main()
