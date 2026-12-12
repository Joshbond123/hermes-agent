"""Installers must run as root, survive a locked apt, and judge success by the binary.

The live failure this pins: the shell runs as the sandbox user, but ``skillctl`` deleted every
``sudo`` from a catalogue recipe on the assumption that it ran as root. ``apt-get install nikto``
therefore died on its own lock files, and a ``cpan`` step compiled XML::Writer and then failed
writing the man page - so two tools that install in one command looked uninstallable.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SKILLCTL = Path(__file__).resolve().parent.parent / "computer_assets" / "skillctl.py"


def _skillctl():
    spec = importlib.util.spec_from_file_location("skillctl_under_test", SKILLCTL)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def escalated(monkeypatch):
    """Pretend this process may become root, without becoming root."""
    skillctl = _skillctl()
    monkeypatch.setattr(skillctl, "_sudo_ok", lambda: True)
    monkeypatch.setattr(skillctl.os, "geteuid", lambda: 1000)
    return skillctl


def test_an_installed_command_is_escalated_instead_of_being_stripped(escalated):
    prepared = escalated._prepare_install("apt-get install -y nikto")
    assert prepared.startswith("sudo -n env "), prepared
    assert "apt-get" in prepared and "nikto" in prepared


def test_a_recipe_that_already_says_sudo_does_not_gain_a_second_one(escalated):
    prepared = escalated._prepare_install("sudo apt-get install -y nikto")
    assert prepared.count("sudo") == 1, prepared
    assert prepared.startswith("sudo -n env ")


def test_apt_is_given_a_lock_timeout_a_default_answer_and_a_fresh_index(escalated):
    prepared = escalated._prepare_install("apt-get install -y nmap")
    assert "DPkg::Lock::Timeout=" in prepared
    assert "install -y" in prepared
    assert "DEBIAN_FRONTEND=noninteractive" in prepared
    assert "update" in prepared.split("install")[0], "a fresh sandbox needs an index first"


def test_perl_modules_prefer_the_distro_package_over_a_compile(escalated):
    """XML::Writer: the compile worked, the man page did not, and the module was unusable."""
    prepared = escalated._prepare_install("cpan -i XML::Writer")
    assert "libxml-writer-perl" in prepared
    assert "--no-man-pages" in prepared
    assert "perl -MXML::Writer -e 1" in prepared, "the install must prove the module loads"


def test_go_installs_land_on_the_shared_path(escalated):
    prepared = escalated._prepare_install("go install github.com/projectdiscovery/nuclei/v3/cmd/nuclei@latest")
    assert "GOBIN=/usr/local/bin" in prepared, "root's home is not on the agent's PATH"


def test_without_sudo_the_command_is_left_alone_rather_than_silently_unprivileged(monkeypatch):
    skillctl = _skillctl()
    monkeypatch.setattr(skillctl, "_sudo_ok", lambda: False)
    assert "sudo" not in skillctl._rootify("apt-get install -y nmap")


# ---------------------------------------------------------------- resolution and outcome
def test_a_bare_or_differently_cased_name_resolves_to_the_catalogued_tool(tmp_path):
    catalog = _catalog(tmp_path, [{"id": "web_attack.Nuclei", "title": "Nuclei (Vulnerability Scanner)",
                                   "run_commands": ["nuclei -version"], "install_commands": []}])
    for name in ("tool:web_attack.Nuclei", "web_attack.Nuclei", "web_attack.nuclei", "Nuclei",
                 "nuclei (vulnerability scanner)"):
        data = _run(catalog, "run", "--id", name, "--no-install")
        assert data.get("id") == "tool:web_attack.Nuclei", (name, data)


def test_an_unknown_name_reports_the_closest_ids_instead_of_a_dead_end(tmp_path):
    catalog = _catalog(tmp_path, [{"id": "web_attack.Nuclei", "title": "Nuclei", "run_commands": [],
                                   "install_commands": []}])
    data = _run(catalog, "run", "--id", "nucle", "--no-install")
    assert data.get("ok") is False
    assert "tool:web_attack.Nuclei" in json.dumps(data), data


def test_install_succeeds_when_only_a_later_optional_step_fails(tmp_path):
    """nuclei's recipe ends with -update-templates; its failure must not undo the install."""
    bindir = tmp_path / "bin"
    catalog = _catalog(tmp_path, [{
        "id": "test.Fake", "title": "Fake", "run_commands": ["fake -v"],
        "install_commands": [f"mkdir -p {bindir} && printf '#!/bin/sh\\necho fake1-ok\\n' > {bindir}/fake"
                             f" && chmod +x {bindir}/fake",
                             "false"],
    }])
    data = _run(catalog, "run", "--id", "tool:test.Fake", extra_path=str(bindir))
    assert data["ok"] is True, data
    assert data["status"] == "installed_ran", data
    assert data["installed_now"] is True


