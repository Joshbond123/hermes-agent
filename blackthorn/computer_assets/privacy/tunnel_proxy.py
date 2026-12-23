#!/usr/bin/env python3
"""Carry the agent runtime's own TLS connections through the tunnel.

The platform's runtime process starts before this layer exists and opens TLS connections to its
controller without using the proxy. They are the only connections a regular user makes unproxied,
so the firewall sends them here (see apply_kill in privacy.sh) and this process relays each one to
the tunnel's SOCKS port. Nothing is decrypted or altered: the bytes pass through unchanged, so the
name in the handshake now travels inside the tunnel instead of leaving the machine in the clear.

  serve    run the relay (started by privacy.sh)
  reroute  close the runtime's already-open direct TLS connections so it opens them again through
           the redirect (run as root by privacy.sh, right after the rules are installed)

Standard library only.
"""
import argparse
import asyncio
import ipaddress
import socket
import struct
import subprocess
import sys

# Linux: the destination a connection had before the firewall redirected it.
SO_ORIGINAL_DST = 80
SOCKS_VERSION = 5
TLS_PORT = 443
# A tunnel that never answers must not hold the program's connection open for ever.
CONNECT_TIMEOUT = 45.0
HALF_CLOSED_IDLE = 120.0


def is_private(ip: str) -> bool:
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return address.is_private or address.is_loopback or address.is_link_local


def socks5_greeting() -> bytes:
    """Version 5, one authentication method: none."""
    return bytes([SOCKS_VERSION, 1, 0])


def socks5_connect_request(ip: str, port: int) -> bytes:
    """CONNECT to an IPv4 address, so the tunnel's resolver is not needed for it."""
    return bytes([SOCKS_VERSION, 1, 0, 1]) + socket.inet_aton(ip) + struct.pack("!H", port)


async def socks5_connect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, ip: str,
                         port: int) -> None:
    """The SOCKS5 handshake on an open connection to the tunnel's proxy."""
    writer.write(socks5_greeting())
    await writer.drain()
    reply = await reader.readexactly(2)
    if reply != bytes([SOCKS_VERSION, 0]):
        raise ConnectionError(f"tunnel proxy refused the no-auth method: {reply.hex()}")
    writer.write(socks5_connect_request(ip, port))
    await writer.drain()
    head = await reader.readexactly(4)
    if head[0] != SOCKS_VERSION:
        raise ConnectionError(f"tunnel proxy answered with version {head[0]}")
    if head[1] != 0:
        raise ConnectionError(f"tunnel proxy could not reach {ip}:{port} (reply {head[1]})")
    # The bound address follows the reply; its length depends on the address type used.
    if head[3] == 1:
        await reader.readexactly(6)
    elif head[3] == 4:
        await reader.readexactly(18)
    elif head[3] == 3:
        await reader.readexactly((await reader.readexactly(1))[0] + 2)
    else:
        raise ConnectionError(f"tunnel proxy sent an unknown address type {head[3]}")


def direct_tls_sockets(proc_net_tcp: str) -> list:
    """Established connections to a public address on port 443 that belong to a regular user.

    Read from /proc/net/tcp. Root's connections are left alone: the leak check's own direct
    probe runs as root and must keep measuring the firewall rather than the relay.
    """
    found = []
    for line in proc_net_tcp.splitlines()[1:]:
        fields = line.split()
        if len(fields) < 8 or fields[3] != "01":  # 01 = ESTABLISHED
            continue
        remote_hex, _, remote_port = fields[2].partition(":")
        port = int(remote_port, 16)
        uid = int(fields[7])
        if port != TLS_PORT or uid == 0:
            continue
        # The kernel prints the address as a little-endian word.
        ip = socket.inet_ntoa(struct.pack("<I", int(remote_hex, 16)))
        if not is_private(ip):
            found.append((ip, port, uid))
    return found


