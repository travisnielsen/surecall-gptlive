# Deploy and test the SureCall demo

This guide covers Terraform-managed infrastructure and Foundry agents, Teams
Phone, and an optional local MCP server. Run commands from the repository root.
The Azure setup is a candidate and has not been validated end to end.

**Demo only:** Use isolated resources, a dedicated test number, and synthetic
data. The data-free MCP connectivity test is available, but caller lookup,
work-order operations, and safety recording return `call_context_unavailable`;
transfer and hangup are not working. Prompts cannot guarantee safety
detection, truthful speech, or that a transfer announcement is heard. Do not
use this for real callers or emergencies.

## 1. Prepare

- Obtain approval for the target tenant, subscription, region, costs, and each
  cloud change. A phone binding and a live test call need separate approval.
- Install Terraform 1.11+, Azure CLI, `uv`, and Node.js. Local MCP debugging also
  needs Docker or WSL 2.9.3+ with `wslc.exe`, plus the dev tunnels CLI. Install PowerShell and the
  MicrosoftTeams and Microsoft Graph modules for Teams setup; see
  [Teams prerequisites](teams-phone.md#prerequisites). Before deploying,
  complete [Teams licensing and service-number preparation](teams-phone.md#1-prepare-licensing-and-a-service-number).
- Confirm GPT-Live and backend model versions, deployment SKUs, capacity,
  regional availability, and quota.
- Confirm permissions to create Azure resources, custom role definitions and
  role assignments, Entra app registrations, Foundry connections, and ACR
  Tasks builds and image reads. The
  Terraform identity also needs Foundry User (formerly Azure AI User) data-plane
  access, inherited from the resource group or above for a new project. A Teams
  administrator must prepare the resource account, number, licensing, and consent.
- Use an Azure tenant for Foundry, ACS, and the calling application, and a
  separate Teams tenant for the phone number and resource account. Foundry and
  ACS remain in the same tenant for project-managed identity.

Sign in to the intended tenant and subscription and verify the selection:

```sh
az login --tenant <tenant-id>
az account set --subscription <subscription-id>
az account show --query '{tenant:tenantId,subscription:id,name:name}' -o table
```

Do not print or share tokens, connection strings, secret values, or the contents
of Terraform state and saved plans.

## 2. Configure Terraform

If it does not exist, copy `infra/terraform.tfvars.example` to the ignored
`infra/terraform.tfvars`. Fill it in using
[`infra/variables.tf`](../infra/variables.tf). Set the Azure tenant, subscription,
resource group, location, ACS data location, model settings, and operator object ID.
Choose nonoverlapping VNet ranges. The example uses `GlobalStandard` for
GPT-Live; select a SKU supported by your model, version, region, and subscription.
It selects `gpt-live-1.2` version `2026-12-18` while retaining `gpt-live-1`
as the deployment name used by the voice agent.
The default GPT-Live capacity is `6`, corresponding to 6,000 tokens per minute
for the verified deployment; units and limits can differ by model and SKU.

Terraform deploys GPT-5.4 alongside the existing backend model and selects it
for the policy agent by default. Set `backend_active_model = "existing"` to
select the existing backend instead; both deployments remain available. Verify
the GPT-5.4 version, SKU, capacity, quota, and cost for your region before
applying. Changing the selected model requires a new policy-agent version and
voice-agent deployment. A model change does not guarantee delegation or safety.

Set `backend_operator_user_object_id` to the Microsoft Entra **user object ID**
of the person who will operate the demo. This user must exist in the Azure
workload tenant, not just the separate Teams tenant. Terraform assigns this
user the backend's `Surecall.Operator` application role; it is not an
application (client) ID or a tenant ID.

To find the ID, select the Azure workload tenant in the Microsoft Entra admin
center, go to **Identity > Users > All users**, select the operator, and copy
**Object ID** from the user's overview. If you are signed in to Azure CLI as
that user in the workload tenant, you can instead run:

```sh
az ad signed-in-user show --query id -o tsv
```

Paste the result into `backend_operator_user_object_id` in
`infra/terraform.tfvars`.

For native Teams Phone, enable Foundry public network access and configure the
two tenants:

```hcl
enable_teams_phone_identity              = true
teams_phone_teams_tenant_id               = "<teams-tenant-id>"
allow_unverified_cross_tenant_experiment = true
```

Use the Azure tenant containing Foundry and ACS and the separate Teams tenant
containing the service number. Terraform creates the multitenant calling app
registration, its Azure-tenant service principal, the single-tenant Azure Bot,
and its Teams channel. It does not create a Teams resource account or Foundry
phone binding.

## 3. Choose the MCP endpoint

For Azure, use `mcp_mode = "azure"` (the default) and skip to step 4.
For local debugging, obtain approval for an anonymous
[dev tunnel](https://learn.microsoft.com/azure/developer/dev-tunnels/get-started)
for an isolated test. Create and host it before Terraform:

```sh
devtunnel login
devtunnel create surecall-gptlive --allow-anonymous --expiration 30d
devtunnel port create surecall-gptlive -p 8000 --protocol http
devtunnel host surecall-gptlive
```

Choose a unique tunnel ID if `surecall-gptlive` is taken. Keep the host command
running and copy its HTTPS URL. The saved tunnel expires after 30 days; before
expiry, extend it with `devtunnel update surecall-gptlive --expiration 30d`.
For later sessions, use `devtunnel host surecall-gptlive` to host it again.

Set `mcp_mode = "local"` and `devtunnel_url` to the host's HTTPS URL in
`infra/terraform.tfvars`. The URL may include `/mcp`; it must not contain
credentials, a port, a query, or a fragment. Anonymous access exposes the
tunnel publicly; the backend must still enforce Entra authentication. Never
tunnel `AUTH_MODE=disabled`, credentials, or real data. The tunnel also exposes
unauthenticated health endpoints and operator page assets and configuration.
Foundry is a noninteractive client; a private tunnel's `X-Tunnel-Authorization`
alongside Foundry project-managed identity has not been verified. The local
server starts in step 5 after Terraform supplies its identity IDs.

## 4. Plan and deploy

Terraform creates a Basic Azure Container Registry, a VNet-integrated Container
App, private-only Table Storage with private DNS, a Foundry resource and
project, model deployments, an ACS resource, telemetry, the authenticated MCP
connection, and both agent versions. The registry uses a public endpoint and
Entra authentication; its admin account is disabled.
The Container App is deployed in **both** modes; `backend_mcp_endpoint` always
reports its URL, while `foundry_mcp_endpoint` reports the selected URL. Foundry
also has an inbound private endpoint; its MCP connection uses public HTTPS.
The Terraform runner must be able to reach the Foundry project data-plane
endpoint; private-only deployments require an appropriately connected runner.
For the first deployment, complete the gateway prerequisites below, then run
from the repository root:

```sh
bash scripts/deploy.sh --build
```

The script plans and applies the registry first, builds both service images
using ACR Tasks, then plans and applies the full stack with their digests.
Review each plan, cost, permissions, networking, and any replacement or
deletion; type `APPLY` only after approval. Protect Terraform state and saved
plans. For subsequent deployments, run `bash scripts/deploy.sh` to use the
most recently updated tagged images in the registry without rebuilding. These can
include images from a build whose deployment was declined or failed; check
both digests printed by the script and review the plan. Use `--build-gateway`
or `--build-backend` to build one image while preserving the other image from
Terraform state; use `--build` to build both. Selective builds require the
other image to already exist in state. The registry bootstrap uses Terraform
targeting only to resolve the image-build dependency; the subsequent full
plan reconciles the complete configuration, including other app changes.

Terraform ignores changes to the NAT public IP's `ip_tags`, which Azure can
populate, to avoid unnecessary replacement. Ordinary resource tags remain
managed by Terraform; other configuration changes can still require replacement.

### Gateway preparation (not a cutover)

The gateway and webhook identity are enabled by default; their Event Grid
subscription remains disabled by default. Deploying
the gateway alone does not change call routing, the Azure Bot, Teams account,
number, or native Foundry agent.
Its Terraform configuration is a candidate, not an end-to-end verified
deployment. Before any separately approved deployment:

- The ACS Event Grid system topic can be enabled independently with
  `enable_acs_eventgrid_topic = true`. It creates no event subscription and
  does not deliver calls by itself. Verify no system topic already exists for
  the ACS source before applying; Azure allows only one per source. Keep the
  flag enabled in the ignored Terraform variables file after creation, or a
  later plan will propose deleting the topic. The subscription has a separate
  opt-in flag. Review the complete plan before any apply.
- Verify the Azure workload tenant's `Microsoft.EventGrid` service principal
  and its application client ID. Terraform can create a single-tenant webhook
  application configured for v2 access tokens and assign that service
  principal `AzureEventGridSecureWebhookSubscriber`. If the subscription
  writer's user or service-principal object ID is supplied, Terraform assigns
  it that application role as well. The writer also needs appropriate Azure
  permissions on the Event Grid topic. See Microsoft's
  [secure webhook guidance](https://learn.microsoft.com/azure/event-grid/secure-webhook-delivery).
- The gateway's managed identity receives `Communication and Email Service
  Owner` at the ACS resource scope, matching the peer SureCall application.
  This broad role also permits deleting the ACS resource and listing or
  regenerating its access keys; it is not a verified least-privilege role.
  The gateway's Call Automation access still requires a separately approved
  live integration test.
- In the ignored Terraform variables file set `gateway_target_raw_id` to the
  exact expected ACS incoming target and `gateway_eventgrid_client_id` to the
  verified Event Grid application client ID. Set
  `gateway_eventgrid_writer_object_id` only after identifying the specific
  subscription writer; without it no writer assignment is created and the
  Terraform-managed gateway subscription cannot be enabled. The writer must
  be the principal applying the subscription plan. The
  `gateway_webhook` output supplies the new application's nonsecret ID and
  URI. Do not put keys or tokens in these variables.
- To prepare only the webhook identity with a Terraform-only staged plan,
  explicitly set `enable_gateway = false` and configure the verified Event
  Grid client ID and selected writer. Review the complete plan before applying
  and restore the gateway setting for the full deployment.
- With approval, `bash scripts/deploy.sh --build` builds both images and
  includes `enable_gateway=true`,
  `enable_gateway_webhook_identity=true`, and both image digests in the
  reviewed plan. For one service, use `--build-gateway` or `--build-backend`;
  the other retains its Terraform-recorded image. Without any build switch it
  selects the latest tagged images for both services. Review both printed
  digests. The gateway always contacts the Azure MCP endpoint, even when native
  agent `mcp_mode` is `local`.
- After the gateway and identity are deployed, role assignments have
  propagated, and the authenticated webhook is ready, inspect existing call
  routes for overlap. With separate route-change approval, persist
  `enable_gateway_event_subscription = true` and review and apply a fresh
  full plan using the gateway deployment inputs. Terraform configures an
  Entra-authenticated `/events` webhook, subscribes only to `IncomingCall`,
  filters `data.to.rawId` to `gateway_target_raw_id`, and uses two delivery
  attempts with a one-minute event lifetime. Subscription validation and
  delivery require the ready gateway; a Terraform dependency is not a
  readiness check. Keep the flag enabled in future plans or Terraform will
  propose deleting the route.
- The target filter prevents delivery of unmatched events. If no test event
  arrives, a mismatch cannot be diagnosed from the gateway alone; verify
  routing and the target independently rather than treating silence as proof.

The gateway identity gets registry pull, the Foundry Agent Consumer role at
project scope, the ACS-scoped role described above, and the backend MCP
application role. Its agent is a separate
client-delegation agent pinned by version with storage disabled. A successful
`/health` response is liveness only; it does not verify ACS, Event Grid,
Foundry, MCP authorization, or call readiness. Confirm the generated public
gateway URL matches the Container App ingress hostname before using it. See
the [bridge cutover checklist](teams-phone.md#client-delegation-bridge-cutover)
before considering a route change.

Record `foundry_project_endpoint`, `foundry_project_id`,
`backend_mcp_endpoint`, `foundry_mcp_endpoint`, `backend_api_audience`,
`communication_service_id`, and the Application Insights resource ID.

Confirm the Container App is healthy, `/ready` succeeds, Table Storage public
access is disabled, and the Table private endpoint and DNS work from the
Container App network. Verify the Foundry private endpoint and DNS from an
authorized VNet client. Confirm an unauthenticated MCP request is rejected.
Stop and resolve failures before proceeding.

For the optional operator page, have an administrator consent to the
`backend_operator_scope` for `backend_operator_browser_client_id`, then open
`backend_operator_page` as the assigned operator.

To check a deployed policy agent independently of a voice session, sign in with
Azure CLI, start the selected MCP backend if needed, and run:

```sh
uv run python tools/check_policy_contract.py \
  --endpoint "$(terraform -chdir=infra output -raw foundry_project_endpoint)" \
  --version <deployed-policy-version>
```

The synthetic connectivity request uses a 40,000-token maximum output limit
by default. This is a per-request diagnostic setting, **not** a setting for
Foundry-managed voice delegation or a change to model capacity. The check
requires a confirmed MCP result and validates every assistant message's tagged
format. It tests the specified deployed agent version, not undeployed prompts.
A pass does not guarantee future outputs or successful voice delegation.

## 5. Start the local backend (local mode only)

Start Azurite using Docker:

```sh
docker run --rm -d --name surecall-demo-azurite \
  -p 127.0.0.1:11002:10002 mcr.microsoft.com/azure-storage/azurite:3.37.0 \
  azurite-table --skipApiVersionCheck --tableHost 0.0.0.0
```

Alternatively, on WSL with mirrored networking use
`bash scripts/azurite_wsl.sh up`. The backend creates its configured table at
startup for both Azurite and Azure Table Storage.

Copy the [backend environment template](../src/surecall_backend/.env.example)
without overwriting an existing file:

```sh
(umask 077; cp -n src/surecall_backend/.env.example src/surecall_backend/.env)
terraform -chdir=infra output foundry_project_identity
terraform -chdir=infra output backend_api_audience
terraform -chdir=infra output backend_operator_browser_client_id
```

Edit the placeholders using these outputs and the tenant ID. The project
identity's object and client IDs are distinct. Keep `AUTH_MODE=entra`.
For exported local spans, set `APPLICATIONINSIGHTS_CONNECTION_STRING` using an
approved source. The operator page needs no separate environment file.

In a separate terminal, start the local backend:

```sh
uv run --locked uvicorn surecall_backend.api.app:app_from_environment \
  --factory --host 127.0.0.1 --port 8000 --no-access-log --no-proxy-headers \
  --env-file src/surecall_backend/.env
```

Run this from the repository root. Uvicorn loads the specified file, without
overriding variables already present in the process environment, and listens
on loopback. The existing `uv run surecall-mcp` command still loads the
repository-root `.env` instead; it does not load the service-specific file.
Keep the server and tunnel
running. With `AUTH_MODE=entra`, open `http://localhost:8000/operator` or
`http://127.0.0.1:8000/operator` and sign in as the assigned operator. The
browser registration includes both local redirect URIs for this demo; use a
separate registration without development redirects for production.
The operator form accepts a 10-digit US number such as `(202) 555-0123`, or
an international number such as `+44 20 7946 0958`. It adds country code `1`
to 10-digit US entries and stores numbers as digits including the country
code. Formatting and length checks do not verify that a number exists. When
editing or retrying, use the original number exactly as stored, including any
country code shown.
Set `LOG_LEVEL=DEBUG` in the backend environment file and restart the server to investigate
MCP request metadata. Supported levels are `DEBUG`, `INFO` (the default),
`WARNING`, `ERROR`, and `CRITICAL`. Set it back to `INFO` after debugging.
DEBUG enables SureCall's curated diagnostics, not the MCP SDK's potentially
verbose DEBUG logging.

For the Azure backend, set `backend_log_level` in `infra/terraform.tfvars`
and apply a reviewed plan when deployment is approved. It defaults to `INFO`.
The backend image must include this logging implementation. DEBUG messages go
to the process logs (local terminal or Container Apps logs), not to the
application-authored Application Insights spans.

DEBUG logs can contain caller phone numbers and call, session, and trace
identifiers. Restrict log access and retention and use only synthetic test
data. They include selected header presence, validated UUID and phone values,
valid W3C trace identifiers, and selected MCP `_meta` fields; unrecognized or
invalid values are omitted. Credentials, cookies, raw baggage, transcripts,
and tool argument values are not intentionally logged. Identifiers are
untrusted diagnostics, not verified caller identity, and may not be present.
The MCP receives delegated requests rather than the phone call itself.

### Gateway local configuration

To debug the gateway locally, the gateway listens on port 8000, and a local
MCP backend listens on port 8002. The tunnel exposes only the gateway. Event
Grid and ACS requests still require their normal provider tokens; only the
loopback MCP connection runs without authentication.

1. Start Azurite as described above. Copy the
   [backend template](../src/surecall_backend/.env.example) and set
   `AUTH_MODE=disabled`.

2. Sign in with `az login` if necessary. The signed-in identity needs access
   to Foundry and the ACS resource. Copy the
   [gateway template](../src/surecall_gateway/.env.example):

```sh
(umask 077; cp -n src/surecall_gateway/.env.example src/surecall_gateway/.env)
```

   Set the public URL to the dev tunnel origin, and fill in the ACS,
   Event Grid, and Foundry values from the deployed gateway. The CLI mode
   uses `GATEWAY_AZURE_AUTH_MODE=azure_cli`, while `MCP_AUTH_MODE=disabled`
   requires an HTTP `127.0.0.1` MCP endpoint with an explicit port.
   `ACS_AUTH_AUDIENCE` is the ACS immutable resource ID, not its ARM ID.

   Start both services in one terminal:

```sh
uv run --locked bash scripts/run-local.sh
```

   The command uses Honcho to label logs `backend.1` and `gateway.1`, loads
   each service's `.env`, and stops both services on Ctrl+C. It requires
   Azurite and the tunnel to be running separately. The Azure gateway
   container retains port 8001.

3. Host the dev tunnel on port 8000 and check its `/health` endpoint. Set
   `gateway_webhook_origin` in the ignored Terraform variables file to the
   tunnel origin and apply the routing change after the local gateway is
   reachable. Calls are routed to this machine while the override is active.
   Remove the override and apply again to restore the Azure gateway.

Keep the unauthenticated backend on loopback; do not expose its port through
the tunnel. Do not route real callers to this demo.

If first-time agent creation requires the
local server to be reachable before identity outputs exist, bootstrap with
`mcp_mode = "azure"`, start the local backend, then change to `"local"` and
review and apply a new plan. This potential requirement remains unverified.

## 6. Verify the managed configuration

Terraform manages the `surecall-mcp` connection, `surecall-policy` prompt agent,
and `surecall-voice` GPT-Live agent. It passes the selected URL, managed identity
audience, model deployment names, and policy version between them. The policy
agent allowlists seven tools and disables interactive approval for this isolated
demo. Do not separately deploy these agents with `azd`, the portal, or the SDK.

Inspect the connection target, authentication and audience, policy tools and
model, and voice `live` model and delegation in Foundry. Compare them with
`foundry_mcp_endpoint`, `backend_api_audience`, `foundry_policy_agent_version`,
and `foundry_voice_agent_version` from Terraform. The voice endpoint must use
`/endpoint/protocols/voice/live/sessions`. Keep a single deployment writer:
Terraform reads Foundry's latest version after writing, which is not an atomic
receipt, so verify the exact versions before testing.

The Terraform voice instructions and session-start greeting come from
[`voice/azure.yaml`](../voice/azure.yaml); its candidate `model.id` and
`agentVersion` are **not** deployment inputs. GPT-Live can paraphrase the
greeting, so verify the spoken result in both the playground and a phone call.
The instructions reinforce the greeting but do not guarantee its timing or
prevent repetition.
Policy instructions and its allowlist come from
[`backend-instructions.md`](../voice/backend-instructions.md) and
[`backend-tools.json`](../voice/backend-tools.json).

To switch endpoints or update a changed tunnel URL, edit `mcp_mode` and
`devtunnel_url`, review and apply a new Terraform plan, then repeat the checks.
Do not delete the Azure backend. Allow time for role and connection propagation.
Agent resources use `prevent_destroy`; deliberate removal requires a separately
reviewed change. Terraform state and saved plans contain agent configuration.

The preview voice and prompt-agent Terraform operations, connectivity, and
endpoint switching remain unverified against a live Foundry project. A
successful apply is not proof that the voice workflow works.

## 7. Configure Teams Phone

Continue with [section 2 of the Teams Phone guide](teams-phone.md#2-deploy-the-calling-identity),
with separate approvals for each change. Its guided PowerShell script checks existing routes,
sets up the resource account, license, number and ACS consent, and performs
read-only verification. Between preparation and consent, configure the
Foundry phone binding and automatic secure delivery in the portal.

Review all candidate routes; an empty route inventory does not prove there is
no overlap. Foundry—not the local MCP server—receives the phone call.

## 8. Test and inspect

Terraform connects the project's **Traces** page to the existing
Terraform-created Application Insights resource using the project managed
identity. Foundry enables server-side tracing when connected; traces can
include prompts, outputs, and tool arguments even when conversation storage is
disabled. Use synthetic input, restrict telemetry access, and review retention
and sensitive-data handling before testing. The Log Analytics workspace
retains data for 30 days. Keep recording and conversation storage disabled
unless separately approved.

The connection requires the project's **Monitoring Metrics Publisher** role;
allow 2–5 minutes for role propagation. People viewing traces need **Log
Analytics Reader** on Application Insights, and may also need **Privileged
Monitoring Data Reader** for protected tables. Terraform state and saved plans
contain the Application Insights connection string and must be protected.
Only one Application Insights connection is allowed per project: if one was
already created manually, reconcile or import it before applying this change.

After approval, first use the Foundry voice playground with synthetic input.
Then place one controlled call from an approved test phone to the dedicated
number.

For the connectivity-only hello world, update the agent configuration and
backend. In Azure MCP mode, run `bash scripts/deploy.sh --build-backend` to publish the
changed backend image. In local MCP mode, restart the authenticated local
backend and run `bash scripts/deploy.sh` to update the agent configuration.
Review both Terraform plans before approving.

In the voice playground, say **"Test the backend connection."** The policy
agent should invoke `check_connectivity`; after a confirmed result, the voice
agent should report that the SureCall backend connection is working. The
model may paraphrase. A spoken success alone is not proof of a tool call.

Check the corresponding Foundry delegation trace and, in workspace-based
Application Insights / Log Analytics, the backend operation span:

```kusto
AppDependencies
| where TimeGenerated > ago(1h)
| where Name in ("mcp_request", "check_connectivity", "report_hazard")
| project TimeGenerated, Name, OperationId, Id, ParentId, Properties
| order by TimeGenerated asc
```

The request span records selected header **presence**, not raw headers or tool
arguments. Missing spans or metadata are inconclusive; they do not prove call
identity. `report_hazard` means an attempted
hazard report; `surecall.transfer=not_attempted` means no transfer occurred.
Foundry traces and provider call records are separate sources; inspect their
access and privacy settings before use.

**Expected result:** a confirmed `check_connectivity` span demonstrates that
the MCP server handled the data-free tool call. Correlate it with the Foundry
delegation trace and spoken response; a span alone does not prove what the
caller heard. This test does not check storage health. Caller, order, and safety
tools remain blocked, and no transfer, hangup, caller lookup, or work-order
workflow is demonstrated.

## Troubleshooting and cleanup

- **MCP 401/403:** Check the connection audience, project identity object and
  client IDs, `Surecall.Mcp` assignment, token propagation, and tunnel access.
  Do not disable auth to make the test pass.
- **Unhealthy backend:** Check the image pull, Table private DNS/endpoint, and
  Container App logs without exposing secrets.
- **Phone does not ring:** Check Teams account and number, ACS association and
  consent, Foundry binding, and authenticated Event Grid delivery in that order.
  Do not reassign the number or remove routes as a shortcut.
- Stop any local server and tunnel after the test. Review costs and arrange
  resource cleanup separately; do not destroy shared resources.

This guide does not establish production readiness or guarantee platform
behavior. Resolve trustworthy per-call association and the remaining workflow
guards before enabling protected voice operations.
