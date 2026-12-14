"""Charge types and new tenant-ledger charges.

Two tools sit on this module (see server.py):

- rm_list_charge_types: read-only lookup by code (ChargeType.Name) or text,
  returning ChargeTypeID, code, description and the GL account.
- rm_create_charge: add one or more NEW positive charges to one tenant's
  ledger. Dry run by default. See charge_guard.py for the hard limits.

Rent Manager call patterns (RM 12 API help; "live" means seen working against
Kline's RM, "docs" means only the published API help backs it):

  GET  /ChargeTypes?filters=Name,eq,CODE&embeds=GLAccount   docs: one call gives
       ChargeTypeID, Name, Description, GLAccountID and GLAccount{Reference,Name}.
       Fallback if RM rejects the embed (400/404/500 that is not a permission
       error): GET /ChargeTypes then one GET /GLAccounts and join in Python.
  GET  /Tenants?filters=TenantID,eq,N&embeds=Leases          live (rm_tenant_detail)
  GET  /Leases?filters=LeaseID,eq,N                          live (rm_lease_detail)
  GET  /Units?filters=UnitID,eq,N                            live (rm_unit_detail)
  GET  /Charges?filters=AccountID,eq,N;ChargeTypeID,eq,M     live (rm_list_open_charges
       uses AccountID); used to spot an identical charge already on the ledger.
  POST /Charges  body = JSON array of ChargeModel            docs: "Save a
       collection of items". One request for the whole batch is the first
       choice. If RM rejects a multi-line array, call again with
       one_request_per_line=true (one POST per line; a failure part way is
       reported as a partial write by guarded_write).
       AccountID is the TenantID. AccountType is a read-only field in the RM
       model, so it is not sent. No saveOptions are ever sent, so a hard-closed
       period or a missing privilege shows up as an RM error, not a bypass.

Nothing here deletes, voids, reverses, credits or edits a charge.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from .charge_guard import MAX_CHARGE_LINES, MAX_LINE_AMOUNT
from .client import RMAuthError, RMError, RMForbiddenError, sanitize_filter_text

COMMENT_MAX = 255
REFERENCE_MAX = 50
ATTRIBUTION_SEPARATOR = " | "
FUTURE_DAYS_WARNING = 45
PAST_DAYS_WARNING = 400

LINE_KEYS = frozenset(
    {
        "charge_type",
        "charge_type_id",
        "charge_type_code",
        "amount",
        "transaction_date",
        "date",
        "comment",
        "description",
        "reference",
        "unit_id",
    }
)


# ---------------------------------------------------------------- errors


def is_permission_error(exc: Exception) -> bool:
    """True when RM said no (login, privilege, method). These are never worked around."""
    if isinstance(exc, (RMAuthError, RMForbiddenError)):
        return True
    status = getattr(exc, "status", None)
    if status in (401, 403, 405):
        return True
    text = str(getattr(exc, "body", "") or exc).lower()
    return "privilege" in text or "not authorized" in text or "permission" in text


# ---------------------------------------------------------------- parsing


def parse_amount(value: Any, label: str = "amount") -> Decimal:
    """Positive dollars with at most 2 decimals. Floats are read by their printed form."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{label} must be a number")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{label} must be a finite number")
    text = str(value).strip().replace("$", "").replace(",", "")
    if not text:
        raise ValueError(f"{label} is required")
    try:
        amount = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"{label} must be a number, got {value!r}") from exc
    if not amount.is_finite():
        raise ValueError(f"{label} must be a finite number")
    if amount <= 0:
        raise ValueError(f"{label} must be greater than 0 (got {amount}). Credits and reversals are not supported")
    if amount != amount.quantize(Decimal("0.01")):
        raise ValueError(f"{label} must have at most 2 decimal places (got {amount})")
    amount = amount.quantize(Decimal("0.01"))
    if amount > Decimal(str(MAX_LINE_AMOUNT)):
        raise ValueError(f"{label} {amount} is above the per-line limit of {MAX_LINE_AMOUNT:,.2f}")
    return amount


def parse_date(value: Any, label: str = "transaction_date") -> date:
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"{label} is required (YYYY-MM-DD)")
    if "T" in text:
        text = text.split("T", 1)[0]
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"{label} must be a real date as YYYY-MM-DD, got {value!r}") from exc


