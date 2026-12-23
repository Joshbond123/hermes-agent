"""The user's window on the computer's workspace: list, preview, and download files and folders.

Everything here runs against the sandbox's own disk and never leaves the machine, so it keeps working
while the privacy gate is closed.

What may be opened is decided on the machine, by the unprivileged user the agent's commands run as,
after every symbolic link is resolved. That matters because the sandbox's download endpoint reads as
root: asked directly, it hands out the WireGuard private key (measured live), and a link inside the
workspace could point it at any file of the machine.
"""

from __future__ import annotations

import base64
import json
import mimetypes
import posixpath
import uuid
from typing import Any, AsyncIterator, Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote

# Never listed as openable, never read: network keys and the state of the privacy layer.
PROTECTED = ("privacy",)
# Part of how the machine works rather than of what the user asked for; shown with the hidden files.
SYSTEM = ("privacy", "security_catalog", "blackthorn_jobs", "AGENTS.md", "TOOLS.md", "lost+found")
MAX_ENTRIES = 2000
PREVIEW_BYTES = 256 * 1024
MAX_ZIP_BYTES = 600 * 1024 * 1024
MAX_SHARED = 10
MARK = "BTFILES:"

# Shown in the page. Anything else is a download: a page the agent wrote must not run with the
# owner's session, so HTML is never served inline.
INLINE_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp",
    ".avif": "image/avif", ".bmp": "image/bmp", ".ico": "image/x-icon", ".svg": "image/svg+xml", ".pdf": "application/pdf",
}

_HELPER = r'''
import base64, json, os, stat, sys, zipfile
req = json.loads(base64.b64decode(sys.argv[1]))
root = os.path.realpath(req["root"])
MARK = "BTFILES:"

def done(**out):
    sys.stdout.write("\n" + MARK + base64.b64encode(json.dumps(out).encode()).decode() + "\n")
    sys.exit(0)

def place(path):
    """(real path, error). Links are resolved first: where a file really is decides, not its name."""
    real = os.path.realpath(os.path.join(root, path))
    if real != root and not real.startswith(root + os.sep):
        return real, "outside"
    top = os.path.relpath(real, root).split(os.sep)[0]
    if top in req["protected"]:
        return real, "protected"
    if not os.path.exists(real):
        return real, "missing"
    if not os.access(real, os.R_OK):
        return real, "unreadable"
    return real, ""

def describe(path):
    real, err = place(path)
    shown = os.path.normpath(os.path.join(root, path))
    out = {"path": os.path.relpath(shown, root), "name": os.path.basename(shown) or os.path.basename(root), "error": err}
    if out["path"] == ".":
        out["path"] = ""
    if not err:
        st = os.stat(real)
        out.update(real=real, dir=stat.S_ISDIR(st.st_mode), size=st.st_size, mtime=int(st.st_mtime))
        if not out["dir"] and not stat.S_ISREG(st.st_mode):
            out["error"] = "special"
    return out

def text_of(data):
    if b"\0" in data:
        return None
    for cut in range(4):                       # the limit can fall inside a multi-byte character
        try:
            return (data[:-cut] if cut else data).decode("utf-8")
        except UnicodeDecodeError as exc:
            if exc.start < len(data) - 4:
                break
    text = data.decode("latin-1")
    odd = sum(1 for c in text[:4096] if ord(c) < 32 and c not in "\n\r\t\f\x1b")
    return None if odd else data.decode("utf-8", "replace")

op = req["op"]
if op == "stat":
    done(files=[describe(p) for p in req["paths"]])

item = describe(req["path"])
if item["error"]:
    done(**item)

if op == "list":
    if not item["dir"]:
        done(**{**item, "error": "not_a_directory"})
    entries, total = [], 0
    with os.scandir(item["real"]) as scan:
        found = list(scan)
    at_root = item["real"] == root
    for entry in found:
        hidden = entry.name.startswith(".") or (at_root and entry.name in req["system"])
        if hidden and not req["hidden"]:
            continue
        total += 1
        path = os.path.join(item["path"], entry.name)
        real, err = place(path)
        try:
            st = os.stat(real) if err in ("", "protected", "unreadable") else os.lstat(os.path.join(root, path))
        except OSError:
            continue
        is_dir = stat.S_ISDIR(st.st_mode)
        row = {"name": entry.name, "path": path, "dir": is_dir, "size": 0 if is_dir else st.st_size,
               "mtime": int(st.st_mtime), "hidden": hidden, "locked": bool(err)}
        if is_dir and not err:
            try:
                row["items"] = len(os.listdir(real))
            except OSError:
                row["locked"] = True
        entries.append(row)
    entries.sort(key=lambda r: (not r["dir"], r["name"].lower()))
    done(path=item["path"], name=item["name"], error="", entries=entries[:req["limit"]], total=total,
         truncated=total > req["limit"])

if op == "preview":
    if item["dir"]:
        done(**{**item, "error": "is_a_directory"})
    with open(item["real"], "rb") as handle:
        data = handle.read(req["limit"])
    done(**item, text=text_of(data), truncated=item["size"] > len(data))

if op == "zip":
    files, total = [], 0
    for base, dirs, names in os.walk(item["real"]):
        rel = os.path.relpath(base, root)
        if rel == ".":
            dirs[:] = [d for d in dirs if d not in req["system"] and not d.startswith(".")]
        for name in names:
            full = os.path.join(base, name)
            if os.path.islink(full) or not os.path.isfile(full) or not os.access(full, os.R_OK):
                continue
            total += os.path.getsize(full)
            files.append(full)
        if total > req["limit"]:
            done(**{**item, "error": "too_large"})
    folder = os.path.basename(item["real"])
    with zipfile.ZipFile(req["out"], "w", zipfile.ZIP_DEFLATED, compresslevel=3, strict_timestamps=False) as z:
        for full in files:
            z.write(full, os.path.join(folder, os.path.relpath(full, item["real"])))
    done(**item, zip=req["out"], files=len(files))
'''

