"""On-demand skills, the unified security tool registry and Camoufox browsing.

Everything here executes on the computer, never in the web process.

Design rules
- Nothing from the registry is injected into model context up front. The model searches,
  then loads one skill, reads one reference file, or runs one catalogued tool.
- The registry spans three upstream repositories: Anthropic-Cybersecurity-Skills (818
  playbooks), Claude-Red (79 offensive playbooks) and hackingtool-plugin (183 executable
  tools). ``skillctl.py`` builds one index over all three, so discovery never requires a
  human to pick a repository or a skill.
- Model text never reaches the shell unquoted: arguments are validated, then passed as
  base64 JSON or as shlex-quoted values to fixed command templates.
- Skill *documents* are read, never executed. Executable catalog tools run only through
  ``cyber_run``, which installs a missing binary at most once and reports the real exit code.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import shlex
import time
import weakref
from pathlib import Path
from typing import Any, Dict, List, Optional

from .base import ToolContext, ToolResult, ToolSpec, clip

ASSET_DIR = Path(__file__).resolve().parent.parent / "computer_assets"
REMOTE_BIN = "/workspace/.blackthorn/bin"
SKILL_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{2,120}$")
SKILL_ID = re.compile(r"^(?:anthropic|claude-red|superpowers):[A-Za-z0-9][A-Za-z0-9._-]{1,150}$")
TOOL_ID = re.compile(r"^tool:[A-Za-z0-9][A-Za-z0-9._-]{1,150}$")
TOOL_ARGS = re.compile(r"^[A-Za-z0-9 ./_:=@+,%^*()\[\]{}\"'$-]{0,500}$")
QUERY = re.compile(r"^[A-Za-z0-9 ._+/-]{2,120}$")
REL_PATH = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")
SCREENSHOT_DIR = "browser_screenshots"


def _asset(name: str) -> str:
    return (ASSET_DIR / name).read_text(encoding="utf-8")


async def _upload(ctx: ToolContext, name: str) -> None:
    """Write a helper script to the computer and confirm it is there.

    The write is verified because a sandbox restored from a snapshot can lose a file that was
    written after the snapshot: the tool then ran a path that did not exist and reported an empty
    result minutes later.
    """
    target = f"{REMOTE_BIN}/{name}"
    content = _asset(name)
    for _ in range(2):
        await ctx.computer.call("/computer/write_file", {"path": target, "content": content}, idempotent=True)
        check = await ctx.computer.call("/computer/exec",
                                        {"command": f"test -s {target} && echo present", "timeout_seconds": 30, "cwd": "."},
                                        timeout=60.0, idempotent=True)
        if "present" in str(check.get("output") or ""):
            return


async def _run_skillctl(ctx: ToolContext, subcommand: str, flags: str, timeout: int = 300) -> Dict[str, Any]:
    await _upload(ctx, "skillctl.py")
    cmd = f"python3 {REMOTE_BIN}/skillctl.py {subcommand} {flags}"
    data = await ctx.computer.call("/computer/exec", {"command": cmd, "timeout_seconds": timeout, "cwd": "."},
                                   timeout=float(timeout + 30), idempotent=True)
    raw = str(data.get("output") or "").strip().splitlines()
    for line in reversed(raw):
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, dict) and "ok" in parsed:
            return parsed
    # Say what actually happened: a silent "no JSON" hid a broken path inside the container for a
    # whole live run. The tail of the real output is the actionable part.
    tail = "\n".join(raw)[-600:]
    return {"ok": False, "error": f"skill catalog returned no JSON (exit output: {tail or 'empty'})",
            "output": tail}


def _fail(message: str, data: Dict[str, Any] | None = None) -> ToolResult:
    return ToolResult.failure(message, data=data or {"kind": "tool_error"})


def _valid_skill(args: Dict[str, Any]) -> str | None:
    """Accept a plain skill name or a namespaced id (``anthropic:…`` / ``claude-red:…``)."""
    name = str(args.get("id") or args.get("name") or "").strip()
    if SKILL_ID.match(name):
        return name
    return name if SKILL_NAME.match(name) else None


async def skill_search(args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
    query = str(args.get("query") or "").strip()
    if not QUERY.match(query):
        return _fail("query must be 2-120 plain characters (letters, digits, spaces, . _ + / -)")
    limit = max(1, min(15, int(args.get("limit") or 8)))
    kind = str(args.get("kind") or "all").lower()
    if kind not in ("all", "skill", "tool"):
        return _fail("kind must be all, skill or tool")
    data = await _run_skillctl(ctx, "search", f"--q {shlex.quote(query)} --limit {limit} --kind {kind}")
    if not data.get("ok"):
        return _fail(str(data.get("error") or "search failed"), {"kind": "catalog"})
    lines = []
    for r in data.get("results", []):
        tag = r.get("source") or ""
        kind = r.get("kind") or "skill"
        ident = r.get("id") or r.get("name")
        lines.append(f"[{kind} {tag}] {ident}: {r.get('description', '')}")
    body = "\n".join(lines) or "no matching capabilities"
    return ToolResult(ok=True, content=f"{data.get('matches', 0)} matches for '{query}' "
                                       f"(skills {data.get('counts', {}).get('skills', '?')}, tools "
                                       f"{data.get('counts', {}).get('tools', '?')})\n{body}",
                      summary=f"{data.get('matches', 0)} capability matches",
                      data={"matches": data.get("matches", 0),
                            "results": [r.get("id") for r in data.get("results", [])][:10],
                            "runnable": [r.get("id") for r in data.get("results", []) if r.get("runnable")][:10]})


async def skill_load(args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
    name = _valid_skill(args)
    if name is None:
        return _fail("name must be a skill name returned by skill_search")
    data = await _run_skillctl(ctx, "load", f"--id {shlex.quote(name)}")
    if not data.get("ok"):
        return _fail(str(data.get("error") or "load failed"), {"kind": "catalog", "name": name})
    body, cut = clip(str(data.get("body") or ""), ctx.settings.tool_result_chars, "ends")
    files = data.get("files") or []
    listing = ", ".join(files[:40]) + (" ..." if len(files) > 40 else "")
    content = (f"SKILL {data.get('id') or name} [source: {data.get('source', '?')}, category: {data.get('category', '?')}]"
               f" (instructions only; its scripts were not run)\n"
               f"Other files (load with skill_read): {listing}\n\n{body}")
    return ToolResult(ok=True, content=content, summary=f"loaded {name}", truncated=cut or bool(data.get("truncated")),
                      data={"name": name, "files": len(files)})


async def skill_read(args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
    name = _valid_skill(args)
    rel = str(args.get("path") or "").strip()
    if name is None or not REL_PATH.match(rel) or rel.startswith("/") or ".." in rel.split("/"):
        return _fail("name and a relative path inside the skill folder are required")
    data = await _run_skillctl(ctx, "read", f"--id {shlex.quote(name)} --path {shlex.quote(rel)}")
    if not data.get("ok"):
        return _fail(str(data.get("error") or "read failed"), {"kind": "catalog", "name": name})
    body, cut = clip(str(data.get("content") or ""), ctx.settings.tool_result_chars, "ends")
    return ToolResult(ok=True, content=f"{name}/{rel}\n{body}", summary=f"read {name}/{rel}", truncated=cut)


async def tool_search(args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
    query = str(args.get("query") or "").strip()
    if not QUERY.match(query):
        return _fail("query must be 2-120 plain characters")
    limit = max(1, min(12, int(args.get("limit") or 6)))
    data = await _run_skillctl(ctx, "search", f"--q {shlex.quote(query)} --limit {limit} --kind tool")
    if not data.get("ok"):
        return _fail(str(data.get("error") or "tool search failed"), {"kind": "catalog"})
    lines = []
    for r in data.get("results", []):
        lines.append(f"{r['id']} [{r.get('category')}]: {r.get('title')} - {r.get('description', '')[:160]}")
    body = "\n".join(lines) or "no matching tools in the catalog"
    return ToolResult(ok=True, content=f"{data.get('matches', 0)} catalog matches (metadata only; nothing installed)\n{body}",
                      summary=f"{data.get('matches', 0)} tool matches",
                      data={"matches": data.get("matches", 0),
                            "results": [r.get("id") for r in data.get("results", [])][:10],
                            "runnable": [r.get("id") for r in data.get("results", []) if r.get("runnable")][:10]})


BROWSE_ACTIONS = ("open", "click", "type", "press", "hover", "select", "scroll", "screenshot",
                  "accessibility", "tabs", "new_tab", "switch_tab", "download", "upload", "eval",
                  "wait_for", "text", "html", "cookies", "back", "forward", "reload", "status", "close")
BROWSE_SOCKET = "/tmp/blackthorn_browser/browse.sock"
BROWSE_STORAGE = "/tmp/blackthorn_browser/storage.json"
BROWSE_LOG = "/tmp/bt_browse_daemon.log"


def _browse_request(args: Dict[str, Any]) -> Dict[str, Any]:
    """Translate tool arguments into a controller request."""
    action = str(args.get("action") or "open").lower()
    request: Dict[str, Any] = {
        "action": action,
        "timeout_ms": max(3000, min(90000, int(args.get("timeout_ms") or 25000))),
        "max_chars": int(args.get("max_chars") or 6000),
        "storage": BROWSE_STORAGE,
    }
    for key in ("url", "selector", "text", "value", "script", "key", "path", "state",
                "scroll_px", "wait_ms", "full_page", "download_path", "close_tab", "tab",
                "depth", "cookie", "clear", "submit"):
        if args.get(key) not in (None, ""):
            request[key] = args[key]
    if args.get("screenshot"):
        request["screenshot"] = f"{SCREENSHOT_DIR}/shot-{time.time_ns()}.png"
    return request


# browse.py is 60 KB; re-uploading it on every action cost two round trips per step (about
# 2-3 s of a 4 s call) and the content only changes when the app does. The digest is cached
# per process; a sandbox that lost the file makes the session unreachable, which is the path
# that re-uploads it before starting.
_BROWSE_SYNCED: set = set()


async def _sync_browse_script(ctx: ToolContext, force: bool = False) -> str:
    content = _asset("browse.py")
    digest = hashlib.sha256(content.encode()).hexdigest()
    if force or digest not in _BROWSE_SYNCED:
        await _upload(ctx, "browse.py")
        _BROWSE_SYNCED.add(digest)
    return digest


def _last_json(text: str) -> Optional[Dict[str, Any]]:
    for line in reversed(str(text or "").strip().splitlines()):
        try:
            candidate = json.loads(line)
        except ValueError:
            continue
        if isinstance(candidate, dict) and "ok" in candidate:
            return candidate
    return None


async def _browse_send(ctx: ToolContext, request: Dict[str, Any], timeout: float = 220.0) -> Optional[Dict[str, Any]]:
    """Ask the live browser session, if one is running."""
    payload = base64.b64encode(json.dumps(request).encode()).decode()
    data = await ctx.computer.call(
        "/computer/exec",
        {"command": f"env -u LD_PRELOAD python3 {REMOTE_BIN}/browse.py send {BROWSE_SOCKET} {payload}",
         "timeout_seconds": int(timeout), "cwd": ".", "network": True},
        timeout=timeout + 40, idempotent=True)
    return _last_json(str(data.get("output") or ""))


def _daemon_ready_failure(text: str) -> Optional[str]:
    """Return the reason a session daemon said it could not start, if it said so.

    Without this the tool polls a socket that will never appear for the whole timeout and
    reports "did not start in time", which hides the actual cause (a missing library, no
    disk space) that the daemon had already printed.
    """
    for line in str(text or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if payload.get("action") == "daemon_ready" and payload.get("ok") is False:
            return str(payload.get("error") or "the browser session refused to start")[:300]
    return None


# The model asks for several pages at once. Each of them used to find no session and start a browser of
# its own: the last one kept the socket and the others stayed behind, unused, for their idle time.
_BROWSE_STARTING: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = weakref.WeakKeyDictionary()


async def _browse_start(ctx: ToolContext) -> Dict[str, Any]:
    """Start the session, or use the one that another call started while this one waited."""
    lock = _BROWSE_STARTING.setdefault(asyncio.get_running_loop(), asyncio.Lock())
    waited = lock.locked()
    async with lock:
        if waited:
            probe = await _browse_send(ctx, {"action": "status"}, timeout=60)
            if probe and probe.get("ok"):
                return {"ok": True, "status": probe}
        started = await _browse_launch(ctx)
        # A machine that was restarted, or ran out of memory, took the starting browser with it.
        return await _browse_launch(ctx) if started.get("gone") else started


BROWSE_GONE = "__browser_process_gone__"


async def _browse_launch(ctx: ToolContext, wait_s: float = 420.0) -> Dict[str, Any]:
    """Start the session daemon (it provisions the browser on a cold computer)."""
    options = base64.b64encode(json.dumps(
        {"socket": BROWSE_SOCKET, "idle": 1800, "storage": BROWSE_STORAGE}).encode()).decode()
    # A log of its own for every start: the wait below reads it for a reason to give up, and the reason
    # an earlier start failed is not a reason for this one.
    command = (f"mkdir -p {REMOTE_BIN} {os.path.dirname(BROWSE_SOCKET)} {SCREENSHOT_DIR} && "
               f"{{ mv -f {BROWSE_LOG} {BROWSE_LOG}.1 2>/dev/null; true; }} && "
               f"nohup env -u LD_PRELOAD python3 {REMOTE_BIN}/browse.py serve {options} "
               f"> {BROWSE_LOG} 2>&1 & echo started pid=$!")
    await _sync_browse_script(ctx, force=True)
    # Never without a network: the browser would keep the empty one for as long as it lives.
    launched = await ctx.computer.call("/computer/exec", {"command": command, "timeout_seconds": 60, "cwd": ".",
                                                          "network": True}, timeout=120.0, idempotent=False)
    pid = re.search(r"started pid=(\d+)", str(launched.get("output") or ""))
    # Is it still there? A process that ended without a word used to be waited for until the deadline,
    # seven minutes, and every other page the agent asked for queued behind that wait.
    alive = (f"; grep -qs browse.py /proc/{pid.group(1)}/cmdline || echo {BROWSE_GONE}") if pid else ""
    deadline = time.monotonic() + wait_s
    delay = 2.0
    while time.monotonic() < deadline:
        await asyncio.sleep(delay)
        log = await ctx.computer.call("/computer/exec",
                                      {"command": f"tail -c 4000 {BROWSE_LOG} 2>/dev/null{alive}",
                                       "timeout_seconds": 20, "cwd": "."},
                                      timeout=60.0, idempotent=True)
        failure = _daemon_ready_failure(str(log.get("output") or ""))
        if failure:
            return {"ok": False, "error": failure}
        delay = min(10.0, delay + 1.0)
        probe = await _browse_send(ctx, {"action": "status"}, timeout=60)
        if probe and probe.get("ok"):
            return {"ok": True, "status": probe}
        if probe and probe.get("error_kind") not in (None, "no_session"):
            return {"ok": False, "error": probe.get("error") or "browser session failed to start"}
        if BROWSE_GONE in str(log.get("output") or ""):
            return {"ok": False, "gone": True, "error": "the browser process ended while it was starting"}
    return {"ok": False, "error": "the browser session did not start in time"}


async def browse(args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Drive Camoufox on the computer: one browser, many steps."""
    action = str(args.get("action") or "open").lower()
    if action not in BROWSE_ACTIONS:
        return _fail("action must be one of " + ", ".join(BROWSE_ACTIONS))
    url = str(args.get("url") or "").strip()
    if url and (not url.startswith(("http://", "https://")) or len(url) > 2000):
        return _fail("url must start with http:// or https://")
    if action in ("open", "download") and not url:
        return _fail(f"{action} requires a url")
    if action in ("click", "type", "select", "hover", "wait_for") and not (
            str(args.get("selector") or "").strip() or str(args.get("text") or "").strip()):
        return _fail(f"{action} requires a selector (or text to target)")
    if action == "press" and not str(args.get("key") or "").strip():
        return _fail("press requires a key such as Enter or Tab")
    if action == "eval" and not str(args.get("script") or "").strip():
        return _fail("eval requires a script")
    if action == "upload" and not (str(args.get("selector") or "").strip()
                                   and str(args.get("path") or "").strip()):
        return _fail("upload requires a selector and a path")

    try:
        return await _browse(args, ctx, action, url)
    except Exception as exc:  # noqa: BLE001 - one known reason is named, everything else goes on
        if getattr(exc, "code", "") != "privacy_blocked":
            raise
        return _fail("the browser was not used: the computer's privacy layer is being repaired, and nothing "
                     "is sent to the internet without it. It is repaired automatically; retry in a minute.",
                     {"kind": "privacy_blocked"})


