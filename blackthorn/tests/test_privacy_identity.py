"""The identity shim: uname(2) and the cgroup path must stop naming the host.

policy.sh masks files with bind mounts, which cannot reach a syscall (uname) or a per-process file
(/proc/self/cgroup). identity_mask.c is preloaded instead. These tests compile it and measure the
result, so a change that quietly stops working fails here rather than in a sandbox.
"""

import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from blackthorn.privacy import ASSET_DIR, PrivacyManager

SHIM = ASSET_DIR / "identity_mask.c"
gcc = shutil.which("gcc")


def test_the_shim_ships_with_the_layer():
    assert SHIM.exists(), "policy.sh compiles this file, so it must travel with the scripts"
    source = SHIM.read_text()
    for symbol in ("int uname(", "int open(", "int openat(", "FILE *fopen("):
        assert symbol in source, f"the shim no longer intercepts {symbol}"


def test_the_layer_ships_the_shim_to_the_machine():
    from blackthorn import privacy

    source = Path(privacy.__file__).read_text()
    assert '"identity_mask.c"' in source, "privacy._ship must copy the shim onto the sandbox"


def test_agent_commands_load_the_identity_env():
    prefix = PrivacyManager.env_prefix()
    assert "identity.env" in prefix
    # Both files are optional: a machine without a compiler or without a Proton profile must not
    # have every command fail because a file is missing.
    for name in ("proxy.env", "identity.env", "env.scrub"):
        assert f"[ -r /workspace/privacy/{name} ] &&" in prefix, name


def test_policy_applies_and_measures_the_shim():
    source = (ASSET_DIR / "policy.sh").read_text()
    assert "apply_shim()" in source
    assert "shim_state()" in source
    assert "apply_shim >/dev/null" in source, "apply must actually run it"
    assert '"uname_shim"' in source, "the state file must report it"
    assert "chmod 644 /etc/ld.so.preload" in source, "the loader runs as the user; a root-only file is ignored"
    assert "/home/user" in source, "the generic home alias must be created on policy apply"


@pytest.mark.skipif(gcc is None, reason="no compiler on this machine")
def test_uname_and_cgroup_are_masked_for_real(tmp_path):
    so = tmp_path / "identity_mask.so"
    build = subprocess.run([gcc, "-shared", "-fPIC", "-O2", "-o", str(so), str(SHIM), "-ldl"],
                           capture_output=True, text=True)
    assert build.returncode == 0, build.stderr
    env = dict(os.environ, LD_PRELOAD=str(so), BT_UNAME_NODENAME="sandbox-test1234")

    real = subprocess.run(["uname", "-r"], capture_output=True, text=True).stdout.strip()
    masked = subprocess.run(["uname", "-r"], capture_output=True, text=True, env=env).stdout.strip()
    assert masked == "6.8.0-generic"
    if real == masked:
        # Some test hosts already run a kernel whose release string is the generic value the shim
        # returns. There is nothing to distinguish there; the shim's value is still correct.
        pytest.skip("host kernel already reports the generic release string")

    node = subprocess.run(["uname", "-n"], capture_output=True, text=True, env=env).stdout.strip()
    assert node == "sandbox-test1234", "the shim must not report the machine's own name"

    cgroup = subprocess.run(["cat", "/proc/self/cgroup"], capture_output=True, text=True, env=env).stdout.strip()
    assert cgroup == "0::/", f"the cgroup path still names the container: {cgroup}"

    # Python goes through libc's uname too, and its open() must be redirected as well.
    probe = subprocess.run(
        ["python3", "-c", "import platform;print(platform.uname().release);"
                          "print(open('/proc/self/cgroup').read().strip())"],
        capture_output=True, text=True, env=env)
    assert probe.returncode == 0, probe.stderr
    assert probe.stdout.splitlines() == ["6.8.0-generic", "0::/"]


def test_identity_scrub_writes_a_literal_loop_not_an_expanded_one():
    source = (ASSET_DIR / "identity.sh").read_text()
    # The heredoc is expanded when it is written. A bare `$` in the loop body makes `set -u`
    # abort after truncating env.scrub to zero bytes, which is a silent fingerprint leak.
    assert 'unset "\\$_bt_v"' in source
    assert 'case "$_bt_v"' not in source
    assert '_bt_v=""' in source


@pytest.mark.skipif(gcc is None, reason="no compiler on this machine")
def test_the_identity_layer_randomizes_the_mac_by_default():
    source = (ASSET_DIR / "identity.sh").read_text()
    assert 'BT_MAC_RANDOMIZE:-1' in source
    assert "set_mac_random eth0" in source
    # The gVisor default must not be accepted as an already-randomized address.
    assert '1:02:*' not in source


def test_the_policy_layer_never_rewrites_the_mac_to_a_fixed_default():
    source = (ASSET_DIR / "policy.sh").read_text()
    assert "address 02:00:00:00:00:01" not in source
    assert "the identity layer owns it" in source
    assert "od -An -N5 -tx1 /dev/urandom" in source


def test_privacy_verification_requires_a_randomized_mac():
    from blackthorn import privacy
    source = Path(privacy.__file__).read_text()
    assert "MAC was not randomized" in source
    assert "mac_state" in source


def test_the_shim_removes_deployment_metadata_but_keeps_user_credentials(tmp_path):
    so = tmp_path / "identity_mask.so"
    build = subprocess.run([gcc, "-shared", "-fPIC", "-O2", "-o", str(so), str(SHIM), "-ldl"],
                           capture_output=True, text=True)
    assert build.returncode == 0, build.stderr
    env = dict(os.environ, LD_PRELOAD=str(so), BT_UNAME_NODENAME="sandbox-test1234",
               HOSTNAME="runtime-leaky-pod", OH_INTERNAL_SERVER_URL="http://127.0.0.1:60000",
               OPENHANDS_RUNTIME="leak", GITHUB_TOKEN="user-token")
    out = subprocess.run(["/usr/bin/env"], capture_output=True, text=True, env=env).stdout
    assert "runtime-leaky-pod" not in out
    assert "OH_INTERNAL_SERVER_URL" not in out
    assert "OPENHANDS_RUNTIME" not in out
    assert "HOSTNAME=sandbox" in out
    assert "GITHUB_TOKEN=user-token" in out
    assert "HOME=/home/user" in out
    assert "USER=user" in out


@pytest.mark.asyncio
async def test_enforce_probes_before_trusting_a_ready_status(monkeypatch):
    """A status file records the last apply; a killed tunnel must still close the gate."""
    manager = PrivacyManager()
    monkeypatch.setattr(manager, "status", AsyncMock(return_value={
        "applied": True, "ok": True, "verified": True, "ready": True, "error": None}))
    monkeypatch.setattr(manager, "probe", AsyncMock(return_value={
        "ok": False, "detail": "wireproxy socket closed"}))
    monkeypatch.setattr(manager, "ensure", AsyncMock(return_value={
        "ok": False, "applied": False, "verified": False, "ready": False,
        "error": "the tunnel is still down"}))

    result = await manager.enforce(object())

    assert result["ok"] is False
    manager.probe.assert_awaited_once()
    manager.ensure.assert_awaited_once()
