"""Persistent privacy architecture applied to every OpenHands sandbox.

The manager is the Python side of ``computer_assets/privacy/privacy.sh``: it ships the script and the
WireGuard profile to the sandbox (over the same exec channel the tools use), runs ``apply`` under
``sudo`` on every boot, and reads back the measured state. The script itself does the work; this
module exists so the app can decide *when* to (re)apply and so the API can report something honest.

What is actually protected, and what is not, is written down in ``PRIVACY.md``. The short version:

* remote sites see the Proton exit (VPN mode) or a Tor exit (default ``vpn+tor``) — never the
  sandbox's own address;
* DNS is answered inside the tunnel (Tor's DNSPort when Tor is on, Proton's resolver otherwise);
* IPv6 has no route on this image and the kill switch drops it anyway;
* the kill switch is an nftables ``drop`` policy that keeps holding when the tunnel process dies;
* hardware identifiers (DMI UUIDs, disk serials, machine-id) remain readable *locally*; they are not
  sent to websites, and this layer does not pretend to rewrite them.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

log = logging.getLogger("blackthorn.privacy")

ASSET_DIR = Path(__file__).resolve().parent / "computer_assets" / "privacy"
REMOTE_DIR = "/workspace/privacy"
REMOTE_SCRIPT = f"{REMOTE_DIR}/privacy.sh"
MODES = ("vpn", "vpn+tor")


def _int(value: Any, default: int = 0) -> int:
    """First integer in a probe value.

    ``grep -c`` and ``pgrep -c`` print ``0`` *and* exit non-zero, so a shell that appends
    ``|| echo 0`` produces ``"0 0"``; a missing tool produces an empty string. Neither may
    turn a status report into an exception: the report runs right after the layer is applied,
    and a raise there used to make the application believe the apply itself had failed.
    """
    try:
        return int(str(value).split()[0])
    except (ValueError, IndexError, TypeError, AttributeError):
        return default


class PrivacyError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class PrivacyManager:
    """Owns the privacy layer of one computer (upload, apply, report, switch mode)."""

    def __init__(self, *, store: Any = None, mode: str = "vpn+tor", kill_switch: bool = True,
                 proton_private_key: str = "", proton_peer_public_key: str = "", proton_endpoint: str = "",
                 proton_address: str = "10.2.0.2/32", proton_dns: str = "10.2.0.1",
                 exclude_nodes: str = "{us}", remote_dir: str = REMOTE_DIR):
        self.store = store
        self.mode = mode if mode in MODES else "vpn+tor"
        self.kill_switch = bool(kill_switch)
        self.profile = {
            "BT_PROTON_PRIVATE_KEY": (proton_private_key or "").strip(),
            "BT_PROTON_PEER_PUBLIC_KEY": (proton_peer_public_key or "").strip(),
            "BT_PROTON_ENDPOINT": (proton_endpoint or "").strip(),
            "BT_PROTON_ADDRESS": (proton_address or "").strip(),
            "BT_PROTON_DNS": (proton_dns or "").strip(),
            "BT_EXCLUDE_NODES": (exclude_nodes or "").strip() or "{us}",
        }
        self.remote_dir = remote_dir.rstrip("/")
        self._script_sha: Dict[str, str] = {}
        self._applied: Dict[str, Any] = {}

    # ------------------------------------------------------------------ config
    @property
    def configured(self) -> bool:
        return bool(self.profile["BT_PROTON_PRIVATE_KEY"] and self.profile["BT_PROTON_PEER_PUBLIC_KEY"]
                    and self.profile["BT_PROTON_ENDPOINT"])

    def summary(self) -> Dict[str, Any]:
        """What the API may say out loud: never the key, only whether one is set."""
        return {"configured": self.configured, "mode": self.mode, "kill_switch": self.kill_switch,
                "endpoint": self.profile["BT_PROTON_ENDPOINT"], "profile": "proton-wireguard",
                "private_key_set": bool(self.profile["BT_PROTON_PRIVATE_KEY"])}

    # --------------------------------------------------------------- transport
    @staticmethod
    async def _put(shell: Any, path: str, text: str, *, mode: int = 0o644) -> None:
        data = base64.b64encode(text.encode()).decode()
        await shell.exec(f"mkdir -p {os.path.dirname(path)} && : > /tmp/btput.b64", timeout=60)
        for start in range(0, len(data), 32_000):
            res = await shell.exec(f"printf %s {data[start:start + 32_000]} >> /tmp/btput.b64", timeout=60)
            if res.get("exit_code") != 0:
                raise PrivacyError("upload_failed", f"could not transfer {path}")
        res = await shell.exec(f"base64 -d /tmp/btput.b64 > {path} && chmod {mode:o} {path} && rm -f /tmp/btput.b64",
                              timeout=120)
        if res.get("exit_code") != 0:
            raise PrivacyError("upload_failed", f"could not write {path}: {str(res.get('output'))[:160]}")

    async def _ship(self, shell: Any) -> None:
        """Copy the layer's scripts onto the machine, once per boot, verified by digest.

        ``check.sh`` rides along so the machine can prove its own state from a terminal without
        asking the control plane.
        """
        for name in ("privacy.sh", "check.sh", "identity.sh", "browser.sh", "katzenpost.sh", "policy.sh",
                     "identity_mask.c", "README.md"):
            script = (ASSET_DIR / name).read_text()
            digest = hashlib.sha256(script.encode()).hexdigest()
            if self._script_sha.get(name) != digest:
                mode = 0o644 if name.endswith((".md", ".c")) else 0o755
                await self._put(shell, f"{self.remote_dir}/{name}", script, mode=mode)
                self._script_sha[name] = digest
        profile = dict(self.profile)
        profile["BT_MODE"] = self.mode
        profile["BT_KILL_SWITCH"] = "1" if self.kill_switch else "0"
        body = "# generated by Blackthorn; 0600 so no secret is ever on a command line\n" + "".join(
            f"export {k}={json.dumps(v)}\n" for k, v in profile.items())
        await self._put(shell, f"{self.remote_dir}/profile.env", body, mode=0o600)

    async def _run(self, shell: Any, *args: str, timeout: float = 300) -> Dict[str, Any]:
        cmd = f"sudo -n bash {self.remote_dir}/privacy.sh " + " ".join(args)
        res = await shell.exec(cmd, timeout=timeout)
        out = str(res.get("stdout") or "")
        return {"ok": res.get("exit_code") == 0, "exit_code": res.get("exit_code"), "output": out,
                "error": str(res.get("stderr") or "")[:400]}

    # ---------------------------------------------------------------- commands
    async def ensure(self, shell: Any) -> Dict[str, Any]:
        """Make the privacy layer live on this boot. Idempotent; safe to call on every attach."""
        # The scripts are the policy, not the credentials: they ship even when this deployment has
        # no Proton profile, because a missing key must never leave a machine unhardened.
        await self._ship(shell)
        if not self.configured:
            res = await shell.exec(f"sudo -n bash {self.remote_dir}/policy.sh apply", timeout=240)
            state = await self.policy(shell)
            state["mode"] = "none"
            state["apply"] = {"ok": res.get("exit_code") == 0, "exit_code": res.get("exit_code")}
            state["error"] = "no Proton WireGuard profile configured; the network layer is not applied"
            self._applied = state
            return state
        res = await self._run(shell, "apply", timeout=420)
        try:
            state = await self.status(shell)
        except Exception as exc:  # noqa: BLE001 - the apply result is the truth, not the report
            state = {"ok": bool(res["ok"]), "applied": bool(res["ok"]), "mode": self.mode,
                     "report_error": type(exc).__name__}
        state["apply"] = {"ok": res["ok"], "exit_code": res["exit_code"]}
        if not res["ok"]:
            state["error"] = (res.get("error") or res.get("output") or "")[:300]
        self._applied = state
        return state

    async def probe(self, shell: Any) -> Dict[str, Any]:
        """Cheap liveness: the two sockets and the kernel rule, with no network round trip.

        ``ensure`` re-applies (seconds of work); a watchdog needs to ask "is it still up?" every
        couple of minutes and only pay that cost when the answer is no.
        """
        try:
            res = await shell.exec(f"sudo -n bash {self.remote_dir}/privacy.sh probe", timeout=90)
        except Exception as exc:  # noqa: BLE001 - a watchdog must not die on one failed exec
            return {"ok": False, "detail": type(exc).__name__}
        return {"ok": res.get("exit_code") == 0,
                "detail": str(res.get("stdout") or "").strip()[:200]}

    async def _read_json(self, shell: Any, name: str) -> Dict[str, Any]:
        """Read one report file, as the agent user and then as root.

        ``apply`` runs under sudo, so a file it publishes can briefly belong to root; the panel must
        still show the measured state instead of "not applied".
        """
        for prefix in ("", "sudo -n "):
            try:
                res = await shell.exec(f"{prefix}cat {self.remote_dir}/{name} 2>/dev/null", timeout=30)
                text = str(res.get("stdout") or "").strip()
                if text:
                    return json.loads(text)
            except Exception:  # noqa: BLE001 - try the next reader, never fail the report
                continue
        return {}

    STATUS_VOCAB = ("VERIFIED", "ACTIVE", "FAILED", "BLOCKED", "NOT SUPPORTED", "NOT VERIFIED")

    async def _facts(self, shell: Any) -> Dict[str, str]:
        """One cheap exec for the facts the component table needs that status.json does not carry."""
        cmd = (
            "echo ipv6=$(cat /proc/sys/net/ipv6/conf/all/disable_ipv6 2>/dev/null || echo ?); "
            f"echo katzenpost=$(pgrep -c -x kpclientd 2>/dev/null || true); "
            f"echo bridges=$(sudo -n grep -c '^UseBridges 1' {self.remote_dir}/torrc 2>/dev/null || true)"
        )
        try:
            res = await shell.exec(cmd, timeout=30)
        except Exception:  # noqa: BLE001 - a status read must not fail on a probe
            return {}
        out: Dict[str, str] = {}
        for line in str(res.get("stdout") or "").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
        return out

    def _components(self, data: Dict[str, Any], facts: Dict[str, str]) -> List[Dict[str, str]]:
        """Per-component verdicts, from measurements only. Nothing here is asserted without a source."""
        up = lambda k: str(data.get(k) or "").lower() == "up"  # noqa: E731
        vpn = "VERIFIED" if up("wireproxy") and data.get("exit_ip") else "FAILED"
        tor = "VERIFIED" if up("tor") and data.get("tor_exit_ip") else "FAILED"
        bridges = _int(facts.get("bridges"))
        bridge = ("ACTIVE" if tor == "VERIFIED" else "FAILED") if bridges else "NOT SUPPORTED"
        katzen = "ACTIVE" if _int(facts.get("katzenpost")) > 0 else "NOT VERIFIED"
        ipv6 = "BLOCKED" if str(facts.get("ipv6")) == "1" else "FAILED"
        dns = "VERIFIED" if str(data.get("dns") or "").startswith("127.") else "FAILED"
        fw = "VERIFIED" if data.get("kill_switch") is True else "FAILED"
        return [
            {"name": "Proton VPN", "status": vpn,
             "detail": f"endpoint {data.get('endpoint') or 'n/a'}; exit {data.get('exit_ip') or 'n/a'}"},
            {"name": "Tor", "status": tor,
             "detail": f"exit {data.get('tor_exit_ip') or 'n/a'}"},
            {"name": "Bridges", "status": bridge,
             "detail": f"{bridges} UseBridges line(s)" if bridges else
                       "no bridge lines supplied (BT_TOR_BRIDGES); obfs4 support is present"},
            {"name": "Katzenpost", "status": katzen,
             "detail": "kpclientd running" if katzen == "ACTIVE" else "kpclientd not running"},
            {"name": "Firewall", "status": fw,
             "detail": "default-deny output policy in the kernel" if fw == "VERIFIED" else "policy missing"},
            {"name": "DNS", "status": dns, "detail": f"resolver {data.get('dns') or 'n/a'}"},
            {"name": "IPv6", "status": ipv6,
             "detail": "disabled at the kernel" if ipv6 == "BLOCKED" else "not disabled"},
        ]

    async def status(self, shell: Any) -> Dict[str, Any]:
        if shell is None:
            return dict(self._applied)
        data = await self._read_json(shell, "status.json")
        if not data:
            return {"ok": False, "mode": "none", "applied": False,
                    "error": "the privacy layer has not been applied on this computer yet"}
        data["applied"] = True
        data["profile"] = self.summary()
        try:
            comps = self._components(data, await self._facts(shell))
        except Exception as exc:  # noqa: BLE001 - a report must never look like a failed apply
            comps = []
            data["report_error"] = type(exc).__name__
        data["components"] = comps
        data["findings"] = [f"{c['name']}: {c['status']} - {c['detail']}"
                            for c in comps if c["status"] not in ("VERIFIED", "ACTIVE", "BLOCKED")]
        data["last_verified"] = data.get("applied_at")
        return data

    async def policy(self, shell: Any, *, apply: bool = False) -> Dict[str, Any]:
        """The sandbox security policy: applied on every attach, verified on demand.

        ``apply`` is idempotent, so a drifted machine is repaired by asking for the same thing again.
        """
        # Always ship: the machine must run the version the application knows about, which is also
        # how an updated policy reaches a sandbox that was created before the update.
        await self._ship(shell)
        if apply:
            await shell.exec(f"sudo -n bash {self.remote_dir}/policy.sh apply", timeout=240)
        res = await shell.exec(f"bash {self.remote_dir}/policy.sh verify", timeout=120)
        out = str(res.get("stdout") or "").strip()
        try:
            state = json.loads(out.splitlines()[-1]) if out else {}
        except ValueError:
            state = {"raw": out[:400]}
        if not state:
            state = {"raw": out[:400], "stderr": str(res.get("stderr") or "")[:400]}
        state["ok"] = bool(state.get("compliant"))
        state["exit_code"] = res.get("exit_code")
        state["checked_at"] = int(time.time())
        return state

    async def verify(self, shell: Any) -> Dict[str, Any]:
        """Run the leak probes inside the sandbox and return what they measured."""
        if not self.configured:
            return {"ok": False, "error": "no Proton WireGuard profile configured"}
        res = await self._run(shell, "verify", timeout=420)
        data = await self._read_json(shell, "verify.json")
        if not data:
            return {"ok": False, "error": (res.get("error") or res.get("output") or "verify produced no result")[:300]}
        data["ok"] = True
        return data

    async def set_mode(self, shell: Any, mode: str) -> Dict[str, Any]:
        if mode not in MODES:
            raise PrivacyError("bad_mode", f"mode must be one of {', '.join(MODES)}")
        self.mode = mode
        if not self.configured:
            return {"ok": False, "mode": mode, "error": "no Proton WireGuard profile configured"}
        await self._ship(shell)
        await self._run(shell, "mode", mode, timeout=420)
        return await self.status(shell)

    async def off(self, shell: Any) -> Dict[str, Any]:
        res = await self._run(shell, "off", timeout=120)
        return {"ok": res["ok"], "stopped": True}

    async def curl_proxy(self, shell: Any) -> str:
        """The proxy arguments a fetch must use so it cannot bypass the layer."""
        if shell is None or not self.configured:
            return ""
        state = await self.status(shell)
        if not state.get("applied"):
            return ""
        mode = str(state.get("mode") or self.mode)
        if mode == "vpn+tor" and state.get("tor") == "up":
            return "--socks5-hostname 127.0.0.1:9050"
        return "--socks5-hostname 127.0.0.1:25344"

    @staticmethod
    def env_prefix() -> str:
        """Shell prefix that puts the agent's own commands behind the layer.

        Every exec runs through this, so ``curl``/``pip``/``git``/``npm`` in the sandbox use the
        tunnel without the agent having to remember a flag.

        ``.`` is a POSIX *special builtin*: sourcing a file that does not exist makes a
        non-interactive shell exit immediately (status 2) before anything else runs, and the
        ``2>/dev/null`` that hides the message made that look like a dead sandbox. The prefix is
        therefore inert until ``apply`` has actually written ``proxy.env`` (no Proton profile, or
        a boot that has not applied yet, must not break every command).
        """
        return ("[ -r /workspace/privacy/proxy.env ] && set -a && . /workspace/privacy/proxy.env && set +a; "
                # The uname shim is exported here rather than in proxy.env: it belongs to the identity
                # policy, not the network path, and a machine without a compiler simply has no file.
                "[ -r /workspace/privacy/identity.env ] && . /workspace/privacy/identity.env; ")
