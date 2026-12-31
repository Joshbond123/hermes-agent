"""The agent's computer tools: shell, files, URL fetch, info — transport agnostic.

The computer is an OpenHands sandbox; ``ctx.computer`` is whatever client implements the
``/computer/*`` surface (``blackthorn/openhands_computer.py`` in production).
"""

from __future__ import annotations

import logging
import os
import re
import shlex
import time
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


FOREGROUND_MAX_S = 300          # maximum time a foreground call waits before returning a job handle
JOBS_DIR = ".blackthorn_jobs"   # relative to the computer workspace root; never relative to the agent's cwd
JOB_ID = re.compile(r"^bg-[0-9a-f]{10}$")


def _jobs_root(ctx: ToolContext) -> str:
    """Absolute job directory, independent of the agent server's current directory.

    The agent server starts in ``/workspace/project`` on the current image, while file tools resolve
    relative paths from the logical workspace.  A relative job directory therefore made the script,
    log and PID file disagree.  Keep every job file under one absolute root instead.
    """
    workspace = str(getattr(ctx.computer, "workspace", "") or "/workspace")
    return os.path.join(workspace, JOBS_DIR)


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


async def _command_result(cmd: str, out: str, code: Any, ctx: ToolContext, *,
                          job_id: str = "", truncated: bool = False) -> ToolResult:
    """Turn a finished job's output and marker into the same result as a foreground command."""
    try:
        code = int(code)
    except (TypeError, ValueError):
        code = -1
    ok = code == 0
    body, cut = clip(out, ctx.settings.tool_result_chars, "ends")
    cut = cut or truncated
    head = f"exit code {code}" + ("" if ok else " (command failed)")
    ui, _ = clip(out.strip(), ctx.settings.ui_result_chars, "ends")
    extra = {"job_id": job_id} if job_id else {}
    if not ok:
        # A non-zero exit is a real command result, not a successful call containing bad news.
        hint = _download_hint(out)
        if "sudo -n" in out and "re-run with sudo" not in out and _needs_root(out):
            hint = (hint + " " if hint else "") + "hint: the command was retried with sudo -n and failed again."
        return ToolResult(ok=False, content=f"{head}\n{body}" + (f"\n{hint}" if hint else ""),
                          summary=head, error=head, truncated=cut,
                          data={"kind": "command_failed", "exit_code": code, "output": ui,
                                **extra, **({"hint": hint} if hint else {})})
    await _record_installs(cmd, ctx)
    return ToolResult(ok=True, content=f"{head}\n{body}", summary=head, truncated=cut,
                      data={"exit_code": code, "output": ui, **extra})


async def _running_result(job_id: str, out: str, timeout: int, ctx: ToolContext) -> ToolResult:
    """Report a live job without claiming that its command has finished or killing it."""
    body, cut = clip(out.strip(), ctx.settings.tool_result_chars, "ends")
    content = (f"Command {job_id} is still running after {timeout} seconds. It was not killed; "
               f"poll job_status with job_id={job_id} (wait_seconds up to 40) for its final exit code and output.")
    if body:
        content += f"\n{body}"
    return ToolResult(ok=True, content=content, summary=f"{job_id}: RUNNING", truncated=cut,
                      data={"kind": "command_running", "job_id": job_id, "state": "RUNNING",
                            "finished": False, "output": body})


async def _wait_for_job(cmd: str, job_id: str, ctx: ToolContext, timeout: int) -> ToolResult:
    """Wait for a managed command, leaving it alive if the foreground wait expires."""
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        # Always allow one second for a fast command to write its marker, even on the last poll.
        wait = min(40, max(1, int(remaining) + 1))
        status = await job_status({"job_id": job_id, "wait_seconds": wait}, ctx)
        if not status.ok:
            return status
        state = str(status.data.get("state") or "LOST")
        out = str(status.data.get("output") or "")
        code = status.data.get("exit_code")
        if state == "RUNNING":
            if time.monotonic() >= deadline:
                return await _running_result(job_id, out, timeout, ctx)
            continue
        if state == "EXITED" and code is not None:
            return await _command_result(cmd, out, code, ctx, job_id=job_id,
                                         truncated=bool(status.data.get("truncated")))
        return ToolResult.failure(
            f"background job {job_id} ended without a readable exit code (state={state})",
            hint="Check the job log and the computer state; do not report the command as successful.",
            data={"kind": "command_failed", "job_id": job_id, "state": state, "output": out})


async def _run_managed(cmd: str, cwd: str, ctx: ToolContext, timeout: int,
                       *, allow_escalation: bool = True) -> ToolResult:
    """Run a command as a job and wait, retaining it when the wait expires."""
    started = await _start_background(cmd, cwd, ctx)
    if not started.ok or not started.data.get("job_id"):
        return started
    result = await _wait_for_job(cmd, started.data["job_id"], ctx, timeout)
    if result.ok or not allow_escalation or result.data.get("kind") == "command_running":
        return result
    out = str(result.data.get("output") or "")
    if not _escalatable(cmd) or not _needs_root(out):
        return result
    # Preserve root recovery without repeating a foreground command which may have side effects.
    retry = await _run_managed("sudo -n " + cmd, cwd, ctx, timeout, allow_escalation=False)
    if retry.ok:
        retry.data["escalated"] = True
        retry.content += "\n(the first attempt failed for permissions; re-run with sudo -n)"
    return retry


