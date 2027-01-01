#!/usr/bin/env python3
"""One list of services: catalog/services.json.

  catalog.py write   writes the tables of docs/v2/STATUS.md from the list
  catalog.py check   fails when list, stacks, page or templates do not agree
"""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAGE = ROOT / "docs/v2/STATUS.md"
BEGIN, END = "<!-- BEGIN CATALOG -->", "<!-- END CATALOG -->"
MARK = {"live": "🟢 live", "leaving": "🟡 leaving", "ready": "🔵 ready",
        "lab": "🧪 lab", "planned": "⚪ planned", "off": "⚫ off"}


def load() -> dict:
    return json.loads((ROOT / "catalog/services.json").read_text(encoding="utf-8"))


def tables(data: dict) -> str:
    out = [f"As of {data['as_of']}.", "", "| State | Means |", "|---|---|"]
    out += [f"| {MARK[key]} | {text} |" for key, text in data["states"].items()]
    for group in dict.fromkeys(item["group"] for item in data["services"]):
        out += ["", f"## {group}", "", "| Service | State | For | Takes over from | Stack | Note |", "|---|---|---|---|---|---|"]
        for item in data["services"]:
            if item["group"] != group:
                continue
            stack = item.get("stack", "")
            place = f"[{stack}](../../stacks/{stack})" if stack else ""
            if item.get("profile"):
                place += f", part `{item['profile']}`"
            out.append("| " + " | ".join([item["name"], MARK[item["state"]], item["for"], item["after"], place, item["note"]]) + " |")
    return "\n".join(out)


def page_with(data: dict, text: str) -> str:
    head, rest = text.split(BEGIN, 1)
    return head + BEGIN + "\n" + tables(data) + "\n" + END + rest.split(END, 1)[1]


def services_of(compose: str) -> dict:
    """The text of each service of a Compose file, by name (two spaces of indent, as all files here)."""
    block = re.split(r"(?m)^services:\s*$", compose, maxsplit=1)[-1]
    block = re.split(r"(?m)^\S", block, maxsplit=1)[0]
    parts = re.split(r"(?m)^  ([a-z0-9_-]+):\s*$", block)
    return dict(zip(parts[1::2], parts[2::2]))


def problems(data: dict, root: Path = ROOT) -> list:
    found = []
    names = [item["name"] for item in data["services"]]
    found += [f"twice in the list: {name}" for name in sorted({n for n in names if names.count(n) > 1})]
    known = set(data["helper_stacks"])
    for item in data["services"]:
        if item["state"] not in data["states"] or item["state"] not in MARK:
            found.append(f"{item['name']}: unknown state {item['state']}")
        stack = item.get("stack")
        if not stack:
            continue
        known.add(stack)
        compose = root / "stacks" / stack / "docker-compose.yml"
        if not compose.is_file():
            found.append(f"{item['name']}: no stack {stack}")
        elif item.get("profile") and f"profiles: [{item['profile']}]" not in compose.read_text(encoding="utf-8"):
            found.append(f"{item['name']}: stack {stack} has no part {item['profile']}")
    for folder in sorted((root / "stacks").iterdir()):
        if folder.is_dir() and folder.name not in known:
            found.append(f"stack {folder.name} is not in the list")
        compose = folder / "docker-compose.yml"
        if not compose.is_file():
            continue
        text = compose.read_text(encoding="utf-8")
        shared = "restart: unless-stopped" in text.split("services:", 1)[0]
        for name, body in services_of(text).items():
            if "restart: unless-stopped" not in body and not (shared and "<<: *small" in body):
                found.append(f"{folder.name}/{name}: does not come back after a power cut (restart: unless-stopped)")
            if folder.name in ("observability", "ops-extensions"):
                for need in ("profiles:", "mem_limit:", "cpus:"):
                    if need not in body:
                        found.append(f"{folder.name}/{name}: optional part without {need}")
    return found


def main() -> int:
    command = sys.argv[1] if len(sys.argv) == 2 else ""
    if command not in ("write", "check"):
        print(__doc__, file=sys.stderr)
        return 2
    data = load()
    text = PAGE.read_text(encoding="utf-8")
    found = problems(data)
    if command == "write" and not found:
        PAGE.write_text(page_with(data, text), encoding="utf-8", newline="\n")
    elif command == "check" and page_with(data, text) != text:
        found.append("docs/v2/STATUS.md is older than the list: run scripts/catalog.py write")
    for line in found:
        print("FAIL", line)
    if not found:
        print(f"OK {len(data['services'])} services")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
