"""Hard limits on writes that touch Rent Manager charges (tenant ledger money).

Steve's rule for the charge tools: agents may ADD a positive charge line, and
nothing else. No delete, no void, no reverse, no credit, no edit of an
existing charge. Two request shapes are allowed, and both mean the same thing
(add new positive lines to one tenant ledger):

    POST /Tenants/{id}/Charges   (default; the tenant in the URL is the "parent
                                  entity" RM wants. Every line must carry
                                  AccountID equal to {id})
    POST /Charges                (only with AccountType "Customer" on every line)

    body: JSON array of 1..MAX_CHARGE_LINES new charge objects (no ID /
    ChargeID, so RM cannot treat it as an update), no query parameters (so no
    saveOptions such as IgnoreHardClose can be switched on)

RM refuses a bare POST /Charges with HTTP 500 "Unable to save charge. Either
account type or parent entity or both must be set." (live, 2026-12-14, audit
02731be9). That is why the plain shape is no longer allowed.

Like close_guard, this one check is used in two places so it still holds if a
tool forgets it:

- writes.policy_block_reason(): every guarded write plan, dry run included
- client.RMClient.request(): every non-GET request sent to Rent Manager

It fails closed. Any non-GET request with a path segment that starts with
"charge" (Charges, ChargeTypes, Tenants/{id}/Charges, Charges/{id}/
ConvertChargeToCredit, ...) is refused unless it is exactly the shape above.
"""

from __future__ import annotations

import math
from typing import Any
from urllib.parse import urlsplit

MAX_CHARGE_LINES = 50
MAX_LINE_AMOUNT = 100000.00

ALLOWED_CHARGE_FIELDS = frozenset(
    {
        "AccountID",
        "ChargeTypeID",
        "Amount",
        "TransactionDate",
        "Comment",
        "Reference",
        "UnitID",
        "PropertyID",
        "AccountType",
    }
)
# The only AccountType value a tenant ledger charge may carry.
ALLOWED_ACCOUNT_TYPES = frozenset({"Customer"})
REQUIRED_CHARGE_FIELDS = ("AccountID", "ChargeTypeID", "Amount", "TransactionDate")

CHARGE_BLOCK_MESSAGE = (
    "Blocked: the only charge write allowed from this tool is adding new, positive "
    "charge lines (POST /Tenants/{id}/Charges, or POST /Charges with AccountType Customer). Deleting, voiding, reversing, crediting or "
    "editing a charge (or changing charge types) is never allowed here. Ask KP staff "
    "to do that in Rent Manager."
)

_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


class ChargeBlockedError(PermissionError):
    """A request would do more than add a plain positive charge."""

    code = "charge_not_allowed"

    def __init__(self, message: str):
        self.status = None
        self.body = message
        super().__init__(message)


def _blocked(detail: str) -> str:
    return f"{CHARGE_BLOCK_MESSAGE} ({detail})"


def _is_pos_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _is_pos_amount(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value)) and 0 < float(value) <= MAX_LINE_AMOUNT


def _check_line(index: int, line: Any, *, parent_id: int | None = None) -> str | None:
    if not isinstance(line, dict):
        return _blocked(f"line {index} is not a JSON object")
    extra = sorted(str(k) for k in line if k not in ALLOWED_CHARGE_FIELDS)
    if extra:
        return _blocked(f"line {index} has fields that are not allowed: " + ", ".join(extra))
    missing = [k for k in REQUIRED_CHARGE_FIELDS if line.get(k) in (None, "")]
    if missing:
        return _blocked(f"line {index} is missing: " + ", ".join(missing))
    for key in ("AccountID", "ChargeTypeID", "UnitID", "PropertyID"):
        if key in line and line[key] is not None and not _is_pos_int(line[key]):
            return _blocked(f"line {index} {key} must be a positive integer")
    if "AccountType" in line and line["AccountType"] not in ALLOWED_ACCOUNT_TYPES:
        return _blocked(
            f"line {index} AccountType must be one of {', '.join(sorted(ALLOWED_ACCOUNT_TYPES))}"
        )
    if parent_id is not None and line.get("AccountID") != parent_id:
        return _blocked(f"line {index} AccountID must equal the tenant id {parent_id} in the URL")
    if parent_id is None and "AccountType" not in line:
        return _blocked(
            f"line {index} needs AccountType, or post to /Tenants/{{id}}/Charges, "
            "because RM refuses a charge with no account type and no parent entity"
        )
    if not _is_pos_amount(line.get("Amount")):
        return _blocked(
            f"line {index} Amount must be a number greater than 0 and at most {MAX_LINE_AMOUNT:.2f}"
        )
    return None


def charge_write_block_reason(
    method: str,
    path: str,
    *,
    json_body: Any = None,
    data: Any = None,
    params: Any = None,
) -> str | None:
    """Return a refusal message when a non-GET request touches charges in any other way."""
    verb = str(method or "").upper()
    if verb in _READ_METHODS:
        return None
    parts = urlsplit(str(path or ""))
    segs = [s for s in parts.path.split("/") if s]
    low = [s.lower() for s in segs]
    if not any(s.startswith("charge") for s in low):
        return None

    if verb != "POST":
        return _blocked(f"{verb} on {path!r}")
    parent_id: int | None = None
    if low == ["charges"]:
        pass
    elif len(low) == 3 and low[0] == "tenants" and low[2] == "charges" and segs[1].isdigit() and int(segs[1]) > 0:
        parent_id = int(segs[1])
    else:
        return _blocked(f"endpoint {path!r}")
    if parts.query or params:
        return _blocked("query parameters such as saveOptions are not allowed")
    if data:
        return _blocked("form data is not allowed")
    if not isinstance(json_body, list) or not json_body:
        return _blocked("body must be a non-empty JSON array of new charge lines")
    if len(json_body) > MAX_CHARGE_LINES:
        return _blocked(f"more than {MAX_CHARGE_LINES} lines in one request")
    for index, line in enumerate(json_body, start=1):
        reason = _check_line(index, line, parent_id=parent_id)
        if reason:
            return reason
    return None
