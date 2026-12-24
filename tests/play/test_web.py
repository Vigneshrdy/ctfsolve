"""Web dashboard over real loopback HTTP with a fake controller. Set WEB_SHOTS=<dir> to also take browser screenshots."""

import asyncio
import json
import os
import re
import shutil
import socket
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import quote

from ctfsolve.play import web
from ctfsolve.play.bus import Bus
from ctfsolve.play.config import ConfigError, PlayConfig
from ctfsolve.play.db import DB
from ctfsolve.play.types import Chal, Status
from ctfsolve.play.web import WebDashboard

KEY = "correct horse battery staple"
EVIL = "</script><script>document.title='pwned'</script><img src=x onerror=alert(1)>"
FLAG = "flag{pl41n_t3xt}"
SPACED = "ACME{two words here}"
BARE = "hunter2hunter2"
PUBLIC = "https://play.example.org"

PUBLIC_ID = web.public_id


class Fake:
    def __init__(self, path):
        self.bus, self.db, self.cfg, self.started = Bus(), DB(path), PlayConfig(), time.time()
        self.platform = SimpleNamespace(base_url="https://play.example.com/x")
        self.calls, self.loops, self.is_paused, self.error, self.answer = [], [], False, None, "done"

    def paused(self):
        return self.is_paused

    async def _call(self, *call):
        self.calls.append(call)
        self.loops.append(asyncio.get_running_loop())
        if self.error:
            raise self.error
        return self.answer

    async def pause(self, on):
        self.is_paused = on
        await self._call("pause", on)
        return None

    async def skip(self, cid):
        return await self._call("skip", cid)

    async def retry(self, cid):
        return await self._call("retry", cid)

    async def hint(self, cid, text):
        return await self._call("hint", cid, text)


class Reply:
    def __init__(self, raw: bytes):
        head, _, self.body = raw.partition(b"\r\n\r\n")
        first, *lines = head.decode().split("\r\n")
        self.raw, self.code = raw, int(first.split()[1])
        self.headers = {k.lower(): v for k, v in (x.split(": ", 1) for x in lines)}

    def json(self):
        return json.loads(self.body)


class BindTest(unittest.TestCase):
    def make(self, bind, key=KEY, public=""):
        return WebDashboard(None, bind, key=key, public=public)

    def test_loopback_and_tailnet_only(self):
        for bind in ("127.0.0.1:0", "127.9.9.9:80", "[::1]:8080", "100.64.0.1:1", "100.127.255.254:1",
                     "[fd7a:115c:a1e0::5]:8080"):
            self.make(bind)
        for bind in ("0.0.0.0:1", "[::]:1", "192.168.1.5:1", "10.0.0.1:1", "100.128.0.1:1", "100.63.255.255:1",
                     "8.8.8.8:1", "[fd7b::1]:1", "[::ffff:0.0.0.0]:1", "[fe80::1]:1"):
            with self.subTest(bind):
                with self.assertRaises(ConfigError):
                    self.make(bind)
                self.make(bind, public=PUBLIC)

    def test_malformed(self):
        for bind in ("", "8080", ":8080", "localhost:80", "127.0.0.1", "127.0.0.1:x", "127.0.0.1:70000", "::1"):
            with self.subTest(bind), self.assertRaises(ConfigError):
                self.make(bind, public=PUBLIC)

    def test_key_rules(self):
        with self.assertRaises(ConfigError):
            self.make("127.0.0.1:0", key="")
        for bind in ("0.0.0.0:1", "127.0.0.1:0"):
            with self.assertRaises(ConfigError):
                self.make(bind, key="x" * 23, public=PUBLIC)
            self.make(bind, key="x" * 24, public=PUBLIC)
        for origin in ("http://play.example.org", "https://", "play.example.org", "https://a.example/x",
                       "https://u:p@a.example", "https://a.example:x", "https://a.example?q=1"):
            with self.subTest(origin), self.assertRaises(ConfigError):
                self.make("127.0.0.1:0", public=origin)

    def test_hosts(self):
        ok = self.make("100.64.0.1:8080")._host_ok
        for host in ("100.64.0.1:8080", "box.tail1234.ts.net:8080", "BOX.tail1234.ts.net"):
            self.assertTrue(ok(host), host)
        for host in ("", "100.64.0.1", "100.64.0.1:81", "localhost:8080", "evil.com:8080", "ts.net",
                     "a.ts.net.evil.com", "evilts.net:8080", "a.ts.net:8080@evil.com"):
            self.assertFalse(ok(host), host)
        self.assertTrue(self.make("[::1]:80")._host_ok("[::1]"))
        proxied = self.make("0.0.0.0:8080", public=PUBLIC + "/")._host_ok
        self.assertTrue(proxied("play.example.org") and proxied("Play.Example.org:443"))
        for host in ("203.0.113.9:8080", "evil.com", "play.example.org:8080", "0.0.0.0:8080"):
            self.assertFalse(proxied(host), host)


class WebTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        self.enterContext(mock.patch.object(web, "TICK", 0.05))
        self.enterContext(mock.patch.object(web, "public_id", lambda cid: cid))    # readable requests below
        self.ctl = Fake(Path(self.enterContext(tempfile.TemporaryDirectory())) / "s.sqlite")
        self.addCleanup(self.ctl.db.close)
        for c in (Chal("c1", "Baby web", "web", 100), Chal("c2", EVIL, "pwn", 200),
                  Chal("c3", "Spaces", "misc", 50, description="Flag format: ACME{...}")):
            self.ctl.db.put_chal(c)
        self.web = WebDashboard(self.ctl, "127.0.0.1:0", key=KEY)
        self.url = await self.web.start()
        self.addAsyncCleanup(self.web.stop)
        self.host = f"127.0.0.1:{self.web.port}"
        self.cookie = ""

    # helpers -----------------------------------------------------------------------

    async def raw(self, data: bytes) -> bytes:
        reader, writer = await asyncio.open_connection("127.0.0.1", self.web.port)
        try:
            writer.write(data)
            return await asyncio.wait_for(reader.read(), 10)
        finally:
            writer.close()

    def request(self, method, path, body=None, **headers) -> bytes:
        data = b"" if body is None else body if isinstance(body, bytes) else json.dumps(body).encode()
        base = {"Host": self.host}
        if self.cookie:
            base["Cookie"] = self.cookie
        if method == "POST":
            base |= {"Origin": f"http://{self.host}", "X-CTFSolve": "1", "Content-Length": str(len(data))}
        base |= {k.replace("_", "-"): v for k, v in headers.items()}
        lines = [f"{method} {path} HTTP/1.1", *(f"{k}: {v}" for k, v in base.items() if v is not None)]
        return "\r\n".join(lines).encode() + b"\r\n\r\n" + data

    async def call(self, method, path, body=None, **headers) -> Reply:
        return Reply(await self.raw(self.request(method, path, body, **headers)))

    async def login(self) -> Reply:
        r = await self.call("POST", "/login", {"key": KEY})
        self.assertEqual(r.code, 200, r.body)
        self.cookie = r.headers["set-cookie"].partition(";")[0]
        return r

    async def stream(self, since=0, cid="", sock=None):
        kw = {"sock": sock} if sock else {"host": "127.0.0.1", "port": self.web.port}
        reader, writer = await asyncio.open_connection(**kw)
        self.addCleanup(writer.close)
        writer.write(self.request("GET", f"/events?since={since}&chal={cid}"))
        return reader, writer

    async def event(self, reader, check=lambda d: True) -> dict:
        async with asyncio.timeout(5):
            while line := await reader.readline():
                if line.startswith(b"data: ") and check(d := json.loads(line[6:])):
                    return d
        self.fail("the stream ended")

    async def until(self, check):
        for _ in range(200):
            if check():
                return
            await asyncio.sleep(0.02)
        self.fail("condition not reached")

    # login -----------------------------------------------------------------------------

    async def test_login_sets_a_strict_cookie_and_never_shows_the_key(self):
        self.assertEqual(self.url, f"http://{self.host}/login")
        r = await self.login()
        for part in ("HttpOnly", "SameSite=Strict", "Path=/"):
            self.assertIn(part, r.headers["set-cookie"])
        self.assertNotIn(KEY.encode(), r.raw)
        self.assertEqual((await self.call("GET", "/api/state")).code, 200)

    async def test_missing_or_wrong_cookie(self):
        await self.login()
        good = self.cookie
        name = good.partition("=")[0]
        for cookie in (None, f"{name}=", f"{name}=wrong", good + "x", "other=" + good.partition("=")[2]):
            for method, path in (("GET", "/api/state"), ("GET", "/events"), ("POST", "/api/skip")):
                with self.subTest(cookie=cookie, path=path):
                    r = await self.call(method, path, {"chal": "c1"} if method == "POST" else None, Cookie=cookie)
                    self.assertEqual(r.code, 401)
        self.assertEqual(self.ctl.calls, [])
        with mock.patch.object(web.time, "time", return_value=time.time() + web.SESSION_SECONDS + 1):
            self.assertEqual((await self.call("GET", "/api/state")).code, 401)

    async def test_lockout_slows_guessing_and_ends(self):
        for key in ("wrong", None, 5):
            self.assertEqual((await self.call("POST", "/login", {"key": key})).code, 401)
        r = await self.call("POST", "/login", {"key": KEY})
        self.assertEqual(r.code, 429)
        self.assertGreaterEqual(int(r.headers["retry-after"]), 1)
        waits = []
        now = time.monotonic()
        for _ in range(12):
            now += 301
            with mock.patch.object(web.time, "monotonic", return_value=now):
                with self.assertRaises(web.HTTPError):
                    self.web._login("wrong", "127.0.0.1")
            waits.append(round(self.web._failures["127.0.0.1"][1] - now, 3))
        self.assertEqual(waits, sorted(waits))
        self.assertEqual(waits[-1], web.MAX_LOCK)
        self.web._login(KEY, "100.64.0.9")                    # other addresses are not affected
        with mock.patch.object(web.time, "monotonic", return_value=now + 301):
            self.web._login(KEY, "127.0.0.1")
        self.assertNotIn("127.0.0.1", self.web._failures)

    async def test_memory_for_failures_and_sessions_is_bounded(self):
        for i in range(1100):
            with self.assertRaises(web.HTTPError):
                self.web._login("wrong", f"10.0.{i // 256}.{i % 256}")
        self.assertLessEqual(len(self.web._failures), 1000)
        for _ in range(web.MAX_SESSIONS + 5):
            self.web._login(KEY, "127.0.0.1")
        self.assertEqual(len(self.web._sessions), web.MAX_SESSIONS)

    # request checks ------------------------------------------------------------------------

    async def test_csrf(self):
        await self.login()
        for headers in ({"Origin": None}, {"Origin": "null"}, {"Origin": "http://evil.com"},
                        {"Origin": "http://127.0.0.1:1"}, {"X_CTFSolve": None}):
            for path, body in (("/api/skip", {"chal": "c1"}), ("/login", {"key": KEY})):
                with self.subTest(headers=headers, path=path):
                    self.assertEqual((await self.call("POST", path, body, **headers)).code, 403)
        self.assertEqual((await self.call("GET", "/api/skip?chal=c1")).code, 405)
        self.assertEqual(self.ctl.calls, [])

    async def test_host_check(self):
        await self.login()
        for host in ("evil.com", f"evil.com:{self.web.port}", "127.0.0.1:1", "", None):
            for path in ("/", "/api/state"):
                with self.subTest(host=host, path=path):
                    self.assertEqual((await self.call("GET", path, Host=host)).code, 421)
        for host in ("box.tail12.ts.net", f"localhost:{self.web.port}"):
            r = await self.call("POST", "/api/retry", {"chal": "c1"}, Host=host, Origin=f"https://{host}")
            self.assertEqual(r.code, 200)

    async def test_size_time_and_syntax_limits(self):
        await self.login()
        big = self.request("POST", "/api/hint", Content_Length=str(web.MAX_BODY + 1))
        self.assertEqual(Reply(await self.raw(big)).code, 413)
        self.assertEqual((await self.call("GET", "/", X_Pad="a" * (web.MAX_HEADERS + 10))).code, 413)
        for req in (b"nonsense\r\n\r\n", b"GET / HTTP/1.1\r\nHost: a\r\nHost: b\r\n\r\n",
                    b"GET http://evil/ HTTP/1.1\r\n\r\n",
                    self.request("POST", "/login", Transfer_Encoding="chunked"),
                    self.request("POST", "/api/skip", b"[" * 5000), self.request("POST", "/api/skip", b"[]"),
                    self.request("POST", "/api/skip", rb'{"chal":"\ud800"}')):
            self.assertEqual(Reply(await self.raw(req)).code, 400, req[:60])
        with mock.patch.object(web, "READ_SECONDS", 0.1):
            self.assertEqual(await self.raw(b"GET / HTTP/1.1\r\nHost:"), b"")
            self.assertEqual(await self.raw(self.request("POST", "/login", Content_Length="50")), b"")
        self.assertEqual((await self.call("GET", "/../etc/passwd")).code, 404)

    async def test_connections_are_bounded(self):
        with mock.patch.object(web, "MAX_CONNECTIONS", 2):
            held = [await asyncio.open_connection("127.0.0.1", self.web.port) for _ in range(2)]
            await self.until(lambda: len(self.web._connections) == 2)
            with self.assertRaises((OSError, IndexError)):
                await self.call("GET", "/")
            for _, w in held:
                w.close()
            await self.until(lambda: not self.web._connections)
            self.assertEqual((await self.call("GET", "/")).code, 200)

    # content -----------------------------------------------------------------------------------

    async def test_a_candidate_is_hidden_from_the_moment_it_is_known(self):
        await self.login()
        db, bus = self.ctl.db, self.ctl.bus
        await self.call("GET", "/api/state?chal=c2")            # the list of candidates is read here
        with mock.patch.object(web, "SYNC", 1e9):
            self.web._dirty = False
            db.put_submission("c1", "flag{sw0rdfish_9}", "unproven")
            bus.emit("log", "c2", text="the other one says sw0rdfish_9 here")       # the submit event comes later
            body = str((await self.call("GET", "/api/state?chal=c2")).json())
        self.assertIn("the other one says", body)
        self.assertNotIn("sw0rdfish", body)

    async def test_works_without_the_linux_socket_option(self):
        with mock.patch.object(web.socket, "TCP_USER_TIMEOUT", 9999):
            self.assertEqual((await self.call("GET", "/login")).code, 200)
        with mock.patch.object(web, "socket", mock.Mock(spec=["IPPROTO_TCP"], IPPROTO_TCP=6)):
            self.assertEqual((await self.call("GET", "/login")).code, 200)

    async def test_snapshot(self):
        await self.login()
        db, bus = self.ctl.db, self.ctl.bus
        db.set("c1", status=Status.SOLVING, stage=2, note="tried sqlmap")
        db.set("c3", status=Status.SOLVED)
        for cid in ("c1", "c3"):
            db.add_usage(cid, 2, "claude", "some-model", turns=3, input=10, cache_write=20, cache_read=30, output=40,
                         cost=0.5)
        bus.emit("score", name="team", score=150, rank=4)
        bus.emit("chal", "c1", action="curl http://web/", turns=2)     # a racing session is behind
        bus.emit("run", "c1", cmd="id", exit_code=0, chars=9, preview="uid=0")
        bus.emit("log", "c1", text="looking at the login form")
        bus.emit("notice", level="warn", text="rate limited")
        d = (await self.call("GET", "/api/state?chal=c1")).json()
        self.assertEqual(d["head"], {"event": "play.example.com", "score": "150", "rank": "4", "solved": 1, "total": 3,
                                     "tokens": 200, "cost": 1.0, "budget": 25.0, "token_budget": 0, "paused": False,
                                     "download": ""})
        rows = {r["id"]: r for r in d["rows"]}
        self.assertEqual(len(rows), 3)
        for k, v in {"name": "Baby web", "status": "solving", "stage": 2, "model": "some-model", "turns": 3,
                     "tokens": 100, "note": "tried sqlmap", "action": "$ id"}.items():
            self.assertEqual(rows["c1"][k], v)
        self.assertNotIn("note", rows["c3"])
        self.assertEqual([e["x"] for e in d["log"]], ["$ id\nexit 0, 9 chars\nuid=0", "looking at the login form"])
        self.assertEqual([(e["x"], e["l"]) for e in d["feed"]], [("rate limited", "warn")])
        self.assertNotIn("log", (await self.call("GET", "/api/state?chal=nope")).json())

    async def test_no_flag_in_any_response(self):
        db, bus = self.ctl.db, self.ctl.bus
        db.set("c1", status=Status.NEEDS_YOU, reason=f"check {FLAG}", note=f"I found {FLAG} and {BARE}",
               brief=f"candidate {FLAG}")
        db.set("c3", note=f"it is {SPACED}")
        db.put_chal(Chal("c4", f"name {FLAG}", FLAG, 1))
        await self.login()
        reader, _ = await self.stream(0, "c1")
        for cid, flag in (("c1", FLAG), ("c1", BARE), ("c3", SPACED), ("c3", SPACED[:-5]), ("c1", FLAG[:-4]),
                          (None, FLAG)):
            hidden = flag[:3] + "\u200b" + flag[3:]
            for text in (flag, hidden, "x" * 290 + flag, "x" * 990 + flag, f"\x1b[1m{flag}\x1b[0m"):
                bus.emit("log", cid, text=text)
                if cid:
                    bus.emit("run", cid, cmd=f"echo '{text}'", exit_code=0, chars=1, preview=text)
                    bus.emit("chal", cid, action=text, reason=text, status="parked")
                bus.emit("notice", level="warn", text=text)
            bus.emit("submit", cid, status="wrong", masked="flag{***} (9 chars)")
        # known as a candidate only after it was printed, and it does not look like a flag
        db.put_submission("c1", BARE, "unproven")
        self.ctl.answer = f"sent {FLAG}"
        self.ctl.is_paused = True
        seen = [await self.call("GET", f"/api/state?chal={c}") for c in ("c1", "c3", "c4", "")]
        seen += [await self.call("POST", "/api/hint", {"chal": "c1", "text": FLAG}), await self.call("GET", "/")]
        event = await self.event(reader, lambda d: d.get("head", {}).get("paused"))
        for body in [r.body.decode() for r in seen[:-1]] + [json.dumps(event)]:
            for bad in ("pl41n", "hunter2", "two words", "two wor", "flag{"):
                self.assertNotIn(bad, body)
            self.assertIsNone(re.search(r"\w+\{[^{}\s]+\}", body.replace('":{', '": {')))
        self.assertIn(web.HIDDEN, seen[0].body.decode())
        self.assertNotIn(FLAG, seen[-1].body.decode())

    async def test_no_flag_of_another_challenge_and_no_platform_id(self):
        db, bus = self.ctl.db, self.ctl.bus
        with mock.patch.object(web, "public_id", PUBLIC_ID):
            db.put_chal(Chal(FLAG, "odd id", "web", 1))
            db.put_submission("c1", BARE, "unproven")
            db.set("c2", note=f"other said {BARE}", reason=BARE)
            bus.emit("chal", "c2", action=f"try {BARE}")
            bus.emit("log", "c2", text=f"maybe {BARE}")
            self.ctl.answer = f"sent {BARE}"
            await self.login()
            seen = [await self.call("GET", f"/api/state?chal={PUBLIC_ID(c)}") for c in ("c2", FLAG)]
            seen.append(await self.call("POST", "/api/skip", {"chal": PUBLIC_ID(FLAG)}))
            self.assertEqual([r.code for r in seen], [200] * 3)
            self.assertEqual(len(seen[0].json()["log"]), 1)
            for r in seen:
                self.assertNotIn("pl41n", r.body.decode())
                self.assertNotIn(BARE, r.body.decode())
        self.assertEqual(self.ctl.calls, [("skip", FLAG)])

    async def test_public_origin_behind_a_tls_proxy(self):
        dash = WebDashboard(self.ctl, "127.0.0.1:0", key=KEY, public=PUBLIC)
        self.assertEqual(await dash.start(), PUBLIC + "/login")
        self.addAsyncCleanup(dash.stop)
        with mock.patch.object(self, "web", dash):
            as_browser = {"Host": "play.example.org", "Origin": PUBLIC}
            r = await self.call("POST", "/login", {"key": KEY}, **as_browser)
            self.assertEqual(r.code, 200, r.body)
            self.assertIn("; Secure", r.headers["set-cookie"])
            self.cookie = r.headers["set-cookie"].partition(";")[0]
            self.assertEqual((await self.call("POST", "/api/skip", {"chal": "c1"}, **as_browser)).code, 200)
            for change, code in (({"Origin": "http://play.example.org"}, 403), ({"Origin": "https://evil.com"}, 403),
                                 ({"Host": f"127.0.0.1:{dash.port}"}, 421)):
                self.assertEqual((await self.call("POST", "/api/skip", {"chal": "c1"}, **as_browser | change)).code, code)
        self.assertEqual(self.ctl.calls, [("skip", "c1")])
        self.assertNotIn("Secure", (await self.login()).headers["set-cookie"])

    async def test_scrub_is_linear(self):
        scrub = web.Scrub(self.ctl.db, self.ctl.db.chal("c3"))
        for text in ("a" * 200_000, "a{" * 100_000, "ACME{" * 40_000, "a{b" * 60_000):
            began = time.perf_counter()
            scrub(text, 100_000)
            self.assertLess(time.perf_counter() - began, 1)

    async def test_hostile_text_stays_inert(self):
        await self.login()
        self.ctl.bus.emit("notice", level=EVIL, text=EVIL)
        self.ctl.bus.emit("log", "c2", text=EVIL)
        r = await self.call("GET", "/api/state?chal=c2")
        self.assertEqual((r.headers["content-type"], r.headers["x-content-type-options"]), ("application/json", "nosniff"))
        self.assertNotIn(b"<", r.body)
        self.assertEqual(next(x for x in r.json()["rows"] if x["id"] == "c2")["name"], EVIL)
        first, second = [await self.call("GET", p) for p in ("/", "/login")]
        page = first.body.decode()
        self.assertNotIn(EVIL, page)
        self.assertNotRegex(page, r"(?i)innerHTML|outerHTML|insertAdjacent|document\.write|eval\(|https?://|\son\w+=")
        csp = first.headers["content-security-policy"]
        nonce = re.search(r"script-src 'nonce-([\w-]+)'", csp)[1]
        self.assertEqual(page.count(f'nonce="{nonce}"'), 2)
        self.assertNotIn(nonce, second.headers["content-security-policy"])
        self.assertIn("default-src 'none'", csp)
        self.assertNotIn("unsafe", csp)

    # live updates --------------------------------------------------------------------------------

    async def test_stream_sends_only_what_changed(self):
        await self.login()
        seq = (await self.call("GET", "/api/state?chal=c1")).json()["seq"]
        reader, _ = await self.stream(seq, "c1")
        await self.until(lambda: self.web._streams)
        self.ctl.db.set("c1", status=Status.TRIAGE)
        for i in range(50):
            self.ctl.bus.emit("log", "c1", text=f"line {i}")
        self.ctl.bus.emit("log", "c2", text="elsewhere")
        self.ctl.bus.emit("chal", "c1", status="triage")
        d = await self.event(reader)
        self.assertEqual([r["id"] for r in d["rows"]], ["c1"])
        self.assertEqual([e["x"] for e in d["log"]], [f"line {i}" for i in range(50)])     # coalesced
        self.assertNotIn("head", d)
        self.ctl.is_paused = True
        self.ctl.bus.emit("notice", level="info", text="paused")
        d = await self.event(reader)
        self.assertTrue(d["head"]["paused"])
        self.assertEqual((d["rows"], d["log"]), ([], []))

    async def test_streams_are_bounded_and_freed(self):
        await self.login()
        with mock.patch.object(web, "MAX_STREAMS", 2):
            opened = [await self.stream() for _ in range(2)]
            await self.until(lambda: len(self.web._streams) == 2)
            self.assertEqual((await self.call("GET", "/events")).code, 503)
            opened[0][1].close()
            await self.until(lambda: len(self.web._streams) == 1)
            await self.event((await self.stream())[0])

    async def test_slow_client_is_dropped_and_blocks_nobody(self):
        await self.login()
        self.enterContext(mock.patch.object(web, "WRITE_SECONDS", 0.3))
        sock = socket.socket()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        sock.setblocking(False)
        await asyncio.get_running_loop().sock_connect(sock, ("127.0.0.1", self.web.port))
        self.addCleanup(sock.close)
        await asyncio.get_running_loop().sock_sendall(sock, self.request("GET", "/events?chal=c1"))    # never read
        await self.until(lambda: len(self.web._streams) == 1)
        fast, _ = await self.stream(0, "c1")
        await self.until(lambda: len(self.web._streams) == 2)
        slowest = 0.0
        for i in range(600):
            for j in range(20):
                began = time.perf_counter()
                self.ctl.bus.emit("log", "c1", text=f"{i} {j} " + "x y " * 240)
                slowest = max(slowest, time.perf_counter() - began)
            await self.event(fast, lambda d: d.get("log"))
            if len(self.web._streams) == 1:
                break
        self.assertEqual(len(self.web._streams), 1, "the slow client is still connected")
        self.assertLess(slowest, 0.05)
        self.assertLessEqual(len(self.web._logs["c1"]), web.LOG_LINES)
        self.ctl.bus.emit("log", "c1", text="still here")
        await self.event(fast, lambda d: any(e["x"] == "still here" for e in d.get("log", ())))

    async def test_stop_ends_streams_and_unsubscribes(self):
        await self.login()
        reader, _ = await self.stream()
        await self.event(reader)
        await asyncio.wait_for(self.web.stop(), 3)
        with self.assertRaises(ConnectionError):
            while await asyncio.wait_for(reader.read(1000), 3):
                pass
            raise ConnectionError("closed cleanly")
        self.assertEqual(self.ctl.bus._subs, [])
        with self.assertRaises(OSError):
            await self.call("GET", "/")

    # actions ------------------------------------------------------------------------------------------

    async def test_actions_run_on_the_controller_loop(self):
        await self.login()
        for path, body in (("hint", {"chal": "c1", "text": " look at /admin "}), ("retry", {"chal": "c1"}),
                           ("skip", {"chal": "c2"}), ("pause", {"on": True}), ("pause", {"on": False})):
            r = await self.call("POST", f"/api/{path}", body)
            self.assertEqual(r.code, 200, r.body)
            self.assertTrue(r.json()["message"])
        self.assertEqual(self.ctl.calls, [("hint", "c1", "look at /admin"), ("retry", "c1"), ("skip", "c2"),
                                          ("pause", True), ("pause", False)])
        self.assertEqual(set(self.ctl.loops), {asyncio.get_running_loop()})

    async def test_bad_actions(self):
        await self.login()
        for path, body, code in (("retry", {"chal": "nope"}, 404), ("skip", {}, 404), ("skip", {"chal": ["c1"]}, 404),
                                 ("hint", {"chal": "c1"}, 400), ("hint", {"chal": "c1", "text": "  "}, 400),
                                 ("hint", {"chal": "c1", "text": "x" * 1001}, 400), ("pause", {"on": "yes"}, 400),
                                 ("submit", {"chal": "c1", "flag": "x"}, 404), ("race", {"chal": "c1"}, 404),
                                 ("set_config", {}, 404)):
            with self.subTest(path=path, body=body):
                self.assertEqual((await self.call("POST", f"/api/{path}", body)).code, code)
        self.assertEqual(self.ctl.calls, [])
        self.ctl.error = RuntimeError(f"secret {FLAG}")
        with self.assertLogs(web.log, "ERROR") as logs:
            r = await self.call("POST", "/api/skip", {"chal": "c1"})
        self.assertEqual((r.code, r.json()["message"]), (500, "skip failed (RuntimeError)"))
        self.assertNotIn("secret", str(logs.output))

    async def test_action_survives_a_client_that_hangs_up(self):
        await self.login()
        go, finished = asyncio.Event(), []

        async def slow(cid):
            await go.wait()
            finished.append(cid)
            return "ok"
        self.ctl.retry = slow
        _, writer = await asyncio.open_connection("127.0.0.1", self.web.port)
        writer.write(self.request("POST", "/api/retry", {"chal": "c1"}))
        await self.until(lambda: self.web._actions)
        writer.transport.abort()
        with mock.patch.object(web, "ACTION_SECONDS", 0.05):
            self.assertEqual((await self.call("POST", "/api/retry", {"chal": "c2"})).code, 202)
            for _ in range(web.MAX_ACTIONS - 2):
                await self.call("POST", "/api/retry", {"chal": "c3"})
            self.assertEqual((await self.call("POST", "/api/retry", {"chal": "c3"})).code, 503)
        go.set()
        await self.until(lambda: len(finished) == web.MAX_ACTIONS)
        self.assertLessEqual({"c1", "c2"}, set(finished))

    async def test_stop_leaves_no_action_running(self):
        await self.login()
        ended = []

        async def slow(cid):
            try:
                await asyncio.sleep(3600)
            finally:
                ended.append(cid)
        self.ctl.retry = slow
        with mock.patch.object(web, "ACTION_SECONDS", 0.05), mock.patch.object(web, "STOP_SECONDS", 0.05):
            self.assertEqual((await self.call("POST", "/api/retry", {"chal": "c1"})).code, 202)
            await self.web.stop()
        self.assertEqual((ended, self.web._actions), (["c1"], set()))


