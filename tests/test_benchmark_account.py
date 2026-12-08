"""Benchmark submissions use their own player account, never the admin token. No live CTFd is contacted."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bench
from ctfsolve import ctfd_participant as cp

ADMIN = "ADMIN-TOKEN-NOT-FOR-STORAGE"
PLAYER = "player-token-from-login"


class BenchmarkAccountTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Path(self._tmp.name) / "runtime" / "ctf" / "benchmark_account.json"
        self.creates = []
        self.create = self.patch("_admin_create", side_effect=lambda *a: self.creates.append(a))
        self.login = self.patch("_login_and_issue", return_value=PLAYER)
        self.valid = self.patch("_token_valid", return_value=True)
        self.reset = self.patch("_admin_reset_password")

    def tearDown(self):
        self._tmp.cleanup()

    def patch(self, attr, **kw):
        p = mock.patch.object(cp, attr, **kw)
        m = p.start()
        self.addCleanup(p.stop)
        return m

    def test_store_is_owner_only_and_never_holds_the_admin_token(self):
        token = cp.participant_token("http://x", ADMIN, self.store, name=bench.BENCH_ACCOUNT)
        self.assertEqual(token, PLAYER)
        self.assertEqual(os.stat(self.store).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(self.store.parent).st_mode & 0o777, 0o700)
        self.assertNotIn(ADMIN, self.store.read_text())
        self.assertEqual(json.loads(self.store.read_text()), {"name": bench.BENCH_ACCOUNT, "token": PLAYER})

    def test_second_call_returns_stored_token_without_creating_again(self):
        cp.participant_token("http://x", ADMIN, self.store, name=bench.BENCH_ACCOUNT)
        again = cp.participant_token("http://x", ADMIN, self.store, name=bench.BENCH_ACCOUNT)
        self.assertEqual(again, PLAYER)
        self.assertEqual(len(self.creates), 1)

    def test_stored_but_invalid_token_triggers_recreate(self):
        self.store.parent.mkdir(parents=True)
        self.store.write_text(json.dumps({"name": bench.BENCH_ACCOUNT, "token": "dead-after-restore"}))
        self.valid.return_value = False
        token = cp.participant_token("http://x", ADMIN, self.store, name=bench.BENCH_ACCOUNT)
        self.assertEqual(token, PLAYER)
        self.assertEqual(len(self.creates), 1)
        self.assertEqual(json.loads(self.store.read_text())["token"], PLAYER)

    def test_name_taken_resets_password_then_logs_in(self):
        self.create.side_effect = cp.NameTaken("taken")
        token = cp.participant_token("http://x", ADMIN, self.store, name=bench.BENCH_ACCOUNT)
        self.assertEqual(token, PLAYER)
        self.reset.assert_called_once()
        _base, admin, name, password = self.reset.call_args.args
        self.assertEqual((admin, name), (ADMIN, bench.BENCH_ACCOUNT))
        self.assertEqual(self.login.call_args.args[2], password)     # login uses the password just set
        self.assertNotIn(ADMIN, self.store.read_text())

    def test_submission_token_is_the_benchmark_player_not_the_admin(self):
        token = bench.submission_token(ADMIN, self.store)
        self.assertNotEqual(token, ADMIN)
        self.assertEqual(token, PLAYER)
        # _admin_create(base, admin_token, name, email, password): admin is used only for this creation call
        _base, _admin, name, email, _password = self.creates[0]
        self.assertEqual((name, email), ("ctfsolve-benchmark", "ctfsolve-benchmark@example.com"))


if __name__ == "__main__":
    unittest.main()
