# rm-mcp

Rent Manager MCP server for Kline Properties agents.

## Status
**Phase A + B + unlocks + uploads + batch-2 reads** (2026-11-04).
- Phase A: read tools live; compound boards/joins in Python
- Phase B: guarded write tools hardened + live-verified on Lucy (`dry_run=true` default; `approved_by` for live)
- Unlocks: WO update via collection POST upsert; Tenant/Unit/Property history via `/HistoryNotes`
Registered in OpenClaw as `rent-manager`.

## Design rules
- **Lazy auth** + shared on-disk token cache (Rent Manager allows 10 simultaneous logins; a cached token is reused until Rent Manager rejects it; no local login cap, only a 60 s pause after RM says its limit is reached)
- **Coarse RM filters + Python join/filter/sort** (avoid clever fragile RM query syntax)
- **Normalize** all outputs to stable DTOs
- Account supports guarded writes (create WO/task, update WO via upsert, UDF, history notes). Some methods still 405 (PATCH/PUT WO, entity `/History` POST).

## Tools

### Auth / meta
- `rm_auth_status` — cached token state (does not log in)
- `rm_describe_resource` — local catalog resource notes
- `rm_whoami_capabilities` — probe which read endpoints respond (cached token only; does not log in)
- `rm_list_udfs` — UDF field definitions (Python-filtered)
- `rm_list_notes` — `/Notes` (warning: tiny global set, not full history)

### Properties / units / occupancy
- `rm_find_property` — name search
- `rm_get_property` — by PropertyID
- `rm_find_unit` — name/property/unit_id lookup
- `rm_unit_detail` — one unit + UDFs + address
- `rm_unit_udfs` — unit UDF pack (731/732/710 + all)
- `rm_list_for_lease` — UDF 731=Yes units
- `rm_occupancy` — occupied/vacant summary
- `rm_vacancy_board` — vacant + list-for-lease board with completeness flags
- `rm_vacancy_outlook` — days vacant, current make-ready status, and occupied units coming available within N days (default 60). Does not change `rm_vacancy_board`

### Tenants / leases
- `rm_current_tenants` — current tenants for a property
- `rm_find_tenant` — name/email/phone/status/property
- `rm_tenant_detail` — tenant + contacts + leases
- `rm_lease_detail` — one lease
- `rm_list_leases` — filtered lease list (active_only in Python)

### Leasing / prospects
- `rm_list_prospects` — prospects by property/name

### Maintenance
- `rm_list_work_orders` — ServiceManagerIssues (open_only, embeds + Python filters)
- `rm_work_order_detail` — one WO
- `rm_update_work_order` — update existing WO via collection POST upsert (**dry_run default**)
- `rm_link_work_order` — link unit/property/tenant onto existing WO (**dry_run default**; append)
- `rm_list_vendors` — vendor directory

### Money (read-only)
- `rm_list_open_charges` — IsFullyAllocated=false (AccountID=TenantID)
- `rm_tenant_balance` — balance from GET /Tenants/{id}/Balance (a plain number; includes prepayments and credits); open-charge lines from OpenReceivables
- `rm_tenant_open_receivables` — GET /Tenants/{id}/OpenReceivables only. Line `balance` is AmountDue. Does not replace `rm_tenant_balance`
- `rm_list_recurring_charges` — GET /Tenants/{id}/RecurringCharges or GET /Units/{id}/RecurringCharges (`embeds=ChargeType`). `current_only` uses the FromDate/ToDate window. `rent_class` is an exact match on charge type Name
- `rm_rent_roll` — one property: each unit, current tenant, rent buckets, and balance. Units and tenants are one collection read each, filtered by PropertyID only (`embeds=RecurringCharges`; tenants also `embeds=Leases`). `RecurringCharges.ChargeType` is not a tenant or unit embed. When a charge has `ChargeTypeID` and no name, one GET `/ChargeTypes` is joined on that id. Current status is applied in Python. Each row reports base rent (RC tenant portion + RC8 subsidy), surcharges (RAC, RWD), concessions (RCI), other recurring charges, and the total. Balance is one GET /Tenants/{id}/Balance per occupied tenant in the result (plain number). Set `include_balances=false` to skip those calls. Charge codes live in `RENT_CHARGE_CODES` at the top of `normalize.py`
- `rm_delinquency_summary` — current tenants with a balance, grouped by property. One GET /Tenants (`Status,eq,Current;Balance,gt,0`, plus active properties, or one `PropertyID`). Each candidate is confirmed with GET /Tenants/{id}/Balance. Aging buckets use OpenReceivables `TransactionDate` (those rows have no due date). `include_rent` adds current rent, RC + RC8, from the same charge-type join as the rent roll. `include_past` drops the Current status filter. A 403 is an error
- `rm_list_payments` — recent payments for tenant

