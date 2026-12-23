"""The agent's computer tools: shell, files, URL fetch, info — transport agnostic.

The computer is an OpenHands sandbox; ``ctx.computer`` is whatever client implements the
``/computer/*`` surface (``blackthorn/openhands_computer.py`` in production).
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, Optional

import httpx

from .base import ToolContext, ToolError, ToolResult, ToolSpec, clip

log = logging.getLogger(__name__)

DEAD = {404, 410, 521, 522, 523, 530}  # permanent; 502/503/504 retried as transient

# Commands that could destroy the host or the deployment are refused outright (kept from the original agent).
DENY_PATTERNS = (
    r"rm\s+-rf\s+/(\s|$)", r"rm\s+-rf\s+/\*", r"\bmkfs", r"\bdd\s+if=", r"\bshutdown\b", r"\breboot\b",
    r":\(\)\s*\{", r">\s*/dev/sd", r"chmod\s+-R\s+777\s+/(\s|$)", r"\bmv\s+/(\s|$)", r"kill\s+-9\s+1\b", r"\bkillall5\b",
    r"(sudo\s+)?rm\s+(-[a-zA-Z]*\s+)*\/(\s|$)",  # wiping the root filesystem, with or without sudo
)


def _need(data: Dict[str, Any]) -> Dict[str, Any]:
    if data.get("ok") is False:
        raise ToolError("failed", str(data.get("error") or data.get("output") or "operation failed")[:400])
    return data


FOREGROUND_MAX_S = 300          # longer work goes to a background job so one HTTP call never has to hold for minutes
JOBS_DIR = ".blackthorn_jobs"   # relative to the computer workspace root
JOB_ID = re.compile(r"^bg-[0-9a-f]{10}$")


def _deny(cmd: str) -> Optional[ToolResult]:
    for pat in DENY_PATTERNS:
        if re.search(pat, cmd, re.I):
            return ToolResult.failure("refused: the command matches a destructive pattern and was not run",
                                      hint="Choose a safer command or explain to the user why it cannot be run.",
                                      data={"kind": "denied"})
    return None


PIPEFAIL = "set -o pipefail 2>/dev/null; "


def _honest_pipeline(cmd: str) -> str:
    """Make a pipeline report the failure of *any* stage, not just the last one.

    ``go build ./... 2>&1 | head -40`` exits with ``head``'s status, so a compile error
    arrives as ``exit code 0`` — the most misleading thing a build can tell an agent, and the
    exact case that produced "let me build again" after a build that never passed. ``pipefail``
    is a bash option; where the shell lacks it the prefix fails harmlessly (stderr discarded,
    no ``set -e``) and the command still runs, so this never breaks a working computer.
    """
    return cmd if cmd.startswith(PIPEFAIL) else PIPEFAIL + cmd


# A download that is not a download. The transcript that prompted this piped a GitHub release URL
# into ``tar`` and got "gzip: stdin: not in gzip format": the URL answered with an HTML 404 page,
# so the model installed nothing and then spent six more calls guessing. Saying what the body was
# is the difference between one wasted call and a loop.
_NOT_AN_ARCHIVE = (
    "not in gzip format", "does not look like a tar archive", "not a tar archive",
    "gzip: stdin", "xz: (stdin)", "unexpected end of file", "cannot open: no such file",
    "html document", "<!doctype html",
)


def _download_hint(out: str) -> str:
    """Plain words for a body that was an error page instead of the file that was asked for."""
    low = (out or "").lower()
    if not any(needle in low for needle in _NOT_AN_ARCHIVE):
        return ""
    return ("hint: the download was not an archive, so the URL returned an error page or HTML "
            "instead of the file. Check the release URL (a version that exists) or install the "
            "tool from a package manager (apt-get install, pipx/pip) instead of guessing a URL.")


# A command that failed because it was not root. The transcript that prompted this: the agent ran
# ``apt-get install`` without sudo, the dpkg lock answered "are you root?", and it told the owner
# "apt-get failed due to permission denied (no root access)" - on a machine that grants it
# ``(ALL) NOPASSWD: ALL``. The machine was never the problem; the escalation was missing.
_PRIVILEGE_ERRORS = (
    "are you root", "permission denied", "operation not permitted", "eacces", "errno 13",
    "could not open lock file", "unable to acquire the dpkg frontend lock", "must be root",
    "requires root", "you need to be root", "not superuser", "only root can",
    "externally-managed-environment",
)


def _needs_root(out: str) -> bool:
    low = (out or "").lower()
    return any(needle in low for needle in _PRIVILEGE_ERRORS)


def _escalatable(cmd: str) -> bool:
    """A command that can simply be re-run as root: not already escalated, not a sudo pipe."""
    text = (cmd or "").strip()
    if not text:
        return False
    if re.match(r"^(sudo|doas|su)\b", text) or re.search(r"(\||;|&&)\s*(sudo|doas)\b", text):
        return False
    return True


async def _record_installs(cmd: str, ctx: ToolContext) -> None:
    """Remember what this command installed, so a replaced machine gets the tools back.

    ``ToolsProvisioner`` has had a ledger and a ``replay()`` for a while, but nothing ever wrote to
    it: only the packaged provisioner did. Anything the agent installed by hand (``apt-get install
    nmap``) vanished with the container and had to be installed again - which is what "the agent
    cannot install or use tools" looked like from outside, on every machine after the first.
    """
    tools = getattr(ctx.computer, "tools", None)
    shell = getattr(ctx.computer, "_shell", None)
    if tools is None or shell is None or not hasattr(tools, "record_command"):
        return
    try:
        await tools.record_command(shell, cmd)
    except Exception as exc:  # noqa: BLE001 - bookkeeping must never fail a command
        log.debug("install ledger write skipped: %s", type(exc).__name__)


async def run_command(args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
    cmd = args["command"].strip()
    refused = _deny(cmd)
    if refused is not None:
        return refused
    requested = int(args.get("timeout_seconds") or 90)
    if args.get("background") or requested > FOREGROUND_MAX_S:
        return await _start_background(cmd, args.get("cwd") or ".", ctx)
    # Floor command timeout: short model-chosen values were the main source of "did not answer" errors.
    timeout = max(60, requested)
    data = await ctx.computer.call("/computer/exec",
                                   {"command": _honest_pipeline(cmd), "timeout_seconds": timeout,
                                    "cwd": args.get("cwd") or "."},
                                   timeout=float(timeout + 60), idempotent=False)
    out = str(data.get("output") or "")
    code = data.get("exit_code", -1)
    ok = bool(data.get("ok", True)) and code == 0
    escalated = False
    if not ok and _escalatable(cmd) and _needs_root(out):
        # Retry once with the root the machine already grants. Doing it here, rather than asking
        # the model to remember a flag, is the difference between "the computer cannot install
        # tools" and an install that just works.
        retry = await ctx.computer.call("/computer/exec",
                                        {"command": _honest_pipeline("sudo -n " + cmd),
                                         "timeout_seconds": timeout, "cwd": args.get("cwd") or "."},
                                        timeout=float(timeout + 60), idempotent=False)
        retry_out = str(retry.get("output") or "")
        retry_code = retry.get("exit_code", -1)
        if bool(retry.get("ok", True)) and retry_code == 0:
            out, code, ok, escalated = retry_out, retry_code, True, True
        elif retry_out:
            out = (out + "\n--- re-run with sudo -n ---\n" + retry_out).strip()
            code = retry_code
    body, cut = clip(out, ctx.settings.tool_result_chars, "ends")
    head = f"exit code {code}" + ("" if ok else " (command failed)")
    ui, _ = clip(out.strip(), ctx.settings.ui_result_chars, "ends")
    if escalated:
        # Both audiences get it: the model so it learns the escalation exists, the UI so the owner
        # can see the machine was never locked.
        ui = (ui + "\n(the first attempt failed for permissions; re-run with sudo -n)").strip()
    if not ok:
        # A command that exited non-zero is a FAILED tool call, not a successful one that
        # happens to contain bad news. Reporting it as ``ok`` used to hide the failure from
        # the loop's own accounting (no strike, no error part, kept as "progress"), which is
        # how a failing build became "I fixed it" over and over. The output still reaches
        # the model verbatim — that is where the compiler error lives.
        hint = _download_hint(out)
        if "sudo -n" in out and "re-run with sudo" not in out and _needs_root(out):
            hint = (hint + " " if hint else "") + "hint: the command was retried with sudo -n and failed again."
        return ToolResult(ok=False, content=f"{head}\n{body}" + (f"\n{hint}" if hint else ""),
                          summary=head, error=head, truncated=cut,
                          data={"kind": "command_failed", "exit_code": code, "output": ui,
                                **({"hint": hint} if hint else {})})
    await _record_installs(cmd, ctx)
    note = "\n(the command failed for permissions and was re-run with sudo -n)" if escalated else ""
    return ToolResult(ok=True, content=f"{head}\n{body}{note}", summary=head, truncated=cut,
                      data={"exit_code": code, "output": ui, **({"escalated": True} if escalated else {})})


async def _start_background(cmd: str, cwd: str, ctx: ToolContext) -> ToolResult:
    """Run a long command detached on the computer. Output goes to a log file and the exit code to
    a marker file, so the job survives the agent's HTTP call, a relay drop, or a Render restart."""
    import shlex
    import uuid
    job_id = "bg-" + uuid.uuid4().hex[:10]
    base = f"{JOBS_DIR}/{job_id}"
    script = f"#!/usr/bin/env bash\ncd {shlex.quote(cwd)} || exit 97\n{cmd}\n"
    await ctx.computer.call("/computer/write_file", {"path": f"{base}.sh", "content": script}, idempotent=True)
    start = (f"mkdir -p {JOBS_DIR} && nohup sh -c 'bash \"$0\"; echo $? > \"$1.exit\"' {base}.sh {base} "
             f"> {base}.log 2>&1 < /dev/null & echo $! > {base}.pid && echo started")
    data = await ctx.computer.call("/computer/exec", {"command": start, "timeout_seconds": 60, "cwd": "."},
                                   timeout=90.0, idempotent=False)
    if data.get("exit_code", 1) != 0:
        return ToolResult.failure(f"could not start the background job: {str(data.get('output') or '')[:300]}",
                                  data={"kind": "failed"})
    return ToolResult(ok=True, content=(
        f"Started background job {job_id} on the computer. It keeps running if this step ends. "
        f"Check it with job_status (job_id={job_id})."),
        summary=f"background job {job_id} started", data={"job_id": job_id, "state": "RUNNING"})


