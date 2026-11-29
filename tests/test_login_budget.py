"""Daily AuthorizeUser budget shared through the token cache directory. No RM calls."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from rm_mcp import client as client_mod
from rm_mcp.client import RMAuthError, RMClient

CREDS = {"base_url": "https://example.invalid", "username": "u", "password": "p", "partner_token": ""}


class LoginBudgetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = Path(self.tmp.name) / "token.json"
        self.p = mock.patch("rm_mcp.client.TOKEN_CACHE_PATH", self.cache)
        self.p.start()

    def tearDown(self):
        self.p.stop()
        self.tmp.cleanup()

    def _client(self):
        c = RMClient(CREDS)
        resp = mock.Mock(status_code=200, text='"tok"')
        resp.json.return_value = "tok"
        c._session.post = mock.Mock(return_value=resp)
        return c

    def test_budget_refuses_before_posting(self):
        with mock.patch.dict(os.environ, {"RM_MAX_LOGINS_PER_DAY": "2"}):
            c = self._client()
            c.authorize(force=True)
            c.authorize(force=True)
            with self.assertRaises(RMAuthError) as ctx:
                c.authorize(force=True)
        self.assertEqual(c._session.post.call_count, 2)
        self.assertIn("budget", str(ctx.exception))
        budget = json.loads((self.cache.parent / "token.json.logins.json").read_text())
        self.assertEqual(set(budget), {"date", "count"})  # no credentials stored

    def test_budget_shared_across_clients_and_resets_on_new_day(self):
        with mock.patch.dict(os.environ, {"RM_MAX_LOGINS_PER_DAY": "1"}):
            self._client().authorize(force=True)
            second = self._client()
            with self.assertRaises(RMAuthError):
                second.authorize(force=True)
            budget = self.cache.parent / "token.json.logins.json"
            budget.write_text(json.dumps({"date": "2000-01-01", "count": 99}))
            self._client().authorize(force=True)
        self.assertEqual(json.loads(budget.read_text())["count"], 1)

    def test_cached_token_does_not_spend_budget(self):
        with mock.patch.dict(os.environ, {"RM_MAX_LOGINS_PER_DAY": "1"}):
            c = self._client()
            c.authorize()
            for _ in range(5):
                self._client().authorize()
        self.assertEqual(c._session.post.call_count, 1)

    def test_default_and_cap(self):
        with mock.patch.dict(os.environ, {"RM_MAX_LOGINS_PER_DAY": ""}):
            self.assertEqual(client_mod._max_logins_per_day(), 8)
        with mock.patch.dict(os.environ, {"RM_MAX_LOGINS_PER_DAY": "50"}):
            self.assertEqual(client_mod._max_logins_per_day(), 10)
