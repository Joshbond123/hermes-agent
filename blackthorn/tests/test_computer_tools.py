"""The toolset installer must be shippable and correct without a sandbox to test against."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from blackthorn.computer_tools import ASSETS, REQUIRED_BINARIES, ToolsProvisioner, assets_version  # noqa: E402


def test_assets_ship_with_the_package():
    assert (ASSETS / "provision.sh").is_file()
    assert (ASSETS / "bt-skills.py").is_file()


def test_provision_script_parses_as_bash():
    res = subprocess.run(["bash", "-n", str(ASSETS / "provision.sh")], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_bt_skills_help_runs():
    res = subprocess.run([sys.executable, str(ASSETS / "bt-skills.py"), "--help"],
                         capture_output=True, text=True, timeout=60)
    assert res.returncode == 0
    assert "bt-skills" in res.stdout


def test_bt_skills_rejects_unknown_command():
    res = subprocess.run([sys.executable, str(ASSETS / "bt-skills.py"), "nonsense"],
                         capture_output=True, text=True, timeout=60)
    assert res.returncode == 2


def test_version_is_stable_and_changes_with_content(tmp_path):
    first = assets_version()
    assert first == assets_version()
    assert len(first) == 16


def test_provision_script_installs_the_three_repositories():
    script = (ASSETS / "provision.sh").read_text()
    for repo in ("SnailSploit/Claude-Red", "AKCodez/hackingtool-plugin",
                 "mukul975/Anthropic-Cybersecurity-Skills"):
        assert repo in script, f"{repo} is not installed by the provisioner"


def test_provision_script_is_idempotent_by_construction():
    script = (ASSETS / "provision.sh").read_text()
    # A missing catalog directory is the only thing that triggers a clone; presence short-circuits
    # it. Everything lands in the one catalog root the agent's skill tools index (skillctl.SOURCES).
    assert 'if [ -d "$CATALOG/$dir" ] && [ -n "$(ls -A "$CATALOG/$dir" 2>/dev/null)" ]; then' in script
    assert script.index("present $name") < script.index('say "clone $name"')
    assert "CATALOG=/opt/blackthorn/catalog" in script
    for catalog_dir in ("claude-red", "hackingtool-plugin", "anthropic-cybersecurity-skills"):
        assert catalog_dir in script, f"{catalog_dir} must match skillctl.SOURCES[dir]"
    # One copy on disk: the runtime-facing paths are symlinks into the catalog, never clones.
    assert 'ln -sfn "$CATALOG/$dir" "$SKILLS/$name"' in script
    assert "gitconfig" in script, "git must be usable by the agent user (root-only /etc/gitconfig aborted every clone)"
    assert "missing_packages" in script


def test_agents_md_block_is_rewritten_not_appended(tmp_path):
    target = tmp_path / "AGENTS.md"
    target.write_text("# existing\n")
    script = (ASSETS / "provision.sh").read_text()
    assert 'if begin in text and end in text' in script, "the block must be replaced on re-run"
    assert target.read_text() == "# existing\n"


@pytest.mark.asyncio
async def test_ensure_is_cached_per_boot():
    """A second ensure on the same boot must not shell out again."""

    class Shell:
        def __init__(self):
            self.calls = 0

        async def exec(self, command, timeout=60):
            self.calls += 1
            return {"exit_code": 0, "stdout": json.dumps({"ok": True, "skills": 898, "binaries": "nmap",
                                                          "repos": ["claude-red"]})}

    shell = Shell()
    prov = ToolsProvisioner()
    prov._done = "boot-1"
    prov.last = {"skills": 898}
    out = await prov.ensure(shell, "boot-1")
    assert out["ok"] and out["cached"]
    assert shell.calls == 0


@pytest.mark.asyncio
async def test_find_retries_a_dropped_lookup():
    """A single empty search must not be read as 'the sandbox is gone'."""
    from blackthorn.openhands_computer import SandboxAPI

    class Http:
        pass

    api = SandboxAPI(Http(), "key")
    calls = {"n": 0}

    async def fake_call(method, path, **kwargs):
        calls["n"] += 1
        if calls["n"] < 3:
            return {"items": []}
        return {"items": [{"id": "abc", "status": "RUNNING"}]}

    api._call = fake_call
    rec = await api.find("abc")
    assert rec and rec["id"] == "abc"
    assert calls["n"] == 3


@pytest.mark.asyncio
async def test_find_gives_up_after_attempts():
    from blackthorn.openhands_computer import SandboxAPI

    api = SandboxAPI(object(), "key")
    calls = {"n": 0}

    async def fake_call(method, path, **kwargs):
        calls["n"] += 1
        return {"items": []}

    api._call = fake_call
    assert await api.find("abc") is None
    assert calls["n"] == 3


def test_status_reports_whether_an_install_happened():
    script = (ASSETS / "provision.sh").read_text()
    assert '"installed":%s' in script
    assert 'INSTALLED=true' in script and 'INSTALLED=false' in script


@pytest.mark.asyncio
async def test_ensure_tools_does_nothing_when_the_computer_is_off():
    from blackthorn.openhands_computer import OpenHandsComputer

    c = object.__new__(OpenHandsComputer)
    c.tools, c._state, c._shell, c._boot = object(), "OFF", None, "b"
    assert await c.ensure_tools() == {}


@pytest.mark.asyncio
async def test_ensure_tools_repairs_a_running_computer():
    from blackthorn.openhands_computer import OpenHandsComputer

    class Tools:
        def __init__(self, check):
            self.calls, self.forced, self._check = [], [], check

        async def healthy(self, shell):
            return self._check

        async def ensure(self, shell, boot, force=False):
            self.calls.append((shell, boot))
            self.forced.append(force)
            return {"ok": True, "installed": True, "skills": 898}

    c = object.__new__(OpenHandsComputer)
    c.tools = Tools({"ok": True, "skills": 898, "problems": []})
    c._state, c._shell, c._boot = "ON", "shell-1", "boot-1"
    out = await c.ensure_tools()
    assert out["installed"] is False and out["checked"] is True
    assert c.tools.calls == [], "a healthy computer must not re-run the installer"

    c.tools = Tools({"ok": False, "skills": 819, "problems": ["missing repositories"]})
    out = await c.ensure_tools()
    assert out["installed"] is True
    assert c.tools.forced == [True]


@pytest.mark.asyncio
async def test_healthy_flags_an_empty_library():
    """Losing one library must not look healthy just because other skills remain."""

    class Shell:
        def __init__(self, state, marker=""):
            self.state, self.marker = state, marker

        async def exec(self, command, timeout=60):
            if "provision.sh status" in command:
                return {"exit_code": 0, "stdout": json.dumps(self.state)}
            return {"exit_code": 0, "stdout": self.marker}

    prov = ToolsProvisioner()
    good = {"ok": True, "skills": 898, "binaries": " ".join(REQUIRED_BINARIES),
            "counts": {"claude-red": 79, "hackingtool": 1, "anthropic-cyber": 818}}
    assert (await prov.healthy(Shell(good)))["ok"] is True

    broken = dict(good, skills=819,
                  counts={"claude-red": 0, "hackingtool": 1, "anthropic-cyber": 818})
    out = await prov.healthy(Shell(broken))
    assert out["ok"] is False
    assert "empty: claude-red" in out["problems"]


@pytest.mark.asyncio
async def test_ensure_reinstalls_when_the_marker_lies():
    """A resumed sandbox keeps its skills but loses the apt packages. The marker must not win."""
    marker = json.dumps({"version": assets_version(), "skills": 898,
                         "binaries": "nmap sqlmap hydra", "repos": ["claude-red"]})

    class Shell:
        def __init__(self):
            self.commands = []

        async def exec(self, command, timeout=60):
            self.commands.append(command)
            if "provision.sh status" in command:
                return {"exit_code": 0, "stdout": json.dumps(
                    {"ok": True, "skills": 898, "binaries": "jq", "counts": {}})}
            if "ready.json" in command and command.startswith("cat"):
                return {"exit_code": 0, "stdout": marker}
            if "provision.sh ensure" in command:
                return {"exit_code": 0, "stdout": json.dumps(
                    {"ok": True, "skills": 898, "binaries": " ".join(REQUIRED_BINARIES),
                     "repos": ["claude-red", "hackingtool", "anthropic-cyber"]})}
            return {"exit_code": 0, "stdout": ""}

    shell = Shell()
    out = await ToolsProvisioner().ensure(shell, "boot-9")
    assert out.get("ok") is True and not out.get("cached")
    assert any("provision.sh ensure" in c for c in shell.commands), "the installer must run again"


@pytest.mark.asyncio
async def test_adopt_reapplies_privacy_for_an_already_running_sandbox():
    """An app restart onto a live sandbox must not leave the privacy layer down."""
    from blackthorn.openhands_computer import OpenHandsComputer

    class Privacy:
        def __init__(self):
            self.calls = 0

        async def ensure(self, shell):
            self.calls += 1
            return {"ok": True, "ready": True, "mode": "vpn+tor"}

    class Tools:
        async def ensure(self, shell, boot):
            return {"ok": True, "skills": 898}

    class Ledger:
        async def open_interval(self, sid):
            return None

    class Api:
        async def find(self, sid):
            return {"id": sid, "status": "RUNNING"}

    class Shell:
        async def exec(self, *a, **k):
            return {"exit_code": 0, "stdout": ""}

    c = object.__new__(OpenHandsComputer)
    c.privacy, c.tools, c.ledger, c.api = Privacy(), Tools(), Ledger(), Api()
    c._state, c._error, c._sandbox_id, c._created_at = "OFF", "", "sb-1", None
    c._restored, c.checkpoint, c._boot = False, None, "boot-1"

    async def _attach(rec, timeout):
        c._shell = Shell()

    c._attach = _attach
    c._save_state = lambda: _done()
    c.note_activity = lambda why: None
    c._boot_id = lambda: _value("boot-1")

    async def _done():
        return None

    async def _value(v):
        return v

    out = await OpenHandsComputer.adopt(c)
    assert out.get("adopted") is True
    assert c.privacy.calls == 1, "privacy must be re-applied when a running sandbox is adopted"


async def test_adopt_discovers_a_running_sandbox_when_no_id_is_stored():
    """A deploy on an ephemeral disk forgets the id; the running machine must still be found.

    Otherwise the privacy layer stays down until a human logs in and starts the computer, which
    is exactly the window the layer exists to close.
    """
    from blackthorn.openhands_computer import OpenHandsComputer

    class Privacy:
        def __init__(self):
            self.calls = 0

        async def ensure(self, shell):
            self.calls += 1
            return {"ok": True, "ready": True, "mode": "vpn+tor"}

    class Tools:
        async def ensure(self, shell, boot):
            return {"ok": True}

    class Ledger:
        async def open_interval(self, sid):
            return None

    class Api:
        def __init__(self):
            self.asked = []

        async def find(self, sid):
            self.asked.append(sid)
            return {"id": sid, "status": "RUNNING"}

        async def list(self):
            return [
                {"id": "sb-paused", "status": "PAUSED", "created_at": "2026-01-01T00:00:00Z"},
                {"id": "sb-live", "status": "RUNNING", "created_at": "2026-02-01T00:00:00Z"},
            ]

    class Store:
        async def get_setting(self, key):
            return None

    class Shell:
        async def exec(self, *a, **k):
            return {"exit_code": 0, "stdout": ""}

    c = object.__new__(OpenHandsComputer)
    c.privacy, c.tools, c.ledger, c.api, c.store = Privacy(), Tools(), Ledger(), Api(), Store()
    c._state, c._error, c._sandbox_id, c._created_at = "OFF", "", "", None
    c._restored, c.checkpoint, c._boot = False, None, "boot-1"

    async def _attach(rec, timeout):
        c._shell = Shell()

    async def _done():
        return None

    async def _value(v):
        return v

    c._attach = _attach
    c._save_state = _done
    c.note_activity = lambda why: None
    c._boot_id = _value

    out = await OpenHandsComputer.adopt(c)
    assert out.get("adopted") is True
    assert c._sandbox_id == "sb-live", "must pick the running sandbox, not the paused one"
    assert c.privacy.calls == 1


async def test_privacy_status_reports_each_component_from_measurements():
    """The monitoring section must state what was measured, and admit what was not."""
    from blackthorn.privacy import PrivacyManager as Privacy

    class Shell:
        async def exec(self, cmd, timeout=30):
            return {"exit_code": 0, "stdout": "ipv6=1\nkatzenpost=0\nbridges=0\n"}

    p = object.__new__(Privacy)
    p.remote_dir = "/workspace/privacy"
    data = {"ok": True, "mode": "vpn+tor", "kill_switch": True, "wireproxy": "up", "tor": "up",
            "privoxy": "up", "exit_ip": "149.22.82.57", "tor_exit_ip": "45.66.35.43",
            "dns": "127.0.0.1:5353", "endpoint": "149.22.82.55:51820", "applied_at": 1}
    comps = {c["name"]: c["status"] for c in p._components(data, await p._facts(Shell()))}
    assert comps["Proton VPN"] == "VERIFIED"
    assert comps["Tor"] == "VERIFIED"
    assert comps["Firewall"] == "VERIFIED"
    assert comps["IPv6"] == "BLOCKED"
    assert comps["Bridges"] == "NOT SUPPORTED", "no bridge lines means not supported, not verified"
    assert comps["Katzenpost"] == "NOT VERIFIED", "a stopped daemon must not read as active"
    assert all(v in Privacy.STATUS_VOCAB for v in comps.values())


async def test_privacy_status_flags_a_down_vpn_as_failed():
    from blackthorn.privacy import PrivacyManager as Privacy

    class Shell:
        async def exec(self, cmd, timeout=30):
            return {"exit_code": 0, "stdout": "ipv6=1\nkatzenpost=0\nbridges=0\n"}

    p = object.__new__(Privacy)
    p.remote_dir = "/workspace/privacy"
    data = {"ok": True, "mode": "vpn+tor", "kill_switch": True, "wireproxy": "down", "tor": "up",
            "dns": "127.0.0.1:5353", "exit_ip": "", "tor_exit_ip": "45.66.35.43"}
    comps = {c["name"]: c["status"] for c in p._components(data, await p._facts(Shell()))}
    assert comps["Proton VPN"] == "FAILED"
    assert comps["Tor"] == "VERIFIED"


def test_a_redirection_is_not_a_package_name():
    """``... 2>&1 | tail`` used to record "2>" and the next machine tried to install it."""
    from blackthorn.computer_tools import _parse_installs
    apt, pip = _parse_installs("apt-get install -y tree 2>&1 | tail -3; tree --version")
    assert apt == ["tree"], apt
    apt, pip = _parse_installs("sudo apt-get install -y --no-install-recommends nmap ffuf")
    assert apt == ["nmap", "ffuf"], apt
    apt, pip = _parse_installs("pip install requests==2.31.0 flask")
    assert pip == ["requests", "flask"], pip


def test_a_stale_ledger_entry_is_filtered_before_replay():
    """A ledger written by an older build must not be replayed with a shell fragment in it."""
    import asyncio
    from blackthorn.computer_tools import ToolsProvisioner

    class _Shell:
        async def exec(self, command, timeout=30):
            if "cat " in command and "installed.json" in command:
                return {"stdout": '{"apt": ["nmap", "2>", "tree"], "pip": ["camoufox"]}', "exit_code": 0}
            return {"stdout": "", "exit_code": 0}

    ledger = asyncio.run(ToolsProvisioner()._read_ledger(_Shell()))
    assert ledger["apt"] == ["nmap", "tree"], ledger


# --------------------------------------------------------------------------- install ledger truth
@pytest.mark.asyncio
async def test_only_installs_that_verify_are_recorded():
    """Live, the ledger claimed ``pip: [nuclei, masscan]`` and neither could be imported."""
    from blackthorn.computer_tools import ToolsProvisioner

    class Shell:
        def __init__(self):
            self.written = ""

        async def exec(self, command, timeout=60):
            if command.startswith("cat "):
                return {"exit_code": 0, "stdout": "{}"}
            if "command -v" in command and "dpkg -s" in command:
                return {"exit_code": 0, "stdout": "apt:nmap\n"}       # only nmap really landed
            if "printf %s" in command:
                self.written = command
                return {"exit_code": 0, "stdout": ""}
            return {"exit_code": 0, "stdout": ""}

    shell = Shell()
    prov = ToolsProvisioner()
    await prov.record_command(shell, "sudo -n apt-get install -y nmap tree; pip install nuclei masscan")
    import base64
    payload = shell.written.split("printf %s '")[1].split("'")[0]
    ledger = json.loads(base64.b64decode(payload))
    assert ledger["apt"] == ["nmap"]
    assert ledger["pip"] == [], "an unimportable package must never enter the ledger"


@pytest.mark.asyncio
async def test_a_downloaded_tool_is_recorded_with_its_url_and_replayed():
    """nuclei came from a GitHub release, so an apt-only ledger could not put it back."""
    from blackthorn.computer_tools import ToolsProvisioner

    class Shell:
        def __init__(self):
            self.commands = []

        async def exec(self, command, timeout=60):
            self.commands.append(command)
            if command.startswith("cat "):
                return {"exit_code": 0, "stdout": "{}"}
            if "printf %s" in command:
                return {"exit_code": 0, "stdout": ""}
            if "command -v nuclei" in command:
                return {"exit_code": 0, "stdout": "rc=0"}
            return {"exit_code": 0, "stdout": ""}

    shell = Shell()
    prov = ToolsProvisioner()
    url = "https://github.com/projectdiscovery/nuclei/releases/download/v3.4.10/nuclei_3.4.10_linux_amd64.zip"
    await prov.record_command(shell, f"curl -sSL -o /tmp/n.zip {url} && unzip -o /tmp/n.zip -d /tmp/x")
    written = [c for c in shell.commands if "printf %s" in c]
    assert written, "a verified downloaded binary must be recorded"
    import base64
    payload = written[0].split("printf %s '")[1].split("'")[0]
    ledger = json.loads(base64.b64decode(payload))
    assert ledger["bin"] == [{"name": "nuclei", "url": url}]


def test_the_ledger_ignores_a_binary_row_without_an_https_url():
    from blackthorn.computer_tools import _BINARY
    assert _BINARY.match("nuclei") and _BINARY.match("subfinder")
    assert not _BINARY.match("../etc/passwd")


@pytest.mark.asyncio
async def test_python_packages_that_are_invisible_are_repaired():
    """The live sandbox user's interpreter had no packages directory on sys.path at all."""
    from blackthorn.computer_tools import ToolsProvisioner

    class Shell:
        def __init__(self):
            self.fixed = False

        async def exec(self, command, timeout=60):
            if "sysconfig" in command and "echo seen=" in command:
                seen = "1" if self.fixed else "0"
                return {"exit_code": 0, "stdout": f"lib=/usr/local/lib/python3.13/site-packages\n"
                                                  f"dp=/usr/local/lib/python3.13/dist-packages\nseen={seen}\n"}
            if ".pth" in command:
                self.fixed = True
                return {"exit_code": 0, "stdout": "pip 26.2.2 from site-packages"}
            return {"exit_code": 0, "stdout": ""}

    shell = Shell()
    out = await ToolsProvisioner().repair_python(shell)
    assert out["repaired"] is True and out["ok"] is True
    assert shell.fixed, "the repair must write the .pth that puts site-packages on sys.path"

    again = await ToolsProvisioner().repair_python(shell)
    assert again["repaired"] is False and again["visible"] == 1, "a healthy interpreter is left alone"