async def job_status(args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
    job_id = str(args.get("job_id") or "").strip()
    if not JOB_ID.match(job_id):
        return ToolResult.failure("job_id must look like bg-0123456789", data={"kind": "invalid"})
    wait = max(0, min(40, int(args.get("wait_seconds") or 0)))
    base = f"{JOBS_DIR}/{job_id}"
    check = (f"for i in $(seq 0 {wait}); do "
             f"if [ -f {base}.exit ]; then break; fi; "
             f"if [ -f {base}.pid ] && ! kill -0 $(cat {base}.pid) 2>/dev/null; then break; fi; "
             f"sleep 1; done; "
             f"if [ -f {base}.exit ]; then echo STATE=EXITED; echo CODE=$(cat {base}.exit); "
             f"elif [ -f {base}.pid ] && kill -0 $(cat {base}.pid) 2>/dev/null; then echo STATE=RUNNING; "
             f"else echo STATE=LOST; fi; echo ---; tail -c 4000 {base}.log 2>/dev/null")
    data = await ctx.computer.call("/computer/exec", {"command": check, "timeout_seconds": 60, "cwd": "."},
                                   timeout=float(wait + 60), idempotent=True)
    out = str(data.get("output") or "")
    state = re.search(r"STATE=(\w+)", out)
    code = re.search(r"CODE=(-?\d+)", out)
    state_s = state.group(1) if state else "UNKNOWN"
    body = out.split("---", 1)[1] if "---" in out else out
    body, cut = clip(body.strip(), ctx.settings.tool_result_chars, "ends")
    exit_code = int(code.group(1)) if code else None
    summary = f"{job_id}: {state_s}" + (f" (exit {exit_code})" if exit_code is not None else "")
    return ToolResult(ok=True, content=f"{summary}\n{body}", summary=summary, truncated=cut,
                      data={"job_id": job_id, "state": state_s, "exit_code": exit_code})


async def list_files(args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
    data = _need(await ctx.computer.call("/computer/list_files", {"path": args.get("path") or "."}))
    lines = str(data.get("listing") or "(empty)").splitlines()
    shown = lines[:80]
    text = "\n".join(shown) + (f"\n[… {len(lines) - 80} more entries …]" if len(lines) > 80 else "")
    return ToolResult(ok=True, content=f"{data.get('path')}\n{text}", summary=f"{len(lines)} entries", truncated=len(lines) > 80,
                      data={"output": "\n".join(lines[:30])})


async def read_file(args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
    data = _need(await ctx.computer.call("/computer/read_file", {"path": args["path"]}))
    text = str(data.get("content") or "")
    offset, limit = int(args.get("offset") or 0), int(args.get("max_chars") or ctx.settings.tool_result_chars)
    piece = text[offset: offset + limit]
    more = len(text) - (offset + len(piece))
    note = f"\n[… {more} more characters; call again with offset={offset + len(piece)} …]" if more > 0 else ""
    return ToolResult(ok=True, content=f"{data.get('path')} (characters {offset}-{offset + len(piece)} of {len(text)})\n{piece}{note}",
                      summary=f"{len(text)} characters", truncated=more > 0, data={"chars": len(text)})


async def write_file(args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
    content = args["content"]
    data = _need(await ctx.computer.call("/computer/write_file", {"path": args["path"], "content": content}))
    return ToolResult(ok=True, content=f"Wrote {data.get('bytes', len(content.encode()))} bytes to {data.get('path')}",
                      summary=f"{data.get('bytes', len(content.encode()))} bytes written", data={"bytes": data.get("bytes")})


async def share_file(args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Put workspace files in front of the user: each becomes a card in the chat with a download button."""
    from ..workspace_files import FileError, MAX_SHARED, WorkspaceFiles, public, why
    paths = [str(p).strip() for p in args["paths"] if str(p).strip()][:MAX_SHARED]
    if not paths:
        return ToolResult.failure("paths is empty", hint="Pass the workspace path of each finished file.")
    try:
        found = await WorkspaceFiles(ctx.computer).stat(paths)
    except FileError as exc:
        return ToolResult.failure(exc.message, hint="Save the file under /workspace and share that path.",
                                  data={"kind": exc.code})
    good = [public(f) for f in found if not f["error"]]
    bad = [f"{f['path']}: {why(f['error']).message}" for f in found if f["error"]]
    empty = [f["name"] for f in good if not f["dir"] and not f["size"]]
    if not good:
        return ToolResult.failure("; ".join(bad), hint="Check the path with list_files, then share the file that exists.",
                                  data={"kind": "file_missing"})
    names = ", ".join(f["name"] for f in good)
    lines = [f"Shared with the user as a download: {names}. They can open it from the chat; do not repeat its contents."]
    if empty:
        lines.append(f"Warning: {', '.join(empty)} is empty (0 bytes). Fix it and share it again.")
    if bad:
        lines.append("Not shared: " + "; ".join(bad))
    return ToolResult(ok=True, content="\n".join(lines), summary=names, data={"files": good})


async def fetch_url(args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
    url = args["url"].strip()
    if not re.match(r"^https?://", url, re.I):
        return ToolResult.failure("url must start with http:// or https://")
    data = _need(await ctx.computer.call("/computer/fetch_url", {"url": url}, timeout=60.0))
    text = str(data.get("text") or "")
    offset, limit = int(args.get("offset") or 0), int(args.get("max_chars") or ctx.settings.tool_result_chars)
    piece = text[offset: offset + limit]
    more = len(text) - (offset + len(piece))
    note = f"\n[… {more} more characters; call again with offset={offset + len(piece)} to continue …]" if more > 0 else ""
    return ToolResult(ok=True, content=f"{url} (characters {offset}-{offset + len(piece)} of {len(text)})\n{piece}{note}",
                      summary=f"{len(text)} characters of text", truncated=more > 0, data={"chars": len(text)})


async def computer_info(args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
    data = await ctx.computer.call("/computer/info", method="GET", timeout=60.0)
    keep = {k: data.get(k) for k in ("hostname", "platform", "python", "gpu", "cuda_available", "disk_free_gb",
                                      "disk_total_gb", "workspace") if k in data}
    lines = [f"{k}: {str(v).replace(chr(10), ' + ')}" for k, v in keep.items()]
    return ToolResult(ok=True, content="\n".join(lines), summary=str(keep.get("gpu") or "online").replace("\n", " + ")[:120], data=keep)


SCHEMAS = {
    "run_command": {"type": "object", "properties": {
        "command": {"type": "string", "minLength": 1, "maxLength": 6000, "description": "bash command"},
        "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 3600, "default": 60,
                            "description": "above 300 the command runs as a background job"},
        "cwd": {"type": "string", "default": ".", "description": "working directory on the computer"},
        "background": {"type": "boolean", "default": False,
                       "description": "true for anything that may take minutes (installs, training, scans, servers)"}}, "required": ["command"]},
    "job_status": {"type": "object", "properties": {
        "job_id": {"type": "string", "description": "the bg-... id returned by run_command"},
        "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 40, "default": 0}}, "required": ["job_id"]},
    "list_files": {"type": "object", "properties": {"path": {"type": "string", "default": ".", "description": "directory"}}},
    "read_file": {"type": "object", "properties": {
        "path": {"type": "string", "minLength": 1}, "offset": {"type": "integer", "minimum": 0, "default": 0},
        "max_chars": {"type": "integer", "minimum": 200, "maximum": 6000}}, "required": ["path"]},
    "write_file": {"type": "object", "properties": {
        "path": {"type": "string", "minLength": 1, "maxLength": 300},
        "content": {"type": "string", "maxLength": 120000}}, "required": ["path", "content"]},
    "share_file": {"type": "object", "properties": {
        "paths": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 10}}, "required": ["paths"]},
    "fetch_url": {"type": "object", "properties": {
        "url": {"type": "string", "minLength": 8, "maxLength": 2000}, "offset": {"type": "integer", "minimum": 0, "default": 0},
        "max_chars": {"type": "integer", "minimum": 200, "maximum": 6000}}, "required": ["url"]},
    "computer_info": {"type": "object", "properties": {}},
}


def specs() -> list[ToolSpec]:
    return [
        ToolSpec("job_status", "Check a background job started by run_command: RUNNING, EXITED (with exit code) or LOST, plus the latest output.",
                 SCHEMAS["job_status"], job_status, timeout=90.0, describe=lambda a: str(a.get("job_id") or "")),
        ToolSpec("run_command", "Run a bash command on the Linux computer (an OpenHands sandbox: Python, git, package installs). Commands over 300s or background=true run as background jobs.",
                 SCHEMAS["run_command"], run_command, timeout=3660.0, kind="exec", describe=lambda a: f"$ {a.get('command', '')}"),
        ToolSpec("list_files", "List a remote workspace directory.", SCHEMAS["list_files"], list_files,
                 timeout=45.0, describe=lambda a: str(a.get("path") or ".")),
        ToolSpec("read_file", "Read a remote text file (offset to page).", SCHEMAS["read_file"], read_file,
                 timeout=45.0, describe=lambda a: str(a.get("path") or "")),
        ToolSpec("write_file", "Write a remote text file.", SCHEMAS["write_file"], write_file,
                 timeout=60.0, kind="write", describe=lambda a: f"{a.get('path', '')} ({len(str(a.get('content') or ''))} characters)"),
        ToolSpec("share_file", "Give the user finished files or folders from /workspace as downloads in the chat.",
                 SCHEMAS["share_file"], share_file, timeout=60.0, describe=lambda a: ", ".join(str(p) for p in a.get("paths") or [])),
        ToolSpec("fetch_url", "Open a web page as text (offset to page).", SCHEMAS["fetch_url"], fetch_url,
                 timeout=75.0, kind="net", describe=lambda a: str(a.get("url") or "")),
        ToolSpec("computer_info", "Remote computer platform and workspace.", SCHEMAS["computer_info"], computer_info,
                 timeout=90.0, describe=lambda a: ""),
    ]


_LAST_COMPUTER_OK = [0.0]

def computer_recently_active(window_s: float = 300.0) -> bool:
    return _LAST_COMPUTER_OK[0] > 0 and (__import__("time").time() - _LAST_COMPUTER_OK[0]) < window_s
