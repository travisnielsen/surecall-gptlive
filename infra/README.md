# Terraform deployment

This directory manages the Azure infrastructure, identities, model
deployments, and Foundry agents for the SureCall GPT-Live demo. This guide
describes their dependencies and the sequence for building images, deploying
the gateway, and enabling call routing. Run commands from the repository root.

**Demo only:** The default gateway supports a connectivity check, not a live
work-order flow. The experimental workflow is not validated for live use and
cannot guarantee safety detection. Do not use it for real callers or emergencies.

## Deployment phases

These phases summarize the sequence; the numbered sections below explain
the inputs and approval gates. The base deployment can be reused if it
already exists.

```mermaid
flowchart TD
    A["1. Prepare access, inputs and Teams"]
    B["2. Prepare or reuse base infrastructure"]
    C["3-4. Prepare the topic and identity inputs"]
    D["5. Build images; deploy apps and Foundry"]
    E["6. Verify apps, agents, roles and routes"]
    F["7. Approve and enable call routing"]
    G["8. Approve and run a synthetic test"]

    A --> B --> C --> D --> E --> F --> G
```

Each apply needs a reviewed plan and approval. The gateway deployment does
not enable the event subscription by itself. A separate routing approval and
live-test approval are required. Review any proposed resource replacements
or deletions before applying.

Existing local Terraform variable files can contain retired settings. Remove
those settings from your own variable files if Terraform reports them as
undeclared; this repository does not update ignored local files.

## Image deployment handoff

For `bash scripts/deploy.sh --build`, the image handoff is:

```mermaid
flowchart LR
    A["Review and apply registry bootstrap"] --> B["ACR Tasks builds images"]
    B --> C["Script retrieves image digests"]
    C --> D["Review and apply full Terraform plan"]
    D --> E["Container Apps pull digest-pinned images"]
```

1. The script runs Terraform initialization and validation, then plans the
   registry bootstrap. It applies that plan only after the first `APPLY`
   confirmation. This can change Azure before the full plan is shown.
2. ACR Tasks builds the backend image from [Dockerfile](../Dockerfile) and the
   gateway image from [Dockerfile.gateway](../Dockerfile.gateway). The script
   retrieves and prints each image's digest from the registry.
3. The script passes those digests to the full plan as
   `backend_image_digest` and `gateway_image_digest` and enables the gateway
   and webhook identity. After review and the second
   `APPLY` confirmation, Terraform configures both Container Apps with
   `registry/repository@digest` image references.
4. Each Container App uses its own managed identity and ACR pull role to pull
   the configured image. Terraform also configures the apps' environment,
   identities, networking, and related Foundry resources. A successful apply
   does not establish that the apps or provider integrations are ready.

Use `--build-gateway` or `--build-backend` to build just one service. The
other service keeps the image recorded in Terraform state; if none exists,
use `--build` for the first deployment. Both switches may also be combined.
Without any build switch, the script resolves the latest tagged images for
both services. Review the complete plan in all cases: Terraform configuration
changes can still affect either app or other resources.

## Infrastructure and dependencies

Terraform deploys the existing client-delegation voice assistant, the separate
workflow voice agent, semantic observer, order matcher, and their shared text
model whenever the gateway is enabled. Configure `semantic_model_name`,
`semantic_model_version`, `semantic_model_sku`, and `semantic_model_capacity`
after verifying model availability, quota, and cost in the target region.
Provisioning these resources can incur charges. Review the entire plan before
applying; mock Terraform tests do not establish service compatibility.

