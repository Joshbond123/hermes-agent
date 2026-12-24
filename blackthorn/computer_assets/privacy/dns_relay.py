#!/usr/bin/env python3
"""Answer every kind of DNS question on this machine without leaving the privacy layer.

Tor's DNSPort answers A, AAAA and PTR over UDP, and nothing else: an MX, TXT, NS, SOA, SRV or CAA
question comes back NOTIMP, and DNS over TCP is refused. A program that checks mail servers or a
domain's records therefore reported "DNS error" for every domain while names resolved normally.

  A, AAAA, PTR      go to Tor's DNSPort, exactly as before
  everything else   goes to a public resolver over TLS, dialled through Tor's SOCKS port

There is no third path. The resolver sees a Tor exit, the Tor exit sees TLS, and when Tor is down the
answer is SERVFAIL. Nothing here opens a connection to anything but the loopback interface.

Standard library only.
"""
import argparse
import asyncio
import os
import ssl
import struct
import sys
import time

TOR_TYPES = frozenset({1, 12, 28})          # A, PTR, AAAA: what Tor's DNSPort can answer
ZONE_TRANSFERS = frozenset({251, 252})      # IXFR, AXFR: not something a recursive resolver does
OPT = 41
NOERROR, FORMERR, SERVFAIL, NXDOMAIN, NOTIMP = 0, 1, 2, 3, 4
# Names that must never be asked in public: RFC 7686 for .onion, and names that only mean something
# on a private network, where the question itself would describe this machine.
PRIVATE_SUFFIXES = ("onion", "local", "localhost", "internal", "lan", "home.arpa", "cluster.local")
# (address, name in the certificate). Dialled by address, so finding a resolver needs no lookup. The
# first keeps no query log; the others are asked only when it is slow or silent.
RESOLVERS = (("9.9.9.9", "dns.quad9.net"), ("1.1.1.1", "one.one.one.one"), ("8.8.8.8", "dns.google"))
DOT_PORT = 853
HEDGE_AFTER_S = 1.5      # a slow circuit gets company instead of the whole deadline
ANSWER_WITHIN_S = 12.0
TOR_WITHIN_S = 10.0
IDLE_KEEP_S = 20.0       # one Tor circuit serves a run of lookups instead of one handshake each
CACHE_MAX = 512
CACHE_TTL_MAX_S = 300
CACHE_NEGATIVE_S = 30
MAX_INFLIGHT = 256


def log(text: str) -> None:
    print(f"[{time.strftime('%H:%M:%S', time.gmtime())}] {text}", flush=True)


class BadQuery(ValueError):
    """Not a question this relay can read."""


def skip_name(data: bytes, pos: int, pointers: bool = True) -> int:
    """The offset just after the name at ``pos``. A question has nothing earlier to point back to."""
    while True:
        if pos >= len(data):
            raise BadQuery("name runs past the message")
        length = data[pos]
        if length == 0:
            return pos + 1
        if length & 0xC0 == 0xC0 and pointers:
            return pos + 2
        if length & 0xC0:
            raise BadQuery("unknown label type")
        pos += 1 + length


