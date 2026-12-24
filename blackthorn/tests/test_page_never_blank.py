"""The chat page stays on screen whatever the server answers.

React removes the whole page when one component meets a value it cannot draw. Every case below is an
answer that left version 5.22.0 with an empty ``#root``: a blank screen right after the chat appeared.
"""

from __future__ import annotations

import copy
import json

import httpx
import pytest

from .fakes import call, finish, pause, say

pytest.importorskip("playwright")
pytestmark = pytest.mark.asyncio

GONE = object()
ODD = {"x": 1}
S, M, K, C, V, P = "/api/chat/sessions", "/api/models", "/api/kaggle/status", "/api/colab/accounts", "/api/version", "/api/computer/status"
CHAT = "chat"
CASES = [
    *[(S, "", v) for v in ([], "text", ODD, 7)], *[(S, "sessions", v) for v in (None, ODD, 7, GONE)], (S, "sessions.0", None), (S, "sessions.0.title", ODD),
    *[(M, "", v) for v in ([], "text", ODD)], *[(M, "models", v) for v in (None, ODD, "text", GONE)], (M, "models.0", None), (M, "models.0.label", ODD),
    (K, "usage.hours_remaining", ODD), (K, "health", None), *[(C, "accounts", v) for v in (ODD, "text")],
    *[(V, "", v) for v in ([], ODD)], (V, "version", ODD), *[(V, "commit", v) for v in (None, ODD, 7, GONE)],
    (P, "error", ODD), (P, "state", None), (P, "sandbox", ODD), (P, "privacy", "text"),
    *[(CHAT, "", v) for v in ([], ODD)], *[(CHAT, "session", v) for v in (None, GONE)], (CHAT, "session.title", ODD),
    *[(CHAT, "messages", v) for v in (None, ODD, "text", GONE)], *[(CHAT, "messages.1", v) for v in (None, ODD, 7)], (CHAT, "messages.0.id", GONE),
    (CHAT, "messages.0.content", ODD), *[(CHAT, "messages.1.parts", v) for v in (None, ODD, "text", GONE)], (CHAT, "messages.1.parts.0", None),
    *[(CHAT, "messages.1.parts.0.text", v) for v in (None, ODD, 7, [], GONE)], (CHAT, "messages.1.parts.1.name", GONE), (CHAT, "messages.1.parts.1.name", ODD),
    (CHAT, "messages.1.parts.1.summary", ODD), (CHAT, "messages.1.parts.1.files", ODD), (CHAT, "messages.1.parts.1.files", [None, {"size": 1}]),
    (CHAT, "messages.1.parts.1.sources", ODD), (CHAT, "messages.1.meta.error", "text"), (CHAT, "messages.1.meta.model", ODD), (CHAT, "messages.1.status", ODD),
]


def changed(body, path: str, value):
    """``body`` with the value at the dotted ``path`` replaced, or removed for ``GONE``."""
    if not path:
        return value
    out = copy.deepcopy(body)
    at = out
    keys = [int(k) if k.isdigit() else k for k in path.split(".")]
    for key in keys[:-1]:
        at = at[key]
    if value is GONE:
        del at[keys[-1]]
    else:
        at[keys[-1]] = value
    return out


async def _answers(ui_stack):
    ui_stack.backend.queue([*say("Let me look. ", 1), call("run_command", {"command": "ls"}, cid="c1"), finish("tool_calls")], [*say("# Done\n\n- a\n", 2), finish("stop")])
    await ui_stack.stream({"message": "list the files"})
    async with httpx.AsyncClient(base_url=ui_stack.url, timeout=60) as c:
        sid = (await c.get(S)).json()["sessions"][0]["id"]
        paths = ("/api/auth/status", S, M, K, C, V, P, "/api/computer/usage", f"{S}/{sid}")
        answers = {p: (await c.get(p)).json() for p in paths}
    assert [p["type"] for p in answers[f"{S}/{sid}"]["messages"][1]["parts"]] == ["text", "tool", "text"], "the cases name parts by position"
    return sid, answers


async def test_no_answer_of_the_server_blanks_the_page(browser, ui_stack):
    sid, answers = await _answers(ui_stack)
    ctx = await browser.new_context(viewport={"width": 1280, "height": 800})
    page = await ctx.new_page()
    crashes, now = [], {}
    page.on("pageerror", lambda e: crashes.append(str(e)))

    async def route(r):      # one parameter only: Playwright passes the request as a second one
        path = r.request.url.split(ui_stack.url)[1].split("?")[0]
        if path in now:
            now["served"] = True
            await r.fulfill(json=now[path])
        elif path in answers:
            await r.fulfill(json=answers[path])
        else:
            await r.continue_()
    await page.route("**/api/**", route)

    failed = []
    for api, where, value in CASES:
        path = f"{S}/{sid}" if api == CHAT else api
        now.clear()
        crashes.clear()
        now[path] = changed(answers[path], where, value)
        await page.goto(f"{ui_stack.url}/c/{sid}")
        await page.wait_for_load_state("networkidle")
        name = f"{api} {where or '(all of it)'} = {'removed' if value is GONE else json.dumps(value)}"
        assert now.get("served"), f"the changed answer was never asked for: {name}"
        if not await page.get_by_test_id("composer-input").count():
            failed.append(f"no message box: {name}")
        elif await page.locator("[data-testid=page-error], [data-testid^=part-error-]").count() or crashes:
            failed.append(f"a part failed: {name} {crashes[:1]}")
    assert not failed, "\n".join(failed)


