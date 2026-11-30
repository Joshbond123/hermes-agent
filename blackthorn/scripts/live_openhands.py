"""Live proof that the computer is an OpenHands sandbox, not a simulation.

Runs against the real hosted API with the real credentials in the environment:

    OPENHANDS_API_KEY              required (Bearer token for app.all-hands.dev)
    PROTON_WG_PRIVATE_KEY / PROTON_WG_PEER_PUBLIC_KEY / PROTON_WG_ENDPOINT
                                   required for the privacy half
    BLACKTHORN_PRIVACY_MODE        vpn (default here: fastest probe) or vpn+tor

What it does, and prints as it goes:

1. starts (or resumes) a sandbox and times the attach;
2. runs real commands, writes a file, reads it back and lists the directory;
3. ships the privacy layer, applies it, and runs the leak probes on the machine itself;
4. pauses the sandbox, resumes it, and proves the file survived and the layer re-applied;
5. pauses again unless ``--keep`` is passed.

Every number printed is measured on this run. Nothing is mocked: if the sandbox is unreachable the
script fails instead of inventing a result.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import uuid
from typing import Any, Dict

import httpx

from ..openhands_computer import OpenHandsComputer, SandboxAPI
from ..privacy import PrivacyManager


def _manager() -> PrivacyManager:
    return PrivacyManager(
        mode=(os.environ.get("BLACKTHORN_PRIVACY_MODE") or "vpn").strip(),
        kill_switch=(os.environ.get("BLACKTHORN_PRIVACY_KILL_SWITCH") or "1").strip() not in ("0", "false", "no"),
        proton_private_key=(os.environ.get("PROTON_WG_PRIVATE_KEY") or "").strip(),
        proton_peer_public_key=(os.environ.get("PROTON_WG_PEER_PUBLIC_KEY") or "").strip(),
        proton_endpoint=(os.environ.get("PROTON_WG_ENDPOINT") or "").strip(),
        proton_address=(os.environ.get("PROTON_WG_ADDRESS") or "10.2.0.2/32").strip(),
        proton_dns=(os.environ.get("PROTON_WG_DNS") or "10.2.0.1").strip())


def _say(step: str, **facts: Any) -> None:
    print(json.dumps({"step": step, "at": round(time.time(), 3), **facts}, default=str), flush=True)


async def run(args: argparse.Namespace) -> int:
    key = (os.environ.get("OPENHANDS_API_KEY") or "").strip()
    if not key:
        print("OPENHANDS_API_KEY is not set", file=sys.stderr)
        return 2
    marker = f"live-{uuid.uuid4().hex[:8]}.txt"
    base = (os.environ.get("OPENHANDS_BASE_URL") or "https://app.all-hands.dev").strip()
    async with httpx.AsyncClient() as http:
        api = SandboxAPI(http, key, base)
        privacy = _manager()
        power = OpenHandsComputer(http, api, privacy=privacy if privacy.configured else None,
                                  sandbox_id=(os.environ.get("OPENHANDS_SANDBOX_ID") or "").strip())
        report: Dict[str, Any] = {"marker": marker, "base_url": base, "privacy_configured": privacy.configured}

        started = time.monotonic()
        up = await power.ensure_running()
        report["attach_s"] = round(time.monotonic() - started, 1)
        report["sandbox"] = up.get("sandbox")
        report["created"] = bool(up.get("created"))
        _say("computer.up", **report)

        info = await power.call("/computer/info", {})
        report["info"] = {k: info.get(k) for k in ("hostname", "platform", "python", "gpu", "workspace", "boot")}
        _say("computer.info", **report["info"])

        who = await power.call("/computer/exec", {"command": "id -un; uname -srm; df -h /workspace | tail -1"})
        report["exec"] = who.get("output", "")[:400]
        _say("computer.exec", ok=who.get("ok"), output=report["exec"])

        wrote = await power.call("/computer/write_file",
                                 {"path": f"live/{marker}", "content": f"written {time.strftime('%FT%TZ', time.gmtime())}\n"})
        read = await power.call("/computer/read_file", {"path": f"live/{marker}"})
        listing = await power.call("/computer/list_files", {"path": "live"})
        report["files"] = {"write_ok": wrote.get("ok"), "bytes": wrote.get("bytes"),
                           "read_back": read.get("content", "").strip(), "listed": marker in (listing.get("listing") or "")}
        _say("computer.files", **report["files"])

        if privacy.configured:
            applied = await privacy.ensure(power._shell)  # noqa: SLF001 - the script owns this object
            report["privacy"] = {k: applied.get(k) for k in ("ok", "mode", "wireproxy", "tor", "kill_switch",
                                                             "exit_ip", "tor_exit_ip", "dns", "error")}
            _say("privacy.applied", **report["privacy"])
            verified = await privacy.verify(power._shell)  # noqa: SLF001
            report["leaks"] = {k: verified.get(k) for k in ("direct_egress", "vpn_exit_ip", "tor_exit_ip",
                                                            "tor_confirmed", "dns_resolver_ip", "ipv6_egress",
                                                            "kill_switch", "kill_switch_failover")}
            _say("privacy.leaks", **report["leaks"])

        if not args.skip_restart:
            boot_before = (await power.status()).get("boot")
            stopped = await power.stop(reason="live_test", force=True)
            _say("computer.paused", **stopped)
            resumed = await power.ensure_running()
            after = await power.call("/computer/read_file", {"path": f"live/{marker}"})
            state = await power.status()
            report["restart"] = {"paused": bool(stopped.get("stopped")), "resumed": bool(resumed.get("ok")),
                                 "file_survived": bool(after.get("ok")),
                                 "new_boot": state.get("boot") != boot_before,
                                 "privacy_reapplied": (await power.privacy_status()).get("applied") if privacy.configured else None}
            _say("computer.restart", **report["restart"])

        if not args.keep:
            _say("computer.final_pause", **(await power.stop(reason="live_test_end", force=True)))
        print(json.dumps({"report": report}, indent=2, default=str))
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keep", action="store_true", help="leave the sandbox running")
    parser.add_argument("--skip-restart", action="store_true", help="skip the pause/resume durability check")
    return asyncio.run(run(parser.parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
