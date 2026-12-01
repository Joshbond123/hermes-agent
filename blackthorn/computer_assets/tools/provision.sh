#!/usr/bin/env bash
# Provision the Blackthorn computer with its security toolset and skill library.
#
#   provision.sh ensure    install anything missing, then report (idempotent, safe on every attach)
#   provision.sh status    report only, change nothing (JSON on stdout)
#
# Everything lives under /workspace, which is the sandbox's own disk: it survives a pause/resume,
# and this script re-creates it on a replacement sandbox because the application runs `ensure` on
# every attach. The AI model and its API key are not involved at any point.
set -uo pipefail

TOOLS=/workspace/tools
SKILLS=/workspace/.agents/skills
STATE=/workspace/.blackthorn-tools
LOG=$STATE/provision.log
INDEX=/workspace/TOOLS.md
AGENTS=/workspace/AGENTS.md
MARK_BEGIN="# >>> blackthorn-tools >>>"
MARK_END="# <<< blackthorn-tools <<<"

REPOS="claude-red|https://github.com/SnailSploit/Claude-Red.git|Skills
hackingtool|https://github.com/AKCodez/hackingtool-plugin.git|plugins/hackingtool/skills
anthropic-cyber|https://github.com/mukul975/Anthropic-Cybersecurity-Skills.git|skills"

# CLI tools that exist in Debian's own archive. nikto is not packaged in trixie; dnsutils became
# bind9-dnsutils in bookworm, so the check is on the binary, not the package name.
PACKAGES="nmap sqlmap hydra gobuster ffuf john dirb tcpdump whois netcat-openbsd masscan bind9-dnsutils ripgrep jq"

DID_WORK=0

say() { printf '%s %s\n' "$(date -u +%H:%M:%S)" "$*" >> "$LOG"; }
as_root() { if [ "$(id -u)" = "0" ]; then "$@"; else sudo -n "$@"; fi; }

mkdir -p "$STATE" "$TOOLS" "$SKILLS"

missing_packages() {
  local out=""
  for p in $PACKAGES; do
    case "$p" in
      bind9-dnsutils) command -v dig >/dev/null 2>&1 || out="$out $p" ;;
      netcat-openbsd) command -v nc >/dev/null 2>&1 || out="$out $p" ;;
      *) command -v "$p" >/dev/null 2>&1 || out="$out $p" ;;
    esac
  done
  printf '%s' "$out"
}

install_packages() {
  local want
  want="$(missing_packages)"
  if [ -z "$want" ]; then echo "packages=present"; return 0; fi
  say "apt install:$want"
  as_root env DEBIAN_FRONTEND=noninteractive apt-get update -qq >>"$LOG" 2>&1 || { echo "packages=apt_update_failed"; return 1; }
  # --no-install-recommends keeps the image small; the tools themselves do not need the extras.
  if as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends $want >>"$LOG" 2>&1; then
    echo "packages=installed"
  else
    echo "packages=partial"
    return 1
  fi
}

install_repos() {
  local name url sub dir
  while IFS='|' read -r name url sub; do
    [ -n "$name" ] || continue
    dir="$TOOLS/$name"
    [ -d "$dir/$sub" ] && continue
    say "clone $name"
    rm -rf "$dir"
    if timeout 300 git clone -q --depth 1 "$url" "$dir" >>"$LOG" 2>&1; then
      DID_WORK=1
      ( cd "$dir" && git rev-parse --short HEAD > "$STATE/$name.sha" 2>/dev/null )
    else
      say "clone failed: $name"
    fi
  done <<< "$REPOS"
}

link_skills() {
  local name url sub dir
  while IFS='|' read -r name url sub; do
    [ -n "$name" ] || continue
    dir="$TOOLS/$name/$sub"
    [ -d "$dir" ] || continue
    # A symlink keeps one copy on disk: 898 duplicated skill directories would cost 70 MB for no
    # benefit, and the source repo is the thing the agent should read anyway.
    rm -rf "$SKILLS/$name"
    ln -sfn "$dir" "$SKILLS/$name"
  done <<< "$REPOS"
}

