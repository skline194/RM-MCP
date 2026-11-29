"""Steve's rule: agents never close a service ticket / work order.

Also covers the live-write audit trail (requested_by + approved_by) and the
'Via Lucy: requested by X, approved by Y' attribution written onto RM records.
No live Rent Manager calls: every request goes to a fake transport.
"""

from __future__ import annotations

import json
import os
import unittest
from typing import Any

from rm_mcp import remote, server as server_module, writes
from rm_mcp.close_guard import (
    CLOSE_BLOCK_MESSAGE,
    CloseBlockedError,
    status_close_reason,
    write_close_block_reason,
)

# Module import (not a class import) so its tests are not collected twice.
# Works under pytest from the repo root and under `unittest discover -s tests`.
try:
    import tests.test_write_guardrails as base
except ImportError:  # pragma: no cover - unittest discover puts tests/ on sys.path
    import test_write_guardrails as base  # type: ignore[no-redef]

BASE = base.BASE
FakeResponse = base.FakeResponse
_route_get = base._route_get
_route_post = base._route_post

STATUSES = [
    {"ServiceManagerStatusID": 1, "Name": "Open"},
    {"ServiceManagerStatusID": 2, "Name": "In Progress"},
    {"ServiceManagerStatusID": 3, "Name": "Closed"},
    {"ServiceManagerStatusID": 4, "Name": "Cancelled"},
    {"ServiceManagerStatusID": 5, "Name": "Close Pending"},
    {"ServiceManagerStatusID": 6, "Name": "VOID"},
    {"ServiceManagerStatusID": 7, "Name": "Ready to Bill"},
    {"ServiceManagerStatusID": 8, "Name": "Completed"},
    {"ServiceManagerStatusID": 9, "Name": "work complete - awaiting invoice"},
    {"ServiceManagerStatusID": 10, "Name": "Ready to Bill (Completed)"},
    {"ServiceManagerStatusID": 11, "Name": "Resolved/Profit"},
    {"ServiceManagerStatusID": 12, "Name": "Unresolved"},
    {"ServiceManagerStatusID": 13, "Name": "resolved"},
    {"ServiceManagerStatusID": 14, "Name": "Profit Review"},
]


