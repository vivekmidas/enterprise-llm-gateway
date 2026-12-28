# User Guide: Connecting Authenticated Users & Clients to Gateway MCP

Expose your tenant's shared tools and read-only resources over the Model Context Protocol (MCP) using a single Streamable HTTP endpoint.

## 1. Prerequisites

1. **Tenant Tools Enabled & Shared**
   - In **Studio → Tools**, open the Tier-2 tool you want to share and enable **Expose via MCP** (`is_mcp_exposed = true`, `is_enabled = true`).
   - Only enabled, MCP-exposed tools belonging to your tenant are returned.
2. **API Key or User JWT**
   - Create a tenant-scoped API key (`gw_live_...`) under **Admin → API Keys**, **or** use a logged-in user JWT.
   - The caller must hold `studio:hub:mcp_call` (or `system_admin`).

> Tenant isolation is derived automatically from the `Authorization: Bearer` token. Clients cannot spoof another tenant's tools.

## 2. View Connection Details in Studio

1. Open **Studio → MCP** (`/studio/mcp`).
2. In the **Gateway Streamable HTTP Endpoint** banner at the top:
   - Click **Copy URL** to copy `POST <BACKEND_URL>/api/mcp`.
   - Click **Connection details** to expand:
     - **MCP Client Config (JSON)** (Claude Desktop / Cursor / compatible clients)
     - **`curl` command** to verify `tools/list`
     - Live list of currently exposed tools and resource counts

You can also fetch the same payload programmatically:

```bash
curl -H "Authorization: Bearer gw_live_<YOUR_API_KEY>" \
  "http://localhost:8000/api/mcp/details"
```

## 3. Configure an MCP Client

Paste the snippet from **Studio → MCP → Connection details** into your client config and replace `gw_live_<YOUR_API_KEY>`:

```json
{
  "mcpServers": {
    "enterprise-llm-gateway": {
      "type": "http",
      "url": "http://localhost:8000/api/mcp",
      "headers": {
        "Authorization": "Bearer gw_live_<YOUR_API_KEY>"
      }
    }
  }
}
```

## 4. Verify with `curl`

### List Exposed Tools (`tools/list`)
```bash
curl -X POST "http://localhost:8000/api/mcp" \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer gw_live_<YOUR_API_KEY>" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'
```

### Call a Tool (`tools/call`)
```bash
curl -X POST "http://localhost:8000/api/mcp" \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer gw_live_<YOUR_API_KEY>" \
  -d '{
    "jsonrpc":"2.0",
    "id":2,
    "method":"tools/call",
    "params":{"name":"<tool_slug>","arguments":{"key":"value"}}
  }'
```

### List Read-Only Context Resources (`resources/list`)
```bash
curl -X POST "http://localhost:8000/api/mcp" \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer gw_live_<YOUR_API_KEY>" \
  -d '{"jsonrpc":"2.0","id":3,"method":"resources/list","params":{}}'
```

## 5. Troubleshooting

| Response | Cause | Fix |
| :--- | :--- | :--- |
| `401 Unauthorized` | Missing/expired JWT or invalid `gw_live_` key | Verify `Authorization: Bearer ...` header |
| `403 Forbidden` | Caller lacks `studio:hub:mcp_call` or requested another tenant's `customer_id` | Grant `studio:hub:mcp_call` to the role; omit `customer_id` for tenant callers |
| Empty `tools: []` | No tools marked `is_mcp_exposed=true` and `is_enabled=true` | Enable **Expose via MCP** on the tool in Studio |
| `isError: true` in `tools/call` | Tool execution or HITL policy rejected/paused the call | Inspect error message or **Studio → Approvals** |
