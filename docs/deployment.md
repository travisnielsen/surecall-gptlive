# Deploy and test the SureCall demo

This guide covers Terraform-managed infrastructure and Foundry agents, Teams
Phone, and an optional local MCP server. Run commands from the repository root.
The Azure setup is a candidate and has not been validated end to end.

**Demo only:** Use isolated resources, a dedicated test number, and synthetic
data. Hosted MCP tools currently return `call_context_unavailable`; caller
lookup, work-order operations, safety recording, transfer, and hangup are not
working. Prompts cannot guarantee safety detection, truthful speech, or that a
transfer announcement is heard. Do not use this for real callers or emergencies.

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
- Have an existing Azure Container Registry and an RBAC-enabled Key Vault.
  Securely create a random diagnostic key of at least 32 ASCII characters in
  Key Vault; use its secret URI, not its value, in Terraform. Ensure the
  Container App can reach both resources.
- Confirm permissions to create Azure resources, custom role definitions and
  role assignments, Entra app registrations and Foundry connections. The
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

## 2. Publish the backend image

After registry-write approval, build the image from the repository root:

```sh
az acr build --registry <registry-name> --image surecall-gptlive:<unique-tag> .
az acr repository show --name <registry-name> \
  --image surecall-gptlive:<unique-tag> --query digest -o tsv
```

Record the digest and use the immutable image reference
`<registry-server>/surecall-gptlive@<digest>` in step 4. This registry
is an existing dependency; the Terraform does not create it.

## 3. Choose the MCP endpoint