class CloseGuardPolicyTests(unittest.TestCase):
    """Pure policy: every way a request could close a service issue."""

    def assertBlocked(self, *args: Any, **kwargs: Any) -> str:
        reason = write_close_block_reason(*args, **kwargs)
        self.assertIsNotNone(reason, (args, kwargs))
        self.assertIn("billing", reason)
        self.assertIn("unbilled", reason)
        return reason

    def assertAllowed(self, *args: Any, **kwargs: Any) -> None:
        self.assertIsNone(write_close_block_reason(*args, **kwargs), (args, kwargs))

    def test_message_explains_the_billing_reason(self) -> None:
        self.assertIn("Work orders are processed into bills", CLOSE_BLOCK_MESSAGE)
        self.assertIn("Close is not delete", CLOSE_BLOCK_MESSAGE)

    def test_close_fields_any_case_any_depth(self) -> None:
        for body in (
            {"ServiceManagerIssueID": 42, "IsClosed": True},
            {"ServiceManagerIssueID": 42, "isclosed": True},
            {"ServiceManagerIssueID": 42, "ISCLOSED": "true"},
            {"ServiceManagerIssueID": 42, "CloseDate": "2026-11-29"},
            {"ServiceManagerIssueID": 42, "CloseUserID": 9},
            {"ServiceManagerIssueID": 42, "AssignedCloseDate": "2026-11-29"},
            {"ServiceManagerIssueID": 42, "CloseUser": {"UserID": 9}},
            [{"ServiceManagerIssueID": 42, "Title": "x"}, {"ServiceManagerIssueID": 43, "IsClosed": True}],
        ):
            with self.subTest(body=body):
                self.assertBlocked("POST", "/ServiceManagerIssues", json_body=body)
        # Nested inside some other resource's body is still refused.
        self.assertBlocked(
            "POST", "/Bills", json_body={"Lines": [{"ServiceManagerIssue": {"IsClosed": True}}]}
        )
        # Multipart text payloads that carry JSON are parsed too.
        self.assertBlocked(
            "POST", "/HistoryNotes/5/UploadAttachment", data={"Payload": '{"IsClosed": true}'}
        )

    def test_every_write_verb_is_checked(self) -> None:
        for verb in ("POST", "PUT", "PATCH", "DELETE", "post"):
            with self.subTest(verb=verb):
                self.assertBlocked(verb, "/ServiceManagerIssues/42", json_body={"IsClosed": True})

    def test_close_endpoints_and_query_options(self) -> None:
        self.assertBlocked("POST", "/ServiceManagerIssues/42/Close", json_body={})
        self.assertBlocked("POST", "/PurchaseOrders/1/Close", json_body={})
        self.assertBlocked("POST", "/Violations/Close", json_body=[1])
        self.assertBlocked("POST", "/ServiceManagerIssues?saveOptions=CloseIssue", json_body={"Title": "x"})
        self.assertBlocked("POST", "/ServiceManagerIssues", json_body={"Title": "x"}, params={"saveOptions": "x"})
        self.assertBlocked("POST", "/Tasks", json_body={"Subject": "x"}, params={"fields": "IsClosed"})
        self.assertBlocked("POST", f"{BASE}/ServiceManagerIssues/42/close", json_body={})

    def test_only_known_service_issue_subresources(self) -> None:
        for sub in (
            "CheckListItems", "Advance", "WorkOrders", "TestScript", "ServiceManagerIssueLock",
            "MakeReadyPostItem", "Tasks", "Appointments", "UserDefinedValues", "TechTimes",
            "CreateAndLinkAllItems",
        ):
            with self.subTest(sub=sub):
                self.assertBlocked("POST", f"/ServiceManagerIssues/42/{sub}", json_body=[{"x": 1}])
        self.assertBlocked("POST", "/ServiceManagerIssues/42/../42/History", json_body={})
        self.assertBlocked("PUT", "/ServiceManagerIssues", json_body={"Title": "x"})
        self.assertBlocked("POST", "/ServiceManagerProjects/3/ServiceManagerIssues", json_body=[{"Title": "x"}])
        self.assertBlocked("POST", "/ServiceManagerProjects", json_body={"Name": "p"})

    def test_upsert_body_is_allowlisted(self) -> None:
        self.assertBlocked(
            "POST", "/ServiceManagerIssues", json_body={"ServiceManagerIssueID": 42, "CategoryID": 3}
        )
        self.assertBlocked("POST", "/ServiceManagerIssues", json_body="IsClosed=true")
        self.assertBlocked("POST", "/ServiceManagerIssues", json_body=None)

    def test_known_good_service_issue_writes_still_allowed(self) -> None:
        self.assertAllowed("GET", "/ServiceManagerIssues", params={"filters": "IsClosed,eq,false"})
        self.assertAllowed(
            "POST",
            "/ServiceManagerIssues",
            json_body={"Title": "Leak", "Description": "drip", "PropertyID": 1, "UnitID": 2, "TenantID": 3},
        )
        self.assertAllowed(
            "POST",
            "/ServiceManagerIssues",
            json_body={
                "ServiceManagerIssueID": 42, "Title": "t", "Description": "d", "Resolution": "",
                "CustomerDescription": "", "NoteText": "", "StatusID": 2, "AssignedToUserID": 4,
            },
        )
        for sub in ("History", "HistoryNotes", "LinkUnits", "LinkProperties", "LinkTenants"):
            self.assertAllowed("POST", f"/ServiceManagerIssues/42/{sub}", json_body=[1])
        # Free text that mentions closing is fine; only keys/paths/options count.
        self.assertAllowed(
            "POST", "/ServiceManagerIssues/42/History",
            json_body={"HistoryType": "Note", "ParentID": 42, "Note": "Tenant asked us to close this. Leave open."},
        )
        self.assertAllowed("POST", "/Tasks", json_body={"Subject": "s", "Description": "please close later"})

    def test_status_names_that_read_closed(self) -> None:
        names = {r["ServiceManagerStatusID"]: r["Name"] for r in STATUSES}
        for sid in (3, 4, 5, 6, 8, 9, 10, 11, 13, 14):
            with self.subTest(sid=sid):
                self.assertIsNotNone(status_close_reason(sid, names))
        for sid in (1, 2, 7, 12):
            self.assertIsNone(status_close_reason(sid, names))
        self.assertIsNotNone(status_close_reason(99, names))  # unknown: fail closed
        self.assertIsNotNone(status_close_reason(2, {}))  # no lookup: fail closed
        self.assertIsNone(status_close_reason(None, {}))

    def test_policy_block_reason_uses_the_close_guard(self) -> None:
        reason = writes.policy_block_reason(
            [{"method": "POST", "path": "/ServiceManagerIssues/42/CheckListItems", "json_body": [{"IsComplete": True}]}]
        )
        self.assertIsNotNone(reason)
        self.assertIn("unbilled", reason)


