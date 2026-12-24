"""Every kind of DNS question gets an answer, and none of them leaves by anything but Tor.

Seen live: a script that checked the mail servers of 36 addresses reported "DNS error" for all of them,
because Tor's DNSPort answers "not implemented" to an MX question. Names resolved the whole time.
"""

from __future__ import annotations

import asyncio
import importlib.util
import re
import ssl
import struct
import subprocess
from pathlib import Path

import pytest

ASSET = Path(__file__).resolve().parents[1] / "computer_assets" / "privacy"
spec = importlib.util.spec_from_file_location("dns_relay", ASSET / "dns_relay.py")
relay_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(relay_module)

A, NS, PTR, MX, TXT, AAAA, AXFR = 1, 2, 12, 15, 16, 28, 252


def question(name: str, qtype: int, ident: bytes = b"\x12\x34", opt: bytes = b"") -> bytes:
    labels = b"".join(bytes([len(part)]) + part.encode() for part in name.split("."))
    return (ident + struct.pack("!HHHHH", 0x0100, 1, 0, 0, 1 if opt else 0) + labels + b"\0"
            + struct.pack("!HH", qtype, 1) + opt)


def edns(size: int = 1232, data: bytes = b"") -> bytes:
    return b"\0" + struct.pack("!HHIH", 41, size, 0, len(data)) + data


def reply(message: bytes, records: int = 1, code: int = 0, ttl: int = 60, size: int = 4) -> bytes:
    query = relay_module.Query(message)
    record = b"\xc0\x0c" + struct.pack("!HHIH", query.qtype, 1, ttl, size) + b"x" * size
    return (message[:2] + struct.pack("!HHHHH", 0x8180 | code, 1, records, 0, 0) + query.question + record * records)


class Network:
    """A Tor with a DNSPort and a SOCKS port, and a TLS resolver behind the SOCKS port."""

    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.dns_questions, self.dialled, self.asked, self.connections = [], [], [], 0
        self.answer = reply                 # what the public resolver says
        self.silent: set = set()            # resolvers that accept and never answer
        self.names = ("resolver.test",)

    async def __aenter__(self):
        key, cert = self.tmp / "k.pem", self.tmp / "c.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out",
                        str(cert), "-days", "2", "-subj", "/CN=resolver.test", "-addext",
                        "subjectAltName=DNS:resolver.test"], check=True, capture_output=True)
        server_side = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_side.load_cert_chain(cert, key)
        loop, network = asyncio.get_running_loop(), self

        class DnsPort(asyncio.DatagramProtocol):
            def connection_made(self, transport):
                self.transport = transport

            def datagram_received(self, data, addr):
                network.dns_questions.append(data)
                self.transport.sendto(reply(data), addr)

        self.dns, _ = await loop.create_datagram_endpoint(DnsPort, local_addr=("127.0.0.1", 0))
        self.resolver = await asyncio.start_server(self._resolve, "127.0.0.1", 0, ssl=server_side)
        self.socks = await asyncio.start_server(self._socks, "127.0.0.1", 0)
        self.context = ssl.create_default_context(cafile=str(cert))
        return self

    async def __aexit__(self, *_exc):
        self.dns.close()
        self.resolver.close()
        self.socks.close()

    async def _resolve(self, reader, writer):
        self.connections += 1
        try:
            while True:
                size = struct.unpack("!H", await reader.readexactly(2))[0]
                message = await reader.readexactly(size)
                self.asked.append(message)
                answer = self.answer(message)
                writer.write(struct.pack("!H", len(answer)) + answer)
                await writer.drain()
        except (OSError, asyncio.IncompleteReadError):
            writer.close()

    async def _socks(self, reader, writer):
        try:
            await reader.readexactly(3)
            writer.write(b"\x05\x00")
            head = await reader.readexactly(5)
            host = (await reader.readexactly(head[4])).decode()
            port = struct.unpack("!H", await reader.readexactly(2))[0]
            self.dialled.append((host, port))
            if host in self.silent:
                await asyncio.sleep(30)
            up_reader, up_writer = await asyncio.open_connection(
                "127.0.0.1", self.resolver.sockets[0].getsockname()[1])
            writer.write(b"\x05\x00\x00\x01" + b"\0" * 6)

            async def pipe(source, sink):
                while data := await source.read(4096):
                    sink.write(data)
                    await sink.drain()
                sink.close()

            await asyncio.gather(pipe(reader, up_writer), pipe(up_reader, writer))
        except (OSError, asyncio.IncompleteReadError, asyncio.CancelledError):
            writer.close()

    def relay(self, *resolvers, name="resolver.test"):
        entries = [(address, name) for address in (resolvers or ("9.9.9.9",))]
        return relay_module.Relay(self.dns.get_extra_info("sockname")[1], relay_module.Resolvers(
            self.socks.sockets[0].getsockname()[1], entries, self.context))


