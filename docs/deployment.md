# Deploy the voice demo

Deploy the Azure resources, set up a Teams Phone number, and route its calls to
the voice agent. Run commands from the repository root. To run the services on
your machine, see [development](development.md).

**Demo only:** Use synthetic data and a dedicated test number. The agent cannot
guarantee safety detection or emergency handoff, so don't use it for real
callers or emergencies.

## 1. Prerequisites

**Tools:** Terraform 1.11+, Azure CLI, `uv`, Node.js 26+, PowerShell 7+, and
the modules below. The [setup script](development.md#2-run-the-setup-script)
checks the tools and installs the modules.

```powershell
Install-Module MicrosoftTeams -MinimumVersion 7.5.0 -Scope CurrentUser
Install-Module Microsoft.Graph.Authentication, Microsoft.Graph.Users, `
  Microsoft.Graph.Users.Actions, Microsoft.Graph.Identity.DirectoryManagement -Scope CurrentUser
```

**Tenants:** An Azure tenant hosts Foundry, ACS and the applications. The phone
number lives in a Teams tenant, which can be the same one or a different one.

**Permissions:**

- Azure: create resources, custom roles, role assignments, app registrations
  and ACR builds, plus Foundry User on the resource group or above.
- Teams: manage resource accounts and phone numbers, assign licenses, and
  consent to the Graph permissions the setup script requests.

**Models:** Check regional availability and quota for the GPT-Live and call
observer models.

**Phone number** (in the Teams tenant):

1. In the [Microsoft 365 admin center](https://admin.microsoft.com), get a free
   **Microsoft Teams Phone Resource Account** license. The tenant also needs
   Teams Phone, and a Calling Plan license if Microsoft provides the number.
2. In the [Teams admin center](https://admin.teams.microsoft.com), under
   **Voice > Phone numbers**, get a service number, such as an
   **Auto attendant (Toll)** number. Leave it unassigned, and don't create a
   resource account in the portal.

See [resource account licensing](https://learn.microsoft.com/microsoftteams/teams-add-on-licensing/virtual-user)
and [getting service numbers](https://learn.microsoft.com/microsoftteams/getting-phone-numbers-for-your-users).

## 2. Configure

```sh
az login --tenant <azure-tenant-id>
az account set --subscription <subscription-id>
cp -n infra/terraform.tfvars.example infra/terraform.tfvars
```

Edit `infra/terraform.tfvars`. All settings are described in
[variables.tf](../infra/variables.tf); these need attention:

| Variable | Value |
| --- | --- |
| `enable_teams_phone_identity` | `true` |
| `teams_phone_teams_tenant_id` | Teams tenant ID, if it differs from the Azure tenant |
| `backend_operator_user_object_id` | `az ad signed-in-user show --query id -o tsv` |
| `gateway_transfer_number` | E.164 number that receives danger transfers |
| `gateway_eventgrid_client_id` | `az ad sp list --display-name Microsoft.EventGrid --query "[0].appId" -o tsv` |
| `gateway_eventgrid_writer_object_id` | Object ID of whoever runs Terraform, often the same as the operator |
| `gateway_target_raw_id` | `pending` for now; you set the real value in step 5 |

Terraform state and saved plans contain secrets. Don't share them.

## 3. Deploy

```sh
bash scripts/deploy.sh --build
```

The script builds both container images and applies the full stack. Review
each plan before typing `APPLY`. Azure allows one Event Grid system topic per
ACS resource, so import an existing one first.

Later deployments:

| Command | Images deployed |
| --- | --- |
| `bash scripts/deploy.sh --build` | Rebuilds both |
| `bash scripts/deploy.sh --build-gateway` | Rebuilds the gateway only |
| `bash scripts/deploy.sh --build-backend` | Rebuilds the backend only |
| `bash scripts/deploy.sh` | Latest tagged images; check the printed digests |

The gateway and backend share a contract. If it changes, end active calls and
use `--build`.

Terraform also publishes the agents from [voice/](../voice/), so change them
there rather than in the Foundry portal.

For the operator page, grant admin consent for the `backend_operator_scope`
output to the `backend_operator_browser_client_id` application. Then open the
`backend_operator_page` URL and sign in as the operator.

## 4. Set up Teams Phone

The [setup script](../tools/setup-teams-phone.ps1) creates the resource account
(`voice-assistant@<initial-domain>`), licenses it, assigns the number and links
it to ACS. It asks for confirmation before each change. In PowerShell:

```powershell
$deployment = terraform -chdir=infra output -json teams_phone_identity | ConvertFrom-Json
az account set --subscription $deployment.subscription_id

$setup = @{
  PhoneNumber   = '+12065550123'
  UsageLocation = 'US'
}
# Two tenants only:
$setup.AllowUnverifiedCrossTenant = $true

./tools/setup-teams-phone.ps1 @setup            # preview
./tools/setup-teams-phone.ps1 @setup -Apply     # account, license, number
./tools/setup-teams-phone.ps1 @setup -Phase Consent -Apply
./tools/setup-teams-phone.ps1 @setup -Phase Verify
```

- If the preview lists existing call routes, review them, then add
  `-ReviewedExistingRoutes` to the `-Apply` command.
- The consent phase prompts for the ACS access key. Paste it only at that
  prompt.
- Note the **Gateway target raw ID** the script prints.
- License and account changes can take a while to propagate. If a step fails,
  check the account before rerunning.
- If the account was created but not linked to ACS, rerun with
  `-ResumeResourceAccountObjectId <object-id>`.

## 5. Route calls to the gateway

Event Grid delivers incoming calls to the gateway and checks that the gateway
responds when the subscription is created. That is why this comes last.

1. Set `gateway_target_raw_id` to the value from step 4, then run
   `bash scripts/deploy.sh`. Note the two image digests it prints.
2. When the gateway is running, set
   `enable_gateway_event_subscription = true` and apply with those digests:

   ```sh
   terraform -chdir=infra apply \
     -var="backend_image_digest=<backend-digest>" \
     -var="gateway_image_digest=<gateway-digest>"
   ```

Keep the setting `true`, or a later apply removes the subscription. Don't add a
Foundry phone binding or another route for the same number.

## 6. Test

1. On the operator page, add a synthetic customer with your test phone number,
   and a work order.
2. Call the number. Check the personalized greeting, address verification, the
   work order status and interruption.
3. Confirm results on the operator page. A spoken confirmation alone doesn't
   prove anything was saved.

To review a call's timeline, use the
[call-analysis skill](../.github/skills/call-analysis/SKILL.md) or the Foundry
project's **Traces** page. Viewing traces needs **Log Analytics Reader** on
Application Insights. Traces can include prompts and tool arguments.

## Logging

Set the log level to `DEBUG` to investigate, then restore `INFO`.

| Setting | Local (`.env`) | Azure (`terraform.tfvars`) |
| --- | --- | --- |
| Gateway log level | `GATEWAY_LOG_LEVEL` | `gateway_log_level` |
| Backend log level | `LOG_LEVEL` | `backend_log_level` |
| Send gateway logs to Application Insights | `GATEWAY_EXPORT_LOGS` | `gateway_export_logs` |

Local log export also needs `APPLICATIONINSIGHTS_CONNECTION_STRING`. Logs can
contain call identifiers. `GATEWAY_LOG_CALLER_ID=true` also logs the
last four digits of caller numbers.

## Call recording

Set `gateway_record_calls = true` (off by default; local: `GATEWAY_RECORD_CALLS`)
and deploy. The gateway then waits for ACS to report the call connected, starts
recording it, and holds the greeting until a `RecordingStateChanged` callback says
recording is active. It waits at most 8 seconds in total; if recording fails, the
call continues unrecorded. A second Event Grid subscription on the ACS system topic
reports the finished file, and the gateway logs its download address. ACS deletes
the file after 24 hours; no storage account is used. Recording continues after a
transfer until the call ends.

To download it, keep `gateway_export_logs = true` and follow
[the call-analysis skill](../.github/skills/call-analysis/SKILL.md#download-the-acs-recording).
Your Azure CLI sign-in needs access to the ACS resource, such as
**Communication and Email Service Owner**.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Phone doesn't ring | Number and account, ACS consent, Event Grid subscription, `gateway_target_raw_id` |
| Gateway won't start | Agent versions, gateway role assignments, container logs |
| Backend 401 or 403 | API audience, gateway identity, `Mcp.Invoke` assignment |
| Operator page denied | `Operator.Manage` assignment and consent, then sign in again |
| Backend unhealthy | Image pull, Table private endpoint and DNS, container logs |
| Generic greeting | Caller number matches exactly one customer |

A healthy `/health` response only means the service is running.
