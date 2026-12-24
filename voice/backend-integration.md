# Demo managed delegation

The hosted MCP/API implementation and Terraform are local candidates, not a
deployed or live-validated service. Use demo data only. This demo is not
appropriate for real callers, emergencies, or production.

The store uses the `surecall` Table Storage partition. Switching to this
partition starts with no records; existing records in other partitions are
neither migrated nor deleted.

## Local Azurite storage

On WSL 2.9.3+ with `wslc.exe`, start the isolated, persistent emulator:

```sh
bash scripts/azurite_wsl.sh up
bash scripts/azurite_wsl.sh status
```

The `surecall-azurite-wsl` container uses volume `surecall_azurite-data` and
loopback ports 11000 (blob), 11001 (queue), and 11002 (table). These do not
overlap the Chameo emulator's default ports. `down` stops and removes only the
container, preserving the volume; `logs` shows recent logs. To restart an
existing stopped container, use `wslc.exe container start surecall-azurite-wsl`.
WSL mirrored networking is needed for the loopback endpoint to be reachable
from the WSL distribution. Use only demo data.

The backend creates the configured table if needed at startup, for both Azurite
and Azure Table Storage. Start Azurite before the backend; storage or
authorization failures stop startup.

To run the backend locally, set `TABLES_AUTH_MODE=azurite`,
`TABLES_ENDPOINT=http://127.0.0.1:11002/devstoreaccount1` and
`TABLES_NAME=SurecallDemo`. For local debugging only, also set
`AUTH_MODE=disabled`. Build the same-host operator page and start the backend:

```sh
npm ci --prefix src/web
npm run build --prefix src/web
PYTHONPATH=src uv run --locked uvicorn surecall_backend.api.app:app_from_environment \
  --factory --host 127.0.0.1 --port 8000 --no-access-log --no-proxy-headers
```

Open `http://127.0.0.1:8000/operator`. The page uses the local-only bypass;
it never disables the API's cloud authorization.

In this explicit local mode Application Insights and diagnostic settings are
optional; no traces are exported without an
Application Insights connection string. The Azure default remains
managed identity and retains its required telemetry settings. Azurite mode
accepts only a loopback development-storage endpoint. Disabled authentication
requires Azurite, is rejected in Azure Container Apps, and permits only
loopback requests without forwarding headers. Never expose it to a network or
put it behind a proxy; disable Uvicorn proxy-header processing as shown.

## Components and access

One Container App serves authenticated streamable HTTP MCP at `/mcp` and an
operator API under `/api/`. Both use Entra bearer tokens: MCP requires the
assigned `Surecall.Mcp` application role and the configured Foundry project
managed identity; the operator API requires the `Surecall.Operator` user role
and delegated `Operator.Access` scope. Neither identity identifies a phone
call. `/health` is unauthenticated liveness and `/ready` checks Table
connectivity without returning records.
The deployment uses a user-assigned managed identity for Azure Table Storage
and registry access. Terraform creates the registry; no Key Vault or
diagnostic key is required.

The candidate Container Apps environment uses a dedicated VNet subnet. Table
Storage disables public access and shared keys; the `table` private endpoint
and `privatelink.table.core.windows.net` DNS zone provide access using the
normal Table endpoint. Terraform initially creates the table via Azure Resource
Manager; the backend also checks and creates it at startup. Its managed identity
has account-scoped table-create permission and table-scoped entity access.
Choose non-overlapping VNet and subnet CIDRs for
the target environment, and verify any custom DNS forwards the private zones.
The NAT gateway provides outbound access to dependencies such as Entra ID.
The Basic registry has a public endpoint; the app pulls its image using its
managed identity.
The demo storage uses LRS and Microsoft-managed encryption. The Terraform
does not configure customer-managed keys, queue logging or soft-delete
settings; check tenant policies before deployment.

Foundry retains public ingress for native Teams Phone and also has an inbound
private endpoint and private DNS for clients in the VNet. This endpoint does
not give Foundry private outbound access to MCP. By default, Foundry calls the Container App's public HTTPS MCP endpoint using
Entra authorization; local mode selects a dev tunnel instead. Foundry VNet
injection would change that boundary but is not supported with the native
Teams Phone channel. The current backend does not itself call Foundry; the
inbound endpoint is available for future VNet clients. Validate DNS, endpoint
approval and connectivity after deployment.

