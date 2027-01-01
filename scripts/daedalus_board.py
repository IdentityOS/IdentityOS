#!/usr/bin/env python3
"""
Daedalus Engineering Board: GitHub Projects v2 goal sync.

Syncs .daedalus/goals.json goals to draft items on a GitHub Project.
Existing items with the same title are skipped (no duplicates on
re-sync). Status is set when the project's Status field and matching
option can be discovered; otherwise the item is created and the
unapplied status is reported honestly instead of claimed.

Requires: gh CLI authenticated (GH_TOKEN from DAEDALUS_GITHUB_TOKEN or
GITHUB_TOKEN) with project scope. Non-interactive: in CI it never
prompts; a missing project is an error, not a question.

Usage:
  python scripts/daedalus_board.py init   # find or create the project
  python scripts/daedalus_board.py sync   # sync goals to project items
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

GITHUB_TOKEN = os.environ.get("DAEDALUS_GITHUB_TOKEN") or os.environ.get("GITHUB_TOKEN", "")
GITHUB_REPO = os.environ.get("GITHUB_REPOSITORY", "IdentityOS/IdentityOS")
OWNER = GITHUB_REPO.split("/")[0]
PROJECT_TITLE = "Daedalus Engineering Queue"


def run_gh(args: List[str]) -> str:
    """Run gh project commands. Project commands take --owner, not
    --repo; the token is passed via GH_TOKEN, never argv."""
    env = os.environ.copy()
    if GITHUB_TOKEN:
        env["GH_TOKEN"] = GITHUB_TOKEN
    try:
        result = subprocess.check_output(
            ["gh"] + args, text=True, timeout=30, env=env,
            stderr=subprocess.STDOUT)
        return result.strip()
    except subprocess.CalledProcessError as e:
        print(f"gh command failed: {' '.join(args)}: {(e.output or '')[:200]}")
        return ""
    except FileNotFoundError:
        print("gh CLI not available")
        return ""


def find_project() -> Optional[str]:
    result = run_gh(["project", "list", "--owner", OWNER,
                     "--limit", "50", "--format", "json"])
    if result:
        try:
            for proj in json.loads(result).get("projects", []):
                if proj.get("title") == PROJECT_TITLE:
                    return str(proj.get("number"))
        except (json.JSONDecodeError, AttributeError):
            pass
    return None


def find_or_create_project() -> Optional[str]:
    number = find_project()
    if number:
        return number
    if not sys.stdin.isatty() or os.environ.get("CI"):
        print(f"Project '{PROJECT_TITLE}' not found for owner {OWNER}; "
              "not prompting in non-interactive mode.")
        return None
    answer = input(f"Project '{PROJECT_TITLE}' not found. Create it? (y/N): ")
    if answer.lower() != "y":
        return None
    result = run_gh(["project", "create", "--owner", OWNER,
                     "--title", PROJECT_TITLE, "--format", "json"])
    if result:
        try:
            return str(json.loads(result).get("number"))
        except json.JSONDecodeError:
            match = re.search(r"(\d+)", result)
            return match.group(1) if match else None
    return None


def existing_item_titles(project_number: str) -> set:
    result = run_gh(["project", "item-list", project_number,
                     "--owner", OWNER, "--limit", "200",
                     "--format", "json"])
    titles = set()
    if result:
        try:
            for item in json.loads(result).get("items", []):
                title = item.get("title") or \
                    (item.get("content") or {}).get("title")
                if title:
                    titles.add(title)
        except (json.JSONDecodeError, AttributeError):
            pass
    return titles


def _status_field(project_number: str):
    """Return (project_id, field_id, {option_name: option_id}) or Nones."""
    result = run_gh(["project", "field-list", project_number,
                     "--owner", OWNER, "--format", "json"])
    if not result:
        return None, None, {}
    try:
        fields = json.loads(result).get("fields", [])
    except json.JSONDecodeError:
        return None, None, {}
    for field in fields:
        if field.get("name") == "Status":
            options = {o.get("name"): o.get("id")
                       for o in field.get("options", [])}
            return None, field.get("id"), options
    return None, None, {}


def add_item_to_project(project_number: str, title: str, body: str,
                        status: str = "Todo") -> bool:
    result = run_gh(["project", "item-add", project_number,
                     "--owner", OWNER, "--title", title,
                     "--body", body, "--format", "json"])
    if not result:
        return False
    # Best-effort status: only claim it when the edit actually succeeds.
    try:
        item_id = json.loads(result).get("id")
    except json.JSONDecodeError:
        item_id = None
    _, field_id, options = _status_field(project_number)
    option_id = options.get(status)
    if item_id and field_id and option_id:
        edited = run_gh(["project", "item-edit", "--id", item_id,
                         "--project-id", project_number,
                         "--field-id", field_id,
                         "--single-select-option-id", option_id])
        if not edited:
            print(f"Item created but status '{status}' not applied: {title}")
    elif status != "Todo":
        print(f"Item created; status '{status}' not applied "
              f"(no matching Status option discovered): {title}")
    return True


def board_status_for(goal: Dict[str, Any]) -> Optional[str]:
    status = goal.get("status", "active")
    if status == "deferred":
        return None
    if status == "completed":
        return "Completed"
    if status == "active":
        return "In Progress" if goal.get("priority", 0) >= 9 else "Investigating"
    return "Needs Review"


def sync_goals_to_board() -> int:
    goals_path = Path(".daedalus/goals.json")
    if not goals_path.exists():
        print("No goals.json found")
        return 1
    try:
        goals = json.loads(goals_path.read_text())
    except json.JSONDecodeError as exc:
        print(f"goals.json is not valid JSON: {exc}")
        return 1
    project_number = find_or_create_project()
    if not project_number:
        print("Could not find or create project")
        return 1
    existing = existing_item_titles(project_number)
    created = skipped = 0
    for goal in goals.get("primary_goals", []):
        if not isinstance(goal, dict):
            continue
        status = board_status_for(goal)
        if status is None:
            continue
        name = str(goal.get("goal", ""))[:80]
        if not name or name in existing:
            skipped += 1
            continue
        evidence = goal.get("evidence", [])
        body = (f"Priority: {goal.get('priority', 0)}/10\n"
                f"Status: {goal.get('status', 'active')}\n"
                f"Board status: {status}\n")
        if evidence:
            body += "\nEvidence:\n" + "\n".join(f"- {e}" for e in evidence)
        if add_item_to_project(project_number, name, body, status):
            created += 1
            existing.add(name)
    print(f"Board synced: {PROJECT_TITLE} "
          f"({created} created, {skipped} skipped as existing/deferred)")
    return 0


def main() -> None:
    mode = sys.argv[1] if len(sys.argv) > 1 else "sync"
    if mode == "init":
        project_number = find_or_create_project()
        if project_number:
            print(f"Project ready: {PROJECT_TITLE} (#{project_number})")
        else:
            print(f"Create the project manually at: "
                  f"https://github.com/orgs/{OWNER}/projects")
            sys.exit(1)
    elif mode == "sync":
        sys.exit(sync_goals_to_board())
    else:
        print(f"Unknown mode: {mode}")
        sys.exit(2)


if __name__ == "__main__":
    main()