_WHY: Dict[str, Tuple[int, str, str]] = {
    "missing": (404, "file_missing", "That file is no longer in the workspace."),
    "outside": (403, "file_outside", "That path is outside the workspace."),
    "protected": (403, "file_protected", "That folder holds the computer's network keys and cannot be opened."),
    "unreadable": (403, "file_unreadable", "That file belongs to the system and cannot be opened."),
    "special": (400, "file_special", "That is not a regular file."),
    "not_a_directory": (400, "not_a_directory", "That is a file, not a folder."),
    "is_a_directory": (400, "is_a_directory", "That is a folder, not a file."),
    "too_large": (413, "folder_too_large", f"That folder is larger than {MAX_ZIP_BYTES // 1024 ** 2} MB. Open it and download "
                                           "the files you need."),
}


class FileError(RuntimeError):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def why(kind: str) -> FileError:
    status, code, message = _WHY.get(kind, (502, "file_failed", "The computer could not read that file."))
    return FileError(status, code, message)


def clean(path: str, root: str = "/workspace") -> str:
    """``/workspace/a/b``, ``sandbox:/workspace/a/b`` and ``a/b`` are the same file: ``a/b``."""
    text = str(path or "").strip()
    if text.startswith("sandbox:"):
        text = text[len("sandbox:"):]
    if "\0" in text:
        raise why("missing")
    if text == root or text.startswith(root + "/"):
        text = text[len(root):].lstrip("/")
    elif text.startswith("/"):
        raise why("outside")
    text = posixpath.normpath(text) if text else ""
    if text == ".." or text.startswith("../"):
        raise why("outside")
    return "" if text == "." else text


def command(op: str, root: str = "/workspace", **request: Any) -> str:
    """The shell command that runs one request of the helper on the machine."""
    body = {"op": op, "root": root, "protected": list(PROTECTED), "system": list(SYSTEM), **request}
    encoded = base64.b64encode(json.dumps(body).encode()).decode()
    source = base64.b64encode(_HELPER.encode()).decode()
    return f"python3 -c \"import base64;exec(base64.b64decode('{source}'))\" {encoded}"