### People / owners / contact history (read-only)
- `rm_search_people` — plain-text QuickSearch across tenants, prospects, owners, vendors, and contacts (`searchText`). `kinds` defaults to all. One GET per kind. Compact hits: kind, id, name, phone, email, status when the payload has them
- `rm_find_owner` — list owners, or find by name / owner id / status. GET /Owners `embeds=PhoneNumbers`
- `rm_owner_detail` — one owner with Ownerships, Addresses, PhoneNumbers, and GET /Owners/{id}/Balance (plain number)
- `rm_property_owners` — GET /Properties/{id}/CurrentOwners and GET /Properties/{id}/PrimaryOwner
- `rm_contact_history` — HistoryNotes, HistoryCalls, HistoryEmails, and HistoryVisits for a tenant, prospect, or owner. Pages are downloaded and sorted newest-first in Python (no `orderby`). Optional `types` filter. `rm_list_history` is unchanged and still reads the combined /History feed

### Prospects, renewals, agenda, reports (read-only)
- `rm_search_prospects` — GET /Prospects embeds `LeadSource,CurrentProspectStage,Contacts,PrimaryContact`. Server filter is only `PropertyID,eq,{id}` when a property is passed. Stage, status, lead source, name, and a created or first-contact date window are applied in Python. `rm_list_prospects` is unchanged
- `rm_prospect_detail` — one prospect: contacts, addresses, interested units, stage history, lost reason. GET /Prospects?filters=ProspectID,eq,{id}, then GET /Prospects/{id}/ProspectStageHistory and GET /Prospects/{id}/InterestedRentals
- `rm_prospect_lookups` — GET /ProspectStages, GET /ProspectLostReasons, GET /LeadSources. No filters. `active_only` drops explicit inactive rows
- `rm_leases_expiring` — leases whose term ends within N days (default 90), plus still-occupied leases whose move-out falls in that window (month-to-month, or a later term with notice). GET /Leases embeds `LeaseRenewals,ActiveLeaseRenewal,Tenant,Unit`. Term filter: `ActiveLeaseRenewal.EndDate,ge,{today};ActiveLeaseRenewal.EndDate,le,{today+N}`. Move-out filters: `MoveOutDate` and `ExpectedMoveOutDate` over the same dates. Same LeaseID once. Plus `PropertyID,eq,{id}` when a property is passed. A rejected term filter falls back to an unfiltered read and still flags a cutoff. Blank and pre-1901 move-out dates are ignored. `open_ended` is null unless that unfiltered read finished; `open_ended_note` says it was not counted. Lease end is the EndDate of the renewal in effect today, not ExpectedMoveOutDate. `renewal_status` is `no_renewal`, `signed`, or `renewal_on_file`. `current_rent` is RC + RC8. With a property, charges are one tenant collection and one unit collection (`embeds=RecurringCharges`, not `RecurringCharges.ChargeType`); names come from GET `/ChargeTypes`. Without a property, charges are read for the included leases with `embeds=ChargeType`.
- `rm_renewal_pipeline` — the same expiring-lease window, renewal status, and RC + RC8 rent as `rm_leases_expiring`, plus counts by status and property, a `notice_given` flag, and a stage (`signed`, `renewal_on_file`, `offer_approved`, `offer_set`, `notice_given`, `no_renewal`). Increase offers are GET /LeaseRenewals `ParentLeaseID,in,(...)` with `embeds=LeaseRenewalIncreaseOffer`. The nested `LeaseRenewals.LeaseRenewalIncreaseOffer` embed on /Leases is not used (404). A 404 on the batch falls back to one GET per renewal. Does not replace `rm_leases_expiring`
- `rm_lease_renewal_detail` — one lease or one tenant. GET /Leases with a single LeaseID or TenantID filter, then GET /LeaseRenewals/{id}/LeaseRenewalIncreaseOffer per term (404 means no offer). `offer_status` is inferred from ApprovalDate
- `rm_list_appointments` — GET /Appointments embeds `AppointmentUsers,Tenant,Prospect`. No server filter. Default window is today, capped at 62 days. Assigned staff are AppointmentUsers. Recurring series are not expanded
- `rm_open_tasks` — GET /Tasks, or GET /Users/{id}/Tasks when a user is passed. Embeds `TaskUsers,Tenant,Prospect`. Closed, due date, and overdue are applied in Python
- `rm_staff_agenda` — one user's appointments and open tasks for a date (default today), including overdue and undated tasks unless turned off. Uses the two reads above
- `rm_list_users` — GET /Users. Name search in Python. Password and partner token fields are not returned
- `rm_list_reports` — GET /Reports embeds `ReportCategory`, and GET /MemorizedReports embeds `Report,Report.ReportCategory`. Name, id, category. Report batches are not included
- `rm_report_parameters` — GET /Reports/{id}/ReportParameters, or GET /MemorizedReports/{id}/RunParameters plus saved parameter values. `parameter` is what to pass back to the runner
- `rm_run_report` — GET /Reports/{id}/RunReport or GET /MemorizedReports/{id}/RunReport only. Parameters go in the query string. Default sends no getOptions. `output` of csv, excel, html, text, or pdf sends the usual Return*Url option (those enum names are not in the crawled help sample). JSON and text are capped. A PDF or spreadsheet is summarized and the file body is left out. A same-host DownloadFile link is followed with one more GET