The recommended compact observer candidate is `gpt-5.4-mini`, version
`2026-03-17`, with `semantic_reasoning_effort = "low"`. The selected model is
shared with the legacy order matcher; only the observer receives this reasoning
setting. Terraform records it in the observer agent definition and supplies
`FOUNDRY_POLICY_REASONING_EFFORT` to the gateway. At startup, the gateway reads
the pinned observer definition once and rejects a missing or mismatched effort.
Foundry rejects request-level reasoning overrides with `agent_reference`; the
published definition controls inference. Local gateways use that environment
variable, defaulting to `low`, as the expected published value. Change it with
Terraform and refresh the pinned agent version after publication.
See [model selection and latency validation](../docs/evaluation.md#observer-model-and-latency-tuning).

The `gateway_workflow_agents` Terraform output contains the deployed agent
names and versions. Use those versions when configuring a local gateway.
Terraform also supplies the existing
Application Insights connection string to the gateway through a Container App
secret. The gateway emits an answer span with an opaque call identifier and
shuts down its exporter with the app. When the workflow is explicitly enabled,
its observer emits inference spans and its backend requests propagate W3C
trace context to backend request spans without copying caller data into those
spans. Local tests verify this request path, not portal ingestion or
gateway-to-Foundry trace correlation. This configuration alone does not enable
the issue-intake workflow.

Deploying the agents does not enable the experimental workflow. The separate
workflow voice agent preserves the existing greeting suffix and leaves the
default voice agent unchanged. Enabling `enable_gateway_workflow` requires a
valid `gateway_transfer_number` and the semantic agent configuration. Enabling
the flag does not establish that the exact agent versions or telephony behavior
have been validated. Use an isolated route and controlled synthetic calls first;
do not route real callers or emergencies to this demo.

The gateway waits for generated prompt text and for audio through the
corresponding boundary to be sent and its estimated duration to elapse.
Explicitly timed audio uses its supplied timeline. Continuous untimed Live PCM
uses a session-relative byte-count clock, including silence and discarded
samples, with one trailing native audio chunk beyond the approximate transcript
boundary. This assumes untimed output does not omit silence. It does not
establish that the timelines align in the service, that ACS played the audio,
or that a caller heard it. Playback uses monotonic frame deadlines so send
overhead does not accumulate into a growing queue during longer calls.
After the requested boundary is sent, its estimated playback deadline is
fixed; subsequent continuous output cannot keep extending the wait.
On timeout, terminal actions may proceed without confirmed audio; an
interrupted goodbye defers hangup. A transfer callback does not establish
that a person answered. Playback-drain cancellation logs numeric target,
received/sent boundaries, clock mode, shortfall, queue depth, remaining playback
duration and generation at WARNING; success/interruption diagnostics use DEBUG.
Use these to distinguish timeline mismatch from queued audio before changing
timeouts. Observer instruction/schema changes require publishing and pinning
the updated observer version as well as restarting or redeploying the gateway.

The synthetic Foundry contract test is skipped by default. After the test agent
is provisioned, separately approve billable inference before running:

```sh
SURECALL_RUN_FOUNDRY_PROBE=1 \
SURECALL_TEST_FOUNDRY_ENDPOINT="<project-endpoint>" \
SURECALL_TEST_AGENT_NAME="<test-agent-name>" \
SURECALL_TEST_AGENT_VERSION="<test-agent-version>" \
uv run --no-sync python -m unittest tests.test_foundry_agent_live_contract -v
```

The test uses Azure CLI authentication and synthetic inputs. It spaces batches
to limit quota pressure, but may still encounter rate limits. A passing result
does not guarantee classification accuracy or safe call behavior.

The runtime observation schema now separately represents supplied, denied, and
uncertain address facts. It differs from the earlier version-6 synthetic probe
schema. One approved eight-case synthetic run against test-agent version 7
passed; it does not establish semantic or safety reliability. Future agent
updates require review and approval of the specific Terraform plan. To repeat
the billable synthetic regression with separate approval, set
`SURECALL_RUN_FOUNDRY_RUNTIME_PROBE=1` and the same endpoint, agent name, and
pinned version variables above, then run `uv run --no-sync python -m unittest
tests.test_foundry_runtime_live_contract -v`.

The local candidate can also pass a bounded expected-question category alongside
the caller utterance. This provides context for short answers, but does not
prove that a question was spoken or heard. One approved synthetic run against
the deployed `surecall-semantic-observer:1` passed eight observation cases and
seven contextual-answer cases; earlier probes against test-agent version 7
failed four contextual cases. This limited sample does not establish semantic
reliability or integrated gateway and ACS behavior. Future agent updates and
billable probes require separate approval. The additional context cases require
`SURECALL_RUN_FOUNDRY_CONTEXT_PROBE=1`, so the existing runtime probe does not
silently incur their extra requests.

With agent settings present, the gateway initializes the Project client and
interpreter at startup and closes them at shutdown. Semantic-agent settings
alone do not enable the workflow; the separately gated workflow connects the
interpreter to the relay. The safety evidence check establishes only that
quoted text appeared in the input, not that the interpretation is correct.

### Terraform file map

| Area | Configuration |
| --- | --- |
| Providers and shared resources | [providers.tf](providers.tf), [main.tf](main.tf), [variables.tf](variables.tf) |
| Registry, network, storage, and telemetry | [registry.tf](registry.tf), [networking.tf](networking.tf), [data.tf](data.tf), [observability.tf](observability.tf) |
| Backend compute and identities | [compute.tf](compute.tf), [security.tf](security.tf) |
| Foundry model and configuration | [aiservices.tf](aiservices.tf), [foundry-agents.tf](foundry-agents.tf) |
| Gateway, client-delegation agent, topic, and route | [gateway.tf](gateway.tf) |
| Optional Teams calling identity and outputs | [teams-phone.tf](teams-phone.tf), [outputs.tf](outputs.tf) |

### Identity relationships

| Identity | Purpose and access |
| --- | --- |
| Terraform deployer | Creates Azure and Entra resources and assignments; needs Foundry data-plane access and ACR build/read permissions. The subscription writer must also have Event Grid and webhook application permissions. |
| Backend managed identity | Pulls its image from ACR and accesses Table Storage using its assigned roles. |
| Gateway managed identity | Pulls its image, accesses the Foundry project and ACS, and receives the backend MCP application role. Its ACS role is broad; review it before deployment. |
| Foundry project managed identity | Publishes telemetry. It is not the gateway identity. |
| Backend API and operator applications | Expose the backend MCP and operator permissions; the operator user and browser application use separate authorization from the gateway. |
| Gateway webhook application | Defines the role assigned to the existing Event Grid service principal and the selected subscription writer for authenticated event delivery. |
| Teams calling application and Azure Bot | Connect the Teams resource account to ACS. Terraform manages the calling application and bot when enabled; the Teams resource account, number, and consent require the separate [Teams setup](../docs/teams-phone.md). |

## 1. Prepare

- Follow the [deployment prerequisites](../docs/deployment.md#1-prepare):
  tools, Azure access, model availability, quota, costs, and permissions.
  Complete the [Teams Phone prerequisites](../docs/teams-phone.md#prerequisites)
  and resource-account setup for the intended test number.
- Select the intended Azure tenant and subscription. Protect Terraform state,
  saved plans, credentials, and environment-specific variables; do not commit
  or share them.
- If `infra/terraform.tfvars` does not exist, copy
  [terraform.tfvars.example](terraform.tfvars.example) to that name. Set the
  required environment, model, identity, and networking inputs described in
  [variables.tf](variables.tf) and the
  [configuration guide](../docs/deployment.md#2-configure-terraform).

Check the configuration locally:

```sh
terraform -chdir=infra init -input=false
terraform -chdir=infra fmt -check -recursive
terraform -chdir=infra validate
terraform -chdir=infra test -filter=foundry-agents.tftest.hcl
```

## 2. Prepare or reuse the base infrastructure

If the base infrastructure is already deployed, reuse it and continue to
step 3. For a first deployment, complete the gateway inputs in step 4 before
running the standard deployment in step 5. The script bootstraps the registry
before building both images and applying the full stack. Review both plans;
the bootstrap can change Azure **before** the full plan is shown.

The full plan creates or updates the network, storage, Container Apps
environment, backend identity and app, Foundry account and project, model
deployments, monitoring, and Entra applications and assignments. It also
manages the client-delegation voice assistant in [gateway.tf](gateway.tf).
Review any proposed agent replacement or deletion before applying.

## 3. Prepare the ACS system topic

Set `enable_acs_eventgrid_topic = true` in `infra/terraform.tfvars`. First
check whether a system topic already exists for the intended ACS resource:
Azure permits only one per source. Reuse an existing Terraform-managed topic;
if an existing topic is unmanaged, resolve ownership before proceeding.
If the ACS resource is new, the full plan creates the topic after the resource.

For a new topic, include it in the full deployment plan in step 5 without
enabling the gateway subscription. Review the entire plan, including
unrelated changes; do not apply changes outside the approved scope. After
deployment, verify the topic's source and provisioning state. A topic alone
does not deliver calls.

Keep the topic flag enabled in future plans, or Terraform will propose
deleting the topic. See the
[gateway preparation guide](../docs/deployment.md#gateway-preparation-not-a-cutover).

## 4. Configure gateway and webhook identities

In `infra/terraform.tfvars`, configure:

| Input | Purpose |
| --- | --- |
| `gateway_target_raw_id` | Expected incoming ACS destination. For Teams Phone, the peer implementation documents `28:orgid:<resource-account-object-id>`. Verify the value during integration. |
| `gateway_eventgrid_client_id` | Application client ID of the existing `Microsoft.EventGrid` service principal in the Azure workload tenant. |
| `gateway_eventgrid_writer_object_id` | Object ID of the user or service principal that will apply the subscription plan. |

Terraform creates the webhook application and service principal and assigns
the Event Grid and writer application roles when the webhook identity is
enabled. The writer also needs Azure permission to create the subscription.
See [secure webhook delivery](https://learn.microsoft.com/azure/event-grid/secure-webhook-delivery).

The standard deployment creates the gateway and webhook identity together.
For a deliberately staged Terraform-only identity preparation, explicitly set
`enable_gateway = false` and review the plan; this does not create the gateway
or a route. Restore the gateway setting for the full deployment.

## 5. Deploy the gateway

With the required inputs configured and deployment approved, run:

```sh
bash scripts/deploy.sh --build
```

The script reviews and applies the registry bootstrap first, builds both
images, prints their digests, and presents a full plan. The gateway image is
built from [Dockerfile.gateway](../Dockerfile.gateway). Review both image
digests and the plan before the second `APPLY`.

The script passes `enable_gateway = true`,
`enable_gateway_webhook_identity = true`, and both image digests to
Terraform. The full plan adds the
gateway managed identity and its role assignments, webhook identity, gateway
Container App, and a separate Foundry voice agent with client delegation.
It may also update the backend to authorize the gateway identity and change
other resources already under Terraform management. The event subscription
remains disabled unless its separate flag was enabled.

The gateway agent uses the GPT-Live model deployment and `store: false`.
Terraform passes its returned agent version to the gateway. The gateway calls
the Azure backend MCP endpoint directly.

For subsequent deployments, use `bash scripts/deploy.sh --build-gateway` or
`--build-backend` to build only the changed image and keep the other
Terraform-recorded image. `bash scripts/deploy.sh` without build switches
selects the latest tagged images, which can include a declined or failed
deployment: check both printed digests. The gateway calls the Azure backend MCP
endpoint directly.

## 6. Verify before routing calls

Verify the gateway endpoint, webhook identity, Event Grid and writer role
assignments, role propagation, and the intended ACS and Teams bindings.
Inventory incoming-call routes and resolve any overlap before continuing.
Confirm the backend and gateway images and ingress, the Foundry project and
model deployments, and the gateway's client-delegation agent version. The
`gateway`, `gateway_webhook`, `backend_mcp_endpoint`, and Foundry outputs
provide deployment references; protect any sensitive values in state and
plans. The gateway's `/health` endpoint indicates liveness only; it does not
prove provider connectivity, authenticated Event Grid delivery, or call
readiness.

The gateway's ACS role matches the peer project but also permits ACS resource
deletion and key management. Review that scope and its implications before
deploying. Follow the
[Teams bridge checklist](../docs/teams-phone.md#client-delegation-bridge-cutover)
for the complete checks.

## 7. Enable the incoming-call subscription

After the gateway and identity are ready and the route change is separately
approved, set `enable_gateway_event_subscription = true` in
`infra/terraform.tfvars`. Keep the topic and webhook identity enabled, and
keep the gateway and image-digest inputs in the deployment plan. The
subscription writer must be the principal applying the plan.

Review and apply a fresh **full** plan; for example, use
`bash scripts/deploy.sh` after checking the image digests and both
approval prompts. Terraform creates an Entra-authenticated `/events`
subscription for `Microsoft.Communication.IncomingCall`, filtered to
`gateway_target_raw_id`. Verify subscription validation, authentication, and
the absence of overlapping call consumers. Terraform dependencies alone do
not prove the webhook is ready.

Keep `enable_gateway_event_subscription = true` in later plans while the
route should exist. Removing it proposes deleting the subscription.

## 8. Test and retire old resources

With separate approval, place a synthetic test call and follow the
[bridge test procedure](../docs/teams-phone.md#client-delegation-bridge-cutover):
verify bidirectional audio, interruption, authenticated delivery, and the
correlated backend connectivity check. A successful health check or spoken
response alone does not prove integration or safety.

If no event arrives, check routing and the expected target independently.
The Event Grid target filter prevents unmatched events from reaching the
gateway, so silence does not verify the configured `rawId`.

When updating an existing deployment, review the Terraform plan for removal
of retired resources and replacement of the gateway agent. Applying the plan
and changing call routes require separate approval.
