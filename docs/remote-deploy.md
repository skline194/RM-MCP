# Remote deploy (Streamable HTTP behind Cloudflare Access)

Review notes for a later deploy. Nothing here has been deployed. stdio stays the default, so Lucy's existing install is unaffected until someone sets `RM_MCP_TRANSPORT`.

## Shape
```
Grok Bot connector --HTTPS + CF-Access-Client-Id/Secret--> Cloudflare Access (Service Auth)
  --> Cloudflare Tunnel --> cloudflared on VPS --> http://127.0.0.1:8790/mcp (rm-mcp)
```
- Transport: Streamable HTTP, **stateless**, **JSON responses**, at `/mcp`. There's no session id and no long-lived SSE stream, so restarts and Cloudflare's 100 s idle cut-off are harmless. Legacy SSE is not offered.
- `GET /healthz` returns `{"ok":true,...}` with no token. It makes no Rent Manager call and reveals nothing. Access still guards it publicly.
- Every other request needs a valid `Cf-Access-Jwt-Assertion`. The server checks it against the team's JWKS (`https://<team>.cloudflareaccess.com/cdn-cgi/access/certs`, cached 1 h; an unknown `kid` triggers at most one refetch per 30 s), RS256 only, issuer = team URL, `aud` = the app's AUD tag, and `exp`/`iat` required. A missing or invalid token gets **401**, never a redirect.

## Environment
| Var | Default | Notes |
|---|---|---|
| `RM_MCP_TRANSPORT` | `stdio` | `streamable-http` (alias `http`) for remote mode |
| `RM_MCP_HOST` / `RM_MCP_PORT` | `127.0.0.1` / `8790` | Keep loopback; cloudflared connects locally |
| `RM_MCP_PUBLIC_HOSTS` | — | `rm-mcp.klinepm.com`. Required: DNS-rebinding protection rejects unknown `Host` headers with 421 |
| `CF_ACCESS_TEAM_DOMAIN` | — | `<team>`, `<team>.cloudflareaccess.com`, or the https URL. Required |
| `CF_ACCESS_AUD` | — | Access application AUD tag (comma list allowed). Required |
| `CF_ACCESS_ALLOWED_CLIENT_IDS` | — | Optional allow list of service-token Client IDs (JWT `common_name`) |
| `RM_MCP_TOOL_TIMEOUT_SECONDS` | `85` | Max 95 (Cloudflare cuts at 100 s idle) |
| `RM_MCP_MAX_BODY_BYTES` | `4194304` | Request size cap |
| `RM_MCP_DEV_AUTH_BYPASS` | — | `1` skips Access, **only** if the host is loopback and only for loopback clients. Tests and local dev only |
| `RM_TOKEN_CACHE` | `/tmp/rm_mcp_token.json` | Use `/var/lib/rm-mcp/token.json` on the VPS |
| `RM_WRITE_AUDIT_LOG` | `~/.local/share/rm-mcp/write_audit.jsonl` | Use `/var/lib/rm-mcp/write_audit.jsonl` |
| `RM_API_BASE`, `RM_USERNAME`, `RM_PASSWORD` | — | Via systemd `LoadCredential=` / a root-owned 0600 env file. Never in the repo |

The server refuses to start in remote mode without the Access settings, unless the dev bypass is on with a loopback bind.

## What remote mode exposes
- **Withheld entirely** (not registered): vendor bills/GL, credit-card transactions, checks/banks (16 tools), and the 4 tools that read a `file_path` on the server's disk (`rm_upload_unit_image`, `rm_upload_history_attachment`, `rm_attach_vendor_file`, `rm_attach_work_order_photo`). Otherwise a remote caller could upload any server file, credentials included, to RM. A content-upload variant is a follow-up.
- **Kept, with every guardrail unchanged:** reads, plus guarded writes (`rm_create_charge` since 2026-12-14, `rm_create_work_order`, `rm_update_work_order`, `rm_link_work_order`, `rm_create_task`, `rm_add_note`, `rm_update_unit_udf`). Guardrails: `dry_run=true` default, `approved_by` and `requested_by` for live, a hard block on closing any work order (`close_guard.py`), `Via Lucy: requested by X, approved by Y` written onto the RM record, explicit durable `idempotency_key`, and a write audit log written before the send. No delete tools exist.
- **Tool deadline:** a call over the timeout returns `ToolTimeout`. The worker may still finish. For writes, retry only with the **same** idempotency key.
- **One token cache:** one service process and one `RM_TOKEN_CACHE`. The existing flock means a login happens at most once across workers, and the login count (information only, beside the cache as `<cache>.logins.json`) never refuses a login. There is **no local login cap**: `RM_MAX_LOGINS_PER_DAY` is gone and ignored if still set, so remove it from `/etc/rm-mcp/env` on the VPS. Rent Manager allows 10 simultaneous logins. If RM says it reached that limit ("maximum number of times"), no process asks for another key for 60 s, then RM decides again.

## VPS sketch (for the deploy PR, not done)
- User `rmmcp`, venv in `/opt/rm-mcp`, state in `/var/lib/rm-mcp` (0700).
- systemd unit: `User=rmmcp`, `ExecStart=/opt/rm-mcp/.venv/bin/rm-mcp`, `Environment=RM_MCP_TRANSPORT=streamable-http`, `EnvironmentFile=/etc/rm-mcp/env` (0600 root), `ProtectSystem=strict`, `ProtectHome=yes`, `PrivateTmp=yes`, `NoNewPrivileges=yes`, `ReadWritePaths=/var/lib/rm-mcp`, `MemoryMax=512M`, `CPUQuota=50%`, `TasksMax=64`, `Restart=on-failure`.
- cloudflared: a dedicated tunnel, with ingress `rm-mcp.klinepm.com -> http://127.0.0.1:8790` and a 404 catch-all. It creates one proxied CNAME and touches no mail records.
- Access app on `rm-mcp.klinepm.com`: policy action **Service Auth** (not Allow), include = the service token, and `service_auth_401_redirect: true`.
- Connector headers: `CF-Access-Client-Id`, `CF-Access-Client-Secret`.

## Smoke test after deploy
```
curl -s https://rm-mcp.klinepm.com/healthz                    # 401 from Access (no headers)
curl -s -H "CF-Access-Client-Id: …" -H "CF-Access-Client-Secret: …" https://rm-mcp.klinepm.com/healthz   # 200
curl -s -X POST https://rm-mcp.klinepm.com/mcp -H "Accept: application/json, text/event-stream" \
  -H "Content-Type: application/json" -H "CF-Access-Client-Id: …" -H "CF-Access-Client-Secret: …" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'
```
Locally on the VPS, without a token, `curl -s http://127.0.0.1:8790/mcp` must be **401**.
