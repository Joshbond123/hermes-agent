#!/usr/bin/env python3
"""Controlled timing-correlation experiment. Both observation points are owned.

Topology (three namespaces, two veth pairs, nothing leaves the machine):

    btA (client)  --veth-->  btM (relay)  --veth-->  btC (destination)

The relay records the arrival time of every packet it receives (ingress observation
point). The destination records the arrival time of every packet it receives (egress
observation point). Both are ours, so no third-party traffic is ever observed.

Two conditions, identical topology:

  passthrough  the relay forwards immediately, so the egress pattern mirrors ingress
  batched      the relay releases at most one packet per fixed tick and emits a
               padding packet when idle, so egress is a constant-rate cover stream

The point of the experiment is not that the relay is Tor. It is to measure, on this
machine, how much of a sender's timing pattern survives a shaping relay -- and to
show the difference between "forwarded" and "constant rate" as a number.

Usage:  sudo python3 timing_probe.py [--events 60] [--seed 7]
"""

import argparse
import json
import os
import random
import subprocess
import sys
import tempfile
import time

CLIENT, RELAY, DEST = "btA", "btM", "btC"
CLIENT_IP, RELAY_IN_IP, RELAY_OUT_IP, DEST_IP = "10.210.0.1", "10.210.0.2", "10.211.0.2", "10.211.0.3"
PORT = 9999


def sh(cmd, check=False):
    return subprocess.run(cmd, shell=True, capture_output=True, text=True, check=check)


def setup_netns():
    for ns in (CLIENT, RELAY, DEST):
        sh(f"ip netns del {ns}")
    for ns in (CLIENT, RELAY, DEST):
        r = sh(f"ip netns add {ns}")
        if r.returncode:
            raise SystemExit(f"cannot create netns {ns}: {r.stderr.strip()}")
    for cmd in (
        "ip link add va type veth peer name vam",
        f"ip link set va netns {CLIENT}",
        f"ip link set vam netns {RELAY}",
        "ip link add vm type veth peer name vmc",
        f"ip link set vm netns {RELAY}",
        f"ip link set vmc netns {DEST}",
        f"ip -n {CLIENT} addr add {CLIENT_IP}/24 dev va",
        f"ip -n {CLIENT} link set va up",
        f"ip -n {CLIENT} link set lo up",
        f"ip -n {RELAY} addr add {RELAY_IN_IP}/24 dev vam",
        f"ip -n {RELAY} link set vam up",
        f"ip -n {RELAY} addr add {RELAY_OUT_IP}/24 dev vm",
        f"ip -n {RELAY} link set vm up",
        f"ip -n {RELAY} link set lo up",
        f"ip -n {DEST} addr add {DEST_IP}/24 dev vmc",
        f"ip -n {DEST} link set vmc up",
        f"ip -n {DEST} link set lo up",
    ):
        r = sh(cmd)
        if r.returncode:
            raise SystemExit(f"setup failed: {cmd}: {r.stderr.strip()}")


def teardown_netns():
    for ns in (CLIENT, RELAY, DEST):
        sh(f"ip netns del {ns}")


SERVER_SRC = r"""
import json, socket, sys, time
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.bind(("0.0.0.0", %(port)d))
s.settimeout(6.0)
out = []
end = time.time() + %(window)f
while time.time() < end:
    try:
        d, _ = s.recvfrom(2048)
    except socket.timeout:
        break
    out.append([time.monotonic_ns(), len(d)])
json.dump(out, open("%(path)s", "w"))
"""

RELAY_SRC = r"""
import json, socket, sys, time
mode = "%(mode)s"
tick = %(tick)f
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.bind(("%(rin)s", %(port)d))
s.settimeout(0.002)
out_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
ingress = []
queue = []
next_tick = time.monotonic()
end = time.time() + %(window)f
while time.time() < end:
    try:
        d, _ = s.recvfrom(2048)
        ingress.append(time.monotonic_ns())
        if mode == "passthrough":
            out_sock.sendto(d, ("%(dip)s", %(port)d))
        else:
            queue.append(d)
    except socket.timeout:
        pass
    if mode == "batched" and time.monotonic() >= next_tick:
        payload = queue.pop(0) if queue else b"\\x00"
        out_sock.sendto(payload, ("%(dip)s", %(port)d))
        next_tick += tick
json.dump(ingress, open("%(path)s", "w"))
"""

CLIENT_SRC = r"""
import json, random, socket, sys, time
random.seed(%(seed)d)
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.connect(("%(rip)s", %(port)d))
sent = []
for i in range(%(events)d):
    burst = random.choice([1, 1, 2, 3])
    for j in range(burst):
        s.send(b"x" * random.randint(40, 1200))
        sent.append(time.monotonic_ns())
        time.sleep(random.uniform(0.004, 0.02))
    time.sleep(random.uniform(0.05, 0.25))
json.dump(sent, open("%(path)s", "w"))
"""


