"""Thin Rent Manager MCP server — Phase A reads + Phase B guarded writes.

stdio by default. RM_MCP_TRANSPORT=streamable-http runs the remote mode in
remote.py (Cloudflare Access auth, financial and local-file tools withheld).
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

from .client import (
    RMClient,
    RMError,
    UDF_ASKING_RENT,
    UDF_LIST_FOR_LEASE,
    UDF_LIST_ON_TENANT_TURNER,
    response_total,
    sanitize_filter_text,
)
from .normalize import (
    normalize_address,
    normalize_charge,
    normalize_history_event,
    normalize_lease,
    normalize_open_receivable,
    normalize_owner,
    normalize_payment,
    normalize_person,
    normalize_property,
    normalize_prospect,
    normalize_recurring_charge,
    normalize_tenant,
    normalize_udf_field,
    normalize_unit,
    normalize_vendor,
    normalize_work_order,
)
from .close_guard import CloseBlockedError, status_close_reason
from .charges import (
    fetch_charge_types,
    match_charge_types,
    parse_line_specs,
    prepare_create_charges,
)
from .writes import (
    ALLOWLISTED_UDF_FIELD_IDS,
    add_attribution,
    NOTE_ENTITY_TYPES,
    build_add_note_plan,
    build_attach_bill_file_plan,
    build_attach_check_file_plan,
    build_attach_credit_card_file_plan,
    build_attach_vendor_file_plan,
    build_attach_work_order_photo_plan,
    build_create_check_plan,
    build_create_credit_card_transaction_plan,
    build_create_task_plan,
    build_create_vendor_bill_plan,
    build_create_work_order_plan,
    build_link_work_order_plan,
    build_update_check_plan,
    build_update_credit_card_transaction_plan,
    build_update_unit_udf_plan,
    build_update_vendor_bill_plan,
    build_update_work_order_plan,
    build_upload_history_attachment_plan,
    build_upload_unit_image_plan,
    guarded_write,
    has_enforced_attempt,
    load_write_matrix,
)
from .writes import attribution_enabled, attribution_text

logging.basicConfig(level=logging.INFO, stream=sys.stderr)
log = logging.getLogger("rm-mcp")

CATALOG_DIR = Path(__file__).resolve().parent / "catalog"

mcp = MCPServer(
    name="rent-manager",
    instructions=(
        "Rent Manager domain tools for Kline Properties. "
        "Prefer these named tools over raw RM endpoint calls. "
        "Strategy: coarse RM filters + Python join/filter/sort. "
        "If a result has meta.truncated true, the list stopped early — read meta.notice and meta.total before treating it as complete. "
        "People search, owners, contact history, receivables, recurring charges, and the rent roll are read-only. "
        "Prospect search, lease expirations, the renewal pipeline, appointments, tasks, and report runs are read-only GETs. "
        "Vacancy outlook and the delinquency summary are read-only GETs. "
        "Reads are primary. Phase B write tools default to dry_run=true; live writes require approved_by and requested_by. "
        "NEVER close a work order / service ticket: only a human closes one, after billing (closing early can leave work unbilled). "
        "Close requests are refused in code."
    ),
)

_client: RMClient | None = None
_udf_cache: list[dict[str, Any]] | None = None
_udf_source: Any = None
_wo_status_cache: dict[int, str] | None = None
_wo_category_cache: dict[int, str] | None = None
_wo_priority_cache: dict[int, str] | None = None


def client() -> RMClient:
    global _client
    if _client is None:
        _client = RMClient()
    return _client


def _ok(data: Any, **meta: Any) -> str:
    payload: dict[str, Any] = {"ok": True, "data": data}
    if meta:
        payload["meta"] = meta
    return json.dumps(payload, default=str)


def _err(exc: Exception) -> str:
    return json.dumps(
        {
            "ok": False,
            "error": {
                "type": exc.__class__.__name__,
                "message": str(exc),
                "status": getattr(exc, "status", None),
                "body": getattr(exc, "body", None),
            },
        },
        default=str,
    )


def _idempotency(idempotency_key: str, fallback: str) -> tuple[str, bool]:
    """Logged key, and whether the caller supplied one to enforce.

    A missing key still gets a fallback in the audit line so the attempt can
    be traced. That fallback is not a duplicate claim: hash() changes when
    the process restarts, and a second create with the same title is often
    a second real record. Money creates keep their existing reference lookup.
    """
    explicit = (idempotency_key or "").strip()
    if explicit:
        return explicit, True
    return fallback, False


def _clamp(n: int, lo: int, hi: int) -> int:
    return max(lo, min(int(n), hi))


class _FetchView:
    """truncated/total pair for a list that did not come straight from get_all."""

    def __init__(self, truncated: bool, total: int | None):
        self.truncated = bool(truncated)
        self.total = total


def _merged_source(*sources: Any) -> _FetchView:
    """One cutoff flag for a tool that joins more than one list."""
    present = [source for source in sources if source is not None]
    truncated_ones = [source for source in present if getattr(source, "truncated", False)]
    if len(truncated_ones) == 1:
        total = getattr(truncated_ones[0], "total", None)
    elif present:
        total = getattr(present[0], "total", None)
    else:
        total = None
    return _FetchView(bool(truncated_ones), total)


def _cutoff_meta(
    source: Any,
    shown: int,
    *,
    row_capped: bool = False,
    also_truncated: bool = False,
    notice: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """Meta for a list tool. truncated is true when the download or the row cap stopped early."""
    fetch_truncated = bool(getattr(source, "truncated", False)) or also_truncated
    total = getattr(source, "total", None)
    truncated = bool(fetch_truncated or row_capped)
    meta: dict[str, Any] = {"truncated": truncated, "total": total}
    if truncated:
        if notice:
            meta["notice"] = notice
        else:
            parts = [f"CUT OFF: this is not the full list. Showing {shown} row(s)."]
            if total is not None:
                parts.append(
                    f"Rent Manager reported {total} for this request (X-Total-Results)."
                )
            else:
                parts.append("Rent Manager did not report a total, so more rows may exist.")
            if fetch_truncated:
                parts.append("The page limit stopped the download before the end.")
            if row_capped:
                parts.append("A row limit stopped the results.")
            parts.append("Narrow the search or raise the limit before treating this as everyone.")
            meta["notice"] = " ".join(parts)
    meta.update(extra)
    return meta


def _header_view(response: Any, body_count: int) -> _FetchView:
    """A single response is cut off when X-Total-Results is larger than the body."""
    total = response_total(response)
    truncated = total is not None and total > body_count
    return _FetchView(truncated, total)


# GET /Tenants/{id}/Balance and GET /Owners/{id}/Balance catalog samples are a bare JSON number.
# A bare number is accepted. Otherwise the first of these, then one numeric field.
_BALANCE_FIELD_NAMES = (
    "Balance",
    "CurrentBalance",
    "BalanceDue",
    "NetBalance",
    "TotalBalance",
    "TenantBalance",
    "Amount",
    "OpenBalance",
)
_BALANCE_NOTE = (
    "Balance is from GET /Tenants/{id}/Balance and includes prepayments and credits. "
    "The response field is not fixed in this project: a bare number is used, otherwise the first "
    "known field (Balance, CurrentBalance, BalanceDue, NetBalance, TotalBalance, TenantBalance, "
    "Amount, OpenBalance), otherwise a single numeric field. "
    "Open charge lines are from GET /Tenants/{id}/OpenReceivables and are not added into the balance."
)


def _as_number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None or isinstance(value, (list, dict)):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "").replace("$", "")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _read_balance(payload: Any) -> tuple[float | None, str | None]:
    """Return (amount, field_name) from a Balance body. (None, None) if it is not recognizable."""
    if isinstance(payload, list):
        if len(payload) != 1:
            return None, None
        payload = payload[0]
    number = _as_number(payload)
    if number is not None:
        return round(number, 2), "number"
    if not isinstance(payload, dict):
        return None, None
    folded = {str(key).lower(): (str(key), value) for key, value in payload.items()}
    for name in _BALANCE_FIELD_NAMES:
        found = folded.get(name.lower())
        if not found:
            continue
        original, value = found
        amount = _as_number(value)
        if amount is not None:
            return round(amount, 2), original
    numeric = [(str(key), amount) for key, value in payload.items() if (amount := _as_number(value)) is not None]
    if len(payload) == 1 and len(numeric) == 1:
        return round(numeric[0][1], 2), numeric[0][0]
    named = [
        (key, amount)
        for key, amount in numeric
        if "balance" in key.lower() or key.lower().endswith("amount") or key.lower() == "amount"
    ]
    if len(named) == 1:
        return round(named[0][1], 2), named[0][0]
    return None, None


def _normalize_receivable(raw: dict[str, Any]) -> dict[str, Any]:
    """OpenReceivables rows are charge-like, but the amount field name varies."""
    adapted = dict(raw)
    if adapted.get("Amount") is None:
        for key in ("AmountDue", "OriginalAmount", "ChargeAmount", "TotalAmount"):
            if adapted.get(key) is not None:
                adapted["Amount"] = adapted[key]
                break
    if adapted.get("ChargeID") is None and adapted.get("ID") is None:
        for key in ("ReceivableID", "OpenReceivableID"):
            if adapted.get(key) is not None:
                adapted["ChargeID"] = adapted[key]
                break
    if adapted.get("AmountAllocated") is None:
        for key in ("AmountPaid", "AllocatedAmount"):
            if adapted.get(key) is not None:
                adapted["AmountAllocated"] = adapted[key]
                break
    return normalize_charge(adapted)


def _receivable_rows(rows: Any) -> list[dict[str, Any]]:
    items = list(rows or [])
    if (
        len(items) == 1
        and isinstance(items[0], dict)
        and not any(
            key in items[0]
            for key in ("ChargeID", "ID", "Amount", "AmountDue", "ChargeAmount", "OriginalAmount")
        )
    ):
        for key in ("OpenReceivables", "Items", "Results", "Data"):
            inner = items[0].get(key)
            if isinstance(inner, list):
                items = inner
                break
    return [_normalize_receivable(raw) for raw in items if isinstance(raw, dict)]


def _is_active_lease(raw: dict[str, Any]) -> bool:
    return not raw.get("MoveOutDate") and not raw.get("DepartureDate")


def _address_index(unit_names: list[str] | None = None) -> tuple[dict[str, dict[str, Any]], Any]:
    c = client()
    rows = c.get_all("/Units/Addresses", embeds="Unit", pagesize=500)
    idx: dict[str, dict[str, Any]] = {}
    name_set = set(unit_names) if unit_names is not None else None
    for row in rows:
        if not isinstance(row, dict):
            continue
        unit = row.get("Unit") or {}
        name = None
        unit_id = None
        if isinstance(unit, dict):
            name = unit.get("Name")
            unit_id = unit.get("UnitID")
        name = name or row.get("UnitName")
        if not name and unit_id is None:
            continue
        name_s = str(name) if name else None
        if name_set is not None and (name_s is None or name_s not in name_set):
            continue
        dto = normalize_address(row) or {}
        if name_s:
            idx[name_s] = dto
        if unit_id is not None:
            idx[f"id:{unit_id}"] = dto
    return idx, rows


def _attach_address(unit_raw: dict[str, Any], addr_idx: dict[str, dict[str, Any]] | None):
    if not addr_idx:
        return None
    name = str(unit_raw.get("Name")) if unit_raw.get("Name") is not None else None
    uid = unit_raw.get("UnitID")
    return (addr_idx.get(name) if name else None) or (
        addr_idx.get(f"id:{uid}") if uid is not None else None
    )


def _load_udf_catalog(force: bool = False) -> list[dict[str, Any]]:
    global _udf_cache, _udf_source
    if _udf_cache is not None and not force:
        return _udf_cache
    rows = client().get_all("/UserDefinedFields", pagesize=200)
    _udf_source = rows
    _udf_cache = [normalize_udf_field(r) for r in rows if isinstance(r, dict)]
    return _udf_cache


def _wo_lookups():
    global _wo_status_cache, _wo_category_cache, _wo_priority_cache
    c = client()
    if _wo_status_cache is None:
        rows = c.get_all("/ServiceManagerStatuses", pagesize=100)
        _wo_status_cache = {
            int(r["ServiceManagerStatusID"]): r.get("Name") or str(r.get("ServiceManagerStatusID"))
            for r in rows
            if isinstance(r, dict) and r.get("ServiceManagerStatusID") is not None
        }
    if _wo_category_cache is None:
        rows = c.get_all("/ServiceManagerCategories", pagesize=100)
        _wo_category_cache = {
            int(r["ServiceManagerCategoryID"]): r.get("Name") or str(r.get("ServiceManagerCategoryID"))
            for r in rows
            if isinstance(r, dict) and r.get("ServiceManagerCategoryID") is not None
        }
    if _wo_priority_cache is None:
        rows = c.get_all("/ServiceManagerPriorities", pagesize=50)
        _wo_priority_cache = {
            int(r["ServiceManagerPriorityID"]): r.get("Name") or str(r.get("ServiceManagerPriorityID"))
            for r in rows
            if isinstance(r, dict) and r.get("ServiceManagerPriorityID") is not None
        }
    return _wo_status_cache, _wo_category_cache, _wo_priority_cache


def _enrich_work_order(dto: dict[str, Any]) -> dict[str, Any]:
    statuses, categories, priorities = _wo_lookups()
    if not dto.get("status_name") and dto.get("status_id") is not None:
        try:
            dto["status_name"] = statuses.get(int(dto["status_id"]))
        except (TypeError, ValueError):
            pass
    if dto.get("category_id") is not None:
        try:
            dto["category_name"] = categories.get(int(dto["category_id"]))
        except (TypeError, ValueError):
            dto["category_name"] = None
    else:
        dto["category_name"] = None
    if dto.get("priority_id") is not None:
        try:
            dto["priority_name"] = priorities.get(int(dto["priority_id"]))
        except (TypeError, ValueError):
            dto["priority_name"] = None
    else:
        dto["priority_name"] = None
    return dto


def _pick_active_lease(leases: list[Any]) -> dict[str, Any] | None:
    active = [x for x in leases if isinstance(x, dict) and _is_active_lease(x)]
    if active:
        return active[0]
    if leases and isinstance(leases[0], dict):
        return leases[0]
    return None


def _tenant_from_row(raw: dict[str, Any]) -> dict[str, Any]:
    dto = normalize_tenant(raw)
    leases = raw.get("Leases") or []
    if isinstance(leases, list):
        pick = _pick_active_lease(leases)
        if pick:
            dto["unit_id"] = pick.get("UnitID") or dto.get("unit_id")
            if not dto.get("move_in_date"):
                mid = pick.get("MoveInDate") or pick.get("ArrivalDate")
                dto["move_in_date"] = (str(mid)[:10] if mid else None)
            dto["active_lease"] = normalize_lease(pick)
            dto["leases"] = [normalize_lease(x) for x in leases if isinstance(x, dict)]
        else:
            dto["active_lease"] = None
            dto["leases"] = []
    return dto


def _digits(s: str) -> str:
    return re.sub(r"\D+", "", s or "")


@mcp.tool()
def rm_auth_status() -> str:
    """Report the cached Rent Manager token. Does not log in or call the API.

    A missing token is reported as such. The next real tool call logs in once
    if Rent Manager requires it. This check never spends a daily login.
    """
    try:
        return _ok(client().auth_status())
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_find_property(query: str, active_only: bool = True, limit: int = 20) -> str:
    """Find properties by name contains-match. Returns normalized property DTOs.

    Use rm_get_property when you already have property_id.
    """
    try:
        q_raw = (query or "").strip()
        q = sanitize_filter_text(q_raw)
        if not q:
            return _err(ValueError("query is required"))
        filters = f"Name,ct,{q}"
        if active_only:
            filters = f"{filters};IsActive,eq,true"
        rows = client().get_all(
            "/Properties",
            filters=filters,
            fields="PropertyID,Name,ShortName,IsActive",
            pagesize=100,
        )
        full = [normalize_property(r) for r in rows if isinstance(r, dict)]
        cap = _clamp(limit, 1, 100)
        data = full[:cap]
        return _ok(
            data,
            **_cutoff_meta(rows, len(data), row_capped=len(full) > cap, count=len(data), query=q_raw),
        )
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_get_property(property_id: int) -> str:
    """Get one property by PropertyID. Returns normalized property DTO.

    Prefer this when you already have property_id. Use rm_find_property for name search.
    """
    try:
        pid = int(property_id)
        rows = client().get_all(
            "/Properties",
            filters=f"PropertyID,eq,{pid}",
            fields="PropertyID,Name,ShortName,IsActive",
            pagesize=5,
        )
        if not rows:
            return _ok(None, found=False, property_id=pid)
        return _ok(normalize_property(rows[0]), found=True)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_list_for_lease(
    property_id: int | None = None,
    include_addresses: bool = True,
    limit: int = 200,
) -> str:
    """List units marked List For Lease (UDF 731 = Yes) on active properties.

    Uses /Units with embeds=UserDefinedValues. Never uses /Units/search.
    """
    try:
        filters = (
            f"UserDefinedValues.UserDefinedFieldID,eq,{UDF_LIST_FOR_LEASE};"
            "UserDefinedValues.Value,eq,Yes;Property.IsActive,eq,true"
        )
        if property_id is not None:
            filters = f"{filters};PropertyID,eq,{int(property_id)}"
        rows = client().get_all(
            "/Units",
            filters=filters,
            embeds="UserDefinedValues",
            pagesize=200,
        )
        names = [str(r.get("Name")) for r in rows if isinstance(r, dict) and r.get("Name")]
        addr_idx: dict[str, dict[str, Any]] = {}
        addr_source = None
        if include_addresses and names:
            addr_idx, addr_source = _address_index(names)
        units = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            addr = _attach_address(r, addr_idx) if include_addresses else None
            units.append(normalize_unit(r, address=addr))
        cap = _clamp(limit, 1, 500)
        data = units[:cap]
        return _ok(
            data,
            **_cutoff_meta(
                _merged_source(rows, addr_source),
                len(data),
                row_capped=len(units) > cap,
                count=len(data),
                property_id=property_id,
                udf_list_for_lease=UDF_LIST_FOR_LEASE,
            ),
        )
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_unit_detail(unit_id: int | None = None, unit_name: str | None = None) -> str:
    """Get one unit by UnitID or exact unit Name, with UDFs and address when available."""
    try:
        if unit_id is None and not unit_name:
            return _err(ValueError("Provide unit_id or unit_name"))
        c = client()
        if unit_id is not None:
            filters = f"UnitID,eq,{int(unit_id)}"
        else:
            filters = f"Name,eq,{sanitize_filter_text(str(unit_name).strip())}"
        rows = c.get_all(
            "/Units",
            filters=filters,
            embeds="UserDefinedValues",
            pagesize=50,
        )
        if not rows:
            return _ok(None, found=False)
        raw = rows[0]
        name = str(raw.get("Name") or "")
        addr = None
        if name:
            safe_name = sanitize_filter_text(name)
            addr_rows = c.get_all(
                "/Units/Addresses",
                filters=f"Unit.Name,eq,{safe_name}",
                embeds="Unit",
                pagesize=20,
            ) if safe_name else []
            if addr_rows and isinstance(addr_rows[0], dict):
                addr = normalize_address(addr_rows[0])
        return _ok(normalize_unit(raw, address=addr), found=True)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_find_unit(
    query: str | None = None,
    property_id: int | None = None,
    unit_id: int | None = None,
    limit: int = 25,
) -> str:
    """Find units by partial name and/or property_id/unit_id. Returns normalized unit DTOs."""
    try:
        if unit_id is None and not query and property_id is None:
            return _err(ValueError("Provide query, property_id, and/or unit_id"))
        filters_parts: list[str] = []
        if unit_id is not None:
            filters_parts.append(f"UnitID,eq,{int(unit_id)}")
        if property_id is not None:
            filters_parts.append(f"PropertyID,eq,{int(property_id)}")
        filters = ";".join(filters_parts) if filters_parts else None
        rows = client().get_all(
            "/Units",
            filters=filters,
            embeds="UserDefinedValues",
            pagesize=200,
            max_pages=20 if property_id is not None or unit_id is not None else 5,
        )
        q = (query or "").strip().lower()
        cap = _clamp(limit, 1, 100)
        out = []
        row_capped = False
        for r in rows:
            if not isinstance(r, dict):
                continue
            name = str(r.get("Name") or "")
            if q and q not in name.lower() and q not in str(r.get("UnitID") or ""):
                continue
            if len(out) >= cap:
                row_capped = True
                break
            out.append(normalize_unit(r))
        return _ok(
            out,
            **_cutoff_meta(
                rows,
                len(out),
                row_capped=row_capped,
                count=len(out),
                query=query,
                property_id=property_id,
                unit_id=unit_id,
            ),
        )
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_occupancy(property_id: int) -> str:
    """Occupancy summary for a property: active leases vs units, vacant list."""
    try:
        pid = int(property_id)
        c = client()
        units = c.get_all(
            "/Units",
            filters=f"PropertyID,eq,{pid}",
            fields="UnitID,Name,PropertyID",
            pagesize=200,
        )
        leases = c.get_all(
            "/Leases",
            filters=f"PropertyID,eq,{pid}",
            pagesize=200,
        )
        unit_map = {}
        for u in units:
            if not isinstance(u, dict):
                continue
            uid = u.get("UnitID")
            unit_map[uid] = u.get("Name") or f"Unit {uid}"

        active = [
            normalize_lease(l)
            for l in leases
            if isinstance(l, dict) and _is_active_lease(l)
        ]
        occupied_ids = {l["unit_id"] for l in active if l.get("unit_id") is not None}
        vacant = [
            {"unit_id": uid, "name": name}
            for uid, name in sorted(unit_map.items(), key=lambda kv: str(kv[1]))
            if uid not in occupied_ids
        ]

        tenant_ids = sorted({l["tenant_id"] for l in active if l.get("tenant_id") is not None})
        name_map: dict[Any, str] = {}
        if tenant_ids:
            id_list = ",".join(str(t) for t in tenant_ids)
            tenants = c.get_all(
                "/Tenants",
                filters=f"TenantID,in,({id_list})",
                fields="TenantID,Name,Status",
                pagesize=200,
            )
            name_map = {
                t.get("TenantID"): t.get("Name") or "?"
                for t in tenants
                if isinstance(t, dict)
            }

        occupied = []
        for l in sorted(active, key=lambda x: str(unit_map.get(x.get("unit_id"), ""))):
            occupied.append(
                {
                    **l,
                    "unit_name": unit_map.get(l.get("unit_id")),
                    "tenant_name": name_map.get(l.get("tenant_id")),
                }
            )

        total = len(unit_map)
        occ_n = len(occupied_ids)
        summary = {
            "property_id": pid,
            "total_units": total,
            "occupied_units": occ_n,
            "vacant_units": len(vacant),
            "occupancy_pct": round(100.0 * occ_n / total, 1) if total else 0.0,
            "occupied": occupied,
            "vacant": vacant,
        }
        source = _merged_source(units, leases, tenants if tenant_ids else None)
        notice = None
        if source.truncated:
            notice = (
                "CUT OFF: the unit, lease, or tenant list stopped early, so this occupancy "
                "summary can be missing units or residents. Do not treat the counts as complete."
            )
        return _ok(summary, **_cutoff_meta(source, total, notice=notice, property_id=pid))
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_current_tenants(property_id: int, limit: int = 200) -> str:
    """List current tenants for a property."""
    try:
        pid = int(property_id)
        rows = client().get_all(
            "/Tenants",
            filters=f"PropertyID,eq,{pid};Status,eq,Current",
            embeds="Leases",
            pagesize=200,
        )
        full = [_tenant_from_row(r) for r in rows if isinstance(r, dict)]
        cap = _clamp(limit, 1, 500)
        data = full[:cap]
        return _ok(
            data,
            **_cutoff_meta(rows, len(data), row_capped=len(full) > cap, count=len(data), property_id=pid),
        )
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_find_tenant(
    query: str | None = None,
    property_id: int | None = None,
    status: str = "Current",
    tenant_id: int | None = None,
    limit: int = 25,
) -> str:
    """Find tenants by name/email/phone fragment, property, status, or tenant_id.

    Coarse RM filters + Python matching for phone/email fragments.
    status: Current|Past|Prospect|Any
    """
    try:
        if tenant_id is None and not query and property_id is None:
            return _err(ValueError("Provide query, property_id, and/or tenant_id"))
        filters_parts: list[str] = []
        if tenant_id is not None:
            filters_parts.append(f"TenantID,eq,{int(tenant_id)}")
        if property_id is not None:
            filters_parts.append(f"PropertyID,eq,{int(property_id)}")
        st = sanitize_filter_text((status or "Current").strip())
        if st and st.lower() != "any":
            filters_parts.append(f"Status,eq,{st}")
        filters = ";".join(filters_parts) if filters_parts else None

        # Name contains only when no tenant_id and query looks like a name.
        # Delimiters are stripped so a comma or semicolon cannot add a clause.
        q = (query or "").strip()
        q_filter = sanitize_filter_text(q) if q else ""
        use_name_filter = bool(q_filter) and tenant_id is None and "@" not in q and not _digits(q)
        if use_name_filter:
            name_filter = f"Name,ct,{q_filter}"
            filters = f"{filters};{name_filter}" if filters else name_filter

        rows = client().get_all(
            "/Tenants",
            filters=filters,
            embeds="Leases,Contacts",
            pagesize=100,
            max_pages=10,
        )
        q_lower = q.lower()
        q_digits = _digits(q)
        cap = _clamp(limit, 1, 100)
        out = []
        row_capped = False
        for r in rows:
            if not isinstance(r, dict):
                continue
            dto = _tenant_from_row(r)
            if q and not use_name_filter:
                hay = " ".join(
                    str(x or "")
                    for x in [
                        dto.get("name"),
                        dto.get("email"),
                        dto.get("phone"),
                        dto.get("first_name"),
                        dto.get("last_name"),
                        json.dumps(dto.get("contacts") or []),
                    ]
                ).lower()
                if q_lower not in hay and not (q_digits and q_digits in _digits(hay)):
                    continue
            if len(out) >= cap:
                row_capped = True
                break
            out.append(dto)
        return _ok(
            out,
            **_cutoff_meta(
                rows,
                len(out),
                row_capped=row_capped,
                count=len(out),
                query=query,
                property_id=property_id,
                status=status,
                tenant_id=tenant_id,
            ),
        )
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_tenant_detail(tenant_id: int) -> str:
    """Get one tenant by TenantID with contacts and leases (active lease highlighted)."""
    try:
        tid = int(tenant_id)
        rows = client().get_all(
            "/Tenants",
            filters=f"TenantID,eq,{tid}",
            embeds="Leases,Contacts",
            pagesize=5,
        )
        if not rows:
            return _ok(None, found=False, tenant_id=tid)
        return _ok(_tenant_from_row(rows[0]), found=True)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_lease_detail(lease_id: int) -> str:
    """Get one lease by LeaseID. Returns normalized lease DTO with is_active flag."""
    try:
        lid = int(lease_id)
        rows = client().get_all(
            "/Leases",
            filters=f"LeaseID,eq,{lid}",
            pagesize=5,
        )
        if not rows:
            return _ok(None, found=False, lease_id=lid)
        return _ok(normalize_lease(rows[0]), found=True)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_list_leases(
    property_id: int | None = None,
    unit_id: int | None = None,
    tenant_id: int | None = None,
    active_only: bool = True,
    ending_within_days: int | None = None,
    limit: int = 200,
) -> str:
    """List leases with optional property/unit/tenant filters.

    active_only uses Python rule: no MoveOutDate and no DepartureDate.
    ending_within_days is best-effort on departure/move-out dates when present.
    """
    try:
        filters_parts: list[str] = []
        if property_id is not None:
            filters_parts.append(f"PropertyID,eq,{int(property_id)}")
        if unit_id is not None:
            filters_parts.append(f"UnitID,eq,{int(unit_id)}")
        if tenant_id is not None:
            filters_parts.append(f"TenantID,eq,{int(tenant_id)}")
        if not filters_parts:
            return _err(ValueError("Provide property_id, unit_id, and/or tenant_id"))
        rows = client().get_all(
            "/Leases",
            filters=";".join(filters_parts),
            pagesize=200,
        )
        today = date.today()
        cap = _clamp(limit, 1, 500)
        out = []
        row_capped = False
        for r in rows:
            if not isinstance(r, dict):
                continue
            if active_only and not _is_active_lease(r):
                continue
            dto = normalize_lease(r)
            if ending_within_days is not None:
                end = dto.get("departure_date") or dto.get("move_out_date")
                if not end:
                    continue
                try:
                    end_d = date.fromisoformat(str(end)[:10])
                except ValueError:
                    continue
                delta = (end_d - today).days
                if delta < 0 or delta > int(ending_within_days):
                    continue
                dto["days_until_end"] = delta
            if len(out) >= cap:
                row_capped = True
                break
            out.append(dto)
        return _ok(
            out,
            **_cutoff_meta(
                rows,
                len(out),
                row_capped=row_capped,
                count=len(out),
                property_id=property_id,
                unit_id=unit_id,
                tenant_id=tenant_id,
                active_only=active_only,
            ),
        )
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_unit_udfs(unit_id: int | None = None, unit_name: str | None = None) -> str:
    """Get all UDFs for one unit, plus known leasing fields (731/732/710)."""
    try:
        if unit_id is None and not unit_name:
            return _err(ValueError("Provide unit_id or unit_name"))
        detail = json.loads(rm_unit_detail(unit_id=unit_id, unit_name=unit_name))
        if not detail.get("ok"):
            return json.dumps(detail)
        unit = detail.get("data")
        if not unit:
            return _ok(None, found=False)
        return _ok(
            {
                "unit_id": unit.get("unit_id"),
                "name": unit.get("name"),
                "property_id": unit.get("property_id"),
                "list_for_lease": unit.get("list_for_lease"),
                "asking_rent": unit.get("asking_rent"),
                "list_on_tenant_turner": unit.get("list_on_tenant_turner"),
                "udfs": unit.get("udfs"),
            },
            found=True,
        )
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_vacancy_board(
    property_id: int | None = None,
    include_addresses: bool = True,
    limit: int = 300,
) -> str:
    """Leasing board: vacant and/or list-for-lease units with asking rent and completeness flags.

    Compound tool: units + leases + UDFs + addresses joined in Python.
    """
    try:
        c = client()
        filters = "Property.IsActive,eq,true"
        if property_id is not None:
            filters = f"{filters};PropertyID,eq,{int(property_id)}"
        units = c.get_all(
            "/Units",
            filters=filters,
            embeds="UserDefinedValues",
            pagesize=200,
            max_pages=30,
        )
        # leases for occupancy — property scoped when possible
        if property_id is not None:
            leases = c.get_all("/Leases", filters=f"PropertyID,eq,{int(property_id)}", pagesize=200)
        else:
            # portfolio-wide is heavy; still do it but cap pages
            leases = c.get_all("/Leases", pagesize=500, max_pages=20)

        occupied_unit_ids = {
            l.get("UnitID")
            for l in leases
            if isinstance(l, dict) and _is_active_lease(l) and l.get("UnitID") is not None
        }

        names = [str(u.get("Name")) for u in units if isinstance(u, dict) and u.get("Name")]
        addr_idx: dict[str, dict[str, Any]] = {}
        addr_source = None
        if include_addresses and names:
            addr_idx, addr_source = _address_index(names)

        board = []
        for u in units:
            if not isinstance(u, dict):
                continue
            uid = u.get("UnitID")
            is_vacant = uid not in occupied_unit_ids
            dto = normalize_unit(u, address=_attach_address(u, addr_idx) if include_addresses else None)
            list_for_lease = bool(dto.get("list_for_lease"))
            if not is_vacant and not list_for_lease:
                continue
            missing = []
            if list_for_lease and dto.get("asking_rent") is None:
                missing.append("asking_rent")
            if list_for_lease and not (dto.get("address") or {}).get("full"):
                missing.append("address")
            if list_for_lease and dto.get("list_on_tenant_turner") is None:
                missing.append("tenant_turner_flag")
            board.append(
                {
                    **dto,
                    "is_vacant": is_vacant,
                    "is_list_for_lease": list_for_lease,
                    "missing_fields": missing,
                    "listing_complete": list_for_lease and not missing,
                }
            )

        board.sort(
            key=lambda x: (
                0 if x.get("is_list_for_lease") else 1,
                0 if x.get("is_vacant") else 1,
                str(x.get("property_id")),
                str(x.get("name") or ""),
            )
        )
        cap = _clamp(limit, 1, 1000)
        row_capped = len(board) > cap
        board = board[:cap]
        summary = {
            "total": len(board),
            "vacant": sum(1 for x in board if x.get("is_vacant")),
            "list_for_lease": sum(1 for x in board if x.get("is_list_for_lease")),
            "listing_complete": sum(1 for x in board if x.get("listing_complete")),
            "missing_asking_rent": sum(1 for x in board if "asking_rent" in (x.get("missing_fields") or [])),
        }
        source = _merged_source(units, leases, addr_source)
        notice = None
        if source.truncated or row_capped:
            notice = (
                "CUT OFF: this board is not the full vacancy list. A unit, lease, or address "
                "download stopped early, or the row limit was hit. Counts can be short."
            )
        return _ok(
            board,
            **_cutoff_meta(
                source,
                len(board),
                row_capped=row_capped,
                notice=notice,
                count=len(board),
                summary=summary,
                property_id=property_id,
            ),
        )
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_list_prospects(
    property_id: int | None = None,
    query: str | None = None,
    limit: int = 50,
) -> str:
    """List prospects, optionally filtered by property_id and/or name query."""
    try:
        filters_parts: list[str] = []
        if property_id is not None:
            filters_parts.append(f"PropertyID,eq,{int(property_id)}")
        q_raw = (query or "").strip()
        q = sanitize_filter_text(q_raw) if q_raw else ""
        if q:
            filters_parts.append(f"Name,ct,{q}")
        filters = ";".join(filters_parts) if filters_parts else None
        rows = client().get_all(
            "/Prospects",
            filters=filters,
            pagesize=100,
            max_pages=10 if filters else 3,
        )
        full = [normalize_prospect(r) for r in rows if isinstance(r, dict)]
        cap = _clamp(limit, 1, 200)
        data = full[:cap]
        return _ok(
            data,
            **_cutoff_meta(
                rows,
                len(data),
                row_capped=len(full) > cap,
                count=len(data),
                property_id=property_id,
                query=query,
            ),
        )
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_list_work_orders(
    property_id: int | None = None,
    unit_id: int | None = None,
    tenant_id: int | None = None,
    open_only: bool = True,
    min_age_days: float | None = None,
    limit: int = 50,
) -> str:
    """List service manager work orders (issues).

    Uses proven embeds Status,Units,Properties,Tenants,Vendor. Python filters by
    property/unit/tenant/age. open_only -> IsClosed,eq,false when possible.
    """
    try:
        filters = "IsClosed,eq,false" if open_only else None
        # Pull a bounded set; join/filter in Python for property/unit
        rows = client().get_all(
            "/ServiceManagerIssues",
            filters=filters,
            embeds="Status,Units,Properties,Tenants,Vendor,AssignedToUser",
            pagesize=100,
            max_pages=5,
        )
        cap = _clamp(limit, 1, 200)
        out = []
        row_capped = False
        for r in rows:
            if not isinstance(r, dict):
                continue
            dto = _enrich_work_order(normalize_work_order(r))
            if property_id is not None and dto.get("property_id") != int(property_id):
                # also check embedded lists if property_id missing on dto
                if dto.get("property_id") is not None:
                    continue
                props = r.get("Properties") or []
                if not any(isinstance(p, dict) and p.get("PropertyID") == int(property_id) for p in props):
                    continue
                dto["property_id"] = int(property_id)
            if unit_id is not None and dto.get("unit_id") != int(unit_id):
                units = r.get("Units") or []
                if not any(isinstance(u, dict) and u.get("UnitID") == int(unit_id) for u in units):
                    continue
                dto["unit_id"] = int(unit_id)
            if tenant_id is not None and dto.get("tenant_id") != int(tenant_id):
                tens = r.get("Tenants") or []
                if not any(isinstance(t, dict) and t.get("TenantID") == int(tenant_id) for t in tens):
                    continue
                dto["tenant_id"] = int(tenant_id)
            if min_age_days is not None:
                age = dto.get("age_days")
                if age is None or float(age) < float(min_age_days):
                    continue
            if len(out) >= cap:
                row_capped = True
                break
            out.append(dto)
        # sort oldest first when age present
        out.sort(key=lambda x: (-(x.get("age_days") or 0), str(x.get("work_order_id"))))
        return _ok(
            out,
            **_cutoff_meta(
                rows,
                len(out),
                row_capped=row_capped,
                count=len(out),
                open_only=open_only,
                property_id=property_id,
                unit_id=unit_id,
                tenant_id=tenant_id,
                note="RM work orders often lack bare PropertyID; embeds used. Create/update use collection POST upsert.",
            ),
        )
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_work_order_detail(work_order_id: int) -> str:
    """Get one service manager work order by ID, with status/unit/property/tenant embeds when available."""
    try:
        wid = int(work_order_id)
        c = client()
        # direct get
        r = c.request(
            "GET",
            f"/ServiceManagerIssues/{wid}",
            params={"embeds": "Status,Units,Properties,Tenants,Vendor,AssignedToUser"},
        )
        raw = r.json() if r.content else None
        if not raw:
            return _ok(None, found=False, work_order_id=wid)
        if isinstance(raw, list):
            raw = raw[0] if raw else None
        if not isinstance(raw, dict):
            return _ok(None, found=False, work_order_id=wid)
        dto = _enrich_work_order(normalize_work_order(raw))
        return _ok(dto, found=True)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_list_vendors(query: str | None = None, limit: int = 50) -> str:
    """List vendors. Optional name contains filter (Python-side if RM filter flaky)."""
    try:
        q_raw = (query or "").strip()
        q = sanitize_filter_text(q_raw) if q_raw else ""
        filters = f"Name,ct,{q}" if q else None
        try:
            rows = client().get_all("/Vendors", filters=filters, pagesize=100, max_pages=5)
            source = rows
        except Exception:
            rows = client().get_all("/Vendors", pagesize=100, max_pages=5)
            source = rows
            if q:
                ql = q.lower()
                rows = [r for r in rows if isinstance(r, dict) and ql in str(r.get("Name") or "").lower()]
        full = [normalize_vendor(r) for r in rows if isinstance(r, dict)]
        cap = _clamp(limit, 1, 200)
        data = full[:cap]
        return _ok(
            data,
            **_cutoff_meta(source, len(data), row_capped=len(full) > cap, count=len(data), query=query),
        )
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_list_open_charges(
    property_id: int | None = None,
    tenant_id: int | None = None,
    limit: int = 100,
) -> str:
    """List open charges (IsFullyAllocated=false). Filter by tenant AccountID and/or property in Python/RM."""
    try:
        filters_parts = ["IsFullyAllocated,eq,false"]
        if tenant_id is not None:
            filters_parts.append(f"AccountID,eq,{int(tenant_id)}")
        if property_id is not None:
            filters_parts.append(f"PropertyID,eq,{int(property_id)}")
        rows = client().get_all(
            "/Charges",
            filters=";".join(filters_parts),
            pagesize=100,
            max_pages=10 if tenant_id or property_id else 3,
        )
        full = [normalize_charge(r) for r in rows if isinstance(r, dict)]
        # newest first
        full.sort(key=lambda x: str(x.get("transaction_date") or ""), reverse=True)
        cap = _clamp(limit, 1, 500)
        data = full[:cap]
        total_balance = round(sum(float(x.get("balance") or 0) for x in data), 2)
        return _ok(
            data,
            **_cutoff_meta(
                rows,
                len(data),
                row_capped=len(full) > cap,
                count=len(data),
                total_balance=total_balance,
                property_id=property_id,
                tenant_id=tenant_id,
            ),
        )
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_tenant_balance(tenant_id: int, include_charges: bool = True, limit_charges: int = 50) -> str:
    """Tenant balance from Rent Manager, including prepayments and credits.

    The amount is GET /Tenants/{id}/Balance (a plain number), not a sum of open charges.
    Open charge lines, when included, are GET /Tenants/{id}/OpenReceivables.
    Those lines are also available on their own from rm_tenant_open_receivables.
    """
    try:
        tid = int(tenant_id)
        # tenant header
        trows = client().get_all(
            "/Tenants",
            filters=f"TenantID,eq,{tid}",
            embeds="Leases,Contacts",
            pagesize=5,
        )
        tenant = _tenant_from_row(trows[0]) if trows else {"tenant_id": tid}
        balance_response = client().request("GET", f"/Tenants/{tid}/Balance")
        balance_body = balance_response.json() if balance_response.content else None
        balance, balance_field = _read_balance(balance_body)
        payload: dict[str, Any] = {
            "tenant": tenant,
            "balance": balance,
            "balance_source": f"GET /Tenants/{tid}/Balance",
            "balance_field": balance_field,
            "balance_note": _BALANCE_NOTE,
        }
        source: Any = _FetchView(False, None)
        shown = 0
        row_capped = False
        notice = None
        if include_charges:
            rows = client().get_all(
                f"/Tenants/{tid}/OpenReceivables",
                pagesize=100,
                max_pages=10,
            )
            charges = _receivable_rows(rows)
            charges.sort(key=lambda x: str(x.get("transaction_date") or ""))
            cap = _clamp(limit_charges, 1, 200)
            shown_charges = charges[:cap]
            row_capped = len(charges) > cap
            payload["open_charge_count"] = len(charges)
            payload["oldest_open_charge_date"] = charges[0]["transaction_date"] if charges else None
            payload["open_charges"] = shown_charges
            source = rows
            shown = len(shown_charges)
            if rows.truncated or row_capped:
                notice = (
                    "CUT OFF: the open-charge lines stopped early. "
                    f"Showing {shown} line(s). The balance amount is the full Rent Manager "
                    "balance, not a sum of these lines."
                )
        return _ok(
            payload,
            **_cutoff_meta(
                source,
                shown,
                row_capped=row_capped,
                notice=notice,
                tenant_id=tid,
                balance_is_complete=balance is not None,
            ),
        )
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_list_payments(tenant_id: int, limit: int = 25) -> str:
    """List recent payments for a tenant (AccountID=TenantID), newest first.

    Newest first is requested from Rent Manager (orderby=TransactionDate DESC),
    not by sorting a capped page in Python.
    """
    try:
        tid = int(tenant_id)
        cap = _clamp(limit, 1, 200)
        rows = client().get_all(
            "/Payments",
            filters=f"AccountID,eq,{tid}",
            orderby="TransactionDate DESC",
            pagesize=cap,
            max_pages=1,
        )
        data = [normalize_payment(r) for r in rows if isinstance(r, dict)]
        return _ok(data, **_cutoff_meta(rows, len(data), count=len(data), tenant_id=tid))
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_list_udfs(parent_type: str | None = None, query: str | None = None, limit: int = 200) -> str:
    """List UserDefinedField definitions. Optional parent_type (Unit/Tenant/...) and name query.

    Note: RM ParentType filter can 400 — full pull + Python filter.
    """
    try:
        rows = _load_udf_catalog()
        pt = (parent_type or "").strip().lower()
        q = (query or "").strip().lower()
        cap = _clamp(limit, 1, 500)
        out = []
        row_capped = False
        for r in rows:
            if pt and str(r.get("parent_type") or "").lower() != pt:
                continue
            if q and q not in str(r.get("name") or "").lower() and q not in str(r.get("field_id") or ""):
                continue
            if len(out) >= cap:
                row_capped = True
                break
            out.append(r)
        return _ok(
            out,
            **_cutoff_meta(
                _udf_source,
                len(out),
                row_capped=row_capped,
                count=len(out),
                parent_type=parent_type,
                query=query,
                known_unit_udfs={
                    "731": "List For Lease",
                    "732": "Asking Rent",
                    "710": "List on Tenant Turner?",
                },
            ),
        )
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_describe_resource(name: str | None = None) -> str:
    """Describe known RM resources/filters from local catalog (not live OpenAPI).

    Pass name like Units, Tenants, Charges, ServiceManagerIssues — or omit for full catalog.
    """
    try:
        path = CATALOG_DIR / "resources.json"
        data = json.loads(path.read_text())
        if name:
            key = None
            for k in data.get("resources", {}):
                if k.lower() == name.lower() or name.lower() in k.lower():
                    key = k
                    break
            if not key:
                return _ok(None, found=False, name=name, available=sorted(data.get("resources", {}).keys()))
            return _ok({"name": key, **data["resources"][key]}, found=True, strategy=data.get("strategy"))
        return _ok(data)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_whoami_capabilities() -> str:
    """Probe which key read endpoints respond, using a cached token only.

    Does not log in. If no token is cached, probes are skipped so this check
    cannot spend one of the 10 daily AuthorizeUser logins. Does not attempt writes.
    """
    try:
        c = client()
        auth = c.auth_status()
        probes = [
            "/Properties",
            "/Units",
            "/Tenants",
            "/Leases",
            "/UserDefinedFields",
            "/ServiceManagerIssues",
            "/Vendors",
            "/Charges",
            "/Payments",
            "/Prospects",
            "/Notes",
            "/Contacts",
        ]
        results = {}
        if not auth.get("token_present"):
            for path in probes:
                results[path] = {
                    "status": None,
                    "ok": False,
                    "skipped": True,
                    "error": "No cached token; probe skipped so this check does not log in.",
                }
        else:
            for path in probes:
                try:
                    # allow_reauth=False: a rejected token is reported, not refreshed.
                    r = c.request("GET", path, params={"pagesize": 1}, allow_reauth=False)
                    results[path] = {
                        "status": r.status_code,
                        "ok": True,
                        "total": r.headers.get("X-Total-Results"),
                    }
                except Exception as exc:  # noqa: BLE001
                    results[path] = {
                        "status": getattr(exc, "status", None),
                        "ok": False,
                        "error": str(exc)[:160],
                    }
        return _ok(
            {
                "auth": auth,
                "reads": results,
                "writes": load_write_matrix().get("summary") or {
                    "note": "See rm_write_matrix_status / catalog/write_matrix.json",
                    "account_mode": "mostly_read_only",
                },
                "strategy": "coarse RM filters + Python join/filter/sort",
            }
        )
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_list_notes(limit: int = 20) -> str:
    """List RM /Notes feed. Warning: this instance returns a tiny global set (not full tenant history)."""
    try:
        rows = client().get_all("/Notes", pagesize=50, max_pages=2)
        full = [
            {
                "note_id": r.get("NoteID"),
                "name": r.get("Name"),
                "description": r.get("Description"),
            }
            for r in rows
            if isinstance(r, dict)
        ]
        cap = _clamp(limit, 1, 100)
        data = full[:cap]
        return _ok(
            data,
            **_cutoff_meta(
                rows,
                len(data),
                row_capped=len(full) > cap,
                count=len(data),
                warning="Notes endpoint appears to be templates/global only on this account — not a full history API.",
            ),
        )
    except Exception as exc:  # noqa: BLE001
        return _err(exc)



@mcp.tool()
def rm_write_matrix_status() -> str:
    """Show Phase B write capability matrix for this RM account (from last probe)."""
    try:
        data = load_write_matrix()
        return _ok(data, source=str(CATALOG_DIR / "write_matrix.json"))
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_list_history(entity_type: str, parent_id: int, limit: int = 25) -> str:
    """List the combined /History feed for Tenant|Unit|Property|Vendor|ServiceManagerIssue.

    Read-only. Notes, calls, emails, and visits for a tenant, prospect, or owner
    are rm_contact_history. This tool stays on /{Entity}/{id}/History so existing
    callers keep the same single request and the same fields.
    """
    try:
        et = (entity_type or "").strip()
        pid = int(parent_id)
        path_map = {
            "Tenant": f"/Tenants/{pid}/History",
            "Unit": f"/Units/{pid}/History",
            "Property": f"/Properties/{pid}/History",
            "Vendor": f"/Vendors/{pid}/History",
            "ServiceManagerIssue": f"/ServiceManagerIssues/{pid}/History",
        }
        if et not in path_map:
            return _err(ValueError("entity_type must be Tenant, Unit, Property, Vendor, or ServiceManagerIssue"))
        rows = client().get_all(path_map[et], pagesize=100, max_pages=5)
        cap = _clamp(limit, 1, 200)
        data = []
        row_capped = False
        for r in rows:
            if not isinstance(r, dict):
                continue
            if len(data) >= cap:
                row_capped = True
                break
            data.append({
                "history_id": r.get("HistoryID"),
                "history_type": r.get("HistoryType"),
                "entity_type": r.get("EntityType") or et,
                "parent_id": r.get("ParentID") or pid,
                "history_date": (str(r.get("HistoryDate") or "")[:10] or None),
                "note": r.get("Note") or r.get("NoteText"),
                "result": r.get("Result") or None,
                "entity_name": r.get("EntityName"),
            })
        return _ok(
            data,
            **_cutoff_meta(
                rows,
                len(data),
                row_capped=row_capped,
                count=len(data),
                entity_type=et,
                parent_id=pid,
            ),
        )
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_add_note(
    entity_type: str,
    parent_id: int,
    note: str,
    name: str = "",
    history_category_id: int | None = None,
    history_date: str = "",
    dry_run: bool = True,
    idempotency_key: str = "",
    reason: str = "",
    approved_by: str | None = None,
    requested_by: str | None = None,
) -> str:
    """Add a note.

    entity_type:
      - ServiceManagerIssue -> WO history note (preferred ops path)
      - Tenant|Unit|Property|Vendor -> entity HistoryNotes (true history feed)
      - Note -> bare Notes/Items record (global notes list; not entity history)

    Vendor files have no direct documents resource — create a Vendor HistoryNote
    here, then attach with rm_upload_history_attachment (or use
    rm_attach_vendor_file for one-shot).

    history_category_id / history_date are optional (required only if system
    preference RequireCategoryForHistoryNotes is on).

    DEFAULT dry_run=true. Live requires approved_by AND requested_by (who asked; any KP Slack channel member may approve). Live writes add 'Via Lucy: requested by X, approved by Y' to the RM record.
    Note entity_type requires a Name (auto from note text if omitted).
    """
    try:
        et = (entity_type or "").strip()
        pid = int(parent_id)
        text = (note or "").strip()
        if not text:
            return _err(ValueError("note is required"))
        if et not in NOTE_ENTITY_TYPES:
            return _err(ValueError(
                "entity_type must be Tenant, Unit, Property, Vendor, ServiceManagerIssue, or Note"
            ))
        key, enforce_key = _idempotency(
            idempotency_key, f"note-{et}-{pid}-{abs(hash(text)) % 10000000}"
        )
        plan = build_add_note_plan(
            entity_type=et,
            parent_id=pid,
            note=text,
            name=(name or None),
            history_category_id=history_category_id,
            history_date=(history_date or None),
        )
        plan = add_attribution(
            plan, requested_by=requested_by, approved_by=approved_by,
            text_fields=("Note", "Description"),
        )
        result = guarded_write(
            client(),
            action="add_note",
            dry_run=bool(dry_run),
            idempotency_key=key, idempotency_enforced=enforce_key,
            reason=reason or "agent note",
            approved_by=approved_by, requested_by=requested_by,
            request_plan=plan,
            meta={
                "entity_type": et,
                "parent_id": pid,
                "name": name or None,
                "history_category_id": history_category_id,
                "history_date": history_date or None,
            },
        )
        if result.get("ok") or result.get("dry_run"):
            return _ok(result)
        return json.dumps({"ok": False, "error": result.get("error"), "data": result}, default=str)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_update_unit_udf(
    unit_id: int,
    field_id: int,
    value: str,
    dry_run: bool = True,
    idempotency_key: str = "",
    reason: str = "",
    approved_by: str | None = None,
    requested_by: str | None = None,
) -> str:
    """Update unit UDF. Allowlisted field_ids: 710, 731, 732.

    DEFAULT dry_run=true. Live requires approved_by AND requested_by (who asked; any KP Slack channel member may approve). Live writes add 'Via Lucy: requested by X, approved by Y' to the RM record.
    Yes/No UDFs (710/731) normalize to Yes/No.
    """
    try:
        uid = int(unit_id)
        fid = int(field_id)
        if fid not in ALLOWLISTED_UDF_FIELD_IDS:
            return _err(ValueError(
                f"field_id {fid} not allowlisted; allowed={sorted(ALLOWLISTED_UDF_FIELD_IDS)}"
            ))
        plan = build_update_unit_udf_plan(unit_id=uid, field_id=fid, value=str(value))
        norm_val = plan[0]["json_body"]["Value"]
        key, enforce_key = _idempotency(
            idempotency_key, f"udf-{uid}-{fid}-{norm_val}"
        )
        plan = add_attribution(
            plan, requested_by=requested_by, approved_by=approved_by,
            note_entity="Unit", note_parent_id=uid,
        )
        result = guarded_write(
            client(),
            action="update_unit_udf",
            dry_run=bool(dry_run),
            idempotency_key=key, idempotency_enforced=enforce_key,
            reason=reason or "unit udf update",
            approved_by=approved_by, requested_by=requested_by,
            request_plan=plan,
            meta={"unit_id": uid, "field_id": fid, "value": norm_val},
        )
        if result.get("ok") or result.get("dry_run"):
            return _ok(result)
        return json.dumps({"ok": False, "error": result.get("error"), "data": result}, default=str)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_create_work_order(
    title: str,
    description: str = "",
    property_id: int | None = None,
    unit_id: int | None = None,
    tenant_id: int | None = None,
    dry_run: bool = True,
    idempotency_key: str = "",
    reason: str = "",
    approved_by: str | None = None,
    requested_by: str | None = None,
) -> str:
    """Create a Service Manager work order.

    DEFAULT dry_run=true. Live requires approved_by AND requested_by (who asked; any KP Slack channel member may approve). Live writes add 'Via Lucy: requested by X, approved by Y' to the RM record.
    """
    try:
        ttl = (title or "").strip()
        if not ttl:
            return _err(ValueError("title is required"))
        plan = build_create_work_order_plan(
            title=ttl,
            description=description or "",
            property_id=property_id,
            unit_id=unit_id,
            tenant_id=tenant_id,
        )
        plan = add_attribution(
            plan, requested_by=requested_by, approved_by=approved_by,
            text_fields=("Description",),
        )
        key, enforce_key = _idempotency(
            idempotency_key,
            f"wo-{abs(hash(ttl + str(unit_id) + str(property_id))) % 10000000}",
        )
        result = guarded_write(
            client(),
            action="create_work_order",
            dry_run=bool(dry_run),
            idempotency_key=key, idempotency_enforced=enforce_key,
            reason=reason or "create work order",
            approved_by=approved_by, requested_by=requested_by,
            request_plan=plan,
            meta={
                "property_id": property_id,
                "unit_id": unit_id,
                "tenant_id": tenant_id,
                "title": ttl,
            },
        )
        if result.get("ok") or result.get("dry_run"):
            return _ok(result)
        return json.dumps({"ok": False, "error": result.get("error"), "data": result}, default=str)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_update_work_order(
    work_order_id: int,
    title: str | None = None,
    description: str | None = None,
    resolution: str | None = None,
    customer_description: str | None = None,
    note_text: str | None = None,
    status_id: int | None = None,
    assigned_to_user_id: int | None = None,
    dry_run: bool = True,
    idempotency_key: str = "",
    reason: str = "",
    approved_by: str | None = None,
    requested_by: str | None = None,
) -> str:
    """Update an existing Service Manager work order.

    RM rejects PATCH/PUT on /ServiceManagerIssues/{id} (405). Updates use
    collection POST upsert with ServiceManagerIssueID, merged from a fresh GET
    snapshot so omitted fields are preserved.

    Mutable fields (pass only what you want to change):
      title, description, resolution, customer_description, note_text,
      status_id, assigned_to_user_id

    NEVER CLOSES A WORK ORDER. Closing is hard-blocked in code (close_guard):
    only a human closes a WO, after billing. Work orders are processed into
    bills; a ticket closed before billing can leave work unbilled = lost revenue.
    status_id may not be a status whose name contains complete/closed/cancel/void
    (only a human moves a WO to completed/closed), nor a post-billing status
    (Resolved/Profit). Unresolved and Ready to Bill are allowed.
    Linking unit/property/tenant via upsert is also unproven on this account.

    DEFAULT dry_run=true. Live requires approved_by AND requested_by (who asked; any KP Slack channel member may approve). Live writes add 'Via Lucy: requested by X, approved by Y' to the RM record.
    """
    try:
        wid = int(work_order_id)
        provided = {
            "title": title,
            "description": description,
            "resolution": resolution,
            "customer_description": customer_description,
            "note_text": note_text,
            "status_id": status_id,
            "assigned_to_user_id": assigned_to_user_id,
        }
        if all(v is None for v in provided.values()):
            return _err(ValueError("pass at least one field to update"))

        raw, _ = client().get(
            f"/ServiceManagerIssues/{wid}",
            embeds="Status,AssignedToUser",
        )
        if isinstance(raw, list):
            raw = raw[0] if raw else None
        if not isinstance(raw, dict) or raw.get("ServiceManagerIssueID") is None:
            return _err(ValueError(f"work order {wid} not found"))

        current_status = raw.get("StatusID")
        if current_status is None and isinstance(raw.get("Status"), dict):
            current_status = raw["Status"].get("ServiceManagerStatusID")
        if status_id is not None and (current_status is None or int(status_id) != int(current_status)):
            try:
                statuses, _, _ = _wo_lookups()
            except Exception:  # noqa: BLE001 - fail closed below
                statuses = None
            reason_closed = status_close_reason(int(status_id), statuses)
            if reason_closed:
                return _err(CloseBlockedError(reason_closed))

        plan = build_update_work_order_plan(
            work_order_id=wid,
            current=raw,
            title=title,
            description=description,
            resolution=resolution,
            customer_description=customer_description,
            note_text=note_text,
            status_id=status_id,
            assigned_to_user_id=assigned_to_user_id,
        )
        key, enforce_key = _idempotency(
            idempotency_key,
            f"wo-upd-{wid}-{abs(hash(str(plan[0]['json_body']))) % 10000000}",
        )
        plan = add_attribution(
            plan, requested_by=requested_by, approved_by=approved_by,
            note_entity="ServiceManagerIssue", note_parent_id=wid,
        )
        result = guarded_write(
            client(),
            action="update_work_order",
            dry_run=bool(dry_run),
            idempotency_key=key, idempotency_enforced=enforce_key,
            reason=reason or "update work order",
            approved_by=approved_by, requested_by=requested_by,
            request_plan=plan,
            meta={"work_order_id": wid, "fields": {k: v for k, v in provided.items() if v is not None}},
        )
        if result.get("ok") or result.get("dry_run"):
            return _ok(result)
        return json.dumps({"ok": False, "error": result.get("error"), "data": result}, default=str)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_link_work_order(
    work_order_id: int,
    unit_ids: list[int] | None = None,
    property_ids: list[int] | None = None,
    tenant_ids: list[int] | None = None,
    unit_id: int | None = None,
    property_id: int | None = None,
    tenant_id: int | None = None,
    dry_run: bool = True,
    idempotency_key: str = "",
    reason: str = "",
    approved_by: str | None = None,
    requested_by: str | None = None,
) -> str:
    """Link unit/property/tenant onto an existing work order.

    Not done via upsert. Uses:
      POST /ServiceManagerIssues/{id}/LinkUnits|LinkProperties|LinkTenants
    Body is a raw JSON array of integer IDs.

    Semantics: APPEND (idempotent if already linked). Does not replace/unlink.
    Unlink routes are not available on this account (404).

    Accepts either list args (unit_ids/property_ids/tenant_ids) or singular
    unit_id/property_id/tenant_id convenience fields.

    DEFAULT dry_run=true. Live requires approved_by AND requested_by (who asked; any KP Slack channel member may approve). Live writes add 'Via Lucy: requested by X, approved by Y' to the RM record.
    """
    try:
        wid = int(work_order_id)

        def _merge(singular: int | None, plural: list[int] | None) -> list[int] | None:
            out: list[int] = []
            if plural:
                out.extend(int(x) for x in plural)
            if singular is not None:
                out.append(int(singular))
            # dedupe preserve order
            seen: set[int] = set()
            deduped: list[int] = []
            for i in out:
                if i in seen:
                    continue
                seen.add(i)
                deduped.append(i)
            return deduped or None

        u = _merge(unit_id, unit_ids)
        p = _merge(property_id, property_ids)
        t = _merge(tenant_id, tenant_ids)
        if not (u or p or t):
            return _err(ValueError("pass at least one unit/property/tenant id"))

        # Ensure WO exists
        raw, _ = client().get(f"/ServiceManagerIssues/{wid}")
        if isinstance(raw, list):
            raw = raw[0] if raw else None
        if not isinstance(raw, dict) or raw.get("ServiceManagerIssueID") is None:
            return _err(ValueError(f"work order {wid} not found"))

        plan = build_link_work_order_plan(
            work_order_id=wid,
            unit_ids=u,
            property_ids=p,
            tenant_ids=t,
        )
        key, enforce_key = _idempotency(
            idempotency_key,
            f"wo-link-{wid}-{abs(hash(str(plan))) % 10000000}",
        )
        plan = add_attribution(
            plan, requested_by=requested_by, approved_by=approved_by,
            note_entity="ServiceManagerIssue", note_parent_id=wid,
        )
        result = guarded_write(
            client(),
            action="link_work_order",
            dry_run=bool(dry_run),
            idempotency_key=key, idempotency_enforced=enforce_key,
            reason=reason or "link work order entities",
            approved_by=approved_by, requested_by=requested_by,
            request_plan=plan,
            meta={
                "work_order_id": wid,
                "unit_ids": u,
                "property_ids": p,
                "tenant_ids": t,
                "semantics": "append",
            },
        )
        if result.get("ok") or result.get("dry_run"):
            # On live success, return current embeds for confirmation
            if not result.get("dry_run"):
                cur, _ = client().get(
                    f"/ServiceManagerIssues/{wid}",
                    embeds="Units,Properties,Tenants",
                )
                if isinstance(cur, list):
                    cur = cur[0] if cur else {}
                result["linked"] = {
                    "unit_ids": [x.get("UnitID") for x in (cur.get("Units") or [])],
                    "property_ids": [x.get("PropertyID") for x in (cur.get("Properties") or [])],
                    "tenant_ids": [x.get("TenantID") for x in (cur.get("Tenants") or [])],
                }
            return _ok(result)
        return json.dumps({"ok": False, "error": result.get("error"), "data": result}, default=str)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_create_task(
    subject: str,
    description: str = "",
    tenant_id: int | None = None,
    property_id: int | None = None,
    unit_id: int | None = None,
    dry_run: bool = True,
    idempotency_key: str = "",
    reason: str = "",
    approved_by: str | None = None,
    requested_by: str | None = None,
) -> str:
    """Create an RM Task.

    DEFAULT dry_run=true. Live requires approved_by AND requested_by (who asked; any KP Slack channel member may approve). Live writes add 'Via Lucy: requested by X, approved by Y' to the RM record.
    RM requires Subject (not Title).
    """
    try:
        subj = (subject or "").strip()
        if not subj:
            return _err(ValueError("subject is required"))
        plan = build_create_task_plan(
            subject=subj,
            description=description or "",
            tenant_id=tenant_id,
            property_id=property_id,
            unit_id=unit_id,
        )
        plan = add_attribution(
            plan, requested_by=requested_by, approved_by=approved_by,
            text_fields=("Description",),
        )
        key, enforce_key = _idempotency(
            idempotency_key, f"task-{abs(hash(subj)) % 10000000}"
        )
        result = guarded_write(
            client(),
            action="create_task",
            dry_run=bool(dry_run),
            idempotency_key=key, idempotency_enforced=enforce_key,
            reason=reason or "create task",
            approved_by=approved_by, requested_by=requested_by,
            request_plan=plan,
            meta={
                "subject": subj,
                "tenant_id": tenant_id,
                "property_id": property_id,
                "unit_id": unit_id,
            },
        )
        if result.get("ok") or result.get("dry_run"):
            return _ok(result)
        return json.dumps({"ok": False, "error": result.get("error"), "data": result}, default=str)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_upload_unit_image(
    unit_id: int,
    file_path: str,
    image_type_id: int = 1,
    meta_tag: str = "Image1",
    location_id: int | None = None,
    dry_run: bool = True,
    idempotency_key: str = "",
    reason: str = "",
    approved_by: str | None = None,
    requested_by: str | None = None,
) -> str:
    """Upload an image to a Unit gallery (NOT a work-order attachment).

    Uses RM support pattern:
      POST /Units/{UnitID}/UploadImage  multipart/form-data
      Payload JSON ties MetaTag -> file field name; ImageTypeID default 1.

    This is unit marketing/gallery imagery. For maintenance WO photos use
    rm_attach_work_order_photo or rm_upload_history_attachment.

    DEFAULT dry_run=true. Live requires approved_by AND requested_by (who asked; any KP Slack channel member may approve). Live writes add 'Via Lucy: requested by X, approved by Y' to the RM record.
    file_path must be a readable local path on the MCP host.
    """
    try:
        uid = int(unit_id)
        path = (file_path or "").strip()
        if not path:
            return _err(ValueError("file_path is required"))
        # Confirm unit exists (read)
        raw, _ = client().get(f"/Units/{uid}")
        if isinstance(raw, list):
            raw = raw[0] if raw else None
        if not isinstance(raw, dict) or raw.get("UnitID") is None:
            return _err(ValueError(f"unit {uid} not found"))

        plan = build_upload_unit_image_plan(
            unit_id=uid,
            file_path=path,
            image_type_id=int(image_type_id),
            meta_tag=meta_tag or "Image1",
            location_id=location_id,
        )
        key, enforce_key = _idempotency(
            idempotency_key,
            f"unit-img-{uid}-{abs(hash(path + str(image_type_id))) % 10000000}",
        )
        result = guarded_write(
            client(),
            action="upload_unit_image",
            dry_run=bool(dry_run),
            idempotency_key=key, idempotency_enforced=enforce_key,
            reason=reason or "upload unit image",
            approved_by=approved_by, requested_by=requested_by,
            request_plan=plan,
            meta={
                "unit_id": uid,
                "file_path": path,
                "image_type_id": int(image_type_id),
                "meta_tag": meta_tag or "Image1",
                "location_id": location_id,
                "kind": "unit_gallery",
            },
        )
        if result.get("ok") or result.get("dry_run"):
            return _ok(result)
        return json.dumps({"ok": False, "error": result.get("error"), "data": result}, default=str)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_upload_history_attachment(
    history_id: int,
    file_path: str,
    location_id: int | None = None,
    dry_run: bool = True,
    idempotency_key: str = "",
    reason: str = "",
    approved_by: str | None = None,
    requested_by: str | None = None,
) -> str:
    """Attach a file to an existing History note.

    Uses RM support pattern:
      POST /HistoryNotes/{HistoryID}/UploadAttachment  multipart/form-data
      text field File={"HistoryID": N} + binary file part.

    Preferred low-level path once you already have a HistoryID (e.g. from
    rm_add_note on a work order). For one-shot WO photos prefer
    rm_attach_work_order_photo.

    DEFAULT dry_run=true. Live requires approved_by AND requested_by (who asked; any KP Slack channel member may approve). Live writes add 'Via Lucy: requested by X, approved by Y' to the RM record.
    """
    try:
        hid = int(history_id)
        path = (file_path or "").strip()
        if hid <= 0:
            return _err(ValueError("history_id must be positive"))
        if not path:
            return _err(ValueError("file_path is required"))

        plan = build_upload_history_attachment_plan(
            history_id=hid,
            file_path=path,
            location_id=location_id,
        )
        key, enforce_key = _idempotency(
            idempotency_key,
            f"hist-file-{hid}-{abs(hash(path)) % 10000000}",
        )
        result = guarded_write(
            client(),
            action="upload_history_attachment",
            dry_run=bool(dry_run),
            idempotency_key=key, idempotency_enforced=enforce_key,
            reason=reason or "upload history attachment",
            approved_by=approved_by, requested_by=requested_by,
            request_plan=plan,
            meta={
                "history_id": hid,
                "file_path": path,
                "location_id": location_id,
                "kind": "history_attachment",
            },
        )
        if result.get("ok") or result.get("dry_run"):
            return _ok(result)
        return json.dumps({"ok": False, "error": result.get("error"), "data": result}, default=str)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_attach_vendor_file(
    vendor_id: int,
    file_path: str,
    note: str = "",
    history_category_id: int | None = None,
    history_date: str = "",
    mode: str = "two_step",
    meta_tag: str = "file1",
    location_id: int | None = None,
    dry_run: bool = True,
    idempotency_key: str = "",
    reason: str = "",
    approved_by: str | None = None,
    requested_by: str | None = None,
) -> str:
    """Attach a PDF/file to a vendor via HistoryNotes (no direct vendor docs API).

    RM support 2026-09-27 confirmed:
      - Vendors have no direct file/documents resource
      - Files ride Vendor HistoryNotes (same family as Tenant/Unit/Property)
      - Option A (mode=one_request): multipart create note + file
      - Option B (mode=two_step, default): create note, then UploadAttachment
      - POST /Vendors/{id}/History is 405 — use /HistoryNotes
      - Privilege min: History > Vendor History/Notes > Add

    DEFAULT dry_run=true. Live requires approved_by AND requested_by (who asked; any KP Slack channel member may approve). Live writes add 'Via Lucy: requested by X, approved by Y' to the RM record.
    file_path must be readable on the MCP host.
    """
    try:
        vid = int(vendor_id)
        path = (file_path or "").strip()
        if vid <= 0:
            return _err(ValueError("vendor_id must be positive"))
        if not path:
            return _err(ValueError("file_path is required"))

        plan = build_attach_vendor_file_plan(
            vendor_id=vid,
            file_path=path,
            note=note or "",
            history_category_id=history_category_id,
            history_date=(history_date or None),
            location_id=location_id,
            mode=mode or "two_step",
            meta_tag=meta_tag or "file1",
        )
        key, enforce_key = _idempotency(
            idempotency_key,
            f"vendor-file-{vid}-{abs(hash(path + (note or ''))) % 10000000}",
        )
        result = guarded_write(
            client(),
            action="attach_vendor_file",
            dry_run=bool(dry_run),
            idempotency_key=key, idempotency_enforced=enforce_key,
            reason=reason or "attach vendor file",
            approved_by=approved_by, requested_by=requested_by,
            request_plan=plan,
            meta={
                "vendor_id": vid,
                "file_path": path,
                "mode": mode or "two_step",
                "history_category_id": history_category_id,
                "history_date": history_date or None,
                "location_id": location_id,
                "kind": "vendor_history_attachment",
            },
        )
        if result.get("ok") or result.get("dry_run"):
            return _ok(result)
        return json.dumps({"ok": False, "error": result.get("error"), "data": result}, default=str)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_attach_work_order_photo(
    work_order_id: int,
    file_path: str,
    note: str = "",
    location_id: int | None = None,
    dry_run: bool = True,
    idempotency_key: str = "",
    reason: str = "",
    approved_by: str | None = None,
    requested_by: str | None = None,
) -> str:
    """Attach a photo/file to a work order via history note + upload.

    Two-step plan (progress path from RM support collection):
      1) POST /ServiceManagerIssues/{id}/History  (create note; returns HistoryID)
      2) POST /HistoryNotes/{HistoryID}/UploadAttachment  (multipart file)

    This is the intended maintenance WO photo path. Unit UploadImage is a
    different gallery feature — do not use that for crew WO photos.

    DEFAULT dry_run=true. Live requires approved_by AND requested_by (who asked; any KP Slack channel member may approve). Live writes add 'Via Lucy: requested by X, approved by Y' to the RM record.
    file_path must be readable on the MCP host.
    """
    try:
        wid = int(work_order_id)
        path = (file_path or "").strip()
        if wid <= 0:
            return _err(ValueError("work_order_id must be positive"))
        if not path:
            return _err(ValueError("file_path is required"))

        raw, _ = client().get(f"/ServiceManagerIssues/{wid}")
        if isinstance(raw, list):
            raw = raw[0] if raw else None
        if not isinstance(raw, dict) or raw.get("ServiceManagerIssueID") is None:
            return _err(ValueError(f"work order {wid} not found"))

        plan = build_attach_work_order_photo_plan(
            work_order_id=wid,
            file_path=path,
            note=note or "",
            location_id=location_id,
        )
        key, enforce_key = _idempotency(
            idempotency_key,
            f"wo-photo-{wid}-{abs(hash(path + (note or ''))) % 10000000}",
        )
        result = guarded_write(
            client(),
            action="attach_work_order_photo",
            dry_run=bool(dry_run),
            idempotency_key=key, idempotency_enforced=enforce_key,
            reason=reason or "attach work order photo",
            approved_by=approved_by, requested_by=requested_by,
            request_plan=plan,
            meta={
                "work_order_id": wid,
                "file_path": path,
                "note": note or None,
                "location_id": location_id,
                "kind": "work_order_photo",
                "steps": ["create_history_note", "upload_attachment"],
            },
        )
        if result.get("ok") or result.get("dry_run"):
            return _ok(result)
        return json.dumps({"ok": False, "error": result.get("error"), "data": result}, default=str)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)



@mcp.tool()
def rm_search_bills(
    account_id: int | None = None,
    reference: str | None = None,
    due_date: str | None = None,
    amount: float | None = None,
    reference_contains: str | None = None,
    limit: int = 25,
    location_id: int | None = None,
) -> str:
    """Search vendor bills via /Bills/Search (dup-check helper).

    IMPORTANT: filter on AccountID (vendor id), NOT VendorID.
    HTTP 204 / empty means no match (safe to create).
    """
    try:
        parts: list[str] = []
        if account_id is not None:
            parts.append(f"AccountID,eq,{int(account_id)}")
        if reference is not None and str(reference).strip():
            parts.append(f"Reference,eq,{sanitize_filter_text(str(reference).strip())}")
        if reference_contains is not None and str(reference_contains).strip():
            parts.append(f"Reference,ct,{sanitize_filter_text(str(reference_contains).strip())}")
        if due_date is not None and str(due_date).strip():
            d = sanitize_filter_text(str(due_date).strip().split("T", 1)[0])[:10]
            parts.append(f"DueDate,eq,{d}")
        if amount is not None:
            parts.append(f"Amount,eq,{float(amount)}")
        if not parts:
            return _err(ValueError("provide at least one search field"))
        headers: dict[str, str] = {}
        if location_id is not None:
            headers["x-rm12api-locationid"] = str(int(location_id))
        params = {
            "filterExpression": ";".join(parts),
            "fields": "ID,AccountID,Reference,DueDate,Amount,Comment,TransactionDate,PostDate,AccountType",
            "pageSize": _clamp(int(limit), 1, 200),
        }
        r = client().request("GET", "/Bills/Search", params=params, extra_headers=headers or None)
        if r.status_code == 204 or not r.content:
            return _ok(
                [],
                **_cutoff_meta(
                    _header_view(r, 0),
                    0,
                    count=0,
                    matched=False,
                    filter=params["filterExpression"],
                    location_id=location_id,
                ),
            )
        data = r.json()
        if not isinstance(data, list):
            data = [data] if data else []
        out = []
        for row in data:
            if not isinstance(row, dict):
                continue
            out.append({
                "bill_id": row.get("ID"),
                "account_id": row.get("AccountID"),
                "reference": row.get("Reference"),
                "due_date": row.get("DueDate"),
                "amount": row.get("Amount"),
                "comment": row.get("Comment"),
                "transaction_date": row.get("TransactionDate"),
                "post_date": row.get("PostDate"),
                "account_type": row.get("AccountType"),
            })
        cap = _clamp(int(limit), 1, 200)
        shown = out[:cap]
        return _ok(
            shown,
            **_cutoff_meta(
                _header_view(r, len(data)),
                len(shown),
                row_capped=len(out) > cap,
                count=len(shown),
                matched=bool(shown),
                filter=params["filterExpression"],
                location_id=location_id,
            ),
        )
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def rm_get_bill(bill_id: int, include_details: bool = True, location_id: int | None = None) -> str:
    """Get one bill by ID, optionally with BillDetails."""
    try:
        bid = int(bill_id)
        if bid <= 0:
            return _err(ValueError("bill_id must be positive"))
        headers: dict[str, str] = {}
        if location_id is not None:
            headers["x-rm12api-locationid"] = str(int(location_id))
        params: dict[str, Any] = {}
        if include_details:
            params["embeds"] = "BillDetails"
        r = client().request("GET", f"/Bills/{bid}", params=params or None, extra_headers=headers or None)
        if r.status_code == 204 or not r.content:
            return _ok(None, found=False, bill_id=bid)
        raw = r.json()
        if isinstance(raw, list):
            raw = raw[0] if raw else None
        if not isinstance(raw, dict):
            return _ok(None, found=False, bill_id=bid)
        details = []
        for d in raw.get("BillDetails") or []:
            if not isinstance(d, dict):
                continue
            details.append({
                "bill_detail_id": d.get("BillDetailID"),
                "property_id": d.get("PropertyID"),
                "unit_id": d.get("UnitID"),
                "gl_account_id": d.get("GLAccountID"),
                "amount": d.get("Amount"),
                "comment": d.get("Comment"),
            })
        dto = {
            "bill_id": raw.get("ID"),
            "account_id": raw.get("AccountID"),
            "account_type": raw.get("AccountType"),
            "reference": raw.get("Reference"),
            "comment": raw.get("Comment"),
            "amount": raw.get("Amount"),
            "transaction_date": raw.get("TransactionDate"),
            "post_date": raw.get("PostDate"),
            "due_date": raw.get("DueDate"),
            "bank_id": raw.get("BankID"),
            "is_approved": raw.get("IsApproved"),
            "details": details,
        }
        return _ok(dto, found=True)
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def rm_list_gl_accounts(query: str | None = None, active_only: bool = False, limit: int = 50) -> str:
    """List GL accounts. Optional name/reference contains filter.

    Note: IsActive flags are often stale. Historical tax bills used GL 544 (Taxes/6100).
    """
    try:
        rows = client().get_all(
            "/GLAccounts",
            fields="GLAccountID,Name,Reference,IsActive,GLAccountType",
            pagesize=200,
            max_pages=10,
        )
        q = (query or "").strip().lower()
        cap = _clamp(limit, 1, 500)
        out = []
        row_capped = False
        for r in rows:
            if not isinstance(r, dict):
                continue
            name = str(r.get("Name") or "")
            ref = str(r.get("Reference") or "")
            if q and q not in name.lower() and q not in ref.lower():
                continue
            if active_only and not bool(r.get("IsActive")):
                continue
            if len(out) >= cap:
                row_capped = True
                break
            out.append({
                "gl_account_id": r.get("GLAccountID"),
                "name": name,
                "reference": ref,
                "is_active": r.get("IsActive"),
                "gl_account_type": r.get("GLAccountType"),
            })
        return _ok(
            out,
            **_cutoff_meta(
                rows,
                len(out),
                row_capped=row_capped,
                count=len(out),
                query=query,
                active_only=active_only,
            ),
        )
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def rm_create_vendor_bill(
    account_id: int,
    property_id: int,
    gl_account_id: int,
    amount: float,
    transaction_date: str,
    post_date: str,
    due_date: str,
    reference: str = "",
    comment: str = "",
    detail_comment: str = "",
    unit_id: int | None = None,
    bill_details_json: str = "",
    file_path: str = "",
    file_description: str = "",
    location_id: int | None = 1,
    skip_duplicate_check: bool = False,
    dry_run: bool = True,
    idempotency_key: str = "",
    reason: str = "",
    approved_by: str | None = None,
    requested_by: str | None = None,
) -> str:
    """Create a vendor bill (Payables > Bills). Default dry_run=true; live needs approved_by."""
    try:
        details: list[dict[str, Any]]
        raw_details = (bill_details_json or "").strip()
        if raw_details:
            parsed = json.loads(raw_details)
            if not isinstance(parsed, list) or not parsed:
                return _err(ValueError("bill_details_json must be a non-empty JSON array"))
            details = parsed
        else:
            line: dict[str, Any] = {"PropertyID": int(property_id), "GLAccountID": int(gl_account_id), "Amount": float(amount)}
            if detail_comment:
                line["Comment"] = detail_comment
            elif comment:
                line["Comment"] = comment
            if unit_id is not None and int(unit_id) > 0:
                line["UnitID"] = int(unit_id)
            details = [line]
        if not skip_duplicate_check and (reference or "").strip():
            filt = [
                f"AccountID,eq,{int(account_id)}",
                f"Reference,eq,{sanitize_filter_text(str(reference).strip())}",
            ]
            if due_date:
                filt.append(
                    "DueDate,eq," + sanitize_filter_text(str(due_date).strip().split("T", 1)[0])[:10]
                )
            headers: dict[str, str] = {}
            if location_id is not None:
                headers["x-rm12api-locationid"] = str(int(location_id))
            sr = client().request("GET", "/Bills/Search", params={"filterExpression": ";".join(filt), "fields": "ID,AccountID,Reference,DueDate,Amount,Comment", "pageSize": 10}, extra_headers=headers or None)
            if sr.status_code != 204 and sr.content:
                existing = sr.json()
                if isinstance(existing, list) and existing:
                    return json.dumps({"ok": False, "error": {"code": "duplicate_bill", "message": "Matching bill(s) already exist"}, "data": {"matched": existing, "filter": ";".join(filt), "dry_run": bool(dry_run)}}, default=str)
        plan, warnings = build_create_vendor_bill_plan(account_id=int(account_id), transaction_date=transaction_date, post_date=post_date, due_date=due_date, bill_details=details, reference=reference or "", comment=comment or "", file_path=(file_path or "").strip() or None, file_description=file_description or "", location_id=location_id)
        key, enforce_key = _idempotency(idempotency_key, "bill-%s-%s-%s-%s" % (int(account_id), (reference or "").strip() or "noref", str(due_date)[:10], abs(hash(json.dumps(details, sort_keys=True))) % 10000000))
        result = guarded_write(client(), action="create_vendor_bill", dry_run=bool(dry_run), idempotency_key=key, idempotency_enforced=enforce_key, reason=reason or "create vendor bill", approved_by=approved_by, requested_by=requested_by, request_plan=plan, meta={"account_id": int(account_id), "reference": reference or None, "due_date": due_date, "location_id": location_id, "file_path": (file_path or None) or None, "validation_warnings": warnings, "duplicate_check": "skipped" if skip_duplicate_check else "AccountID+Reference+DueDate", "kind": "vendor_bill_create"})
        if warnings:
            result = {**result, "validation_warnings": warnings}
        if result.get("ok") or result.get("dry_run"):
            return _ok(result)
        return json.dumps({"ok": False, "error": result.get("error"), "data": result}, default=str)
    except Exception as exc:
        return _err(exc)

@mcp.tool()
def rm_attach_bill_file(bill_id: int, file_path: str, description: str = "", mode: str = "upload", meta_tag: str = "File1", location_id: int | None = 1, dry_run: bool = True, idempotency_key: str = "", reason: str = "", approved_by: str | None = None, requested_by: str | None = None) -> str:
    """Attach a file/PDF to an existing vendor bill. dry_run default; live needs approved_by."""
    try:
        bid = int(bill_id)
        path = (file_path or "").strip()
        if bid <= 0:
            return _err(ValueError("bill_id must be positive"))
        if not path:
            return _err(ValueError("file_path is required"))
        headers: dict[str, str] = {}
        if location_id is not None:
            headers["x-rm12api-locationid"] = str(int(location_id))
        br = client().request("GET", f"/Bills/{bid}", params={"fields": "ID,AccountID,Reference,Amount"}, extra_headers=headers or None)
        if br.status_code == 204 or not br.content:
            return _err(ValueError("bill %s not found" % bid))
        plan = build_attach_bill_file_plan(bill_id=bid, file_path=path, description=description or "", mode=mode or "upload", meta_tag=meta_tag or "File1", location_id=location_id)
        key, enforce_key = _idempotency(idempotency_key, "bill-file-%s-%s" % (bid, abs(hash(path + (mode or "") + (meta_tag or ""))) % 10000000))
        result = guarded_write(client(), action="attach_bill_file", dry_run=bool(dry_run), idempotency_key=key, idempotency_enforced=enforce_key, reason=reason or "attach bill file", approved_by=approved_by, requested_by=requested_by, request_plan=plan, meta={"bill_id": bid, "file_path": path, "mode": mode, "location_id": location_id, "kind": "vendor_bill_attachment"})
        if result.get("ok") or result.get("dry_run"):
            return _ok(result)
        return json.dumps({"ok": False, "error": result.get("error"), "data": result}, default=str)
    except Exception as exc:
        return _err(exc)

@mcp.tool()
def rm_update_vendor_bill(bill_id: int, fields_json: str, location_id: int | None = 1, dry_run: bool = True, idempotency_key: str = "", reason: str = "", approved_by: str | None = None, requested_by: str | None = None) -> str:
    """Update vendor bill via POST upsert + fields= mask. dry_run default; live needs approved_by."""
    try:
        bid = int(bill_id)
        if bid <= 0:
            return _err(ValueError("bill_id must be positive"))
        raw = (fields_json or "").strip()
        if not raw:
            return _err(ValueError("fields_json is required"))
        fields = json.loads(raw)
        if not isinstance(fields, dict) or not fields:
            return _err(ValueError("fields_json must be a non-empty object"))
        plan = build_update_vendor_bill_plan(bill_id=bid, fields=fields, location_id=location_id)
        key, enforce_key = _idempotency(idempotency_key, "bill-upd-%s-%s" % (bid, abs(hash(raw)) % 10000000))
        result = guarded_write(client(), action="update_vendor_bill", dry_run=bool(dry_run), idempotency_key=key, idempotency_enforced=enforce_key, reason=reason or "update vendor bill", approved_by=approved_by, requested_by=requested_by, request_plan=plan, meta={"bill_id": bid, "fields": fields, "location_id": location_id, "kind": "vendor_bill_update"})
        if result.get("ok") or result.get("dry_run"):
            return _ok(result)
        return json.dumps({"ok": False, "error": result.get("error"), "data": result}, default=str)
    except Exception as exc:
        return _err(exc)



@mcp.tool()
def rm_list_credit_cards(active_only: bool = True, query: str | None = None, limit: int = 50) -> str:
    """List credit card accounts. Lookup only. Does not post a charge."""
    try:
        params: dict[str, Any] = {"fields": "CreditCardID,Name,Reference,IsActive"}
        if active_only:
            params["filters"] = "IsActive,eq,true"
        r = client().request("GET", "/CreditCards", params=params)
        if r.status_code == 204 or not r.content:
            return _ok([], **_cutoff_meta(_header_view(r, 0), 0, count=0, active_only=active_only, query=query))
        data = r.json()
        if not isinstance(data, list):
            data = [data] if data else []
        q = (query or "").strip().lower()
        cap = _clamp(int(limit), 1, 200)
        out = []
        row_capped = False
        for row in data:
            if not isinstance(row, dict):
                continue
            name = str(row.get("Name") or "")
            ref = str(row.get("Reference") or "")
            if q and q not in name.lower() and q not in ref.lower() and q not in str(row.get("CreditCardID") or ""):
                continue
            if len(out) >= cap:
                row_capped = True
                break
            out.append({
                "credit_card_id": row.get("CreditCardID"),
                "name": name,
                "reference": ref,
                "is_active": row.get("IsActive"),
            })
        return _ok(
            out,
            **_cutoff_meta(
                _header_view(r, len(data)),
                len(out),
                row_capped=row_capped,
                count=len(out),
                active_only=active_only,
                query=query,
            ),
        )
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def rm_get_credit_card_transaction(transaction_id: int, include_attachments: bool = False, location_id: int | None = None) -> str:
    """Read one credit card charge by ID. Does not post or pay anything."""
    try:
        tid = int(transaction_id)
        if tid <= 0:
            return _err(ValueError("transaction_id must be positive"))
        headers: dict[str, str] = {}
        if location_id is not None:
            headers["x-rm12api-locationid"] = str(int(location_id))
        embeds = "CreditCardTransactionDetails,Attachments" if include_attachments else "CreditCardTransactionDetails"
        r = client().request(
            "GET",
            f"/CreditCardTransactions/{tid}",
            params={"embeds": embeds},
            extra_headers=headers or None,
        )
        if r.status_code == 204 or not r.content:
            return _ok(None, found=False, transaction_id=tid)
        raw = r.json()
        if isinstance(raw, list):
            raw = raw[0] if raw else None
        if not isinstance(raw, dict):
            return _ok(None, found=False, transaction_id=tid)
        details = []
        for d in raw.get("CreditCardTransactionDetails") or []:
            if not isinstance(d, dict):
                continue
            details.append({
                "detail_id": d.get("CreditCardTransactionDetailID"),
                "property_id": d.get("PropertyID"),
                "unit_id": d.get("UnitID"),
                "gl_account_id": d.get("GLAccountID"),
                "amount": d.get("Amount"),
                "comment": d.get("Comment"),
            })
        atts = []
        for a in raw.get("Attachments") or []:
            if not isinstance(a, dict):
                continue
            atts.append({
                "file_attachment_id": a.get("FileAttachmentID"),
                "description": a.get("Description"),
            })
        dto = {
            "transaction_id": raw.get("ID"),
            "credit_card_id": raw.get("CreditCardID"),
            "account_id": raw.get("AccountID"),
            "account_type": raw.get("AccountType"),
            "reference": raw.get("Reference"),
            "comment": raw.get("Comment"),
            "amount": raw.get("Amount"),
            "transaction_date": raw.get("TransactionDate"),
            "details": details,
            "attachments": atts,
        }
        return _ok(dto, found=True)
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def rm_create_credit_card_transaction(
    credit_card_id: int,
    account_id: int,
    property_id: int,
    gl_account_id: int,
    amount: float,
    transaction_date: str,
    reference: str = "",
    comment: str = "",
    detail_comment: str = "",
    unit_id: int | None = None,
    details_json: str = "",
    file_path: str = "",
    file_description: str = "",
    meta_tag: str = "file1",
    location_id: int | None = 1,
    skip_duplicate_check: bool = False,
    dry_run: bool = True,
    idempotency_key: str = "",
    reason: str = "",
    approved_by: str | None = None,
    requested_by: str | None = None,
) -> str:
    """Post a credit card charge (not a vendor bill, not a rent receipt).

    Default dry_run=true. Live needs approved_by.
    Payee account_id is a VendorID. Header Amount is not sent.
    A file is attached only when file_path is set, and only if embeds include Attachments.
    """
    try:
        raw_details = (details_json or "").strip()
        if raw_details:
            parsed = json.loads(raw_details)
            if not isinstance(parsed, list) or not parsed:
                return _err(ValueError("details_json must be a non-empty JSON array"))
            details = parsed
        else:
            line: dict[str, Any] = {
                "PropertyID": int(property_id),
                "GLAccountID": int(gl_account_id),
                "Amount": float(amount),
            }
            if detail_comment:
                line["Comment"] = detail_comment
            elif comment:
                line["Comment"] = comment
            if unit_id is not None and int(unit_id) > 0:
                line["UnitID"] = int(unit_id)
            details = [line]
        headers: dict[str, str] = {}
        if location_id is not None:
            headers["x-rm12api-locationid"] = str(int(location_id))
        dup_note = "skipped" if skip_duplicate_check else "none"
        if not skip_duplicate_check and (reference or "").strip():
            filt = [
                f"CreditCardID,eq,{int(credit_card_id)}",
                f"AccountID,eq,{int(account_id)}",
                f"Reference,eq,{sanitize_filter_text(str(reference).strip())}",
            ]
            if transaction_date:
                filt.append(
                    "TransactionDate,eq,"
                    + sanitize_filter_text(str(transaction_date).strip().split("T", 1)[0])[:10]
                )
            sr = client().request(
                "GET",
                "/CreditCardTransactions",
                params={
                    "filters": ";".join(filt),
                    "fields": "ID,CreditCardID,AccountID,Reference,TransactionDate,Amount,Comment",
                    "pageSize": 10,
                },
                extra_headers=headers or None,
            )
            if sr.status_code not in (200, 204) and sr.content:
                dup_note = f"lookup_http_{sr.status_code}"
            elif sr.status_code != 204 and sr.content:
                existing = sr.json()
                if isinstance(existing, dict):
                    existing = [existing]
                if isinstance(existing, list) and existing:
                    return json.dumps(
                        {
                            "ok": False,
                            "error": {
                                "code": "duplicate_credit_card_transaction",
                                "message": "Matching credit card charge(s) already exist",
                            },
                            "data": {"matched": existing, "filter": ";".join(filt), "dry_run": bool(dry_run)},
                        },
                        default=str,
                    )
                dup_note = "CreditCardID+AccountID+Reference+TransactionDate"
            else:
                dup_note = "CreditCardID+AccountID+Reference+TransactionDate"
        plan, warnings = build_create_credit_card_transaction_plan(
            credit_card_id=int(credit_card_id),
            account_id=int(account_id),
            transaction_date=transaction_date,
            details=details,
            reference=reference or "",
            comment=comment or "",
            file_path=(file_path or "").strip() or None,
            file_description=file_description or "",
            meta_tag=meta_tag or "file1",
            location_id=location_id,
        )
        key, enforce_key = _idempotency(
            idempotency_key,
            "cc-%s-%s-%s-%s"
            % (
                int(credit_card_id),
                int(account_id),
                (reference or "").strip() or "noref",
                str(transaction_date)[:10],
            ),
        )
        result = guarded_write(
            client(),
            action="create_credit_card_transaction",
            dry_run=bool(dry_run),
            idempotency_key=key, idempotency_enforced=enforce_key,
            reason=reason or "create credit card charge",
            approved_by=approved_by, requested_by=requested_by,
            request_plan=plan,
            meta={
                "credit_card_id": int(credit_card_id),
                "account_id": int(account_id),
                "reference": reference or None,
                "transaction_date": transaction_date,
                "location_id": location_id,
                "file_path": (file_path or None) or None,
                "validation_warnings": warnings,
                "duplicate_check": dup_note,
                "kind": "credit_card_transaction_create",
            },
        )
        if warnings:
            result = {**result, "validation_warnings": warnings}
        if result.get("ok") or result.get("dry_run"):
            return _ok(result)
        return json.dumps({"ok": False, "error": result.get("error"), "data": result}, default=str)
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def rm_attach_credit_card_file(
    transaction_id: int,
    file_path: str,
    description: str = "",
    meta_tag: str = "file1",
    location_id: int | None = 1,
    dry_run: bool = True,
    idempotency_key: str = "",
    reason: str = "",
    approved_by: str | None = None,
    requested_by: str | None = None,
) -> str:
    """Attach a scan to an existing credit card charge. dry_run default; live needs approved_by."""
    try:
        tid = int(transaction_id)
        path = (file_path or "").strip()
        if tid <= 0:
            return _err(ValueError("transaction_id must be positive"))
        if not path:
            return _err(ValueError("file_path is required"))
        headers: dict[str, str] = {}
        if location_id is not None:
            headers["x-rm12api-locationid"] = str(int(location_id))
        br = client().request(
            "GET",
            f"/CreditCardTransactions/{tid}",
            params={"fields": "ID,CreditCardID,AccountID,Reference,Amount"},
            extra_headers=headers or None,
        )
        if br.status_code == 204 or not br.content:
            return _err(ValueError("credit card transaction %s not found" % tid))
        plan = build_attach_credit_card_file_plan(
            transaction_id=tid,
            file_path=path,
            description=description or "",
            meta_tag=meta_tag or "file1",
            location_id=location_id,
        )
        key, enforce_key = _idempotency(
            idempotency_key,
            "cc-file-%s-%s" % (tid, abs(hash(path + (meta_tag or ""))) % 10000000),
        )
        result = guarded_write(
            client(),
            action="attach_credit_card_file",
            dry_run=bool(dry_run),
            idempotency_key=key, idempotency_enforced=enforce_key,
            reason=reason or "attach credit card scan",
            approved_by=approved_by, requested_by=requested_by,
            request_plan=plan,
            meta={
                "transaction_id": tid,
                "file_path": path,
                "location_id": location_id,
                "kind": "credit_card_attachment",
            },
        )
        if result.get("ok") or result.get("dry_run"):
            return _ok(result)
        return json.dumps({"ok": False, "error": result.get("error"), "data": result}, default=str)
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def rm_update_credit_card_transaction(
    transaction_id: int,
    fields_json: str,
    location_id: int | None = 1,
    dry_run: bool = True,
    idempotency_key: str = "",
    reason: str = "",
    approved_by: str | None = None,
    requested_by: str | None = None,
) -> str:
    """Update memo/reference/date on a credit card charge via POST + fields= mask.

    Does not change amount, detail lines, or attachments. dry_run default; live needs approved_by.
    """
    try:
        tid = int(transaction_id)
        if tid <= 0:
            return _err(ValueError("transaction_id must be positive"))
        raw = (fields_json or "").strip()
        if not raw:
            return _err(ValueError("fields_json is required"))
        fields = json.loads(raw)
        if not isinstance(fields, dict) or not fields:
            return _err(ValueError("fields_json must be a non-empty object"))
        plan = build_update_credit_card_transaction_plan(
            transaction_id=tid, fields=fields, location_id=location_id
        )
        key, enforce_key = _idempotency(
            idempotency_key, "cc-upd-%s-%s" % (tid, abs(hash(raw)) % 10000000)
        )
        result = guarded_write(
            client(),
            action="update_credit_card_transaction",
            dry_run=bool(dry_run),
            idempotency_key=key, idempotency_enforced=enforce_key,
            reason=reason or "update credit card charge",
            approved_by=approved_by, requested_by=requested_by,
            request_plan=plan,
            meta={"transaction_id": tid, "fields": fields, "location_id": location_id, "kind": "credit_card_update"},
        )
        if result.get("ok") or result.get("dry_run"):
            return _ok(result)
        return json.dumps({"ok": False, "error": result.get("error"), "data": result}, default=str)
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def rm_list_charge_types(
    code: str | None = None,
    query: str | None = None,
    active_only: bool = True,
    limit: int = 50,
) -> str:
    """Look up charge types and the GL account each one posts to (read-only).

    code: exact charge type code (ChargeType.Name, e.g. "CREGAS"), case-insensitive.
    query: text that must appear in the code, description, GL number or GL name.
    With neither, lists charge types (up to limit). Each row has charge_type_id, code,
    description, gl_account_id, gl_account_number (the GL reference, e.g. 4506) and gl_account_name.
    Use charge_type_id or code with rm_create_charge.

    RM call: GET /ChargeTypes with embeds=GLAccount (one call). If RM rejects the embed,
    falls back to GET /ChargeTypes + GET /GLAccounts joined here. meta.lookup_pattern says which ran.
    """
    try:
        code_text = (code or "").strip()
        rows, source, pattern = fetch_charge_types(client(), code=code_text or None)
        if code_text:
            rows = [r for r in rows if str(r.get("code") or "").strip().lower() == code_text.lower()]
        rows = match_charge_types(rows, query or "")
        if active_only:
            rows = [r for r in rows if r.get("is_active") is not False]
        rows.sort(key=lambda r: str(r.get("code") or "").lower())
        cap = _clamp(limit, 1, 500)
        out = rows[:cap]
        return _ok(
            out,
            **_cutoff_meta(
                source,
                len(out),
                row_capped=len(rows) > cap,
                count=len(out),
                code=code_text or None,
                query=query,
                active_only=active_only,
                lookup_pattern=pattern,
            ),
        )
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_create_charge(
    tenant_id: int | None = None,
    lease_id: int | None = None,
    charge_type: str = "",
    amount: float | None = None,
    transaction_date: str = "",
    comment: str = "",
    unit_id: int | None = None,
    reference: str = "",
    lines_json: str = "",
    expected_gl_account: str = "",
    skip_duplicate_check: bool = False,
    one_request_per_line: bool = False,
    post_route: str = "tenant",
    dry_run: bool = True,
    idempotency_key: str = "",
    reason: str = "",
    approved_by: str | None = None,
    requested_by: str | None = None,
) -> str:
    """Add NEW charge(s) to ONE tenant's ledger (Receivables > Charges). Adds only: never deletes, voids, reverses, credits or edits.

    Who: tenant_id and/or lease_id (AccountID is the TenantID; a lease_id alone is resolved to its tenant).
    What, one line: charge_type (code like "CREGAS", or a numeric ChargeTypeID), amount, transaction_date (YYYY-MM-DD), comment.
    What, several lines: lines_json = JSON array (max 50) of objects with amount (required) and
    optional charge_type, transaction_date, comment (or description), reference, unit_id.
    The top-level charge_type, transaction_date, comment, reference and unit_id are the defaults for lines that omit them.
    Give amount OR lines_json, not both.

    unit_id: optional. It must be a unit on the tenant (or on lease_id). Left out, it defaults to the lease's unit
    or the tenant's only active unit. Amounts must be above 0 with at most 2 decimals (max 100,000.00 a line).
    comment is required: it is the text on the tenant ledger. Live writes add 'Via Lucy: requested by X, approved by Y' to it.
    expected_gl_account: optional GL number or id (e.g. "4506") that the charge type must post to; refuses on mismatch.
    skip_duplicate_check: by default a live write is refused when the ledger already has a charge with the same
    type, amount and date, or a line repeats exactly. one_request_per_line: use if RM rejects a multi-line batch.
    post_route: leave it alone. "tenant" (default) posts to /Tenants/{id}/Charges, which gives RM the parent entity
    it requires. "charges_account_type" posts to /Charges with AccountType Customer; use it only if RM rejects the
    default route with the same "account type or parent entity" error. A failed attempt saves nothing and does not use
    up the idempotency_key.

    DEFAULT dry_run=true: validates everything (tenant, lease, unit, charge types, amounts, dates) and returns
    data.preview with each line, the GL account, and the total. Nothing is sent.
    Live (dry_run=false) needs approved_by AND requested_by (who asked; any KP Slack channel member may approve; self-approval is allowed).
    The Rent Manager user needs the Receivables > Charges "Add" privilege; a permission error from RM is returned as is.
    Check data.preview.total against the invoice before approving.
    """
    try:
        specs = parse_line_specs(
            charge_type=charge_type,
            amount=amount,
            transaction_date=transaction_date,
            comment=comment,
            reference=reference,
            unit_id=unit_id,
            lines_json=lines_json,
        )
        attribution = (
            attribution_text(
                requested_by,
                approved_by,
                agent=os.environ.get("RM_ATTRIBUTION_AGENT", "").strip() or "Lucy",
            )
            if attribution_enabled()
            else None
        )
        prepared = prepare_create_charges(
            client(),
            tenant_id=tenant_id,
            lease_id=lease_id,
            specs=specs,
            expected_gl_account=expected_gl_account,
            attribution=attribution,
            skip_duplicate_check=bool(skip_duplicate_check),
            one_request_per_line=bool(one_request_per_line),
            post_route=post_route,
        )
        live = not dry_run
        key, enforce_key = _idempotency(
            idempotency_key,
            "charge-%s-%s-%s"
            % (
                prepared.meta["tenant_id"],
                prepared.meta["total"],
                abs(hash(json.dumps(prepared.meta["lines"], sort_keys=True))) % 10000000,
            ),
        )
        # A repeat of a live write that already went out is answered by guarded_write
        # (replay or refusal), so the "already on the ledger" check steps aside for it.
        repeat_of_sent = enforce_key and has_enforced_attempt(key)
        problems: list[dict[str, str]] = []
        if not skip_duplicate_check and not repeat_of_sent:
            if prepared.exact_batch_repeats:
                problems.append({
                    "code": "duplicate_charge_lines",
                    "message": "Identical lines in this request: " + "; ".join(prepared.exact_batch_repeats)
                    + ". Remove the repeats, or set skip_duplicate_check=true if they are intended.",
                })
            if prepared.ledger_matches:
                problems.append({
                    "code": "duplicate_charge",
                    "message": f"{len(prepared.ledger_matches)} line(s) match a charge already on the ledger "
                    "(same charge type, amount and date). See data.possible_duplicates_on_ledger. "
                    "Set skip_duplicate_check=true only if you are sure it is not a repeat.",
                })
            if prepared.duplicate_check_error:
                problems.append({
                    "code": "duplicate_check_failed",
                    "message": prepared.duplicate_check_error
                    + ". Live charges need that check; fix it or set skip_duplicate_check=true.",
                })
        if problems and not live:
            prepared.preview["would_be_refused_if_live"] = problems
        if problems and live:
            return json.dumps(
                {"ok": False, "error": problems[0], "data": {**prepared.preview, "dry_run": False, "problems": problems}},
                default=str,
            )
        if prepared.duplicate_check_error and not live:
            prepared.warnings.append(prepared.duplicate_check_error)
        result = guarded_write(
            client(),
            action="create_charge",
            dry_run=bool(dry_run),
            idempotency_key=key, idempotency_enforced=enforce_key,
            reason=reason or "create tenant charge",
            approved_by=approved_by, requested_by=requested_by,
            request_plan=prepared.plan,
            meta=prepared.meta,
        )
        result = {**result, "preview": prepared.preview}
        if result.get("ok") or result.get("dry_run"):
            return _ok(result)
        return json.dumps({"ok": False, "error": result.get("error"), "data": result}, default=str)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_list_banks(query: str | None = None, limit: int = 50) -> str:
    """List bank accounts Lucy can use as BankID. Lookup only. Does not write a check."""
    try:
        r = client().request("GET", "/Banks", params={"fields": "BankID,Name"})
        if r.status_code == 204 or not r.content:
            return _ok([], **_cutoff_meta(_header_view(r, 0), 0, count=0, query=query))
        data = r.json()
        if not isinstance(data, list):
            data = [data] if data else []
        q = (query or "").strip().lower()
        cap = _clamp(int(limit), 1, 200)
        out = []
        row_capped = False
        for row in data:
            if not isinstance(row, dict):
                continue
            name = str(row.get("Name") or "")
            if q and q not in name.lower() and q not in str(row.get("BankID") or ""):
                continue
            if len(out) >= cap:
                row_capped = True
                break
            out.append({"bank_id": row.get("BankID"), "name": name})
        return _ok(
            out,
            **_cutoff_meta(
                _header_view(r, len(data)),
                len(out),
                row_capped=row_capped,
                count=len(out),
                query=query,
            ),
        )
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def rm_get_check(check_id: int, include_attachments: bool = False, location_id: int | None = None) -> str:
    """Read one check by ID. Does not post a payment or a rent receipt."""
    try:
        cid = int(check_id)
        if cid <= 0:
            return _err(ValueError("check_id must be positive"))
        headers: dict[str, str] = {}
        if location_id is not None:
            headers["x-rm12api-locationid"] = str(int(location_id))
        embeds = "CheckDetails,FileAttachments" if include_attachments else "CheckDetails"
        r = client().request(
            "GET",
            f"/Checks/{cid}",
            params={"embeds": embeds},
            extra_headers=headers or None,
        )
        if r.status_code == 204 or not r.content:
            return _ok(None, found=False, check_id=cid)
        raw = r.json()
        if isinstance(raw, list):
            raw = raw[0] if raw else None
        if not isinstance(raw, dict):
            return _ok(None, found=False, check_id=cid)
        details = []
        for d in raw.get("CheckDetails") or []:
            if not isinstance(d, dict):
                continue
            details.append({
                "check_detail_id": d.get("CheckDetailID"),
                "property_id": d.get("PropertyID"),
                "unit_id": d.get("UnitID"),
                "gl_account_id": d.get("GLAccountID"),
                "amount": d.get("Amount"),
                "comment": d.get("Comment"),
                "update_date": d.get("UpdateDate"),
            })
        atts = []
        for a in raw.get("FileAttachments") or []:
            if not isinstance(a, dict):
                continue
            atts.append({
                "file_attachment_id": a.get("FileAttachmentID"),
                "file_id": a.get("FileID"),
                "description": a.get("Description"),
            })
        dto = {
            "check_id": raw.get("ID"),
            "bank_id": raw.get("BankID"),
            "account_id": raw.get("AccountID"),
            "account_type": raw.get("AccountType"),
            "reference": raw.get("Reference"),
            "comment": raw.get("Comment"),
            "payee": raw.get("Payee"),
            "amount": raw.get("Amount"),
            "transaction_date": raw.get("TransactionDate"),
            "details": details,
            "attachments": atts,
        }
        return _ok(dto, found=True)
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def rm_create_check(
    bank_id: int,
    account_id: int,
    property_id: int,
    gl_account_id: int,
    amount: float,
    transaction_date: str,
    payee: str = "",
    reference: str = "",
    comment: str = "",
    detail_comment: str = "",
    unit_id: int | None = None,
    details_json: str = "",
    file_path: str = "",
    file_description: str = "",
    meta_tag: str = "File1",
    ignore_prop_default_bank_warning: bool = False,
    location_id: int | None = 1,
    skip_duplicate_check: bool = False,
    dry_run: bool = True,
    idempotency_key: str = "",
    reason: str = "",
    approved_by: str | None = None,
    requested_by: str | None = None,
) -> str:
    """Record a paid receipt as a check written from a bank. Not a rent receipt. Not a vendor bill.

    Default dry_run=true. Live needs approved_by.
    account_id is the payee VendorID. Header Amount is not sent.
    A file is attached only when file_path is set, and only if embeds include FileAttachments.
    """
    try:
        raw_details = (details_json or "").strip()
        if raw_details:
            parsed = json.loads(raw_details)
            if not isinstance(parsed, list) or not parsed:
                return _err(ValueError("details_json must be a non-empty JSON array"))
            details = parsed
        else:
            line: dict[str, Any] = {
                "PropertyID": int(property_id),
                "GLAccountID": int(gl_account_id),
                "Amount": float(amount),
            }
            if detail_comment:
                line["Comment"] = detail_comment
            elif comment:
                line["Comment"] = comment
            if unit_id is not None and int(unit_id) > 0:
                line["UnitID"] = int(unit_id)
            details = [line]
        headers: dict[str, str] = {}
        if location_id is not None:
            headers["x-rm12api-locationid"] = str(int(location_id))
        dup_note = "skipped" if skip_duplicate_check else "none"
        if not skip_duplicate_check and (reference or "").strip():
            filt = [
                f"BankID,eq,{int(bank_id)}",
                f"AccountID,eq,{int(account_id)}",
                f"Reference,eq,{sanitize_filter_text(str(reference).strip())[:25]}",
            ]
            if transaction_date:
                filt.append(
                    "TransactionDate,eq,"
                    + sanitize_filter_text(str(transaction_date).strip().split("T", 1)[0])[:10]
                )
            try:
                sr = client().request(
                    "GET",
                    "/Checks",
                    params={
                        "filters": ";".join(filt),
                        "fields": "ID,BankID,AccountID,Reference,TransactionDate,Amount,Comment,Payee",
                        "pageSize": 10,
                    },
                    extra_headers=headers or None,
                )
                if sr.status_code == 404:
                    dup_note = "checks_list_404_no_dup_check"
                elif sr.status_code not in (200, 204) and sr.content:
                    dup_note = f"lookup_http_{sr.status_code}"
                elif sr.status_code != 204 and sr.content:
                    existing = sr.json()
                    if isinstance(existing, dict):
                        existing = [existing]
                    if isinstance(existing, list) and existing:
                        return json.dumps(
                            {
                                "ok": False,
                                "error": {
                                    "code": "duplicate_check",
                                    "message": "Matching check(s) already exist",
                                },
                                "data": {"matched": existing, "filter": ";".join(filt), "dry_run": bool(dry_run)},
                            },
                            default=str,
                        )
                    dup_note = "BankID+AccountID+Reference+TransactionDate"
                else:
                    dup_note = "BankID+AccountID+Reference+TransactionDate"
            except Exception as dup_exc:
                status = getattr(dup_exc, "status", None)
                dup_note = "checks_list_404_no_dup_check" if status == 404 else f"lookup_failed_{status or type(dup_exc).__name__}"
        plan, warnings = build_create_check_plan(
            bank_id=int(bank_id),
            account_id=int(account_id),
            transaction_date=transaction_date,
            details=details,
            reference=reference or "",
            comment=comment or "",
            payee=payee or "",
            file_path=(file_path or "").strip() or None,
            file_description=file_description or "",
            meta_tag=meta_tag or "File1",
            ignore_prop_default_bank_warning=bool(ignore_prop_default_bank_warning),
            location_id=location_id,
        )
        if dup_note.startswith("lookup_failed") or dup_note.endswith("no_dup_check"):
            warnings.append(dup_note)
        key, enforce_key = _idempotency(
            idempotency_key,
            "chk-%s-%s-%s-%s"
            % (
                int(bank_id),
                int(account_id),
                (reference or "").strip()[:25] or "noref",
                str(transaction_date)[:10],
            ),
        )
        result = guarded_write(
            client(),
            action="create_check",
            dry_run=bool(dry_run),
            idempotency_key=key, idempotency_enforced=enforce_key,
            reason=reason or "create paid receipt check",
            approved_by=approved_by, requested_by=requested_by,
            request_plan=plan,
            meta={
                "bank_id": int(bank_id),
                "account_id": int(account_id),
                "reference": reference or None,
                "payee": payee or None,
                "transaction_date": transaction_date,
                "location_id": location_id,
                "file_path": (file_path or None) or None,
                "ignore_prop_default_bank_warning": bool(ignore_prop_default_bank_warning),
                "validation_warnings": warnings,
                "duplicate_check": dup_note,
                "kind": "check_create",
            },
        )
        if warnings:
            result = {**result, "validation_warnings": warnings}
        if result.get("ok") or result.get("dry_run"):
            return _ok(result)
        return json.dumps({"ok": False, "error": result.get("error"), "data": result}, default=str)
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def rm_attach_check_file(
    check_id: int,
    file_path: str,
    description: str = "",
    meta_tag: str = "File1",
    location_id: int | None = 1,
    dry_run: bool = True,
    idempotency_key: str = "",
    reason: str = "",
    approved_by: str | None = None,
    requested_by: str | None = None,
) -> str:
    """Attach a scan to an existing check. dry_run default; live needs approved_by. Not a rent receipt."""
    try:
        cid = int(check_id)
        path = (file_path or "").strip()
        if cid <= 0:
            return _err(ValueError("check_id must be positive"))
        if not path:
            return _err(ValueError("file_path is required"))
        headers: dict[str, str] = {}
        if location_id is not None:
            headers["x-rm12api-locationid"] = str(int(location_id))
        br = client().request(
            "GET",
            f"/Checks/{cid}",
            params={"fields": "ID,BankID,AccountID,Reference,Amount"},
            extra_headers=headers or None,
        )
        if br.status_code == 204 or not br.content:
            return _err(ValueError("check %s not found" % cid))
        plan = build_attach_check_file_plan(
            check_id=cid,
            file_path=path,
            description=description or "",
            meta_tag=meta_tag or "File1",
            location_id=location_id,
        )
        key, enforce_key = _idempotency(
            idempotency_key,
            "chk-file-%s-%s" % (cid, abs(hash(path + (meta_tag or ""))) % 10000000),
        )
        result = guarded_write(
            client(),
            action="attach_check_file",
            dry_run=bool(dry_run),
            idempotency_key=key, idempotency_enforced=enforce_key,
            reason=reason or "attach check scan",
            approved_by=approved_by, requested_by=requested_by,
            request_plan=plan,
            meta={
                "check_id": cid,
                "file_path": path,
                "location_id": location_id,
                "kind": "check_attachment",
            },
        )
        if result.get("ok") or result.get("dry_run"):
            return _ok(result)
        return json.dumps({"ok": False, "error": result.get("error"), "data": result}, default=str)
    except Exception as exc:
        return _err(exc)


@mcp.tool()
def rm_update_check(
    check_id: int,
    fields_json: str,
    location_id: int | None = 1,
    dry_run: bool = True,
    idempotency_key: str = "",
    reason: str = "",
    approved_by: str | None = None,
    requested_by: str | None = None,
) -> str:
    """Update memo, reference, payee, or date on a check via POST + fields= mask.

    Does not change amount, detail lines, bank, or vendor. dry_run default; live needs approved_by.
    """
    try:
        cid = int(check_id)
        if cid <= 0:
            return _err(ValueError("check_id must be positive"))
        raw = (fields_json or "").strip()
        if not raw:
            return _err(ValueError("fields_json is required"))
        fields = json.loads(raw)
        if not isinstance(fields, dict) or not fields:
            return _err(ValueError("fields_json must be a non-empty object"))
        plan = build_update_check_plan(check_id=cid, fields=fields, location_id=location_id)
        key, enforce_key = _idempotency(
            idempotency_key, "chk-upd-%s-%s" % (cid, abs(hash(raw)) % 10000000)
        )
        result = guarded_write(
            client(),
            action="update_check",
            dry_run=bool(dry_run),
            idempotency_key=key, idempotency_enforced=enforce_key,
            reason=reason or "update check",
            approved_by=approved_by, requested_by=requested_by,
            request_plan=plan,
            meta={"check_id": cid, "fields": fields, "location_id": location_id, "kind": "check_update"},
        )
        if result.get("ok") or result.get("dry_run"):
            return _ok(result)
        return json.dumps({"ok": False, "error": result.get("error"), "data": result}, default=str)
    except Exception as exc:
        return _err(exc)


# QuickSearch kinds. searchText is plain text, not a filters= expression.
PEOPLE_KIND_ORDER = ("tenant", "prospect", "owner", "vendor", "contact")
_PEOPLE_PATHS = {
    "tenant": "/Tenants/QuickSearch",
    "prospect": "/Prospects/QuickSearch",
    "owner": "/Owners/QuickSearch",
    "vendor": "/Vendors/QuickSearch",
    "contact": "/Contacts/QuickSearch",
}
_PEOPLE_ALIASES = {
    "tenant": "tenant",
    "tenants": "tenant",
    "prospect": "prospect",
    "prospects": "prospect",
    "owner": "owner",
    "owners": "owner",
    "vendor": "vendor",
    "vendors": "vendor",
    "contact": "contact",
    "contacts": "contact",
}

_HISTORY_TYPE_ORDER = ("note", "call", "email", "visit")
_HISTORY_SEGMENTS = {
    "note": "HistoryNotes",
    "call": "HistoryCalls",
    "email": "HistoryEmails",
    "visit": "HistoryVisits",
}
_HISTORY_TYPE_ALIASES = {
    "note": "note",
    "notes": "note",
    "historynote": "note",
    "historynotes": "note",
    "call": "call",
    "calls": "call",
    "historycall": "call",
    "historycalls": "call",
    "email": "email",
    "emails": "email",
    "historyemail": "email",
    "historyemails": "email",
    "visit": "visit",
    "visits": "visit",
    "historyvisit": "visit",
    "historyvisits": "visit",
}
_CONTACT_ENTITIES = {
    "tenant": ("tenant", "Tenants"),
    "tenants": ("tenant", "Tenants"),
    "prospect": ("prospect", "Prospects"),
    "prospects": ("prospect", "Prospects"),
    "owner": ("owner", "Owners"),
    "owners": ("owner", "Owners"),
}

_OWNER_BALANCE_NOTE = (
    "Balance is the plain JSON number from GET /Owners/{id}/Balance. "
    "It is not a sum of charges."
)
_RENT_ROLL_NOTE = (
    "Units and tenants are each one collection read, filtered by PropertyID only. "
    "Embeds are RecurringCharges; tenants also embed Leases. "
    "RecurringCharges.ChargeType is not a tenant or unit embed. "
    "When a recurring charge has ChargeTypeID and no ChargeType.Name, names are joined from one GET /ChargeTypes. "
    "Current tenants are selected in Python (Status Current, and a lease that has not ended). "
    "Recurring charges are not requested per unit. "
    "Rent class is an exact case-insensitive match on charge type Name against RENT_CHARGE_CODES "
    "in normalize.py: base rent RC (GL 4311), subsidized RC8 (GL 4314), surcharges RAC and RWD "
    "(GL 4311), concession RCI. Every other code is other, including names that only contain 'rent'. "
    "Comments are not used. GL account numbers do not classify a charge. Only charges in effect today are listed. "
    "Balance is GET /Tenants/{id}/Balance, a plain number, one request per occupied tenant in this result. "
    "A tenant with two current units is listed on each, with the same charges and balance."
)
# TenantEmbedOptions and UnitEmbedOptions include RecurringCharges, not the nested
# RecurringCharges.ChargeType key. That nested embed 404s with KeyNotFoundException.
# RecurringChargeEmbedOptions does include ChargeType, which is why the per-parent
# read (/Tenants/{id}/RecurringCharges?embeds=ChargeType) stays as it is.
_UNIT_RENT_EMBEDS = "RecurringCharges"
_TENANT_RENT_EMBEDS = "Leases,RecurringCharges"
_CHARGE_TYPE_PAGE_SIZE = 200
_CHARGE_TYPE_MAX_PAGES = 10


def _parse_choice_list(
    raw: str | None,
    *,
    order: tuple[str, ...],
    aliases: dict[str, str],
    label: str,
) -> list[str]:
    text = (raw or "all").strip().lower()
    if text in {"", "all", "*"}:
        return list(order)
    parts = [part.strip() for part in re.split(r"[,|\s]+", text) if part.strip()]
    if any(part in {"all", "*"} for part in parts):
        return list(order)
    chosen: list[str] = []
    bad: list[str] = []
    for part in parts:
        key = aliases.get(part)
        if key is None:
            bad.append(part)
        elif key not in chosen:
            chosen.append(key)
    if bad:
        raise ValueError(
            f"Unknown {label}(s): {', '.join(bad)}. Use all or a comma list of {', '.join(order)}."
        )
    if not chosen:
        raise ValueError(f"Pick at least one {label}, or all.")
    return chosen


def _id_of(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _recurring_type_name(charge: dict[str, Any]) -> str | None:
    """ChargeType.Name when the charge already carries one. Description is not a code."""
    nested = charge.get("ChargeType")
    if isinstance(nested, dict):
        name = nested.get("Name")
        if name is not None and str(name).strip() != "":
            return str(name).strip()
    raw = charge.get("ChargeTypeName")
    if raw is not None and str(raw).strip() != "":
        return str(raw).strip()
    return None


def _recurring_type_id(charge: dict[str, Any]) -> int | None:
    cid = _id_of(charge.get("ChargeTypeID"))
    if cid is not None:
        return cid
    nested = charge.get("ChargeType")
    if isinstance(nested, dict):
        return _id_of(nested.get("ChargeTypeID"))
    return None


def _iter_embedded_charges(*collections: Any) -> Any:
    for collection in collections:
        if collection is None:
            continue
        for parent in collection:
            if not isinstance(parent, dict):
                continue
            for charge in _charge_rows(parent.get("RecurringCharges")):
                yield charge


def _load_charge_type_catalog(*collections: Any) -> Any | None:
    """Join GET /ChargeTypes onto recurring charges that have an id and no name.

    One unfiltered catalog read. Charges that already have ChargeType.Name are
    left alone. A catalog that stops early raises: a partial list would hide
    rent codes. Returns None when every charge already has a name, or none of
    them has a ChargeTypeID. Unknown ids are left without a name for the caller
    to report.
    """
    needs = False
    for charge in _iter_embedded_charges(*collections):
        if _recurring_type_name(charge) is None and _recurring_type_id(charge) is not None:
            needs = True
            break
    if not needs:
        return None
    rows = client().get_all(
        "/ChargeTypes",
        pagesize=_CHARGE_TYPE_PAGE_SIZE,
        max_pages=_CHARGE_TYPE_MAX_PAGES,
    )
    if getattr(rows, "truncated", False):
        raise RMError(
            "GET /ChargeTypes stopped before the end, so rent was not calculated. "
            "A partial charge-type list would leave rent codes unknown."
        )
    index: dict[int, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        cid = _id_of(row.get("ChargeTypeID"))
        if cid is None or cid in index:
            continue
        index[cid] = row
    for charge in _iter_embedded_charges(*collections):
        if _recurring_type_name(charge) is not None:
            continue
        cid = _recurring_type_id(charge)
        if cid is None:
            continue
        match = index.get(cid)
        if match is None:
            continue
        charge["ChargeType"] = dict(match)
    return rows


def _charge_rows(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list):
        return []
    return [row for row in value if isinstance(row, dict)]


def _unwrap_charge_rows(rows: Any) -> list[dict[str, Any]]:
    """Accept a bare list or a one-object wrapper such as {"OpenReceivables": [...]}."""
    items = _charge_rows(rows)
    if len(items) != 1:
        return items
    wrapper = items[0]
    if any(
        key in wrapper
        for key in ("ChargeID", "ID", "RecurringChargeID", "Amount", "AmountDue", "OriginalAmount")
    ):
        return items
    for key in ("OpenReceivables", "RecurringCharges", "Items", "Results", "Data"):
        inner = wrapper.get(key)
        if isinstance(inner, list):
            return _charge_rows(inner)
    return items


def _lease_unit_id(lease: dict[str, Any]) -> int | None:
    uid = _id_of(lease.get("UnitID"))
    if uid is not None:
        return uid
    unit = lease.get("Unit")
    if isinstance(unit, dict):
        return _id_of(unit.get("UnitID"))
    return None


def _active_unit_ids(tenant: dict[str, Any]) -> list[int]:
    """Unit ids from leases that have not ended. A moved-out lease does not count."""
    leases = tenant.get("Leases")
    found: list[int] = []
    seen: set[int] = set()
    if isinstance(leases, list) and leases:
        for lease in leases:
            if not isinstance(lease, dict) or not _is_active_lease(lease):
                continue
            uid = _lease_unit_id(lease)
            if uid is None or uid in seen:
                continue
            seen.add(uid)
            found.append(uid)
        return found
    uid = _id_of(tenant.get("UnitID"))
    return [uid] if uid is not None else []


def _move_in_key(tenant: dict[str, Any], unit_id: int) -> str:
    best = ""
    leases = tenant.get("Leases") or []
    if isinstance(leases, list):
        for lease in leases:
            if not isinstance(lease, dict) or _lease_unit_id(lease) != unit_id:
                continue
            mid = str(lease.get("MoveInDate") or lease.get("ArrivalDate") or "")
            if mid > best:
                best = mid
    if not best:
        best = str(tenant.get("MoveInDate") or "")
    return best


def _current_recurring(raw_rows: list[dict[str, Any]], today: date) -> list[dict[str, Any]]:
    current = []
    for raw in raw_rows:
        dto = normalize_recurring_charge(raw, today=today)
        if dto.get("is_current"):
            current.append(dto)
    return current


def _assemble_rent_roll(
    units: list[Any],
    tenants: list[Any],
    balances: dict[int, tuple[float | None, str | None]] | None = None,
    *,
    today: date | None = None,
) -> list[dict[str, Any]]:
    """Join units, the current tenant, in-effect recurring charges, and optional balances.

    balances maps tenant id to (amount, field name) from GET /Tenants/{id}/Balance.
    Occupied units with no entry there have a null balance.
    """
    today = today or date.today()
    balances = balances or {}
    by_unit: dict[int, dict[str, Any]] = {}
    for tenant in tenants:
        if not isinstance(tenant, dict):
            continue
        if str(tenant.get("Status") or "").casefold() != "current":
            continue
        for uid in _active_unit_ids(tenant):
            previous = by_unit.get(uid)
            if previous is None or _move_in_key(tenant, uid) > _move_in_key(previous, uid):
                by_unit[uid] = tenant

    rows: list[dict[str, Any]] = []
    for unit in units:
        if not isinstance(unit, dict):
            continue
        uid = _id_of(unit.get("UnitID"))
        tenant = by_unit.get(uid) if uid is not None else None
        tenant_current = _current_recurring(
            _charge_rows(tenant.get("RecurringCharges")) if tenant else [],
            today,
        )
        unit_current = _current_recurring(_charge_rows(unit.get("RecurringCharges")), today)
        # Tenant charges win when the same RecurringChargeID is on the unit too.
        current = []
        seen: set[int] = set()
        from_tenant = False
        from_unit = False
        for origin, batch in (("tenant", tenant_current), ("unit", unit_current)):
            for dto in batch:
                cid = _id_of(dto.get("recurring_charge_id"))
                if cid is not None:
                    if cid in seen:
                        continue
                    seen.add(cid)
                current.append(dto)
                if origin == "tenant":
                    from_tenant = True
                else:
                    from_unit = True
        if from_tenant and from_unit:
            source = "tenant+unit"
        elif from_tenant:
            source = "tenant"
        elif from_unit:
            source = "unit"
        else:
            source = "none"
        buckets = _rent_buckets(current)
        tid = _id_of(tenant.get("TenantID")) if tenant else None
        balance = None
        balance_field = None
        balance_source = None
        if tid is not None and tid in balances:
            balance, balance_field = balances[tid]
            balance_source = f"GET /Tenants/{tid}/Balance"
        rows.append(
            {
                "unit_id": unit.get("UnitID") if uid is None else uid,
                "unit_name": unit.get("Name"),
                "property_id": unit.get("PropertyID"),
                "tenant": None
                if tenant is None or tid is None
                else {
                    "tenant_id": tid,
                    "name": tenant.get("Name"),
                    "status": tenant.get("Status"),
                },
                "balance": balance,
                "balance_field": balance_field,
                "balance_source": balance_source,
                "charge_source": source,
                "recurring_charges": current,
                **buckets,
            }
        )
    rows.sort(key=lambda row: (str(row.get("unit_name") or "").lower(), row.get("unit_id") or 0))
    return rows


def _charge_sum(charges: list[dict[str, Any]]) -> float:
    return round(sum(float(charge.get("amount") or 0) for charge in charges), 2)


def _rent_buckets(charges: list[dict[str, Any]]) -> dict[str, Any]:
    """Split in-effect charges by the explicit code list. Amounts keep their sign."""
    grouped: dict[str, list[dict[str, Any]]] = {
        "base_rent": [],
        "subsidized_rent": [],
        "surcharge": [],
        "concession": [],
        "other": [],
    }
    for charge in charges:
        key = str(charge.get("rent_class") or "other")
        if key not in grouped:
            key = "other"
        grouped[key].append(charge)
    base_tenant = _charge_sum(grouped["base_rent"])
    subsidized = _charge_sum(grouped["subsidized_rent"])
    surcharges = _charge_sum(grouped["surcharge"])
    concessions = _charge_sum(grouped["concession"])
    other = _charge_sum(grouped["other"])
    return {
        "base_rent_charges": grouped["base_rent"],
        "subsidized_rent_charges": grouped["subsidized_rent"],
        "surcharge_charges": grouped["surcharge"],
        "concession_charges": grouped["concession"],
        "other_charges": grouped["other"],
        "base_rent_tenant": base_tenant,
        "base_rent_subsidized": subsidized,
        "base_rent": round(base_tenant + subsidized, 2),
        "surcharges": surcharges,
        "concessions": concessions,
        "other_recurring": other,
        "recurring_total": round(base_tenant + subsidized + surcharges + concessions + other, 2),
    }


def _history_timestamp(value: Any) -> float | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _history_sort_key(row: dict[str, Any]) -> tuple:
    raw = str(row.get("history_date") or "")
    stamp = _history_timestamp(raw)
    try:
        hid = int(row.get("history_id") or 0)
    except (TypeError, ValueError):
        hid = 0
    if stamp is None:
        return (0, 0.0, raw, hid)
    return (1, stamp, raw, hid)


def _merge_contact_history(
    groups: dict[str, list[Any]],
    *,
    limit: int,
    parent_id: int,
    entity_type: str,
) -> tuple[list[dict[str, Any]], bool]:
    """Merge history collections into one newest-first timeline. The bool is the row cap."""
    rows: list[dict[str, Any]] = []
    for event_type, items in groups.items():
        for raw in items or []:
            if not isinstance(raw, dict):
                continue
            dto = normalize_history_event(event_type, raw)
            if dto.get("parent_id") is None:
                dto["parent_id"] = parent_id
            dto["entity_type"] = entity_type
            rows.append(dto)
    rows.sort(key=_history_sort_key, reverse=True)
    cap = max(0, int(limit))
    return rows[:cap], len(rows) > cap


def _read_balance_response(path: str) -> tuple[float | None, str | None]:
    """GET a Balance subresource. 404 is an unknown balance. Other errors raise.

    The catalog sample is a bare JSON number. _read_balance accepts that.
    """
    try:
        response = client().request("GET", path)
    except RMError as exc:
        if exc.status == 404:
            return None, None
        raise
    if not response.content:
        return None, None
    return _read_balance(response.json())


def _load_primary_owner(property_id: int) -> dict[str, Any] | None:
    path = f"/Properties/{int(property_id)}/PrimaryOwner"
    try:
        response = client().request("GET", path, params={"embeds": "PhoneNumbers"})
    except RMError as exc:
        if exc.status == 404:
            return None
        raise
    if not response.content:
        return None
    payload = response.json()
    if isinstance(payload, list):
        payload = next((item for item in payload if isinstance(item, dict)), None)
    if not isinstance(payload, dict) or payload.get("OwnerID") is None:
        return None
    return payload


def _same_id(left: Any, right: Any) -> bool:
    return left is not None and right is not None and str(left) == str(right)


@mcp.tool()
def rm_search_people(query: str, kinds: str = "all", limit: int = 25) -> str:
    """Search people by plain text across QuickSearch.

    One GET per selected kind, with searchText (not a filters= expression):
    /Tenants/QuickSearch, /Prospects/QuickSearch, /Owners/QuickSearch,
    /Vendors/QuickSearch, /Contacts/QuickSearch.
    kinds is all (the default) or a comma list of tenant, prospect, owner, vendor, contact.
    A typical call makes one request per kind (5 by default) and does not log in
    when a token is cached. limit is per kind.
    Each hit is kind, id, name, plus phone, email, and status when QuickSearch sent them.
    """
    try:
        text = (query or "").strip()
        if not text:
            return _err(ValueError("query is required"))
        selected = _parse_choice_list(
            kinds,
            order=PEOPLE_KIND_ORDER,
            aliases=_PEOPLE_ALIASES,
            label="people kind",
        )
        cap = _clamp(limit, 1, 100)
        hits: list[dict[str, Any]] = []
        views = []
        counts: dict[str, int] = {}
        totals: dict[str, int | None] = {}
        for kind in selected:
            rows = client().get_all(
                _PEOPLE_PATHS[kind],
                pagesize=cap,
                max_pages=1,
                extra_params={"searchText": text},
            )
            views.append(rows)
            kind_hits = []
            for raw in rows:
                if not isinstance(raw, dict):
                    continue
                hit = normalize_person(kind, raw)
                if hit is not None:
                    kind_hits.append(hit)
            counts[kind] = len(kind_hits)
            totals[kind] = rows.total
            hits.extend(kind_hits)
        truncated = any(getattr(view, "truncated", False) for view in views)
        meta: dict[str, Any] = {
            "truncated": truncated,
            "total": None,
            "totals_by_kind": totals,
            "counts": counts,
            "kinds": selected,
            "per_kind_limit": cap,
            "query": text,
        }
        if truncated:
            meta["notice"] = (
                "CUT OFF: at least one kind has more matches than the per-kind limit. "
                "Narrow the text or raise limit before treating this as everyone."
            )
        return _ok(hits, **meta)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_find_owner(
    query: str | None = None,
    owner_id: int | None = None,
    status: str | None = None,
    limit: int = 25,
) -> str:
    """List owners, or find them by name, owner_id, or status.

    GET /Owners with embeds=PhoneNumbers (one paged read). At most one filter is
    sent: OwnerID, else Name,ct, else Status,eq. Any other condition is applied
    in Python. Name punctuation is stripped first. There is no default status,
    because the catalog does not list eOwnerStatus values. Omit query to list.
    Phone is included when the PhoneNumbers embed is present. Balance, addresses,
    and ownerships are on rm_owner_detail.
    """
    try:
        status_text = (status or "").strip()
        cleaned_status = sanitize_filter_text(status_text) if status_text else ""
        q = (query or "").strip()
        cleaned_query = sanitize_filter_text(q) if q else ""
        name_needle: str | None = None
        status_needle: str | None = None
        filters = None
        if owner_id is not None:
            filters = f"OwnerID,eq,{int(owner_id)}"
            name_needle = cleaned_query or None
            status_needle = cleaned_status or None
        elif cleaned_query:
            filters = f"Name,ct,{cleaned_query}"
            status_needle = cleaned_status or None
        elif cleaned_status:
            filters = f"Status,eq,{cleaned_status}"
        rows = client().get_all(
            "/Owners",
            filters=filters,
            embeds="PhoneNumbers",
            pagesize=100,
            max_pages=5,
        )
        full = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            dto = normalize_owner(row)
            if name_needle and name_needle.casefold() not in str(dto.get("name") or "").casefold():
                continue
            if status_needle and status_needle.casefold() != str(dto.get("status") or "").casefold():
                continue
            full.append(dto)
        cap = _clamp(limit, 1, 200)
        data = full[:cap]
        return _ok(
            data,
            **_cutoff_meta(
                rows,
                len(data),
                row_capped=len(full) > cap,
                count=len(data),
                query=query,
                owner_id=owner_id,
                status=status,
            ),
        )
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_owner_detail(owner_id: int) -> str:
    """One owner with ownerships, addresses, phone numbers, and balance.

    GET /Owners?filters=OwnerID,eq,{id}&embeds=Ownerships,Addresses,PhoneNumbers,
    then GET /Owners/{id}/Balance. The balance sample in the catalog is a plain
    number, same as a tenant balance. Two requests when the owner exists, one
    when they do not. Does not log in when a token is cached.
    """
    try:
        oid = int(owner_id)
        rows = client().get_all(
            "/Owners",
            filters=f"OwnerID,eq,{oid}",
            embeds="Ownerships,Addresses,PhoneNumbers",
            pagesize=5,
            max_pages=1,
        )
        raw = next((row for row in rows if isinstance(row, dict)), None)
        if raw is None:
            return _ok(None, found=False, owner_id=oid)
        balance, balance_field = _read_balance_response(f"/Owners/{oid}/Balance")
        dto = normalize_owner(
            raw,
            balance=balance,
            balance_field=balance_field,
            include_balance=True,
        )
        dto["balance_source"] = f"GET /Owners/{oid}/Balance"
        dto["balance_note"] = _OWNER_BALANCE_NOTE
        return _ok(dto, found=True, owner_id=oid)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_property_owners(property_id: int) -> str:
    """Current owners and the primary owner for one property.

    GET /Properties/{id}/CurrentOwners and GET /Properties/{id}/PrimaryOwner
    (embeds=PhoneNumbers). Two requests. A missing primary (404 or an empty body)
    leaves primary_owner null and still returns the current owners. Balance is
    rm_owner_detail, not this list.
    """
    try:
        pid = int(property_id)
        rows = client().get_all(
            f"/Properties/{pid}/CurrentOwners",
            embeds="PhoneNumbers",
            pagesize=50,
            max_pages=2,
        )
        primary_raw = _load_primary_owner(pid)
        primary = normalize_owner(primary_raw) if primary_raw else None
        primary_id = primary.get("owner_id") if primary else None
        if primary is not None:
            primary["is_primary"] = True
        owners = []
        for raw in rows:
            if not isinstance(raw, dict):
                continue
            dto = normalize_owner(raw)
            dto["is_primary"] = _same_id(dto.get("owner_id"), primary_id)
            owners.append(dto)
        cap = 50
        row_capped = len(owners) > cap
        owners = owners[:cap]
        return _ok(
            {
                "property_id": pid,
                "primary_owner": primary,
                "current_owners": owners,
            },
            **_cutoff_meta(
                rows,
                len(owners),
                row_capped=row_capped,
                property_id=pid,
                primary_found=primary is not None,
                current_count=len(owners),
            ),
        )
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_contact_history(
    entity_type: str,
    parent_id: int,
    types: str | None = None,
    limit: int = 25,
) -> str:
    """Newest-first notes, calls, emails, and visits for a tenant, prospect, or owner.

    Reads /{Tenants|Prospects|Owners}/{id}/HistoryNotes, HistoryCalls, HistoryEmails,
    and HistoryVisits. types filters that set (note, call, email, visit, or all).
    One paged GET per selected type (4 by default). No server-side orderby: the
    rows are merged and sorted newest-first in Python, then limited. rm_list_history
    is unchanged and still reads the combined /History feed.
    """
    try:
        kind, plural = _CONTACT_ENTITIES[(entity_type or "").strip().lower()]
    except KeyError:
        return _err(ValueError("entity_type must be Tenant, Prospect, or Owner"))
    try:
        selected = _parse_choice_list(
            types,
            order=_HISTORY_TYPE_ORDER,
            aliases=_HISTORY_TYPE_ALIASES,
            label="history type",
        )
        pid = int(parent_id)
        cap = _clamp(limit, 1, 200)
        groups: dict[str, list[Any]] = {}
        views = []
        totals: dict[str, int | None] = {}
        for event_type in selected:
            path = f"/{plural}/{pid}/{_HISTORY_SEGMENTS[event_type]}"
            rows = client().get_all(
                path,
                pagesize=200,
                max_pages=10,
            )
            groups[event_type] = list(rows)
            views.append(rows)
            totals[event_type] = rows.total
        merged, row_capped = _merge_contact_history(
            groups,
            limit=cap,
            parent_id=pid,
            entity_type=kind,
        )
        fetch_truncated = any(getattr(view, "truncated", False) for view in views)
        notice = None
        if fetch_truncated:
            notice = (
                "CUT OFF: a history download stopped early, and Rent Manager was not asked to "
                "sort. Newer rows may be missing. Showing the newest "
                f"{len(merged)} of the rows that were downloaded."
            )
        elif row_capped:
            notice = (
                "CUT OFF: this is not the full timeline. Showing the newest "
                f"{len(merged)} row(s) from the selected history types."
            )
        return _ok(
            merged,
            **_cutoff_meta(
                _FetchView(fetch_truncated, None),
                len(merged),
                row_capped=row_capped,
                notice=notice,
                count=len(merged),
                entity_type=kind,
                parent_id=pid,
                types=selected,
                totals_by_type=totals,
            ),
        )
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_tenant_open_receivables(tenant_id: int, limit: int = 50) -> str:
    """Open receivable lines for one tenant.

    GET /Tenants/{id}/OpenReceivables (one paged read). balance on each line is
    AmountDue, which is already the open amount. This does not call
    /Tenants/{id}/Balance and does not add the lines into a balance. The tenant
    balance itself is rm_tenant_balance.
    """
    try:
        tid = int(tenant_id)
        rows = client().get_all(
            f"/Tenants/{tid}/OpenReceivables",
            pagesize=100,
            max_pages=10,
        )
        charges = [normalize_open_receivable(raw) for raw in _unwrap_charge_rows(rows)]
        charges.sort(key=lambda row: (row.get("transaction_date") is None, row.get("transaction_date") or ""))
        cap = _clamp(limit, 1, 500)
        data = charges[:cap]
        return _ok(
            data,
            **_cutoff_meta(
                rows,
                len(data),
                row_capped=len(charges) > cap,
                count=len(data),
                tenant_id=tid,
                balance_note=(
                    "These lines are open receivables. The tenant balance is "
                    "GET /Tenants/{id}/Balance via rm_tenant_balance, not the sum of these lines."
                ),
            ),
        )
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_list_recurring_charges(
    tenant_id: int | None = None,
    unit_id: int | None = None,
    current_only: bool = False,
    limit: int = 100,
) -> str:
    """Recurring charges for one tenant or one unit.

    Pass tenant_id for GET /Tenants/{id}/RecurringCharges, or unit_id for
    GET /Units/{id}/RecurringCharges. Not both. One paged read, embeds=ChargeType.
    current_only keeps charges whose FromDate/ToDate window includes today.
    rent_class is an exact match on charge type Name (RC, RC8, RAC, RWD, RCI).
    Comments are ignored. The code list is RENT_CHARGE_CODES in normalize.py.
    """
    try:
        if tenant_id is not None and unit_id is not None:
            return _err(ValueError("Pass tenant_id or unit_id, not both"))
        if tenant_id is not None:
            parent_id = int(tenant_id)
            path = f"/Tenants/{parent_id}/RecurringCharges"
            parent_meta = {"tenant_id": parent_id}
        elif unit_id is not None:
            parent_id = int(unit_id)
            path = f"/Units/{parent_id}/RecurringCharges"
            parent_meta = {"unit_id": parent_id}
        else:
            return _err(ValueError("Pass tenant_id or unit_id"))
        rows = client().get_all(
            path,
            embeds="ChargeType",
            pagesize=100,
            max_pages=10,
        )
        charges = [normalize_recurring_charge(raw, today=date.today()) for raw in _unwrap_charge_rows(rows)]
        if current_only:
            charges = [charge for charge in charges if charge.get("is_current")]
        charges.sort(
            key=lambda row: (
                row.get("from_date") or "",
                row.get("recurring_charge_id") or 0,
            )
        )
        cap = _clamp(limit, 1, 500)
        data = charges[:cap]
        return _ok(
            data,
            **_cutoff_meta(
                rows,
                len(data),
                row_capped=len(charges) > cap,
                count=len(data),
                current_only=current_only,
                **parent_meta,
            ),
        )
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
def rm_rent_roll(property_id: int, limit: int = 200, include_balances: bool = True) -> str:
    """Rent roll for one property: each unit, its current tenant, rent buckets, and balance.

    Collection reads, not one call per unit. Each filter is a single field:
    GET /Units?filters=PropertyID,eq,{id}&embeds=RecurringCharges
    GET /Tenants?filters=PropertyID,eq,{id}&embeds=Leases,RecurringCharges
    RecurringCharges.ChargeType is not a tenant or unit embed. When a charge has
    ChargeTypeID and no name, one GET /ChargeTypes is joined on that id.
    Current tenants (Status Current) are selected in Python, not with a second filter.
    Then GET /Tenants/{id}/Balance once per occupied tenant included in the result
    (skipped when include_balances is false). A typical 20-occupied-unit property
    is about 22 requests. Balance is the plain number from that endpoint, not a
    sum of charges and not the Tenant.Balance embed.
    Tenant and unit recurring charges are merged and de-duplicated by RecurringChargeID.
    Each row reports base rent (tenant RC plus subsidized RC8), surcharges (RAC, RWD),
    concessions (RCI), other recurring charges, and the total. Codes match exactly.
    A tenant with two current units is listed on each of them, with the same charges and balance.
    """
    try:
        pid = int(property_id)
        today = date.today()
        c = client()
        units = c.get_all(
            "/Units",
            filters=f"PropertyID,eq,{pid}",
            embeds=_UNIT_RENT_EMBEDS,
            pagesize=200,
            max_pages=10,
        )
        tenants = c.get_all(
            "/Tenants",
            filters=f"PropertyID,eq,{pid}",
            embeds=_TENANT_RENT_EMBEDS,
            pagesize=200,
            max_pages=10,
        )
        charge_types = _load_charge_type_catalog(units, tenants)
        draft = _assemble_rent_roll(units, tenants, today=today)
        cap = _clamp(limit, 1, 400)
        row_capped = len(draft) > cap
        shown = draft[:cap]
        balances: dict[int, tuple[float | None, str | None]] = {}
        balance_requests = 0
        if include_balances:
            seen: set[int] = set()
            for row in shown:
                tenant = row.get("tenant") or {}
                tid = tenant.get("tenant_id")
                if not isinstance(tid, int) or tid in seen:
                    continue
                seen.add(tid)
                balances[tid] = _read_balance_response(f"/Tenants/{tid}/Balance")
                balance_requests += 1
            if balances:
                shown = _assemble_rent_roll(units, tenants, balances, today=today)[:cap]
        occupied = sum(1 for row in shown if row.get("tenant"))
        source = _merged_source(units, tenants, charge_types)
        notice = None
        if source.truncated or row_capped:
            notice = (
                "CUT OFF: this rent roll is not the full property. The unit or tenant "
                "download stopped early, or the row limit was hit. Balances are only "
                "for occupied units included here."
            )
        return _ok(
            shown,
            **_cutoff_meta(
                source,
                len(shown),
                row_capped=row_capped,
                notice=notice,
                count=len(shown),
                property_id=pid,
                occupied=occupied,
                vacant=len(shown) - occupied,
                include_balances=bool(include_balances),
                balance_requests=balance_requests,
                unit_total=getattr(units, "total", None),
                tenant_total=getattr(tenants, "total", None),
                rent_note=_RENT_ROLL_NOTE,
            ),
        )
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


# Imported here, after the helpers ops_reads calls back into, so the two
# modules can load without a cycle. Every name below is a read-only GET tool.
from .ops_reads import (
    lease_renewal_detail,
    leases_expiring,
    list_appointments,
    list_reports,
    list_users,
    open_tasks,
    prospect_detail,
    prospect_lookups,
    report_parameters,
    run_report,
    search_prospects,
    staff_agenda,
)
from .portfolio_reads import (
    delinquency_summary,
    renewal_pipeline,
    vacancy_outlook,
)


@mcp.tool()
def rm_search_prospects(
    property_id: int | None = None,
    query: str | None = None,
    stage: str | None = None,
    status: str | None = None,
    lead_source: str | None = None,
    lead_source_id: int | None = None,
    date_on: str = "created",
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int = 50,
) -> str:
    """Search the prospect pipeline.

    GET /Prospects with embeds LeadSource, CurrentProspectStage, Contacts, and
    PrimaryContact. The only server filter is PropertyID,eq,{id} when property_id
    is set. Name, stage, status, lead source, and the date window are applied in
    Python. date_on is created (CreateDate, the default) or first_contact
    (FirstContact). Dates are inclusive YYYY-MM-DD. stage is a stage id or an
    exact stage name. status is an exact ProspectStatus (for example Prospect or
    Lost). lead_source is a case-insensitive contains match on the source name.
    rm_list_prospects is unchanged. No orderby.
    """
    return search_prospects(
        property_id=property_id,
        query=query,
        stage=stage,
        status=status,
        lead_source=lead_source,
        lead_source_id=lead_source_id,
        date_on=date_on,
        date_from=date_from,
        date_to=date_to,
        limit=limit,
    )


@mcp.tool()
def rm_prospect_detail(prospect_id: int) -> str:
    """One prospect: contacts, addresses, interested units, stage history, lost reason.

    GET /Prospects?filters=ProspectID,eq,{id} with contact, address, stage, lead
    source, and lost-reason embeds. Then GET /Prospects/{id}/ProspectStageHistory
    (embeds ProspectStage) and GET /Prospects/{id}/InterestedRentals (embeds
    Unit,Property). Stage history is newest first. A missing prospect does not
    call the subresources. No orderby.
    """
    return prospect_detail(prospect_id)


@mcp.tool()
def rm_prospect_lookups(which: str = "all", active_only: bool = True, limit: int = 200) -> str:
    """Lookup lists for prospect stages, lost reasons, and lead sources.

    GET /ProspectStages, GET /ProspectLostReasons, and GET /LeadSources. which is
    all (default) or a comma list of stages, lost_reasons, lead_sources. No
    filters are sent. active_only drops rows whose IsActive is false; a missing
    IsActive stays. Sorted here by sort order, then name.
    """
    return prospect_lookups(which=which, active_only=active_only, limit=limit)


@mcp.tool()
def rm_leases_expiring(property_id: int | None = None, within_days: int = 90, limit: int = 50) -> str:
    """Leases whose term ends within N days (default 90), optionally one property.

    GET /Leases with embeds LeaseRenewals, ActiveLeaseRenewal, Tenant, Unit.
    The term filter is ActiveLeaseRenewal.EndDate,ge,{today};ActiveLeaseRenewal.EndDate,le,{today+N},
    plus PropertyID,eq,{id} when a property is passed. A second pair of reads,
    MoveOutDate and ExpectedMoveOutDate over the same dates, keeps month-to-month
    leases and leases whose term ends later when the move-out is in the window.
    The same LeaseID is returned once. If Rent Manager rejects the term filter,
    the list is read without the date clauses and the window is applied here; a
    cutoff on that download stays flagged. A 400 on a move-out filter falls back
    to unit CurrentOccupancyStatus. A lease has ended when MoveOutDate or
    DepartureDate is today or earlier (calendar date, no timezone shift). Blank
    dates and dates on or before 1900-01-01 are not a move-out. A future
    MoveOutDate stays in the list. open_ended is null unless a complete
    unfiltered download was read; see open_ended_note. Lease end is
    the EndDate of the renewal in effect today, not ExpectedMoveOutDate.
    renewal_status describes a later
    LeaseRenewal: no_renewal, signed, or renewal_on_file. LeaseRenewal has no
    Status field. current_rent is RC plus RC8, same codes as the rent roll.
    With property_id, charges come from one tenant collection and one unit
    collection (embeds RecurringCharges, not RecurringCharges.ChargeType).
    Charge type names are joined from one GET /ChargeTypes by ChargeTypeID.
    Without property_id, charges are read for the included leases with
    embeds=ChargeType. A charge type the catalog does not name is listed on
    unresolved_charges and is left out of the rent totals.
    """
    return leases_expiring(property_id=property_id, within_days=within_days, limit=limit)


@mcp.tool()
def rm_lease_renewal_detail(lease_id: int | None = None, tenant_id: int | None = None) -> str:
    """Renewal terms for one lease, or for one tenant's leases.

    GET /Leases with one filter: LeaseID,eq,{id}, or TenantID,eq,{id} when no
    lease id is passed. Embeds LeaseRenewals, ActiveLeaseRenewal, Tenant, Unit,
    and Property. A lease term name is included when that object is on the
    renewal. Each renewal then gets
    GET /LeaseRenewals/{id}/LeaseRenewalIncreaseOffer. A 404 offer is null.
    offer_status is inferred from ApprovalDate (approved) or a set amount (set);
    the offer model has no status field. renewal_status uses the same next-term
    rule as rm_leases_expiring.
    """
    return lease_renewal_detail(lease_id=lease_id, tenant_id=tenant_id)


@mcp.tool()
def rm_vacancy_outlook(
    property_id: int | None = None,
    within_days: int = 60,
    limit: int = 300,
) -> str:
    """Vacant units and units coming available. Does not change rm_vacancy_board.

    rm_vacancy_board is listing completeness (asking rent, address, Tenant Turner).
    This outlook is how long a unit has been vacant, its current make-ready status,
    and which occupied units come free inside a window (default 60 days).

    GET /Units filters Property.IsActive,eq,true, plus PropertyID,eq,{id} when a
    property is passed. Embeds are IsVacant, CurrentOccupancyStatus,
    OccupancyStatusHistory, and UserDefinedValues. IsVacant is not filterable;
    vacancy is applied here. A unit with no boolean IsVacant is unclassified and
    is left out of both lists. days_vacant is today minus the latest
    OccupancyStatusHistory EndDate. Asking rent and list-for-lease are the same
    unit UDFs as the vacancy board (732 and 731).

    Make-ready status is GET /Units/UnitStatuses with UnitID,in,(...) for the
    vacant units only, embeds UnitStatusType. The current row has no ToDate, or
    a ToDate on or after today. CurrentUnitStatus.UnitStatusType is not used;
    that embed comes back empty. A 404 on the collection falls back to
    GET /Units/{id}/UnitStatuses for vacant units, capped. GET /MakeReadyPosts
    is joined when that list exists. A 404 there is skipped. A 403 is an error.

    coming_available is an occupied unit whose ExpectedMoveOutDate, otherwise
    occupancy EndDate, otherwise NoticeDate, falls on or before today plus
    within_days. Tenant names are GET /Tenants with TenantID,in,(...). Property
    names are GET /Properties. Dates are sorted here. No orderby is sent.
    """
    return vacancy_outlook(property_id=property_id, within_days=within_days, limit=limit)


@mcp.tool()
def rm_delinquency_summary(
    property_id: int | None = None,
    min_balance: float | None = None,
    include_past: bool = False,
    include_aging: bool = True,
    include_rent: bool = False,
    limit: int = 200,
) -> str:
    """Current tenants with a balance, grouped by property.

    One GET /Tenants. The filter is Status,eq,Current;Balance,gt,0;Property.IsActive,eq,true.
    property_id replaces the active-property clause with PropertyID,eq,{id}.
    min_balance raises the Balance,gt threshold. include_past drops the Status
    clause. Past tenants with a balance are a large list and will flag a cutoff
    if the download stops. Embeds are Balance, Leases, and OpenReceivables
    unless include_aging is false. include_rent also embeds RecurringCharges
    and reads unit charges the same way as the rent roll: no
    RecurringCharges.ChargeType, names joined from one GET /ChargeTypes.
    current_rent is RC plus RC8.

    The Balance filter only selects candidates. Each included tenant then gets
    GET /Tenants/{id}/Balance, the same true-balance read as rm_tenant_balance
    and the rent roll. meta.balance_requests counts those calls. Embed and
    endpoint amounts that disagree are in meta.balance_mismatches. A tenant the
    filter did not return can still be missed when that field disagrees with
    the endpoint; meta.selection_note says so. Aging buckets are 0-30, 31-60,
    61-90, and 90+, from OpenReceivables TransactionDate, because those rows
    have no due date. A 403 on the tenant list, a balance read, receivables, or
    charge types is an error. There is no fallback and no OpenBalance call.
    """
    return delinquency_summary(
        property_id=property_id,
        min_balance=min_balance,
        include_past=include_past,
        include_aging=include_aging,
        include_rent=include_rent,
        limit=limit,
    )


@mcp.tool()
def rm_renewal_pipeline(
    property_id: int | None = None,
    within_days: int = 90,
    limit: int = 200,
) -> str:
    """Renewal pipeline for leases whose term ends within N days (default 90).

    This does not replace rm_leases_expiring. It uses that tool's lease read,
    window, renewal_status, and current_rent (RC plus RC8) and adds counts by
    status and property, a notice_given flag, increase-offer status, and a stage.

    notice_given is true when the lease or the unit CurrentOccupancyStatus has
    NoticeDate or ExpectedMoveOutDate, or when MoveOutDate is after today.
    A month-to-month lease and a lease whose term ends after the window are
    included when that move-out falls in the window. A move-out dated today or
    earlier has ended and is not in this list. Placeholder dates (blank,
    0001-01-01, 1900-01-01) are not a move-out.
    Unit occupancy is one GET /Units with
    embeds CurrentOccupancyStatus, filtered by PropertyID or Property.IsActive.

    stage is the first match: signed, renewal_on_file, offer_approved, offer_set,
    notice_given, no_renewal. The rule is in meta.stage_note. notice_given stays
    on the row even when the stage is a later renewal.

    Increase offers are not read with LeaseRenewals.LeaseRenewalIncreaseOffer on
    /Leases. That nested embed returns 404. Offers are GET /LeaseRenewals with
    ParentLeaseID,in,(...) and embeds LeaseRenewalIncreaseOffer, 50 lease ids at
    a time. A 404 on that batch falls back to
    GET /LeaseRenewals/{id}/LeaseRenewalIncreaseOffer for the next term, then
    the current term, where 404 means no offer. A 403 is an error.
    """
    return renewal_pipeline(property_id=property_id, within_days=within_days, limit=limit)


@mcp.tool()
def rm_list_appointments(
    date_from: str | None = None,
    date_to: str | None = None,
    user_id: int | None = None,
    property_id: int | None = None,
    prospect_id: int | None = None,
    tenant_id: int | None = None,
    limit: int = 50,
) -> str:
    """Appointments in a date window, for one staff member's day or a short range.

    GET /Appointments embeds AppointmentUsers, Tenant, Prospect. No server
    filter and no orderby: StartDate, assigned user, property, prospect, and
    tenant are applied here. The default window is today. The span is capped
    at 62 days. Property comes from the linked tenant or prospect. Assigned
    staff are AppointmentUsers, not the user who created the row. Recurring
    series are not expanded; a row is included when its StartDate is in the
    window. Pass user_id from rm_list_users.
    """
    return list_appointments(
        date_from=date_from,
        date_to=date_to,
        user_id=user_id,
        property_id=property_id,
        prospect_id=prospect_id,
        tenant_id=tenant_id,
        limit=limit,
    )


@mcp.tool()
def rm_open_tasks(
    user_id: int | None = None,
    prospect_id: int | None = None,
    tenant_id: int | None = None,
    due_from: str | None = None,
    due_to: str | None = None,
    overdue_only: bool = False,
    include_closed: bool = False,
    limit: int = 50,
) -> str:
    """Open tasks, optionally for one user, a due window, or overdue only.

    With user_id, GET /Users/{id}/Tasks. Otherwise GET /Tasks. Embeds are
    TaskUsers, Tenant, Prospect. Closed (IsClosed or CloseDate), due date,
    overdue, prospect, and tenant are applied here. No orderby. Overdue means
    an open task whose due date is before today. Pass user_id from rm_list_users.
    """
    return open_tasks(
        user_id=user_id,
        prospect_id=prospect_id,
        tenant_id=tenant_id,
        due_from=due_from,
        due_to=due_to,
        overdue_only=overdue_only,
        include_closed=include_closed,
        limit=limit,
    )


@mcp.tool()
def rm_staff_agenda(
    user_id: int,
    on_date: str | None = None,
    include_overdue_tasks: bool = True,
    include_undated_tasks: bool = True,
    limit: int = 50,
) -> str:
    """What is on one staff member's plate for a date (default today).

    Appointments: GET /Appointments, kept when StartDate is that date and
    AppointmentUsers includes user_id. Tasks: GET /Users/{id}/Tasks, open items
    due that date, plus overdue and undated when those flags are on (both
    default true). Two GETs, no login when a token is cached. user_id comes
    from rm_list_users. Recurring appointments are not expanded.
    """
    return staff_agenda(
        user_id=user_id,
        on_date=on_date,
        include_overdue_tasks=include_overdue_tasks,
        include_undated_tasks=include_undated_tasks,
        limit=limit,
    )


@mcp.tool()
def rm_list_users(query: str | None = None, active_only: bool = True, limit: int = 50) -> str:
    """Staff directory so other tools can be called with a user id.

    GET /Users. No server filter. active_only (default) drops IsActive false
    and keeps a row when IsActive is missing. query matches name, username, or
    email in Python. Password and partner token fields are not returned.
    """
    return list_users(query=query, active_only=active_only, limit=limit)


@mcp.tool()
def rm_list_reports(query: str | None = None, kind: str = "all", limit: int = 100) -> str:
    """List reports and memorized reports (name, id, category).

    GET /Reports embeds ReportCategory, and GET /MemorizedReports embeds Report
    and Report.ReportCategory. kind is all (default), report, or memorized.
    query matches name, description, or category in Python. limit is per kind.
    No filters and no orderby. Report batches are not included.
    """
    return list_reports(query=query, kind=kind, limit=limit)


@mcp.tool()
def rm_report_parameters(report_id: int | None = None, memorized_report_id: int | None = None) -> str:
    """Parameters for one report or one memorized report.

    A standard report uses GET /Reports/{id}/ReportParameters (not the deprecated
    /Parameters path). A memorized report uses GET /MemorizedReports/{id}/RunParameters
    plus GET .../MemorizedReportSavedReportParameterValues. Pass the parameter
    field back to rm_run_report. Hidden parameters are included and marked.
    """
    return report_parameters(report_id=report_id, memorized_report_id=memorized_report_id)


@mcp.tool()
def rm_run_report(
    report_id: int | None = None,
    memorized_report_id: int | None = None,
    parameters_json: str = "",
    output: str = "",
) -> str:
    """Run one report or memorized report with GET only.

    GET /Reports/{id}/RunReport or GET /MemorizedReports/{id}/RunReport.
    parameters_json is an object of parameter name to value, or a list of
    {parameter, value}. Names come from rm_report_parameters. They are sent as
    parameters[n].Parameter and parameters[n].Value. output defaults to omit,
    which sends no getOptions. csv, excel, html, text, and pdf send the usual
    Return*Url getOption; those enum names are not in the crawled help sample.
    JSON and text are returned up to a cap. A PDF or spreadsheet is summarized
    (type and size) and the file body is left out. A same-host DownloadFile
    link is followed with one more GET. This tool never POSTs.
    """
    return run_report(
        report_id=report_id,
        memorized_report_id=memorized_report_id,
        parameters_json=parameters_json,
        output=output,
    )


def main() -> None:
    from .remote import STDIO, get_transport, run_http

    transport = get_transport()
    if transport == STDIO:
        mcp.run(transport="stdio")
        return
    run_http(mcp)


if __name__ == "__main__":
    main()
