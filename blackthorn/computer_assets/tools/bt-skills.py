#!/usr/bin/env python3
"""bt-skills — find, read and run the security skills installed on this machine.

    bt-skills list [--repo claude-red|anthropic-cyber|hackingtool] [--limit N]
    bt-skills search <words>            search every skill's name and description
    bt-skills show <name>               print the path and the head of a SKILL.md
    bt-skills tools search <words>      the 183-entry HackingTool catalogue
    bt-skills tools show <id>           install command and links for one catalogue entry
    bt-skills stats

The agent calls this instead of loading 898 files into context: search returns a short list, then it
reads the one SKILL.md that matters.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

SKILLS = Path("/workspace/.agents/skills")
CATALOGUE = Path("/workspace/tools/hackingtool/plugins/hackingtool/data/tools.json")
REPOS = ("claude-red", "anthropic-cyber", "hackingtool")


def frontmatter(path: Path) -> dict:
    try:
        text = path.read_text(errors="replace")[:4000]
    except OSError:
        return {}
    meta = {}
    if text.startswith("---"):
        block = text.split("---", 2)[1]
        for line in block.splitlines():
            m = re.match(r"^\s*([A-Za-z_-]+)\s*:\s*(.*)$", line)
            if m:
                meta[m.group(1).lower()] = m.group(2).strip().strip("\"'")
    if "description" not in meta:
        for line in text.splitlines():
            if line.strip() and not line.startswith(("---", "#")):
                meta["description"] = line.strip()[:300]
                break
    return meta


def all_skills():
    for repo in REPOS:
        root = SKILLS / repo
        if not root.exists():
            continue
        for path in sorted(root.rglob("SKILL.md")):
            meta = frontmatter(path)
            yield {
                "name": meta.get("name") or path.parent.name,
                "repo": repo,
                "description": meta.get("description", ""),
                "path": str(path),
            }


def cmd_list(args):
    repo = None
    limit = 0
    for i, a in enumerate(args):
        if a == "--repo" and i + 1 < len(args):
            repo = args[i + 1]
        elif a == "--limit" and i + 1 < len(args):
            limit = int(args[i + 1])
    rows = [s for s in all_skills() if not repo or s["repo"] == repo]
    for s in rows[: limit or len(rows)]:
        print(f"{s['repo']:15s} {s['name']}")
    print(f"\n{len(rows)} skill(s)")


def cmd_search(args):
    terms = [t.lower() for t in args if not t.startswith("--")]
    if not terms:
        print("usage: bt-skills search <words>", file=sys.stderr)
        return 2
    hits = []
    for s in all_skills():
        hay = f"{s['name']} {s['description']}".lower()
        score = sum(1 for t in terms if t in hay)
        if score:
            hits.append((score, s))
    hits.sort(key=lambda x: (-x[0], x[1]["name"]))
    for _, s in hits[:25]:
        desc = s["description"][:120]
        print(f"{s['name']}\n  {s['repo']} — {desc}\n  {s['path']}")
    print(f"\n{len(hits)} match(es)")
    return 0


def cmd_show(args):
    if not args:
        print("usage: bt-skills show <name>", file=sys.stderr)
        return 2
    want = args[0].lower()
    for s in all_skills():
        if s["name"].lower() == want or Path(s["path"]).parent.name.lower() == want:
            print(f"# {s['path']}\n")
            print("\n".join(Path(s["path"]).read_text(errors="replace").splitlines()[:80]))
            return 0
    print(f"no skill named {args[0]!r}; try: bt-skills search {args[0]}", file=sys.stderr)
    return 1


def catalogue():
    if not CATALOGUE.exists():
        return []
    try:
        return json.loads(CATALOGUE.read_text()).get("tools", [])
    except (OSError, ValueError):
        return []


def cmd_tools(args):
    if not args:
        print("usage: bt-skills tools [search <words>|show <id>]", file=sys.stderr)
        return 2
    action, rest = args[0], args[1:]
    tools = catalogue()
    if action == "search":
        terms = [t.lower() for t in rest]
        hits = [t for t in tools if all(x in f"{t.get('id','')} {t.get('title','')} {t.get('description','')}".lower() for x in terms)]
        for t in hits[:30]:
            print(f"{t.get('id')}\n  {t.get('title')} — {t.get('description','')[:110]}")
        print(f"\n{len(hits)} of {len(tools)} catalogue entries")
        return 0
    if action == "show":
        for t in tools:
            if str(t.get("id", "")).lower() == rest[0].lower() or t.get("class_name", "").lower() == rest[0].lower():
                print(json.dumps(t, indent=2)[:3000])
                return 0
        print(f"no catalogue entry {rest[0]!r}", file=sys.stderr)
        return 1
    print("usage: bt-skills tools [search|show]", file=sys.stderr)
    return 2


def cmd_stats(_args):
    rows = list(all_skills())
    per = {}
    for s in rows:
        per[s["repo"]] = per.get(s["repo"], 0) + 1
    print(json.dumps({"total": len(rows), "per_repo": per, "catalogue": len(catalogue()),
                      "skills_root": str(SKILLS)}, indent=2))


def main(argv):
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    cmd, rest = argv[0], argv[1:]
    return {
        "list": cmd_list,
        "search": cmd_search,
        "show": cmd_show,
        "tools": cmd_tools,
        "stats": cmd_stats,
    }.get(cmd, lambda _a: (print(f"unknown command {cmd!r}", file=sys.stderr), 2)[1])(rest)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
