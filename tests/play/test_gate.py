"""Every rule of the submission gate, with a fake platform and a fake clock."""

import asyncio
import base64
import codecs
import tempfile
import unittest
from pathlib import Path

from ctfsolve.play.bus import Bus
from ctfsolve.play.db import DB
from ctfsolve.play.flags import GENERIC
from ctfsolve.play.gate import Gate, has_evidence
from ctfsolve.play.types import Chal, Status, Submit, SubmitResult

FLAG = "lactf{r3covered_text}"
BODY = "r3covered_text"


class FakePlatform:
    """Answers from a script; an entry may be a Submit, a SubmitResult or an exception. Then: WRONG."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.sent = []
        self.solved = False          # or an exception to raise
        self.solved_checks = 0
        self.connects = 0
        self.used = 0                # attempts according to the platform, None if it does not say, or an exception
        self.max = None              # the limit it reports, None if it does not say

    async def submit(self, cid, flag):
        self.sent.append((cid, flag))
        await asyncio.sleep(0)
        a = self.answers.pop(0) if self.answers else Submit.WRONG
        if isinstance(a, BaseException):
            raise a
        return a if isinstance(a, SubmitResult) else SubmitResult(a)

    async def is_solved(self, cid):
        self.solved_checks += 1
        if isinstance(self.solved, BaseException):
            raise self.solved
        return self.solved

    async def connect(self):
        self.connects += 1

    async def attempts(self, cid):
        if isinstance(self.used, BaseException):
            raise self.used
        return self.used, self.max


class GateTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now = 1000.0
        self.sleeps = []
        self.events = []
        self.db = DB(self.dir / "state.sqlite")
        self.addCleanup(lambda: self.db.close())
        for cid in ("1", "2"):
            self.db.put_chal(Chal(cid, f"c{cid}", points=100))
            self.db.set(cid, flag_re=r"lactf\{[^{}]{1,200}\}")
        self.start(FakePlatform())

    def start(self, platform):
        """A new process on the same state."""
        self.platform = platform
        self.bus = Bus()
        self.bus.subscribe(self.events.append)
        self.gate = Gate(self.db, platform, self.bus, clock=lambda: self.now, sleep=self.sleep)
        self.solves = []
        self.gate.on_solved(lambda *a: self.solves.append(a))

    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)

    def run_cmd(self, cmd, output, cid="1"):
        n = self.db.next_run(cid)
        path = self.dir / f"{cid}-{n}.txt"
        path.write_bytes(output.encode())
        self.db.add_run(cid, n, 1, cmd, 0, path)

    async def submit(self, flag=FLAG, cid="1", **kw):
        res = await self.gate.submit(cid, flag, source=kw.pop("source", "haiku"), **kw)
        self.assertLessEqual(len(res.text), 150)
        return res

    def limit(self, max_attempts, attempts=0):
        self.db.put_chal(Chal("1", "c1", points=100, max_attempts=max_attempts, attempts=attempts))

    async def assert_blocked(self, status, flag=FLAG):
        self.assertEqual((await self.submit(flag)).status, status)
        self.assertEqual(self.platform.sent, [])

    # evidence -----------------------------------------------------------------
    async def test_printed_flag_is_sent_and_solves(self):
        self.run_cmd("python3 solve.py", f"got \x1b[01;31mlactf\x1b[m{{{BODY}}}\n")
        self.platform.answers = [Submit.CORRECT]
        self.assertEqual((await self.submit(f" `{FLAG}`\n")).status, "correct")
        self.assertEqual(self.platform.sent, [("1", FLAG)])
        self.assertEqual(self.db.state("1")["status"], "solved")
        self.assertEqual(self.solves, [("1", FLAG, "haiku")])
        self.assertEqual([e.data["points"] for e in self.events if e.kind == "solved"], [100])

    async def test_format_placeholder_and_invented(self):
        self.run_cmd("cat x", "other{abcdef} lactf{fake_flag}")
        await self.assert_blocked("format", "other{abcdef}")
        await self.assert_blocked("placeholder", "lactf{fake_flag}")
        await self.assert_blocked("placeholder", "prefix{you_really_solved_it}")
        await self.assert_blocked("no_evidence")
        await self.assert_blocked("invalid", "  ")

    async def test_evidence_of_another_challenge_does_not_count(self):
        self.run_cmd("cat x", FLAG, cid="2")
        await self.assert_blocked("no_evidence")

    async def test_echoed(self):
        self.run_cmd(f"echo '{FLAG}'", FLAG)
        await self.assert_blocked("no_evidence")

    async def test_echoed_in_pieces(self):
        self.run_cmd(f"printf 'lactf{{%s}}' {BODY}", FLAG)
        await self.assert_blocked("no_evidence")

    async def test_pieces_joined_in_one_command(self):
        self.run_cmd("python3 -c 'print(\"lactf{r3cov\" + \"ered_text}\")'", FLAG)
        await self.assert_blocked("no_evidence")

    async def test_pieces_joined_across_commands(self):
        self.run_cmd("printf 'lactf{r3cov' > /tmp/a", "")
        self.run_cmd("printf 'ered_text}' > /tmp/b", "")
        self.run_cmd("cat /tmp/a /tmp/b", FLAG)
        await self.assert_blocked("no_evidence")

    async def test_flag_typed_by_a_command_that_is_still_running(self):
        path = self.dir / "slow.txt"
        self.db.start_run("1", 1, 1, f"echo '{FLAG}' > /tmp/x; sleep 60", path)
        self.run_cmd("cat /tmp/x", FLAG)
        await self.assert_blocked("no_evidence")

    async def test_flag_typed_by_a_command_that_started_later(self):
        out = self.dir / "early.txt"
        self.db.start_run("1", 1, 1, "sleep 5; cat /tmp/x", out)
        self.db.start_run("1", 2, 1, f"echo '{FLAG}' > /tmp/x; sleep 60", self.dir / "slow.txt")
        out.write_text(FLAG)
        self.db.end_run("1", 1, 0)
        await self.assert_blocked("no_evidence")

    async def test_encoded_guess_is_typed_but_copied_ciphertext_is_not(self):
        n = 10
        for flag in (FLAG, "lactf{Q7}", "ab{cd9}"):
            raw = flag.encode()
            for name, coded in (("base64", base64.b64encode(raw).decode()),
                                ("shifted", base64.b64encode(b"xy" + raw + b"z").decode()),
                                ("url", base64.urlsafe_b64encode(raw).decode()), ("hex", raw.hex()),
                                ("spaced", raw.hex(" ").upper()), ("rot13", codecs.encode(flag, "rot13"))):
                with self.subTest(name, flag=flag):
                    typed, copied, n = str(n), str(n + 1), n + 2        # nothing is left over from another round
                    for cid in (typed, copied):
                        self.db.put_chal(Chal(cid, cid))
                    self.run_cmd("cat cipher.txt", coded, cid=copied)
                    for cid in (typed, copied):
                        self.run_cmd(f"echo '{coded}' | decode", flag, cid=cid)
                    self.assertEqual([has_evidence(self.db.runs(c), flag) for c in (typed, copied)], [False, True])

    async def test_source_fragment_found_by_triage_is_not_sent(self):
        fragment = 'lactf{" + secret("x") + "}'
        path = self.dir / "triage.txt"
        path.write_text(f"FLAG\tapp.py\t{fragment}\n")
        self.db.add_run("1", 1, 0, "triage", 0, path)
        await self.assert_blocked("no_evidence", fragment)
        self.assertEqual(self.db.submission("1", fragment)["status"], "unproven")

    async def test_triage_output_counts_only_for_what_triage_proposed(self):
        self.db.set("1", flag_re=GENERIC.pattern)
        path = self.dir / "triage.txt"
        path.write_text("FLAG\ts.css\tbody{color:red}\nFLAG\ts.css\tsomeCTF{abc_def}\n")
        self.db.add_run("1", 1, 0, "triage", 0, path)
        self.db.put("candidates:1", ["someCTF{abc_def}"])
        await self.assert_blocked("no_evidence", "body{color:red}")
        self.assertEqual((await self.submit("someCTF{abc_def}")).status, "wrong")

    async def test_an_encoded_guess_typed_in_pieces_is_not_evidence(self):
        """Unless the challenge had shown the encoded text, in one piece or in several."""
        for n, (name, coded) in enumerate((("base64", base64.b64encode(FLAG.encode()).decode()), ("hex", FLAG.encode().hex()),
                                           ("rot13", codecs.encode(FLAG, "rot13")))):
            half = len(coded) // 2
            for shown in (False, True):
                with self.subTest(name, shown=shown):
                    cid = f"{n}{shown}"
                    self.db.put_chal(Chal(cid, cid))
                    if shown:
                        self.run_cmd("cat part1", coded[:half + 8], cid=cid)
                        self.run_cmd("cat part2", coded[half - 8:], cid=cid)
                    self.run_cmd(f"printf '%s' '{coded[:half]}' > a", "", cid=cid)
                    self.run_cmd(f"printf '%s' '{coded[half:]}' >> a", "", cid=cid)
                    self.run_cmd("decode a", FLAG, cid=cid)
                    self.assertEqual(has_evidence(self.db.runs(cid), FLAG), shown)

    async def test_nothing_is_sent_while_the_attempts_cannot_be_read(self):
        self.run_cmd("x", FLAG)
        self.platform.used = OSError()
        for manual in (False, True):
            self.assertEqual((await self.submit(manual=manual)).status, "unknown")
        self.assertEqual((self.platform.sent, self.db.submission("1", FLAG)["status"]), ([], "queued"))
        self.assertEqual(self.platform.connects, 2, "the login may have expired")
        self.platform.used, self.platform.max = 4, 5            # one left, as it turns out
        self.assertEqual((await self.submit()).status, "needs_you")
        self.platform.used = 0
        self.assertEqual((await self.submit()).status, "wrong")

    async def test_an_unreadable_count_after_a_limit_was_seen_sends_nothing(self):
        """The listing still says unlimited, so its number must not be used instead."""
        other = "lactf{another_find}"
        self.run_cmd("x", f"{FLAG} {other}")
        self.platform.max = 5
        self.assertEqual((await self.submit()).status, "wrong")
        self.platform.used = OSError()
        for manual in (False, True):
            self.assertEqual((await self.submit(other, manual=manual)).status, "needs_you")
        self.assertEqual(self.platform.sent, [("1", FLAG)])

    async def test_an_unanswered_submission_stays_on_record_when_the_next_try_is_not_delivered(self):
        self.run_cmd("x", FLAG)
        for after in (OSError(), SubmitResult(Submit.AUTH)):
            with self.subTest(after):
                self.db.put_submission("1", FLAG, "unproven")
                self.start(FakePlatform(Submit.UNKNOWN, *([after] * 2 if isinstance(after, SubmitResult) else [])))
                real = self.platform.is_solved

                async def is_solved(cid):       # the platform fails right after this answer
                    self.platform.used = after if isinstance(after, OSError) else 0
                    return await real(cid)
                self.platform.is_solved = is_solved
                self.assertIn((await self.submit()).status, ("unknown", "auth"))
                self.assertEqual(self.db.submission("1", FLAG)["status"], "unknown")
        sent = len(self.platform.sent)
        self.limit(5)                                           # after a restart it is no candidate for resending
        self.platform.used, self.platform.max = 0, 5
        self.assertEqual((await self.submit(checked=True)).status, "needs_you")
        self.assertEqual(len(self.platform.sent), sent)

    async def test_a_limit_that_appears_after_a_lost_answer_stops_the_resend(self):
        self.run_cmd("x", FLAG)
        self.platform.answers = [Submit.UNKNOWN, Submit.WRONG]
        real = self.platform.is_solved

        async def is_solved(cid):
            self.platform.max = 5
            return await real(cid)
        self.platform.is_solved = is_solved
        self.assertEqual((await self.submit()).status, "needs_you")
        self.assertEqual(len(self.platform.sent), 1)

    async def test_a_flag_typed_in_two_parts_is_found_wherever_it_is_cut(self):
        forms = {"plain": FLAG, "base64": base64.b64encode(FLAG.encode()).decode(), "hex": FLAG.encode().hex()}
        for name, text in forms.items():
            for cut in range(4, len(text) - 3):
                with self.subTest(name, cut=cut):
                    cid = f"{name}{cut}"
                    self.db.put_chal(Chal(cid, cid))
                    self.db.set(cid, flag_re=r"lactf\{[^{}]{1,200}\}")
                    for part in (text[:cut], text[cut:]):
                        self.run_cmd(f"printf '%s' '{part}' >> a", "", cid=cid)
                    self.run_cmd("decode a", FLAG, cid=cid)
                    self.assertEqual((await self.submit(cid=cid)).status, "no_evidence")
        self.assertEqual(self.platform.sent, [])

    async def test_output_that_came_after_the_request_does_not_count(self):
        self.run_cmd("ls", "nothing")
        self.run_cmd("x", FLAG)
        self.assertEqual((await self.submit(known={1})).status, "no_evidence")
        self.assertEqual((await self.submit(known={1, 2})).status, "wrong")

    async def test_a_limit_seen_at_the_submission_holds_the_other_candidates(self):
        other = "lactf{another_find}"
        self.run_cmd("x", f"{FLAG} {other}")
        self.platform.max = 5                                   # the last listing knew of no limit
        self.platform.answers = [Submit.UNKNOWN, Submit.CORRECT]
        for flag in (FLAG, other):
            self.assertEqual((await self.submit(flag)).status, "needs_you")
        self.assertEqual(self.platform.sent, [("1", FLAG)])

    async def test_a_crib_is_not_the_whole_flag(self):
        self.run_cmd("python3 xor.py --crib 'lactf{' --guess text", FLAG)
        self.assertEqual((await self.submit()).status, "wrong")
        self.assertEqual(len(self.platform.sent), 1)

    async def test_example_from_the_description_is_not_sent(self):
        self.db.put_chal(Chal("1", "c1", points=100, description=f"flags look like {FLAG}"))
        self.run_cmd("cat note.txt", FLAG)
        await self.assert_blocked("no_evidence")
        self.assertEqual(self.db.submission("1", FLAG)["status"], "unproven", "the operator can still send it")

    async def test_heredoc_laundered(self):
        self.run_cmd(f"cat > /work/f <<'E'\n{FLAG}\nE", "")
        self.run_cmd("cat /work/f", FLAG)
        self.run_cmd("strings /work/f", FLAG)
        await self.assert_blocked("no_evidence")

    async def test_wrapped_after_genuine_recovery(self):
        self.run_cmd("python3 decrypt.py", f"plaintext: {BODY}")
        self.run_cmd(f"echo 'lactf{{{BODY}}}'", FLAG)
        self.assertEqual((await self.submit()).status, "wrong")
        self.assertEqual(len(self.platform.sent), 1)

    async def test_body_typed_before_it_was_printed_does_not_count(self):
        self.run_cmd(f"echo {BODY}", BODY)
        self.run_cmd(f"echo '{FLAG}'", FLAG)
        await self.assert_blocked("no_evidence")

    async def test_short_body_cannot_be_wrapped(self):
        self.run_cmd("ls", "abc")
        self.run_cmd("echo 'lactf{abc}'", "lactf{abc}")
        await self.assert_blocked("no_evidence", "lactf{abc}")

    async def test_genuine_output_before_typing_still_counts(self):
        self.run_cmd("./crack", FLAG)
        self.run_cmd(f"echo '{FLAG}'", FLAG)
        self.assertEqual((await self.submit()).status, "wrong")

    async def test_manual_skips_only_evidence_and_pattern(self):
        self.assertEqual((await self.submit("CTF{fake_flag}", manual=True)).status, "placeholder")
        self.assertEqual((await self.submit("any answer", manual=True)).status, "wrong")
        self.assertEqual((await self.submit("any answer", manual=True)).status, "duplicate")
        self.limit(3, attempts=2)
        self.assertEqual((await self.submit("other answer", manual=True)).status, "needs_you")
        self.assertEqual(len(self.platform.sent), 1)

    # dedupe and crash safety -----------------------------------------------------
    async def test_wrong_flag_is_never_resent_even_after_restart(self):
        self.run_cmd("x", FLAG)
        await self.submit()
        self.start(FakePlatform())
        self.assertEqual((await self.submit(source="opus")).status, "duplicate")
        self.assertEqual(self.platform.sent, [])

    async def test_parallel_same_flag_is_sent_once(self):
        self.run_cmd("x", FLAG)
        self.platform.answers = [Submit.CORRECT]
        res = await asyncio.gather(self.submit(source="a"), self.submit(source="b"))
        self.assertEqual(sorted(r.status for r in res), ["already_solved", "correct"])
        self.assertEqual(len(self.platform.sent), 1)
        self.assertEqual(len(self.solves), 1)

    async def test_pending_row_exists_before_sending(self):
        self.run_cmd("x", FLAG)
        rows = []
        real = self.platform.submit

        async def spy(cid, flag):
            rows.append(self.db.submission(cid, flag)["status"])
            return await real(cid, flag)
        self.platform.submit = spy
        await self.submit()
        self.assertEqual(rows, ["pending"])

    async def crash_during_send(self):
        self.run_cmd("x", FLAG)
        self.platform.answers = [asyncio.CancelledError()]
        with self.assertRaises(asyncio.CancelledError):
            await self.submit()
        self.assertEqual(self.db.submission("1", FLAG)["status"], "pending")
        self.start(FakePlatform())

    async def test_crash_after_send_when_it_was_correct(self):
        await self.crash_during_send()
        self.platform.solved = True
        self.run_cmd("y", "lactf{another_one}")
        self.assertEqual((await self.submit("lactf{another_one}")).status, "already_solved")
        self.assertEqual(self.platform.sent, [])
        self.assertEqual(self.solves, [("1", "", "")])

    async def test_crash_after_send_checks_solved_before_resending(self):
        await self.crash_during_send()
        self.platform.solved = OSError()
        self.assertEqual((await self.submit()).status, "unknown")
        self.assertEqual(self.platform.sent, [])
        self.platform.solved = False
        self.assertEqual((await self.submit()).status, "wrong")
        self.assertEqual((self.platform.solved_checks, len(self.platform.sent)), (2, 1))

    async def test_crash_between_answer_and_status_update(self):
        self.db.put_submission("1", FLAG, "correct", "haiku")
        self.run_cmd("x", FLAG)
        self.assertEqual((await self.submit()).status, "correct")
        self.assertEqual(self.db.state("1")["status"], "solved")
        self.assertEqual((self.platform.sent, len(self.solves)), ([], 1))

    # cooldown ------------------------------------------------------------------------
    async def test_cooldown_schedule_survives_restart(self):
        for i in range(5):
            self.run_cmd("x", f"lactf{{wrong_{i}_x}}")
            self.start(FakePlatform())
            await self.submit(f"lactf{{wrong_{i}_x}}")
        self.assertEqual(self.sleeps, [30, 120, 300, 300])

    async def test_cooldown_does_not_block_others_and_can_be_cancelled(self):
        self.run_cmd("x", FLAG + "lactf{second_try}")
        self.run_cmd("x", FLAG, cid="2")
        await self.submit()
        forever = asyncio.Event()
        self.gate.sleep = lambda s: forever.wait()
        waiting = asyncio.create_task(self.submit("lactf{second_try}"))
        await asyncio.sleep(0.05)
        self.platform.answers = [Submit.CORRECT]
        self.assertEqual((await asyncio.wait_for(self.submit(cid="2"), 2)).status, "correct")
        waiting.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiting
        self.assertIsNone(self.db.submission("1", "lactf{second_try}"))
        self.gate.sleep = self.sleep
        self.assertEqual((await asyncio.wait_for(self.submit("lactf{second_try}"), 2)).status, "wrong")

    async def test_solved_elsewhere_during_cooldown_is_not_sent(self):
        self.run_cmd("x", FLAG + "lactf{second_try}")
        await self.submit()

        async def teammate(_):
            self.db.set("1", status=Status.SOLVED)
        self.gate.sleep = teammate
        self.assertEqual((await self.submit("lactf{second_try}")).status, "already_solved")
        self.assertEqual(len(self.platform.sent), 1)

    # limited attempts ----------------------------------------------------------------
    async def test_last_attempt_is_never_used(self):
        self.limit(3, attempts=1)
        self.run_cmd("x", "lactf{first_one}lactf{second_one}")
        self.assertEqual((await self.submit("lactf{first_one}")).status, "wrong")
        self.start(FakePlatform())           # the platform's own counter has not been polled again
        self.assertEqual((await self.submit("lactf{second_one}")).status, "needs_you")
        self.assertEqual(self.platform.sent, [])
        st = self.db.state("1")
        self.assertEqual(st["status"], "needs_you")
        self.assertIn("1 attempt(s) left", st["reason"])
        self.assertEqual(self.db.submission("1", "lactf{second_one}")["status"], "held")
        self.limit(5, attempts=2)            # more attempts granted: the held candidate can go out
        self.platform.answers = [Submit.CORRECT]
        self.assertEqual((await self.submit("lactf{second_one}")).status, "correct")

    async def test_attempt_of_a_teammate_since_the_last_poll_counts(self):
        self.limit(3, attempts=1)
        self.run_cmd("x", FLAG)
        self.platform.used = 2
        self.assertEqual((await self.submit()).status, "needs_you")
        self.assertEqual(self.platform.sent, [])

    async def test_a_limit_that_changed_since_the_last_poll_counts(self):
        self.run_cmd("x", FLAG)
        for cached in (5, 0):                       # lowered, or introduced
            self.limit(cached)
            self.platform.used, self.platform.max = 2, 3
            for manual in (False, True):
                self.assertEqual((await self.submit(manual=manual)).status, "needs_you")
        self.assertEqual(self.platform.sent, [])
        self.platform.max = 0                       # lifted
        self.assertEqual((await self.submit()).status, "wrong")

    async def test_a_lost_answer_holds_every_other_candidate(self):
        self.limit(5)
        other = "lactf{another_find}"
        self.run_cmd("x", f"{FLAG} {other}")
        self.platform.answers = [Submit.UNKNOWN, Submit.CORRECT]
        got = await asyncio.gather(self.submit(), self.submit(other))
        self.assertEqual([r.status for r in got], ["needs_you"] * 2)
        self.assertEqual(self.platform.sent, [("1", FLAG)])
        self.db.put_submission("1", FLAG, "abandoned")          # the operator pressed r
        self.assertEqual((await self.submit()).status, "needs_you", "that one stays with the operator")
        self.assertEqual((await self.submit(other)).status, "correct")

    async def test_already_solved_does_not_credit_our_flag(self):
        self.run_cmd("x", FLAG)
        self.platform.answers = [Submit.ALREADY]
        self.assertEqual((await self.submit()).status, "already_solved")
        self.assertEqual([e.data["by"] for e in self.events if e.kind == "solved"], [""])
        self.assertEqual(self.solves, [("1", "", "")])

    async def test_solve_is_credited_to_the_model_that_proved_the_flag(self):
        await self.submit(source="haiku")
        self.run_cmd("x", FLAG)
        self.platform.answers = [Submit.CORRECT]
        await self.submit(source="sonnet")
        self.assertEqual(self.db.submission("1", FLAG)["source"], "sonnet")

    async def test_unknown_attempt_count_holds_the_flag(self):
        self.limit(3, attempts=0)
        self.run_cmd("x", FLAG)
        for answer in (None, OSError()):
            with self.subTest(answer=answer):
                self.platform.used = answer
                self.assertEqual((await self.submit()).status, "needs_you")
                self.assertEqual(self.platform.sent, [])

    async def test_unknown_answers_count_as_attempts(self):
        self.limit(3)
        self.run_cmd("x", FLAG)
        self.platform.answers = [Submit.UNKNOWN] * 9
        self.assertEqual((await self.submit()).status, "needs_you")
        self.assertEqual((await self.submit()).status, "needs_you")
        self.assertEqual(len(self.platform.sent), 1, "never sent again without the operator")
        self.assertEqual(self.db.submission("1", FLAG)["status"], "unknown")
        self.platform.answers = [Submit.CORRECT]
        self.assertEqual((await self.submit(manual=True)).status, "correct")

    # platform states -------------------------------------------------------------------
    async def test_rate_limit_backs_off_and_is_not_wrong(self):
        self.limit(2)
        self.run_cmd("x", FLAG)
        self.platform.answers = [SubmitResult(Submit.RATE_LIMITED, retry_after=7), Submit.RATE_LIMITED, Submit.CORRECT]
        self.assertEqual((await self.submit()).status, "correct")
        self.assertEqual(self.sleeps, [7, 20])
        self.assertEqual(self.db.get("gate:cooldown:1", 0), 0)

    async def test_pause_holds_the_whole_queue(self):
        self.run_cmd("x", FLAG)
        self.run_cmd("x", FLAG, cid="2")
        self.platform.answers = [Submit.PAUSED, Submit.PAUSED, Submit.CORRECT, Submit.CORRECT]
        await asyncio.gather(self.submit(), self.submit(cid="2"))
        self.assertEqual([c for c, _ in self.platform.sent], ["1", "1", "1", "2"])
        self.assertEqual(self.sleeps, [30, 60])
        self.assertEqual([e.data["level"] for e in self.events if e.kind == "notice"], ["warning", "warning", "info"])

    async def test_unknown_checks_solved_before_resending(self):
        self.run_cmd("x", FLAG)
        self.platform.answers = [TimeoutError(FLAG)]
        self.platform.solved = True
        with self.assertLogs("ctfsolve.play.gate") as logs:
            self.assertEqual((await self.submit()).status, "already_solved")
        self.assertNotIn(BODY, "".join(logs.output))
        self.assertEqual(len(self.platform.sent), 1)

    async def test_unknown_retries_are_bounded(self):
        self.run_cmd("x", FLAG)
        self.platform.answers = [Submit.UNKNOWN] * 20
        self.assertEqual((await self.submit()).status, "unknown")
        self.assertEqual((len(self.platform.sent), self.platform.solved_checks), (3, 3))

    async def test_unknown_is_not_resent_while_the_solved_check_fails(self):
        self.run_cmd("x", FLAG)
        self.platform.answers = [Submit.UNKNOWN]
        self.platform.solved = OSError()
        self.assertEqual((await self.submit()).status, "unknown")
        self.assertEqual(len(self.platform.sent), 1)

    async def test_auth_reconnects_once(self):
        self.run_cmd("x", FLAG)
        self.platform.answers = [Submit.AUTH, Submit.AUTH]
        self.assertEqual((await self.submit()).status, "auth")
        self.assertEqual((self.platform.connects, len(self.platform.sent)), (1, 2))
        self.assertEqual([e.data["level"] for e in self.events if e.kind == "notice"], ["error"])
        self.platform.answers = [Submit.AUTH, Submit.ALREADY]
        self.assertEqual((await self.submit()).status, "already_solved")
        self.assertEqual(self.platform.solved_checks, 0, "an undelivered flag needs no solved check")

    async def test_callbacks_run_unlocked_and_failures_are_contained(self):
        self.run_cmd("x", FLAG)
        self.run_cmd("x", FLAG, cid="2")
        self.platform.answers = [Submit.CORRECT, Submit.CORRECT]
        seen = []

        def broken(*a):
            raise RuntimeError(FLAG)

        async def slow(cid, flag, source):
            if cid == "1":
                await self.submit(cid="2")      # would deadlock if a lock were still held
            seen.append(cid)
        self.gate.on_solved(broken)
        self.gate.on_solved(slow)
        await asyncio.wait_for(self.submit(), 2)
        self.assertEqual(seen, ["2", "1"])

    # secrecy ------------------------------------------------------------------------------
    async def test_plaintext_never_reaches_the_bus(self):
        self.limit(4)
        self.run_cmd("x", FLAG + "lactf{another_one}lactf{third_one}")
        await self.submit("lactf{invented_flag}")
        self.platform.answers = [Submit.PAUSED, Submit.RATE_LIMITED, Submit.WRONG, Submit.UNKNOWN]
        await self.submit()
        await self.submit("lactf{another_one}")
        await self.submit("lactf{third_one}")
        self.run_cmd("x", FLAG, cid="2")
        self.platform.answers = [Submit.CORRECT]
        await self.submit(cid="2")
        text = repr(self.events)
        self.assertTrue({"submit", "solved", "notice", "chal", "log"} <= {e.kind for e in self.events})
        for body in (BODY, "another_one", "third_one", "invented_flag"):
            self.assertNotIn(body, text)
        self.assertNotIn("third_one", self.db.state("1")["reason"])


if __name__ == "__main__":
    unittest.main()