def _pos_int(value: Any, label: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a whole number")
    try:
        if isinstance(value, float) and not value.is_integer():
            raise ValueError
        n = int(str(value).strip()) if not isinstance(value, int) else value
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be a whole number, got {value!r}") from exc
    if n <= 0:
        raise ValueError(f"{label} must be positive")
    return n


def _opt_pos_int(value: Any, label: str) -> int | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    return _pos_int(value, label)


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


@dataclass
class LineSpec:
    """One requested charge line, defaults applied, before charge type / unit lookup."""

    index: int
    charge_type: str
    amount: Decimal
    transaction_date: date
    comment: str
    reference: str
    unit_id: int | None


def parse_line_specs(
    *,
    charge_type: str = "",
    amount: Any = None,
    transaction_date: str = "",
    comment: str = "",
    reference: str = "",
    unit_id: int | None = None,
    lines_json: str = "",
) -> list[LineSpec]:
    """Top-level values are the single line, or the defaults for lines_json lines."""
    default_type = _text(charge_type)
    default_date = _text(transaction_date)
    default_comment = _text(comment)
    default_ref = _text(reference)
    default_unit = _opt_pos_int(unit_id, "unit_id")
    raw_lines: list[dict[str, Any]]
    text = (lines_json or "").strip()
    if text:
        if amount not in (None, ""):
            raise ValueError("Give either amount (one line) or lines_json (several lines), not both")
        try:
            parsed = json.loads(text)
        except ValueError as exc:
            raise ValueError(f"lines_json is not valid JSON: {exc}") from exc
        if not isinstance(parsed, list) or not parsed:
            raise ValueError("lines_json must be a non-empty JSON array of line objects")
        raw_lines = parsed
    else:
        if amount in (None, ""):
            raise ValueError("amount is required (or pass lines_json for several lines)")
        raw_lines = [{"amount": amount}]
    if len(raw_lines) > MAX_CHARGE_LINES:
        raise ValueError(f"At most {MAX_CHARGE_LINES} lines per call (got {len(raw_lines)}). Split the batch")
    specs: list[LineSpec] = []
    for i, raw in enumerate(raw_lines, start=1):
        if not isinstance(raw, dict):
            raise ValueError(f"line {i} must be a JSON object")
        unknown = sorted(str(k) for k in raw if k not in LINE_KEYS)
        if unknown:
            raise ValueError(f"line {i} has unknown fields: {', '.join(unknown)}. Allowed: {', '.join(sorted(LINE_KEYS))}")
        type_value = ""
        for key in ("charge_type", "charge_type_code", "charge_type_id"):
            if raw.get(key) not in (None, ""):
                type_value = _text(raw[key])
                break
        type_value = type_value or default_type
        if not type_value:
            raise ValueError(f"line {i}: charge_type (code like CREGAS, or a ChargeTypeID) is required")
        line_comment = _text(raw.get("comment") if raw.get("comment") not in (None, "") else raw.get("description"))
        line_comment = line_comment or default_comment
        if not line_comment:
            raise ValueError(f"line {i}: comment is required. It is the description shown on the tenant ledger")
        line_date = _text(raw.get("transaction_date") or raw.get("date")) or default_date
        try:
            specs.append(
                LineSpec(
                    index=i,
                    charge_type=type_value,
                    amount=parse_amount(raw.get("amount"), f"line {i} amount"),
                    transaction_date=parse_date(line_date, f"line {i} transaction_date"),
                    comment=line_comment,
                    reference=_text(raw.get("reference")) or default_ref,
                    unit_id=_opt_pos_int(raw.get("unit_id"), f"line {i} unit_id") or default_unit,
                )
            )
        except ValueError as exc:
            msg = str(exc)
            raise ValueError(msg if msg.startswith("line ") else f"line {i}: {msg}") from exc
    return specs


# ---------------------------------------------------------------- charge types


def normalize_charge_type(raw: dict[str, Any], gl_by_id: dict[int, dict[str, Any]] | None = None) -> dict[str, Any]:
    gl = raw.get("GLAccount") if isinstance(raw.get("GLAccount"), dict) else None
    gl_id = raw.get("GLAccountID")
    if gl is None and gl_by_id and gl_id is not None:
        gl = gl_by_id.get(int(gl_id))
    gl = gl or {}
    if gl_id is None:
        gl_id = gl.get("GLAccountID")
    return {
        "charge_type_id": raw.get("ChargeTypeID"),
        "code": raw.get("Name"),
        "description": raw.get("Description"),
        "gl_account_id": gl_id,
        "gl_account_number": gl.get("Reference"),
        "gl_account_name": gl.get("Name"),
        "is_active": raw.get("IsActive"),
        "is_cam": raw.get("IsCam"),
        "default_amount": raw.get("DefaultAmount"),
        "is_prorated": raw.get("IsProrated"),
    }


def _load_gl_map(client: Any) -> dict[int, dict[str, Any]]:
    rows = client.get_all(
        "/GLAccounts",
        fields="GLAccountID,Name,Reference,IsActive",
        pagesize=200,
        max_pages=10,
    )
    return {
        int(r["GLAccountID"]): r
        for r in rows
        if isinstance(r, dict) and r.get("GLAccountID") is not None
    }


def fetch_charge_types(
    client: Any,
    *,
    code: str | None = None,
    charge_type_id: int | None = None,
    max_pages: int = 5,
) -> tuple[list[dict[str, Any]], Any, str]:
    """Charge types with GL account. Returns (rows, source for truncation meta, call pattern used).

    First choice is one call with embeds=GLAccount. If RM rejects the embed with a
    non-permission error, read /ChargeTypes plainly and join /GLAccounts in Python.
    Permission errors (401/403/405/privilege text) are raised, never worked around.
    """
    filters = None
    if charge_type_id is not None:
        filters = f"ChargeTypeID,eq,{int(charge_type_id)}"
    elif code:
        filters = f"Name,eq,{sanitize_filter_text(code)}"
    pattern = "GET /ChargeTypes?embeds=GLAccount (one call)"
    try:
        rows = client.get_all("/ChargeTypes", filters=filters, embeds="GLAccount", pagesize=200, max_pages=max_pages)
    except RMError as exc:
        if is_permission_error(exc) or getattr(exc, "status", None) not in (400, 404, 500):
            raise
        rows = client.get_all("/ChargeTypes", filters=filters, pagesize=200, max_pages=max_pages)
        pattern = (
            f"GET /ChargeTypes + GET /GLAccounts joined in Python "
            f"(embeds=GLAccount was rejected with HTTP {getattr(exc, 'status', '?')})"
        )
    dict_rows = [r for r in rows if isinstance(r, dict)]
    gl_map: dict[int, dict[str, Any]] | None = None
    if any(not isinstance(r.get("GLAccount"), dict) and r.get("GLAccountID") is not None for r in dict_rows):
        gl_map = _load_gl_map(client)
        if "joined in Python" not in pattern:
            pattern += " + GET /GLAccounts for rows the embed left bare"
    return [normalize_charge_type(r, gl_map) for r in dict_rows], rows, pattern


def match_charge_types(rows: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
    q = (query or "").strip().lower()
    if not q:
        return rows
    out = []
    for r in rows:
        hay = " ".join(
            str(r.get(k) or "")
            for k in ("code", "description", "gl_account_number", "gl_account_name")
        ).lower()
        if q in hay:
            out.append(r)
    return out


def resolve_charge_type(client: Any, spec: str, cache: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """One active charge type from a code (Name) or a numeric ChargeTypeID."""
    key = spec.strip().lower()
    if key in cache:
        return cache[key]
    if re.fullmatch(r"\d+", spec.strip()):
        rows, _src, pattern = fetch_charge_types(client, charge_type_id=int(spec.strip()))
        rows = [r for r in rows if str(r.get("charge_type_id")) == spec.strip()]
        what = f"ChargeTypeID {spec.strip()}"
    else:
        rows, _src, pattern = fetch_charge_types(client, code=spec.strip())
        rows = [r for r in rows if str(r.get("code") or "").strip().lower() == key]
        what = f"charge type code {spec.strip()!r}"
    if not rows:
        raise ValueError(f"{what} was not found. Use rm_list_charge_types to look it up")
    if len(rows) > 1:
        ids = ", ".join(str(r.get("charge_type_id")) for r in rows)
        raise ValueError(f"{what} matched more than one charge type ({ids}). Use the ChargeTypeID")
    row = dict(rows[0])
    if row.get("is_active") is False:
        raise ValueError(f"{what} is inactive in Rent Manager")
    if row.get("charge_type_id") is None:
        raise ValueError(f"{what} came back without a ChargeTypeID")
    row["lookup_pattern"] = pattern
    cache[key] = row
    return row


def gl_matches(charge_type: dict[str, Any], expected: str) -> bool:
    want = str(expected or "").strip().lower()
    if not want:
        return True
    have = {
        str(charge_type.get("gl_account_number") or "").strip().lower(),
        str(charge_type.get("gl_account_id") or "").strip().lower(),
    }
    have.discard("")
    return want in have


# ---------------------------------------------------------------- ledger account


@dataclass
class Account:
    tenant_id: int
    name: str | None
    status: str | None
    leases: list[dict[str, Any]]
    lease: dict[str, Any] | None
    warnings: list[str] = field(default_factory=list)


def _lease_active(lease: dict[str, Any]) -> bool:
    return not lease.get("MoveOutDate") and not lease.get("DepartureDate")


def resolve_account(client: Any, tenant_id: int | None, lease_id: int | None) -> Account:
    """Find the tenant (and lease) that will own the charges. Raises ValueError when it cannot."""
    if tenant_id is None and lease_id is None:
        raise ValueError("Give tenant_id and/or lease_id")
    tid = _opt_pos_int(tenant_id, "tenant_id")
    lid = _opt_pos_int(lease_id, "lease_id")
    if tid is None:
        rows = client.get_all("/Leases", filters=f"LeaseID,eq,{lid}", pagesize=5)
        if not rows or not isinstance(rows[0], dict):
            raise ValueError(f"lease_id {lid} was not found in Rent Manager")
        tid = _opt_pos_int(rows[0].get("TenantID"), "lease TenantID")
        if tid is None:
            raise ValueError(f"lease {lid} has no TenantID")
    rows = client.get_all("/Tenants", filters=f"TenantID,eq,{tid}", embeds="Leases", pagesize=5)
    if not rows or not isinstance(rows[0], dict):
        raise ValueError(f"tenant_id {tid} was not found in Rent Manager")
    raw = rows[0]
    leases = [x for x in (raw.get("Leases") or []) if isinstance(x, dict)]
    warnings: list[str] = []
    lease = None
    if lid is not None:
        lease = next((x for x in leases if str(x.get("LeaseID")) == str(lid)), None)
        if lease is None:
            owner = None
            try:
                chk = client.get_all("/Leases", filters=f"LeaseID,eq,{lid}", pagesize=5)
                owner = chk[0].get("TenantID") if chk and isinstance(chk[0], dict) else None
            except RMError as exc:
                if is_permission_error(exc):
                    raise
            if owner is None:
                raise ValueError(f"lease_id {lid} was not found in Rent Manager")
            raise ValueError(f"lease_id {lid} belongs to tenant {owner}, not tenant {tid}")
        if not _lease_active(lease):
            warnings.append(f"lease {lid} has a move-out or departure date")
    status = raw.get("Status")
    if status and str(status).strip().lower() != "current":
        warnings.append(f"tenant {tid} status is {status!r}, not Current")
    return Account(tid, raw.get("Name"), status, leases, lease, warnings)


def pick_units(account: Account, requested: list[int | None]) -> dict[int, dict[str, Any]]:
    """Check every line's unit against the tenant/lease. Returns line-index -> {unit_id, lease}.

    A missing unit defaults to the lease's unit, or the tenant's only active unit.
    """
    scope = [account.lease] if account.lease else account.leases
    by_unit: dict[int, list[dict[str, Any]]] = {}
    for lease in scope:
        uid = lease.get("UnitID")
        if uid is None and isinstance(lease.get("Unit"), dict):
            uid = lease["Unit"].get("UnitID")
        if uid is not None:
            by_unit.setdefault(int(uid), []).append(lease)
    active_units = sorted(u for u, ls in by_unit.items() if any(_lease_active(x) for x in ls))
    default_unit: int | None = None
    if account.lease is not None and len(by_unit) == 1:
        default_unit = next(iter(by_unit))
    elif len(active_units) == 1:
        default_unit = active_units[0]
    elif not active_units and len(by_unit) == 1:
        default_unit = next(iter(by_unit))
    out: dict[int, dict[str, Any]] = {}
    for idx, want in enumerate(requested, start=1):
        uid = want if want is not None else default_unit
        if uid is None:
            raise ValueError(
                f"line {idx}: unit_id is required. Tenant {account.tenant_id} has more than one "
                f"unit (or none active): {sorted(by_unit) or 'no units on file'}"
            )
        leases_here = by_unit.get(int(uid))
        if not leases_here:
            where = f"lease {account.lease.get('LeaseID')}" if account.lease else f"tenant {account.tenant_id}"
            raise ValueError(f"line {idx}: unit {uid} is not on {where}. Units on file: {sorted(by_unit) or 'none'}")
        leases_here = sorted(leases_here, key=lambda x: not _lease_active(x))
        out[idx] = {"unit_id": int(uid), "lease": leases_here[0], "defaulted": want is None}
    return out


def lookup_unit(client: Any, unit_id: int, cache: dict[int, dict[str, Any]]) -> dict[str, Any]:
    if unit_id in cache:
        return cache[unit_id]
    rows = client.get_all("/Units", filters=f"UnitID,eq,{int(unit_id)}", pagesize=5)
    if not rows or not isinstance(rows[0], dict):
        raise ValueError(f"unit_id {unit_id} was not found in Rent Manager")
    cache[unit_id] = rows[0]
    return rows[0]


# ---------------------------------------------------------------- comment / plan


def attribution_comment(comment: str, attribution: str | None, warnings: list[str], label: str) -> str:
    """Comment as sent. The 'Via Lucy: ...' line rides at the end, inside the 255 limit."""
    comment = comment.strip()
    if not attribution:
        if len(comment) > COMMENT_MAX:
            warnings.append(f"{label} comment is {len(comment)} characters; cut to {COMMENT_MAX}")
            comment = comment[:COMMENT_MAX]
        return comment
    tail = f"{ATTRIBUTION_SEPARATOR}{attribution}"
    room = COMMENT_MAX - len(tail)
    if room < 10:
        warnings.append(f"{label} attribution is too long to fit; sent without it")
        return comment[:COMMENT_MAX]
    if len(comment) > room:
        warnings.append(f"{label} comment is {len(comment)} characters; cut to {room} so the attribution fits")
        comment = comment[:room].rstrip()
    return f"{comment}{tail}"


def build_create_charges_plan(
    *,
    account_id: int,
    lines: list[dict[str, Any]],
    one_request_per_line: bool = False,
) -> list[dict[str, Any]]:
    """POST /Charges plan. lines hold final values (see prepare_create_charges)."""
    bodies: list[dict[str, Any]] = []
    for line in lines:
        body: dict[str, Any] = {
            "AccountID": int(account_id),
            "ChargeTypeID": int(line["charge_type_id"]),
            "Amount": float(line["amount"]),
            "TransactionDate": line["transaction_date"],
            "UnitID": int(line["unit_id"]),
            "Comment": line["comment_sent"],
        }
        if line.get("property_id"):
            body["PropertyID"] = int(line["property_id"])
        if line.get("reference"):
            body["Reference"] = str(line["reference"])[:REFERENCE_MAX]
        bodies.append(body)
    notes = [
        "Add new charges to a tenant ledger (AccountID is the TenantID)",
        "No saveOptions are sent: a hard-closed period or missing privilege returns an RM error",
    ]
    if one_request_per_line:
        return [
            {"method": "POST", "path": "/Charges", "json_body": [b], "notes": notes + [f"line {i} of {len(bodies)}"]}
            for i, b in enumerate(bodies, start=1)
        ]
    return [{"method": "POST", "path": "/Charges", "json_body": bodies, "notes": notes + ["one batch request"]}]


# ---------------------------------------------------------------- duplicates


def _same_money(a: Any, b: Any) -> bool:
    try:
        return Decimal(str(a)).quantize(Decimal("0.01")) == Decimal(str(b)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return False


def batch_duplicates(lines: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """(exact repeats, same type+amount+date with a different comment) inside one request."""
    exact: list[str] = []
    similar: list[str] = []
    seen_exact: dict[tuple, int] = {}
    seen_loose: dict[tuple, int] = {}
    for ln in lines:
        loose = (ln["charge_type_id"], str(ln["amount"]), ln["transaction_date"], ln["unit_id"])
        strict = loose + (ln["comment"].strip().lower(),)
        if strict in seen_exact:
            exact.append(f"line {ln['line']} repeats line {seen_exact[strict]}")
        else:
            seen_exact[strict] = ln["line"]
            if loose in seen_loose:
                similar.append(f"line {ln['line']} has the same type, amount and date as line {seen_loose[loose]}")
        seen_loose.setdefault(loose, ln["line"])
    return exact, similar


def ledger_duplicates(client: Any, account_id: int, lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Charges already on the ledger with the same type, amount and date as a requested line."""
    found: list[dict[str, Any]] = []
    by_type: dict[int, list[dict[str, Any]]] = {}
    for ln in lines:
        by_type.setdefault(int(ln["charge_type_id"]), []).append(ln)
    for type_id, group in by_type.items():
        rows = client.get_all(
            "/Charges",
            filters=f"AccountID,eq,{int(account_id)};ChargeTypeID,eq,{type_id}",
            fields="ChargeID,ID,Amount,TransactionDate,Comment,UnitID,ChargeTypeID",
            pagesize=100,
            max_pages=3,
        )
        for ln in group:
            for row in rows:
                if not isinstance(row, dict):
                    continue
                if _same_money(row.get("Amount"), ln["amount"]) and str(row.get("TransactionDate") or "")[:10] == ln["transaction_date"]:
                    found.append(
                        {
                            "line": ln["line"],
                            "existing_charge_id": row.get("ChargeID") or row.get("ID"),
                            "amount": row.get("Amount"),
                            "transaction_date": str(row.get("TransactionDate") or "")[:10],
                            "comment": row.get("Comment"),
                        }
                    )
    return found


# ---------------------------------------------------------------- orchestration


@dataclass
class Prepared:
    plan: list[dict[str, Any]]
    preview: dict[str, Any]
    meta: dict[str, Any]
    warnings: list[str]
    exact_batch_repeats: list[str]
    ledger_matches: list[dict[str, Any]]
    duplicate_check_error: str | None


def prepare_create_charges(
    client: Any,
    *,
    tenant_id: int | None,
    lease_id: int | None,
    specs: list[LineSpec],
    expected_gl_account: str = "",
    attribution: str | None = None,
    skip_duplicate_check: bool = False,
    one_request_per_line: bool = False,
    today: date | None = None,
) -> Prepared:
    """Validate everything and build the plan. Reads only; nothing is written here.

    Raises ValueError for anything the caller must fix. RM permission errors propagate.
    """
    today = today or date.today()
    account = resolve_account(client, tenant_id, lease_id)
    warnings = list(account.warnings)
    unit_choice = pick_units(account, [s.unit_id for s in specs])
    type_cache: dict[str, dict[str, Any]] = {}
    unit_cache: dict[int, dict[str, Any]] = {}
    final_lines: list[dict[str, Any]] = []
    for spec in specs:
        label = f"line {spec.index}"
        ctype = resolve_charge_type(client, spec.charge_type, type_cache)
        if expected_gl_account and not gl_matches(ctype, expected_gl_account):
            raise ValueError(
                f"{label}: charge type {ctype['code']} posts to GL {ctype.get('gl_account_number')} "
                f"(id {ctype.get('gl_account_id')}), not the expected {expected_gl_account!r}"
            )
        choice = unit_choice[spec.index]
        unit_raw = lookup_unit(client, choice["unit_id"], unit_cache)
        lease = choice["lease"]
        property_id = lease.get("PropertyID") or unit_raw.get("PropertyID")
        delta = (spec.transaction_date - today).days
        if delta > FUTURE_DAYS_WARNING:
            warnings.append(f"{label}: transaction date {spec.transaction_date} is {delta} days in the future")
        if -delta > PAST_DAYS_WARNING:
            warnings.append(f"{label}: transaction date {spec.transaction_date} is {-delta} days in the past")
        if len(spec.reference) > REFERENCE_MAX:
            warnings.append(f"{label}: reference is {len(spec.reference)} characters; cut to {REFERENCE_MAX}")
        sent = attribution_comment(spec.comment, attribution, warnings, label)
        final_lines.append(
            {
                "line": spec.index,
                "charge_type_id": ctype["charge_type_id"],
                "charge_type_code": ctype["code"],
                "charge_type_description": ctype.get("description"),
                "gl_account_id": ctype.get("gl_account_id"),
                "gl_account_number": ctype.get("gl_account_number"),
                "gl_account_name": ctype.get("gl_account_name"),
                "amount": f"{spec.amount:.2f}",
                "transaction_date": spec.transaction_date.isoformat(),
                "comment": spec.comment,
                "comment_sent": sent,
                "reference": spec.reference[:REFERENCE_MAX] or None,
                "unit_id": choice["unit_id"],
                "unit_name": unit_raw.get("Name"),
                "unit_defaulted": choice["defaulted"],
                "property_id": property_id,
                "lease_id": lease.get("LeaseID"),
            }
        )
    total = sum((Decimal(ln["amount"]) for ln in final_lines), Decimal("0.00"))
    exact, similar = batch_duplicates(final_lines)
    warnings.extend(f"possible repeat in this request: {s}" for s in similar)
    ledger: list[dict[str, Any]] = []
    dup_error: str | None = None
    if skip_duplicate_check:
        dup_state = "skipped (skip_duplicate_check=true)"
    else:
        try:
            ledger = ledger_duplicates(client, account.tenant_id, final_lines)
            dup_state = "GET /Charges AccountID + ChargeTypeID; matched on amount and date"
        except RMError as exc:
            if is_permission_error(exc):
                raise
            dup_error = f"duplicate check against the ledger failed: {exc}"
            dup_state = "failed"
    plan = build_create_charges_plan(
        account_id=account.tenant_id,
        lines=final_lines,
        one_request_per_line=one_request_per_line,
    )
    patterns = sorted({t["lookup_pattern"] for t in type_cache.values()})
    preview = {
        "tenant": {"tenant_id": account.tenant_id, "name": account.name, "status": account.status},
        "lease_id": account.lease.get("LeaseID") if account.lease else None,
        "line_count": len(final_lines),
        "total": f"{total:.2f}",
        "lines": [{k: v for k, v in ln.items()} for ln in final_lines],
        "request_style": "one POST /Charges per line" if one_request_per_line else "one POST /Charges for the whole batch",
        "duplicate_check": dup_state,
        "possible_duplicates_on_ledger": ledger,
        "repeated_lines_in_request": exact,
        "charge_type_lookup": patterns,
        "warnings": warnings,
        "note": (
            "Preview only. Nothing is sent to Rent Manager until dry_run=false with "
            "requested_by and approved_by."
        ),
    }
    meta = {
        "tenant_id": account.tenant_id,
        "lease_id": account.lease.get("LeaseID") if account.lease else lease_id,
        "unit_ids": sorted({ln["unit_id"] for ln in final_lines}),
        "property_ids": sorted({int(ln["property_id"]) for ln in final_lines if ln.get("property_id")}),
        "charge_type_ids": sorted({ln["charge_type_id"] for ln in final_lines}),
        "line_count": len(final_lines),
        "total": f"{total:.2f}",
        "lines": [
            {
                "line": ln["line"],
                "charge_type": ln["charge_type_code"],
                "amount": ln["amount"],
                "date": ln["transaction_date"],
                "unit_id": ln["unit_id"],
            }
            for ln in final_lines
        ],
        "duplicate_check": dup_state,
        "request_style": preview["request_style"],
        "kind": "tenant_charge_create",
    }
    return Prepared(plan, preview, meta, warnings, exact, ledger, dup_error)
