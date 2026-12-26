"""Service scope parsing (pure) and container isolation (real Docker, skipped without the daemon or image)."""

import asyncio
import json
import os
import shutil
import socket
import socketserver
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
import uuid
from ipaddress import ip_address, ip_network
from pathlib import Path
from unittest import mock

from ctfsolve.play import box
from ctfsolve.play.box import BoxError, DockerBox, cleanup, parse_services
from ctfsolve.play.bus import Bus
from ctfsolve.play.config import PlayConfig
from ctfsolve.play.types import Chal, Service
from ctfsolve.play.worker import Tools

DNS = {
    "ctf.example": ["93.184.216.10", "2606:2800:220:1::10"],
    "alias-of-platform.example": ["93.184.216.10"], "svc-93-184-216-60": ["93.184.216.61"],
    "v6-of-platform.example": ["2606:2800:220:1::10", "93.184.216.77"],
    "pwn.example": ["93.184.216.50"],
    "web.example": ["93.184.216.51", "93.184.216.52"],
    "mixed.example": ["93.184.216.53", "10.0.0.5"],
    "meta.example": ["169.254.169.254"],
    "tail.example": ["100.103.1.2"],
    "six.example": ["2606:2800:220:1::99"],
    "localhost": ["127.0.0.1", "::1"],
    "lab.example": ["192.0.2.9", "10.9.9.9"],
}


def fake_dns(host, *_, **__):
    if host not in DNS:
        raise socket.gaierror("no such host")
    return [(None, None, None, "", (ip, 0)) for ip in DNS[host]]


class ParseServicesTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(box.socket, "getaddrinfo", fake_dns))

    def parse(self, conn="", desc="", platform="https://ctf.example/", lab=False):
        return parse_services(Chal("1", "x", connection_info=conn, description=desc), platform_url=platform, local_lab=lab)

    def test_two_addresses_never_share_a_name(self):
        """The ports of a name are all forwarded to one address."""
        ok, rejected = parse_services(Chal("1", "x", connection_info="nc 93.184.216.60 1001\nnc svc-93-184-216-60 1002"),
                                      platform_url="https://ctf.example")
        self.assertEqual([(x.ip, x.port) for x in ok], [("93.184.216.60", 1001)])
        self.assertIn("taken", rejected[0])

    def test_allowed_forms(self):
        for text, want in {
            "nc pwn.example 1337": ("pwn.example", 1337, "pwn.example", "93.184.216.50"),
            "`nc -v pwn.example 1337`.": ("pwn.example", 1337, "pwn.example", "93.184.216.50"),
            "ncat --ssl PWN.example. 1337": ("PWN.example.", 1337, "pwn.example", "93.184.216.50"),
            "connect to pwn.example:31337!": ("pwn.example", 31337, "pwn.example", "93.184.216.50"),
            "https://web.example/login?x=1": ("web.example", 443, "web.example", "93.184.216.51"),
            "[here](http://web.example:8080/)": ("web.example", 8080, "web.example", "93.184.216.51"),
            '<a href="http://web.example:81">go</a>': ("web.example", 81, "web.example", "93.184.216.51"),
            "nc <b>pwn.example</b> 5": ("pwn.example", 5, "pwn.example", "93.184.216.50"),
            "http://user:pw@web.example/": ("web.example", 80, "web.example", "93.184.216.51"),
            "nc 93.184.216.60 9001": ("93.184.216.60", 9001, "svc-93-184-216-60", "93.184.216.60"),
        }.items():
            for where in ("conn", "desc"):
                with self.subTest(text=text, where=where):
                    ok, bad = self.parse(**{where: text})
                    self.assertEqual([(s.host, s.port, s.alias, s.ip) for s in ok], [want])
                    self.assertEqual(bad, [])

    def test_several_ports_and_duplicates(self):
        ok, _ = self.parse("nc pwn.example 1\nnc pwn.example 2", "again: pwn.example:1 and http://web.example")
        self.assertEqual([(s.host, s.port) for s in ok], [("pwn.example", 1), ("pwn.example", 2), ("web.example", 80)])

    def test_only_connection_info_and_description_count(self):
        chal = Chal("1", "nc pwn.example 1", tags=["pwn.example:2"], hints=[{"content": "nc pwn.example 3"}],
                    description="Starts at 12:30. Note:5. See file.c:7")
        ok, _ = parse_services(chal, platform_url="https://ctf.example")
        self.assertEqual(ok, [])

    def test_private_and_disguised_addresses_are_rejected(self):
        for host in ("127.0.0.1", "localhost", "LOCALHOST", "2130706433", "0x7f000001", "0177.0.0.1", "127.1", "0.0.0.0", "0",
                     "10.1.2.3", "172.17.0.1", "192.168.0.7", "169.254.169.254", "168.63.129.16", "100.64.0.1",
                     "100.103.181.76", "224.0.0.1", "255.255.255.255", "[::1]", "[::]", "[::ffff:127.0.0.1]",
                     "[::ffff:7f00:1]", "[::127.0.0.1]", "[64:ff9b::a00:1]", "[2002:7f00:1::]", "[fe80::1]",
                     "[fd7a:115c:a1e0::1]", "[ff02::1]", "mixed.example", "meta.example", "tail.example",
                     "six.example", "missing.example"):
            for text in (f"nc {host} 80", f"http://{host}:80/", f"http://pwn.example@{host}:80/",
                         f"http://pwn.example:80@{host}:80"):
                with self.subTest(text=text):
                    ok, bad = self.parse(text)
                    self.assertEqual(ok, [])
                    self.assertEqual(len(bad), 1)

    def test_platform_is_always_rejected(self):
        for platform, hosts in {
            "https://ctf.example": ["ctf.example", "CTF.EXAMPLE.", "alias-of-platform.example", "v6-of-platform.example",
                                    "93.184.216.10", "1572395018", "0x5db8d80a", "[::ffff:93.184.216.10]",
                                    "[2606:2800:220:1::10]"],
            "http://93.184.216.10:8000": ["ctf.example", "alias-of-platform.example", "93.184.216.10", "1572395018"],
            "http://localhost:8000": ["localhost", "127.0.0.1", "127.8.8.8", "0.0.0.0", "[::1]", "2130706433"],
            "http://127.0.0.1:8000": ["localhost", "127.0.0.1", "127.1", "[::ffff:127.0.0.1]"],
            "http://10.9.9.9": ["lab.example", "10.9.9.9", "168364297"],
        }.items():
            for host in hosts:
                for lab in (False, True):
                    with self.subTest(platform=platform, host=host, lab=lab):
                        ok, bad = self.parse(f"nc {host} 31337", platform=platform, lab=lab)
                        self.assertEqual(ok, [])
                        self.assertIn("is the CTF platform", bad[0])

    def test_platform_on_this_machine_covers_its_other_addresses(self):
        with mock.patch.object(box, "_is_this_machine", lambda ip: str(ip) in ("127.0.0.1", "192.168.0.7")):
            for platform, host in (("http://localhost:8000", "192.168.0.7"), ("http://192.168.0.7:8000", "127.0.0.1")):
                ok, bad = self.parse(f"nc {host} 1", platform=platform, lab=True)
                self.assertEqual(ok, [])
                self.assertIn("is the CTF platform", bad[0])

    def test_this_machine_is_refused_whatever_the_platform_is(self):
        with mock.patch.object(box, "_is_this_machine", lambda ip: str(ip) == "93.184.216.50"):
            ok, bad = self.parse("nc pwn.example 1")
            self.assertEqual((ok, len(bad)), ([], 1))
            self.assertEqual(len(self.parse("nc pwn.example 1", lab=True)[0]), 1)

    def test_both_addresses_of_a_redirecting_platform_are_excluded(self):
        chal = Chal("1", "x", connection_info="nc pwn.example 1\nnc web.example 2\nnc 93.184.216.50 3")
        ok, _ = parse_services(chal, platform_url="https://ctf.example", also="https://pwn.example")
        self.assertEqual([s.host for s in ok], ["web.example"])

    def test_unresolvable_platform_fails_closed(self):
        self.assertEqual(self.parse("nc pwn.example 1", platform="https://gone.example")[0], [])

    def test_local_lab_admits_private_addresses_only(self):
        ok, bad = self.parse("nc 10.1.2.3 1\nnc localhost 2\nnc 100.64.0.1 3\nnc 169.254.169.254 4\nnc 224.0.0.1 5\n"
                             "nc 0.0.0.0 6", lab=True)
        self.assertEqual([(s.ip, s.alias) for s in ok], [("10.1.2.3", "svc-10-1-2-3"), ("127.0.0.1", "svc-localhost"),
                                                         ("100.64.0.1", "svc-100-64-0-1")])
        self.assertEqual(len(bad), 3)

    def test_other_rejections(self):
        for text in ("nc pwn.example 0", "nc pwn.example 70000", "gopher://pwn.example/"):
            ok, bad = self.parse(text)
            self.assertEqual((ok, len(bad)), ([], 1), text)
        self.assertEqual(self.parse("nc -u pwn.example 53")[0], [], "UDP is not forwarded")
        self.assertEqual(len(self.parse(" ".join(f"pwn.example:{p}" for p in range(1, 40)))[0]), box.MAX_SERVICES)

    def test_box_needs_checked_services_and_a_run_id(self):
        with self.assertRaises(ValueError):
            DockerBox("1", Path("/tmp/x"), [Service("a", 1, "a")], run_id="r")
        with self.assertRaises(ValueError):
            DockerBox("1", Path("/tmp/x"), [], run_id="")


