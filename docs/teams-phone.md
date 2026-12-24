# Teams Phone setup

This procedure prepares a dedicated Teams resource account and service number,
connects them to ACS and Foundry, and verifies the configuration. Complete
section 1, then follow the [deployment guide](deployment.md) through step 6
before returning to section 2.

**Demo only:** Use isolated resources and synthetic data. Protected voice
tools, including work-order creation and transfers, remain disabled. Do not
use this agent for real callers or emergencies.

## Prerequisites

- Approvals for provisioning, number assignment, Foundry binding and secure
  delivery, ACS consent, and test calls. Use dedicated resources, not shared
  accounts, numbers, bots, or event routes.
- Two tenants: an Azure tenant for Foundry, ACS, the calling application, and
  the bot; and a Teams tenant for the subscription, service number, and
  resource account. The Foundry project requires public network access; see the
  [current telephony limitations](https://learn.microsoft.com/azure/foundry/agents/how-to/voice-agent-telephony-channels).
- Licensing:
  - A Microsoft 365 or Office 365 subscription with Teams and Teams Phone
    capability. Teams Phone may be included in the subscription or require an
    add-on; confirm eligibility with your licensing administrator.
  - One **Microsoft Teams Phone Resource Account** license for the new
    account; section 1 explains how to obtain it.
  - If acquiring a number from Microsoft, at least one Calling Plan license
    assigned in the tenant. A Calling Plan is not generally required on an
    inbound-only resource account; confirm the requirements for your agreement
    and connectivity. Toll-free numbers and outbound calls or external
    transfers may require additional funding or licensing.
- The Azure operator needs permissions to create the Terraform resources and
  read the application, service principal, bot, ACS resource and Event Grid
  subscriptions. Subscription-wide Event Grid read access is needed for the
  route inventory. A Teams administrator must have resource-account and number
  management permissions; a licensing administrator must be able to update the
  account and assign licenses. Graph delegated permissions may require admin
  consent.
- PowerShell 7+, Azure CLI, Terraform, `uv`, MicrosoftTeams PowerShell **7.5+**,
  and the Microsoft Graph PowerShell modules listed in section 3.

## Client-delegation bridge cutover

This is a future, separately approved operation, not part of local tests or
gateway deployment. The bridge only supports a synthetic connectivity check;
it cannot handle real work orders, emergency handoff, or guaranteed safety
detection.

1. Inventory both tenants: tenant and subscription IDs, service number,
   resource-account object ID and license, calling application and service
   principals, Azure Bot and calling webhook, ACS association and consent.
   Record the existing Foundry phone connection, every incoming-call Event Grid
   subscription's resource ID, source, filters, destination and
   authentication. An empty inventory does not prove that no route exists.
2. Verify the source ACS resource and document the expected incoming `to.rawId`
   and event schema; an unobserved target remains an integration-test risk.
   Verify gateway public URL, webhook v2-token application, Event Grid service
   principal and subscription-writer authorization. Resolve and verify the ACS
   Call Automation managed-identity permissions described in the
   [deployment guide](deployment.md#gateway-preparation-not-a-cutover).
   Confirm Foundry agent version, role assignments, no ACS recording, telemetry
   retention, `store: false` and synthetic-only data. `/health` is not proof
   of integration readiness.
3. Before switching, inspect the full set of possible consumers and filters.
   Stop if any route, binding, destination, authentication, or ownership is
   ambiguous, or if both native and gateway routes could answer the same call.
   Changing the Event Grid subscription and Foundry phone connection may not
   be the only necessary change; verify rather than assume.
4. With separate route-change approval and a maintenance window, enable the
   Terraform-managed gateway subscription as described in the
   [deployment guide](deployment.md#gateway-preparation-not-a-cutover).
   Do not create overlapping consumers. Recheck the single intended active
   route and authenticated subscription validation. Do not alter Teams, ACS,
   Bot, number or consent unless independently determined necessary and
   approved.
5. With separate live-test approval, place a synthetic Teams call. Observe
   bidirectional audio and interruption, say "check backend connection", and
   correlate the gateway's actual MCP invocation and confirmed backend result.
   Match the generated `correlation_id` in the gateway's connectivity-check
   completion log with the backend's connectivity-check execution log. This
   identifier is diagnostic only, not a call identity or authorization input.
   Test backend denial/unavailability and observe the response where
   authorized. A backend response or appended commentary does not prove what
   was heard, and this test does not establish safety or truthfulness. The
   current gateway does not propagate a cross-service trace for the check;
   establish sufficient correlation before relying on this acceptance step.
6. On ambiguity, overlap, dropped calls, authentication errors or unexpected
   behavior, stop testing and resolve the issue before continuing. Static
   route configuration and in-memory deduplication do not guarantee
   exactly-once delivery.

## 1. Prepare licensing and a service number

With the required approvals, ask a Microsoft 365 and Teams administrator to
perform these steps in the **Teams tenant**:

1. In the [Microsoft 365 admin center](https://admin.microsoft.com), open
   **Billing > Your products** and check for an available **Microsoft Teams
   Phone Resource Account** license. If needed, obtain one through your normal
   purchasing channel. For web-direct purchases, search **Marketplace > All
   products** for the license and complete the order, even if it costs zero.
   Do not assign Teams Phone Standard to the resource account.
2. In the [Teams admin center](https://admin.teams.microsoft.com), open
   **Voice > Phone numbers**. Use an unassigned, activated service number or
   select **Add** to acquire one. For a Microsoft number, name the order,
   select **From Operator**, choose the country or region, select a
   voice-application number type such as **Auto attendant (Toll)** or
   **Call queue (Toll)**, and select Microsoft as the operator. Search for a
   number and complete the order. Operator Connect and Direct Routing service
   numbers are alternatives. The number must support voice application
   assignment; a user number is not sufficient. Record it in E.164 format,
   such as `+12065550123`.
3. Leave the number unassigned. Do **not** create an Auto attendant or Call
   queue resource account in the portal: this integration requires an account
   associated with the calling application. The script in section 3 creates,
   licenses, and assigns the number to it.

See Microsoft's [resource-account licensing](https://learn.microsoft.com/microsoftteams/teams-add-on-licensing/virtual-user)
and [service-number acquisition](https://learn.microsoft.com/microsoftteams/getting-phone-numbers-for-your-users)
guidance for availability and current requirements.

## 2. Deploy the calling identity

If the [deployment guide](deployment.md) was applied with the Teams tenant
settings, continue to section 3. Otherwise, configure the two tenant IDs and
calling identity settings described in deployment step 4, then review and
apply the plan. Terraform creates a multitenant calling app registration and
service principal, a single-tenant Azure Bot, and its Teams calling channel in
the Azure tenant. It does not adopt existing identities; bot names must be
globally unique.

Terraform does not create an app secret. Do not create or expose one without
establishing that the integration needs it.

## 3. Prepare the account and number

The setup script discovers the **Teams tenant's verified initial domain**
through Microsoft Graph and uses `surecall-voice@<initial-domain>` as the
resource-account UPN. It prints the UPN before making changes and uses the
same rule for each phase and rerun. Terraform does not output the UPN.
Choose the account's two-letter usage location, such as `US`.

Install the PowerShell modules if needed, after approval:

```powershell
Install-Module MicrosoftTeams -Scope CurrentUser
Install-Module Microsoft.Graph.Authentication, Microsoft.Graph.Users, `
  Microsoft.Graph.Users.Actions, Microsoft.Graph.Identity.DirectoryManagement -Scope CurrentUser
```

On sign-in the script requests `Domain.Read.All` to discover the initial
domain, `User.Read.All` and `Organization.Read.All` for read-only checks;
applying license changes requests `User.ReadWrite.All`,
`Organization.Read.All`, and `LicenseAssignment.ReadWrite.All`. Delegated
permissions may require administrator consent.

Select the Terraform deployment's Azure subscription in Azure CLI. From the
repository root in PowerShell, run:

```powershell
$voiceAgentAzureDeployment = terraform -chdir=infra output -json teams_phone_identity | ConvertFrom-Json
az account set --subscription $voiceAgentAzureDeployment.subscription_id
```

If the subscription is not available in Azure CLI, first run
`az login --tenant $voiceAgentAzureDeployment.azure_tenant_id`, then repeat the
`az account set` command. The script checks the active Azure tenant and
subscription against the Terraform output; Teams and Microsoft Graph sign-ins
are separate and may use a different tenant.

The script reads both tenant IDs and the calling application, bot, and ACS
details from `teams_phone_identity`. The output is `null` when the optional
Teams calling identity is disabled. Sign in to the Teams tenant when prompted.
From the repository root in PowerShell, first run a read-only proposal:

```powershell
$setup = @{
  PhoneNumber = '+12065550123'
  UsageLocation = 'US'
  AllowUnverifiedCrossTenant = $true
}
./tools/setup-teams-phone.ps1 @setup
```

On Linux, Teams PowerShell uses device-code sign-in; follow its prompts using
the Teams tenant account. The Teams session is reused within each setup run,
with the tenant rechecked before guarded operations. Microsoft Graph may
require a separate sign-in. If your organization blocks device-code
authentication, contact your administrator or run the setup from a supported
Windows environment.

Replace the example phone number and usage location. Omit
`AllowUnverifiedCrossTenant` when both resources are in the same tenant;
otherwise use it only after reviewing the cross-tenant configuration. To use
a different UPN, add `ResourceAccountUpn = 'existing-account@example.com'`
to `$setup` and use the same override in all phases. An explicit UPN also
skips domain discovery. If automatic discovery
fails, check Graph permissions and tenant context; the script will not choose
an arbitrary domain.

The proposal checks for possible existing
IncomingCall event routes and validates the calling identity. It does not create
the account or preview changes that require an existing account. If it reports
candidate routes, stop and have an administrator inspect their filters and
destinations. An empty inventory does not prove that no conflicting route exists.
After reviewing candidates, add `-ReviewedExistingRoutes` to the following
command. Do not modify or delete existing routes as a shortcut.

With approval, run:

```powershell
./tools/setup-teams-phone.ps1 @setup -Apply
```

The script creates and associates the account with ACS, synchronizes it, then
sets its usage location and license and assigns the service number. Each
mutation requires a separate typed confirmation. Existing matching resources
are left unchanged; conflicting bindings, licenses, and number assignments
stop the script. The number must be activated and capable of voice application
assignment; on a rerun it may already be assigned to this account. The script
prints the bare resource-account object ID and ACS resource ID for Foundry.

To check the results in the portals, find the account under **Voice > Resource
accounts** in Teams admin center and under **Users > Active users** in Microsoft
365 admin center. Verify the number, usage location, and resource-account
license. Do not change the account type to Auto attendant or Call queue.

Provisioning and license changes can take time to propagate. If a step fails,
stop and inspect the account and assignment before rerunning; checks and writes
are not atomic. The script does not delete or silently repair a partial account.

If account creation succeeded but the account is not associated with ACS,
inspect its UPN, object ID, application ID, and ACS association first. Then
use its verified object ID to review and resume the association:

```powershell
$resumeAccountId = '<resource-account-object-guid>'
./tools/setup-teams-phone.ps1 @setup -ResumeResourceAccountObjectId $resumeAccountId
./tools/setup-teams-phone.ps1 @setup -ResumeResourceAccountObjectId $resumeAccountId -Apply
```

The script checks the object ID, UPN, application and empty ACS association,
then asks for `RESUME` before associating and synchronizing the account. It
does not create another account. Later license and number changes require their
own confirmations. If the account is already associated or another check
fails, stop and investigate rather than repeating an uncertain mutation.

## 4. Bind Foundry and grant consent

1. In the intended Foundry voice agent, open **Channels > Phone numbers** and
   add the dedicated Teams number. Select the Terraform-created ACS resource
   and provide the **Foundry resource-account object ID** GUID printed by the
   section 3 script. Choose
   **Automatic configuration** for secure incoming-call delivery, after
   approval for its Event Grid and webhook changes. Foundry receives the call;
   the MCP server does not. If automatic setup is unavailable, follow
   Microsoft's [secure customer-managed webhook guidance](https://learn.microsoft.com/azure/event-grid/secure-webhook-delivery);
   do not disable authentication.
2. Check ACS consent, then grant it only after approval:

   ```powershell
   ./tools/setup-teams-phone.ps1 @setup -Phase Consent
   ./tools/setup-teams-phone.ps1 @setup -Phase Consent -Apply
   ```

   The script checks the exact tenant and account, prompts securely for the ACS
   access key, and requires a separate `CONSENT` confirmation before a new
   assignment. Never paste the key into a command, file, chat, or source code.
   The script refuses to overwrite a conflict. The documented ACS
   [quickstart](https://learn.microsoft.com/azure/communication-services/quickstarts/tpe/teams-phone-extensibility-access-teams-phone)
   and working peer use `teamsResourceAccount`, whereas the
   [REST reference](https://learn.microsoft.com/rest/api/communication/identity/teams-extension-operations/upsert-assignment?view=rest-communication-identity-2025-06-30)
   specifies `resourceAccount`. This discrepancy and live response behavior
   remain unverified; inspect a failed or uncertain assignment before retrying.
3. Run the read-only verification:

   ```powershell
   ./tools/setup-teams-phone.ps1 @setup -Phase Verify
   ```

   It checks the account, license, number, consent, and possible routes. Review
   all reported routes, including Foundry's newly created one. Separately
   inspect the Foundry phone binding, generated incoming-call URL, and
   authenticated Event Grid delivery: the script cannot verify those settings
   or prove route exclusivity.

Only after separate approval, continue with the controlled synthetic test in
the [deployment guide](deployment.md#8-test-and-inspect).

## Troubleshooting

If the phone does not ring, check the account and number, ACS association and
consent, Foundry binding, and authenticated event delivery in that order. Do
not reassign a number, delete a route, or repeat an uncertain mutation without
inspection. See the [Microsoft Teams Foundry walkthrough](https://learn.microsoft.com/microsoftteams/aa-cq-direct-foundry)
for current roles and portal screens.