class Query:
    """One question: what is asked, and what the client can receive."""

    def __init__(self, data: bytes) -> None:
        if len(data) < 12:
            raise BadQuery("shorter than a header")
        self.raw = data
        self.ident = data[:2]
        flags, questions, answers, authority, extra = struct.unpack("!HHHHH", data[2:12])
        if flags & 0x8000 or questions != 1:
            raise BadQuery("not a single question")
        self.opcode = (flags >> 11) & 15
        self.recursion = bool(flags & 0x0100)
        self.checking_disabled = bool(flags & 0x0010)
        end = skip_name(data, 12, pointers=False)
        if end + 4 > len(data):
            raise BadQuery("question is cut short")
        self.name = data[12:end]
        self.qtype, self.qclass = struct.unpack("!HH", data[end:end + 4])
        self.question = data[12:end + 4]
        self.edns, self.dnssec, self.udp_size = False, False, 512
        pos = end + 4
        for index in range(answers + authority + extra):
            pos = skip_name(data, pos)
            if pos + 10 > len(data):
                raise BadQuery("record is cut short")
            rtype, rclass, ttl, size = struct.unpack("!HHIH", data[pos:pos + 10])
            if rtype == OPT and index >= answers + authority:
                self.edns, self.udp_size = True, max(512, min(4096, rclass))
                self.dnssec = bool(ttl & 0x8000)
            pos += 10 + size

    @property
    def labels(self) -> list:
        out, pos = [], 0
        while pos < len(self.name) and self.name[pos]:
            size = self.name[pos]
            out.append(self.name[pos + 1:pos + 1 + size].decode("latin-1").lower())
            pos += 1 + size
        return out

    @property
    def is_private(self) -> bool:
        labels = self.labels
        if len(labels) == 1:
            return True                      # a bare host name, not a public domain
        name = ".".join(labels)
        return any(name == suffix or name.endswith("." + suffix) for suffix in PRIVATE_SUFFIXES)

    @property
    def key(self) -> tuple:
        return (self.name.lower(), self.qtype, self.qclass, self.edns, self.dnssec, self.checking_disabled)

    def upstream(self) -> bytes:
        """The question alone. Options the client added (cookies, a subnet) would tell clients apart."""
        flags = 0x0100 | (0x0010 if self.checking_disabled else 0)
        message = os.urandom(2) + struct.pack("!HHHHH", flags, 1, 0, 0, 1 if self.edns else 0) + self.question
        if self.edns:
            message += b"\0" + struct.pack("!HHIH", OPT, 4096, 0x8000 if self.dnssec else 0, 0)
        return message

    def error(self, code: int) -> bytes:
        flags = 0x8080 | (self.opcode << 11) | (0x0100 if self.recursion else 0) | code
        return self.ident + struct.pack("!HHHHH", flags, 1, 0, 0, 0) + self.question

    def fit(self, answer: bytes) -> bytes:
        """What fits the client's UDP buffer; a larger answer says "ask again over TCP"."""
        if len(answer) <= self.udp_size:
            return answer
        flags = struct.unpack("!H", answer[2:4])[0] | 0x0200
        return answer[:2] + struct.pack("!HHHHH", flags, 1, 0, 0, 0) + self.question


def answer_ttl(answer: bytes) -> int:
    """How long this answer may be reused: the shortest record, bounded."""
    code = answer[3] & 15
    if code == NXDOMAIN:
        return CACHE_NEGATIVE_S
    if code != NOERROR:
        return 0
    questions, answers = struct.unpack("!HH", answer[4:8])
    pos = 12
    for _ in range(questions):
        pos = skip_name(answer, pos) + 4
    lowest = CACHE_TTL_MAX_S if answers else CACHE_NEGATIVE_S
    for _ in range(answers):
        pos = skip_name(answer, pos)
        if pos + 10 > len(answer):
            return 0
        _, _, ttl, size = struct.unpack("!HHIH", answer[pos:pos + 10])
        lowest = min(lowest, ttl)
        pos += 10 + size
    return lowest


