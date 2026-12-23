"""The user's window on the workspace: what it shows, what it hands over, and what it refuses."""

from __future__ import annotations

import io
import os
import subprocess
import zipfile
from types import SimpleNamespace

import httpx
import pytest

from blackthorn import workspace_files as wf
from blackthorn.tools.computer import share_file


class LocalComputer:
    """The real helper script against a real folder; only the sandbox around them is replaced."""

    def __init__(self, root):
        self.root, self.state, self.ops, self.streamed = str(root), "ON", [], []

    async def status(self):
        return {"state": self.state}

    async def call(self, path, payload=None, **_k):
        assert path == "/computer/files"
        request = {k: v for k, v in payload.items() if k != "timeout_seconds"}
        self.ops.append(request["op"])
        if request["op"] == "discard":
            os.unlink(request["path"])
            return {"ok": True}
        done = subprocess.run(["bash", "-c", wf.command(root=self.root, **request)], capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
        return wf.parse("noise from a login shell\n" + done.stdout)

    async def stream_file(self, path):
        self.streamed.append(path)
        with open(path, "rb") as handle:
            data = handle.read()

        async def chunks():
            yield data

        return len(data), chunks()


@pytest.fixture
def space(tmp_path):
    root = tmp_path / "workspace"
    (root / "reports" / "deep").mkdir(parents=True)
    (root / "privacy").mkdir()
    (root / ".cache").mkdir()
    (root / "reports" / "résumé.md").write_text("# Findings\n")
    (root / "reports" / "deep" / "data.csv").write_text("a,b\n1,2\n")
    (root / "chart.png").write_bytes(b"\x89PNG\r\n\x1a\n\0\0")
    (root / "tool").write_bytes(b"\x7fELF\0\0\0")
    (root / "privacy" / "proton.conf").write_text("PrivateKey = secret")
    (tmp_path / "outside.txt").write_text("not yours")
    os.symlink(tmp_path / "outside.txt", root / "sneaky.txt")
    os.symlink(root / "privacy" / "proton.conf", root / "reports" / "key.txt")
    return LocalComputer(root)


async def test_a_folder_is_listed_folders_first_without_the_machinery(space):
    seen = await wf.WorkspaceFiles(space).list("")
    assert [e["name"] for e in seen["entries"]] == ["reports", "chart.png", "sneaky.txt", "tool"]
    assert seen["entries"][0]["dir"] and seen["entries"][0]["items"] == 3
    assert next(e for e in seen["entries"] if e["name"] == "sneaky.txt")["locked"], "a link out of the workspace is not a file of it"
    everything = await wf.WorkspaceFiles(space).list("/workspace", hidden=True)
    assert {".cache", "privacy"} <= {e["name"] for e in everything["entries"]}
    assert next(e for e in everything["entries"] if e["name"] == "privacy")["locked"]


@pytest.mark.parametrize("path,code", [
    ("privacy/proton.conf", "file_protected"), ("reports/key.txt", "file_protected"), ("sneaky.txt", "file_outside"),
    ("../outside.txt", "file_outside"), ("/etc/passwd", "file_outside"), ("reports/../../outside.txt", "file_outside"),
    ("nope.txt", "file_missing"),
])
async def test_nothing_outside_the_workspace_and_no_key_is_ever_read(space, path, code):
    """The sandbox's download endpoint reads as root. It served the VPN key when it was asked for it."""
    files = wf.WorkspaceFiles(space)
    for attempt in (files.open, files.preview):
        with pytest.raises(wf.FileError) as refused:
            await attempt(path)
        assert refused.value.code == code
    assert space.streamed == []


async def test_previews_say_what_a_file_is(space):
    files = wf.WorkspaceFiles(space)
    note = await files.preview("sandbox:/workspace/reports/résumé.md")
    assert (note["kind"], note["text"], note["path"]) == ("text", "# Findings\n", "reports/résumé.md")
    assert (await files.preview("chart.png"))["kind"] == "image"
    assert (await files.preview("tool"))["kind"] == "binary"


async def test_a_folder_is_downloaded_as_a_zip_that_leaves_nothing_behind(space):
    name, size, chunks = await wf.WorkspaceFiles(space).open("reports")
    data = b"".join([c async for c in chunks])
    assert name == "reports.zip" and size == len(data)
    names = zipfile.ZipFile(io.BytesIO(data)).namelist()
    assert sorted(names) == ["reports/deep/data.csv", "reports/résumé.md"], "a link to the key is not followed"
    assert not os.path.exists(space.streamed[0])


async def test_the_agent_hands_a_file_to_the_user(space):
    result = await share_file({"paths": ["/workspace/reports/résumé.md", "gone.txt"]}, SimpleNamespace(computer=space))
    assert result.ok and result.summary == "résumé.md"
    assert result.data["files"] == [{"path": "reports/résumé.md", "name": "résumé.md", "size": 11, "dir": False,
                                     "mtime": result.data["files"][0]["mtime"]}]
    assert "gone.txt" in result.content
    missing = await share_file({"paths": ["gone.txt"]}, SimpleNamespace(computer=space))
    assert not missing.ok and "no longer in the workspace" in missing.error


def test_a_page_the_agent_wrote_is_never_opened_inside_the_app():
    assert wf.content_type("page.html", inline=True) == "" and wf.content_type("page.html", False) == "application/octet-stream"
    assert wf.content_type("a.png", inline=True) == "image/png"
    assert wf.disposition('rés"umé.md') == "attachment; filename=\"r_s_um_.md\"; filename*=UTF-8''r%C3%A9s%22um%C3%A9.md"


async def test_the_file_routes(stack, space):
    stack.services.power = space
    async with httpx.AsyncClient(base_url=stack.url, timeout=30) as client:
        await _check_routes(client, space)


async def _check_routes(client, space):
    listed = await client.get("/api/computer/files", params={"path": "reports"})
    assert listed.status_code == 200 and [e["name"] for e in listed.json()["entries"]] == ["deep", "key.txt", "résumé.md"]
    # asked before a download, so that a missing file is a message and not a broken download
    found = await client.get("/api/computer/files/stat", params={"path": "reports/deep"})
    assert found.status_code == 200 and found.json()["dir"] is True
    gone = await client.get("/api/computer/files/stat", params={"path": "nothing.txt"})
    assert gone.status_code == 404 and gone.json()["detail"]["code"] == "file_missing" and space.streamed == []
    got = await client.get("/api/computer/files/download", params={"path": "reports/résumé.md"})
    assert got.text == "# Findings\n" and got.headers["content-disposition"].startswith("attachment")
    assert int(got.headers["content-length"]) == len(got.content)
    shown = await client.get("/api/computer/files/download", params={"path": "chart.png", "inline": 1})
    assert shown.headers["content-type"] == "image/png" and shown.headers["content-disposition"].startswith("inline")
    refused = await client.get("/api/computer/files/download", params={"path": "privacy/proton.conf"})
    assert refused.status_code == 403 and refused.json()["detail"]["code"] == "file_protected"
    # a paused computer is not started by looking at it
    space.state, space.ops = "OFF", []
    off = await client.get("/api/computer/files")
    assert off.status_code == 409 and off.json()["detail"]["code"] == "computer_off" and space.ops == []


async def test_the_sandbox_only_deletes_its_own_archives():
    from blackthorn.openhands_computer import OpenHandsComputer

    ran = []

    class Shell:
        async def exec(self, cmd, timeout=0):
            ran.append(cmd)
            return {"exit_code": 0, "stdout": ""}

    computer = OpenHandsComputer.__new__(OpenHandsComputer)
    computer._shell, computer.workspace = Shell(), "/workspace"
    await computer._dispatch("/computer/files", {"op": "discard", "path": "/workspace/reports"}, 30)
    assert ran == []
    await computer._dispatch("/computer/files", {"op": "discard", "path": "/tmp/btzip." + "a" * 32 + ".zip"}, 30)
    assert ran == ["rm -f /tmp/btzip." + "a" * 32 + ".zip"]


async def test_a_user_gets_the_agents_file_in_the_browser(pages, ui_stack, space):
    """The whole way: the agent shares a file, the user sees a card, opens it, downloads it, and browses the folder."""
    from .fakes import call, finish, say
    machine = ui_stack.computer()
    scripted = machine.call

    async def answer(path, payload=None, **kwargs):
        return await (space.call if path == "/computer/files" else scripted)(path, payload, **kwargs)

    machine.call, machine.stream_file = answer, space.stream_file
    page = await pages.new()
    ui_stack.backend.queue([call("share_file", {"paths": ["reports/résumé.md", "chart.png"]}, cid="s1"), finish("tool_calls")],
                           [*say("Here is [the report](sandbox:/workspace/reports/résumé.md)."), finish("stop")])
    await page.get_by_test_id("composer-input").fill("send me the report file")
    await page.get_by_test_id("composer-input").press("Enter")
    await page.wait_for_selector("[data-role=assistant][data-status=stop]", timeout=20000)
    cards = page.get_by_test_id("file-card")
    assert await cards.count() == 2 and "résumé.md" in await cards.first.inner_text()

    await page.reload()                                                                # the card is part of the saved answer
    await page.wait_for_selector("[data-testid=file-card]", timeout=15000)
    async with page.expect_download() as waiting:
        await cards.first.get_by_test_id("file-download").click()
    download = await waiting.value
    assert download.suggested_filename == "résumé.md"
    assert open(await download.path(), encoding="utf-8").read() == "# Findings\n"

    await page.get_by_test_id("file-link").click()
    await page.wait_for_selector("[data-testid=file-view] h1:text-is('Findings')")
    await page.get_by_test_id("files-close").click()
    await page.get_by_test_id("files-button").click()
    await page.locator("[data-testid=files-row][data-path=reports] .f-open").click()
    await page.locator("[data-testid=files-row][data-path='reports/deep']").wait_for()
    # a link to the network keys is listed, and cannot be opened
    assert await page.locator("[data-testid=files-row][data-path='reports/key.txt'] .f-open").is_disabled()