def reroute() -> int:
    """Close the runtime's direct TLS connections; the firewall routes the new ones."""
    with open("/proc/net/tcp", encoding="ascii") as handle:
        found = direct_tls_sockets(handle.read())
    closed = 0
    for ip in sorted({ip for ip, _, _ in found}):
        result = subprocess.run(["ss", "-K", "dst", ip, "dport", "=", f":{TLS_PORT}"],
                                capture_output=True, text=True)
        if result.returncode == 0:
            closed += sum(1 for ip2, _, _ in found if ip2 == ip)
        else:
            print(f"could not close sockets to {ip}: {result.stderr.strip()[:120]}", file=sys.stderr)
    print('{"closed": %d}' % closed)
    return closed


def original_destination(sock: socket.socket) -> tuple:
    """Where a redirected connection was going before the firewall sent it here."""
    raw = sock.getsockopt(socket.SOL_IP, SO_ORIGINAL_DST, 16)
    return socket.inet_ntoa(raw[4:8]), struct.unpack("!H", raw[2:4])[0]


async def relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                socks: tuple, listen: tuple) -> None:
    """One redirected connection: read where it was going and carry it through the tunnel."""
    try:
        ip, port = original_destination(writer.get_extra_info("socket"))
    except OSError:
        # Not a redirected connection (a liveness check that connected to this port itself).
        writer.close()
        return
    if (ip, port) == listen:
        writer.close()  # the layer's own liveness check; nothing to carry
        return
    upstream_writer = None
    try:
        upstream_reader, upstream_writer = await asyncio.wait_for(
            asyncio.open_connection(*socks), CONNECT_TIMEOUT)
        await asyncio.wait_for(socks5_connect(upstream_reader, upstream_writer, ip, port),
                               CONNECT_TIMEOUT)
    except Exception as exc:  # noqa: BLE001 - reported, the client sees a closed connection
        if upstream_writer is not None:
            upstream_writer.close()
        print(f"{ip}:{port} not carried: {type(exc).__name__}: {str(exc)[:120]}", file=sys.stderr,
              flush=True)
        writer.close()
        return

    async def pump(source: asyncio.StreamReader, target: asyncio.StreamWriter) -> None:
        try:
            while True:
                data = await source.read(65536)
                if not data:
                    break
                target.write(data)
                await target.drain()
        except Exception:  # noqa: BLE001 - a closed side ends the transfer
            pass
        # The end of one direction is passed on as exactly that. Closing the whole connection here cut
        # off answers to clients that finish sending before they finish reading.
        try:
            if target.can_write_eof():
                target.write_eof()
        except Exception:  # noqa: BLE001 - already gone
            pass

    print(f"carried {ip}:{port}", file=sys.stderr, flush=True)
    sending = asyncio.ensure_future(pump(reader, upstream_writer))
    await pump(upstream_reader, writer)
    # The answer is complete. A client that keeps its side open after that has nothing left to say.
    await asyncio.wait({sending}, timeout=HALF_CLOSED_IDLE)
    sending.cancel()
    for side in (writer, upstream_writer):
        try:
            side.close()
        except Exception:  # noqa: BLE001
            pass


def _split(value: str) -> tuple:
    host, _, port = value.rpartition(":")
    return host, int(port)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve")
    serve.add_argument("--listen", default="127.0.0.1:25346")
    serve.add_argument("--socks", default="127.0.0.1:25344")
    commands.add_parser("reroute")
    args = parser.parse_args()

    if args.command == "reroute":
        return 0 if reroute() >= 0 else 1

    async def run() -> None:
        listen, socks = _split(args.listen), _split(args.socks)

        async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await relay(reader, writer, socks, listen)

        server = await asyncio.start_server(handler, listen[0], listen[1])
        print(f"carrying connections to {args.socks}", file=sys.stderr, flush=True)
        async with server:
            await server.serve_forever()

    asyncio.run(run())
    return 0


if __name__ == "__main__":
    sys.exit(main())
