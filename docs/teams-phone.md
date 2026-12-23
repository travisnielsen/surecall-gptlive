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

Choose a new resource-account UPN in a verified domain of the Teams tenant and
its two-letter usage location, such as `US`. Install the PowerShell modules if
needed, after approval:

```powershell
Install-Module MicrosoftTeams -Scope CurrentUser
Install-Module Microsoft.Graph.Authentication, Microsoft.Graph.Users, `
  Microsoft.Graph.Users.Actions, Microsoft.Graph.Identity.DirectoryManagement -Scope CurrentUser
```

On sign-in the script requests `User.Read.All` and `Organization.Read.All`
for read-only checks; applying license changes requests `User.ReadWrite.All`,
`Organization.Read.All`, and `LicenseAssignment.ReadWrite.All`.

Sign in to Azure CLI with the Azure tenant and subscription. The script reads
both tenant IDs and the identity and ACS details from Terraform outputs.
Sign in to the Teams tenant when prompted. From the repository root in
PowerShell, first run a read-only proposal:

```powershell
$setup = @{
  ResourceAccountUpn = 'surecall-voice@example.com'
  PhoneNumber = '+12065550123'
  UsageLocation = 'US'
  AllowUnverifiedCrossTenant = $true
}
./tools/setup-teams-phone.ps1 @setup
```

Replace the example values. The proposal checks for possible existing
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
are not atomic. A partially created or unsynchronized account may need manual
administrator investigation. The script does not delete or silently repair it.

## 4. Bind Foundry and grant consent

1. In the intended Foundry voice agent, open **Channels > Phone numbers** and
   add the dedicated Teams number. Select the Terraform-created ACS resource
   and provide the printed **bare resource-account object GUID**. Choose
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