class Resolvers:
    """Public resolvers over TLS, reached only through Tor."""

    def __init__(self, socks_port: int, resolvers=RESOLVERS, context: ssl.SSLContext | None = None) -> None:
        self.socks_port = socks_port
        self.resolvers = tuple(resolvers)
        self.context = context or ssl.create_default_context()
        self.idle: dict = {}

    async def _dial(self, address: str, name: str):
        """A TLS connection to ``address`` through Tor, checked against the resolver's own certificate."""
        reader, writer = await asyncio.open_connection("127.0.0.1", self.socks_port)
        try:
            writer.write(b"\x05\x01\x00")
            await writer.drain()
            if await reader.readexactly(2) != b"\x05\x00":
                raise ConnectionError("Tor refused the method")
            host = address.encode()
            writer.write(b"\x05\x01\x00\x03" + bytes([len(host)]) + host + struct.pack("!H", DOT_PORT))
            await writer.drain()
            head = await reader.readexactly(4)
            if head[1] != 0:
                raise ConnectionError(f"Tor could not reach {address} (reply {head[1]})")
            size = {1: 4, 4: 16}.get(head[3])
            if size is None:
                size = (await reader.readexactly(1))[0]
            await reader.readexactly(size + 2)
            await writer.start_tls(self.context, server_hostname=name)
        except BaseException:
            writer.close()
            raise
        return reader, writer

    def _take(self, address: str):
        """A connection an earlier lookup left open, if it is still usable."""
        pool = self.idle.get(address) or []
        while pool:
            reader, writer, since = pool.pop()
            if time.monotonic() - since < IDLE_KEEP_S and not reader.at_eof() and not writer.is_closing():
                return reader, writer
            writer.close()
        return None

    async def _exchange(self, connection, message: bytes) -> bytes:
        reader, writer = connection
        writer.write(struct.pack("!H", len(message)) + message)
        await writer.drain()
        size = struct.unpack("!H", await reader.readexactly(2))[0]
        answer = await reader.readexactly(size)
        if len(answer) < 12 or answer[:2] != message[:2]:
            raise ConnectionError("the resolver answered another question")
        return answer

    async def ask_one(self, address: str, name: str, message: bytes) -> bytes:
        kept = self._take(address)
        for connection in ([kept] if kept else []) + [None]:
            fresh = connection is None
            if fresh:
                connection = await self._dial(address, name)
            try:
                answer = await self._exchange(connection, message)
            except BaseException as exc:
                connection[1].close()
                # A kept connection can be closed by the other side between two lookups.
                if fresh or not isinstance(exc, (OSError, asyncio.IncompleteReadError)):
                    raise
                continue
            self.idle.setdefault(address, []).append((*connection, time.monotonic()))
            return answer
        raise ConnectionError("no connection")

    async def ask(self, message: bytes) -> bytes:
        """The first real answer. A resolver that is slow, silent or failing is joined by the next."""
        waiting = list(self.resolvers)
        running: set = set()
        fallback = b""
        deadline = time.monotonic() + ANSWER_WITHIN_S
        problems = []
        try:
            while waiting or running:
                if waiting:
                    address, name = waiting.pop(0)
                    running.add(asyncio.create_task(self.ask_one(address, name, message)))
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                done, running = await asyncio.wait(running, timeout=min(HEDGE_AFTER_S, left) if waiting else left,
                                                   return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    if task.exception() is not None:
                        problems.append(f"{type(task.exception()).__name__}: {task.exception()}")
                    elif task.result()[3] & 15 in (NOERROR, NXDOMAIN):
                        return task.result()
                    else:
                        fallback = task.result()
            if fallback:
                return fallback               # every resolver says this zone is broken: that is the answer
            raise ConnectionError("; ".join(problems[-3:]) or "no resolver answered in time")
        finally:
            for task in running:
                task.cancel()
            await asyncio.gather(*running, return_exceptions=True)

    def close(self) -> None:
        for pool in self.idle.values():
            for _, writer, _ in pool:
                writer.close()
        self.idle.clear()


class TorDns(asyncio.DatagramProtocol):
    """One question to Tor's DNSPort."""

    def __init__(self, message: bytes) -> None:
        self.message = message
        self.answer: asyncio.Future = asyncio.get_running_loop().create_future()

    def connection_made(self, transport) -> None:
        transport.sendto(self.message)

    def datagram_received(self, data: bytes, _addr) -> None:
        if not self.answer.done() and data[:2] == self.message[:2]:
            self.answer.set_result(data)

    def error_received(self, exc: Exception) -> None:
        if not self.answer.done():
            self.answer.set_exception(exc)


class Relay:
    def __init__(self, tor_dns_port: int, resolvers: Resolvers) -> None:
        self.tor_dns_port = tor_dns_port
        self.resolvers = resolvers
        self.cache: dict = {}
        self.asking: dict = {}
        self.inflight = 0
        self.last_problem = 0.0

    async def _from_tor(self, query: Query) -> bytes:
        transport, protocol = await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: TorDns(query.raw), remote_addr=("127.0.0.1", self.tor_dns_port))
        try:
            return await asyncio.wait_for(protocol.answer, TOR_WITHIN_S)
        finally:
            transport.close()

    async def _from_public(self, query: Query) -> bytes:
        """The answer without its first two bytes, which belong to whoever asked."""
        kept = self.cache.get(query.key)
        if kept and kept[0] > time.monotonic():
            return kept[1]
        # A client that repeats itself after two seconds joins the question already on its way.
        task = self.asking.get(query.key)
        if task is None:
            task = asyncio.create_task(self._ask_and_keep(query))
            self.asking[query.key] = task
            task.add_done_callback(lambda _done, key=query.key: self.asking.pop(key, None))
        return await asyncio.shield(task)

    async def _ask_and_keep(self, query: Query) -> bytes:
        answer = await self.resolvers.ask(query.upstream())
        body = answer[2:]
        ttl = answer_ttl(answer)
        if ttl > 0:
            while len(self.cache) >= CACHE_MAX:
                self.cache.pop(next(iter(self.cache)))
            self.cache[query.key] = (time.monotonic() + ttl, body)
        return body

    async def answer(self, data: bytes) -> tuple:
        """``(query, answer)``; the answer is empty when silence is the right reply."""
        try:
            query = Query(data)
        except (BadQuery, struct.error):
            # Whatever sent this gets a format error rather than a timeout.
            if len(data) < 12 or data[2] & 0x80:
                return None, b""
            return None, data[:2] + struct.pack("!HHHHH", 0x8080 | FORMERR, 0, 0, 0, 0)
        if query.opcode != 0 or query.qtype in ZONE_TRANSFERS:
            return query, query.error(NOTIMP)
        if self.inflight >= MAX_INFLIGHT:
            return query, query.error(SERVFAIL)
        self.inflight += 1
        try:
            if query.qtype in TOR_TYPES and query.qclass == 1:
                return query, await self._from_tor(query)
            if query.is_private:
                return query, query.error(NXDOMAIN)
            return query, query.ident + await self._from_public(query)
        except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, ssl.SSLError, BadQuery, struct.error) as exc:
            # The reason, never the name: what this machine looks up does not belong in a log file.
            if time.monotonic() - self.last_problem > 10:
                self.last_problem = time.monotonic()
                log(f"no answer for a type {query.qtype} question: {type(exc).__name__}: {str(exc)[:160]}")
            return query, query.error(SERVFAIL)
        finally:
            self.inflight -= 1


