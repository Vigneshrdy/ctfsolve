"""Participant account helpers: name lookup is by name, and only a real name-taken error is treated as one. Offline."""

import io
import json
import unittest
import urllib.error
from unittest import mock

from ctfsolve import ctfd_participant as cp


def http_error(body: dict) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("http://x/api/v1/users", 400, "Bad Request", {},
                                  io.BytesIO(json.dumps(body).encode()))


class NameTakenTest(unittest.TestCase):
    def create(self, body: dict):
        err = http_error(body)
        with mock.patch.object(cp.urllib.request, "urlopen", side_effect=err):
            cp._admin_create("http://x", "tok", "player", "p@example.com", "pw")

    def test_email_taken_400_is_not_a_name_taken(self):
        body = {"success": False, "errors": {"email": ["Email address has already been used"]}}
        with self.assertRaises(cp.AdapterError) as ctx:
            self.create(body)
        self.assertNotIsInstance(ctx.exception, cp.NameTaken)

    def test_name_taken_error_object_is_name_taken(self):
        body = {"success": False, "errors": {"name": ["User name has already been taken"]}}
        with self.assertRaises(cp.NameTaken):
            self.create(body)

    def test_name_taken_message_is_name_taken(self):
        with self.assertRaises(cp.NameTaken):
            self.create({"success": False, "message": cp.NAME_TAKEN_TEXT})

    def test_lookup_filters_by_name_field(self):
        with mock.patch.object(cp, "_admin_json", return_value={"data": []}) as call:
            with self.assertRaises(cp.AdapterError):
                cp._admin_reset_password("http://x", "tok", "player", "pw")
        path = call.call_args.args[3]
        self.assertIn("field=name", path)
        self.assertIn("q=player", path)


if __name__ == "__main__":
    unittest.main()
