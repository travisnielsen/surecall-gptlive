# Voice demo architecture

**Status:** The client-delegation bridge is implemented locally but has not
been deployed or validated with a live call. Terraform defines an optional
gateway and a separate Foundry voice agent; it does not switch the existing
native phone route. Deployment, cutover, and live testing require separate
approval. Use synthetic data only; this demo is not suitable for real callers
or emergencies.

## Client-delegation bridge

The diagram shows the intended route after a separately approved cutover, not
an active or verified deployment. The existing Teams resource account, Azure
Bot, ACS resource, and Event Grid infrastructure are intended to be reused,
subject to route and cross-tenant verification.

```mermaid
flowchart LR
  Caller["Synthetic test caller"]
  Teams["Teams Phone<br/>resource account"]
  Bot["Azure Bot + ACS<br/>calling integration"]
  Events["Event Grid<br/>incoming-call route"]
  ACS["ACS Call Automation<br/>callbacks + audio streaming"]

  subgraph Apps["VNet-integrated Container Apps environment"]
    Gateway["Gateway Container App<br/>surecall_gateway<br/>provider auth, call lifecycle,<br/>PCM relay and client delegation"]
    Backend["Backend Container App<br/>surecall_backend<br/>MCP + operator API and UI"]
  end

  subgraph Foundry["Microsoft Foundry"]
    Live["GPT-Live voice agent<br/>client delegation<br/>store: false"]
    Native["Existing native voice agent<br/>managed-agent delegation"]
    Policy["Managed prompt agent<br/>MCP project connection"]
    Native -->|"managed delegation"| Policy
  end

  Operator["Operator browser<br/>Entra sign-in"]
  Table["Azure Table Storage<br/>private endpoint + DNS"]
  Identity["Distinct gateway managed identity<br/>ACS, Foundry and MCP access"]
  Insights["Application Insights"]
  Logs["Log Analytics workspace"]

  Caller --> Teams --> Bot --> Events
  Events -.->|"proposed authenticated<br/>incoming-call delivery"| Gateway
  Gateway <-->|"answer / callbacks;<br/>bidirectional audio"| ACS
  Gateway <-->|"paced PCM +<br/>delegation events / commentary"| Live
  Gateway -->|"HTTPS MCP; managed identity<br/>check_connectivity only"| Backend
  Events -.->|"existing native route;<br/>retain until approved cutover"| Native
  Policy -->|"HTTPS MCP; Foundry<br/>project identity"| Backend
  Operator -->|"HTTPS; delegated Entra token"| Backend
  Backend -->|"operator data + session state"| Table
  Identity -.->|"authorizes gateway access"| Gateway
  Gateway -.->|"container logs"| Logs
  Backend -.->|"diagnostic spans"| Insights
  Insights --> Logs
```

Only one incoming-call route should answer a call. Do not assume that changing
the Event Grid subscription and Foundry phone connection is sufficient:
inventory both tenants and verify route ownership, filters, authentication,
and rollback before any switch. See the
[Teams cutover procedure](teams-phone.md#client-delegation-bridge-cutover).

## Gateway and delegation

The gateway validates Event Grid delivery separately from ACS callbacks and
media WebSockets. It admits one call at a time, answers through ACS Call
Automation, and relays bidirectional audio to a pinned client-delegation voice
agent. Input PCM is paced, including silence. Interruption is a best-effort
heuristic and requires live verification. Call correlation and duplicate
detection are in memory, so they do not guarantee exactly-once behavior
across restarts.

Client-delegation events identify the delegation but do not contain the task
text. The gateway matches bounded recent transcript fragments against a narrow
set of connectivity-check phrases. It calls the real MCP
`check_connectivity` tool and returns a correlated outcome as commentary;
ambiguous or unsupported requests do not invoke business tools. A diagnostic
UUID links gateway completion and backend tool-execution logs; it is not a call
identity or authorization credential. Neither an MCP result nor a commentary
acknowledgment proves what the caller heard.

The gateway uses its own managed identity for Foundry, ACS, and backend MCP
access. The backend accepts its explicitly configured principal and client
alongside the existing Foundry project identity; operator API authorization is
separate. Terraform assigns the gateway `Communication and Email Service
Owner` at ACS resource scope, matching the peer application. This broad role
also permits access-key management and resource deletion; it has not been
applied or established as the minimum required role.

## Backend and safety boundaries

The data-free connectivity check does not access caller, session, or
work-order data. Hosted MCP caller lookup, work-order operations, safety
recording, and hazard reporting fail closed because a trusted phone-call
identity is unavailable. The gateway does not dispatch those operations and
cannot transfer or summon help. The operator REST API remains separately
authorized and can use shared backend and Table Storage logic; operator
creation is independent of the model-reported safety gate.

GPT-Live can speak independently of backend work. The current system cannot
guarantee truthful spoken results, a safety check before voice creation, or
detection of hazards volunteered at any point. Protected voice operations and
deterministic safety behavior require future design and validation.

The new agent and sessions request `store: false`, and the gateway does not
start ACS recording. Platform telemetry may still retain metadata under the
configured Azure policies. Foundry-to-MCP traffic on the retained native path
uses public HTTPS; the Foundry private endpoint provides inbound access from
VNet clients and does not make agent egress private. Native Teams Phone is not
supported with Foundry VNet injection.

## Local verification and limitations

Local tests exercise simulated provider events and audio plus an in-process
MCP server. A gateway container has passed a synthetic health check. These
checks do not validate live provider tokens, Azure role propagation, route
exclusivity, audio quality, interruption, or spoken behavior.

Running both the gateway and backend on a workstation for real-provider calls
is deferred. The existing dev-tunnel procedure is for the native
Foundry-to-local-MCP path and is not a complete bridge debugging setup. See
the [deployment guide](deployment.md#gateway-preparation-not-a-cutover)
for gateway prerequisites and the
[editable Excalidraw component diagram](surecall-architecture.excalidraw) for
a visual overview.