### Phase B — guarded writes / history
- `rm_write_matrix_status` — live capability matrix
- `rm_list_history` — history for Tenant/Unit/Property/ServiceManagerIssue (read)
- `rm_add_note` — WO history, entity HistoryNotes, or bare Notes (**dry_run default**)
- `rm_update_unit_udf` — UDF 710/731/732 (**dry_run default**; Yes/No normalized)
- `rm_create_work_order` — create SM issue (**dry_run default**)
- `rm_update_work_order` — update existing WO (**dry_run default**; collection POST upsert)
- `rm_link_work_order` — link unit/property/tenant onto existing WO (**dry_run default**; append)
- `rm_create_task` — create Task via **Subject** (**dry_run default**)
- `rm_upload_unit_image` — unit gallery `UploadImage` multipart (**dry_run default**; **LIVE OK 2026-09-21**)
- `rm_upload_history_attachment` — `HistoryNotes/{id}/UploadAttachment` multipart (**dry_run default**; **LIVE OK 2026-09-21**)
- `rm_attach_work_order_photo` — WO note + history attachment two-step (**dry_run default**; **LIVE OK 2026-09-21**)

Write contract:
- `dry_run=true` by default
- live requires `approved_by` **and** `requested_by` (who asked for the change). Any member of the KP Slack channel may approve; the server records the names, it cannot check Slack membership. Missing `requested_by` on a live write is `requester_required` and nothing is sent
- allowlisted UDF field IDs only (710, 731, 732). Other field ids are rejected and nothing is posted
- no deletes, no unlink
- **NEVER closes a work order / service ticket / service issue.** Only a human closes one, after billing: work orders are processed into bills, so a ticket closed early can leave work unbilled. `rm_mcp/close_guard.py` enforces this in two places, `policy_block_reason` (every write plan, dry runs too) and `RMClient.request` (every non-GET request, so code that skips `guarded_write` is still stopped). It refuses: any JSON key, query option, or path segment containing `clos` in any case (`IsClosed`, `CloseDate`, `CloseUserID`, `AssignedCloseDate`, `.../Close`, `saveOptions=...Close...`); any `ServiceManagerIssues` write other than `POST /ServiceManagerIssues` with allowlisted fields and `POST /ServiceManagerIssues/{id}/History|HistoryNotes|LinkUnits|LinkProperties|LinkTenants`; any `ServiceManagerProjects` write; and, in `rm_update_work_order`, a `status_id` whose name contains complete/closed/cancel/void (only a human moves a WO to completed or closed) or is post-billing (`resolved` as a whole word, or `profit`, e.g. `Resolved/Profit`; `Unresolved` is allowed) ( `Ready to Bill` is allowed; self-approval is allowed) (an unknown status, or a failed status lookup, is refused too). The refusal text gives the billing reason
- every attempt is on the audit line with `ts` (epoch) and `ts_iso` (UTC), `tool`, `target_ids`, `requested_by`, `approved_by`, `idempotency_key` (explicit, or the logged fallback), the request plan, and the result (`pending` before the send, then `sent` per step and `committed` / `partial` / `failed`; refusals as `rejected_policy`, `rejected_missing_approval`, `rejected_missing_requester`)
- live writes also put `Via Lucy: requested by X, approved by Y` on the Rent Manager record: appended to the description of a new work order or task and to the text of a note; added as one extra history note on the work order for `rm_update_work_order` / `rm_link_work_order`, and on the unit for `rm_update_unit_udf`. Financial and file tools (stdio only; `rm_create_charge` is also remote) rely on the audit log. `RM_ATTRIBUTION_NOTES=0` turns this off; `RM_ATTRIBUTION_AGENT` changes the name (default `Lucy`)
- audit log defaults to `~/.local/share/rm-mcp/write_audit.jsonl`. The directory is created on the first write. A directory this process creates is mode `0700`; the log file is mode `0600`. An existing directory is left alone. Override the file with `RM_WRITE_AUDIT_LOG` (absolute path; `~` is expanded). This replaces `/tmp/rm_mcp_write_audit.jsonl`, which is not read and not migrated — a reboot already drops that file, and keys that existed only there are not enforced after an upgrade
- a live write is refused when the audit line cannot be persisted **before** the request is sent (`audit_log_failed`, nothing posted). An unaudited live write is worse than a refused one. If Rent Manager accepts the call and the follow-up audit append fails, the response is `audit_log_failed` and includes what was sent; do not retry that call
- secret-named fields (`password`, `token`, `authorization`, and similar) are stored as `[redacted]`. `RM_PASSWORD` / `RM_PARTNER_TOKEN` / `RM_API_TOKEN` values are stripped if they appear in a line. Note text is the write itself and is kept — do not put passwords in notes
- explicit `idempotency_key` is enforced for live writes and survives process restarts, because the MCP process is recycled per chat and on gateway restart. The durable audit log is the store. A second live call with the same key, after a successful or partial send of the same request, returns the prior result (`idempotent_replay: true`) and does not POST again. A different request under the same key is `idempotency_conflict` and is not sent. A `pending` line with no final outcome (process died after the attempt was recorded) is `idempotency_uncertain`: nothing is sent again until someone confirms Rent Manager and uses a new key. A failed attempt that recorded `failed` (nothing left in flight) can be retried with the same key. Dry runs and missing-`approved_by` rejections do not consume keys
- a create called with no key does **not** get a new natural-key duplicate check. Fallback keys are still written on the audit line for tracing, but they are not enforced: they are built with `hash()`, which changes when the process restarts, and a second work order or note with the same text is often intentional. Vendor bills, credit card charges, and checks keep the existing Rent Manager lookup (account + reference + date) when a reference is supplied
- known-good payloads only (Notes need `Name`; Tasks need `Subject`)
- Tenant/Unit/Property `/History` POST is 405 → use `/HistoryNotes`
- WO `PATCH`/`PUT` is 405 → update via `POST /ServiceManagerIssues` with `ServiceManagerIssueID` (merged snapshot)

