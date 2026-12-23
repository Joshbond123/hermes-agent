import itertools

import httpx
import pytest

from blackthorn import prompts
from blackthorn.agent import ThinkFilter
from blackthorn.openhands_computer import UsageLedger
from blackthorn.route import DEFAULT_MODEL, RouteResolver, context_tokens


# ---- ThinkFilter: never eats normal text, whatever the chunking -----------------------------------------------
def run_filter(chunks):
    f = ThinkFilter()
    vis, hid = [], []
    for c in chunks:
        v, h = f.feed(c)
        vis.append(v), hid.append(h)
    v, h = f.flush()
    return "".join(vis) + v, "".join(hid) + h


def test_think_block_is_hidden_at_every_possible_split_point():
    text = "<think>secret plan</think>Hello <b>world</b> a < b > c"
    for i, j in itertools.combinations(range(len(text) + 1), 2):
        vis, hid = run_filter([text[:i], text[i:j], text[j:]])
        assert vis == "Hello <b>world</b> a < b > c" and hid == "secret plan", (i, j)


def test_plain_text_passes_through_untouched():
    for t in ["Hello", "x < y", "a<th b", "<t", "1 <", "<<<think>"]:
        for k in range(1, len(t) + 1):
            vis, hid = run_filter([t[i:i + k] for i in range(0, len(t), k)])
            assert (vis + hid) == t.replace("<think>", "") and (hid == "" or "<think>" in t)


def test_unclosed_think_is_never_shown():
    vis, hid = run_filter(["Answer? <think>never closed"])
    assert vis == "Answer? " and hid == "never closed"


# ---- prompts / context budget -----------------------------------------------------------------------------------
def test_fit_history_keeps_newest_and_starts_with_user():
    hist = [{"role": "user", "content": "u1 " * 200}, {"role": "assistant", "content": "a1 " * 200},
            {"role": "user", "content": "u2"}, {"role": "assistant", "content": "a2"}]
    kept = prompts.fit_history(hist, budget_tokens=60)
    assert [m["content"] for m in kept] == ["u2", "a2"]
    assert prompts.fit_history(hist, budget_tokens=10_000) == hist
    assert prompts.fit_history([], 100) == []


def test_fit_history_clips_a_single_oversized_recent_turn():
    kept = prompts.fit_history([{"role": "user", "content": "z" * 5000}], budget_tokens=200)
    assert len(kept) == 1 and len(kept[0]["content"]) < 900 and kept[0]["content"].startswith("[…earlier")