class _ToolHarness(unittest.TestCase):
    setUp = base.WriteGuardrailTests.setUp
    tearDown = base.WriteGuardrailTests.tearDown
    make_client = base.WriteGuardrailTests.make_client
    write_calls = base.WriteGuardrailTests.write_calls
    clear_calls = base.WriteGuardrailTests.clear_calls
    audit_events = base.WriteGuardrailTests.audit_events
    events_for = base.WriteGuardrailTests.events_for

    def use_statuses(self) -> None:
        server_module._wo_status_cache = None

        def api(method: str, url: str, **kwargs: Any) -> FakeResponse:
            if method.upper() == "GET":
                if "/ServiceManagerStatuses" in url:
                    return FakeResponse(200, list(STATUSES))
                return _route_get(url)
            return _route_post(url, kwargs)

        self.transport.on_api = api

    def doCleanups(self) -> Any:  # noqa: N802
        server_module._wo_status_cache = None
        return super().doCleanups()


class NeverCloseToolTests(_ToolHarness):
    def test_update_work_order_has_no_close_parameter(self) -> None:
        import inspect

        params = set(inspect.signature(server_module.rm_update_work_order).parameters)
        self.assertFalse({p for p in params if "clos" in p.lower()}, params)

    def test_closed_status_is_refused_before_any_write(self) -> None:
        self.use_statuses()
        for sid in (3, 4, 5, 6, 8, 9, 10, 11, 13, 14):
            for dry in (True, False):
                with self.subTest(sid=sid, dry=dry):
                    self.clear_calls()
                    raw = json.loads(self.server.rm_update_work_order(
                        work_order_id=42, status_id=sid, dry_run=dry,
                        approved_by="steve", requested_by="pat", idempotency_key=f"close-{sid}-{dry}",
                    ))
                    self.assertFalse(raw["ok"], raw)
                    self.assertEqual(raw["error"]["type"], "CloseBlockedError")
                    self.assertIn("unbilled", raw["error"]["message"])
                    self.assertEqual(self.write_calls(), [])

    def test_open_status_change_still_works(self) -> None:
        self.use_statuses()
        raw = json.loads(self.server.rm_update_work_order(
            work_order_id=42, status_id=2, dry_run=False,
            approved_by="steve", requested_by="pat", idempotency_key="status-2",
        ))
        self.assertTrue(raw["ok"], raw)
        body = self.write_calls()[0]["kwargs"]["json"]
        self.assertEqual(body["StatusID"], 2)
        self.assertFalse([k for k in body if "clos" in k.lower()])

    def test_completed_status_message_says_only_a_human_completes(self) -> None:
        self.use_statuses()
        raw = json.loads(self.server.rm_update_work_order(work_order_id=42, status_id=8, dry_run=True))
        self.assertFalse(raw["ok"], raw)
        msg = raw["error"]["message"]
        self.assertIn("'Completed'", msg)
        self.assertIn("only a human", msg)
        self.assertIn("billing", msg)

    def test_post_billing_status_message(self) -> None:
        self.use_statuses()
        raw = json.loads(self.server.rm_update_work_order(work_order_id=42, status_id=11, dry_run=True))
        self.assertFalse(raw["ok"], raw)
        msg = raw["error"]["message"]
        self.assertIn("'Resolved/Profit'", msg)
        self.assertIn("only a human sets post-billing statuses", msg)
        self.assertEqual(self.write_calls(), [])

    def test_unresolved_is_not_over_blocked(self) -> None:
        self.use_statuses()
        raw = json.loads(self.server.rm_update_work_order(
            work_order_id=42, status_id=12, dry_run=False,
            approved_by="pat", requested_by="pat", idempotency_key="unresolved-ok",
        ))
        self.assertTrue(raw["ok"], raw)
        self.assertEqual(self.write_calls()[0]["kwargs"]["json"]["StatusID"], 12)

    def test_ready_to_bill_and_self_approval_allowed(self) -> None:
        self.use_statuses()
        raw = json.loads(self.server.rm_update_work_order(
            work_order_id=42, status_id=7, dry_run=False,
            approved_by="pat", requested_by="pat", idempotency_key="rtb-self",
        ))
        self.assertTrue(raw["ok"], raw)
        self.assertEqual(self.write_calls()[0]["kwargs"]["json"]["StatusID"], 7)

    def test_status_lookup_failure_fails_closed(self) -> None:
        server_module._wo_status_cache = None  # fake returns [] for statuses
        raw = json.loads(self.server.rm_update_work_order(
            work_order_id=42, status_id=2, dry_run=True,
        ))
        self.assertFalse(raw["ok"], raw)
        self.assertIn("could not look up status", raw["error"]["message"])

    def test_client_refuses_a_close_even_without_guarded_write(self) -> None:
        client = self.server.client()
        for method, path, body in (
            ("POST", "/ServiceManagerIssues", {"ServiceManagerIssueID": 42, "IsClosed": True}),
            ("POST", "/ServiceManagerIssues/42/Close", {}),
            ("POST", "/ServiceManagerIssues/42/CheckListItems", [{"IsCompleted": True}]),
            ("PUT", "/ServiceManagerIssues/42", {"Title": "x"}),
        ):
            with self.subTest(path=path):
                self.clear_calls()
                with self.assertRaises(CloseBlockedError) as ctx:
                    client.request(method, path, json_body=body)
                self.assertIn("unbilled", str(ctx.exception))
                self.assertEqual(self.write_calls(), [])

    def test_close_attempt_is_audited_as_policy_rejection(self) -> None:
        plan = [{"method": "POST", "path": "/ServiceManagerIssues", "json_body": {"ServiceManagerIssueID": 42, "isClosed": True}}]
        result = writes.guarded_write(
            self.server.client(), action="update_work_order", dry_run=False,
            idempotency_key="sneaky", reason="x", approved_by="steve", requested_by="pat",
            request_plan=plan,
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "rejected_policy")
        self.assertEqual(self.write_calls(), [])
        self.assertEqual(self.events_for("sneaky")[-1]["result"], "rejected_policy")

    def test_no_tool_in_either_mode_can_close(self) -> None:
        """Every write tool, stdio and remote, sends only close-free requests."""
        stdio = {t.name for t in self.server.mcp._tool_manager.list_tools()}
        remote_tools = stdio - set(remote.REMOTE_EXCLUDED_TOOLS)
        self.assertTrue(remote_tools <= stdio)
        for name in sorted(stdio):
            self.assertNotIn("close", name.lower(), name)


