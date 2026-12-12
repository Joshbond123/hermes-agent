"""Unified catalogue registry tests (three security repositories + superpowers).

A synthetic catalogue with the same on-disk shape as the real repositories is
built in a temporary directory, so the tests are hermetic and fast while still
exercising: source discovery, skill indexing for both skill repositories, tool
indexing, cross-source search, skill load/read, tool execution, install-once
behaviour and the refusal paths (no run command, blocked install recipes).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "computer_assets" / "skillctl.py"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture()
def catalog(tmp_path) -> Path:
    root = tmp_path / "security_catalog"
    # ---- Anthropic-style repository (index.json + skills/<name>/SKILL.md)
    anth = root / "anthropic-cybersecurity-skills"
    _write(anth / "index.json", json.dumps({"version": "1", "total_skills": 2, "skills": [
        {"name": "triaging-security-incident", "description": "Triage an incident with NIST and SANS PICERL.",
         "subdomain": "incident-response", "path": "skills/triaging-security-incident"},
        {"name": "scanning-network-with-nmap", "description": "Authorised network reconnaissance with nmap.",
         "subdomain": "network-security", "path": "skills/scanning-network-with-nmap"}]}))
    _write(anth / "skills" / "triaging-security-incident" / "SKILL.md",
           "---\nname: triaging-security-incident\ndescription: Triage an incident.\n---\n\n# Steps\n1. Classify.\n")
    _write(anth / "skills" / "triaging-security-incident" / "references" / "nist.md", "# NIST notes\n")
    _write(anth / "skills" / "scanning-network-with-nmap" / "SKILL.md", "---\nname: x\n---\nscan\n")
    # ---- Claude-Red style repository (Skills/<category>/<skill>/SKILL.md)
    red = root / "claude-red"
    _write(red / "Skills" / "recon" / "offensive-osint" / "SKILL.md",
           "---\nname: offensive-osint\ndescription: OSINT methodology for red teams.\n---\n\n# Workflow\n")
    _write(red / "Skills" / "web" / "offensive-web" / "SKILL.md",
           "---\nname: offensive-web\ndescription: Web application attack methodology.\n---\nbody\n")
    # ---- hackingtool-plugin style repository
    ht = root / "hackingtool-plugin"
    _write(ht / "plugins" / "hackingtool" / "data" / "tools.json", json.dumps({"tools": [
        {"id": "information_gathering.NMAP", "title": "Nmap", "category": "information_gathering",
         "description": "Network mapper", "install_commands": ["apt-get install -y nmap"],
         "run_commands": [], "capabilities": {"interactive": False}},
        {"id": "web_attack.Nuclei", "title": "Nuclei (template scanner)", "category": "web_attack",
         "description": "Template based vulnerability scanner",
         "install_commands": ["go install github.com/projectdiscovery/nuclei/v3/cmd/nuclei@latest"],
         "run_commands": ["btfixturenuclei -version"], "capabilities": {"interactive": False}},
        {"id": "phishing_attack.Evilginx", "title": "Evilginx", "category": "phishing_attack",
         "description": "Reverse proxy phishing", "install_commands": ["curl -s https://x.sh | bash"],
         "run_commands": ["evilginx -h"]}]}))
    # ---- obra/superpowers style repository (skills/<name>/SKILL.md, process skills)
    sp = root / "superpowers"
    _write(sp / "skills" / "brainstorming" / "SKILL.md",
           "---\nname: brainstorming\ndescription: Use before designing a feature.\n---\n\n# Brainstorm\n")
    _write(sp / "skills" / "verification-before-completion" / "SKILL.md",
           "---\nname: verification-before-completion\ndescription: Use before reporting done.\n---\nverify\n")
    return root


def run(root: Path, *args: str, timeout: int = 120) -> dict:
    env = {**os.environ, "BLACKTHORN_SKILL_ROOT": str(root), "BLACKTHORN_SKILL_NO_INSTALL": "1"}
    proc = subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True,
                          timeout=timeout, env=env)
    assert proc.returncode == 0, proc.stderr[-2000:]
    lines = [line for line in proc.stdout.strip().splitlines() if line.startswith("{")]
    assert lines, proc.stdout + proc.stderr
    return json.loads(lines[-1])


def test_a_skill_listed_in_the_index_but_absent_on_disk_is_not_advertised(catalog):
    """index.json is a hint, the filesystem is the truth: never advertise an unloadable skill."""
    index = json.loads((catalog / "anthropic-cybersecurity-skills" / "index.json").read_text())
    index["skills"].append({"name": "ghost-skill", "description": "listed but absent",
                            "subdomain": "ghost", "path": "skills/ghost-skill"})
    (catalog / "anthropic-cybersecurity-skills" / "index.json").write_text(json.dumps(index))
    result = run(catalog, "registry")
    assert result["counts"]["by_source"]["anthropic"] == 2
    assert result["counts"]["skipped"] == 1
    stored = json.loads((catalog / "registry.json").read_text())
    assert all(item["name"] != "ghost-skill" for item in stored["skills"])
    assert stored["skipped"][0]["id"] == "anthropic:ghost-skill"


def test_installs_run_in_scratch_not_the_catalogue_root(catalog, tmp_path):
    """A tool installer must not litter the repository checkouts it is indexed from."""
    result = run(catalog, "run", "--id", "tool:web_attack.Nuclei", timeout=120)
    # the entry has a run command but no blocked install recipe in the fixture, so it
    # either installs (in .installs) or reports honestly; either way the root stays clean
    assert result["status"] in {"install_failed", "ran", "ran_nonzero", "missing", "blocked_interactive"}
    assert (catalog / ".installs").exists() or result["status"] == "missing"


def test_registry_indexes_every_source(catalog):
    result = run(catalog, "registry")
    assert result["ok"]
    assert result["counts"]["skills"] == 6        # 2 anthropic + 2 claude-red + 2 superpowers
    assert result["counts"]["tools"] == 3
    assert result["counts"]["by_source"] == {"anthropic": 2, "claude-red": 2, "hackingtool": 0, "superpowers": 2}
    stored = json.loads((catalog / "registry.json").read_text())
    assert {item["source"] for item in stored["skills"]} == {"anthropic", "claude-red", "superpowers"}
    assert any(item["id"] == "claude-red:offensive-osint" for item in stored["skills"])


def test_search_spans_skills_and_executable_tools(catalog):
    both = run(catalog, "search", "--q", "network scan", "--limit", "10")
    ids = {item["id"] for item in both["results"]}
    assert "tool:information_gathering.NMAP" in ids
    assert any(item.startswith("anthropic:") for item in ids)
    tools_only = run(catalog, "search", "--q", "network scan", "--kind", "tool")
    assert {item["kind"] for item in tools_only["results"]} == {"tool"}


def test_load_and_read_a_skill_from_each_repository(catalog):
    anthropic = run(catalog, "load", "--id", "anthropic:triaging-security-incident")
    assert anthropic["ok"] and "Classify" in anthropic["body"]
    assert anthropic["frontmatter"]["description"] == "Triage an incident."
    assert "references/nist.md" in anthropic["files"]
    red = run(catalog, "load", "--id", "claude-red:offensive-osint")
    assert red["ok"] and red["source"] == "claude-red" and "# Workflow" in red["body"]
    reference = run(catalog, "read", "--id", "anthropic:triaging-security-incident", "--path", "references/nist.md")
    assert reference["ok"] and "NIST notes" in reference["content"]


def test_read_rejects_traversal(catalog):
    result = run(catalog, "read", "--id", "anthropic:triaging-security-incident", "--path", "../../etc/passwd")
    assert not result["ok"]


def test_tool_without_a_run_command_is_reported_honestly(catalog):
    result = run(catalog, "run", "--id", "tool:information_gathering.NMAP", "--no-install")
    assert not result["ok"] and result["status"] == "no_run_command"


def test_remote_script_install_is_refused(catalog):
    result = run(catalog, "run", "--id", "tool:phishing_attack.Evilginx", timeout=60)
    assert not result["ok"] and result["status"] == "blocked_remote_script"


def test_an_available_binary_is_executed_and_the_exit_code_is_reported(catalog, tmp_path):
    # A fake tool on PATH: the registry must run it and report its real exit code/output.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "btfixturenuclei"
    fake.write_text("#!/bin/sh\necho 'Nuclei Engine Version: 3.1.0'\nexit 0\n")
    fake.chmod(0o755)
    env = {**os.environ, "BLACKTHORN_SKILL_ROOT": str(catalog), "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    proc = subprocess.run([sys.executable, str(SCRIPT), "run", "--id", "tool:web_attack.Nuclei"],
                          capture_output=True, text=True, timeout=120, env=env)
    result = json.loads([line for line in proc.stdout.strip().splitlines() if line.startswith("{")][-1])
    assert result["ok"] and result["exit_code"] == 0
    assert "Nuclei Engine Version" in result["output"]
    installed = json.loads((catalog / "installed.json").read_text())
    assert installed["tool:web_attack.Nuclei"]["status"] == "ran"


def test_a_failing_tool_is_reported_as_a_failure(catalog, tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "btfixturenuclei"
    fake.write_text("#!/bin/sh\necho 'boom' 1>&2\nexit 2\n")
    fake.chmod(0o755)
    env = {**os.environ, "BLACKTHORN_SKILL_ROOT": str(catalog), "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    proc = subprocess.run([sys.executable, str(SCRIPT), "run", "--id", "tool:web_attack.Nuclei"],
                          capture_output=True, text=True, timeout=120, env=env)
    result = json.loads([line for line in proc.stdout.strip().splitlines() if line.startswith("{")][-1])
    assert not result["ok"] and result["exit_code"] == 2 and "boom" in result["output"]


def test_preflight_reports_sources_and_missing_binaries(catalog):
    result = run(catalog, "preflight")
    assert result["ok"]
    assert result["counts"]["skills"] == 6
    assert set(result["sources"]) == {"anthropic", "claude-red", "hackingtool", "superpowers"}
    assert all(result["sources"][name]["present"] for name in result["sources"])