def test_shrink_tool_messages_stubs_old_outputs_first():
    def pair(cid, text):
        return [{"role": "assistant", "content": "", "tool_calls": [
                    {"id": cid, "type": "function", "function": {"name": "run_command", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": cid, "content": text}]
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "q"},
            *pair("1", "A" * 3000), *pair("2", "B" * 3000)]
    assert prompts.shrink_tool_messages(msgs, budget_tokens=1200)
    assert msgs[3]["content"] == prompts.STUB and msgs[5]["content"].startswith("B")
    assert prompts.shrink_tool_messages(msgs, budget_tokens=300)
    assert prompts.estimate_messages(msgs) <= 300
    assert any(m.get("role") == "user" and m["content"] == "q" for m in msgs)


def test_system_prompt_composition_is_small_and_contains_context():
    text = prompts.system_prompt("Be brief.", ["likes tea", "lives in Ibadan"])
    assert "Be brief." in text and "likes tea" in text and "Today is" in text
    # The Superpowers bootstrap is part of the prompt (there is no plugin loader here), so the budget
    # allows for it — but it must stay a small fraction of the context window, not a wall of text.
    assert len(text) < 2600, len(text)
    assert "skill_load" in text and "systematic-debugging" in text and "verification-before-completion" in text
    assert "NEVER" not in prompts.BASE_PROMPT


def test_safe_filename():
    assert prompts.safe_filename("../../etc/pass wd.txt") == "pass_wd.txt"
    assert prompts.safe_filename("") == "file" and prompts.safe_filename("a" * 300).startswith("a" * 80)


# ---- the model route is NVIDIA, configured by environment -------------------------------------------------------------
def test_the_route_is_nvidia_and_reads_its_settings_from_the_environment(monkeypatch):
    monkeypatch.delenv("NVIDIA_BASE_URL", raising=False)      # the default base URL, not a test double
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-test-key")
    monkeypatch.setenv("BLACKTHORN_MODEL", "nvidia/nemotron-3-ultra-550b-a55b")
    import asyncio
    route = asyncio.run(RouteResolver().get())
    assert route.provider == "nvidia" and route.url.startswith("https://integrate.api.nvidia.com")
    assert route.model == "nvidia/nemotron-3-ultra-550b-a55b" and route.api_key == "nvapi-test-key"


def test_without_a_key_the_route_fails_loudly_instead_of_inventing_one(monkeypatch):
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    import asyncio
    from blackthorn.route import RouteError
    with pytest.raises(RouteError) as exc:
        asyncio.run(RouteResolver().get())
    assert exc.value.code == "model_unconfigured"


def test_the_default_model_is_nemotron_3_ultra():
    assert DEFAULT_MODEL == "nvidia/nemotron-3-ultra-550b-a55b"


def test_context_budget_is_a_planning_budget_not_the_provider_ceiling(monkeypatch):
    monkeypatch.setenv("BLACKTHORN_CONTEXT_TOKENS", "65536")
    assert context_tokens() == 65536
    monkeypatch.setenv("BLACKTHORN_CONTEXT_TOKENS", "12")          # nonsense is ignored, not obeyed
    assert context_tokens() == 131072


# ---- usage hours are measured, never invented --------------------------------------------------------------------------
class _SettingsStore:
    def __init__(self): self.values = {}
    async def get_setting(self, key): return self.values.get(key, "")
    async def set_setting(self, key, value): self.values[key] = value


async def test_usage_ledger_counts_only_observed_running_intervals():
    import time
    ledger = UsageLedger(_SettingsStore())
    await ledger.open_interval("cs-1")
    assert (await ledger.seconds_this_month()) >= 0.0
    await ledger.close_interval()
    total = await ledger.seconds_this_month()
    assert total >= 0.0
    # an interval from another month is not counted in this one
    store = _SettingsStore()
    import json
    store.values[UsageLedger.KEY] = json.dumps([{"name": "cs-1", "start": 0.0, "end": 3600.0}])
    assert await UsageLedger(store).seconds_this_month(now=time.time()) < 1.0


async def test_a_slow_boot_starts_the_idle_clock_when_the_machine_is_ready(monkeypatch):
    """A sandbox that takes longer to boot than the idle window must not be paused on arrival.

    Real boots spend a minute in image pull and the privacy layer; the accelerated shutdown test
    (BLACKTHORN_IDLE_STOP_SECONDS=40) exposed the old clock, which started before the boot and had
    already expired by the time the machine answered.
    """
    import time as _time

    from blackthorn.openhands_computer import OpenHandsComputer

    computer = OpenHandsComputer(httpx.AsyncClient(), object(), idle_stop_s=5, sandbox_id="slowBoot00001")
    computer._last_activity = _time.time() - 600

    async def slow_boot(*_a, **_k):
        _time.sleep(0)          # a real boot blocks for minutes; the clock must not care
        computer._last_activity = _time.time() - 600
        return {"id": "slowBoot00001", "status": "RUNNING", "session_api_key": "k",
                "exposed_urls": [{"name": "AGENT_SERVER", "url": "https://agent.invalid"}]}

    async def attach(*_a, **_k):
        computer._last_activity = _time.time() - 600     # boot time still counts as idle

    async def after_start(*_a, **_k):
        # This test is about the idle clock, not the privacy gate; the gate has its own tests.
        computer._privacy_ready = True
        return None

    computer._resolve, computer._attach, computer._after_start = slow_boot, attach, after_start
    await computer.ensure_running(timeout=1)

    assert computer._state == "ON"
    assert computer.idle_seconds() < 1, "the window starts when the machine is ready, not when it is asked for"
    assert (await computer.maybe_stop())["reason"] == "recent_activity"


async def test_the_privacy_layer_ships_its_check_script_too():
    """A fresh sandbox must be able to prove its own state from a terminal: check.sh rides along."""
    from blackthorn.privacy import PrivacyManager

    class Shell:
        def __init__(self):
            self.commands, self.shipped = [], False

        async def exec(self, cmd, timeout=30):
            self.commands.append(cmd)
            if "sha256sum /workspace/privacy/" in cmd and ".btput-" not in cmd:
                import hashlib
                from pathlib import Path
                assets = Path(__file__).resolve().parents[1] / "computer_assets" / "privacy"
                paths = [x for x in cmd.split() if x.startswith("/workspace/privacy/")]
                return {"exit_code": 0, "stdout": "".join(
                    f"{hashlib.sha256((assets / x.rsplit('/', 1)[1]).read_bytes()).hexdigest()}  {x}\n"
                    for x in paths if (assets / x.rsplit("/", 1)[1]).exists() and self.shipped)}
            return {"exit_code": 0, "stdout": ""}

    shell = Shell()
    layer = PrivacyManager(proton_private_key="k", proton_peer_public_key="p",
                           proton_endpoint="1.2.3.4:51820", mode="vpn")
    await layer._ship(shell)
    written = " ".join(shell.commands)
    for name in ("privacy.sh", "check.sh", "identity.sh", "browser.sh", "katzenpost.sh", "policy.sh",
                 "README.md"):
        assert name in written, f"{name} must reach the machine"
    assert "chmod 755" in written and "chmod 644" in written

    shell.commands.clear()
    shell.shipped = True
    await layer._ship(shell)
    again = " ".join(shell.commands)
    assert len([c for c in shell.commands if "sha256sum" in c and ".btput-" not in c]) == 1, "one question, not one per file"
    assert "privacy.sh.btput-" not in again and "identity.sh.btput-" not in again, "an unchanged script is not uploaded twice"


async def test_the_policy_is_verified_on_the_machine_and_reported_as_json():
    """The policy is only worth anything if the machine can be asked whether it still matches."""
    from blackthorn.privacy import PrivacyManager

    class Shell:
        def __init__(self, payload):
            self.payload = payload
            self.commands = []

        async def exec(self, cmd, timeout=30):
            self.commands.append(cmd)
            if "policy.sh verify" in cmd:
                return {"exit_code": 0, "stdout": self.payload}
            return {"exit_code": 0, "stdout": ""}

    state = ('{"compliant":true,"recorded_digest":"abc","live_digest":"abc","drift":[],'
             '"items":{"host_identifiers":"hidden"}}')
    shell = Shell(state)
    layer = PrivacyManager(proton_private_key="k", proton_peer_public_key="p",
                           proton_endpoint="1.2.3.4:51820", mode="vpn")

    report = await layer.policy(shell)
    assert report["ok"] is True and report["live_digest"] == "abc"
    assert report["items"]["host_identifiers"] == "hidden"

    drifted = Shell(state.replace('"compliant":true', '"compliant":false').replace('"drift":[]', '"drift":["tcp_stack"]'))
    report = await layer.policy(drifted, apply=True)
    assert report["ok"] is False and report["drift"] == ["tcp_stack"]
    assert any("policy.sh apply" in c for c in drifted.commands), "apply must re-run the policy, not just report it"


async def test_the_policy_is_applied_even_when_no_vpn_profile_is_configured():
    """A deployment with no Proton key must still harden its machines: policy is not a credential."""
    from blackthorn.privacy import PrivacyManager

    class Shell:
        def __init__(self):
            self.commands = []

        async def exec(self, cmd, timeout=30):
            self.commands.append(cmd)
            if "policy.sh verify" in cmd:
                return {"exit_code": 0, "stdout": '{"compliant":true,"drift":[],"live_digest":"abc"}'}
            return {"exit_code": 0, "stdout": ""}

    shell = Shell()
    layer = PrivacyManager(proton_private_key="", proton_peer_public_key="", proton_endpoint="", mode="vpn")
    assert not layer.configured

    state = await layer.ensure(shell)
    written = " ".join(shell.commands)
    assert "policy.sh apply" in written, "the policy must be applied without any credentials"
    assert state["ok"] is True and state["mode"] == "none"
    assert "network layer is not applied" in state["error"]