@unittest.skipUnless(os.environ.get("WEB_SHOTS") and shutil.which("chromium"), "set WEB_SHOTS=<dir>; needs chromium")
class ShotTest(unittest.IsolatedAsyncioTestCase):
    async def chromium(self, profile, *args) -> bytes:
        p = await asyncio.create_subprocess_exec(
            "chromium", "--headless", "--disable-gpu", "--hide-scrollbars", f"--user-data-dir={profile}",
            "--timeout=4000", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, _ = await asyncio.wait_for(p.communicate(), 60)
        return out

    async def test_shots(self):
        shots = Path(os.environ["WEB_SHOTS"])
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
        ctl = Fake(tmp / "s.sqlite")
        self.addCleanup(ctl.db.close)
        states = list(Status)
        for i in range(14):
            cid, st = f"c{i}", states[i % len(states)]
            name = EVIL if i == 5 else ["Baby RSA", "Cookie jar", "Heap of trouble", "A rather long name " * 4][i % 4]
            ctl.db.put_chal(Chal(cid, name, ("web", "crypto", "pwn", "forensics")[i % 4], 50 * i + 50))
            ctl.db.set(cid, status=st, stage=i % 4, note="FACTS: port 80 runs nginx\nNEXT: try the /admin path",
                       reason="start this challenge's instance on the platform, then press r"
                       if st is Status.NEEDS_YOU else "turn cap 25" if st is Status.PARKED else "")
            if i % 3 == 0:
                ctl.db.add_usage(cid, 1, "claude", "claude-sonnet-5-6", turns=8, input=900, cache_write=20_000,
                                 cache_read=310_000, output=4200, cost=1.7)
        dash = WebDashboard(ctl, "127.0.0.1:0", key=KEY)
        url = await dash.start()
        self.addAsyncCleanup(dash.stop)
        ctl.bus.emit("score", name="team", score=1350, rank=12)
        for i in range(8):
            ctl.bus.emit("run", "c3", cmd=f"python3 solve.py --round {i}", exit_code=i % 2, chars=120,
                         preview=f"trying key {i}\nresult: {FLAG}")
        ctl.bus.emit("log", "c3", text="The cipher reuses its nonce, so two ciphertexts give the keystream.")
        ctl.bus.emit("submit", "c0", status="wrong", masked="x")
        ctl.bus.emit("solved", "c5", by="claude:claude-haiku-5-5", points=300)
        ctl.bus.emit("notice", level="warn", text="model usage limit; waiting 60s, then 3 at once")
        phone, profile = "--window-size=390,844", tmp / "p"
        home = url.removesuffix("login")
        await self.chromium(tmp / "q", phone, f"--screenshot={shots}/login.png", url)
        await self.chromium(profile, phone, f"--screenshot={shots}/list.png", f"{url}#{quote(KEY)}")
        await self.chromium(profile, phone, f"--screenshot={shots}/detail.png", f"{home}#{PUBLIC_ID('c3')}")
        await self.chromium(profile, "--window-size=1280,800", f"--screenshot={shots}/wide.png", f"{home}#{PUBLIC_ID('c3')}")
        dom = (await self.chromium(profile, "--dump-dom", home)).decode()
        self.assertIn("&lt;script&gt;document.title='pwned'", dom)
        self.assertNotIn("<img", dom)
        self.assertNotIn("<title>pwned", dom)
        order = re.findall(r'<span class="(\w*)">. [a-z ]+</span>', dom)
        self.assertEqual(order[:2], ["solving", "triage"][:2] if order[1] == "triage" else ["solving", "solving"])
        self.assertEqual(order[-1], "solved")


if __name__ == "__main__":
    unittest.main()