Live-verified on Lucy: WO create/update/link, unit UDF, WO history notes, Tenant/Unit/Property HistoryNotes, Notes/Items, Tasks.

## Catalog
```
rm_mcp/catalog/
  resources.json      # known paths/embeds/notes
  filters.md          # allowlisted filters
  write_matrix.json   # live write capability matrix
```

## Remote mode (Streamable HTTP)
stdio is the default and unchanged. `RM_MCP_TRANSPORT=streamable-http` serves stateless JSON Streamable HTTP on `127.0.0.1:8790/mcp`, behind a Cloudflare Access JWT check, with `GET /healthz`. Financial and local-file tools are withheld, and each tool call has an 85 s deadline. See [docs/remote-deploy.md](docs/remote-deploy.md).

## Run manually
```bash
cd ~/.openclaw/workspace/rm-mcp
.venv/bin/python -m rm_mcp.server
```

## OpenClaw registration
```bash
openclaw mcp add rent-manager \
  --command /home/skline/.openclaw/workspace/rm-mcp/.venv/bin/python \
  --arg -m --arg rm_mcp.server \
  --cwd /home/skline/.openclaw/workspace/rm-mcp \
  --no-probe
openclaw mcp doctor rent-manager --probe
```

## Credentials
In order:
1. `RM_API_BASE`, `RM_USERNAME`, `RM_PASSWORD` env
2. `~/.openclaw/workspace/config/rentmanager.json`
3. `~/.rentmanager-credentials`