@pytest.fixture
def network(tmp_path):
    return Network(tmp_path)


async def test_addresses_still_go_to_tor_and_the_rest_goes_over_tls_through_tor(network):
    async with network:
        relay = network.relay()
        for qtype in (A, AAAA, PTR):
            _, answer = await relay.answer(question("mit.edu", qtype))
            assert answer[3] & 15 == 0
        assert len(network.dns_questions) == 3 and not network.dialled
        for qtype in (MX, TXT, NS, 5, 6, 33, 65, 257):
            _, answer = await relay.answer(question("mit.edu", qtype))
            assert answer[:2] == b"\x12\x34" and answer[3] & 15 == 0 and answer[6:8] == b"\0\1"
        assert len(network.dns_questions) == 3, "Tor's port cannot answer these, so it is not asked"
        assert set(network.dialled) == {("9.9.9.9", 853)}
        assert network.connections == 1, "a run of lookups shares one connection"


async def test_the_resolver_must_prove_who_it_is(network):
    """A Tor exit can answer in the resolver's place; without its certificate that is not an answer."""
    async with network:
        relay = network.relay(name="dns.quad9.net")
        _, answer = await relay.answer(question("mit.edu", MX))
        assert answer[3] & 15 == relay_module.SERVFAIL and not network.asked


async def test_nothing_is_sent_when_tor_is_down(network, monkeypatch):
    async with network:
        relay = network.relay("9.9.9.9", "1.1.1.1")
        network.socks.close()
        opened = []
        real = asyncio.open_connection

        async def watched(host, port, *args, **kwargs):
            opened.append(host)
            return await real(host, port, *args, **kwargs)

        monkeypatch.setattr(asyncio, "open_connection", watched)
        _, answer = await relay.answer(question("mit.edu", MX))
        assert answer[3] & 15 == relay_module.SERVFAIL and answer[:2] == b"\x12\x34"
        assert set(opened) == {"127.0.0.1"}, "the only thing it ever connects to is this machine"


async def test_a_silent_resolver_is_joined_by_the_next_one(network, monkeypatch):
    monkeypatch.setattr(relay_module, "HEDGE_AFTER_S", 0.1)
    async with network:
        network.silent = {"9.9.9.9"}
        _, answer = await network.relay("9.9.9.9", "1.1.1.1").answer(question("mit.edu", MX))
        assert answer[3] & 15 == 0
        assert [host for host, _ in network.dialled] == ["9.9.9.9", "1.1.1.1"]


async def test_a_failing_resolver_is_not_the_last_word_and_a_broken_zone_is(network):
    async with network:
        answers = iter([2, 0])
        network.answer = lambda message: reply(message, code=next(answers))
        _, answer = await network.relay("9.9.9.9", "1.1.1.1").answer(question("mit.edu", MX))
        assert answer[3] & 15 == 0
        network.answer = lambda message: reply(message, records=0, code=2)
        _, answer = await network.relay("9.9.9.9", "1.1.1.1").answer(question("broken.example", MX))
        assert answer[3] & 15 == 2


async def test_private_names_and_onions_are_never_asked_in_public(network):
    async with network:
        relay = network.relay()
        for name in ("x.onion", "printer.local", "db.internal", "kube.svc.cluster.local", "hostname"):
            _, answer = await relay.answer(question(name, TXT))
            assert answer[3] & 15 == relay_module.NXDOMAIN
        assert not network.dialled


async def test_what_the_client_adds_to_a_question_stays_here(network):
    """A cookie or a client subnet would let the resolver tell one client from another."""
    async with network:
        cookie = struct.pack("!HH", 10, 8) + b"COOKIE!!"
        await network.relay().answer(question("mit.edu", MX, b"\xaa\xbb", edns(data=cookie)))
        assert b"COOKIE!!" not in network.asked[0] and network.asked[0][:2] != b"\xaa\xbb"
        assert relay_module.Query(network.asked[0]).edns


async def test_an_answer_too_large_for_udp_is_marked_so_the_client_uses_tcp(network):
    async with network:
        network.answer = lambda message: reply(message, records=8, size=200)
        query, answer = await network.relay().answer(question("google.com", TXT))
        short = query.fit(answer)
        assert len(short) <= 512 and short[2] & 0x02 and short[6:8] == b"\0\0"
        query, answer = await network.relay().answer(question("google.com", TXT, opt=edns(4096)))
        assert query.fit(answer) == answer


async def test_the_same_question_is_asked_once_and_kept(network):
    async with network:
        relay = network.relay()
        both = await asyncio.gather(relay.answer(question("mit.edu", MX, b"\0\1")),
                                    relay.answer(question("MIT.edu", MX, b"\0\2")))
        assert [answer[:2] for _, answer in both] == [b"\0\1", b"\0\2"]
        await relay.answer(question("mit.edu", MX, b"\0\3"))
        assert len(network.asked) == 1


