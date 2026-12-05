"""Serve Qwen on a Colab GPU and publish an OpenAI-compatible URL.

This script runs inside a Colab runtime through ``colab exec``. It downloads the
GGUF once into ``/content/blackthorn``, starts a prebuilt llama.cpp server, and
opens a Cloudflare quick tunnel. It exits after printing the public URL, leaving
both child processes attached to the Colab kernel so the runtime keeps serving.
"""

from __future__ import annotations

import glob
import json
import re
import os
import signal
import subprocess
import tarfile
import time
import urllib.request
from pathlib import Path

REPO = "JonathanColetti/Qwen3.8-27B-Uncensored-GGUF"
FILE = "Qwen3.8-27B-Uncensored-IQ2_M.gguf"
MODEL_ID = "orcarouter/Qwen3.8-27B-Uncensored"
ROOT = Path("/content/blackthorn")
ROOT.mkdir(parents=True, exist_ok=True)
LOG = open(ROOT / "serve.log", "a", buffering=1)


def log(*args: object) -> None:
    print(*args, flush=True)
    print(*args, file=LOG, flush=True)


def stop_old(name: str) -> None:
    path = ROOT / f"{name}.pid"
    try:
        pid = int(path.read_text())
        os.kill(pid, signal.SIGTERM)
        for _ in range(30):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.2)
        log("stopped", pid)
    except Exception:
        pass
    path.unlink(missing_ok=True)
    time.sleep(1)


try:
    gpu = subprocess.run(
        ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
        capture_output=True, text=True, timeout=20,
    ).stdout.strip()
except Exception:
    gpu = ""
log("GPU", gpu)
vram = 0.0
for line in gpu.splitlines():
    match = re.search(r"(\d+)\s*MiB", line)
    if match:
        vram = max(vram, int(match.group(1)) / 1024)
log("VRAM GB", vram)

gguf = ROOT / FILE
if not gguf.exists() or gguf.stat().st_size < 1_000_000_000:
    token = os.environ.get("HF_TOKEN", "").strip()
    if not token:
        raise SystemExit("HF_TOKEN missing")
    url = f"https://huggingface.co/{REPO}/resolve/main/{FILE}"
    log("downloading", url)
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    tmp = gguf.with_suffix(".part")
    with urllib.request.urlopen(request, timeout=120) as response, open(tmp, "wb") as out:
        total = int(response.headers.get("content-length") or 0)
        done = 0
        last = 0.0
        while True:
            chunk = response.read(8 << 20)
            if not chunk:
                break
            out.write(chunk)
            done += len(chunk)
            if time.time() - last > 15:
                last = time.time()
                log(f"  {done / 1e9:.2f}/{total / 1e9:.2f} GB")
    tmp.replace(gguf)
log("model", gguf, gguf.stat().st_size)