class AuditTrailTests(_ToolHarness):
    def test_live_write_requires_requested_by(self) -> None:
        for who in (None, "", "   "):
            with self.subTest(who=who):
                self.clear_calls()
                raw = json.loads(self.server.rm_add_note(
                    entity_type="Tenant", parent_id=5, note="hello", dry_run=False,
                    approved_by="steve", requested_by=who, idempotency_key=f"no-req-{who!r}",
                ))
                self.assertFalse(raw["ok"], raw)
                self.assertEqual(raw["error"]["code"], "requester_required")
                self.assertEqual(self.write_calls(), [])
        self.assertTrue(any(e["result"] == "rejected_missing_requester" for e in self.audit_events()))

    def test_dry_run_does_not_need_requested_by(self) -> None:
        raw = json.loads(self.server.rm_add_note(entity_type="Tenant", parent_id=5, note="hello"))
        self.assertTrue(raw["ok"], raw)
        self.assertTrue(raw["data"]["dry_run"])

    def test_live_write_audit_record_has_who_what_when(self) -> None:
        raw = json.loads(self.server.rm_update_work_order(
            work_order_id=42, title="New title", dry_run=False,
            approved_by="Dana (KP Slack)", requested_by="Pat Tenant-Coordinator",
            idempotency_key="audit-1",
        ))
        self.assertTrue(raw["ok"], raw)
        events = self.events_for("audit-1")
        self.assertTrue(events)
        final = events[-1]
        for event in events:
            self.assertEqual(event["requested_by"], "Pat Tenant-Coordinator")
            self.assertEqual(event["approved_by"], "Dana (KP Slack)")
            self.assertEqual(event["tool"], "rm_update_work_order")
            self.assertEqual(event["idempotency_key"], "audit-1")
            self.assertRegex(event["ts_iso"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
            self.assertIsInstance(event["ts"], (int, float))
            self.assertEqual(event["target_ids"]["work_order_id"], 42)
        self.assertEqual(final["result"], "committed")
        self.assertIn("sent", [e["result"] for e in events])
        self.assertEqual(events[0]["result"], "pending")  # persisted before the send
        text = self.audit.read_text()
        self.assertNotIn(base.TOKEN, text)
        self.assertNotIn(base.PASSWORD, text)

    def test_audit_log_path_is_configurable(self) -> None:
        custom = self.audit.with_name("var-lib-rm-mcp-audit.jsonl")
        os.environ["RM_WRITE_AUDIT_LOG"] = str(custom)
        try:
            raw = json.loads(self.server.rm_add_note(
                entity_type="Tenant", parent_id=5, note="hi", dry_run=False,
                approved_by="steve", requested_by="pat", idempotency_key="cfg-path",
            ))
            self.assertTrue(raw["ok"], raw)
            lines = [json.loads(x) for x in custom.read_text().splitlines() if x.strip()]
            self.assertTrue(any(e.get("idempotency_key") == "cfg-path" for e in lines))
            self.assertEqual(oct(custom.stat().st_mode & 0o777), "0o600")
        finally:
            os.environ.pop("RM_WRITE_AUDIT_LOG", None)


class AttributionTests(_ToolHarness):
    def setUp(self) -> None:
        super().setUp()
        os.environ["RM_ATTRIBUTION_NOTES"] = "1"

    LINE = "Via Lucy: requested by Pat, approved by Dana"

    def live(self, fn: Any, **kwargs: Any) -> dict[str, Any]:
        raw = json.loads(fn(dry_run=False, requested_by="Pat", approved_by="Dana", **kwargs))
        self.assertTrue(raw["ok"], raw)
        return raw

    def test_update_work_order_adds_history_note(self) -> None:
        self.live(self.server.rm_update_work_order, work_order_id=42, title="T2", idempotency_key="a1")
        calls = self.write_calls()
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[0]["url"].endswith("/ServiceManagerIssues"))
        self.assertTrue(calls[1]["url"].endswith("/ServiceManagerIssues/42/History"))
        self.assertEqual(calls[1]["kwargs"]["json"]["Note"], self.LINE)

    def test_link_work_order_adds_history_note(self) -> None:
        self.live(self.server.rm_link_work_order, work_order_id=42, unit_id=7, idempotency_key="a2")
        notes = [c for c in self.write_calls() if c["url"].endswith("/ServiceManagerIssues/42/History")]
        self.assertEqual(notes[0]["kwargs"]["json"]["Note"], self.LINE)

    def test_create_work_order_and_task_and_note_carry_the_line(self) -> None:
        self.live(self.server.rm_create_work_order, title="Leak", description="drip", idempotency_key="a3")
        self.assertEqual(self.write_calls()[-1]["kwargs"]["json"]["Description"], "drip\n\n" + self.LINE)
        self.live(self.server.rm_create_task, subject="Call", idempotency_key="a4")
        self.assertEqual(self.write_calls()[-1]["kwargs"]["json"]["Description"], self.LINE)
        self.live(self.server.rm_add_note, entity_type="Tenant", parent_id=5, note="hello", idempotency_key="a5")
        self.assertEqual(self.write_calls()[-1]["kwargs"]["json"]["Note"], "hello\n\n" + self.LINE)

    def test_udf_update_adds_unit_history_note(self) -> None:
        self.live(self.server.rm_update_unit_udf, unit_id=7, field_id=731, value="yes", idempotency_key="a6")
        calls = self.write_calls()
        self.assertTrue(calls[-1]["url"].endswith("/Units/7/HistoryNotes"), calls[-1]["url"])
        self.assertEqual(calls[-1]["kwargs"]["json"]["Note"], self.LINE)

    def test_attribution_can_be_turned_off(self) -> None:
        os.environ["RM_ATTRIBUTION_NOTES"] = "0"
        self.live(self.server.rm_update_work_order, work_order_id=42, title="T3", idempotency_key="a7")
        self.assertEqual(len(self.write_calls()), 1)

    def test_attribution_never_adds_close_fields(self) -> None:
        self.live(self.server.rm_update_work_order, work_order_id=42, title="T4", idempotency_key="a8")
        for call in self.write_calls():
            self.assertIsNone(write_close_block_reason(call["method"], call["url"], json_body=call["kwargs"].get("json")))


if __name__ == "__main__":
    unittest.main()