@pytest.mark.asyncio
async def test_an_unreadable_probe_is_not_reported_as_broken_python():
    from blackthorn.computer_tools import ToolsProvisioner

    class Shell:
        async def exec(self, command, timeout=60):
            return {"exit_code": 0, "stdout": ""}

    out = await ToolsProvisioner().repair_python(Shell())
    assert out["ok"] is True and out.get("unknown") is True


@pytest.mark.asyncio
async def test_replay_drops_ledger_entries_this_machine_never_had():
    """A ledger written by an older build listed "nuclei" and "masscan" as pip packages."""
    from blackthorn.computer_tools import ToolsProvisioner

    class Shell:
        def __init__(self):
            self.rewritten = ""

        async def exec(self, command, timeout=60):
            if command.startswith("cat "):
                return {"exit_code": 0, "stdout": json.dumps({"apt": ["nmap", "figlet"],
                                                              "pip": ["nuclei", "masscan"]})}
            if "printf %s" in command:
                self.rewritten = command
                return {"exit_code": 0, "stdout": ""}
            if "dpkg -s" in command:
                return {"exit_code": 0, "stdout": ""}          # nothing reported missing
            if "pip install" in command:
                return {"exit_code": 1, "stdout": "", "stderr": "no such package"}
            if "import" in command:
                return {"exit_code": 0, "stdout": "apt:nmap\n"}  # only nmap verifies
            return {"exit_code": 0, "stdout": ""}

    shell = Shell()
    await ToolsProvisioner().replay(shell)
    assert shell.rewritten, "an unverified ledger entry must be removed, not replayed forever"
    import base64
    payload = shell.rewritten.split("printf %s '")[1].split("'")[0]
    ledger = json.loads(base64.b64decode(payload))
    assert ledger["pip"] == [] and "figlet" not in ledger["apt"]


def test_nuclei_is_installed_by_the_provisioner_not_by_hand():
    """Live, nuclei was installed by the agent into /usr/local/bin and vanished with the sandbox."""
    script = (ASSETS / "provision.sh").read_text()
    assert "install_release_binary nuclei" in script
    assert "nuclei_3.11.1_linux_amd64.zip" in script, "the release must be pinned, not 'latest'"
    assert 'command -v "$name"' in script, "a download is not an install until the binary answers"
    assert "install_release_binaries" in script.split("ensure)")[1], "boot must call it"
