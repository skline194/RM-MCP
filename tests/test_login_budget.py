"""Login accounting: no local cap, count only granted logins, short cool-down after RM's limit signal. No RM calls."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from rm_mcp import client as client_mod
from rm_mcp.client import RMAuthError, RMClient

CREDS = {"base_url": "https://example.invalid", "username": "u", "password": "p", "partner_token": ""}
LIMIT_TEXT = "You have reached the maximum number of times you can log in"


def _ok():
    resp = mock.Mock(status_code=200, text='"tok"')
    resp.json.return_value = "tok"
    return resp


def _limit():
    return mock.Mock(status_code=400, text=LIMIT_TEXT)


class LoginAccountingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = Path(self.tmp.name) / "token.json"
        self.state = Path(self.tmp.name) / "token.json.logins.json"
        self.p = mock.patch("rm_mcp.client.TOKEN_CACHE_PATH", self.cache)
        self.p.start()

    def tearDown(self):
        self.p.stop()
        self.tmp.cleanup()

    def _client(self, *responses):
        c = RMClient(CREDS)
        c._session.post = mock.Mock(side_effect=list(responses) if responses else None, return_value=_ok())
        return c

    def test_no_local_cap_even_with_old_env_setting(self):
        # The VPS still has RM_MAX_LOGINS_PER_DAY=4 until it is removed; it must be ignored.
        with mock.patch.dict("os.environ", {"RM_MAX_LOGINS_PER_DAY": "4"}):
            c = self._client()
            for _ in range(15):
                c.authorize(force=True)
        self.assertEqual(c._session.post.call_count, 15)
        self.assertEqual(client_mod.logins_granted_today(), 15)

    def test_count_increments_only_when_granted(self):
        c = self._client(_ok(), mock.Mock(status_code=500, text="boom"), _ok())
        c.authorize(force=True)
        with self.assertRaises(RMAuthError):
            c.authorize(force=True)
        self.assertEqual(client_mod.logins_granted_today(), 1)  # the 500 was not counted
        c.authorize(force=True)
        self.assertEqual(client_mod.logins_granted_today(), 2)
        data = json.loads(self.state.read_text())
        self.assertEqual(set(data), {"date", "count"})  # no credentials stored

    def test_empty_token_response_is_not_counted(self):
        empty = mock.Mock(status_code=200, text='""')
        empty.json.return_value = ""
        c = self._client(empty)
        with self.assertRaises(RMAuthError):
            c.authorize(force=True)
        self.assertEqual(client_mod.logins_granted_today(), 0)

    def test_count_shared_across_clients_and_resets_on_new_day(self):
        self._client().authorize(force=True)
        self._client().authorize(force=True)
        self.assertEqual(client_mod.logins_granted_today(), 2)
        self.state.write_text(json.dumps({"date": "2000-01-01", "count": 99}))
        self.assertEqual(client_mod.logins_granted_today(), 0)
        self._client().authorize(force=True)
        self.assertEqual(json.loads(self.state.read_text())["count"], 1)

    def test_cached_token_does_not_log_in(self):
        c = self._client()
        c.authorize()
        for _ in range(5):
            self._client().authorize()
        self.assertEqual(c._session.post.call_count, 1)

    def test_rm_limit_signal_pauses_further_logins_without_calling_rm(self):
        c = self._client(_limit())
        with self.assertRaises(RMAuthError) as first:
            c.authorize(force=True)
        self.assertIn("login limit", str(first.exception))
        self.assertGreater(client_mod.limit_cooldown_seconds_left(), 0)
        self.assertEqual(client_mod.logins_granted_today(), 0)
        # A burst of later calls (other clients too) does not reach RM.
        for other in (c, self._client(), self._client()):
            with self.assertRaises(RMAuthError) as again:
                other.authorize(force=True)
            self.assertIn("Not asking for another key", str(again.exception))
        self.assertEqual(c._session.post.call_count, 1)

    def test_cooldown_ends_and_rm_decides_again(self):
        c = self._client(_limit(), _ok())
        with self.assertRaises(RMAuthError):
            c.authorize(force=True)
        real_time = time.time
        with mock.patch("rm_mcp.client.time.time", lambda: real_time() + client_mod.LIMIT_COOLDOWN_SECONDS + 1):
            self.assertEqual(client_mod.limit_cooldown_seconds_left(), 0)
            self.assertEqual(c.authorize(force=True), "tok")
        self.assertEqual(c._session.post.call_count, 2)
        self.assertEqual(client_mod.logins_granted_today(), 1)
        self.assertNotIn("limit_until", json.loads(self.state.read_text()))

    def test_cooldown_survives_a_new_utc_day_but_is_short(self):
        self.state.write_text(json.dumps({"date": "2000-01-01", "count": 7, "limit_until": time.time() + 30}))
        self.assertEqual(client_mod.logins_granted_today(), 0)
        self.assertGreater(client_mod.limit_cooldown_seconds_left(), 0)
        self.assertLessEqual(client_mod.LIMIT_COOLDOWN_SECONDS, 120)

    def test_other_auth_errors_do_not_start_a_cooldown(self):
        c = self._client(mock.Mock(status_code=401, text="bad password"), _ok())
        with self.assertRaises(RMAuthError):
            c.authorize(force=True)
        self.assertEqual(client_mod.limit_cooldown_seconds_left(), 0)
        c.authorize(force=True)
        self.assertEqual(c._session.post.call_count, 2)

    def test_auth_status_reports_count_and_cooldown(self):
        c = self._client(_ok())
        c.authorize(force=True)
        status = c.auth_status()
        self.assertEqual(status["logins_granted_today_utc"], 1)
        self.assertEqual(status["login_cooldown_seconds_left"], 0)
