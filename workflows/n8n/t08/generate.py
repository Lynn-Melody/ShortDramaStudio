"""Generate n8n imports and reproducible local Agent registries."""

import argparse
import json
from pathlib import Path

import episodes
import media
import series_plan
from graph import ROOT

CONTRACTS = ROOT.parent.parent / "contracts"
WORKFLOWS = {
    "series_plan": series_plan.build,
    "episode_script": episodes.episode_script,
    "episode_breakdown": episodes.episode_breakdown,
    **{name: lambda agent_ids=None, name=name: media.build(name, agent_ids) for name in media.PRODUCTION_NAME},
}


def role_registry():
    registry = {}
    for module in (series_plan, episodes, media):
        for role, versions in module.ROLE_VERSIONS.items():
            registry.setdefault(role, {}).update(versions)
    return registry


def fixed_models(case):
    tasks = json.loads((CONTRACTS / "production-v1.examples.json").read_text(encoding="utf-8"))["tasks"]
    plan = tasks["series_plan"]["result"]["data"]
    art = {key: plan[key] for key in ("visualGuide", "assets")}
    draft = {key: value for key, value in plan.items() if key not in art}
    art_v2 = {**art, "characterDesigns": [{
        "characterId": "mei", "name": "Mei", "ageAppearance": "Adult with a mature appearance.",
        "face": "Oval face and level brows.", "hair": "Short straight dark hair.", "build": "Medium build.",
        "wardrobe": "Grey jacket without accessories.", "palette": "Cool grey with darker hair.",
        "threeView": "Neutral expression and upright stance in the front, side and back.",
        "expressions": ["Quiet concentration"], "poses": ["Reaching for the transit pass"],
    }], "assets": [{**asset, "characterId": "mei"} if asset["kind"] == "character" else asset
                   for asset in art["assets"]]}
    approved = {"decision": "PASS", "suggestions": [], "requiredChanges": []}
    if case == "invalid":
        draft = {"title": "Incomplete planning output"}
    if case == "full":
        draft["episodes"].append({
            "title": "Return Ticket", "outline": "Mei returns the transit pass and closes the night line.",
        })
    breakdown = tasks["episode_breakdown"]["result"]["data"]
    # The global fixture plan already declares the pass. Reference it by key only.
    breakdown["assets"] = []
    breakdown["shots"].append({
        **breakdown["shots"][0], "description": "Mei looks down at the ticket.", "dialogue": [], "sound": [],
    })
    for shot in breakdown["shots"]:
        shot["transition"] = "cut"
    if case == "full":
        breakdown["shots"][1]["transition"] = "continue"
    brief = {"instructions": "Use the fixed local media fixture for this step."}
    episode_script = tasks["episode_script"]["result"]["data"]
    answers = {
        "writer": draft, "reviewer": approved, "artDirector": art, "artDirectorV2": art_v2,
        "episodeWriter": {
            **episode_script, "script": episode_script["script"].replace("\\n", "\n"),
        },
        "director": breakdown,
        **dict.fromkeys(("imageProducer", "storyboardDirector", "soundDirector", "videoProducer", "editor"), brief),
    }
    return {f"t08-{key}": {
        "name": f"T08 {key}", "adapter": "fixed", "provider": "fixed",
        "pool": "t08", "response": answer,
    } for key, answer in answers.items()} | {
        "t08-imageReviewer": {
            "name": "T08 imageReviewer", "adapter": "fixed", "provider": "fixed", "pool": "t08",
            "capabilities": ["text", "image"], "response": {"decision": "pass", "issues": []},
        },
        "t08-shotImageDirector": {
            "name": "T08 shotImageDirector", "adapter": "fixed", "provider": "fixed", "pool": "t08",
            "response": {"prompt": "Adopted first frame for the local fixture.", "references": []},
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Check whether imports match their sources.")
    environments = parser.add_mutually_exclusive_group()
    environments.add_argument("--fixed-env", type=Path, help="Write a Compose env file with fixed Agent registries.")
    environments.add_argument("--roles-env", type=Path, help="Write a Compose env file with role schemas only.")
    parser.add_argument("--case", default="approved", choices=("approved", "invalid", "full"))
    args = parser.parse_args()
    if args.check or not (args.fixed_env or args.roles_env):
        for name, build in WORKFLOWS.items():
            export = ROOT / f"t08-{name.replace('_', '-')}.json"
            expected = json.dumps(build(), ensure_ascii=False, indent=2) + "\n"
            if args.check:
                if not export.exists() or export.read_text(encoding="utf-8") != expected:
                    parser.exit(1, f"{export.name} is out of date.\n")
            else:
                export.write_text(expected, encoding="utf-8", newline="\n")
    if output := args.fixed_env or args.roles_env:
        settings = {"STUDIO_AGENT_ROLES": role_registry()}
        if args.fixed_env:
            settings["STUDIO_AGENT_MODELS"] = fixed_models(args.case)
        output.write_text("".join(f"{key}='{json.dumps(value, ensure_ascii=False)}'\n"
                                  for key, value in settings.items()), encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
