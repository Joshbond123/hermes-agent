"""The install path must survive flag arguments and a kill switch.

Two live failures are pinned here:

* ``shlex.quote("--help")`` returns ``--help`` unchanged, so ``--args --help`` made argparse
  answer "expected one argument" and every catalogued tool that takes a flag failed to install.
* With the privacy layer up, an installer with no proxy is dropped by the kill switch, and a
  registry that refuses Tor exits (proxy.golang.org answers 403) fails even when it is reachable.
"""

from __future__ import annotations

import asyncio
import importlib.util
import shlex
from pathlib import Path
from types import SimpleNamespace

from blackthorn.tools import security

CTX = SimpleNamespace(settings=SimpleNamespace(tool_result_chars=4000))

SKILLCTL = Path(security.ASSET_DIR) / "skillctl.py"


def _load_skillctl():
    spec = importlib.util.spec_from_file_location("skillctl_under_test", SKILLCTL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_flag_argument_reaches_the_tool(monkeypatch):
    captured = {}

    async def fake(ctx, subcommand, flags, timeout=300):
        captured["flags"] = flags
        return {"ok": True, "status": "ran", "exit_code": 0, "output": "usage: nuclei"}

    monkeypatch.setattr(security, "_run_skillctl", fake)
    result = asyncio.run(security.cyber_run({"tool_id": "tool:web_attack.Nuclei", "args": "--help"}, CTX))
    assert result.ok, result.content
    assert "--args=--help" in captured["flags"], captured["flags"]


def test_an_argument_with_spaces_survives_shell_quoting(monkeypatch):
    captured = {}

    async def fake(ctx, subcommand, flags, timeout=300):
        captured["flags"] = flags
        return {"ok": True, "status": "ran", "exit_code": 0, "output": ""}

    monkeypatch.setattr(security, "_run_skillctl", fake)
    asyncio.run(security.cyber_run({"tool_id": "tool:web_attack.Nuclei", "args": "-u https://example.com -silent"}, CTX))
    assert captured["flags"].startswith("--id tool:web_attack.Nuclei")
    # The shell strips the quotes; argparse must receive the value attached to --args.
    assert "--args=-u https://example.com -silent" in shlex.split(captured["flags"])


def test_layer_env_prefers_the_vpn_over_a_tor_exit(monkeypatch, tmp_path):
    skillctl = _load_skillctl()
    proxy_env = tmp_path / "proxy.env"
    proxy_env.write_text("export HTTPS_PROXY=http://127.0.0.1:8118\n")
    monkeypatch.setattr(skillctl, "_LAYER_PROXY_FILE", str(proxy_env), raising=False)

    import socket

    class FakeSocket:
        def __init__(self, addr, timeout=None):
            if addr[1] != 25345:
                raise OSError("closed")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(skillctl.socket, "create_connection", lambda addr, timeout=None: FakeSocket(addr, timeout))
    env = skillctl._layer_env()
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:25345"


def test_toolchain_is_left_alone_when_go_is_present(monkeypatch):
    skillctl = _load_skillctl()
    monkeypatch.setattr(skillctl.shutil, "which", lambda name: "/usr/local/bin/go")
    assert skillctl._ensure_toolchain("go install example.com/x@latest") == ""