async def _browse(args: Dict[str, Any], ctx: ToolContext, action: str, url: str) -> ToolResult:
    """The validated request, on the live session or on a new one."""
    await _sync_browse_script(ctx)
    request = _browse_request(args)
    notes: List[str] = []

    # Warm path: one round trip to the session that is already running. A session lives for
    # 30 idle minutes, so every step after the first is a sub-second call instead of a browser
    # launch, and — the actual point — the page from the previous step is still there.
    # One request can now cost a challenge-driven rebuild on a fresh exit, so the call is given
    # room to finish rather than being cut off mid-recovery.
    result = await _browse_send(ctx, request, timeout=300.0)
    if result is None or result.get("error_kind") == "no_session":
        started = await _browse_start(ctx)
        if not started.get("ok"):
            return _fail(f"browser session unavailable: {started.get('error')}",
                         {"kind": "browser_session"})
        notes.append("started the browser session")
        result = await _browse_send(ctx, request, timeout=300)
    if result is None:
        return _fail("browser produced no result", {"kind": "browser"})

    if not result.get("ok"):
        kind = str(result.get("error_kind") or "error")
        detail = str(result.get("error") or "")[:300]
        if kind == "no_session":
            return _fail("the browser session was not reachable; retry the call", {"kind": "browser_session"})
        if kind in ("dependency", "error") and ("launch" in detail.lower() or "browser process" in detail.lower()):
            # The browser repairs itself (temp roots, system libraries, bundle refetch) and retries
            # before this point, so a launch error here means the repair did not hold. Say what is
            # wrong in terms the next step can act on, instead of pasting a driver traceback.
            kind = "dependency"
            detail = ("the browser could not start on the computer after automatic repair "
                      f"({detail[:180]}). Notes: {'; '.join(result.get('notes') or [])[:200] or 'none'}")
        # Whatever the browser did to recover travels with the failure: without it an
        # unknown-host error reads as "the site is unreachable" when the real answer may be
        # "the browser was rebuilt on another exit and the name still did not resolve".
        recovery = "; ".join(str(note) for note in (result.get("notes") or []))[:400]
        return _fail(f"browse {kind}: {detail}" + (f" | notes: {recovery}" if recovery else ""),
                     data={"kind": "browser_" + kind, "notes": recovery})

    notes.extend(str(note) for note in (result.get("notes") or []))
    note_text = f" | notes: {'; '.join(notes)}" if notes else ""
    session = result.get("session") or {}
    steps = f" (browser step {session.get('actions')}, session up {session.get('uptime_s')}s)" if session else ""

    if action == "status":
        # The proxy is part of the report: when a page cannot be resolved, the first question is
        # which exit the browser was handed and whether anything is resolving names at all.
        return ToolResult(ok=True, summary=f"browser session live={result.get('live')}",
                          content=(f"Browser session live={result.get('live')} url={result.get('url')} "
                                   f"tabs={result.get('tabs')} steps={result.get('actions')} "
                                   f"uptime={result.get('uptime_s')}s "
                                   f"proxy={result.get('proxy') or 'direct'}{note_text}"),
                          data={"action": "status", "live": result.get("live"), "url": result.get("url"),
                                "proxy": result.get("proxy") or "direct"})
    if action in ("tabs", "download", "close", "cookies", "new_tab", "switch_tab", "press",
                  "hover", "select", "upload", "wait_for", "back", "forward", "reload"):
        body = json.dumps({k: v for k, v in result.items() if k not in ("notes", "session")},
                          ensure_ascii=False)
        return ToolResult(ok=True, content=body[:4000],
                          summary=f"browser {action}{steps}",
                          data={"action": action, **{k: result.get(k) for k in ("path", "bytes", "closed",
                                                                                "count", "tab_index")
                                                     if k in result}})
    if action in ("text", "html", "eval"):
        key = {"text": "text", "html": "html", "eval": "value"}[action]
        value = result.get(key)
        rendered = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        rendered = clip(rendered or "", ctx.settings.tool_result_chars, "ends")[0]
        return ToolResult(ok=True, content=f"{result.get('url') or ''}{note_text}\n\n{rendered}",
                          summary=f"browser {action}{steps}", data={"action": action})

    text, _cut = clip(str(result.get("text") or ""), ctx.settings.tool_result_chars, "ends")
    links = "\n".join(f"- {l.get('text') or '(no text)'} {l.get('href')}" for l in (result.get("links") or [])[:15])
    shot = f"\nScreenshot saved: {result['screenshot']}" if result.get("screenshot") else ""
    captcha = result.get("captcha") or {}
    challenge = (f"\nCAPTCHA/challenge detected: {', '.join(captcha.get('kinds') or [])}. "
                 f"{captcha.get('note', '')}" if captcha.get("present") else "")
    accessibility = (f"\nAccessibility snapshot:\n{json.dumps(result.get('accessibility'), ensure_ascii=False)[:1800]}"
                     if result.get("accessibility") else "")
    exit_note = ""
    if str(result.get("exit")) == "direct":
        exit_note = "\nExit: direct - this page was fetched outside the privacy layer."
    content = (f"{result.get('title')}\nURL: {result.get('final_url')} (HTTP {result.get('status')})"
               f"{note_text}{steps}{shot}{challenge}{accessibility}{exit_note}\n\n{text}\n\nLinks:\n{links}")
    return ToolResult(ok=True, content=content,
                      summary=f"browsed {result.get('final_url') or url}{steps}",
                      data={"action": action, "url": result.get("final_url"), "status": result.get("status"),
                            "exit": result.get("exit")})


