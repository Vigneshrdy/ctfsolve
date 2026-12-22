"""Flag format, placeholders, encoded search, masking, and linear time on hostile input."""

import base64
import codecs
import re
import time
import unittest

from ctfsolve.play.flags import GENERIC, derive_pattern, find_flags, is_placeholder, mask
from ctfsolve.play.types import Chal

FLAG = "lactf{s0me_r3al_flag}"
PATTERN = derive_pattern("Flags look like lactf{...}")


class DeriveTest(unittest.TestCase):
    def test_formats_as_events_write_them(self):
        for text, flag in (("Flag Format : sherlockdgdg{}", "sherlockdgdg{a b!}"),
                           ("All flags look like lactf{...}.", FLAG),
                           ("Wrapped as `flag{...}`", "flag{x1y2}"),
                           (r"flag regex: actf\{[a-z]+\}", "actf{abc}"),
                           ("Flag format: sdctf{[A-Z]{5}}", "sdctf{ABCDE}")):
            with self.subTest(text=text):
                pattern = derive_pattern(text, None)
                self.assertIsNot(pattern, GENERIC)
                self.assertTrue(pattern.fullmatch(flag))
                self.assertFalse(pattern.fullmatch("other{abcdef}"))

    def test_challenge_text_wins_over_event_text(self):
        chal = Chal("1", "a", description="For this one the flag format is KEY{...}")
        self.assertTrue(derive_pattern("lactf{...}", chal).fullmatch("KEY{abc}"))
        self.assertFalse(derive_pattern("lactf{...}", chal).fullmatch(FLAG))

    def test_generic_fallback(self):
        for text in ("", "No format here", "h1.flag{color:red;}", r"flag = \frac{a}"):
            with self.subTest(text=text):
                self.assertIs(derive_pattern(text, Chal("1", "a")), GENERIC)
        self.assertTrue(GENERIC.fullmatch(FLAG))
        self.assertFalse(GENERIC.search("int main() { return 0; }"))


class PlaceholderTest(unittest.TestCase):
    def test_placeholders(self):
        for body in ("...", "", "fake_flag", "f4k3_fl4g", "flag", "xxxx", "your_flag_here", "placeholder", "REDACTED",
                     "test", "this_is_a_fake_flag", "not_the_real_flag", "[a-z0-9_]+", "<flag>", "%s", "AAAAAAA",
                     "fake_flag_for_testing"):
            with self.subTest(body=body):
                self.assertTrue(is_placeholder(f"CTF{{{body}}}"))

    def test_real_flags(self):
        for body in ("s0me_r3al_flag", "fake_news_travels_fast", "this_is_the_flag", "test_your_might", "1337",
                     "deadbeef", "xor_is_not_encryption"):
            with self.subTest(body=body):
                self.assertFalse(is_placeholder(f"CTF{{{body}}}"))


class FindTest(unittest.TestCase):
    def test_every_form(self):
        raw = FLAG.encode()
        wrapped = base64.b64encode(b"some leading text to wrap the line " + raw + b" and a tail" * 5)
        forms = {
            "raw": b"\x00\xff" + raw + b"\x01",
            "utf-16-le": b"\x01" + FLAG.encode("utf-16-le"),
            "utf-16-be": FLAG.encode("utf-16-be"),
            "base64": b"x=" + base64.b64encode(raw),
            "base64 unpadded": base64.b64encode(raw + b"!").rstrip(b"="),
            "base64 glued": b"ab" + base64.b64encode(raw),
            "base64 wrapped": b"\n".join(wrapped[i:i + 20] for i in range(0, len(wrapped), 20)),
            "hex": raw.hex().encode(),
            "hex odd": b"a" + raw.hex().upper().encode(),
            "hex spaced": raw.hex(" ").encode(),
            "hex escaped": "".join(f"\\x{b:02x}" for b in raw).encode(),
            "rot13": codecs.encode(FLAG, "rot13").encode(),
        }
        for name, data in forms.items():
            with self.subTest(form=name):
                self.assertEqual(find_flags(data, PATTERN), [FLAG])

    def test_generic_does_not_report_rot13_of_everything(self):
        self.assertEqual(find_flags(b"picoCTF{abcdef}", GENERIC), ["picoCTF{abcdef}"])
        self.assertIn("flag{abcdef}", find_flags(b"synt{nopqrs}", GENERIC))

    def test_linear_time_on_hostile_input(self):
        size = 4_000_000
        for unit in (b"a", b"{", b"lactf{", b"lactf{a", b"66 ", b"6", b"\\x", b"A+/", b"\0", b"a{", b"\xff", b"A\n"):
            data = unit * (size // len(unit))
            for pattern in (PATTERN, GENERIC):
                with self.subTest(unit=unit, generic=pattern is GENERIC):
                    start = time.perf_counter()
                    find_flags(data, pattern)
                    self.assertLess(time.perf_counter() - start, 15)

    def test_derive_and_placeholder_are_linear(self):
        start = time.perf_counter()
        for unit in ("flag{", "a", "a{b", "flag\\"):
            derive_pattern(unit * 300_000)
        for unit in ("test", "a", "an", "_", "fake_", "ff"):
            is_placeholder("f{" + unit * 300_000 + "!}")
            is_placeholder("f{" + (unit * 100)[:95] + "q}")
        self.assertLess(time.perf_counter() - start, 15)


class MaskTest(unittest.TestCase):
    def test_no_body_characters(self):
        self.assertEqual(mask(FLAG), "lactf{***} (14 chars)")
        self.assertEqual(mask("hunter2"), "{***} (7 chars)")
        self.assertNotIn("secret", mask("the secret is{x}"))


if __name__ == "__main__":
    unittest.main()