class UdpServer(asyncio.DatagramProtocol):
    def __init__(self, relay: Relay) -> None:
        self.relay = relay
        self.tasks: set = set()

    def connection_made(self, transport) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr) -> None:
        task = asyncio.create_task(self._serve(data, addr))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _serve(self, data: bytes, addr) -> None:
        query, answer = await self.relay.answer(data)
        if answer:
            self.transport.sendto(query.fit(answer) if query else answer, addr)


async def serve_tcp(relay: Relay, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            size = struct.unpack("!H", await asyncio.wait_for(reader.readexactly(2), 30))[0]
            _, answer = await relay.answer(await asyncio.wait_for(reader.readexactly(size), 10))
            if not answer:
                return
            writer.write(struct.pack("!H", len(answer)) + answer)
            await writer.drain()
    except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError):
        return
    finally:
        writer.close()


async def serve(host: str, port: int, tor_dns_port: int, socks_port: int) -> None:
    relay = Relay(tor_dns_port, Resolvers(socks_port))
    loop = asyncio.get_running_loop()
    # UDP first: the caller waits for the TCP port and then sends the whole machine's lookups here.
    await loop.create_datagram_endpoint(lambda: UdpServer(relay), local_addr=(host, port))
    server = await asyncio.start_server(lambda r, w: serve_tcp(relay, r, w), host, port)
    log(f"answering on {host}:{port}: A/AAAA/PTR by Tor's DNSPort {tor_dns_port}, the rest over TLS through Tor")
    async with server:
        await server.serve_forever()


def check(port: int, wait: float = 3.0) -> bool:
    """Does the relay answer? The name is private, so the question never leaves the machine."""
    import socket
    message = b"\xb7\x01" + struct.pack("!HHHHH", 0x0100, 1, 0, 0, 0) + b"\x05check\x05onion\0" + struct.pack("!HH", 16, 1)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(wait)
        try:
            sock.connect(("127.0.0.1", port))
            sock.send(message)
            answer = sock.recv(512)
        except OSError:
            return False
    return len(answer) >= 12 and answer[:2] == message[:2] and answer[3] & 15 == NXDOMAIN


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("serve")
    run.add_argument("--listen", default="127.0.0.1:5354")
    run.add_argument("--tor-dns", type=int, default=5353)
    run.add_argument("--socks", type=int, default=9050)
    probe = sub.add_parser("check")
    probe.add_argument("--port", type=int, default=5354)
    args = parser.parse_args()
    if args.command == "check":
        return 0 if check(args.port) else 1
    host, _, port = args.listen.rpartition(":")
    if host not in ("127.0.0.1", "::1"):
        print("dns_relay: refuses to listen on anything but loopback", file=sys.stderr)
        return 2
    try:
        asyncio.run(serve(host, int(port), args.tor_dns, args.socks))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