bin_dir = ROOT / "llama"
bin_dir.mkdir(exist_ok=True)
server = next(iter(bin_dir.glob("**/llama-server")), None)
# An existing llama-server is not enough: it may be a CPU-only extraction, or its CUDA runtime
# may be missing. Re-fetch when either CUDA library is absent, otherwise -ngl is a no-op.
needs_cuda = not any(bin_dir.glob("**/libggml-cuda.so")) or not any(bin_dir.glob("**/libcudart.so.12"))
if server is None or needs_cuda:
    releases = json.loads(urllib.request.urlopen(
        "https://api.github.com/repos/ggml-org/llama.cpp/releases?per_page=8", timeout=60).read())
    for release in releases:
        names = [a["name"] for a in release.get("assets", [])]
        for flavour in ("cuda-12.8-x64", "cuda-13.5-x64"):
            wanted = [n for n in names if f"-bin-ubuntu-{flavour}.tar.gz" in n
                      and (n.startswith("llama-") or n.startswith("cudart-"))]
            if not any(n.startswith("llama-") for n in wanted):
                continue
            for name in wanted:
                asset = next(a for a in release["assets"] if a["name"] == name)
                path = bin_dir / name
                log("fetch", name, asset["size"] // 1_000_000, "MB")
                urllib.request.urlretrieve(asset["browser_download_url"], path)
                with tarfile.open(path) as archive:
                    archive.extractall(bin_dir)
                path.unlink()
            server = next(iter(bin_dir.glob("**/llama-server")), None)
            if server:
                break
        if server:
            break
if not server:
    raise SystemExit("no llama-server")
server.chmod(0o755)
log("server", server)

stop_old("server")
stop_old("tunnel")

env = os.environ.copy()
libs = []
for path, _dirs, files in os.walk(bin_dir):
    if any(f.endswith(".so") or ".so." in f for f in files):
        libs.append(path)
libs.append(str(server.parent))
env["LD_LIBRARY_PATH"] = ":".join(dict.fromkeys(libs)) + (
    ":" + env["LD_LIBRARY_PATH"] if env.get("LD_LIBRARY_PATH") else "")
# llama.cpp loads its CUDA backend dynamically. --list-devices finds it from the executable
# directory, but the server only does so reliably when the backend search path is explicit.
# GGML_BACKEND_PATH is one directory, not a path list.
env["GGML_BACKEND_PATH"] = str(server.parent)

# Fail loudly instead of silently running a 27B model on the CPU. llama.cpp loads its CUDA
# backend dynamically; a missing libcudart/libcublas makes --list-devices empty and `-ngl 99`
# has no effect. The model is unusable at that speed, so this is a startup error, not a warning.
devices = subprocess.run([str(server), "--list-devices"], capture_output=True, text=True, env=env)
log("devices", devices.stdout.strip(), devices.stderr.strip())
if "CUDA" not in devices.stdout:
    raise SystemExit(f"llama.cpp has no CUDA device: {devices.stdout.strip()} {devices.stderr.strip()}")

ngl = 99
ctx = 4096
PORT = 8010
cmd = [str(server), "-m", str(gguf), "--host", "127.0.0.1", "--port", str(PORT),
       "-ngl", str(ngl), "-c", str(ctx), "--jinja", "--metrics", "--alias", MODEL_ID]
# A 16 GB T4 cannot hold Q4_K_M (16.8 GB): llama.cpp silently leaves layers on the CPU and
# prompt processing drops to ~0.25 tok/s. This public IQ2_M file is 10.62 GB, so every layer
# fits and the card answers at interactive speed. Keep the context at 4096: 8192 needs more
# VRAM than the card has after weights and CUDA buffers.
cmd += ["--parallel", "1", "-t", "4", "-dev", "CUDA0", "--fit", "off",
        "--chat-template-kwargs", '{"enable_thinking": false}']
log("starting", " ".join(cmd))
server_proc = subprocess.Popen(cmd, stdout=LOG, stderr=subprocess.STDOUT, env=env, start_new_session=True)
(ROOT / "server.pid").write_text(str(server_proc.pid))
deadline = time.time() + 900
while time.time() < deadline:
    if server_proc.poll() is not None:
        raise SystemExit(f"llama-server exited {server_proc.returncode}; see {ROOT / 'serve.log'}")
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/v1/models", timeout=5) as response:
            if response.status == 200:
                break
    except Exception:
        time.sleep(4)
else:
    raise SystemExit("server not ready")
if server_proc.poll() is not None:
    raise SystemExit(f"llama-server exited {server_proc.returncode}; see {ROOT / 'serve.log'}")
log("server ready")

def read_url(proc, pattern, deadline):
    import select
    url = None
    while time.time() < deadline:
        ready, _, _ = select.select([proc.stdout], [], [], 1.0)
        if not ready:
            if proc.poll() is not None:
                break
            continue
        line = proc.stdout.readline()
        if not line:
            break
        LOG.write(line)
        LOG.flush()
        match = re.search(pattern, line)
        if match:
            url = match.group(0)
            break
    return url

# Quick tunnels are rate-limited (HTTP 429) and have no uptime guarantee. Try them first,
# then fall back to localhost.run's SSH forward, which needs no account and no installed client.
url = None
cloudflared = ROOT / "cloudflared"
try:
    if not cloudflared.exists():
        urllib.request.urlretrieve(
            "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64",
            cloudflared,
        )
        cloudflared.chmod(0o755)
    tunnel = subprocess.Popen(
        [str(cloudflared), "tunnel", "--url", f"http://127.0.0.1:{PORT}", "--no-autoupdate"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True,
    )
    (ROOT / "tunnel.pid").write_text(str(tunnel.pid))
    url = read_url(tunnel, r"https://[a-z0-9-]+\.trycloudflare\.com", time.time() + 45)
    if not url:
        tunnel.terminate()
except Exception as exc:
    log("cloudflared failed", type(exc).__name__)

if not url:
    ssh = subprocess.Popen(
        ["ssh", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
         "-o", "ServerAliveInterval=30", "-o", "ExitOnForwardFailure=yes",
         "-R", f"80:localhost:{PORT}", "nokey@localhost.run"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True,
    )
    (ROOT / "tunnel.pid").write_text(str(ssh.pid))
    url = read_url(ssh, r"https://[a-zA-Z0-9.-]+\.lhr\.life", time.time() + 90)
if not url:
    raise SystemExit("no tunnel URL")

log_lines = (ROOT / "serve.log").read_text(errors="replace").splitlines()
offload = [line.strip() for line in log_lines if "offload" in line.lower()][-8:]
status = {"url": url, "model": MODEL_ID, "gpu": gpu, "vram_gb": vram, "ngl": ngl,
          "ctx": ctx, "pid": server_proc.pid, "started": int(time.time()),
          "devices": devices.stdout.strip()[:500], "offload": offload,
          "log_tail": log_lines[-30:]}
(ROOT / "status.json").write_text(json.dumps(status))
log("BLACKTHORN_URL=" + url)
log("BLACKTHORN_STATUS=" + json.dumps(status))