def test_a_failed_install_says_what_each_step_did(tmp_path):
    catalog = _catalog(tmp_path, [{"id": "test.Broken", "title": "Broken", "run_commands": ["broken -v"],
                                   "install_commands": ["sh -c 'echo no-such-package >&2; exit 100'"]}])
    data = _run(catalog, "run", "--id", "tool:test.Broken")
    assert data["ok"] is False
    assert data["status"] == "install_failed"
    steps = data.get("install") or []
    assert steps and steps[0]["exit_code"] == 100
    assert "no-such-package" in steps[0]["output"]


# ---------------------------------------------------------------- helpers
def _catalog(root: Path, tools: list[dict]) -> Path:
    """A minimal catalog that only carries executable tools."""
    base = root / "security_catalog"
    ht = base / "hackingtool-plugin" / "plugins" / "hackingtool" / "data"
    ht.mkdir(parents=True, exist_ok=True)
    (ht / "tools.json").write_text(json.dumps({"tools": tools}), encoding="utf-8")
    return base


def _run(root: Path, *args: str, extra_path: str = "", timeout: int = 120) -> dict:
    env = {**os.environ, "BLACKTHORN_SKILL_ROOT": str(root),
           # These cases exercise the decision path, not real privilege: never escalate here.
           "BLACKTHORN_SKILL_NO_SUDO": "1"}
    if extra_path:
        env["PATH"] = extra_path + ":" + env.get("PATH", "/usr/bin:/bin")
    proc = subprocess.run([sys.executable, str(SKILLCTL), *args], capture_output=True, text=True,
                          timeout=timeout, env=env)
    lines = [line for line in proc.stdout.strip().splitlines() if line.startswith("{")]
    assert lines, proc.stdout + proc.stderr
    return json.loads(lines[-1])


def test_the_generated_install_shell_is_valid_and_enables_universe(escalated):
    """`env X=1 if ...` is not a command: the universe check must be a real shell prefix.

    The live failure behind this: apt ran as root and answered "Unable to locate package nikto",
    because the image lists only `main`. The fix has to be syntactically valid shell or the whole
    install dies before apt starts.
    """
    import shlex
    import subprocess

    prepared = escalated._prepare_install("apt-get install -y nikto")
    assert "/bin/bash -c " in prepared, prepared
    script = shlex.split(prepared.split("/bin/bash -c ", 1)[1])[0]
    assert "universe" in script
    assert script.startswith("export DEBIAN_FRONTEND"), script[:80]
    check = subprocess.run(["bash", "-n", "-c", script], capture_output=True, text=True)
    assert check.returncode == 0, check.stderr[-300:]


def test_nikto_has_an_upstream_fallback_when_the_package_is_absent(escalated):
    """The live sandbox had no nikto package at all; the upstream tree plus its Perl module works."""
    commands = escalated.REMEDIES["nikto"]
    assert len(commands) >= 2
    assert "sullo/nikto" in " ".join(commands)
    assert "XML::Writer" in " ".join(commands)


def test_perl_hardening_substitutes_in_place_and_keeps_the_rest_of_the_command(escalated):
    """The bug: the hardened module install *replaced* the whole command, deleting what followed.

    It silently dropped the `git clone` half of the nikto fallback, so the install looked like it
    had run and left nothing behind.
    """
    cmd = "cpan -T -i XML::Writer && rm -rf /opt/nikto && git clone https://github.com/sullo/nikto /opt/nikto"
    hardened = escalated._harden_perl(cmd)
    assert "libxml-writer-perl" in hardened
    assert "git clone https://github.com/sullo/nikto" in hardened, hardened
    assert hardened.rstrip().endswith("/opt/nikto"), hardened[-80:]


def test_prepared_nikto_fallback_keeps_both_halves_and_is_valid_shell(escalated):
    import shlex
    import subprocess

    prepared = escalated._prepare_install(escalated.REMEDIES["nikto"][1])
    assert "git clone" in prepared and "perl -MXML::Writer -e 1" in prepared
    script = shlex.split(prepared.split("/bin/bash -c ", 1)[1])[0]
    assert subprocess.run(["bash", "-n", "-c", script], capture_output=True).returncode == 0


def test_nuclei_installs_from_a_release_binary_not_a_go_compile(escalated):
    """Measured on the live sandbox: `go install` cannot work there.

    proxy.golang.org answers 403 through the Tor exit, the installed Go is older than nuclei
    requires, and the toolchain switch is refused too. The release archive needs no toolchain.
    """
    remedy = " ".join(escalated.REMEDIES["nuclei"])
    assert "releases/download" in remedy
    assert "install -m 0755 /tmp/nuclei-bin/nuclei /usr/local/bin/nuclei" in remedy
    assert "go install" not in remedy


def test_a_go_install_can_neither_use_a_tor_hostile_proxy_nor_another_users_cache(escalated):
    prepared = escalated._prepare_install("go install github.com/x/y/cmd/z@latest")
    assert "GOPROXY=direct" in prepared
    assert "GOCACHE=/root/.cache/go-build" in prepared