def parse(stdout: str) -> Dict[str, Any]:
    for line in reversed(str(stdout or "").splitlines()):
        if line.startswith(MARK):
            return json.loads(base64.b64decode(line[len(MARK):]))
    raise FileError(502, "files_unavailable", "The computer did not answer the file request. Try again.")


def public(item: Dict[str, Any]) -> Dict[str, Any]:
    """What a chat message stores about a shared file."""
    return {"path": item["path"], "name": item["name"], "size": int(item.get("size") or 0),
            "dir": bool(item.get("dir")), "mtime": int(item.get("mtime") or 0)}


def content_type(name: str, inline: bool) -> str:
    ext = posixpath.splitext(name)[1].lower()
    if inline:
        return INLINE_TYPES.get(ext, "")
    guess = mimetypes.guess_type(name)[0] or "application/octet-stream"
    return "application/octet-stream" if guess in ("text/html", "application/xhtml+xml") else guess


def disposition(name: str, inline: bool = False) -> str:
    plain = "".join(c if 32 <= ord(c) < 127 and c not in '"\\' else "_" for c in name) or "file"
    return f"{'inline' if inline else 'attachment'}; filename=\"{plain}\"; filename*=UTF-8''{quote(name, safe='')}"


class WorkspaceFiles:
    """File requests against one computer (``OpenHandsComputer`` or anything with the same surface)."""

    def __init__(self, computer: Any):
        self.computer = computer

    async def _ask(self, op: str, timeout: float = 60.0, **request: Any) -> Dict[str, Any]:
        answer = await self.computer.call("/computer/files", {"op": op, "timeout_seconds": timeout, **request},
                                          timeout=timeout + 30)
        if answer.get("error"):
            raise why(str(answer["error"]))
        return answer

    async def list(self, path: str = "", hidden: bool = False) -> Dict[str, Any]:
        return await self._ask("list", path=clean(path), hidden=bool(hidden), limit=MAX_ENTRIES)

    async def stat(self, paths: Sequence[str]) -> List[Dict[str, Any]]:
        answer = await self._ask("stat", paths=[clean(p) for p in paths])
        return list(answer.get("files") or [])

    async def preview(self, path: str) -> Dict[str, Any]:
        answer = await self._ask("preview", path=clean(path), limit=PREVIEW_BYTES)
        kind = INLINE_TYPES.get(posixpath.splitext(answer["name"])[1].lower(), "")
        text = answer.get("text")
        shown = "image" if kind.startswith("image/") else "pdf" if kind == "application/pdf" else \
            "text" if text is not None else "binary"
        return {**public(answer), "kind": shown, "text": text if shown == "text" or kind == "image/svg+xml" else None,
                "truncated": bool(answer.get("truncated")) and shown == "text"}

    async def open(self, path: str) -> Tuple[str, Optional[int], AsyncIterator[bytes]]:
        """(file name, size, chunks) of a file, or of a folder packed as a zip archive."""
        (item,) = await self.stat([path])
        if item["error"]:
            raise why(item["error"])
        if not item["dir"]:
            size, chunks = await self.computer.stream_file(item["real"])
            return item["name"], size, chunks
        out = f"/tmp/btzip.{uuid.uuid4().hex}.zip"
        try:
            await self._ask("zip", timeout=280.0, path=item["path"], out=out, limit=MAX_ZIP_BYTES)
            size, chunks = await self.computer.stream_file(out)
        except BaseException:
            await self._discard(out)
            raise

        async def then_discard() -> AsyncIterator[bytes]:
            try:
                async for chunk in chunks:
                    yield chunk
            finally:
                await self._discard(out)

        return f"{item['name'] or 'workspace'}.zip", size, then_discard()

    async def _discard(self, path: str) -> None:
        try:
            await self.computer.call("/computer/files", {"op": "discard", "path": path}, timeout=30)
        except Exception:  # noqa: BLE001 - /tmp is emptied with the machine anyway
            pass
