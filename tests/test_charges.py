"""Offline tests for rm_list_charge_types, rm_create_charge and charge_guard.

The HTTP layer is mocked. Nothing here may call Rent Manager.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest import mock

import rm_mcp.charges as charges
import rm_mcp.remote as remote
import rm_mcp.server as server_module
from rm_mcp.charge_guard import (
    MAX_CHARGE_LINES,
    ChargeBlockedError,
    charge_write_block_reason,
)
from rm_mcp.client import RMClient
from rm_mcp.writes import policy_block_reason

from test_write_guardrails import _CREDS, _ENV_KEYS, BASE, TOKEN, FakeResponse, Transport

TENANT = {
    "TenantID": 4162,
    "Name": "Vestis Services LLC",
    "Status": "Current",
    "Leases": [{"LeaseID": 4162, "TenantID": 4162, "UnitID": 1143, "PropertyID": 810, "MoveOutDate": None}],
}
CREGAS = {
    "ChargeTypeID": 77,
    "Name": "CREGAS",
    "Description": "CRE Natural Gas",
    "GLAccountID": 501,
    "IsActive": True,
    "DefaultAmount": 0,
    "IsCam": True,
    "GLAccount": {"GLAccountID": 501, "Name": "CRE-Natural Gas", "Reference": "4506"},
}
GL_ROWS = [{"GLAccountID": 501, "Name": "CRE-Natural Gas", "Reference": "4506", "IsActive": True}]
UNIT = {"UnitID": 1143, "Name": "Suite 1", "PropertyID": 810}
# Seven placeholder lines that add up to 216.32 (the real line amounts are not known yet).
SEVEN = [
    {"amount": "30.00", "transaction_date": f"2026-0{m}-15", "comment": f"Citizens gas line {m}"}
    for m in range(1, 7)
] + [{"amount": "36.32", "transaction_date": "2026-07-15", "comment": "Citizens gas line 7"}]


def rm_error(status: int, text: str = "boom") -> FakeResponse:
    return FakeResponse(status, None, text=text)


class AmountDateTests(unittest.TestCase):
    def test_amounts(self) -> None:
        self.assertEqual(charges.parse_amount("216.32"), Decimal("216.32"))
        self.assertEqual(charges.parse_amount(216.32), Decimal("216.32"))
        self.assertEqual(charges.parse_amount("$1,216.3"), Decimal("1216.30"))
        for bad in (0, -1, "-0.01", 0.001, "12.345", True, None, "", "abc", float("nan"), float("inf"), 100000.01):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    charges.parse_amount(bad)

    def test_dates(self) -> None:
        self.assertEqual(charges.parse_date("2026-12-01"), date(2026, 12, 1))
        self.assertEqual(charges.parse_date("2026-12-01T00:00:00"), date(2026, 12, 1))
        for bad in ("", "12/01/2026", "2026-02-30", "2026-13-01", "soon"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    charges.parse_date(bad)

    def test_line_specs(self) -> None:
        specs = charges.parse_line_specs(
            charge_type="CREGAS", transaction_date="2026-12-01", comment="gas", lines_json=json.dumps(SEVEN[:2] + [{"amount": 5}])
        )
        self.assertEqual([str(s.amount) for s in specs], ["30.00", "30.00", "5.00"])
        self.assertEqual(specs[2].comment, "gas")
        self.assertEqual(specs[2].transaction_date, date(2026, 12, 1))
        with self.assertRaisesRegex(ValueError, "not both"):
            charges.parse_line_specs(charge_type="X", amount=1, comment="c", transaction_date="2026-01-01", lines_json="[{}]")
        with self.assertRaisesRegex(ValueError, "At most 50"):
            charges.parse_line_specs(
                charge_type="X", comment="c", transaction_date="2026-01-01",
                lines_json=json.dumps([{"amount": 1}] * (MAX_CHARGE_LINES + 1)),
            )
        charges.parse_line_specs(
            charge_type="X", comment="c", transaction_date="2026-01-01",
            lines_json=json.dumps([{"amount": 1}] * MAX_CHARGE_LINES),
        )
        with self.assertRaisesRegex(ValueError, "unknown fields"):
            charges.parse_line_specs(charge_type="X", comment="c", transaction_date="2026-01-01", lines_json='[{"amount":1,"IsClosed":true}]')
        with self.assertRaisesRegex(ValueError, "comment is required"):
            charges.parse_line_specs(charge_type="X", amount=1, transaction_date="2026-01-01")
        with self.assertRaisesRegex(ValueError, "charge_type"):
            charges.parse_line_specs(amount=1, comment="c", transaction_date="2026-01-01")
        with self.assertRaisesRegex(ValueError, "greater than 0"):
            charges.parse_line_specs(charge_type="X", amount=0, comment="c", transaction_date="2026-01-01")


class ChargeGuardTests(unittest.TestCase):
    LINE = {"AccountID": 1, "ChargeTypeID": 2, "Amount": 5.0, "TransactionDate": "2026-01-01", "Comment": "x"}

    def test_allowed_shape(self) -> None:
        self.assertIsNone(charge_write_block_reason("POST", "/Charges", json_body=[dict(self.LINE)]))
        self.assertIsNone(charge_write_block_reason("GET", "/Charges/9"))
        self.assertIsNone(charge_write_block_reason("POST", "/Units/7/UserDefinedValues", json_body={"x": 1}))

    def test_everything_else_with_charges_is_refused(self) -> None:
        line = dict(self.LINE)
        cases = [
            ("DELETE", "/Charges/9", None, None),
            ("DELETE", "/Charges", None, {"ids": "9"}),
            ("PUT", "/Charges/9", [line], None),
            ("POST", "/Charges/9/ConvertChargeToCredit", [line], None),
            ("POST", "/Charges/9/Allocations", [line], None),
            ("POST", "/Tenants/1/Charges", [line], None),
            ("POST", "/ChargeTypes", [{"Name": "X"}], None),
            ("POST", "/Charges", [line], {"saveOptions": "IgnoreHardClose"}),
            ("POST", "/Charges?saveOptions=IgnoreHardClose", [line], None),
            ("POST", "/Charges", [{**line, "ChargeID": 5}], None),
            ("POST", "/Charges", [{**line, "ID": 5}], None),
            ("POST", "/Charges", [{**line, "Amount": 0}], None),
            ("POST", "/Charges", [{**line, "Amount": -5}], None),
            ("POST", "/Charges", [{**line, "Amount": "5"}], None),
            ("POST", "/Charges", [{**line, "Amount": True}], None),
            ("POST", "/Charges", [{**line, "Amount": 100000.01}], None),
            ("POST", "/Charges", [{**line, "ChargeTypeID": 0}], None),
            ("POST", "/Charges", [{k: v for k, v in line.items() if k != "AccountID"}], None),
            ("POST", "/Charges", [{**line, "IsVoid": True}], None),
            ("POST", "/Charges", [line] * (MAX_CHARGE_LINES + 1), None),
            ("POST", "/Charges", [], None),
            ("POST", "/Charges", line, None),
            ("POST", "/Charges", None, None),
        ]
        for method, path, body, params in cases:
            with self.subTest(method=method, path=path, params=params, body=str(body)[:60]):
                self.assertTrue(charge_write_block_reason(method, path, json_body=body, params=params))

    def test_policy_and_client_both_enforce(self) -> None:
        plan = [{"method": "POST", "path": "/Charges/9/ConvertChargeToCredit", "json_body": [dict(self.LINE)]}]
        self.assertIn("Blocked", policy_block_reason(plan) or "")
        plan = [{"method": "POST", "path": "/Charges", "json_body": [{**self.LINE, "Amount": -3}]}]
        self.assertIn("Amount", policy_block_reason(plan) or "")
        client = RMClient(dict(_CREDS))
        calls: list[Any] = []
        client._session.request = lambda *a, **k: calls.append(a) or FakeResponse(200, [])  # type: ignore[method-assign]
        client._token = TOKEN
        with self.assertRaises(ChargeBlockedError):
            client.request("DELETE", "/Charges/9")
        with self.assertRaises(ChargeBlockedError):
            client.request("POST", "/Charges", json_body=[{**self.LINE, "Amount": -1}])
        self.assertEqual(calls, [])

    def test_remote_offers_both_charge_tools(self) -> None:
        # Steve approved exposing rm_create_charge remotely on 2026-12-14.
        self.assertNotIn("rm_create_charge", remote.FINANCIAL_TOOLS)
        self.assertNotIn("rm_create_charge", remote.REMOTE_EXCLUDED_TOOLS)
        self.assertNotIn("rm_list_charge_types", remote.REMOTE_EXCLUDED_TOOLS)


class ChargeToolBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.audit = Path(self.tmp.name) / "audit.jsonl"
        self.cache_path = Path(self.tmp.name) / "token.json"
        self._env = {key: os.environ.pop(key, None) for key in _ENV_KEYS}
        os.environ["RM_ATTRIBUTION_NOTES"] = "0"
        self._patches = [
            mock.patch("rm_mcp.writes.AUDIT_PATH", self.audit),
            mock.patch("rm_mcp.client.TOKEN_CACHE_PATH", self.cache_path),
        ]
        for p in self._patches:
            p.start()
        self.transport = Transport()
        self._saved_client = server_module._client
        client = RMClient(dict(_CREDS))
        self.transport.install(client)
        self.cache_path.write_text(json.dumps({"token": TOKEN, "ts": 1}))
        client._token = TOKEN
        server_module._client = client
        self.tenants: list[Any] = [TENANT]
        self.leases: list[Any] = []
        self.types: list[Any] = [CREGAS]
        self.units: list[Any] = [UNIT]
        self.ledger: list[Any] = []
        self.embed_status: int | None = None  # make ChargeTypes?embeds=GLAccount fail
        self.post_status = 200
        self.transport.on_auth = lambda *a, **k: (_ for _ in ()).throw(AssertionError("login"))
        self.transport.on_api = self.api

    def tearDown(self) -> None:
        server_module._client = self._saved_client
        for p in reversed(self._patches):
            p.stop()
        for key, value in self._env.items():
            if value is not None:
                os.environ[key] = value
            else:
                os.environ.pop(key, None)
        self.tmp.cleanup()

    def api(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        path = url[len(BASE):]
        params = kwargs.get("params") or {}
        if method.upper() == "GET":
            if path == "/Tenants":
                return FakeResponse(200, self.tenants)
            if path == "/Leases":
                return FakeResponse(200, self.leases)
            if path == "/Units":
                return FakeResponse(200, self.units)
            if path == "/GLAccounts":
                return FakeResponse(200, GL_ROWS)
            if path == "/Charges":
                return FakeResponse(200, self.ledger)
            if path == "/ChargeTypes":
                if params.get("embeds") and self.embed_status:
                    return rm_error(self.embed_status)
                rows = [dict(t) for t in self.types]
                if not params.get("embeds"):
                    for r in rows:
                        r.pop("GLAccount", None)
                filt = str(params.get("filters") or "")
                if filt.startswith("Name,eq,"):
                    rows = [r for r in rows if r["Name"].lower() == filt[8:].lower()]
                if filt.startswith("ChargeTypeID,eq,"):
                    rows = [r for r in rows if str(r["ChargeTypeID"]) == filt[16:]]
                return FakeResponse(200, rows)
            raise AssertionError(f"unexpected GET {path}")
        if path == "/Charges":
            if self.post_status != 200:
                return rm_error(self.post_status, "Insufficient privileges: Receivables > Charges > Add")
            body = kwargs.get("json")
            return FakeResponse(200, [{"ChargeID": 9000 + i, **b} for i, b in enumerate(body)])
        raise AssertionError(f"unexpected {method} {path}")

    def writes(self) -> list[dict[str, Any]]:
        return [c for c in self.transport.calls if c["method"] != "GET"]

    def call(self, **kw: Any) -> dict[str, Any]:
        base = dict(tenant_id=4162, charge_type="CREGAS", transaction_date="2026-12-01", comment="Citizens gas")
        base.update(kw)
        return json.loads(server_module.rm_create_charge(**base))

    def audit_events(self) -> list[dict[str, Any]]:
        if not self.audit.exists():
            return []
        return [json.loads(line) for line in self.audit.read_text().splitlines() if line.strip()]


class ChargeTypeLookupTests(ChargeToolBase):
    def test_lookup_by_code_one_call_with_gl(self) -> None:
        raw = json.loads(server_module.rm_list_charge_types(code="cregas"))
        self.assertTrue(raw["ok"], raw)
        row = raw["data"][0]
        self.assertEqual(
            (row["charge_type_id"], row["code"], row["description"], row["gl_account_id"], row["gl_account_number"], row["gl_account_name"]),
            (77, "CREGAS", "CRE Natural Gas", 501, "4506", "CRE-Natural Gas"),
        )
        self.assertIn("embeds=GLAccount", raw["meta"]["lookup_pattern"])
        gets = [c for c in self.transport.calls if c["method"] == "GET"]
        self.assertEqual(len(gets), 1)
        self.assertEqual(gets[0]["kwargs"]["params"]["filters"], "Name,eq,cregas")

    def test_query_matches_description_and_gl(self) -> None:
        self.assertEqual(len(json.loads(server_module.rm_list_charge_types(query="natural gas"))["data"]), 1)
        self.assertEqual(len(json.loads(server_module.rm_list_charge_types(query="4506"))["data"]), 1)
        self.assertEqual(json.loads(server_module.rm_list_charge_types(query="water"))["data"], [])

    def test_embed_rejected_falls_back_to_join(self) -> None:
        self.embed_status = 500
        raw = json.loads(server_module.rm_list_charge_types(code="CREGAS"))
        self.assertTrue(raw["ok"], raw)
        self.assertEqual(raw["data"][0]["gl_account_number"], "4506")
        self.assertIn("joined in Python", raw["meta"]["lookup_pattern"])

    def test_permission_error_is_not_hidden_by_a_fallback(self) -> None:
        self.embed_status = 403
        raw = json.loads(server_module.rm_list_charge_types(code="CREGAS"))
        self.assertFalse(raw["ok"])
        self.assertEqual(raw["error"]["status"], 403)
        self.assertEqual(len([c for c in self.transport.calls if c["method"] == "GET"]), 1)

    def test_inactive_hidden_unless_asked(self) -> None:
        self.types = [{**CREGAS, "IsActive": False}]
        self.assertEqual(json.loads(server_module.rm_list_charge_types(code="CREGAS"))["data"], [])
        self.assertEqual(len(json.loads(server_module.rm_list_charge_types(code="CREGAS", active_only=False))["data"]), 1)


class CreateChargeTests(ChargeToolBase):
    def test_dry_run_seven_lines_preview(self) -> None:
        raw = self.call(lines_json=json.dumps(SEVEN), lease_id=4162, expected_gl_account="4506", requested_by="lucy", approved_by="steve")
        self.assertTrue(raw["ok"], raw)
        data = raw["data"]
        self.assertTrue(data["dry_run"])
        self.assertEqual(self.writes(), [])
        prev = data["preview"]
        self.assertEqual(prev["line_count"], 7)
        self.assertEqual(prev["total"], "216.32")
        self.assertEqual(prev["tenant"]["name"], "Vestis Services LLC")
        self.assertEqual(prev["lease_id"], 4162)
        first = prev["lines"][0]
        self.assertEqual(
            (first["charge_type_code"], first["gl_account_number"], first["gl_account_id"], first["unit_id"], first["unit_name"], first["property_id"]),
            ("CREGAS", "4506", 501, 1143, "Suite 1", 810),
        )
        self.assertTrue(first["unit_defaulted"])
        sent = data["would_send"][0]
        self.assertEqual(sent["path"], "/Charges")
        self.assertEqual(len(sent["json_body"]), 7)
        self.assertEqual(sent["json_body"][6]["Amount"], 36.32)
        self.assertEqual(self.audit_events()[-1]["result"], "dry_run")

    def test_dry_run_is_default_and_lease_only_resolves_tenant(self) -> None:
        self.leases = [{"LeaseID": 4162, "TenantID": 4162}]
        raw = json.loads(server_module.rm_create_charge(lease_id=4162, charge_type="77", amount=10, transaction_date="2026-12-01", comment="c"))
        self.assertTrue(raw["ok"], raw)
        self.assertTrue(raw["data"]["dry_run"])
        self.assertEqual(raw["data"]["preview"]["tenant"]["tenant_id"], 4162)
        self.assertEqual(self.writes(), [])

    def test_validation_errors_never_send(self) -> None:
        cases = {
            "zero": dict(amount=0),
            "negative": dict(amount=-5),
            "three decimals": dict(amount=1.005),
            "bad date": dict(amount=5, transaction_date="2026-02-30"),
            "no comment": dict(amount=5, comment=""),
            "unknown type": dict(amount=5, charge_type="NOPE"),
            "unit not on tenant": dict(amount=5, unit_id=999),
            "wrong gl": dict(amount=5, expected_gl_account="4311"),
            "too many lines": dict(amount=None, lines_json=json.dumps([{"amount": 1}] * 51)),
            "amount and lines": dict(amount=5, lines_json='[{"amount":1}]'),
            "no tenant": dict(amount=5, tenant_id=None),
        }
        for name, kw in cases.items():
            with self.subTest(name):
                for dry in (True, False):
                    raw = self.call(dry_run=dry, approved_by="steve", requested_by="lucy", idempotency_key=f"k-{name}-{dry}", **kw)
                    self.assertFalse(raw["ok"], raw)
        self.assertEqual(self.writes(), [])

    def test_unit_must_belong_to_lease_and_tenant_match(self) -> None:
        self.tenants = [{**TENANT, "Leases": TENANT["Leases"] + [{"LeaseID": 5000, "TenantID": 4162, "UnitID": 2000, "PropertyID": 810}]}]
        raw = self.call(amount=5, lease_id=4162, unit_id=2000)
        self.assertFalse(raw["ok"])
        self.assertIn("not on lease 4162", raw["error"]["message"])
        raw = self.call(amount=5, unit_id=2000)  # tenant level: either lease unit is fine
        self.assertTrue(raw["ok"], raw)
        raw = self.call(amount=5)  # two active units and no unit_id
        self.assertFalse(raw["ok"])
        self.assertIn("unit_id is required", raw["error"]["message"])
        self.leases = [{"LeaseID": 777, "TenantID": 31}]
        raw = self.call(amount=5, lease_id=777)
        self.assertFalse(raw["ok"])
        self.assertIn("belongs to tenant 31", raw["error"]["message"])

    def test_inactive_charge_type_refused(self) -> None:
        self.types = [{**CREGAS, "IsActive": False}]
        raw = self.call(amount=5)
        self.assertFalse(raw["ok"])
        self.assertIn("inactive", raw["error"]["message"])

    def test_live_needs_both_names_and_sends_nothing_without_them(self) -> None:
        for requested, approved, code in (("lucy", "", "approval_required"), ("", "steve", "requester_required"), ("  ", "  ", "approval_required")):
            raw = self.call(amount=5, dry_run=False, requested_by=requested, approved_by=approved, idempotency_key=f"n-{requested}-{approved}")
            self.assertFalse(raw["ok"], raw)
            self.assertEqual(raw["error"]["code"], code)
        self.assertEqual(self.writes(), [])

    def test_live_batch_is_one_post_and_is_audited(self) -> None:
        raw = self.call(lines_json=json.dumps(SEVEN), dry_run=False, requested_by="Pat", approved_by="Steve", idempotency_key="gas-vestis-1")
        self.assertTrue(raw["ok"], raw)
        calls = self.writes()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["method"], "POST")
        self.assertEqual(calls[0]["url"], BASE + "/Charges")
        self.assertEqual(len(calls[0]["kwargs"]["json"]), 7)
        self.assertFalse(calls[0]["kwargs"].get("params"))
        self.assertEqual(raw["data"]["entity_ids"].get("ChargeID"), 9000)
        self.assertEqual(len(raw["data"]["entity_ids"]["ChargeIDs"]), 7)
        events = [e for e in self.audit_events() if e.get("idempotency_key") == "gas-vestis-1"]
        self.assertEqual(sorted(e["result"] for e in events), ["committed", "pending", "sent"])
        committed = next(e for e in events if e["result"] == "committed")
        self.assertEqual(committed["requested_by"], "Pat")
        self.assertEqual(committed["approved_by"], "Steve")
        self.assertEqual(committed["action"], "create_charge")
        self.assertEqual(committed["meta"]["total"], "216.32")
        self.assertEqual(committed["target_ids"]["tenant_id"], 4162)
        # same key again: replay, no second POST
        again = self.call(lines_json=json.dumps(SEVEN), dry_run=False, requested_by="Pat", approved_by="Steve", idempotency_key="gas-vestis-1")
        self.assertTrue(again["ok"], again)
        self.assertTrue(again["data"]["idempotent_replay"])
        self.assertEqual(len(self.writes()), 1)

    def test_replay_still_works_after_the_charge_is_on_the_ledger(self) -> None:
        kw = dict(amount=5, dry_run=False, requested_by="a", approved_by="b", idempotency_key="replay-ledger")
        self.assertTrue(self.call(**kw)["ok"])
        self.ledger = [{"ChargeID": 9000, "Amount": 5.0, "TransactionDate": "2026-12-01T00:00:00", "Comment": "Citizens gas", "ChargeTypeID": 77}]
        again = self.call(**kw)
        self.assertTrue(again["ok"], again)
        self.assertTrue(again["data"]["idempotent_replay"])
        self.assertEqual(len(self.writes()), 1)
        # a new key for the same charge is refused as a duplicate
        other = self.call(**{**kw, "idempotency_key": "replay-ledger-2"})
        self.assertFalse(other["ok"])
        self.assertEqual(other["error"]["code"], "duplicate_charge")

    def test_self_approval_is_allowed(self) -> None:
        raw = self.call(amount=5, dry_run=False, requested_by="Steve", approved_by="Steve", idempotency_key="self")
        self.assertTrue(raw["ok"], raw)

    def test_one_request_per_line(self) -> None:
        raw = self.call(lines_json=json.dumps(SEVEN[:3]), one_request_per_line=True, dry_run=False, requested_by="a", approved_by="b", idempotency_key="per-line")
        self.assertTrue(raw["ok"], raw)
        self.assertEqual([len(c["kwargs"]["json"]) for c in self.writes()], [1, 1, 1])

    def test_attribution_goes_on_the_comment_and_fits(self) -> None:
        os.environ["RM_ATTRIBUTION_NOTES"] = "1"
        raw = self.call(amount=5, comment="x" * 300, dry_run=False, requested_by="Pat", approved_by="Steve", idempotency_key="attr")
        self.assertTrue(raw["ok"], raw)
        sent = self.writes()[0]["kwargs"]["json"][0]["Comment"]
        self.assertLessEqual(len(sent), 255)
        self.assertTrue(sent.endswith("Via Lucy: requested by Pat, approved by Steve"), sent)
        self.assertTrue(any("cut to" in w for w in raw["data"]["preview"]["warnings"]))

    def test_ledger_duplicate_blocks_live_not_dry_run(self) -> None:
        self.ledger = [{"ChargeID": 55, "Amount": 5.0, "TransactionDate": "2026-12-01T00:00:00", "Comment": "old", "UnitID": 1143, "ChargeTypeID": 77}]
        dry = self.call(amount=5)
        self.assertTrue(dry["ok"], dry)
        self.assertEqual(dry["data"]["preview"]["possible_duplicates_on_ledger"][0]["existing_charge_id"], 55)
        self.assertEqual(dry["data"]["preview"]["would_be_refused_if_live"][0]["code"], "duplicate_charge")
        live = self.call(amount=5, dry_run=False, requested_by="a", approved_by="b", idempotency_key="dup-1")
        self.assertFalse(live["ok"])
        self.assertEqual(live["error"]["code"], "duplicate_charge")
        self.assertEqual(self.writes(), [])
        forced = self.call(amount=5, dry_run=False, requested_by="a", approved_by="b", idempotency_key="dup-2", skip_duplicate_check=True)
        self.assertTrue(forced["ok"], forced)

    def test_identical_lines_in_one_request_block_live(self) -> None:
        twin = json.dumps([SEVEN[0], SEVEN[0]])
        live = self.call(lines_json=twin, dry_run=False, requested_by="a", approved_by="b", idempotency_key="twin")
        self.assertFalse(live["ok"])
        self.assertEqual(live["error"]["code"], "duplicate_charge_lines")
        self.assertEqual(self.writes(), [])

    def test_rm_permission_error_is_returned_as_is(self) -> None:
        self.post_status = 403
        raw = self.call(amount=5, dry_run=False, requested_by="a", approved_by="b", idempotency_key="perm")
        self.assertFalse(raw["ok"])
        self.assertEqual(raw["error"]["code"], "write_not_permitted")
        self.assertIn("Insufficient privileges", raw["error"]["body"])
        self.assertEqual(len(self.writes()), 1)  # no retry, no fallback shape
        self.assertEqual([e["result"] for e in self.audit_events() if e.get("idempotency_key") == "perm"][-1], "failed")

    def test_duplicate_lookup_permission_error_is_visible(self) -> None:
        orig = self.transport.on_api

        def api(method: str, url: str, **kw: Any) -> FakeResponse:
            if method.upper() == "GET" and url.endswith("/Charges"):
                return rm_error(403, "Forbidden")
            return orig(method, url, **kw)

        self.transport.on_api = api
        raw = self.call(amount=5)
        self.assertFalse(raw["ok"])
        self.assertEqual(raw["error"]["status"], 403)

    def test_no_tool_can_delete_void_or_reverse(self) -> None:
        names = [t.name for t in server_module.mcp._tool_manager.list_tools()]
        for name in names:
            if "charge" in name:
                for bad in ("delete", "void", "reverse", "credit", "remove", "update"):
                    self.assertNotIn(bad, name)


if __name__ == "__main__":
    unittest.main()