For Azure, use `mcp_mode = "azure"` (the default) and skip to step 4.
For local debugging, start a [dev tunnel](https://learn.microsoft.com/azure/developer/dev-tunnels/get-started)
before Terraform and keep it open:

```sh
devtunnel login
devtunnel host -p 8000
```

Record its HTTPS URL. Tunnels are private by default, and Foundry is a
noninteractive client. A private tunnel's `X-Tunnel-Authorization` alongside
Foundry project-managed identity has not been verified. If separately approved
for an isolated test, use `devtunnel host -p 8000 --allow-anonymous` instead;
the backend must still enforce Entra authentication. Never tunnel
`AUTH_MODE=disabled`, credentials, or real data. The tunnel also exposes
unauthenticated health endpoints and operator page assets and configuration.
The local server starts in step 5 after Terraform supplies its identity IDs.

## 4. Plan and deploy

Fill in the ignored `infra/terraform.tfvars` using
[`infra/variables.tf`](../infra/variables.tf). Check the subscription, resource
group, location, ACS data location, model settings, operator object ID, existing
registry and Key Vault IDs, image reference, secret URI, and a nonsecret
diagnostic run label. Choose nonoverlapping VNet ranges. For native Teams
Phone, set Foundry public network access to enabled; verify that no other
network-isolation setting prevents the phone channel. Set `mcp_mode = "local"`
and `devtunnel_url = "https://<tunnel-host>"` for the tunnel, or
`mcp_mode = "azure"` to use the Container App. The URL may include `/mcp`;
it must not contain credentials, a port, a query, or a fragment.

Terraform creates a VNet-integrated Container App, private-only Table Storage
with private DNS, a Foundry resource and project, model deployments, an ACS
resource, telemetry, the authenticated MCP connection, and both agent versions.
The Container App is deployed in **both** modes; `backend_mcp_endpoint` always
reports its URL, while `foundry_mcp_endpoint` reports the selected URL. Foundry
also has an inbound private endpoint; its MCP connection uses public HTTPS.
For the guided Teams setup, add these values to `infra/terraform.tfvars`:

```hcl
enable_teams_phone_identity               = true
teams_phone_azure_tenant_id                = "<azure-tenant-id>"
teams_phone_teams_tenant_id                = "<teams-tenant-id>"
allow_unverified_cross_tenant_experiment   = true
```

Use the Azure tenant containing Foundry and ACS and the separate Teams tenant
containing the service number. Terraform creates the multitenant calling app
registration, its Azure-tenant service principal, the single-tenant Azure Bot,
and its Teams channel. Review the plan and the
[Teams prerequisites](teams-phone.md#prerequisites). Terraform does not create
a Teams resource account or Foundry phone binding.

```sh
terraform -chdir=infra init
terraform -chdir=infra validate
terraform -chdir=infra plan -out=tfplan
```

The Terraform runner must be able to reach the Foundry project data-plane
endpoint; private-only deployments require an appropriately connected runner.
Review the plan, cost, existing-resource permissions, networking, and any
replacement or deletion. Protect the saved plan and state. **Only after explicit
approval**, apply the reviewed, still-current plan:

```sh
terraform -chdir=infra apply tfplan
terraform -chdir=infra output
```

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

Copy the [backend environment template](../.env.example) without overwriting an
existing `.env`:

```sh
(umask 077; cp -n .env.example .env)
terraform -chdir=infra output foundry_project_identity
terraform -chdir=infra output backend_api_audience
terraform -chdir=infra output backend_operator_browser_client_id
```

Edit the placeholders using these outputs and the tenant ID. The project
identity's object and client IDs are distinct. Keep `AUTH_MODE=entra`.
For exported local spans, set `APPLICATIONINSIGHTS_CONNECTION_STRING`,
`DIAGNOSTIC_HMAC_KEY`, and `DIAGNOSTIC_RUN_LABEL` using an approved secret
source. The operator page needs no separate environment file.

The application does not load `.env` automatically. In a separate terminal:

```sh
set -a
. ./.env
set +a
PYTHONPATH=src uv run --locked uvicorn surecall.api.app:app_from_environment \
  --factory --host 127.0.0.1 --port 8000 --no-access-log --no-proxy-headers
```

Keep the server and tunnel running. If first-time agent creation requires the
local server to be reachable before identity outputs exist, bootstrap with
`mcp_mode = "azure"`, start the local backend, then change to `"local"` and
review and apply a new plan. This potential requirement remains unverified.

## 6. Verify the managed configuration

Terraform manages the `surecall-mcp` connection, `surecall-policy` prompt agent,
and `surecall-voice` GPT-Live agent. It passes the selected URL, managed identity
audience, model deployment names, and policy version between them. The policy
agent allowlists six tools and disables interactive approval for this isolated
demo. Do not separately deploy these agents with `azd`, the portal, or the SDK.

Inspect the connection target, authentication and audience, policy tools and
model, and voice `live` model and delegation in Foundry. Compare them with
`foundry_mcp_endpoint`, `backend_api_audience`, `foundry_policy_agent_version`,
and `foundry_voice_agent_version` from Terraform. The voice endpoint must use
`/endpoint/protocols/voice/live/sessions`. Keep a single deployment writer:
Terraform reads Foundry's latest version after writing, which is not an atomic
receipt, so verify the exact versions before testing.

The Terraform voice instructions come from [`voice/azure.yaml`](../voice/azure.yaml);
its candidate `model.id` and `agentVersion` are **not** deployment inputs.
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

Connect the Terraform-created Application Insights resource to the Foundry
project's **Traces** page. Keep recording, conversation storage, and sensitive
content capture disabled unless separately approved. After approval, first use
the Foundry voice playground with synthetic input. Then place one controlled
call from an approved test phone to the dedicated number.

Check whether the agent delegates and whether the backend receives an MCP
request. In workspace-based Application Insights / Log Analytics, inspect:

```kusto
AppDependencies
| where TimeGenerated > ago(1h)
| where Name in ("mcp_request", "report_hazard")
| project TimeGenerated, Name, OperationId, Id, ParentId, Properties
| order by TimeGenerated asc
```

The request span records selected header **presence** and a keyed fingerprint
of a valid incoming trace ID, not raw headers or tool arguments. Compare it
with independently obtained Foundry call-record evidence using the same
diagnostic key; a match is an observation, **not** proof of call identity.
Missing spans or metadata are inconclusive. `report_hazard` means an attempted
hazard report; `surecall.transfer=not_attempted` means no transfer occurred.
Foundry traces and provider call records are separate sources; inspect their
access and privacy settings before use.

**Expected result:** connectivity and diagnostics may be observed, but all MCP
tools remain blocked and no transfer, hangup, caller lookup, or work-order
workflow is demonstrated. Do not interpret a request, trace, or spoken
announcement as proof of a successful transfer or human answer.

## Troubleshooting and cleanup

- **MCP 401/403:** Check the connection audience, project identity object and
  client IDs, `Surecall.Mcp` assignment, token propagation, and tunnel access.
  Do not disable auth to make the test pass.
- **Unhealthy backend:** Check the image pull, Key Vault role and reachability,
  Table private DNS/endpoint, and Container App logs without exposing secrets.
- **Phone does not ring:** Check Teams account and number, ACS association and
  consent, Foundry binding, and authenticated Event Grid delivery in that order.
  Do not reassign the number or remove routes as a shortcut.
- Stop any local server and tunnel after the test. Review costs and arrange
  resource cleanup separately; do not destroy shared resources.

This guide does not establish production readiness or guarantee platform
behavior. Resolve trustworthy per-call association and the remaining workflow
guards before enabling protected voice operations.