def _is_git_transfer(cmd: str) -> bool:
    """Whether a command is a Git operation that can legitimately take minutes.

    These operations are managed from the start so a full clone is never killed at the foreground
    deadline. Other commands retain their original foreground/root-escalation behavior; callers can
    explicitly request background execution for them.
    """
    return bool(re.search(r"\bgit\s+(?:clone|fetch|pull|submodule)\b", cmd, re.I))


async def _foreground_command(cmd: str, cwd: str, ctx: ToolContext, timeout: int) -> ToolResult:
    """The original foreground contract for ordinary commands, with an honest limit error."""
    data = await ctx.computer.call("/computer/exec",
                                   {"command": _honest_pipeline(cmd), "timeout_seconds": timeout, "cwd": cwd},
                                   timeout=float(timeout + 60), idempotent=False)
    out = str(data.get("output") or "")
    code = data.get("exit_code", -1)
    try:
        code = int(code)
    except (TypeError, ValueError):
        code = -1
    ok = bool(data.get("ok", True)) and code == 0
    escalated = False
    if not ok and code != -1 and _escalatable(cmd) and _needs_root(out):
        retry = await ctx.computer.call("/computer/exec",
                                        {"command": _honest_pipeline("sudo -n " + cmd),
                                         "timeout_seconds": timeout, "cwd": cwd},
                                        timeout=float(timeout + 60), idempotent=False)
        retry_out = str(retry.get("output") or "")
        retry_code = retry.get("exit_code", -1)
        try:
            retry_code = int(retry_code)
        except (TypeError, ValueError):
            retry_code = -1
        if bool(retry.get("ok", True)) and retry_code == 0:
            out, code, ok, escalated = retry_out, retry_code, True, True
        elif retry_out:
            out = (out + "\n--- re-run with sudo -n ---\n" + retry_out).strip()
            code = retry_code
    try:
        code = int(code)
    except (TypeError, ValueError):
        code = -1
    body, cut = clip(out, ctx.settings.tool_result_chars, "ends")
    timed_out = code == -1
    if timed_out:
        # Do not say "timeout" in the error: recovery must not blindly repeat a command which may
        # have side effects. The managed Git path above avoids this case for clones.
        head = f"command exceeded the {timeout}-second limit (exit code -1)"
    else:
        head = f"exit code {code}" + ("" if ok else " (command failed)")
    ui, _ = clip(out.strip(), ctx.settings.ui_result_chars, "ends")
    if escalated:
        ui = (ui + "\n(the first attempt failed for permissions; re-run with sudo -n)").strip()
    if not ok:
        hint = _download_hint(out)
        if timed_out:
            hint = ((hint + " " if hint else "") +
                    "hint: the command was stopped at the limit. Use background=true from the start for a long "
                    "clone, install or build, then poll job_status; do not assume the tool is missing.")
        if "sudo -n" in out and "re-run with sudo" not in out and _needs_root(out):
            hint = (hint + " " if hint else "") + "hint: the command was retried with sudo -n and failed again."
        return ToolResult(ok=False, content=f"{head}\n{body}" + (f"\n{hint}" if hint else ""),
                          summary=head, error=head, truncated=cut,
                          data={"kind": "command_failed", "exit_code": code, "output": ui,
                                "timed_out": timed_out, **({"hint": hint} if hint else {})})
    await _record_installs(cmd, ctx)
    note = "\n(the command failed for permissions and was re-run with sudo -n)" if escalated else ""
    return ToolResult(ok=True, content=f"{head}\n{body}{note}", summary=head, truncated=cut,
                      data={"exit_code": code, "output": ui, "timed_out": False,
                            **({"escalated": True} if escalated else {})})


