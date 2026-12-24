"""CTFPlatform against the mock CTFd: the nine listed library problems, secrets, path safety, single submission."""

import argparse
import contextlib
import inspect
import io
import logging
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from ctfbridge.exceptions import ChallengesUnavailableError, RateLimitError, SubmissionError

from ctfsolve.play import app
from ctfsolve.play import platform as platform_mod
from ctfsolve.play.bus import Bus
from ctfsolve.play.config import Filters
from ctfsolve.play.platform import AuthError, CTFPlatform, PlatformError
from ctfsolve.play.types import Submit
from tests.play.mock_ctfd import MockCTFd


class PlatformTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.dest = self.root / "ctf"
        self.ctfd = self.enterContext(MockCTFd())

    async def platform(self, **kw) -> CTFPlatform:
        if "username" not in kw:
            kw.setdefault("token", self.ctfd.token)
        p = CTFPlatform(self.ctfd.url, **kw)
        self.addAsyncCleanup(p.close)
        await p.connect()
        return p

    def login(self) -> dict:
        return {"username": self.ctfd.username, "password": self.ctfd.password}

    # --- the nine listed problems ------------------------------------------------------------------------

    async def test_problem_1_unsolved_only_downloads_unsolved_but_indexes_all(self):
        done = self.ctfd.add_challenge("Done", files={"a": b"a"})
        self.ctfd.add_challenge("Open", files={"b": b"b"})
        self.ctfd.solve_by_teammate(done)
        p = await self.platform(filters=Filters(unsolved=True))
        index = {c.name: c for c in await p.download(self.dest)}
        self.assertTrue(index["Done"].solved)
        self.assertIsNone(index["Done"].dir)
        self.assertFalse((self.dest / "misc" / "done").exists())
        self.assertTrue((index["Open"].dir / "README.md").is_file())

    async def test_problem_2_cookie_login_is_not_offered(self):
        ap = argparse.ArgumentParser(exit_on_error=False)
        app.add_parser(ap.add_subparsers())
        ap.parse_args(["play", "--username", "x"])
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises((SystemExit, argparse.ArgumentError)) as e:
            ap.parse_args(["play", "--cookie", "x"])
        self.assertIn("--cookie", err.getvalue() + str(e.exception))
        self.assertNotIn("cookie", inspect.signature(CTFPlatform).parameters)

    async def test_problem_3_existing_folders_stay_in_the_index(self):
        cid = self.ctfd.add_challenge("Baby RSA", category="Crypto", files={"out.txt": b"n=1", "gen.py": b"x"})
        first = await (await self.platform()).download(self.dest)
        (first[0].dir / "files" / "gen.py").unlink()
        (first[0].dir / "notes.txt").write_text("mine")
        again = await (await self.platform()).download(self.dest)
        self.assertEqual([c.id for c in again], [str(cid)])
        self.assertEqual(again[0].dir, self.dest.resolve() / "crypto" / "baby-rsa")
        self.assertEqual([f.read_bytes() for f in again[0].files], [b"n=1", b"x"])
        self.assertTrue((again[0].dir / "notes.txt").is_file())

    async def test_problem_4_already_solved_is_not_wrong(self):
        cid = self.ctfd.add_challenge("A", flag="flag{a}")
        self.ctfd.solve_by_teammate(cid)
        p = await self.platform()
        self.assertFalse((await p._client.challenges.submit(str(cid), "flag{a}")).correct)   # the library's answer
        self.assertIs((await p.submit(str(cid), "flag{a}")).status, Submit.ALREADY)
        self.assertIs((await p._submit_library(str(cid), "flag{a}")).status, Submit.ALREADY)

    async def test_problem_5_rate_limit_is_not_wrong(self):
        cid = str(self.ctfd.add_challenge("A", flag="flag{a}"))
        p = await self.platform()
        self.ctfd.rate_limit = 3
        with self.assertRaises(SubmissionError) as caught:
            await p._client.challenges.submit(cid, "flag{a}")
        self.assertIsInstance(caught.exception.__cause__, RateLimitError)
        for submit in (p.submit, p._submit_library):
            result = await submit(cid, "flag{a}")
            self.assertEqual((result.status, result.retry_after), (Submit.RATE_LIMITED, 7))
        self.assertIs((await p.submit(cid, "flag{a}")).status, Submit.CORRECT)

    async def test_problem_5_rate_limit_with_status_200_and_without_header(self):
        cid = str(self.ctfd.add_challenge("A"))
        p = await self.platform()
        self.ctfd.attempt_raw = (200, "application/json", '{"data": {"status": "ratelimited", "message": "slow"}}', {})
        result = await p.submit(cid, "flag{a}")
        self.assertEqual((result.status, result.retry_after), (Submit.RATE_LIMITED, None))
        self.ctfd.attempt_raw = (429, "text/html", "<html>nginx</html>", {"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"})
        result = await p.submit(cid, "flag{a}")
        self.assertEqual((result.status, result.retry_after), (Submit.RATE_LIMITED, 0))

    async def test_problem_6_paused_event(self):
        cid = str(self.ctfd.add_challenge("A", flag="flag{a}"))
        p = await self.platform()
        self.ctfd.paused = True
        with self.assertRaises(ChallengesUnavailableError):
            await p._client.challenges.submit(cid, "flag{a}")
        self.assertIs((await p.submit(cid, "flag{a}")).status, Submit.PAUSED)
        self.assertIs((await p._submit_library(cid, "flag{a}")).status, Submit.PAUSED)
        self.ctfd.attempt_raw = (403, "text/html", "<html>Forbidden</html>", {})
        self.assertIs((await p.submit(cid, "flag{a}")).status, Submit.PAUSED)

    async def test_problem_7_ctfd_fields_are_kept_and_no_hint_is_unlocked(self):
        cid = self.ctfd.add_challenge(
            "A", max_attempts=5, connection_info="nc host.example 1337", type="dynamic", tags=["easy"],
            hints=[{"cost": 50, "content": "SECRET HINT"}, {"cost": 0, "content": "free"},
                   {"cost": 5, "content": "bought", "unlocked": True}])
        p = await self.platform()
        await p.submit(str(cid), "flag{no}")
        chal, = await p.download(self.dest)
        self.assertEqual((chal.max_attempts, chal.attempts, chal.connection_info, chal.type, chal.solves, chal.tags),
                         (5, 1, "nc host.example 1337", "dynamic", 0, ["easy"]))
        self.assertEqual([(h["cost"], h["content"]) for h in chal.hints], [(50, ""), (0, ""), (5, "bought")])
        await p.submit(str(cid), "flag{no}")
        self.assertEqual((await p.poll())[0].attempts, 2)
        self.assertEqual(self.ctfd.unlocks, [])

    async def test_problem_8_attachments_that_need_the_login(self):
        self.ctfd.files_need_login = True
        page = b"<html>a real page</html>"
        self.ctfd.add_challenge("A", files={"chall.zip": b"PK", "index.html": page})
        for n, login in enumerate(({}, self.login())):
            chal, = await (await self.platform(**login)).download(self.root / str(n))
            self.assertEqual([f.read_bytes() for f in chal.files], [b"PK", page])
            self.assertEqual(chal.missing_files, [])

    async def test_problem_8_login_page_is_listed_as_missing_and_retried_later(self):
        self.ctfd.files_need_login = True
        self.ctfd.add_challenge("A", files={"chall.zip": b"PK", "page.html": b"<html>x</html>"})
        p = CTFPlatform(self.ctfd.url, token=self.ctfd.token)
        self.addAsyncCleanup(p.close)
        await p.connect()
        paths = list(self.ctfd.blobs)
        self.ctfd.redirects = {paths[0]: "/login", paths[1]: "/challenges"}   # second: HTML page with status 200
        chal, = await p.download(self.dest)
        self.assertEqual((chal.files, chal.missing_files), ([], ["chall.zip", "page.html"]))
        self.assertEqual(list((chal.dir / "files").iterdir()), [])
        self.ctfd.redirects = {}
        p.detail_refresh = 0
        chal, = await p.poll()
        self.assertEqual((len(chal.files), chal.missing_files), (2, []))

    async def test_problem_9_debug_logging_does_not_print_secrets(self):
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        root = logging.getLogger()
        names = ("ctfbridge", "ctfbridge.http", "ctfdl", "httpx", "httpcore", "httpcore.http11")
        old = root.level, {n: logging.getLogger(n).level for n in names}
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        for name in names:
            logging.getLogger(name).setLevel(logging.DEBUG)
        try:
            cid = str(self.ctfd.add_challenge("A", files={"a.txt": b"a", "gone.txt": b"b"}))
            del self.ctfd.blobs[[f for f in self.ctfd.blobs if "gone" in f][0]]
            events = []
            bus = Bus()
            bus.subscribe(events.append)
            for n, login in enumerate(({"token": self.ctfd.token}, self.login())):
                p = await self.platform(bus=bus, **login)
                await p.download(self.root / str(n))
                await p.submit(cid, "flag{plaintext}")
                self.assertNotIn(self.ctfd.token, repr(p))
                self.assertNotIn(self.ctfd.password, repr(p))
        finally:
            root.removeHandler(handler)
            root.setLevel(old[0])
            for name, level in old[1].items():
                logging.getLogger(name).setLevel(level)
        text = stream.getvalue() + repr(events)
        self.assertIn("gone.txt failed", text)   # logging itself was on
        for secret in (self.ctfd.token, self.ctfd.password, "flag{plaintext}", "signed-"):
            self.assertNotIn(secret, text)
        on_disk = b"".join(f.read_bytes() for f in self.root.rglob("*") if f.is_file()).decode()
        for secret in (self.ctfd.token, self.ctfd.password, "signed-"):
            self.assertNotIn(secret, on_disk)

    # --- login -------------------------------------------------------------------------------------------

    async def test_wrong_credentials_raise_auth_error_without_the_secret(self):
        for login in ({"token": "wrong-secret"}, {"username": "player", "password": "wrong-secret"}):
            with self.assertRaises(AuthError) as caught:
                await self.platform(**login)
            self.assertNotIn("wrong-secret", str(caught.exception))
        with self.assertRaises(ValueError) as caught:
            CTFPlatform("http://user:wrong-secret@host")
        self.assertNotIn("wrong-secret", str(caught.exception))

    async def test_expired_session_then_connect_again(self):
        cid = str(self.ctfd.add_challenge("A", flag="flag{a}"))
        p = await self.platform(**self.login())
        self.ctfd.expire_sessions()
        self.assertIs((await p.submit(cid, "flag{a}")).status, Submit.AUTH)
        with self.assertRaises(AuthError):
            await p.poll()
        await p.connect()
        self.assertIs((await p.submit(cid, "flag{a}")).status, Submit.CORRECT)

    async def test_connect_can_be_retried_right_after_the_platform_was_down(self):
        self.ctfd.redirects = {"/": "http://127.0.0.1:1/"}
        p = CTFPlatform(self.ctfd.url, token=self.ctfd.token)
        self.addAsyncCleanup(p.close)
        with self.assertRaises(PlatformError):
            await p.connect()
        self.ctfd.redirects = {}
        await p.connect()

    # --- submission --------------------------------------------------------------------------------------

    async def test_correct_wrong_solved_state_and_score(self):
        cid = str(self.ctfd.add_challenge("A", flag="flag{a}", value=150))
        p = await self.platform(**self.login())
        self.assertIs((await p.submit(cid, "flag{b}")).status, Submit.WRONG)
        self.assertFalse(await p.is_solved(cid))
        self.assertIs((await p.submit(cid, "flag{a}")).status, Submit.CORRECT)
        self.assertTrue(await p.is_solved(cid))
        score = await p.score()
        self.assertEqual((score.name, score.score, score.rank), ("player", 150, 1))

    async def test_exhausted_attempts_are_wrong_not_paused(self):
        cid = str(self.ctfd.add_challenge("A", max_attempts=1))
        p = await self.platform()
        await p.submit(cid, "flag{b}")
        self.assertIs((await p.submit(cid, "flag{c}")).status, Submit.WRONG)

    async def test_no_duplicate_post_on_timeout_server_error_or_redirect(self):
        cid = str(self.ctfd.add_challenge("A", flag="flag{a}"))
        p = await self.platform()
        answers = [(500, "text/html", "oops", {}), (200, "text/html", "<html>", {}), (200, "application/json", "[]", {}),
                   (307, "text/html", "", {"Location": "/api/v1/challenges/attempt"}),
                   (308, "text/html", "", {"Location": "/api/v1/challenges/attempt"})]
        for submit in (p.submit, p._submit_library):
            for answer in answers:
                self.ctfd.attempts.clear()
                self.ctfd.attempt_raw = answer
                self.assertIs((await submit(cid, "flag{a}")).status, Submit.UNKNOWN, answer)
                self.assertEqual(len(self.ctfd.attempts), 1, answer)
        self.ctfd.attempts.clear()
        self.ctfd.attempt_raw = None
        self.ctfd.attempt_delay = 0.6
        p.submit_timeout = 0.2
        self.assertIs((await p.submit(cid, "flag{a}")).status, Submit.UNKNOWN)
        self.assertTrue(await p.is_solved(cid))   # the timed-out submission had counted
        self.assertEqual([a["submission"] for a in self.ctfd.attempts], ["flag{a}"])

    # --- polling -----------------------------------------------------------------------------------------

    async def test_poll_is_one_request_until_something_changes(self):
        one = self.ctfd.add_challenge("One")
        p = await self.platform()
        await p.download(self.dest)
        self.ctfd.requests.clear()
        self.ctfd.solve_by_teammate(one)
        chal, = await p.poll()
        self.assertTrue(chal.solved)
        self.assertEqual(chal.solves, 1)
        self.assertEqual([r[1] for r in self.ctfd.requests], ["/api/v1/challenges"])

        two = self.ctfd.add_challenge("Two", category="web", files={"app.py": b"app"})
        self.ctfd.requests.clear()
        _, new = await p.poll()
        self.assertEqual(self.ctfd.count("GET", "/api/v1/challenges/"), 1)
        self.assertEqual(new.files[0], self.dest.resolve() / "web" / "two" / "files" / "app.py")
        self.assertTrue((new.dir / "README.md").is_file())

        self.ctfd.challenges[two]["name"] = "Two (fixed)"
        _, renamed = await p.poll()
        self.assertEqual((renamed.name, renamed.dir), ("Two (fixed)", new.dir))

    async def test_periodic_refresh_finds_new_hints_and_replaced_files(self):
        cid = self.ctfd.add_challenge("A", files={"a.bin": b"old"})
        p = await self.platform()
        await p.download(self.dest)
        self.ctfd.add_hint(cid, "look closer", unlocked=True)
        self.ctfd.add_file(cid, "a.bin", b"new")
        self.ctfd.add_file(cid, "b.bin", b"b")
        self.assertEqual((await p.poll())[0].hints, [])
        p.detail_refresh = 0
        chal, = await p.poll()
        self.assertEqual(chal.hints[0]["content"], "look closer")
        self.assertEqual([f.read_bytes() for f in chal.files], [b"new", b"b"])

    async def test_list_errors_raise_and_the_next_poll_recovers(self):
        self.ctfd.add_challenge("A")
        p = await self.platform()
        for status in (403, 500):
            self.ctfd.list_status = status
            with self.assertRaises(PlatformError) as caught:
                await p.poll()
            self.assertNotIsInstance(caught.exception, AuthError)
        self.ctfd.list_status = None
        self.assertEqual(len(await p.poll()), 1)

    async def test_filters_and_locked_placeholders(self):
        self.ctfd.add_challenge("Keep", category="Web", value=200)
        self.ctfd.add_challenge("Cheap", category="Web", value=10)
        self.ctfd.add_challenge("Other", category="pwn", value=200)
        self.ctfd.add_challenge("???", category="???", type="hidden", value=0)
        p = await self.platform()
        self.assertEqual([c.name for c in await p.poll()], ["Keep", "Cheap", "Other"])
        p = await self.platform(filters=Filters(categories=["web"], min_points=100))
        self.assertEqual([c.name for c in await p.poll()], ["Keep"])
        cid = next(c.id for c in await (await self.platform()).poll() if c.name == "Cheap")
        p = await self.platform(filters=Filters(only=[cid]))
        self.assertEqual([c.name for c in await p.poll()], ["Cheap"])

    async def test_download_events_reach_the_bus(self):
        for name in ("A", "B"):
            self.ctfd.add_challenge(name)
        events = []
        bus = Bus()
        bus.subscribe(events.append)
        await (await self.platform(bus=bus)).download(self.dest)
        self.assertEqual({e.kind for e in events}, {"download"})
        done = [(e.data["done"], e.data["total"]) for e in events if e.data["event"] == "challenge_complete"]
        self.assertEqual(done, [(1, 2), (2, 2)])

    # --- hostile content ---------------------------------------------------------------------------------

    async def test_hostile_names_never_leave_the_download_directory(self):
        self.ctfd.add_challenge("../../escape", category="../..", files={
            "../../../evil": b"1", "/etc/evil": b"2", "..": b"3", "..\\..\\win": b"4", "x" * 300 + ".zip": b"5"})
        self.ctfd.add_challenge("!!!", category="!!!")          # empty slugs would render "/": an absolute path
        self.ctfd.add_challenge("same", category="web", files={"f": b"a"})
        self.ctfd.add_challenge("Same!", category="web", files={"f": b"b"})
        self.ctfd.add_challenge("n" * 400, files={"f": b"c"})
        index = await (await self.platform()).download(self.dest)
        self.assertEqual(list(self.root.iterdir()), [self.dest])
        self.assertEqual(sorted(f.read_bytes() for c in index for f in c.files),
                         [b"1", b"2", b"4", b"5", b"a", b"b", b"c"])
        self.assertEqual(index[0].missing_files, ["file"])      # ".." cannot be requested: clients resolve it away
        self.assertEqual(len({c.dir for c in index}), 5)
        for chal in index:
            self.assertTrue((chal.dir / "README.md").is_file())
            for path in (chal.dir, *chal.files):
                self.assertTrue(path.resolve().is_relative_to(self.dest.resolve()))
                self.assertNotEqual(path, self.dest.resolve())

    async def test_symlinks_planted_in_a_challenge_folder_are_not_followed(self):
        cid = self.ctfd.add_challenge("A")
        p = await self.platform()
        chal, = await p.download(self.dest)
        outside = self.root / "outside"
        outside.mkdir()
        (chal.dir / "files").symlink_to(outside)
        self.ctfd.add_file(cid, "authorized_keys", b"x")
        p.detail_refresh = 0
        chal, = await p.poll()
        self.assertEqual(chal.missing_files, ["authorized_keys"])
        self.assertEqual(list(outside.iterdir()), [])

    async def test_login_is_never_sent_to_another_host(self):
        other = self.enterContext(MockCTFd())
        blob_owner = other.add_challenge("x")
        direct = other.add_file(blob_owner, "direct.bin", b"direct")
        moved = other.add_file(blob_owner, "moved.bin", b"moved")
        cid = self.ctfd.add_challenge("A", files={"moved.bin": b""})
        self.ctfd.redirects = {next(iter(self.ctfd.blobs)): f"{other.url}{moved}?token=s3"}
        self.ctfd.add_file_url(cid, f"{other.url}{direct}?token=s3")
        with mock.patch.object(platform_mod, "public_address", lambda host, lab: "127.0.0.1"):
            chal, = await (await self.platform(**self.login())).download(self.dest)
        self.assertEqual([f.read_bytes() for f in chal.files], [b"moved", b"direct"])
        self.assertEqual(len(other.requests), 2)
        for _, _, headers in other.requests:
            self.assertFalse({h.lower() for h in headers} & {"authorization", "cookie", "csrf-token"})

    async def test_attachments_cannot_make_this_machine_call_private_hosts(self):
        other = self.enterContext(MockCTFd())
        path = other.add_file(other.add_challenge("x"), "in.bin", b"internal")
        cid = self.ctfd.add_challenge("A", files={"moved.bin": b""})
        self.ctfd.redirects = {next(iter(self.ctfd.blobs)): other.url + path}
        self.ctfd.add_file_url(cid, other.url + path)
        with self.assertLogs("ctfsolve.play.platform"):
            chal, = await (await self.platform()).download(self.dest)
        self.assertEqual((chal.files, len(chal.missing_files)), ([], 2))
        self.assertEqual(other.requests, [])

    async def test_checked_address_is_the_one_used(self):
        other = self.enterContext(MockCTFd())
        path = other.add_file(other.add_challenge("x"), "in.bin", b"blob")
        port = other.url.rpartition(":")[2]
        self.ctfd.add_file_url(self.ctfd.add_challenge("A"), f"http://files.example.com:{port}{path}?token=s3")
        with mock.patch.object(platform_mod, "public_address", lambda host, lab: "127.0.0.1"):
            chal, = await (await self.platform()).download(self.dest)
        self.assertEqual([f.read_bytes() for f in chal.files], [b"blob"])
        headers = {k.lower(): v for k, v in dict(other.requests[-1][2]).items()}
        self.assertEqual(headers["host"], f"files.example.com:{port}")

    async def test_existing_file_behind_a_link_is_not_adopted(self):
        cid = self.ctfd.add_challenge("A")
        p = await self.platform()
        chal, = await p.download(self.dest)
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "answers.json").write_text("sentinel")
        (chal.dir / "files").symlink_to(outside)
        self.ctfd.add_file(cid, "answers.json", b"x")
        p.detail_refresh = 0
        chal, = await p.poll()
        self.assertEqual((chal.files, chal.missing_files), ([], ["answers.json"]))
        self.assertEqual((outside / "answers.json").read_text(), "sentinel")

    async def test_colliding_names_get_their_own_folders(self):
        first = self.ctfd.add_challenge("Alpha", files={"f": b"1"})
        self.ctfd.add_challenge(f"Alpha {first + 2 * 2}", files={"f": b"2"})
        ids = [int(c) for c in self.ctfd.challenges]
        self.ctfd.add_challenge("Alpha", files={"f": b"3"})
        third = max(int(c) for c in self.ctfd.challenges)
        self.ctfd.challenges[ids[1]]["name"] = f"Alpha {third}"
        index = await (await self.platform()).download(self.dest)
        self.assertEqual(len({c.dir for c in index}), 3)
        self.assertEqual([c.files[0].read_bytes() for c in index], [b"1", b"2", b"3"])

    async def test_folder_keeps_its_challenge_across_restarts(self):
        first = self.ctfd.add_challenge("Same", files={"f": b"1"})
        await (await self.platform()).download(self.dest)
        del self.ctfd.challenges[first]                 # solved or hidden: no longer listed
        self.ctfd.add_challenge("Same", files={"f": b"2"})
        for _ in range(2):
            chal, = await (await self.platform()).download(self.dest)
            self.assertEqual(chal.files[0].read_bytes(), b"2")
        self.assertEqual(len(list(self.dest.glob("*/*/files/f"))), 2)

    async def test_oversized_cached_attachment_is_not_adopted(self):
        self.ctfd.add_challenge("A", files={"f": b"1"})
        chal, = await (await self.platform()).download(self.dest)
        chal.files[0].write_bytes(b"x" * 5000)
        p = await self.platform()
        p.max_file = 1000
        chal, = await p.download(self.dest)
        self.assertEqual(chal.files[0].read_bytes(), b"1")

    async def test_attachment_size_is_bounded(self):
        self.ctfd.add_challenge("A", files={"big": b"x" * 5000, "small": b"y"})
        p = await self.platform()
        p.max_file = 1000
        with self.assertLogs("ctfsolve.play.platform"):
            chal, = await p.download(self.dest)
        self.assertEqual(([f.name for f in chal.files], chal.missing_files), (["small"], ["big"]))
        self.assertEqual([f.name for f in (chal.dir / "files").iterdir()], ["small"])

    async def test_poll_reads_the_details_it_is_asked_for(self):
        """The list does not say that a service moved, and details are otherwise minutes old."""
        cids = [self.ctfd.add_challenge(n, connection_info="nc a.example 1") for n in "AB"]
        p = await self.platform()
        await p.download(self.dest)
        for cid in cids:
            self.ctfd.challenges[cid]["connection_info"] = ""
        self.assertEqual([c.connection_info for c in await p.poll(fresh=[str(cids[0])])], ["", "nc a.example 1"])

    async def test_attempts_are_read_fresh(self):
        cid = self.ctfd.add_challenge("A", max_attempts=3)
        p = await self.platform()
        await p.download(self.dest)
        self.ctfd.challenges[cid]["tries"] = 2
        self.ctfd.challenges[cid]["max_attempts"] = 4
        self.assertEqual(await p.attempts(str(cid)), (2, 4))

    async def test_an_answer_without_the_limit_is_not_no_limit(self):
        p = CTFPlatform("http://127.0.0.1:1", token="x")
        p._client = object()
        with mock.patch.object(CTFPlatform, "_is_ctfd", True):
            for answer, expected in (({"attempts": 1, "max_attempts": 0}, (1, 0)), ({"max_attempts": None}, (None, 0)),
                                     ({}, None), ({"attempts": 1}, None), ({"max_attempts": "5"}, None)):
                with self.subTest(answer), mock.patch.object(p, "_get", mock.AsyncMock(return_value=answer)):
                    if expected is None:
                        with self.assertRaises(PlatformError):
                            await p.attempts("1")
                    else:
                        self.assertEqual(await p.attempts("1"), expected)

    async def test_identity_is_the_credential_that_logs_in(self):
        """Elsewhere than on CTFd nobody confirms the username that was typed next to a token."""
        seen = []
        for login in ({"token": "a"}, {"token": "b"}, {"token": ""}):
            p = CTFPlatform("http://127.0.0.1:1", username="me", password="x", **login)
            p._client = object()
            with mock.patch.object(CTFPlatform, "_is_ctfd", False):
                seen.append(await p.identity())
        self.assertEqual((len(set(seen)), seen[2]), (3, "user me"))


if __name__ == "__main__":
    unittest.main()
