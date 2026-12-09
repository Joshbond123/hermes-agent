"""Two files written at the same time must each arrive byte for byte.

Every ``/computer/write_file`` used to stage its content through one fixed temp file: two
concurrent writes (a helper-script upload while the agent writes a file, or two helper uploads
issued in the same step) appended their chunks into one stream, and both decoded to garbage. On
the live computer that left the catalog script with a stray fragment on line 1 (a SyntaxError on
every skill search) and an empty registry.

The real handler is driven with a shell that runs the same command templates on this machine.
"""

import asyncio
import subprocess

from blackthorn.openhands_computer import MAX_UPLOAD_CHUNK, OpenHandsComputer


class LocalShell:
    """Runs each staging command here, yielding first so a second writer interleaves."""

    def __init__(self, tmp):
        self.tmp = str(tmp)
        self.commands = []

    async def exec(self, command, *, timeout=60.0):
        self.commands.append(command)
        await asyncio.sleep(0)
        local = command.replace("/tmp/", self.tmp + "/tmp/").replace("/ws/", self.tmp + "/ws/")
        proc = subprocess.run(["bash", "-c", local], capture_output=True, text=True, timeout=timeout)
        return {"exit_code": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}


def _computer(tmp_path):
    (tmp_path / "tmp").mkdir()  # stands in for the computer's /tmp
    computer = object.__new__(OpenHandsComputer)
    computer._shell = LocalShell(tmp_path)
    computer.workspace = str(tmp_path / "ws")
    computer.privacy = None
    return computer


def test_concurrent_writes_each_keep_their_own_content(tmp_path):
    computer = _computer(tmp_path)
    # Several chunks each, so the writers overlap on more than one append.
    first = ("first line of file one\n" * 3000) + "END-ONE\n"
    second = ("second file, different text\n" * 2900) + "END-TWO\n"
    assert len(first.encode()) * 4 // 3 > MAX_UPLOAD_CHUNK

    async def both():
        return await asyncio.gather(
            computer._dispatch("/computer/write_file", {"path": "/ws/one.py", "content": first}, 60),
            computer._dispatch("/computer/write_file", {"path": "/ws/two.py", "content": second}, 60))

    written = asyncio.run(both())
    assert all(w.get("ok") for w in written), written
    assert (tmp_path / "ws" / "one.py").read_text() == first
    assert (tmp_path / "ws" / "two.py").read_text() == second
    assert [w.get("bytes") for w in written] == [len(first.encode()), len(second.encode())]


def test_a_failed_transfer_is_reported_and_leaves_no_partial_file_or_staging_file(tmp_path):
    computer = _computer(tmp_path)
    content = "x" * 5000
    original = computer._shell.exec
    dropped = {"done": False}

    async def flaky(command, *, timeout=60.0):
        res = await original(command, timeout=timeout)
        if not dropped["done"] and command.startswith("printf %s"):
            dropped["done"] = True
            return {"exit_code": 1, "stdout": "", "stderr": "simulated dropped chunk"}
        return res

    computer._shell.exec = flaky
    result = asyncio.run(computer._dispatch("/computer/write_file", {"path": "/ws/partial.txt", "content": content}, 60))
    assert result.get("ok") is False and "transferring" in result.get("error", "")
    assert not (tmp_path / "ws" / "partial.txt").exists(), "a reader must never see part of a file"
    staging_dir = tmp_path / "tmp"
    assert not [p.name for p in staging_dir.iterdir() if p.name.startswith("btwrite")], list(staging_dir.iterdir())