Token cache: `/tmp/rm_mcp_token.json` (reused until Rent Manager rejects it; no client-side expiry)

Write audit log: `~/.local/share/rm-mcp/write_audit.jsonl`, or `RM_WRITE_AUDIT_LOG`. The directory is created on the first write. The old `/tmp/rm_mcp_write_audit.jsonl` file is not read.

## Important RM quirks encoded here
- Auth body uses `UserName`
- Header is `x-rm12api-apitoken`
- Lazy auth + shared token cache
- Use `embeds=`, never `$expand=`
- Do **not** pass `fields=` with embeds
- Never use `/Units/search` for filtered unit queries
- UDF 731 List for Lease, 732 Asking Rent, 710 Tenant Turner
- Active leases = no `MoveOutDate` and no `DepartureDate`
- Tenant charges/payments use `AccountID = TenantID`
- Open charges often omit `AmountAllocated` — treated as unallocated (full balance)
- Work orders: use embeds `Status,Units,Properties,Tenants,Vendor` (bare PropertyID often null)
- Notes endpoint is not a full history API on this account (global note list)
- Notes/Items POST requires `Name`
- Tasks POST requires `Subject` (not Title)
- Tenant/Unit/Property `.../History` POST returns 405; use `.../HistoryNotes`
- WO `PATCH`/`PUT /ServiceManagerIssues/{id}` returns 405; update via collection POST upsert
- WO upsert mutable fields: Title, Description, Resolution, CustomerDescription, NoteText, StatusID, AssignedToUserID
- WO close/`IsClosed` still unproven (API demands CloseDate; field name not yet confirmed)
- WO entity link: `POST .../LinkUnits|LinkProperties|LinkTenants` with raw int array (append-only)
- WO entity unlink: Help mentions Unlink* but routes 404 on this account
- File uploads are multipart (not JSON); client uses requests files= boundary
- Unit images: `POST /Units/{id}/UploadImage` with Payload MetaTag + file field
- WO photos: history note first, then `POST /HistoryNotes/{HistoryID}/UploadAttachment`
- Prospect search, expiring leases, appointments, tasks, and reports (2026-11-04, not live-probed): one id filter at most, then Python. LeaseRenewal has no Status field; `renewal_status` means a later term (`no_renewal`, `signed`, `renewal_on_file`). RunReport is GET only and may return a file or a DownloadFile URL. `current_rent` on expiring leases is RC + RC8. Do not embed `RecurringCharges.ChargeType` on `/Tenants` or `/Units` (404 KeyNotFoundException). Join names from GET `/ChargeTypes`
- Vacancy outlook, delinquency, and the renewal pipeline (2026-11-10): read-only GETs only. `IsVacant` is not filterable; days vacant is today minus the latest `OccupancyStatusHistory` EndDate. Make-ready status is GET `/Units/UnitStatuses` (`UnitID,in`) with `UnitStatusType`, not `CurrentUnitStatus.UnitStatusType` (that embed comes back empty). Delinquency candidates use `Status,eq,Current;Balance,gt,0` on `/Tenants`, then each balance is confirmed with GET `/Tenants/{id}/Balance`. Aging uses `TransactionDate` because open receivables have no due date. Do not embed `LeaseRenewals.LeaseRenewalIncreaseOffer` on `/Leases` (404 KeyNotFoundException); GET `/LeaseRenewals?filters=ParentLeaseID,in,(...)&embeds=LeaseRenewalIncreaseOffer` instead. Do not trust `orderby`
- Credit card charges (2026-10-29, not live-verified): `rm_list_credit_cards`, `rm_get_credit_card_transaction`, `rm_create_credit_card_transaction`, `rm_attach_credit_card_file`, `rm_update_credit_card_transaction`. Multipart text part is lowercase `body`. Header Amount is omitted. Not a vendor bill. Not a rent receipt. Dry-run default.
- Tenant ledger charges (2026-12-14, not live-verified): `rm_list_charge_types` (read; code or text -> ChargeTypeID, description, GL account id/number/name) and `rm_create_charge` (adds one or up to 50 NEW positive charges to one tenant's ledger via POST /Tenants/{TenantID}/Charges; the tenant in the URL is the parent entity RM requires. A bare POST /Charges failed live on 2026-12-14 with HTTP 500 "Either account type or parent entity or both must be set". The switch post_route="charges_account_type" sends POST /Charges with AccountType Customer instead; it is not live-verified). Dry run is the default and returns `data.preview` with every line, its GL account, and the total. Live needs `requested_by` and `approved_by` (self-approval allowed), is audited like the other writes, and puts `Via Lucy: requested by X, approved by Y` at the end of each line's Comment (255 characters, `RM_ATTRIBUTION_NOTES=0` turns it off). `charge_guard.py` allows exactly two charge write shapes (POST /Tenants/{id}/Charges with every line's AccountID equal to {id}, or POST /Charges with AccountType Customer on every line; array of new lines, amount above 0, no saveOptions, no ID fields) and refuses every other write that touches a charges path, in the plan check and in `RMClient.request`. No delete, void, reverse, credit or edit. Needs the RM user's Receivables > Charges Add privilege. Call patterns: `GET /ChargeTypes?fields=ChargeTypeID,Name,Description,GLAccountID,DefaultAmount,IsProrated,IsCam,IsActive,GLAccount&embeds=GLAccount` (RM returned only ChargeTypeID, Name and Description when fields was left out; fallbacks, in order: `/GLAccounts` joined on GLAccountID, `GET /ChargeTypes/{id}` for rows with no GLAccountID, and for `expected_gl_account` a filter proof `GET /GLAccounts?filters=Reference,eq,N` + `GET /ChargeTypes?filters=ChargeTypeID,eq,ID;GLAccountID,eq,GLID`; then fields-only and bare calls if RM rejects the fields call. Permission errors are never worked around), `GET /Tenants?embeds=Leases`, `GET /Leases`, `GET /Units`, `GET /Charges?filters=AccountID,eq,N;ChargeTypeID,eq,M` for the duplicate check, then one `POST /Tenants/{TenantID}/Charges` for the whole batch (`one_request_per_line=true` if RM rejects an array). Both charge tools are available in remote mode (Steve approved exposing `rm_create_charge` remotely on 2026-12-14; the other money tools stay withheld).
- Paid bank receipts (2026-10-29, not live-verified): a check on `/Checks`, not a rent receipt. `rm_list_banks`, `rm_get_check`, `rm_create_check`, `rm_attach_check_file`, `rm_update_check`. Multipart text part is lowercase `body`. File part name matches MetaTag (`File1`). `embeds=FileAttachments` or the scan is dropped. Header Amount omitted. Non-default bank needs `saveOptions=IgnorePropDefaultBankWarning,true`. Dry-run default.
- Upload tools implemented 2026-09-16 from RM support Postman — WO photo path **LIVE OK**; unit UploadImage **LIVE OK 2026-09-21**

## Layout
```
rm-mcp/
  pyproject.toml
  README.md
  rm_mcp/
    client.py
    normalize.py
    server.py
    ops_reads.py
    portfolio_reads.py
    catalog/
```

## Next
0. Reload MCP + **live-verify** `rm_attach_work_order_photo` on a throwaway WO, then unit UploadImage
1. Reload OpenClaw MCP `rent-manager` so agents see `rm_update_work_order` + HistoryNotes path
2. Prefer dry-run drafts in agents; live only with explicit `approved_by`
3. Keep money/lease/delete mutations denied
4. **Do NOT** build WO close tooling for agents (Steve 2026-09-21: WOs billable; premature close costs money). Optional only: unit-property-tenant link-on-update
5. Optional: agent v1 Ops Copilot + Leasing on expanded reads + guarded writes