async def test_nonsense_gets_an_error_and_never_an_exception(network):
    async with network:
        relay = network.relay()
        for data in (b"", b"\0" * 5, b"\0" * 12, question("mit.edu", MX)[:-3], b"\0\1\1\0\0\1" + b"\0" * 6 + b"\xff" * 40,
                     question("mit.edu", MX)[:2] + b"\x81\x80" + question("mit.edu", MX)[4:]):
            _, answer = await relay.answer(data)
            assert answer == b"" or answer[3] & 15 == relay_module.FORMERR
        _, answer = await relay.answer(question("mit.edu", AXFR))
        assert answer[3] & 15 == relay_module.NOTIMP and not network.dialled


async def test_the_running_relay_answers_on_both_transports_and_passes_its_own_check(network, unused_tcp_port_factory):
    async with network:
        port = unused_tcp_port_factory()
        process = await asyncio.create_subprocess_exec(
            "python3", str(ASSET / "dns_relay.py"), "serve", "--listen", f"127.0.0.1:{port}",
            "--tor-dns", str(network.dns.get_extra_info("sockname")[1]), "--socks", "1",
            stdout=asyncio.subprocess.DEVNULL)
        try:
            for _ in range(50):
                if await asyncio.to_thread(relay_module.check, port, 0.5):
                    break
                await asyncio.sleep(0.1)
            assert await asyncio.to_thread(relay_module.check, port)
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            message = question("mit.edu", A)
            writer.write(struct.pack("!H", len(message)) + message)
            size = struct.unpack("!H", await asyncio.wait_for(reader.readexactly(2), 5))[0]
            assert (await reader.readexactly(size))[3] & 15 == 0
            writer.close()
        finally:
            process.terminate()
            await process.wait()
        assert not await asyncio.to_thread(relay_module.check, port, 0.3)


def test_it_only_listens_to_this_machine():
    done = subprocess.run(["python3", str(ASSET / "dns_relay.py"), "serve", "--listen", "0.0.0.0:5354"],
                          capture_output=True, text=True, timeout=20)
    assert done.returncode == 2 and "loopback" in done.stderr


# ------------------------------------------------------------------ how the layer uses it
SCRIPT = (ASSET / "privacy.sh").read_text()


def shell(body: str, *functions: str) -> str:
    """Run functions of privacy.sh against a fake ``nft``."""
    code = "\n".join(re.search(rf"^{name}\(\) \{{.*?(?:^\}}|\}}$)", SCRIPT, re.S | re.M).group(0) for name in functions)
    done = subprocess.run(["bash", "-c", f"TOR_DNS_PORT=5353 DNS_RELAY_PORT=5354\nlog() {{ echo \"LOG $*\"; }}\n"
                           f"as_root() {{ \"$@\"; }}\n{code}\n{body}"], capture_output=True, text=True, timeout=20)
    return done.stdout + done.stderr


RULES = r"""table inet blackthorn {
	chain dnsnat { # handle 1
		type nat hook output priority dstnat; policy accept;
		udp dport 53 redirect to :%s # handle 4
		tcp dport 53 redirect to :%s # handle 5
		meta skuid != 0 ip daddr != { 10.0.0.0/8, 127.0.0.0/8 } tcp dport != 53 redirect to :9041 # handle 7
	}
}"""


def point(now: int, relay_up: bool) -> str:
    return shell(f"""port_up() {{ {'true' if relay_up else 'false'}; }}
nft() {{ if [ "$1" = -a ]; then cat <<'R'
{RULES % (now, now)}
R
else sed 's/^/NFT /'; fi; }}
dns_point""", "dns_front", "dns_point")


def test_lookups_move_to_the_relay_and_back_without_removing_the_kill_switch():
    moved = point(5353, relay_up=True)
    assert "NFT replace rule inet blackthorn dnsnat handle 4 udp dport 53 redirect to :5354" in moved
    assert "NFT replace rule inet blackthorn dnsnat handle 5 tcp dport 53 redirect to :5354" in moved
    assert "handle 7" not in moved and "delete" not in moved and "flush" not in moved
    back = point(5354, relay_up=False)
    assert back.count("redirect to :5353") == 2
    assert point(5354, relay_up=True).strip() == "" and point(5353, relay_up=False).strip() == ""


def test_the_layer_starts_watches_and_ships_the_relay():
    apply = SCRIPT[SCRIPT.index("\napply() {"):]
    assert apply.index("start_tor ||") < apply.index("start_dns_relay ||") < apply.index("apply_kill ||")
    heal = re.search(r"^heal\(\) \{.*?^\}", SCRIPT, re.S | re.M).group(0)
    assert "start_dns_relay" in heal and "dns_point" in heal
    manager = (ASSET.parents[1] / "privacy.py").read_text()
    assert manager.count('"dns_relay.py"') == 2, "shipped, and a new version restarts the layer"
