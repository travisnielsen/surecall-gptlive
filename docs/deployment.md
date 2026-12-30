# Deploy and test the SureCall demo

This guide covers Terraform-managed infrastructure and Foundry agents, Teams
Phone, and an optional local MCP server. Run commands from the repository root.
The Azure setup is a candidate and has not been validated end to end.

**Demo only:** Use isolated resources, a dedicated test number, and synthetic
data. By default the gateway provides only a narrow caller lookup and
connectivity check. Its experimental, separately gated work-order and call
control workflow has not been validated end to end. Prompts cannot guarantee
safety detection, truthful speech, or that a transfer announcement is heard.
Do not use this for real callers or emergencies.

## 1. Prepare

- Obtain approval for the target tenant, subscription, region, costs, and each
  cloud change. A phone binding and a live test call need separate approval.
- Install Terraform 1.11+, Azure CLI, `uv`, and Node.js. Local MCP debugging also
  needs Docker or WSL 2.9.3+ with `wslc.exe`, plus the dev tunnels CLI. Install PowerShell and the
  MicrosoftTeams and Microsoft Graph modules for Teams setup; see
  [Teams prerequisites](teams-phone.md#prerequisites). Before deploying,
  complete [Teams licensing and service-number preparation](teams-phone.md#1-prepare-licensing-and-a-service-number).
- Confirm GPT-Live model version, deployment SKU, capacity,
  regional availability, and quota. Confirm the same for the text model shared
  by the semantic observer and order matcher.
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
Configure the `semantic_model_*` values as well: the gateway deployment
creates the semantic observer, order matcher, and workflow voice agent together.
Deploying them does not enable the experimental call workflow.

The current example selects `gpt-5.4-mini` version `2026-03-17` and
`semantic_reasoning_effort = "low"`. Terraform applies the effort to the
observer definition and the gateway's `FOUNDRY_POLICY_REASONING_EFFORT`.
The shared model change also affects the legacy order matcher, whose reasoning
configuration is unchanged. For local startup, set
`FOUNDRY_POLICY_REASONING_EFFORT=low` in the gateway environment file.
Omission defaults to `low`; invalid values fail startup. Accepted configuration
values are `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, and `max`, but the
selected model must support the chosen value; this is not a compatibility
matrix. Unsupported model/effort combinations fail rather than retrying with a
different effort. An effort change does not require changing the strict schema.
Foundry rejects request-level `reasoning` overrides when `agent_reference` is
specified. The published observer definition supplies the reasoning level.
The gateway checks the pinned definition once at startup and rejects a missing
or mismatched effort; the local environment is an expectation, not an override.
To change the level, publish `semantic_reasoning_effort` through Terraform and
update the local environment and version pin together.
After Terraform publication, refresh local agent-version pins from
`gateway_workflow_agents`; editing the local environment does not switch the
model behind a previously deployed agent version.

To protect the initial greeting from being cut off, for example by echo of the
greeting on the caller's line, the gateway ignores caller interruptions for the
first `gateway_greeting_protection_seconds` (default `5`, `0` disables) of
audible agent audio. Locally, set `GATEWAY_GREETING_PROTECTION_SECONDS` and
restart the gateway. Caller speech is still sent to the agent during this window,
but it does not stop playback. This is not echo cancellation.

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

For Teams Phone, configure the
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

## 3. MCP endpoint

The deployed gateway calls the Azure backend MCP endpoint directly using its
managed identity. Local gateway debugging uses a loopback-only backend, as
described below.

## 4. Plan and deploy

Terraform creates a Basic Azure Container Registry, a VNet-integrated Container
App, private-only Table Storage with private DNS, a Foundry resource and
project, the GPT-Live deployment, an ACS resource, telemetry, and the voice
assistant. The registry uses a public endpoint and
Entra authentication; its admin account is disabled.
`backend_mcp_endpoint` reports the backend URL. Foundry also has an inbound
private endpoint.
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

The experimental workflow's close receipt is not compatible between older and
newer gateway and backend images. Before upgrading or rolling back either
component, disable the workflow and drain active workflow calls. Deploy both
compatible images, verify the running revisions and configuration, and keep
the workflow disabled until the required controlled validation is authorized.
The previous backend cannot supply the newer reconciliation receipt, including
for calls already closed by that backend. Avoid single-image upgrades while
workflow calls are active.

### Workflow agent/runtime version alignment

The voice-led checkpoint runtime requires the updated
[`voice/voice-assistant-workflow.yaml`](../voice/voice-assistant-workflow.yaml)
and the observer's
[`voice/semantic-observer.yaml`](../voice/semantic-observer.yaml) /
[`voice/semantic-observer-schema.json`](../voice/semantic-observer-schema.json).
The observer wire contract is `semantic-observation/v4`: a strict envelope
with one native-delegation packet, per-component address comparison, native
answer provenance, model-derived topic budget and optional order comparisons.
The production workflow no longer starts periodic/idle policy observers or
the safety fallback timer. The unchanged demo voice agent and legacy order
matcher are separate from this native path.

Deploy the backend and gateway together: the gateway now requires the private
`/api/call-context/reference-address` endpoint before ordinary address matching.
The existing greeting lookup remains unchanged. Verified addresses reach
GPT-Live only after the backend gate passes, for informational readback and
reuse during the current call. No environment setting restores old policing.

Disable the workflow and drain active calls before separately approved rollout.
`bash scripts/deploy.sh --build` rebuilds both applications and applies the full
Terraform configuration, including authored agents/schema; it is not an
agent-only publication command. Review its full plan and exported
`gateway_workflow_agents` versions before activation.
Do not use a gateway-only build for this coordinated backend contract change.

Terraform configures the deployed gateway's agent pins. It does not edit the
local gateway environment. For local testing, separately update
`GATEWAY_WORKFLOW_VOICE_AGENT_VERSION` and `FOUNDRY_POLICY_AGENT_VERSION` to the published
workflow/observer versions and restart the local gateway. Keep credentials out
of logs and shared artifacts. Publishing agents, applying Terraform, restarting
services and making calls require separate authorization; local tests do not
verify actual voice adherence, latency, ACS transfer or disconnect.

Terraform ignores changes to the NAT public IP's `ip_tags`, which Azure can
populate, to avoid unnecessary replacement. Ordinary resource tags remain
managed by Terraform; other configuration changes can still require replacement.

### Gateway preparation (not a cutover)

The gateway and webhook identity are enabled by default; their Event Grid
subscription remains disabled by default. Deploying
the gateway alone does not change call routing, the Azure Bot, Teams account,
or number.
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
  digests. The deployed gateway contacts the Azure MCP endpoint.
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
`backend_mcp_endpoint`, `backend_api_audience`,
`communication_service_id`, and the Application Insights resource ID.

Confirm the Container App is healthy, `/ready` succeeds, Table Storage public
access is disabled, and the Table private endpoint and DNS work from the
Container App network. Verify the Foundry private endpoint and DNS from an
authorized VNet client. Confirm an unauthenticated MCP request is rejected.
Stop and resolve failures before proceeding.

For the optional operator page, have an administrator consent to the
`backend_operator_scope` for `backend_operator_browser_client_id`, then open
`backend_operator_page` as the assigned operator.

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
terraform -chdir=infra output backend_api_audience
terraform -chdir=infra output backend_operator_browser_client_id
```

Edit the placeholders using these outputs and the tenant ID. For authenticated
gateway access, also configure the gateway identity's principal and client
IDs. Keep `AUTH_MODE=entra`.
For exported local spans, set `APPLICATIONINSIGHTS_CONNECTION_STRING` using an
approved source. The operator page needs no separate environment file.

In a separate terminal, start the local backend:

```sh
uv run --locked surecall-mcp
```

Run this from the repository root. The command loads
`src/surecall_backend/.env` and listens on loopback. It clears inherited
SureCall application settings before loading the file; unrelated environment
variables, such as `PATH` and Azure CLI configuration, remain available.
Keep the server running. With `AUTH_MODE=entra`, open `http://localhost:8000/operator` or
`http://127.0.0.1:8000/operator` and sign in as the assigned operator. The
browser registration includes both local redirect URIs for this demo; use a
separate registration without development redirects for production.
The operator form accepts a 10-digit US number such as `(202) 555-0123`, or
an international number such as `+44 20 7946 0958`. It adds country code `1`
to 10-digit US entries and stores numbers as digits including the country
code. Formatting and length checks do not verify that a number exists.
The **Customers** and **Work Orders** lists reload on navigation and when the
tab regains focus. If saving an edit fails, keep the dialog open and save the
same changes again. If a deletion fails, select **Delete** again. The page has
no control for resuming an interrupted phone-number change after a reload; use
the caller API with the original stored number.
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

DEBUG logs can contain call, session, and trace identifiers. Restrict log
access and retention and use only synthetic test data. They include selected
header presence, validated UUID values,
valid W3C trace identifiers, and selected MCP `_meta` fields; unrecognized or
invalid values are omitted. Credentials, cookies, raw baggage, transcripts,
and tool argument values are not intentionally logged. Identifiers are
untrusted diagnostics, not verified caller identity, and may not be present.
The MCP receives delegated requests rather than the phone call itself.

### Gateway local configuration

To debug the gateway locally, the gateway listens on port 8000, and a local
MCP backend listens on port 8002. The tunnel exposes only the gateway. Event
Grid and ACS requests still require their normal provider tokens; only the
loopback backend connection, including call-context requests, runs without
authentication. Other processes on the same machine can access it.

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
   each service's `.env`, and stops both services on Ctrl+C. Each process
   clears inherited SureCall application settings before loading its own
   file, while retaining unrelated environment variables. It requires Azurite
   and the tunnel to be running separately. The Azure gateway container
   retains port 8001.

   For gateway troubleshooting, set `GATEWAY_LOG_LEVEL=DEBUG` in the gateway
   environment file and restart the services. Gateway DEBUG logs include an
   ephemeral per-call diagnostic ID, caller-source type and validation,
   lookup outcome, context acknowledgment, and initial audio stages. The same
   level also enables the `surecall_gateway.*` workflow modules; successful HTTP
   responses alone do not establish accepted observations or completed lookups.
   Workflow diagnostics include:

   - Checkpoint/delegation IDs, episode IDs, agent version, model response ID,
     queue/capacity/request timing, and inference usage.
   - Parsed versus accepted, unavailable, stale or ignored observations.
     Rejections use fixed reason codes (for example `question_provenance`),
     not provider error bodies or caller text. Question-provenance diagnostics
     include ID counts and timing boundaries, not question wording.
   - Changed workflow state, pending operations/checkpoints, address-component
     presence and unresolved counts, topic decisions and consecutive counts,
     and the gate blocking progress.
   - Status-context readiness, address verification outcome, open-order lookup
     start/result count/duration, selection outcome, and lookup failure stage.
   - Directive kind, event/delegation correlation, and sent/suppressed/error
     outcome. Sent does not establish that the caller heard the directive.
   - Call-control transitions and callback matching. Cleanup rejections include
     state, closed status and reason; they do not imply a transfer occurred.

   The gateway's diagnostic call ID is consistent across these application
   events. DEBUG state summaries are emitted on meaningful state changes,
   not every audio frame. Routine `httpx2` request INFO messages are suppressed;
   third-party logging is not globally switched to DEBUG. These
   application messages do not include phone numbers, names, transcripts,
   credentials, or audio by default. Token usage counts are diagnostic metadata.
   With explicit approval for a controlled test,
   `GATEWAY_LOG_CALLER_ID=true` also logs the last four digits of validated
   caller numbers at DEBUG; remove the setting after testing. Server and
   infrastructure logs can still contain sensitive identifiers, including
   media paths; restrict access and use synthetic data. Restore `INFO` after
   testing.

   Set `GATEWAY_EXPORT_LOGS=true` to also send these application log lines to
   Application Insights, where the
   [call-analysis skill](../.github/skills/call-analysis/SKILL.md) merges them
   into the call timeline. It needs
   `APPLICATIONINSIGHTS_CONNECTION_STRING`, follows `GATEWAY_LOG_LEVEL`, and
   adds ingestion volume. Server and library logs are not exported.

   For the deployed gateway, set `gateway_log_level` and `gateway_export_logs`
   in the Terraform variables and apply a separately reviewed plan after
   deploying an image containing this logging change.

3. Host the dev tunnel on port 8000 and check its `/health` endpoint. Set
   `gateway_webhook_origin` in the ignored Terraform variables file to the
   tunnel origin and apply the routing change after the local gateway is
   reachable. Calls are routed to this machine while the override is active.
   Remove the override and apply again to restore the Azure gateway.

Keep the unauthenticated backend on loopback; do not expose its port through
the tunnel. Do not route real callers to this demo.

## 6. Verify the managed configuration

Terraform manages `surecall-voice-assistant` from
[`voice/voice-assistant.yaml`](../voice/voice-assistant.yaml). Update that file
and review a Terraform plan to deploy instruction and configuration changes;
do not independently deploy the agent with another tool. The gateway uses the
version Terraform observes. Confirm it in Foundry before testing.

The voice endpoint uses `/endpoint/protocols/voice/live/sessions`. Existing
deployments may show replacement and removal of retired resources in the plan;
inspect all actions and state carefully before any separately approved apply.
The preview API and personalized spoken greeting require live verification.
A successful apply or context acknowledgment is not proof of what was spoken.
The matched demo name appears in the Foundry WebSocket URL and might be logged
by external infrastructure; check access and retention before testing.

## 7. Configure Teams Phone

Continue with [section 2 of the Teams Phone guide](teams-phone.md#2-deploy-the-calling-identity),
with separate approvals for each change. Its guided PowerShell script checks existing routes,
sets up the resource account, license, number and ACS consent, and performs
read-only verification. Between preparation and consent, configure the
review and separately approve the gateway's authenticated Event Grid route.

Review all candidate routes; an empty route inventory does not prove there is
no overlap. The gateway answers through ACS and connects to Foundry over WebSocket.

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

For the personalized greeting, first create a synthetic caller record in the
operator UI with that test phone number and a demo name. Verify the
authenticated incoming event actually supplies the number as a phone
identifier; Teams Phone payload availability has not been validated. If the
record matches uniquely, the configured greeting includes the name. A withheld,
unsupported, missing, ambiguous, or unavailable match uses a generic greeting.
On a failed context acknowledgment the gateway discards the provisional
output and retries generically with buffered input. During acknowledgment it
sends synthetic silence, not caller audio, and then replays buffered caller
audio at up to 1.25 times real-time until caught up. The input buffer is
limited to 15 seconds; overflow ends the call instead of silently dropping
audio. Catch-up was exercised with synthetic input in a Foundry session, but
real speech during catch-up remains to be verified. Test interruption and early
caller speech separately; do not infer safety behavior from these checks.

For a connectivity check, use a synthetic call through the gateway and ask
**"Check the backend connection."** The gateway invokes `check_connectivity`
and supplies the confirmed result to the voice assistant. The model may
paraphrase. A spoken success alone is not proof of a tool call.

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
caller heard. This connectivity test does not check storage health. Caller-history,
order, and safety tools remain blocked, and no transfer, hangup, or work-order
workflow is demonstrated.

## Troubleshooting and cleanup

- **MCP 401/403:** Check the API audience, gateway identity object and
  client IDs, `Surecall.Mcp` assignment, and token propagation.
  Do not disable auth to make the test pass.
- **Unhealthy backend:** Check the image pull, Table private DNS/endpoint, and
  Container App logs without exposing secrets.
- **Phone does not ring:** Check Teams account and number, ACS association and
  consent, Foundry binding, and authenticated Event Grid delivery in that order.
  Do not reassign the number or remove routes as a shortcut.
- Stop any local server and tunnel after the test. Review costs and arrange
  resource cleanup separately; do not destroy shared resources.

The experimental workflow and its required compatibility checks are described
in the [Terraform guide](../infra/README.md#infrastructure-and-dependencies).
This guide does not establish production readiness or guarantee platform
behavior.
