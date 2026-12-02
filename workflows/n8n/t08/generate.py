"""Generate the checked-in n8n exports and local Agent registry environment."""

import argparse
import json
from pathlib import Path

import series_plan
from graph import ROOT

CONTRACTS = ROOT.parent.parent / "contracts"


def fixed_series_plan(case):
    plan = json.loads((CONTRACTS / "production-v1.examples.json").read_text(encoding="utf-8"))[
        "tasks"
    ]["series_plan"]["result"]["data"]
    art = {key: plan[key] for key in ("visualGuide", "assets")}
    draft = {key: value for key, value in plan.items() if key not in art}
    approved = {"decision": "通过", "suggestions": [], "requiredChanges": []}
    if case == "invalid":
        draft = {"title": "Incomplete planning output"}
    answers = {"writer": draft, "reviewer": approved, "artDirector": art}
    return {f"t08-{key}": {
        "name": f"T08 {key}", "adapter": "fixed", "provider": "fixed",
        "pool": "t08", "response": answer,
    } for key, answer in answers.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Check whether imports match their sources.")
    parser.add_argument("--fixed-env", type=Path, help="Write a Compose env file containing fixed Agent registries.")
    parser.add_argument("--case", default="approved", choices=("approved", "invalid"))
    args = parser.parse_args()
    workflow = series_plan.build()
    export = ROOT / "t08-series-plan.json"
    expected = json.dumps(workflow, ensure_ascii=False, indent=2) + "\n"
    if args.check:
        if not export.exists() or export.read_text(encoding="utf-8") != expected:
            parser.exit(1, f"{export.name} is out of date.\n")
    elif not args.fixed_env:
        export.write_text(expected, encoding="utf-8", newline="\n")
    if args.fixed_env:
        settings = {"STUDIO_AGENT_ROLES": series_plan.ROLE_VERSIONS,
                    "STUDIO_AGENT_MODELS": fixed_series_plan(args.case)}
        args.fixed_env.write_text("".join(f"{key}='{json.dumps(value, ensure_ascii=False)}'\n"
                                          for key, value in settings.items()), encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
