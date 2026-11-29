"""Hard block on closing Rent Manager service issues (work orders).

Steve's rule: agents never close a service ticket / work order / service issue.
Work orders are processed into bills, which is how KP gets paid. A ticket that
is closed before it is billed can drop out of billing, which is lost revenue.
Closing is not deleting, so the "no deletes" rule does not cover it.

This module is the single policy check used in two places, so a close is
refused even if a tool forgets to check:

- writes.policy_block_reason(): every guarded write plan, dry run included
- client.RMClient.request(): every non-GET request sent to Rent Manager

The check is deliberately strict (fail closed):

- any JSON key, query parameter, or path segment containing "clos" is refused
  (IsClosed, CloseDate, CloseUserID, AssignedCloseDate, CloseUser, .../Close,
  saveOptions=...Close..., any letter case)
- ServiceManagerIssues writes are limited to an allowlist of paths and of
  upsert fields; any other ServiceManagerIssues subresource is refused
  (CheckListItems, Advance, WorkOrders, TestScript, Lock, ...)
- ServiceManagerProjects writes are refused (a project write can carry its
  issues and their close state)
- setting a work order to a status whose name reads as closed/cancelled/void
  (or completed) is refused by the update tool (see status_close_reason)
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import parse_qsl, urlsplit

CLOSE_BLOCK_MESSAGE = (
    "Blocked: closing a Rent Manager service ticket (work order / service issue) "
    "is never allowed from this tool. Work orders are processed into bills, which "
    "is how KP gets paid; a ticket closed before billing can leave the work "
    "unbilled and lose revenue. Close is not delete, and it is still off limits. "
    "Leave the ticket open and ask KP staff to close it in Rent Manager after billing."
)

_CLOSE_TEXT = re.compile(r"clos", re.IGNORECASE)

# Status names that mean the ticket is finished/completed/closed (Steve 2026-11-29). Statuses are labels in
# RM, but staff and reports read them, so a "Closed" status is treated as a close.
CLOSED_STATUS_NAME = re.compile(r"clos|cancel|void|complet", re.IGNORECASE)

# Post-billing statuses (Steve 2026-11-29): KP sets "Resolved/Profit" only after
# billing/pricing, so a bot must never set it. "resolved" is matched as a whole
# word so "Unresolved" stays allowed.
POST_BILLING_STATUS_NAME = re.compile(r"\bresolved\b|profit", re.IGNORECASE)

# Only these ServiceManagerIssues write shapes are known-good and safe:
#   POST /ServiceManagerIssues                      create / upsert (allowlisted fields)
#   POST /ServiceManagerIssues/{id}/History         history note
#   POST /ServiceManagerIssues/{id}/HistoryNotes    history note
#   POST /ServiceManagerIssues/{id}/LinkUnits|LinkProperties|LinkTenants
SMI_ALLOWED_SUBRESOURCES = frozenset(
    {"history", "historynotes", "linkunits", "linkproperties", "linktenants"}
)
SMI_UPSERT_ALLOWED_FIELDS = frozenset(
    {
        "ServiceManagerIssueID",
        "Title",
        "Description",
        "Resolution",
        "CustomerDescription",
        "NoteText",
        "StatusID",
        "AssignedToUserID",
        "PropertyID",
        "UnitID",
        "TenantID",
    }
)
_SMI_UPSERT_ALLOWED_LOWER = frozenset(f.lower() for f in SMI_UPSERT_ALLOWED_FIELDS)
_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


class CloseBlockedError(PermissionError):
    """A request would close (or could close) a service issue."""

    code = "close_not_allowed"

    def __init__(self, message: str):
        self.status = None
        self.body = message
        super().__init__(message)


def _blocked(detail: str) -> str:
    return f"{CLOSE_BLOCK_MESSAGE} ({detail})"


def _close_keys(value: Any, depth: int = 0) -> list[str]:
    """Every dict key containing 'clos', at any depth. JSON text is parsed too."""
    found: list[str] = []
    if depth > 50:
        return ["<too deeply nested>"]
    if isinstance(value, dict):
        for key, item in value.items():
            if _CLOSE_TEXT.search(str(key)):
                found.append(str(key))
            found.extend(_close_keys(item, depth + 1))
    elif isinstance(value, (list, tuple)):
        for item in value:
            found.extend(_close_keys(item, depth + 1))
    elif isinstance(value, (str, bytes)):
        text = value.decode("utf-8", "replace") if isinstance(value, bytes) else value
        stripped = text.strip()
        if stripped[:1] in ("{", "["):
            try:
                found.extend(_close_keys(json.loads(stripped), depth + 1))
            except ValueError:
                pass
    return found


def _segments(path: str) -> tuple[list[str], list[tuple[str, str]]]:
    parts = urlsplit(str(path or ""))
    raw_path = parts.path
    # Full URLs: keep only the path after the API base (…/ServiceManagerIssues/…).
    segs = [s for s in raw_path.split("/") if s]
    query = parse_qsl(parts.query, keep_blank_values=True)
    return segs, query


def _param_items(params: Any) -> list[tuple[str, str]]:
    if not params:
        return []
    if isinstance(params, dict):
        items = params.items()
    else:
        try:
            items = list(params)
        except TypeError:
            return [("params", str(params))]
    out: list[tuple[str, str]] = []
    for item in items:
        try:
            k, v = item
        except (TypeError, ValueError):
            out.append(("params", str(item)))
            continue
        if isinstance(v, (list, tuple)):
            out.extend((str(k), str(x)) for x in v)
        else:
            out.append((str(k), str(v)))
    return out


def write_close_block_reason(
    method: str,
    path: str,
    *,
    json_body: Any = None,
    data: Any = None,
    params: Any = None,
) -> str | None:
    """Return a refusal message when this request could close a service issue."""
    verb = str(method or "").upper()
    if verb in _READ_METHODS:
        return None

    segs, query = _segments(path)
    low = [s.lower() for s in segs]
    if any(s in (".", "..") for s in low):
        return _blocked("relative path segments are not allowed in writes")

    for seg in low:
        if "clos" in seg:
            return _blocked(f"close endpoint {path!r}")

    for key, val in query + _param_items(params):
        if _CLOSE_TEXT.search(key) or _CLOSE_TEXT.search(val):
            return _blocked(f"close option in query ({key}={val})")

    leaked = _close_keys(json_body) + _close_keys(data)
    if leaked:
        return _blocked("close fields: " + ", ".join(sorted(set(leaked))))

    if "servicemanagerprojects" in low:
        return _blocked("ServiceManagerProjects writes can change issue close state")

    if "servicemanagerissues" in low:
        idx = low.index("servicemanagerissues")
        rest = low[idx + 1:]
        if verb != "POST":
            return _blocked(f"{verb} on ServiceManagerIssues is not allowed")
        if not rest:
            if query or _param_items(params):
                return _blocked("ServiceManagerIssues save options are not allowed")
            rows = json_body if isinstance(json_body, list) else [json_body]
            for row in rows:
                if not isinstance(row, dict):
                    return _blocked("ServiceManagerIssues body must be a JSON object")
                extra = sorted(k for k in row if str(k).lower() not in _SMI_UPSERT_ALLOWED_LOWER)
                if extra:
                    return _blocked(
                        "ServiceManagerIssues fields not on the allowlist: " + ", ".join(extra)
                    )
            return None
        if len(rest) == 2 and rest[0].isdigit() and rest[1] in SMI_ALLOWED_SUBRESOURCES:
            return None
        return _blocked(f"ServiceManagerIssues subresource not allowed: {path!r}")

    return None


def status_close_reason(status_id: int | None, statuses: dict[int, str] | None) -> str | None:
    """Refuse a status that reads as closed. Unknown status (or no lookup) fails closed."""
    if status_id is None:
        return None
    sid = int(status_id)
    if not statuses:
        return _blocked(f"could not look up status names to confirm StatusID {sid} is not a closed status")
    name = statuses.get(sid)
    if name is None:
        return _blocked(f"StatusID {sid} is not a known work order status")
    if POST_BILLING_STATUS_NAME.search(str(name)):
        return _blocked(
            f"StatusID {sid} ({name!r}) is a post-billing status; only a human sets "
            "post-billing statuses, after the work is billed and priced"
        )
    if CLOSED_STATUS_NAME.search(str(name)):
        return _blocked(
            f"StatusID {sid} ({name!r}) is a completed/closed/cancelled status; only a human "
            "moves a work order to completed or closed, so billing is not skipped"
        )
    return None
