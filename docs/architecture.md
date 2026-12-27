# Voice demo architecture

**Status:** The client-delegation bridge has not been validated with a live
call. Terraform defines a gateway and its Foundry voice assistant; it does not
automatically switch an existing phone route. Deployment and live testing require separate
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
    Live["GPT-Live voice assistant<br/>client delegation<br/>store: false"]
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
  Gateway -->|"HTTPS MCP; managed identity"| Backend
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
text. In the default connectivity demo, the gateway matches bounded recent
transcript fragments against a narrow set of connectivity-check phrases. It calls the real MCP
`check_connectivity` tool and returns a correlated outcome as commentary;
ambiguous or unsupported requests do not invoke business tools. A diagnostic
UUID links gateway completion and backend tool-execution logs; it is not a call
identity or authorization credential. Neither an MCP result nor a commentary
acknowledgment proves what the caller heard.

For the greeting, the gateway extracts an E.164 caller number only from a
validated incoming phone-number event. It asks MCP for a unique demo record's
greeting name, before answering the call; no caller record or number is sent
to the voice agent. Caller ID is a lookup signal, not identity verification.
With a match, the gateway supplies the greeting suffix as a Foundry
`structured_inputs` WebSocket query parameter and appends minimal context after
`session.started`. It holds caller audio and early output until the matching
append acknowledgment. On failure it discards provisional output and retries
once with a generic greeting and the retained input. Buffer overflow ends the
call rather than silently discarding audio.

The demo greeting name appears in the Foundry connection URL and may be
recorded by external infrastructure. Review telemetry access and retention;
`store: false` does not prevent URL logging. An acknowledgment confirms
acceptance, not model use or speech.

The gateway uses its own managed identity for Foundry, ACS, and backend MCP
access. The backend accepts its explicitly configured principal and client
for MCP access; operator API authorization is separate. Terraform assigns the gateway `Communication and Email Service
Owner` at ACS resource scope, matching the peer application. This broad role
also permits access-key management and resource deletion; it has not been
applied or established as the minimum required role.

## Backend and safety boundaries

The data-free connectivity check does not access caller, session, or
work-order data. The separate greeting lookup returns only a validated name
for one match, and requires the gateway application identity; that identity
does not independently prove telephony provenance to the backend. Other hosted
MCP caller-history, work-order, safety and hazard tools fail closed. The
default gateway does not dispatch protected operations or transfer calls.
The operator REST API remains separately authorized and can use shared
backend and Table Storage logic; operator creation is independent of the
model-reported safety gate.

An experimental, default-off workflow composes the relay with call-local
semantic observations, authenticated backend contexts and ACS call control.
The backend checks call binding, address and current issue gates before
protected operations. The gateway sends only bounded directives and confirmed
results to GPT-Live. For client delegations, it sends correlated quiet workflow
context; observation and authorized actions continue independently, and
confirmed results are supplied through the existing directives. A delegation
event is neither completed speech nor authorization for an action. The separate observer, order matcher and workflow voice
agent require service compatibility tests before activation; their source and
mock tests are not proof of deployed behavior.

GPT-Live transcript fragments do not establish a completed caller turn. The
gateway infers utterances using a 0.75-second idle interval and timestamp
gaps; safety answers and the consecutive off-topic count are best effort.
It preserves the required question and answer ordering, semantic evidence,
address checks and hazard escalation. When an identifiable late overlap
affects a safety answer, local clearance is invalidated and the question must
be asked again. A continuation without overlapping timestamps may not be
recognized, and an action already submitted cannot necessarily be undone.

If an issue has been described but safety cannot be cleared within 60 seconds,
the experimental workflow attempts an announced live-agent transfer instead
of creating an order. The deadline allows more time than the observer's
30-second request timeout, but may still interrupt slow conversations. It does
not apply the new-issue safety check to status requests, and it does not
guarantee transfer success or safety.

GPT-Live can speak independently of backend work. The system cannot guarantee
truthful spoken results, detection of hazards, prompt playback, or what a
caller heard. Sending audio and waiting for estimated duration is not proof of
ACS playback or hearing.

The new agent and sessions request `store: false`, and the gateway does not
start ACS recording. Platform telemetry may still retain metadata under the
configured Azure policies. The Foundry private endpoint provides inbound access
from VNet clients; the gateway contacts the backend MCP endpoint directly.

## Local verification and limitations

Local tests exercise simulated provider events and audio plus an in-process
MCP server. A gateway container has passed a synthetic health check. These
checks do not validate Teams Phone caller-number availability, live provider tokens, Azure role propagation, route
exclusivity, audio quality, interruption, or spoken behavior.

See
the [deployment guide](deployment.md#gateway-preparation-not-a-cutover)
for gateway prerequisites and the
[editable Excalidraw component diagram](surecall-architecture.excalidraw) for
a visual overview.