The Foundry resource uses an `AIServices` account with project management
enabled, a Foundry project and separately named model deployments, consistent
with Microsoft's [Terraform guidance](https://learn.microsoft.com/azure/foundry/how-to/create-resource-terraform).
The voice definition targets GPT-Live's `live` protocol and a deployment name,
as described in the [GPT-Live guide](https://learn.microsoft.com/azure/foundry/agents/how-to/gpt-live-integration).
Terraform manages the prompt and voice agent versions and the project
connection, but their behavior and `api-version=v1` endpoints still require
live verification in the target region.

The Terraform-managed RemoteTool connection uses **project managed identity**
and the API audience from `backend_api_audience`. `mcp_mode` selects either
the always-deployed Azure backend or a dev tunnel; the policy agent receives
the same URL and connection ID. See the [deployment guide](../docs/deployment.md)
for the ordered setup and tunnel precautions. Terraform creates the API
registration and role assignments; it requires Entra permissions to do so
and `backend_operator_user_object_id` must be the operator's user object ID.
An administrator must consent to `backend_operator_scope` for the operator's
browser registration (`backend_operator_browser_client_id`). Terraform
configures its SPA redirect URI to `backend_operator_page`; the registration
contains no client secret. After consent, open that HTTPS page and sign in as
the assigned operator. The bundled MSAL browser library uses authorization
code with PKCE and keeps tokens in browser session storage. Live sign-in,
consent and the redirect URI have not yet been verified.

For direct API access, obtain a delegated token using an appropriately consented client
and send it as `Authorization: Bearer <token>`; do not put tokens in logs or
source. For example, an interactively signed-in Azure CLI can request that
scope with `az account get-access-token --scope <backend_operator_scope>`,
subject to tenant consent and policy. The backend needs outbound HTTPS access
to the tenant's Entra signing-key endpoint.

Terraform connects Application Insights to the Foundry project using its
managed identity; the Terraform output identifies the resource. The backend
uses connection-string ingestion. The Foundry connection and trace ingestion
require live verification. Do not enable sensitive-content capture, recording,
or conversation storage without separate authorization.

Terraform attaches the seven tools in [`backend-tools.json`](backend-tools.json)
and uses `require_approval="never"` because this phone delegation path cannot
complete interactive MCP approvals. This is a POC exception, not authorization
for real business writes. Terraform supplies the backend and GPT-Live deployment
names and the policy-agent version; the `model.id` and `agentVersion` values in
`azure.yaml` are not used by Terraform. The YAML instructions and
[`backend-instructions.md`](backend-instructions.md) remain the prompt sources.
`tools/create_policy_agent.py` only validates a definition locally; do not
deploy these agents independently or concurrently outside Terraform.

Managed delegation requires tagged plain-text assistant messages, including
progress messages. The policy prompt requests this format, but cannot enforce
it. The [deployment guide](../docs/deployment.md#4-plan-and-deploy) describes
the direct diagnostic for a deployed policy version. It uses a 40,000-token
per-request output limit that does not apply to managed voice delegation.
Successful direct diagnostics do not establish end-to-end voice behavior.

The data-free `check_connectivity` tool can confirm that the policy agent
reached the authenticated MCP server without accessing call or customer data.
All caller, order, and safety tools return `blocked` with reason
`call_context_unavailable`. The managed-agent credential and the operator's
armed session identify neither the current call nor its caller. Consequently,
the voice agent cannot look up callers or orders, record safety or hazards,
create orders, transfer, or end a call through these tools. This is deliberate
fail-closed behavior, not a working call workflow. The operator API remains
available to its separately authorized users.

The candidate flow calls for simulated SMS preference after confirmed creation
and a summary before closing; neither the preference tool nor SMS delivery
exists. On status calls, the intended work-order operation is limited to
reading verified latest notes; requests for action should be offered to an
operator. Latest-note retrieval and status-call enforcement are not yet
implemented. Safety handoff remains the priority for reported danger.

## Operator workflow

1. Verify the last demo call has ended and all prior requests have
   finished; prevent overlapping callers externally.
2. With an authorized operator token, `POST /api/callers` with
   `{"callerPhone":"12045550100","unit":"TEST-1","caller":"Example Caller"}`.
   The phone and unit must be unique. Optional demo address fields
   include `streetName`, `streetNumber`, `addressHelp`, `zipCode`,
   `provinceCode`, `province`, `municipalityCode` and `municipality`.
   This remains a reduced caller administration contract.
3. Before each call, `POST /api/session/arm` with
   `{"minutes":15}`. Arming replaces prior session state.
   Expiry is limited to 1–60 minutes. Do not rearm while requests are in flight.
4. Do not use the caller, order, or safety tools for a call: they are blocked
   until a trusted call association and address verification are implemented.
   The store's existing issue and safety state is not an authorization
   boundary for a voice caller.

Operator reads: `GET /api/callers` lists demo callers;
`GET /api/callers/{phone}` returns the caller and open-order IDs; and
`GET /api/work-orders` lists demo orders, including closed ones, and
`GET /api/work-orders/{id}` returns a demo order regardless of status.
The voice-facing open-order lookup still excludes closed and cancelled orders.
`POST /api/work-orders` accepts `issue_revision` and `safety_revision` and
uses the store's safety gate; it is an operator-only API, not a voice endpoint.
Operators can independently create an order through
`POST /api/callers/{phone}/work-orders` with a caller-provided `woId` beginning
with `OP-`, `description` and `status`; identical retries
return the existing order, while conflicting or deleted IDs are rejected.
Operators can also update or delete an order using
`PUT` or `DELETE /api/work-orders/{id}`. Deletion retains a non-caller-data
tombstone so retries cannot recreate an order.

`PUT /api/callers/{phone}` accepts the full caller body and may change its
phone and unit; omitted optional address fields are removed.
`DELETE /api/callers/{phone}` deletes the caller and cascades to its work
orders. Both invalidate a matching active issue and safety response, while
retaining any latched hazard. They fence related writes and may use several
storage transactions. If a request returns a conflict or an uncertain storage
outcome, retry the same operation with the original phone and identical body.
If the original caller is no longer present, inspect the target caller and
orders to reconcile before taking further action. A completed deletion or
phone rekey permanently reserves the old demo phone, preventing a delayed
retry from affecting a different caller. The former unit can be reused.
Deleted work-order IDs also remain reserved. Deleting a previously deleted
caller is idempotent; an unknown caller returns 404. The existing caller lookup
returns an empty list for either. This demo API does not reproduce the
peer's complete schema.

## Telemetry and limitations

The application exports only explicitly authored operation spans. Authenticated
MCP request spans record the presence of selected trace and call-related
headers and whether `traceparent` is valid, without recording their values.
Their presence is not a documented identity contract. Request
spans include the HTTP status, and a `report_hazard` operation span explicitly
records `surecall.transfer=not_attempted`. The service has no transfer tool,
so no successful transfer can be observed through it. Raw header values,
caller information, tool arguments and credentials are not span attributes.
Separately, opt-in `DEBUG` process logs may contain selected caller phone and
call/session/trace identifiers and sanitized MCP metadata. See
[local and Azure logging configuration](../docs/deployment.md#5-start-the-local-backend-local-mode-only);
these logs are sensitive, and their identifiers are untrusted.
Missing metadata is inconclusive; a trace identifier is not a supported call
identity. Trace ingestion,
Foundry content-capture settings and service-side log privacy require live
verification. Uvicorn access logging is disabled in the container.

For a workspace-based Application Insights resource, inspect the application
spans in Log Analytics:

```kusto
AppDependencies
| where TimeGenerated > ago(1h)
| where Name in ("mcp_request", "check_connectivity", "report_hazard")
| project TimeGenerated, Name, OperationId, Id, ParentId, Properties
| order by TimeGenerated asc
```

`report_hazard` shows an attempted hazard report, not a transfer request or
proof that an announcement was heard. A missing span does not prove that no
handoff was requested; telemetry can be delayed, unavailable, or outside this
application. Foundry's call record and provider status are separate sources
for any real transfer lifecycle.

The model reports the safety answer; the backend cannot prove that the caller
heard or answered it. GPT-Live can speak independently of backend work, so
prompting an announcement before transfer or hangup does not guarantee that it
finishes playing. The candidate instructions request a truthful explanation
when transfer is unavailable, but the service has no transfer or end-call
tool. A shared active session cannot bind a request to a phone call. Native
caller ID, call-control correlation, Azure, voice routing and all spoken
behavior remain unverified until separately authorized live testing.