async def cyber_run(args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Install (once) and execute a catalogued security tool on the computer."""
    raw_id = str(args.get("tool_id") or args.get("id") or "").strip()
    # A model that asks for "Nuclei" or "web_attack.Nuclei" means the same catalogued tool as
    # "tool:web_attack.Nuclei". Refusing the shorthand turned a one-character difference into a
    # dead end, so the prefix is added here and the registry resolves the rest.
    tool_id = raw_id if raw_id.startswith("tool:") else "tool:" + raw_id
    if not TOOL_ID.match(tool_id):
        return _fail("tool_id must be a registry id such as tool:web_attack.Nuclei "
                     "(find one with tool_search)", {"kind": "invalid", "tool_id": raw_id[:120]})
    raw_args = str(args.get("args") or "").strip()
    if raw_args and not TOOL_ARGS.match(raw_args):
        return _fail("args may contain only plain command-line characters (no quotes, semicolons or redirects)",
                     {"kind": "invalid"})
    timeout = max(10, min(1800, int(args.get("timeout_seconds") or 300)))
    flags = f"--id {shlex.quote(tool_id)} --timeout {timeout}"
    if raw_args:
        # shlex.quote leaves a leading dash alone ("--help" needs no quoting), and argparse then
        # reads the value as an option: every tool run with a flag failed with "expected one
        # argument". The --opt=value form keeps the value attached whatever it starts with.
        flags += f" --args={shlex.quote(raw_args)}"
    data = await _run_skillctl(ctx, "run", flags, timeout=timeout + 120)
    status = str(data.get("status") or "")
    if not data.get("ok"):
        detail = data.get("error") or data.get("output") or "tool execution failed"
        # The install transcript is the actionable part: it is what says a lock was held, a
        # package was absent, or a download was refused. Omitting it left the model guessing.
        tried = data.get("install") or []
        tail = ""
        if isinstance(tried, list) and tried:
            last = [t for t in tried if isinstance(t, dict) and t.get("output")] or []
            if last:
                tail = "\ninstall output (last step, exit " + str(last[-1].get("exit_code")) + "):\n" \
                       + str(last[-1]["output"])[-700:]
            else:
                tail = "\ninstall steps: " + ", ".join(
                    f"{t.get('phase')}:exit {t.get('exit_code')}" for t in tried if isinstance(t, dict))[:400]
        return ToolResult.failure(f"cyber_run {tool_id} [{status or 'error'}]: {str(detail)[:600]}{tail}",
                                  hint="Search for another tool, or load the matching skill for a manual procedure.",
                                  data={"kind": "tool_failed", "status": status, "tool_id": tool_id,
                                        "binary": data.get("binary"), "exit_code": data.get("exit_code"),
                                        "installed_now": data.get("installed_now")})
    body, cut = clip(str(data.get("output") or "(no output)"), ctx.settings.tool_result_chars, "ends")
    installed_note = "\ninstalled on this run (as root)" if data.get("installed_now") else ""
    return ToolResult(ok=True, content=(f"{data.get('title') or tool_id} [{status}] on the computer "
                                        f"(exit {data.get('exit_code')}, {data.get('seconds')}s){installed_note}\n"
                                        f"$ {data.get('command')}\n{body}"),
                      summary=f"{tool_id} {status} exit={data.get('exit_code')}",
                      truncated=cut, data={"exit_code": data.get("exit_code"), "tool_id": tool_id,
                                           "status": status, "output": body[:2000]})


async def cyber_preflight(args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Report which catalogued binaries are already available on this computer."""
    data = await _run_skillctl(ctx, "preflight", "", timeout=300)
    if not data.get("ok"):
        return _fail(str(data.get("error") or "preflight failed"), {"kind": "registry"})
    counts = data.get("counts") or {}
    missing = data.get("missing") or []
    body = (f"registry root: {data.get('root')}\n"
            f"skills: {counts.get('skills')} (anthropic {counts.get('by_source', {}).get('anthropic')}, "
            f"claude-red {counts.get('by_source', {}).get('claude-red')}); tools: {counts.get('tools')}\n"
            f"binaries present: {data.get('binaries_present')}/{data.get('binaries_checked')}\n"
            f"missing (first 40): {', '.join(missing[:40]) or 'none'}")
    return ToolResult(ok=True, content=body, summary=f"{data.get('binaries_present')} binaries ready",
                      data={"counts": counts})


SAMPLE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")


async def sample_triage(args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Inspect an uploaded sample without running it; no VM is claimed."""
    sample_id = str(args.get("sample_id") or "")
    if not SAMPLE_ID.fullmatch(sample_id) or sample_id in (".", ".."):
        return _fail("sample_id must be one file name in malware_samples/ (no path separators)")
    await _upload(ctx, "sample_triage.py")
    cmd = f"python3 {REMOTE_BIN}/sample_triage.py --analyze {shlex.quote(sample_id)}"
    data = await ctx.computer.call("/computer/exec", {"command": cmd, "timeout_seconds": 45, "cwd": "."},
                                   timeout=65.0, idempotent=True)
    try:
        result = json.loads(str(data.get("output") or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        return _fail("static triage returned no result", {"kind": "triage"})
    if not result.get("ok"):
        return _fail(str(result.get("error") or "static triage failed"), {"kind": "triage"})
    content = (f"Read-only static sample metadata: {sample_id}\n"
               f"Format: {result['format']} ({result['architecture']})\n"
               f"Size: {result['bytes']} bytes; SHA-256: {result['sha256']}\n"
               f"First-64-KiB entropy: {result['entropy_first_64k']}; URL-like count: {result['url_like_count']}\n"
               "No sample was executed. Dynamic Linux/Windows malware analysis requires a separate "
               "verified VM isolation host; this production computer is not one.")
    return ToolResult(ok=True, content=content, summary=f"static triage of {sample_id}",
                      data={"sha256": result["sha256"], "format": result["format"], "dynamic_execution_allowed": False})


async def malware_analyzer_submit(args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Explicit, PUBLIC remote submission; only the chosen quarantine basename is read."""
    from .. import malware_analyzer as remote
    sample_id = str(args.get("sample_id") or "")
    if not SAMPLE_ID.fullmatch(sample_id) or sample_id in (".", ".."):
        return _fail("sample_id must be a single file in malware_samples/")
    # Fail before requesting *any* sample data if the VPN has not been established.
    try:
        preflight = await remote.EGRESS.client()
        await preflight.aclose()
    except remote.EgressUnavailable as exc:
        return _fail(str(exc), {"kind": "vpn_unavailable"})
    try:
        data = await ctx.computer.call("/computer/read_sample", {"sample_id": sample_id}, timeout=120, idempotent=True)
        if not data.get("ok"):
            return _fail(str(data.get("error") or "quarantined sample not readable"))
        raw = base64.b64decode(data["fileBase64"], validate=True)
        import hashlib
        if len(raw) != data.get("bytes") or hashlib.sha256(raw).hexdigest() != data.get("sha256"):
            return _fail("sample changed during transfer; no remote upload was sent")
        result = await remote.submit_public(raw)
    except (remote.EgressUnavailable, ValueError, KeyError) as exc:
        return _fail(f"Remote public submission not confirmed ({type(exc).__name__})", {"kind": "remote_unavailable"})
    # The remote service, not this computer, decides whether to detonate or deduplicate.
    body, cut = clip(json.dumps(result, sort_keys=True, ensure_ascii=True), ctx.settings.tool_result_chars, "head")
    return ToolResult(ok=True, content=f"PUBLIC MalwareAnalyzer submission accepted; local sample was never executed.\n{body}",
                      summary=f"public remote submission {result['sha256'][:12]}",
                      data={"sha256": result["sha256"], "public": True}, truncated=cut)


async def malware_analyzer_report(args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Public report lookup by SHA-256 via verified VPN; no local file access."""
    from .. import malware_analyzer as remote
    sha256 = str(args.get("sha256") or "")
    if not remote.HASH.fullmatch(sha256):
        return _fail("sha256 must be a 64-character hex digest")
    try:
        result = await remote.request_report(sha256)
    except remote.EgressUnavailable as exc:
        return _fail(str(exc), {"kind": "remote_unavailable"})
    attributes = result.get("data", {}).get("attributes", {}) if isinstance(result.get("data"), dict) else {}
    if not isinstance(attributes, dict):
        attributes = {}
    # Lead with the verdict and degraded status; a huge behavior/strings array must not
    # clip the only information needed to judge whether actual detonation happened.
    view = {key: attributes.get(key) for key in (
        "visibility", "analyzedAt", "verdict", "dynamicDegraded", "dynamicDegradedReason",
        "staticDegraded", "fileType", "sizeBytes", "engineStats", "attack") if key in attributes}
    for key in ("behavior", "iocs"):
        if key in attributes:
            view[key] = json.dumps(attributes[key], ensure_ascii=True)[:650]
    body, cut = clip(json.dumps(view or result, sort_keys=False, ensure_ascii=True), ctx.settings.tool_result_chars, "head")
    note = "Dynamic analysis was degraded; do not claim verified detonation. " if attributes.get("dynamicDegraded") else ""
    return ToolResult(ok=True, content=f"MalwareAnalyzer public report for {sha256}. {note}\n{body}",
                      summary=f"public report {sha256[:12]}", data={"sha256": sha256}, truncated=cut)


def specs() -> List[ToolSpec]:
    return [
        ToolSpec("malware_analyzer_submit",
                 "Submit one selected file in malware_samples/ to MalwareAnalyzer for PUBLIC remote analysis. "
                 "Only call for files authorised for public release. Never runs a sample locally. "
                 "Requires a verified Proton WireGuard exit; fails closed if unavailable. "
                 "A successful submission is not proof of dynamic detonation; fetch the report by hash.",
                 {"type": "object", "properties": {"sample_id": {"type": "string", "minLength": 1, "maxLength": 80}},
                  "required": ["sample_id"]}, malware_analyzer_submit, timeout=190.0, kind="net",
                 describe=lambda a: str(a.get("sample_id") or "")),
        ToolSpec("malware_analyzer_report",
                 "Fetch a PUBLIC MalwareAnalyzer report by SHA-256 over verified Proton VPN. "
                 "Report may still be pending or absent; never claim a dynamic verdict without evidence.",
                 {"type": "object", "properties": {"sha256": {"type": "string", "minLength": 64, "maxLength": 64}},
                  "required": ["sha256"]}, malware_analyzer_report, timeout=140.0, kind="net",
                 describe=lambda a: str(a.get("sha256") or "")[:12]),
        ToolSpec("sample_triage",
                 "Read-only static analysis of an uploaded PE, ELF or script in malware_samples/ on the computer. "
                 "Returns bounded metadata and SHA-256. Never executes samples; there is no VM on the production computer.",
                 {"type": "object", "properties": {
                     "sample_id": {"type": "string", "minLength": 1, "maxLength": 80}},
                  "required": ["sample_id"]},
                 sample_triage, timeout=75.0, describe=lambda a: str(a.get("sample_id") or "")),
        ToolSpec("skill_search",
                 "Find cybersecurity skills (step-by-step playbooks) by keyword. Returns names and one-line descriptions only. "
                 "Use it before a security task, then skill_load the best match.",
                 {"type": "object", "properties": {
                     "query": {"type": "string", "minLength": 2, "maxLength": 120},
                     "limit": {"type": "integer", "minimum": 1, "maximum": 15, "default": 8}},
                  "required": ["query"]},
                 skill_search, timeout=330.0, describe=lambda a: str(a.get("query") or "")),
        ToolSpec("skill_load",
                 "Load one skill's instructions by exact id from skill_search (e.g. anthropic:triaging-security-incident "
                 "or claude-red:offensive-osint). Documents are read, not executed. Authorised work only.",
                 {"type": "object", "properties": {
                     "id": {"type": "string", "minLength": 3, "maxLength": 160},
                     "name": {"type": "string", "minLength": 3, "maxLength": 121}},
                  "required": []},
                 skill_load, timeout=330.0, describe=lambda a: str(a.get("name") or "")),
        ToolSpec("skill_read",
                 "Read one reference file inside a loaded skill folder (for example references/api-reference.md).",
                 {"type": "object", "properties": {
                     "id": {"type": "string", "minLength": 3, "maxLength": 160},
                     "name": {"type": "string", "minLength": 3, "maxLength": 121},
                     "path": {"type": "string", "minLength": 1, "maxLength": 200}},
                  "required": ["path"]},
                 skill_read, timeout=330.0, describe=lambda a: f"{a.get('name', '')}/{a.get('path', '')}"),
        ToolSpec("tool_search",
                 "Search the executable security tool catalog (183 tools across the three integrated repositories; "
                 "metadata only: category, description, runnability). Nothing is installed or run by this search. "
                 "Use cyber_run with the returned id to execute one.",
                 {"type": "object", "properties": {
                     "query": {"type": "string", "minLength": 2, "maxLength": 120},
                     "limit": {"type": "integer", "minimum": 1, "maximum": 12, "default": 6}},
                  "required": ["query"]},
                 tool_search, timeout=330.0, describe=lambda a: str(a.get("query") or "")),
        ToolSpec("cyber_run",
                 "Install (only if needed, once) and execute one catalogued security tool on the computer, e.g. "
                 "tool:web_attack.Nuclei with args '-u https://target.example'. Returns the real exit code and output. "
                 "Only for systems you are authorised to test.",
                 {"type": "object", "properties": {
                     "tool_id": {"type": "string", "minLength": 6, "maxLength": 160},
                     "args": {"type": "string", "maxLength": 500, "default": ""},
                     "timeout_seconds": {"type": "integer", "minimum": 10, "maximum": 1800, "default": 300}},
                  "required": ["tool_id"]},
                 cyber_run, timeout=1900.0, kind="exec",
                 describe=lambda a: str(a.get("tool_id") or "")),
        ToolSpec("cyber_preflight",
                 "Show the cybersecurity registry state on the computer: skill/tool counts per source and which "
                 "binaries are already installed. Call before a long security engagement.",
                 {"type": "object", "properties": {}}, cyber_preflight, timeout=330.0,
                 describe=lambda a: "registry preflight"),
        ToolSpec("browse",
                 "Control the Camoufox stealth browser on the computer. One browser stays open between calls, so you "
                 "can drive it step by step: open a page, then click/type/press/select/hover on it, read it back with "
                 "text/html/eval, and open extra tabs — each call acts on the same live session (no url needed after "
                 "open). open returns title, URL, status, visible text, links and any bot-challenge; eval runs "
                 "JavaScript and returns its value; cookies reads/writes the session cookies (logins persist); "
                 "screenshot saves a PNG; accessibility returns a bounded accessibility tree; download saves a file; "
                 "upload fills a file input; status reports the live session. Use web_search for plain research and "
                 "browse for JavaScript pages, logins, forms and multi-step workflows.",
                 {"type": "object", "properties": {
                     "url": {"type": "string", "maxLength": 2000,
                             "description": "Page to open. Optional on most actions; omit after open to stay put."},
                     "action": {"type": "string", "enum": list(BROWSE_ACTIONS), "default": "open"},
                     "selector": {"type": "string", "maxLength": 300,
                                  "description": "CSS selector of the element to act on."},
                     "text": {"type": "string", "maxLength": 4000,
                              "description": "For type: the text to enter. For click/hover/wait_for: visible text to target."},
                     "value": {"type": "string", "maxLength": 500, "description": "Option value for select."},
                     "script": {"type": "string", "maxLength": 4000, "description": "JavaScript for eval."},
                     "key": {"type": "string", "maxLength": 40, "description": "Key name for press, e.g. Enter, Tab, Escape."},
                     "path": {"type": "string", "maxLength": 500, "description": "Local file path for upload."},
                     "cookie": {"type": "object", "description": "Cookie to set, e.g. {name, value}. Domain/url is filled in."},
                     "clear": {"type": "boolean", "default": False, "description": "With cookies: clear the jar."},
                     "tab": {"type": "integer", "minimum": 0, "maximum": 50, "description": "Tab index for switch_tab."},
                     "submit": {"type": "boolean", "default": False},
                     "scroll_px": {"type": "integer", "minimum": -20000, "maximum": 20000, "default": 800},
                     "wait_ms": {"type": "integer", "minimum": 0, "maximum": 15000},
                     "download_path": {"type": "string", "maxLength": 300},
                     "close_tab": {"type": "integer", "minimum": 0, "maximum": 50},
                     "full_page": {"type": "boolean", "default": False},
                     "max_chars": {"type": "integer", "minimum": 500, "maximum": 20000, "default": 6000},
                     "timeout_ms": {"type": "integer", "minimum": 3000, "maximum": 90000, "default": 25000},
                     "screenshot": {"type": "boolean", "default": False}},
                  "required": []},
                 browse, timeout=900.0, kind="net", describe=lambda a: str(a.get("url") or a.get("action") or "")),
    ]