def docker(*args: str, check: bool = True) -> str:
    p = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=60, env=box._env())
    if check and p.returncode:
        raise AssertionError(p.stderr)
    return p.stdout.strip()


def image_ok() -> bool:
    try:
        docker("image", "inspect", box.IMAGE)
        return True
    except (OSError, AssertionError, subprocess.TimeoutExpired):
        return False


class Listener(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Greets each connection, on every IPv4 and IPv6 address of this machine."""
    daemon_threads = True
    address_family = socket.AF_INET6

    def __init__(self, greeting: bytes):
        self.greeting = greeting
        super().__init__(("::", 0), None)
        self.port = self.server_address[1]
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()

    def finish_request(self, request, client_address):
        request.sendall(self.greeting)

    def handle_error(self, request, client_address):
        pass


PROBE = ("import socket,sys\ntry:\n s=socket.create_connection((sys.argv[1],int(sys.argv[2])),3); s.settimeout(3)"
         "\n print('GOT',s.recv(99).decode())\nexcept OSError as e: print('FAIL',e)")


def connect(host: str, port: int) -> str:
    p = subprocess.run(["python3", "-I", "-c", PROBE, host, str(port)], capture_output=True, text=True, timeout=30)
    return p.stdout


def host_addresses() -> dict[str, str]:
    """address (with %interface for link-local) -> interface"""
    out = {}
    for link in json.loads(subprocess.run(["ip", "-j", "addr"], capture_output=True, text=True, check=True).stdout):
        for a in link["addr_info"]:
            name = a["local"] + (f"%{link['ifname']}" if a["local"].startswith("fe80") else "")
            out[name] = link["ifname"]
    return out


@unittest.skipUnless(image_ok(), f"docker daemon or {box.IMAGE} image not available")
class DockerBoxTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.run_id = f"test-{uuid.uuid4().hex[:8]}"
        self.host = docker("network", "inspect", "bridge", "-f", "{{(index .IPAM.Config 0).Gateway}}")
        self.service = self.listen(b"service")

    def listen(self, greeting: bytes) -> Listener:
        srv = Listener(greeting)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv

    def box(self, chal="1", ports=(), category="misc", **kw) -> DockerBox:
        """Services are named svc.lab.example and live on this machine; the platform is elsewhere."""
        dns = lambda h, *_, **__: [(0, 0, 0, "", ({"svc.lab.example": self.host}.get(h, "93.184.216.10"), 0))]
        with mock.patch.object(box.socket, "getaddrinfo", dns):
            services, bad = parse_services(Chal(chal, "x", connection_info=" ".join(f"svc.lab.example:{p}" for p in ports)),
                                           platform_url="https://ctf.example", local_lab=True)
        self.assertEqual((len(services), bad), (len(ports), []))
        b = DockerBox(chal, self.tmp / chal, services, category, run_id=self.run_id, **kw)
        self.addAsyncCleanup(b.stop)
        return b

    async def probe(self, b: DockerBox, host: str, port: int) -> str:
        r = await b.exec(f'python3 -c "{PROBE}" {host} {port}'.replace("\\n", "\n"), 20)
        self.assertRegex(r.output, rb"^(GOT|FAIL)", "the probe itself must run")
        return r.output.decode()

    def forwarder_probe(self, b: DockerBox, host: str, port: int) -> str:
        return docker("exec", f"{b.name}-fwd0", "python3", "-I", "-c", PROBE, host, str(port))

    def address(self, container: str, network: str) -> str:
        return docker("inspect", container, "-f", f'{{{{(index .NetworkSettings.Networks "{network}").IPAddress}}}}')

    async def asyncSetUp(self):
        asyncio.get_running_loop().slow_callback_duration = 60   # the tests block the loop on purpose

    async def test_only_the_allowed_service_is_reachable(self):
        second, platform = self.listen(b"second"), self.listen(b"platform")
        a = self.box("a", [self.service.port, second.port])
        await a.start()
        self.assertEqual(await self.probe(a, "svc.lab.example", self.service.port), "GOT service\n")
        self.assertEqual(await self.probe(a, "SVC.lab.example", second.port), "GOT second\n")

        with self.subTest("the forwarder passes only the listed ports, although it could reach the platform"):
            self.assertEqual(self.forwarder_probe(a, self.host, platform.port), "GOT platform")
            self.assertIn("FAIL", await self.probe(a, "svc.lab.example", platform.port))

        with self.subTest("host"):
            subnet = ip_network(docker("network", "inspect", f"{a.name}-in", "-f", "{{(index .IPAM.Config 0).Subnet}}"))
            addrs = host_addresses()
            self.assertFalse([x for x in addrs if "%" not in x and ip_address(x) in subnet],
                             "the host must have no address on the solver's network")
            lan = [x for x, dev in addrs.items() if ":" not in x and not ip_address(x).is_loopback]
            outside = docker("network", "inspect", f"{a.name}-out", "-f", "{{(index .IPAM.Config 0).Gateway}}")
            self.assertIn(outside, lan)
            for addr in lan:
                self.assertEqual(self.forwarder_probe(a, addr, platform.port), "GOT platform", addr)
            for addr in addrs:
                self.assertEqual(connect(addr, platform.port), "GOT platform\n", addr)
                self.assertIn("FAIL", await self.probe(a, addr.split("%")[0] + ("%eth0" if "%" in addr else ""),
                                                       platform.port), addr)
            self.assertIn("FAIL", await self.probe(a, str(subnet[1]), platform.port))
            self.assertIn("FAIL", await self.probe(a, "host.docker.internal", platform.port))

        with self.subTest("no IPv6 and no default route"):
            r = await a.exec("grep -v ' lo$' /proc/net/if_inet6; awk 'NR>1 && $2==\"00000000\"' /proc/net/route")
            self.assertEqual(r.output, b"")

    async def test_internet_and_dns_are_not_reachable(self):
        a = self.box("a", [self.service.port])
        await a.start()
        self.assertEqual(await self.probe(a, "svc.lab.example", self.service.port), "GOT service\n")
        try:
            socket.create_connection(("1.1.1.1", 443), 5).close()
            real = socket.gethostbyname("example.com")
        except OSError:
            self.skipTest("this machine is offline, so the check would prove nothing")
        docker("exec", f"{a.name}-fwd0", "python3", "-c",
               "import socket; socket.create_connection(('1.1.1.1', 443), 5); socket.gethostbyname('example.com')")
        # Only connect(): a TLS server waits for the client, so waiting for a greeting would fail even when reachable.
        for host in ("1.1.1.1", real):
            r = await a.exec("python3 -c \"import socket; s = socket.socket(); s.settimeout(3); "
                             f"print('errno', s.connect_ex(('{host}', 443)))\"")
            self.assertRegex(r.output, rb"^errno [1-9]", host)
        r = await a.exec("getent ahosts example.com")
        self.assertEqual((r.exit_code, r.output), (2, b""), "2 = name not found")
        r = await a.exec("cat /etc/resolv.conf")
        self.assertNotIn(b".ts.net", r.output, "the host's search domain must not leak")

    async def test_disk_guard_stops_a_writer_but_not_a_cleanup(self):
        free = shutil.disk_usage(self.tmp).free
        a = self.box("a", min_free=free * 2)           # always "low", so only further growth matters
        await a.start()
        self.assertEqual((await a.exec("echo fine")).output, b"fine\n")
        r = await a.exec("while :; do head -c 30000000 /dev/urandom >> big; sync big; sleep 0.1; done", 40)
        self.assertIn(b"disk is almost full", r.output)
        self.assertFalse(r.timed_out)
        r = await a.exec("rm big; ls -A; echo gone")
        self.assertEqual((r.exit_code, r.output), (0, b"gone\n"))

    async def test_challenges_cannot_reach_each_other(self):
        a, b = self.box("a", [self.service.port]), self.box("b", [self.service.port])
        await asyncio.gather(a.start(), b.start())
        serve = ("import socket; s=socket.create_server(('',9000))\nwhile 1: c,_=s.accept(); c.sendall(b'peer'); c.close()")
        (b.work / "serve.py").write_text(serve)
        await b.exec("python3 serve.py >/dev/null 2>&1 & sleep 1")
        solver = self.address(b.name, f"{b.name}-in")
        fwd_in, fwd_out = (self.address(f"{b.name}-fwd0", f"{b.name}-{n}") for n in ("in", "out"))
        self.assertEqual(self.forwarder_probe(b, solver, 9000), "GOT peer")
        self.assertEqual(await self.probe(b, fwd_in, self.service.port), "GOT service\n")
        self.assertEqual(connect(fwd_out, self.service.port), "GOT service\n")
        for host, port in ((solver, 9000), (fwd_in, self.service.port), (fwd_out, self.service.port), (b.name, 9000)):
            self.assertIn("FAIL", await self.probe(a, host, port), host)

    async def test_tls_and_sni_pass_through(self):
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj",
                        "/CN=svc.lab.example", "-addext", "subjectAltName=DNS:svc.lab.example",
                        "-keyout", self.tmp / "key", "-out", self.tmp / "crt"], check=True, capture_output=True)
        ctx, seen = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER), []
        ctx.load_cert_chain(self.tmp / "crt", self.tmp / "key")
        ctx.sni_callback = lambda sock, name, c: seen.append(name)
        srv = self.listen(b"secure")

        def secure(req, addr):
            with ctx.wrap_socket(req, server_side=True) as s:
                s.sendall(b"secure")

        srv.finish_request = secure
        a = self.box("a", [srv.port])
        await a.start()
        (a.work / "crt").write_bytes((self.tmp / "crt").read_bytes())
        (a.work / "t.py").write_text(
            "import socket,ssl\nc=ssl.create_default_context(cafile='crt')\n"
            f"s=c.wrap_socket(socket.create_connection(('svc.lab.example',{srv.port}),5),server_hostname='svc.lab.example')\n"
            "print(s.recv(99))")
        r = await a.exec("python3 t.py")
        self.assertEqual((r.output, seen), (b"b'secure'\n", ["svc.lab.example"]))

    async def test_hardening(self):
        pwn, misc = self.box("p", [self.service.port], "Binary Exploitation"), self.box("m", [self.service.port], "crypto")
        await asyncio.gather(pwn.start(), misc.start())
        secrets = {"DOCKER_HOST", "ANTHROPIC_API_KEY", "CTFD_TOKEN"}
        for name in (pwn.name, misc.name, f"{pwn.name}-fwd0", f"{misc.name}-fwd0"):
            with self.subTest(name=name):
                info = json.loads(docker("inspect", name))[0]
                h, solver = info["HostConfig"], not name.endswith("fwd0")
                self.assertEqual(h["CapDrop"], ["ALL"])
                self.assertEqual([c.removeprefix("CAP_") for c in h["CapAdd"] or []],
                                 ["SYS_PTRACE"] if name == pwn.name else [])
                self.assertEqual(h["SecurityOpt"], ["no-new-privileges"], "default seccomp, nothing unconfined")
                self.assertTrue(h["ReadonlyRootfs"])
                self.assertFalse(h["Privileged"] or h["PortBindings"] or h["Devices"] or h["PidMode"])
                self.assertTrue(h["Memory"] and h["Memory"] == h["MemorySwap"] and h["NanoCpus"] and h["PidsLimit"])
                self.assertEqual(info["Config"]["User"], f"{os.getuid()}:{os.getgid()}" if solver else "65534:65534")
                binds = [(m["Source"], m["Destination"]) for m in info["Mounts"]]
                self.assertEqual(binds, [(str((pwn if name == pwn.name else misc).work), "/work")] if solver else [])
                self.assertFalse(secrets & {e.split("=")[0] for e in info["Config"]["Env"]})
                self.assertEqual(info["Config"]["Labels"][box.RUN_LABEL], self.run_id)
                self.assertEqual(len(info["NetworkSettings"]["Networks"]), 1 if solver else 2)
        self.assertEqual(docker("network", "inspect", f"{pwn.name}-in", "-f", "{{.Internal}}"), "true")

        caps = "grep -E 'CapBnd|NoNewPrivs|Seccomp:' /proc/self/status | tr -d '\\t\\n'"
        self.assertEqual((await pwn.exec(caps)).output, b"CapBnd:0000000000080000NoNewPrivs:1Seccomp:2")
        self.assertEqual((await misc.exec(caps)).output, b"CapBnd:0000000000000000NoNewPrivs:1Seccomp:2")
        self.assertIn(b"exited with 0", (await pwn.exec("strace -e trace=none true")).output)
        self.assertEqual((await misc.exec("ls /var/run/docker.sock /run/docker.sock 2>/dev/null")).output, b"")
        self.assertNotEqual((await misc.exec("touch /usr/x")).exit_code, 0)
        self.assertEqual((await misc.exec("touch f && touch /tmp/f")).exit_code, 0)
        self.assertEqual((misc.work / "f").stat().st_uid, os.getuid())

    async def test_cpu_limit_can_change_while_it_runs(self):
        b = self.box()
        await b.start()
        for asked, got in ((0.5, 0.5), (0.55, 0.5), (1.5, 1.5)):        # small changes are not worth a call
            await b.limit(asked)
            self.assertEqual(int(docker("inspect", b.name, "-f", "{{.HostConfig.NanoCpus}}")), got * 1e9)

    async def test_exec(self):
        b = self.box("a, b:c")                            # awkward challenge names end up in the mount path
        await b.start()
        r = await b.exec("echo out; echo err >&2; exit 3")
        self.assertEqual((r.exit_code, r.output, r.timed_out, r.truncated), (3, b"out\nerr\n", False, False))

        t0 = time.monotonic()
        rs = await asyncio.gather(*(b.exec(f"sleep 2; echo {i}") for i in range(6)))
        self.assertEqual([r.output for r in rs], [b"%d\n" % i for i in range(6)])
        self.assertLess(time.monotonic() - t0, 8, "commands must run in parallel")

        r = await b.exec("yes", 30)
        self.assertEqual((len(r.output), r.truncated, r.timed_out), (2_000_000, True, False))

        count = "pgrep -fc '^sleep 4242'"
        slow = asyncio.create_task(b.exec("echo partial; sleep 4242 & (sleep 4242 & sleep 4242); wait", 4))
        await asyncio.sleep(2)
        self.assertEqual((await b.exec(count)).output, b"3\n")
        r = await slow
        self.assertEqual((r.exit_code, r.output, r.timed_out), (124, b"partial\n", True))
        self.assertEqual((await b.exec(count)).output, b"0\n")

        t0 = time.monotonic()
        self.assertEqual((await b.exec("sleep 30 & echo now", 20)).output, b"now\n")
        self.assertLess(time.monotonic() - t0, 10, "a background process must not hold up the result")

        self.assertEqual((await b.exec("a\0b")).exit_code, 126)
        self.assertNotEqual((await b.exec("kill -9 -1; sleep 9")).exit_code, 0)
        self.assertEqual((await b.exec("echo alive")).output, b"alive\n")
        await b.exec("for i in 1 2 3; do (sleep 0.2 &); done")
        await asyncio.sleep(1)
        self.assertEqual((await b.exec("ps -eo stat= | grep -c ^Z")).output, b"0\n", "orphans must be reaped")

    async def test_view_an_image(self):
        b = self.box("a")
        await b.start()
        await b.exec("python3 -c \"from PIL import Image; Image.new('RGBA', (3000, 1500), (255, 0, 0, 255)).save('a b.png')\"; "
                     "echo no > text.png")
        tools = Tools(Chal("a", "x"), b, mock.Mock(runs=lambda cid: []), None, Bus(), PlayConfig(), self.tmp, 1, "")
        jpeg = await tools("view", {"path": "a b.png"})
        self.assertIsInstance(jpeg, bytes)
        self.assertEqual((jpeg[:3], len(jpeg) < 100_000), (b"\xff\xd8\xff", True))
        for path in ("text.png", "missing.png", "/etc/shadow", "$(id)", "--help"):
            self.assertTrue((await tools("view", {"path": path})).startswith("cannot show it"), path)
        tools.end("cap")
        self.assertIn("STAGE OVER", await tools("view", {"path": "a b.png"}))

    async def test_toolset(self):
        b = self.box("a")
        await b.start()
        r = await b.exec("python3 -c 'import pwn, Crypto.Cipher.AES, z3, sympy, gmpy2, requests, scapy.all, PIL, numpy, cv2, "
                         "scipy.signal, websocket, pyzbar.pyzbar, pytesseract, ecdsa, qrcode' "
                         "&& which file strings exiftool binwalk checksec zsteg steghide stegseek gdb r2 ltrace strace gcc "
                         "make foremost fls tshark john unzip 7z xz zip qpdf pdftotext tesseract ffmpeg sox openssl curl "
                         "ncat nc socat jq rg upx node php java jadx apktool | wc -l", 120)
        self.assertEqual(r.output.strip().splitlines()[-1], b"40", r.output)

    async def test_stop_after_crash_and_cleanup_scope(self):
        other = f"other-{self.run_id}"
        self.addCleanup(docker, "rm", "-f", other, f"{other}-plain", check=False)
        docker("run", "-d", "--name", other, "--label", f"{box.RUN_LABEL}={other}", "--network", "none", box.IMAGE,
               "sleep", "300")
        docker("run", "-d", "--name", f"{other}-plain", "--network", "none", box.IMAGE, "sleep", "300")

        def count():                                      # other runs may be active, so look only at our own label
            flt = ("-q", "--filter", f"label={box.RUN_LABEL}={self.run_id}")
            return len(docker("ps", "-a", *flt).split()), len(docker("network", "ls", *flt).split())

        a, b = self.box("a", [self.service.port]), self.box("b", [self.service.port])
        await a.start()
        await b.start()
        self.assertEqual(count(), (4, 4))

        await self.box("a").stop()                        # a new process that knows only the ids
        self.assertEqual((await b.exec("echo up")).output, b"up\n")
        with self.assertRaises(BoxError):
            await a.exec("true")
        await a.stop()
        await a.stop()

        await self.box("b", [self.service.port]).start()  # replaces the crashed one
        self.assertEqual(count(), (2, 2))
        await cleanup(self.run_id)
        await cleanup(self.run_id)
        self.assertEqual(count(), (0, 0))
        for name in (other, f"{other}-plain"):
            self.assertEqual(docker("inspect", name, "-f", "{{.State.Running}}"), "true")

    async def test_cancelled_start_leaves_nothing(self):
        a = self.box("a", [self.service.port])
        task = asyncio.create_task(a.start())
        while not docker("network", "ls", "-q", "--filter", f"label={box.RUN_LABEL}={self.run_id}"):
            await asyncio.sleep(0.02)
        self.assertFalse(task.done())
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(docker("ps", "-aq", "--filter", f"label={box.RUN_LABEL}={self.run_id}"), "")
        self.assertEqual(docker("network", "ls", "-q", "--filter", f"label={box.RUN_LABEL}={self.run_id}"), "")


if __name__ == "__main__":
    unittest.main()
