"""The browser, fetched once and then kept — never downloaded again for the same machine image.

Camoufox is a patched Firefox: a ~200 MB bundle that lives under ``/workspace/.cache``, which the
workspace checkpoint deliberately excludes (a snapshot of a task must not carry a browser). So every
*replaced* sandbox used to re-download it from the public CDN, through the privacy layer, on a small
disk — and when that download failed halfway the sandbox was left with a partial bundle and, on a
tight disk, no room to recover. That is the failure this module exists to remove.

The install is stored once as a private release asset in the same GitHub drive the workspace
checkpoints use, next to a small manifest. On a new machine the bundle is restored from there
(fast, private, no CDN, no partial state) and the public download happens only when no copy exists
yet. The restore is verified by the browser binary being present, and a failed transfer deletes its
own partial file: a half-restored browser is never left behind to poison later launches.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import tempfile
import time
from typing import Any, Dict, Optional

log = logging.getLogger("blackthorn.browser")

# Transport chunk for the shell channel, in base64 characters (6 MiB of payload per chunk).
CHUNK = 8 * 1024 * 1024
# A bundle bigger than this is not worth moving through the shell; the machine downloads instead.
MAX_BUNDLE_BYTES = int(os.environ.get("BLACKTHORN_BROWSER_BUNDLE_MAX_MB", "900") or 900) * 1024 * 1024


def platform_tag() -> str:
    import platform as _p
    machine = (_p.machine() or "x86_64").lower()
    arch = "aarch64" if machine in ("aarch64", "arm64") else "x86_64"
    return f"linux-{arch}"


class BrowserBundle:
    """One stored copy of the Camoufox install, restored instead of re-downloaded."""

    def __init__(self, drive: Any, workspace: str = "/workspace") -> None:
        self.drive = drive
        self.workspace = workspace.rstrip("/")
        self.cache = os.path.join(self.workspace, ".cache", "camoufox")
        self.path = f"computer/browser-bundle-{platform_tag()}.tar.zst"
        self.state_path = os.path.join(self.workspace, ".blackthorn", "browser_bundle.json")
        self.last: Dict[str, Any] = {}

    @property
    def enabled(self) -> bool:
        return self.drive is not None

    # ------------------------------------------------------------------ helpers
    async def _record(self, shell: Any, record: Dict[str, Any]) -> None:
        try:
            await shell.exec(f"mkdir -p {self.workspace}/.blackthorn && printf %s "
                             f"{json.dumps(json.dumps(record))} > {self.state_path}", timeout=60)
        except Exception:  # noqa: BLE001 - bookkeeping only
            pass

    async def stored(self) -> Dict[str, Any]:
        """The manifest of the stored copy, or {} when the drive has none."""
        if not self.enabled:
            return {}
        try:
            files = await asyncio.to_thread(self.drive.list_files)
        except Exception as exc:  # noqa: BLE001 - an unreadable index means "download instead"
            log.warning("browser bundle index unreadable: %s: %s", type(exc).__name__, str(exc)[:160])
            return {}
        entry = files.get(self.path) or {}
        return entry if entry.get("size") or entry.get("bytes") else (entry or {})

    # ------------------------------------------------------------------ restore
    async def restore(self, shell: Any, *, timeout: float = 420.0) -> Dict[str, Any]:
        """Put the stored browser on the machine. Never leaves a partial bundle behind."""
        started = time.monotonic()
        if not self.enabled:
            return {"ok": False, "error": "no drive configured"}
        tmp = tempfile.NamedTemporaryFile(suffix=".tar.zst", delete=False)
        tmp.close()
        try:
            await asyncio.to_thread(self.drive.download, self.path, tmp.name)
            size = os.path.getsize(tmp.name)
            if size < 1_000_000:
                raise RuntimeError(f"stored bundle is implausibly small ({size} bytes)")
        except Exception as exc:  # noqa: BLE001 - "no copy stored" is a normal answer
            try:
                os.unlink(tmp.name)
            except OSError:
                pass
            return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
        remote = "/tmp/bt_browser_bundle.b64"
        archive = "/tmp/bt_browser_bundle.tar.zst"
        try:
            await shell.exec(f"rm -f {remote} {archive}", timeout=60)
            offset = 0
            with open(tmp.name, "rb") as fh:
                while True:
                    block = fh.read(CHUNK)
                    if not block:
                        break
                    piece = base64.b64encode(block).decode()
                    res = await shell.exec(f"printf %s '{piece}' >> {remote}", timeout=180)
                    if res.get("exit_code") != 0:
                        return {"ok": False, "error": "restore chunk rejected by the machine",
                                "after_bytes": offset}
                    offset += len(block)
            extract = (
                f"base64 -d {remote} > {archive} && "
                f"mkdir -p {self.cache} && "
                f"tar -xf {archive} -C {self.cache} --strip-components=1 2>/dev/null || tar -xf {archive} -C {self.cache}; "
                f"rm -f {remote} {archive}; "
                f"find {self.cache} -name camoufox-bin -type f | head -1")
            res = await shell.exec(extract, timeout=max(120.0, timeout))
            binary = str(res.get("stdout") or "").strip().splitlines()[-1:] or [""]
            found = bool(binary and "camoufox-bin" in binary[0])
            record = {"ok": found, "bytes": offset, "binary": binary[0] if found else "",
                      "at": int(time.time()), "source": "drive",
                      "elapsed_s": round(time.monotonic() - started, 1)}
            if not found:
                # A failed restore must not leave a half-extracted tree where a later launch would
                # find a plausible-looking but broken browser.
                await shell.exec(f"rm -rf {self.cache}", timeout=120)
            await self._record(shell, record)
            self.last = record
            log.info("browser bundle restore: %s (%s bytes in %.0fs)", "ok" if found else "failed",
                     offset, time.monotonic() - started)
            return record
        except Exception as exc:  # noqa: BLE001
            try:
                await shell.exec(f"rm -f {remote} {archive}", timeout=60)
            except Exception:  # noqa: BLE001
                pass
            return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
        finally:
            try:
                os.unlink(tmp.name)
            except OSError:
                pass

    # ------------------------------------------------------------------ save
    async def save(self, shell: Any, *, timeout: float = 600.0) -> Dict[str, Any]:
        """Store the machine's working browser install in the drive, once."""
        started = time.monotonic()
        if not self.enabled:
            return {"ok": False, "error": "no drive configured"}
        archive = "/tmp/bt_browser_bundle.tar.zst"
        # Pack only what a launch needs: the extracted tree, without the downloaded archive it came
        # from or any leftover temporary file. zstd when the image has it, gzip otherwise.
        pack = (
            f"cd {self.cache}/.. && rm -f {archive} && "
            f"EXCL='--exclude=*.zip --exclude=*.xz --exclude=*.tar* --exclude=*.part --exclude=*.tmp "
            f"--exclude=*/pip/*'; "
            f"if command -v zstd >/dev/null 2>&1; then tar $EXCL -cf - camoufox | zstd -3 -T0 -q -o {archive}; "
            f"else tar $EXCL -czf {archive} camoufox; fi && stat -c %s {archive}")
        try:
            res = await shell.exec(pack, timeout=max(180.0, timeout / 2))
            if res.get("exit_code") != 0:
                return {"ok": False, "error": "could not archive the browser: " +
                        str(res.get("output") or "")[-200:]}
            size = int(str(res.get("stdout") or "0").strip().splitlines()[-1] or 0)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
        if size <= 0:
            return {"ok": False, "error": "the archive is empty"}
        if size > MAX_BUNDLE_BYTES:
            await shell.exec(f"rm -f {archive}", timeout=60)
            return {"ok": False, "error": f"bundle is {size // (1024*1024)} MB, over the "
                                          f"{MAX_BUNDLE_BYTES // (1024*1024)} MB transport limit"}
        tmp = tempfile.NamedTemporaryFile(suffix=".tar.zst", delete=False)
        tmp.close()
        try:
            with open(tmp.name, "wb") as out:
                offset = 0
                while offset < size:
                    block = min(CHUNK, size - offset)
                    # One bounded slice at a time: the shell channel carries text, not files.
                    piece = await shell.exec(f"tail -c +{offset + 1} {archive} | head -c {block} | base64 -w0",
                                             timeout=300)
                    if piece.get("exit_code") != 0:
                        return {"ok": False, "error": "could not read the archive back",
                                "after_bytes": offset}
                    out.write(base64.b64decode(str(piece.get("stdout") or "")))
                    offset += block
            info = await asyncio.to_thread(self.drive.upload, tmp.name, self.path)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
        finally:
            try:
                os.unlink(tmp.name)
            except OSError:
                pass
            try:
                await shell.exec(f"rm -f {archive}", timeout=60)
            except Exception:  # noqa: BLE001
                pass
        record = {"ok": True, "bytes": size, "path": self.path, "at": int(time.time()),
                  "source": "machine", "elapsed_s": round(time.monotonic() - started, 1),
                  "asset": (info or {}).get("path") or self.path}
        await self._record(shell, record)
        self.last = record
        log.info("browser bundle stored: %s (%s bytes)", self.path, size)
        return record