async def run_command(args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
    cmd = args["command"].strip()
    refused = _deny(cmd)
    if refused is not None:
        return refused
    requested = int(args.get("timeout_seconds") or FOREGROUND_MAX_S)
    cwd = args.get("cwd") or "."
    if args.get("background") or requested > FOREGROUND_MAX_S:
        return await _start_background(cmd, cwd, ctx)
    timeout = max(60, requested)
    if _is_git_transfer(cmd):
        return await _run_managed(cmd, cwd, ctx, timeout)
    return await _foreground_command(cmd, cwd, ctx, timeout)


async def _start_background(cmd: str, cwd: str, ctx: ToolContext) -> ToolResult:
    """Start a detached command with an absolute script, log, PID and exit-marker path.

    The outer shell writes the marker after bash exits, so even a command containing ``exit`` leaves
    a readable result. No relative path is used: the agent server's cwd is not the workspace root.
    """
    import uuid
    job_id = "bg-" + uuid.uuid4().hex[:10]
    root = _jobs_root(ctx)
    base = f"{root}/{job_id}"
    script_path, log_path = f"{base}.sh", f"{base}.log"
    pid_path, exit_path = f"{base}.pid", f"{base}.exit"
    script = f"#!/usr/bin/env bash\ncd {shlex.quote(cwd)} || exit 97\n{_honest_pipeline(cmd)}\n"
    written = await ctx.computer.call("/computer/write_file", {"path": script_path, "content": script}, idempotent=True)
    if written.get("ok") is False or written.get("error"):
        return ToolResult.failure(f"could not write the background job script: {str(written.get('error') or written.get('output') or '')[:300]}",
                                  data={"kind": "failed"})
    # Group the background launch with its PID write. Without the braces, shell `&` can background
    # the mkdir as well and race the PID redirection. All paths are absolute and shell-quoted.
    start = (f"mkdir -p {shlex.quote(root)} && "
             f"{{ nohup sh -c 'bash \"$0\"; echo $? > \"$1.exit\"' "
             f"{shlex.quote(script_path)} {shlex.quote(base)} "
             f"> {shlex.quote(log_path)} 2>&1 < /dev/null & "
             f"echo $! > {shlex.quote(pid_path)}; }} && test -s {shlex.quote(pid_path)} && echo started")
    data = await ctx.computer.call("/computer/exec", {"command": start, "timeout_seconds": 60, "cwd": "."},
                                   timeout=90.0, idempotent=False)
    if data.get("exit_code", 1) != 0:
        return ToolResult.failure(f"could not start the background job: {str(data.get('output') or '')[:300]}",
                                  data={"kind": "failed", "job_id": job_id})
    return ToolResult(ok=True, content=(
        f"Started background job {job_id} on the computer. It keeps running if this step ends. "
        f"Check it with job_status (job_id={job_id})."),
        summary=f"background job {job_id} started",
        data={"job_id": job_id, "state": "RUNNING", "script": script_path, "log": log_path,
              "pid": pid_path, "exit": exit_path})


async def job_status(args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
    job_id = str(args.get("job_id") or "").strip()
    if not JOB_ID.match(job_id):
        return ToolResult.failure("job_id must look like bg-0123456789", data={"kind": "invalid"})
    wait = max(0, min(40, int(args.get("wait_seconds") or 0)))
    base = f"{_jobs_root(ctx)}/{job_id}"
    exit_path, pid_path, log_path = f"{base}.exit", f"{base}.pid", f"{base}.log"
    exit_q, pid_q, log_q = shlex.quote(exit_path), shlex.quote(pid_path), shlex.quote(log_path)
    check = (f"for i in $(seq 0 {wait}); do "
             f"if [ -f {exit_q} ]; then break; fi; "
             f"if [ -f {pid_q} ] && ! kill -0 $(cat {pid_q}) 2>/dev/null; then break; fi; "
             f"sleep 1; done; "
             f"if [ -f {exit_q} ]; then echo STATE=EXITED; echo CODE=$(cat {exit_q}); "
             f"elif [ -f {pid_q} ] && kill -0 $(cat {pid_q}) 2>/dev/null; then echo STATE=RUNNING; "
             f"else echo STATE=LOST; fi; echo ---; tail -c 12000 {log_q} 2>/dev/null")
    data = await ctx.computer.call("/computer/exec", {"command": check, "timeout_seconds": 60, "cwd": "."},
                                   timeout=float(wait + 60), idempotent=True)
    out = str(data.get("output") or "")
    # The status header precedes the command log. Parse only that header: a command is allowed to
    # print STATE= or CODE= itself and must not be able to forge the job's result.
    header, separator, log_body = out.partition("---")
    state = re.search(r"STATE=(\w+)", header)
    code = re.search(r"CODE=(-?\d+)", header)
    state_s = state.group(1) if state else "UNKNOWN"
    body = log_body if separator else out
    body, cut = clip(body.strip(), ctx.settings.tool_result_chars, "ends")
    exit_code = int(code.group(1)) if code else None
    summary = f"{job_id}: {state_s}" + (f" (exit {exit_code})" if exit_code is not None else "")
    return ToolResult(ok=True, content=f"{summary}\n{body}", summary=summary, truncated=cut,
                      data={"job_id": job_id, "state": state_s, "exit_code": exit_code,
                            "output": body, "truncated": cut})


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
        "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 3600, "default": 300,
                            "description": "foreground wait in seconds; Git transfers return a live job id if still running; above 300 starts a background job"},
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
        ToolSpec("run_command", "Run a bash command on the Linux sandbox (Python, git, package installs). The agent user has passwordless root inside the sandbox via sudo -n; use it for package installation or root network commands. Git clones/fetches are managed so a long operation returns a job id instead of being killed. Use background=true or a timeout over 300s for an immediate background job.",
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