def pearson(a, b):
    n = min(len(a), len(b))
    if n < 3:
        return 0.0
    a, b = a[:n], b[:n]
    ma, mb = sum(a) / n, sum(b) / n
    num = sum((x - ma) * (y - mb) for x, y in zip(a, b))
    da = sum((x - ma) ** 2 for x in a) ** 0.5
    db = sum((y - mb) ** 2 for y in b) ** 0.5
    return 0.0 if da == 0 or db == 0 else num / (da * db)


def binned(times_ns, start_ns, end_ns, width_ns):
    n = max(1, int((end_ns - start_ns) / width_ns))
    series = [0] * n
    for t in times_ns:
        i = int((t - start_ns) / width_ns)
        if 0 <= i < n:
            series[i] += 1
    return series


def xcorr_peak(ingress_ns, egress_ns, width_ns=20_000_000, max_lag=100):
    if not ingress_ns or not egress_ns:
        return 0.0, 0
    start = min(min(ingress_ns), min(egress_ns))
    end = max(max(ingress_ns), max(egress_ns)) + width_ns * 2
    a = binned(ingress_ns, start, end, width_ns)
    b = binned(egress_ns, start, end, width_ns)
    best, best_lag = 0.0, 0
    for lag in range(-max_lag, max_lag + 1):
        if lag >= 0:
            x, y = a, b[lag:]
        else:
            x, y = a[-lag:], b
        c = pearson(x, y)
        if c > best:
            best, best_lag = c, lag
    return round(best, 3), best_lag


def run_condition(mode, events, seed, tick=0.04, window=8.0):
    tmp = tempfile.mkdtemp(prefix=f"bt-{mode}-")
    files = {k: os.path.join(tmp, f"{k}.json") for k in ("server", "relay", "client")}
    common = dict(port=PORT, window=window, rip=RELAY_IN_IP, dip=DEST_IP, rin=RELAY_IN_IP,
                  seed=seed, events=events, mode=mode, tick=tick)
    with open(os.path.join(tmp, "server.py"), "w") as f:
        f.write(SERVER_SRC % dict(port=PORT, window=window, path=files["server"]))
    with open(os.path.join(tmp, "relay.py"), "w") as f:
        f.write(RELAY_SRC % dict(common, path=files["relay"]))
    with open(os.path.join(tmp, "client.py"), "w") as f:
        f.write(CLIENT_SRC % dict(common, path=files["client"]))
    for p in files.values():
        if os.path.exists(p):
            os.unlink(p)

    logs = {k: open(os.path.join(tmp, f"{k}.log"), "w") for k in ("server", "relay", "client")}
    server = subprocess.Popen(["ip", "netns", "exec", DEST, sys.executable, os.path.join(tmp, "server.py")],
                              stdout=logs["server"], stderr=subprocess.STDOUT)
    time.sleep(0.6)
    relay = subprocess.Popen(["ip", "netns", "exec", RELAY, sys.executable, os.path.join(tmp, "relay.py")],
                             stdout=logs["relay"], stderr=subprocess.STDOUT)
    time.sleep(0.6)
    cli = subprocess.run(["ip", "netns", "exec", CLIENT, sys.executable, os.path.join(tmp, "client.py")],
                         check=False, timeout=window + 10, stdout=logs["client"], stderr=subprocess.STDOUT)
    server.wait(timeout=window + 10)
    relay.wait(timeout=window + 10)
    for f in logs.values():
        f.close()
    for k in ("server", "relay", "client"):
        txt = open(os.path.join(tmp, f"{k}.log")).read().strip()
        if txt:
            sys.stderr.write(f"[{k} rc={getattr(locals().get('cli'), 'returncode', '?')}] {txt[-400:]}\n")

    ingress = json.load(open(files["relay"]))
    egress = [t for t, _ in json.load(open(files["server"]))]
    client = json.load(open(files["client"]))
    peak, lag = xcorr_peak(ingress, egress)
    duration = (max(egress) - min(egress)) / 1e9 if egress else 0
    return {
        "condition": mode,
        "client_packets": len(client),
        "ingress_packets": len(ingress),
        "egress_packets": len(egress),
        "egress_pps": round(len(egress) / duration, 1) if duration else 0,
        "xcorr_peak": peak,
        "lag_bins_20ms": lag,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--events", type=int, default=60)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--tick-ms", type=float, default=40.0)
    ap.add_argument("--window", type=float, default=8.0)
    args = ap.parse_args()

    results = []
    try:
        setup_netns()
        results.append(run_condition("passthrough", args.events, args.seed, window=args.window))
        results.append(run_condition("batched", args.events, args.seed,
                                     tick=args.tick_ms / 1000.0, window=args.window))
    finally:
        teardown_netns()
    print(json.dumps({"results": results}, indent=2))


if __name__ == "__main__":
    main()
