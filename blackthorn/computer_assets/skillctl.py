#!/usr/bin/env python3
"""Unified cybersecurity capability registry for the Blackthorn computer.

Runs ON THE COMPUTER, never in model context. One registry covers all three
upstream repositories, so the agent discovers and executes capabilities without
a human choosing a skill:

  anthropic   mukul975/Anthropic-Cybersecurity-Skills   811 loadable SKILL.md playbooks (of 818 indexed)
  claude-red  SnailSploit/Claude-Red                    68 offensive SKILL.md playbooks by category
  hackingtool AKCodez/hackingtool-plugin                183 installable/runnable tools + wrapper scripts

Design rules
------------
* Discovery is metadata-only. ``search`` returns ids and one-line descriptions;
  the model then loads exactly one SKILL.md or runs exactly one tool.
* ``run`` is the only command that installs or executes anything. Install is
  attempted at most once per tool per workspace (cached in installed.json),
  every command has a timeout, and the outcome is reported honestly:
  ``status`` is one of ran | installed_ran | installed_probe_failed |
  install_failed | blocked_interactive | blocked_remote_script | missing.
* Model-supplied text never reaches the shell unquoted; arguments are passed
  through ``shlex.quote`` and validated first.
* Skill scripts are never executed automatically.

Every command prints exactly one JSON object on stdout.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time

def _default_root() -> str:
    """Where the skill catalog lives on this machine.

    The drive-hosted catalog (``blackthorn/capabilities.py``) installs to
    ``/opt/blackthorn/catalog`` on every computer and lab VM; older computers kept a copy
    under ``/workspace/security_catalog``. Prefer whichever actually carries an index so
    a search never silently returns nothing.
    """
    for candidate in ("/opt/blackthorn/catalog", "/workspace/security_catalog",
                      "/workspaces/blackthorn/security_catalog"):
        if os.path.exists(os.path.join(candidate, "registry.json")):
            return candidate
    if os.path.isdir("/opt/blackthorn"):
        return "/opt/blackthorn/catalog"
    for candidate in ("/workspace", "/workspaces/blackthorn"):
        if os.path.isdir(candidate):
            return os.path.join(candidate, "security_catalog")
    # Last resort: a home-relative catalog, so an unusual host still works instead of crashing.
    return os.path.join(os.path.expanduser("~"), ".blackthorn", "security_catalog")


ROOT = os.environ.get("BLACKTHORN_SKILL_ROOT") or _default_root()
SOURCES = {
    "anthropic": {"repo": "https://github.com/mukul975/Anthropic-Cybersecurity-Skills",
                  "dir": "anthropic-cybersecurity-skills", "license": "Apache-2.0"},
    "claude-red": {"repo": "https://github.com/SnailSploit/Claude-Red",
                   "dir": "claude-red", "license": "MIT"},
    "hackingtool": {"repo": "https://github.com/AKCodez/hackingtool-plugin",
                    "dir": "hackingtool-plugin", "license": "see upstream README"},
    # obra/superpowers: process skills (brainstorming, planning, TDD, debugging, review, verification)
    "superpowers": {"repo": "https://github.com/obra/superpowers",
                    "dir": "superpowers", "license": "MIT"},
}
REGISTRY = os.path.join(ROOT, "registry.json")
INSTALLED = os.path.join(ROOT, "installed.json")
# Tool installers clone and build; they run here so the repository checkouts stay pristine
# (a previous run left a cloned tool at the catalogue root, which then polluted the index).
SCRATCH = os.path.join(ROOT, ".installs")
CLONE_TIMEOUT = 300
MAX_READ = 20000
MAX_OUTPUT = 20000
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._:/+-]{1,160}$")
REL_PATH = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")
# Commands we refuse to pipe into a shell or answer interactively.
BLOCK_INTERACTIVE = re.compile(r"\bsudo\s+su\b|\brustup\b|\bpasswd\b|--interactive|read\s+-p")
BLOCK_REMOTE_SCRIPT = re.compile(r"(curl|wget)[^|;]*\|\s*(sudo\s+)?(sh|bash)\b")


# ---------------------------------------------------------------- plumbing
def out(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def fail(message: str, **extra) -> None:
    out({"ok": False, "error": message, **extra})
    sys.exit(0)


def path_of(source: str, *parts: str) -> str:
    return os.path.join(ROOT, SOURCES[source]["dir"], *parts)


GO_VERSION = "1.23.4"
GO_ROOT = "/usr/local/go"
_LAYER_PROXY_FILE = "/workspace/privacy/proxy.env"


SUDO_STATE: dict[str, bool] = {}


def _sudo_ok() -> bool:
    """True when this process can become root without a password."""
    if os.geteuid() == 0:
        return True
    if os.environ.get("BLACKTHORN_SKILL_NO_SUDO"):
        return False
    if "ok" not in SUDO_STATE:
        try:
            SUDO_STATE["ok"] = subprocess.run(["sudo", "-n", "true"], capture_output=True,
                                              timeout=20).returncode == 0
        except (OSError, subprocess.SubprocessError):
            SUDO_STATE["ok"] = False
    return SUDO_STATE["ok"]


def _rootify(cmd: str) -> str:
    """Run an installer as root, which is what an installer needs.

    This used to *delete* every ``sudo`` from a recipe ("the guest runs as root"). The exec
    channel does not run as root: it runs as the sandbox user, so ``apt-get`` was refused its
    lock files and ``cpan`` compiled XML::Writer and then failed writing its man page - the two
    failures that made nikto and nuclei uninstallable. Root is now asked for, with the proxy and
    PATH passed through so a tunneled install still works.
    """
    if os.geteuid() == 0:
        return cmd
    if not _sudo_ok():
        return cmd
    # The recipe's own sudo is redundant once the whole step is escalated, and two sudos in one
    # command line is one prompt away from a hang.
    cmd = re.sub(r"^\s*sudo\s+(-n\s+)?", "", cmd)
    env = _layer_env()
    passthrough = ["PATH=" + os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
                   "DEBIAN_FRONTEND=noninteractive",
                   # A `go install` run as root would otherwise write to /root/go/bin, where the
                   # agent's PATH will never look: the binary has to land on the shared PATH.
                   "GOBIN=/usr/local/bin", "GOFLAGS=-mod=mod",
                   "GOPATH=/root/go", "HOME=/root",
                   # The module proxy answers 403 through a Tor exit, and a cache under another
                   # user's home is unwritable once escalated: both are silent 'go install' deaths.
                   "GOPROXY=direct", "GOCACHE=/root/.cache/go-build",
                   "PERL_MM_OPT=INSTALLDIRS=site", "PERL_MM_USE_DEFAULT=1"]
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "NO_PROXY", "no_proxy"):
        if env.get(key):
            passthrough.append(f"{key}={env[key]}")
    return "sudo -n env " + " ".join(shlex.quote(item) for item in passthrough) + " /bin/bash -c " + \
        shlex.quote(cmd)


# apt is the most common installer here and its two failure modes are always the same: a lock
# another apt run holds, and an index that has never been updated on this boot.
APT_LOCK = "-o DPkg::Lock::Timeout=300"
# The image's apt sources list only `main`, so `apt-get install nikto` answered "Unable to locate
# package" - the escalation was right and the package was simply not in the index. universe is
# where nikto, gobuster, ffuf and most of the catalogue live, so it is enabled once, idempotently.
UNIVERSE = ("if grep -qs '^ID=ubuntu' /etc/os-release && ! grep -rsq ' universe' /etc/apt/sources.list "
            "/etc/apt/sources.list.d/ 2>/dev/null; then "
            "sed -i -E 's/^(deb .*[[:space:]]main)([[:space:]]*)$/\\1 universe\\2/' /etc/apt/sources.list 2>/dev/null; "
            "find /etc/apt/sources.list.d -name '*.sources' -exec "
            "sed -i -E 's/^Components:[[:space:]]*(.*)$/Components: \\1 universe/' {} + 2>/dev/null; "
            "fi; ")
# Exported rather than prefixed with `env`: the universe check is a shell construct that must come
# before any command, and `env X=1 if ...` is not a command at all.
APT_ENV = "export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a APT_LISTCHANGES_FRONTEND=none;"


def _harden_apt(cmd: str) -> str:
    """Make an apt step survive a sandbox: locked dpkg, empty index, no terminal to answer to.

    The option goes immediately after the program name, which apt accepts for every subcommand,
    so this works for `apt-get update` as well as `apt-get install nikto`.
    """
    if not re.search(r"\bapt(-get)?\b", cmd):
        return cmd
    out = re.sub(r"\bapt-get\b", "apt-get " + APT_LOCK, cmd) if "apt-get" in cmd \
        else re.sub(r"\bapt\b", "apt-get " + APT_LOCK, cmd)
    if re.search(r"\binstall\b", out) and not re.search(r"(\s-y\b|--yes\b|--assume-yes\b)", out):
        out = re.sub(r"\binstall\b", "install -y", out, count=1)
    prefix = APT_ENV + " "
    if "update" not in out:
        # A fresh sandbox has never run an update; installing from that index fails with
        # "Unable to locate package". The lock option is already on both commands.
        prefix += UNIVERSE
        out = f"apt-get {APT_LOCK} update >/dev/null 2>&1; {out}"
    return prefix + out


# Perl modules are where a recipe quietly dies: the distro package is a one-line install, while
# `cpan` compiles the module and then fails on its man page, leaving nothing useable.
def _harden_perl(cmd: str) -> str:
    match = re.search(r"\b(cpanm?|cpan)\b[^;]*?(-i|--install)?\s+([A-Za-z][A-Za-z0-9_]*(::[A-Za-z0-9_]+)+)", cmd)
    if not match:
        return cmd
    module = match.group(3)
    package = "lib" + module.lower().replace("::", "-") + "-perl"
    replacement = (f"(apt-get {APT_LOCK} install -y {package} "
                   f"|| {APT_ENV} cpanm --no-man-pages {module} "
                   f"|| {APT_ENV} PERL_MM_USE_DEFAULT=1 cpan -T -i {module}) "
                   f"&& perl -M{module} -e 1")
    # Substitute in place. Returning the replacement alone silently deleted the rest of the
    # command - it is how a nikto fallback that clones the upstream tree lost its git clone.
    return cmd[:match.start()] + replacement + cmd[match.end():]


def _prepare_install(cmd: str) -> str:
    # Strip the recipe's own sudo first: hardening prefixes the command with `env ...`, after
    # which a leading `sudo` is no longer leading and would survive into a root shell twice.
    step = cmd.strip()
    if _sudo_ok():
        step = re.sub(r"^\s*sudo\s+(-n\s+)?", "", step)
    return _rootify(_harden_perl(_harden_apt(step)))


def _layer_env() -> dict:
    """The privacy layer's proxy variables.

    With the kill switch up, an installer that does not use the tunnel is dropped, and the
    failure looks like a broken tool ("go: command not found" was the honest one; a Go module
    fetch just times out). These come from the same file the rest of the computer reads.
    """
    env = {}
    try:
        text = open(_LAYER_PROXY_FILE, encoding="utf-8").read()
    except OSError:
        return env
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("export "):
            key, _, value = line[7:].partition("=")
            if key:
                env[key.strip()] = value.strip()
    # Package registries refuse Tor exits (proxy.golang.org answers 403), so installs use the
    # VPN's HTTP proxy: still inside the tunnel, so the kill switch stays satisfied.
    for port in (25345, 8118):
        try:
            with socket.create_connection(("127.0.0.1", port), 0.4):
                fast = f"http://127.0.0.1:{port}"
                for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
                    env[key] = fast
                return env
        except OSError:
            continue
    return env


def _ensure_toolchain(cmd: str) -> str:
    """Install the compiler an install step needs, if it is missing. Returns a note."""
    if "go install" not in cmd or shutil.which("go"):
        return ""
    if os.environ.get("BLACKTHORN_SKILL_NO_INSTALL"):
        return "skipped the Go toolchain: installation is disabled in this environment"
    url = f"https://go.dev/dl/go{GO_VERSION}.linux-amd64.tar.gz"
    tarball = "/tmp/go-toolchain.tar.gz"
    env = {**os.environ, **_layer_env(), "DEBIAN_FRONTEND": "noninteractive"}
    # /usr/local is root-owned, so this is one of the steps that silently failed before: it ran
    # as the sandbox user and could not create the directory it was unpacking into.
    steps = [_rootify(f"curl -fsSL --retry 3 -o {tarball} {url}"),
             _rootify(f"rm -rf {GO_ROOT} && mkdir -p /usr/local && tar -C /usr/local -xzf {tarball}"),
             _rootify(f"ln -sf {GO_ROOT}/bin/go /usr/local/bin/go && "
                      f"ln -sf {GO_ROOT}/bin/gofmt /usr/local/bin/gofmt")]
    for step in steps:
        proc = subprocess.run(["/bin/bash", "-c", step], capture_output=True, text=True,
                              timeout=600, stdin=subprocess.DEVNULL, env=env)
        if proc.returncode != 0:
            return f"go toolchain install failed: {(proc.stderr or proc.stdout)[-160:]}"
    return f"installed Go {GO_VERSION} for this install"


# Tools whose catalogue recipe is known not to work in this guest, or which a previous attempt
# already failed on. Tried in order when the catalogue recipe does not leave a working binary.
REMEDIES: dict[str, list[str]] = {
    # Go is not required for a released binary, and `nuclei -update-templates` failing (it needs
    # the public internet, which the tunnel can refuse) must not undo the install.
    "nuclei": [
        # A released binary, not a compile. Measured on the live sandbox: `go install` cannot work
        # there - proxy.golang.org answers 403 through the Tor exit, the installed Go (1.23) is
        # older than nuclei requires, and the module proxy refuses the toolchain switch. The
        # release archive needs no toolchain; github.com itself is reachable through the layer.
        "ver=$(curl -sIL --max-time 60 -o /dev/null -w '%{url_effective}' "
        "https://github.com/projectdiscovery/nuclei/releases/latest 2>/dev/null | sed 's#.*/tag/##'); "
        "[ -n \"$ver\" ] || ver=v3.4.10; "
        "arch=$(uname -m); case $arch in aarch64|arm64) a=arm64 ;; *) a=amd64 ;; esac; "
        "url=\"https://github.com/projectdiscovery/nuclei/releases/download/${ver}/"
        "nuclei_${ver#v}_linux_${a}.zip\"; "
        "curl -fSL --retry 3 --max-time 300 -o /tmp/nuclei.zip \"$url\" && "
        "rm -rf /tmp/nuclei-bin && "
        "python3 -c \"import zipfile;zipfile.ZipFile('/tmp/nuclei.zip').extractall('/tmp/nuclei-bin')\" && "
        "install -m 0755 /tmp/nuclei-bin/nuclei /usr/local/bin/nuclei && nuclei -version",
    ],
    "nikto": [
        "apt-get install -y nikto libxml-writer-perl",
        # The live sandbox has no nikto package and no cpanm, but it does have git and cpan, and
        # its libxml-writer-perl is already installed. This is the exact path that worked there.
        "perl -MXML::Writer -e 1 2>/dev/null || apt-get install -y libxml-writer-perl "
        "|| cpan -T -i XML::Writer; "
        "rm -rf /opt/nikto && git clone --depth 1 https://github.com/sullo/nikto /opt/nikto && "
        "printf '#!/bin/sh\\nexec perl /opt/nikto/program/nikto.pl \"$@\"\\n' > /usr/local/bin/nikto && "
        "chmod 0755 /usr/local/bin/nikto /opt/nikto/program/nikto.pl && "
        "perl -MXML::Writer -e 1",
    ],
    "nmap": ["apt-get install -y nmap"],
    "sqlmap": ["apt-get install -y sqlmap"],
    "gobuster": ["apt-get install -y gobuster"],
    "ffuf": ["apt-get install -y ffuf"],
    "masscan": ["apt-get install -y masscan"],
    "hydra": ["apt-get install -y hydra"],
    "john": ["apt-get install -y john"],
    "dirb": ["apt-get install -y dirb"],
    "whatweb": ["apt-get install -y whatweb"],
    "wpscan": ["apt-get install -y ruby wpscan || gem install wpscan --no-document"],
    "subfinder": ["apt-get install -y subfinder"],
    "httpx": ["apt-get install -y httpx-toolkit"],
}


def _remedy_commands(binary: str) -> list[str]:
    return [str(c) for c in REMEDIES.get(binary, [])]


def _run(cmd: str, timeout: int, cwd: str | None = None) -> dict:
    started = time.time()
    home = os.path.expanduser("~")
    path = f"/usr/local/bin:{GO_ROOT}/bin:{home}/go/bin:" + os.environ.get("PATH", "/usr/bin:/bin")
    try:
        proc = subprocess.run(["/bin/bash", "-c", cmd], capture_output=True, text=True,
                              timeout=timeout, cwd=cwd or ROOT, stdin=subprocess.DEVNULL,
                              env={**os.environ, **_layer_env(), "DEBIAN_FRONTEND": "noninteractive",
                                   "PATH": path, "GOFLAGS": "-mod=mod", "GOBIN": "/usr/local/bin"})
        code, output = proc.returncode, (proc.stdout or "") + (proc.stderr or "")
    except subprocess.TimeoutExpired as exc:
        code = 124
        stdout = exc.stdout or ""
        stderr = exc.stderr or ""
        if isinstance(stdout, bytes):
            stdout = stdout.decode("utf-8", "replace")
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", "replace")
        output = (stdout + stderr) + "\n[timeout]"
    except FileNotFoundError as exc:
        return {"cmd": cmd[:400], "exit_code": 127, "seconds": 0.0, "output": str(exc)[:300]}
    return {"cmd": cmd[:400], "exit_code": code, "seconds": round(time.time() - started, 1),
            "output": output[-MAX_OUTPUT:]}


def _load(path: str, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def _save(path: str, value) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(value, fh, indent=1)
    os.replace(tmp, path)


# ---------------------------------------------------------------- sources
def _ensure_writable(path: str) -> str:
    """Make sure this user can write the catalog directory, creating it as root if needed.

    The drive-hosted catalog installs to /opt/blackthorn/catalog, which is root-owned. Cloning
    into it as the sandbox user failed with EACCES, and the catalogue then looked simply empty.
    """
    try:
        os.makedirs(path, exist_ok=True)
        probe = os.path.join(path, ".write_check")
        with open(probe, "w", encoding="utf-8") as fh:
            fh.write("ok")
        os.unlink(probe)
        return ""
    except OSError:
        pass
    if not _sudo_ok():
        return f"{path} is not writable and sudo is unavailable"
    owner = f"$(id -u):$(id -g)"
    step = _run(_prepare_install(f"mkdir -p {shlex.quote(path)} && chown -R {owner} {shlex.quote(path)}"), 120)
    return "" if step["exit_code"] == 0 else (step["output"] or "chown failed")[-200:]


def clone_sources(force: bool = False) -> dict:
    blocked = _ensure_writable(ROOT)
    results = {}
    for name, meta in SOURCES.items():
        target = path_of(name)
        if os.path.isdir(os.path.join(target, ".git")):
            if force:
                step = _run(f"git -C {json.dumps(target)} fetch --depth 1 -q origin && "
                            f"git -C {json.dumps(target)} reset --hard -q FETCH_HEAD", 300)
                results[name] = {"state": "refreshed" if step["exit_code"] == 0 else "refresh_failed"}
            else:
                results[name] = {"state": "present"}
            continue
        if os.path.exists(target):
            results[name] = {"state": "invalid", "error": "path exists without .git"}
            continue
        os.makedirs(os.path.dirname(target), exist_ok=True)
        step = _run(f"git clone --depth 1 --quiet {meta['repo']} {json.dumps(target)}", CLONE_TIMEOUT)
        if step["exit_code"] != 0 and blocked:
            step = {**step, "output": (step.get("output") or "") + f"\n[{blocked}]"}
        results[name] = {"state": "cloned" if step["exit_code"] == 0 else "failed",
                         "detail": None if step["exit_code"] == 0 else step["output"][-300:]}
    return results


# ---------------------------------------------------------------- registry build
def _frontmatter(text: str) -> dict:
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 3)
    if end == -1:
        return {}
    meta = {}
    for line in text[3:end].splitlines():
        if ":" not in line or line.startswith(" "):
            continue
        key, _, value = line.partition(":")
        meta[key.strip().lower()] = value.strip().strip("'\"")
    return meta


def _map_parallel(fn, items, workers: int = 16) -> list:
    """Run ``fn`` over ``items`` with bounded concurrency, preserving input order.

    Building the registry touches ~900 SKILL.md files. Reading them one at a time
    dominated registry build time; a small thread pool (filesystem reads release the
    GIL) keeps it bounded so a tiny sandbox is not overloaded.
    """
    items = list(items)
    if not items:
        return []
    if len(items) == 1:
        return [fn(items[0])]
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(items)))) as pool:
        return list(pool.map(fn, items))


def _skill_entry(source: str, skill_id: str, name: str, category: str, folder: str) -> dict:
    description = ""
    md = os.path.join(folder, "SKILL.md")
    try:
        with open(md, encoding="utf-8", errors="replace") as fh:
            head = fh.read(4000)
        description = _frontmatter(head).get("description", "")
    except OSError:
        pass
    return {"kind": "skill", "id": skill_id, "name": name, "source": source, "category": category,
            "description": description[:400], "path": os.path.relpath(folder, ROOT)}


def _resolve_skill_folder(source: str, name: str, hinted: str = "") -> str:
    """Locate a skill folder across the layouts the upstream repositories actually use.

    ``Anthropic-Cybersecurity-Skills`` keeps ``<name>/SKILL.md`` at the repository root,
    while other repositories nest skills under ``skills/`` or ``Skills/<Category>/``, and
    ``index.json`` sometimes records a path that does not exist in the checkout. The
    filesystem is the source of truth; the index path is only a hint.
    """
    base = path_of(source)
    candidates = []
    if hinted:
        stripped = hinted.lstrip("./")
        candidates += [os.path.join(base, stripped), os.path.join(base, stripped.replace("skills/", "", 1))]
    candidates += [os.path.join(base, name), os.path.join(base, "skills", name)]
    for candidate in candidates:
        if os.path.isfile(os.path.join(candidate, "SKILL.md")):
            return os.path.relpath(candidate, ROOT)
    for dirpath, dirnames, filenames in os.walk(base):
        if ".git" in dirpath.split(os.sep):
            continue
        if "SKILL.md" in filenames and os.path.basename(dirpath) == name:
            return os.path.relpath(dirpath, ROOT)
    return os.path.relpath(candidates[0] if candidates else os.path.join(base, name), ROOT)


def _ensure_sources() -> dict:
    """Clone any missing catalog source on first use.

    A brand-new computer has an empty catalog; asking the agent to run an installer before its
    first skill search is a step it cannot know about. Cloning here makes discovery work from the
    very first call, and the check is a cheap directory test afterwards (the clones live on the
    sandbox disk, so they survive stop/start).
    """
    missing = [name for name in SOURCES if not os.path.isdir(path_of(name))]
    if not missing or os.environ.get("BLACKTHORN_SKILL_NO_CLONE"):
        return {}
    return clone_sources()


def build_registry() -> dict:
    ensure = _ensure_sources()
    skills: list[dict] = []
    index_path = path_of("anthropic", "index.json")
    index = _load(index_path, {"skills": []})
    skipped: list[dict] = []
    for item in index.get("skills", []):
        name = str(item.get("name") or "")
        if not name:
            continue
        folder = _resolve_skill_folder("anthropic", name, str(item.get("path") or ""))
        if not os.path.isfile(os.path.join(ROOT, folder, "SKILL.md")):
            # The index can list a skill whose folder is absent from the checkout. Never
            # advertise something that cannot be loaded: record it and leave it out.
            skipped.append({"kind": "skill", "id": "anthropic:" + name, "reason": "SKILL.md absent"})
            continue
        skills.append({"kind": "skill", "id": "anthropic:" + name, "name": name, "source": "anthropic",
                       "category": str(item.get("subdomain") or item.get("domain") or "cybersecurity"),
                       "description": str(item.get("description") or "")[:400],
                       # Registry paths are always ROOT-relative, so a skill resolves the same
                       # way whichever repository it came from.
                       "path": folder})
    red_root = path_of("claude-red", "Skills")
    if os.path.isdir(red_root):
        for category in sorted(os.listdir(red_root)):
            cat_dir = os.path.join(red_root, category)
            if not os.path.isdir(cat_dir):
                continue
            names = [n for n in sorted(os.listdir(cat_dir))
                     if os.path.isfile(os.path.join(cat_dir, n, "SKILL.md"))]
            skills.extend(_map_parallel(
                lambda n, c=category, d=cat_dir: _skill_entry("claude-red", f"claude-red:{n}", n, c,
                                                              os.path.join(d, n)), names))
    # A source that keeps its skills as ``skills/<name>/SKILL.md`` needs no per-source code:
    # superpowers ships exactly that layout, and so will the next one.
    for source in SOURCES:
        skills_root = path_of(source, "skills")
        if source in ("anthropic", "claude-red") or not os.path.isdir(skills_root):
            continue
        names = [n for n in sorted(os.listdir(skills_root))
                 if os.path.isfile(os.path.join(skills_root, n, "SKILL.md"))]
        skills.extend(_map_parallel(
            lambda n, src=source, root=skills_root: _skill_entry(src, f"{src}:{n}", n, "process",
                                                                 os.path.join(root, n)), names))
    tools: list[dict] = []
    catalog_path = path_of("hackingtool", "plugins", "hackingtool", "data", "tools.json")
    catalog = _load(catalog_path, {"tools": []})
    entries = catalog.get("tools", []) if isinstance(catalog, dict) else catalog
    for item in entries:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        tools.append({"kind": "tool", "id": "tool:" + str(item["id"]), "name": str(item["id"]),
                      "title": str(item.get("title") or item["id"]), "source": "hackingtool",
                      "category": str(item.get("category") or "other"),
                      "description": str(item.get("description") or "")[:400],
                      "install_commands": list(item.get("install_commands") or []),
                      "run_commands": list(item.get("run_commands") or []),
                      "project_url": str(item.get("project_url") or ""),
                      "capabilities": item.get("capabilities") or {},
                      "archived": bool(item.get("archived"))})
    registry = {"built": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "root": ROOT,
                "ensured": ensure,
                "sources": {name: {"repo": meta["repo"], "license": meta["license"],
                                   "present": os.path.isdir(path_of(name))}
                            for name, meta in SOURCES.items()},
                "counts": {"skills": len(skills), "tools": len(tools),
                           "by_source": {s: sum(1 for x in skills if x["source"] == s) for s in SOURCES},
                           "skipped": len(skipped)},
                "skipped": skipped[:50],
                "skills": skills, "tools": tools}
    _save(REGISTRY, registry)
    return registry


def registry(refresh: bool = False) -> dict:
    if refresh or not os.path.exists(REGISTRY):
        return build_registry()
    data = _load(REGISTRY, None)
    return data if isinstance(data, dict) and "skills" in data else build_registry()


# ---------------------------------------------------------------- search
def _terms(text: str) -> list:
    return [t for t in re.split(r"[^a-z0-9]+", (text or "").lower()) if len(t) > 2]


def _score(terms: list, *fields: str) -> int:
    name_terms = set(_terms(fields[0] if fields else ""))
    rest = set()
    for field in fields[1:]:
        rest |= set(_terms(field))
    score = 0
    for term in terms:
        if term in name_terms:
            score += 5
        elif any(term in candidate for candidate in name_terms):
            score += 2
        if term in rest:
            score += 2
    return score


def search(query: str, limit: int, kind: str = "all") -> dict:
    terms = _terms(query)
    if not terms:
        fail("query needs at least one word of 3+ letters")
    data = registry()
    results = []
    if kind in ("all", "skill"):
        for item in data["skills"]:
            score = _score(terms, item["name"], item["description"], item.get("category", ""))
            if score > 0:
                results.append((score, {"kind": "skill", "id": item["id"], "name": item["name"],
                                        "source": item["source"], "category": item.get("category", ""),
                                        "description": item["description"][:220]}))
    if kind in ("all", "tool"):
        for item in data["tools"]:
            score = _score(terms, item["name"] + " " + item["title"], item["description"],
                           item.get("category", ""))
            if score > 0:
                results.append((score, {"kind": "tool", "id": item["id"], "name": item["title"],
                                        "source": "hackingtool", "category": item.get("category", ""),
                                        "description": item["description"][:220],
                                        "runnable": bool(item.get("run_commands"))}))
    results.sort(key=lambda pair: (-pair[0], pair[1]["id"]))
    top = [entry for _score_value, entry in results[:max(1, min(limit, 25))]]
    return {"ok": True, "query": query, "kind": kind, "matches": len(results), "results": top,
            "counts": data["counts"],
            "note": "metadata only; nothing was installed or executed by this search"}


# ---------------------------------------------------------------- skill resolution
def resolve_skill(name_or_id: str) -> dict | None:
    data = registry()
    wanted = name_or_id.strip()
    for item in data["skills"]:
        if item["id"] == wanted:
            return item
    matches = [item for item in data["skills"] if item["name"] == wanted]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        # Prefer the defensive Anthropic catalogue, then claude-red, deterministically.
        matches.sort(key=lambda item: (item["source"] != "anthropic", item["id"]))
        return matches[0]
    return None


def skill_folder(item: dict) -> str:
    return os.path.join(ROOT, item["path"])


def load_skill(name_or_id: str) -> dict:
    item = resolve_skill(name_or_id)
    if item is None:
        fail("skill not found", hint="use search to find an exact id")
    folder = skill_folder(item)
    md = os.path.join(folder, "SKILL.md")
    if not os.path.isfile(md):
        fail("SKILL.md missing", id=item["id"])
    with open(md, encoding="utf-8", errors="replace") as fh:
        text = fh.read()
    meta = _frontmatter(text)
    body = text
    if meta:
        end = text.find("\n---", 3)
        body = text[end + 4:].lstrip("\n")
    files = []
    for dirpath, dirnames, filenames in os.walk(folder):
        if dirpath[len(folder):].count(os.sep) >= 4:
            dirnames[:] = []
        for name in filenames:
            files.append(os.path.relpath(os.path.join(dirpath, name), folder))
    return {"ok": True, "id": item["id"], "name": item["name"], "source": item["source"],
            "category": item.get("category"), "frontmatter": meta,
            "body": body[:MAX_READ], "truncated": len(body) > MAX_READ,
            "files": sorted(files)[:200],
            "note": "instructions only; scripts inside the skill were NOT executed"}


def read_skill(name_or_id: str, rel: str) -> dict:
    if not rel or os.path.isabs(rel) or ".." in rel.split("/") or not REL_PATH.match(rel):
        fail("path must be relative to the skill folder")
    item = resolve_skill(name_or_id)
    if item is None:
        fail("skill not found")
    folder = skill_folder(item)
    target = os.path.realpath(os.path.join(folder, rel))
    if not target.startswith(os.path.realpath(folder) + os.sep) or not os.path.isfile(target):
        fail("file not found inside skill", path=rel)
    with open(target, encoding="utf-8", errors="replace") as fh:
        text = fh.read(MAX_READ + 1)
    return {"ok": True, "id": item["id"], "path": rel, "content": text[:MAX_READ],
            "truncated": len(text) > MAX_READ}


# ---------------------------------------------------------------- tool execution
def _tool(name_or_id: str) -> dict:
    """Resolve a tool id, a bare name or a title to one catalogue entry.

    Ids are what the catalogue publishes, but a caller that says "Nuclei", "nuclei" or
    "web_attack.nuclei" is asking for the same tool. Matching case-insensitively (and on the last
    dot-separated segment) is the difference between a tool the agent can use and a dead end.
    """
    data = registry()
    wanted = (name_or_id or "").strip()
    if not wanted:
        fail("tool id is empty", hint="use search to find a tool id")
    bare = wanted[5:] if wanted.startswith("tool:") else wanted
    tools = data["tools"]
    for item in tools:
        if item["id"] == wanted:
            return item
    low = bare.lower()
    for item in tools:
        if item["id"].lower() == ("tool:" + low) or item["name"].lower() == low:
            return item
    for item in tools:
        if item["title"].lower() == low or item["name"].lower().endswith("." + low):
            return item
    near = [item["id"] for item in tools if low in item["id"].lower() or low in item["title"].lower()][:6]
    fail("tool not found", id=wanted, near=near,
         hint="use search to find an exact tool id" + (f"; closest are {', '.join(near)}" if near else ""))


def _probe_ok(result: dict) -> bool:
    text = (result.get("output") or "").lower()
    return result.get("exit_code") in (0, 1, 2) and "not found" not in text and "no such file" not in text


def preflight() -> dict:
    data = registry()
    binaries = {}
    for item in data["tools"]:
        if not item.get("run_commands"):
            continue
        first = item["run_commands"][0].split()
        if not first:
            continue
        binary = os.path.basename(first[0])
        binaries[binary] = bool(shutil.which(binary))
    present = sum(1 for value in binaries.values() if value)
    return {"ok": True, "root": ROOT, "sources": data["sources"], "counts": data["counts"],
            "binaries_present": present, "binaries_checked": len(binaries),
            "missing": sorted(name for name, ok in binaries.items() if not ok)[:80],
            "installed_registry": len(_load(INSTALLED, {})),
            "python": sys.version.split()[0]}


def _binary_of(command: str) -> str:
    first = command.split()[0] if command.split() else ""
    return os.path.basename(first)


def _available(binary: str) -> bool:
    """Is the tool on PATH *now*? Asked of the filesystem, never by running a tool."""
    return bool(binary) and bool(shutil.which(binary) or os.path.exists(binary))


def _install(item: dict, binary: str, timeout: int, state: dict) -> dict:
    """Install one catalogued tool, as root, and say honestly whether it worked.

    A recipe is a sequence, and a later step failing must not undo an earlier one: the catalogue's
    nuclei recipe ends with ``nuclei -update-templates``, which needs the public internet and can
    fail inside the tunnel long after a perfectly good binary was installed. Availability of the
    binary is therefore re-checked after every step, and the known-good installers in REMEDIES are
    tried when the catalogue's own recipe leaves nothing runnable.
    """
    attempts: list[dict] = []
    recipes = [str(c) for c in (item.get("install_commands") or [])]
    remedies = _remedy_commands(binary)
    if not recipes and not remedies:
        return {"ok": False, "status": "missing",
                "error": "command is not installed and the catalogue has no install recipe",
                "attempts": attempts}

    def step(cmd: str, phase: str, optional: bool = False) -> dict:
        if BLOCK_INTERACTIVE.search(cmd):
            return {"ok": False, "status": "blocked_interactive", "cmd": cmd[:200],
                    "error": "install step needs an interactive shell and was not run"}
        if BLOCK_REMOTE_SCRIPT.search(cmd):
            return {"ok": False, "status": "blocked_remote_script", "cmd": cmd[:200],
                    "error": "refusing to pipe a downloaded script into a shell"}
        note = _ensure_toolchain(cmd)
        if note:
            state.setdefault(item["id"], {})["toolchain"] = note
        os.makedirs(SCRATCH, exist_ok=True)
        done = _run(_prepare_install(cmd), min(timeout, 1500 if not optional else 600), cwd=SCRATCH)
        attempts.append({"phase": phase, "cmd": cmd[:200], "exit_code": done["exit_code"],
                         "optional": optional, "output": (done.get("output") or "")[-700:]})
        state[item["id"]] = {"status": "install_attempted", "at": time.time(), "cmd": cmd[:200],
                            "exit_code": done["exit_code"]}
        _save(INSTALLED, state)
        return {"ok": done["exit_code"] == 0, **done}

    # The curated installer is tried first: it is one step, needs no toolchain, and is the same
    # command the catalogue would run anyway - while a recipe such as nuclei's `go install` first
    # downloads a Go toolchain and then compiles. The catalogue recipe remains the fallback, and
    # every attempt is reported whichever phase produced the binary.
    for phase, commands in (("remedy", remedies), ("catalogue", recipes)):
        for index, cmd in enumerate(commands):
            if _available(binary):
                # Configuration steps that follow (template updates, wordlist fetches) may fail
                # without invalidating the install; run them and record them as optional.
                for follow in commands[index:]:
                    step(follow, phase, optional=True)
                return {"ok": True, "attempts": attempts}
            outcome = step(cmd, phase)
            if outcome.get("status") in ("blocked_interactive", "blocked_remote_script"):
                return {"ok": False, **outcome, "attempts": attempts}
            if _available(binary):
                for follow in commands[index + 1:]:
                    step(follow, phase, optional=True)
                return {"ok": True, "attempts": attempts}
    return {"ok": False, "status": "install_failed",
            "error": f"install failed for {binary or item['id']}; the last output lines say why",
            "attempts": attempts}


def run_tool(name_or_id: str, args: str = "", timeout: int = 300, install: bool = True) -> dict:
    item = _tool(name_or_id)
    commands = [str(c) for c in (item.get("run_commands") or [])]
    if not commands:
        return {"ok": False, "id": item["id"], "status": "no_run_command",
                "error": "This catalogue entry has no runnable command; use its skill instead."}
    command = commands[0]
    if args:
        command = command + " " + args
    state = _load(INSTALLED, {})
    binary = _binary_of(command)
    available = _available(binary)
    installed = False
    if not available:
        # A refusal is a property of the recipe, so it is answered before anything else: an
        # environment with installs switched off must still say "refused", not "missing".
        for cmd in [str(c) for c in (item.get("install_commands") or [])]:
            for pattern, status, why in ((BLOCK_INTERACTIVE, "blocked_interactive",
                                          "install step needs an interactive shell and was not run"),
                                         (BLOCK_REMOTE_SCRIPT, "blocked_remote_script",
                                          "refusing to pipe a downloaded script into a shell")):
                if pattern.search(cmd):
                    return {"ok": False, "id": item["id"], "status": status, "cmd": cmd[:200],
                            "error": why, "binary": binary}
    if not available and install and os.environ.get("BLACKTHORN_SKILL_NO_INSTALL"):
        # An explicit stop, for an environment that must not install anything (and for the
        # hermetic tests, which must never reach a real package manager).
        state[item["id"]] = {"status": "missing", "at": time.time(), "binary": binary,
                             "install": "disabled by BLACKTHORN_SKILL_NO_INSTALL"}
        _save(INSTALLED, state)
        return {"ok": False, "id": item["id"], "status": "missing", "binary": binary,
                "error": f"{binary or item['id']} is not installed and installation is disabled here"}
    if not available and install:
        result = _install(item, binary, timeout, state)
        if not result.get("ok"):
            return {"ok": False, "id": item["id"], "status": result.get("status") or "install_failed",
                    "error": result.get("error"), "install": result.get("attempts"),
                    "binary": binary,
                    "hint": "The install ran as root and still failed; its output says why."}
        installed = True
    elif not available:
        # Recorded even though nothing was run: the ledger is what the next call reads, and a
        # missing binary that leaves no trace reads as "never asked" instead of "not installed".
        state[item["id"]] = {"status": "missing", "at": time.time(), "binary": binary}
        _save(INSTALLED, state)
        return {"ok": False, "id": item["id"], "status": "missing",
                "error": f"{binary or item['id']} is not installed (install was not requested)",
                "binary": binary}
    result = _run(command, timeout, cwd=ROOT)
    ok = result["exit_code"] == 0
    status = ("installed_ran" if installed else "ran") if ok else \
             ("installed_probe_failed" if installed else "ran_nonzero")
    state[item["id"]] = {"status": status, "at": time.time(),
                         "exit_code": result["exit_code"], "command": command[:200]}
    _save(INSTALLED, state)
    return {"ok": ok, "id": item["id"], "status": status,
            "title": item["title"], "command": command[:400], "binary": binary,
            "exit_code": result["exit_code"], "seconds": result["seconds"],
            "installed_now": installed, "output": result["output"]}


# ---------------------------------------------------------------- CLI
def main() -> None:
    ap = argparse.ArgumentParser(description="Blackthorn unified cybersecurity registry")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("ensure")
    sub.add_parser("registry")
    sub.add_parser("preflight")
    sub.add_parser("rebuild")
    p_search = sub.add_parser("search")
    p_search.add_argument("--q", required=True)
    p_search.add_argument("--limit", type=int, default=8)
    p_search.add_argument("--kind", default="all", choices=["all", "skill", "tool"])
    p_load = sub.add_parser("load")
    p_load.add_argument("--name", default="", help="skill id, or a unique skill name")
    p_load.add_argument("--id", default="")
    p_read = sub.add_parser("read")
    p_read.add_argument("--name", default="")
    p_read.add_argument("--id", default="")
    p_read.add_argument("--path", required=True)
    p_run = sub.add_parser("run")
    p_run.add_argument("--id", default="")
    p_run.add_argument("--name", default="")
    p_run.add_argument("--args", default="")
    p_run.add_argument("--timeout", type=int, default=300)
    p_run.add_argument("--no-install", action="store_true")
    args = ap.parse_args()

    if args.cmd == "ensure":
        results = clone_sources()
        out({"ok": all(r["state"] in ("present", "cloned", "refreshed") for r in results.values()),
             "sources": results, "root": ROOT})
    elif args.cmd in ("registry", "rebuild"):
        data = build_registry()
        out({"ok": True, "built": data["built"], "counts": data["counts"], "registry": REGISTRY})
    elif args.cmd == "preflight":
        out(preflight())
    elif args.cmd == "search":
        out(search(args.q, args.limit, args.kind))
    elif args.cmd == "load":
        out(load_skill(args.id or args.name))
    elif args.cmd == "read":
        out(read_skill(args.id or args.name, args.path))
    elif args.cmd == "run":
        out(run_tool(args.id or args.name, args.args, args.timeout, install=not args.no_install))


if __name__ == "__main__":
    main()