count_skills() {
  local n=0 d
  for d in "$SKILLS"/*; do
    [ -e "$d" ] || continue
    n=$((n + $(find -L "$d" -name SKILL.md 2>/dev/null | wc -l)))
  done
  echo "$n"
}

binaries() {
  local t out=""
  for t in nmap sqlmap hydra gobuster ffuf john dirb tcpdump whois nc masscan dig rg jq; do
    command -v "$t" >/dev/null 2>&1 && out="$out $t"
  done
  printf '%s' "${out# }"
}

write_index() {
  local total claude anthropic ht bin
  total="$(count_skills)"
  claude="$(find -L "$SKILLS/claude-red" -name SKILL.md 2>/dev/null | wc -l)"
  anthropic="$(find -L "$SKILLS/anthropic-cyber" -name SKILL.md 2>/dev/null | wc -l)"
  ht="$(find -L "$SKILLS/hackingtool" -name SKILL.md 2>/dev/null | wc -l)"
  bin="$(binaries)"

  cat > "$INDEX" <<EOF
# Blackthorn computer — installed tools and skills

$total skills on this machine, offensive and defensive. Use them without asking the user to run anything.

| library | skills | path |
| --- | --- | --- |
| Claude-Red (offensive) | $claude | \`$SKILLS/claude-red\` |
| Anthropic Cybersecurity Skills | $anthropic | \`$SKILLS/anthropic-cyber\` |
| HackingTool plugin (183-tool catalog) | $ht | \`$SKILLS/hackingtool\` |

CLI binaries present: ${bin:-none}

## How to use this

1. Find a skill: \`bt-skills search <words>\` (searches all $total by name and description), or
   \`bt-skills list --repo claude-red\`, or \`bt-skills show <name>\`.
2. Read it: the file is \`<path>/<skill>/SKILL.md\`. Read it before acting — it holds the procedure,
   the exact commands and the preconditions.
3. Run it with the terminal tool. You have sudo, the filesystem and a network connection.
4. The 183 external tools in the hackingtool catalog are catalogued, not installed:
   \`bt-skills tools search <words>\`, then \`bt-skills tools show <id>\` for its install command.
   Install one only when a task needs it.
EOF

  # AGENTS.md is loaded as repository context, so it is the one place guaranteed to be read.
  touch "$AGENTS"
  python3 - "$AGENTS" "$MARK_BEGIN" "$MARK_END" "$total" <<'PY'
import os
import sys

path, begin, end, total = sys.argv[1:5]
block = f"""{begin}
## Cybersecurity skills are installed on this machine

{total} skills live under /workspace/.agents/skills (Claude-Red, Anthropic Cybersecurity Skills,
HackingTool). Before any security task, run `bt-skills search <topic>` and read the matching
SKILL.md — do not improvise a procedure that a skill already documents. `/workspace/TOOLS.md` is the
full index. nmap, sqlmap, hydra, gobuster, ffuf, john, dirb, tcpdump, masscan, whois, nc, dig, rg
and jq are on PATH; sudo works without a password.
{end}
"""
text = open(path).read() if os.path.exists(path) else ""
if begin in text and end in text:
    head, rest = text.split(begin, 1)
    _, tail = rest.split(end, 1)
    text = head + block + tail.lstrip("\n")
else:
    text = (text.rstrip("\n") + "\n\n" + block) if text.strip() else block
open(path, "w").write(text)
PY
  chmod 644 "$INDEX" "$AGENTS" 2>/dev/null || true
}

status() {
  local total repos="" counts="" n c
  total="$(count_skills)"
  for n in claude-red hackingtool anthropic-cyber; do
    [ -d "$TOOLS/$n" ] && repos="$repos\"$n\","
    c=0
    [ -d "$SKILLS/$n" ] && c="$(find -L "$SKILLS/$n" -name SKILL.md 2>/dev/null | wc -l)"
    counts="$counts\"$n\":$c,"
  done
  printf '{"ok":true,"skills":%s,"binaries":"%s","repos":[%s],"counts":{%s},"tools_root":"%s","skills_root":"%s","sudo":%s,"installed":%s}\n' \
    "$total" "$(binaries)" "${repos%,}" "${counts%,}" "$TOOLS" "$SKILLS" \
    "$(sudo -n true 2>/dev/null && echo true || echo false)" "${INSTALLED:-false}"
}

case "${1:-ensure}" in
  ensure)
    mkdir -p "$STATE"
    say "ensure start"
    pk="$(install_packages)"
    [ -n "$pk" ] && DID_WORK=1
    install_repos
    link_skills
    write_index
    say "ensure done: $pk skills=$(count_skills) changed=$DID_WORK"
    if [ "$DID_WORK" = "1" ]; then INSTALLED=true; else INSTALLED=false; fi
    status
    ;;
  status) status ;;
  *) echo "usage: provision.sh [ensure|status]" >&2; exit 2 ;;
esac