async def test_a_fault_is_contained_and_reaches_the_server_log(browser, ui_stack, caplog):
    """A crash that no cleaning foresees: the page's own code is made to fail while it draws the sidebar."""
    ctx = await browser.new_context(viewport={"width": 1280, "height": 800})
    page = await ctx.new_page()
    await page.add_init_script("const m = Array.prototype.map; Array.prototype.map = function (...a) { if (window.__hurt && this.includes('Today')) throw new Error('drawing broke'); return m.apply(this, a) };"
                               "const f = Array.prototype.filter; Array.prototype.filter = function (...a) { if (this.includes('Yesterday') && this.length === 5) throw new Error('drawing broke'); return f.apply(this, a) }")
    await page.goto(ui_stack.url)
    await page.get_by_test_id("part-error-sidebar").wait_for(timeout=15000)
    assert await page.get_by_test_id("composer-input").is_visible()
    assert await page.get_by_test_id("header").is_visible()
    await page.wait_for_timeout(500)
    lines = [r.getMessage() for r in caplog.records if "page error in sidebar" in r.getMessage()]
    assert len(lines) == 1 and "drawing broke" in lines[0] and "browser=" in lines[0] and "\n" not in lines[0]


async def test_error_reports_are_limited_and_redacted(ui_stack, caplog):
    async with httpx.AsyncClient(base_url=ui_stack.url) as c:
        key = "nvapi-" + "A1b2C3d4" * 8
        first = await c.post("/api/client-error", json={"where": "x", "message": f"bad\nline {key}", "stack": "s"})
        assert first.status_code == 200
        assert (await c.post("/api/client-error", json={"where": "x", "message": "m" * 501})).status_code == 422
        logged = [(await c.post("/api/client-error", json={"where": "x", "message": "again"})).json()["logged"] for _ in range(30)]
    assert True in logged and logged[-1] is False
    line = next(r.getMessage() for r in caplog.records if "page error in x" in r.getMessage())
    assert key not in line and "\n" not in line


async def test_the_page_says_so_when_its_script_cannot_start(browser, ui_stack):
    page = await (await browser.new_context()).new_page()
    await page.route("**/assets/*.js", lambda r: r.abort())
    await page.goto(ui_stack.url)
    boot = page.locator(".boot")
    assert float(await boot.evaluate("e => getComputedStyle(e).opacity")) == 0      # a normal start shows nothing first
    await page.wait_for_timeout(5800)
    assert float(await boot.evaluate("e => getComputedStyle(e).opacity")) == 1
    assert "reload" in await boot.inner_text()


# What a restricted or an older browser lacks. The first four left 5.22.0 with an empty page right after the
# sign-in; without ``AbortSignal.timeout`` no request was ever sent.
NO_LISTENER = "for (const n of ['addEventListener', 'removeEventListener']) Object.defineProperty(MediaQueryList.prototype, n, {value: undefined, configurable: true});"
NO_FUNCTIONS = "delete AbortSignal.timeout; delete Object.hasOwn; delete Array.prototype.at; delete String.prototype.at;"
LACKING = {
    "storage is blocked": "Object.defineProperty(window, 'localStorage', {get() {throw new DOMException('denied', 'SecurityError')}});",
    "an in-app browser without storage": "Object.defineProperty(window, 'localStorage', {value: null});",
    "media queries without events": NO_LISTENER,
    "all older functions missing": NO_LISTENER + NO_FUNCTIONS,
    "no request timeouts": "delete AbortSignal.timeout;",
}


@pytest.mark.parametrize("mobile", [False, True], ids=["desktop", "phone"])
async def test_a_browser_that_lacks_something_still_shows_the_chat(browser, ui_stack, mobile):
    sid, _answers_unused = await _answers(ui_stack)
    failed = []
    for name, script in LACKING.items():
        ctx = await browser.new_context(viewport={"width": 390, "height": 740} if mobile else {"width": 1280, "height": 800}, is_mobile=mobile, has_touch=mobile)
        page = await ctx.new_page()
        crashes = []
        page.on("pageerror", lambda e, crashes=crashes: crashes.append(str(e)))
        await page.add_init_script(script)
        await page.goto(f"{ui_stack.url}/c/{sid}")
        try:
            await page.locator("[data-role=assistant] h1", has_text="Done").wait_for(timeout=15000)
            assert await page.get_by_test_id("composer-input").is_visible()
        except Exception:  # noqa: BLE001 - every condition is tried before the test speaks
            failed.append(f"{name}: {crashes[:1]} {(await page.locator('body').inner_text())[:80]!r}")
        if crashes:
            failed.append(f"{name}: {crashes[0]}")
        await ctx.close()
    assert not failed, "\n".join(failed)


async def test_reloading_while_the_agent_works_keeps_the_chat(browser, ui_stack):
    ui_stack.backend.queue([*say("Let me look. ", 1), call("run_command", {"command": "ls"}, cid="c1"), finish("tool_calls")],
                           [*say("First half. ", 2), pause(6), *say("Second half.", 2), finish("stop")])
    page = await (await browser.new_context(viewport={"width": 1280, "height": 800})).new_page()
    crashes = []
    page.on("pageerror", lambda e: crashes.append(str(e)))
    await page.goto(ui_stack.url)
    await page.get_by_test_id("composer-input").fill("list the files")
    await page.keyboard.press("Enter")
    await page.locator("[data-role=assistant]", has_text="First half").wait_for(timeout=20000)
    for _ in range(3):
        await page.reload()
        await page.locator("[data-role=user]", has_text="list the files").wait_for(timeout=15000)
        assert await page.get_by_test_id("composer-input").is_visible()
    await page.locator("[data-role=assistant]", has_text="Second half").wait_for(timeout=20000)
    assert not crashes and not await page.locator("[data-testid=page-error], [data-testid^=part-error-]").count()
