# Solution Architecture

A caller dials a Teams Phone number to report a building issue or check a work
order. GPT-Live holds the conversation, a gateway controls the call, and a second
agent turns speech into typed facts. Use synthetic data only: this demo is not
suitable for real callers or emergencies.

## Deployment Topology

```mermaid
%%{init: {"flowchart": {"rankSpacing": 25, "nodeSpacing": 30, "padding": 8}}}%%
flowchart TB
  Caller(["Caller"])
  Operator(["Operator"])

  subgraph Teams["Teams tenant"]
    Number["Phone number +<br/>resource account"]
  end

  subgraph Azure["Azure tenant"]
    ACS["Azure Bot + ACS"]
    Events["Event Grid"]

    subgraph Apps["Container Apps (VNet)"]
      Gateway["Gateway"]
      Backend["Backend<br/>API, UI, MCP"]
    end

    subgraph Foundry["Microsoft Foundry"]
      Live["voice-assistant<br/>(GPT-Live)"]
      Observer["call-observer"]
    end

    Table[("Table Storage<br/>private endpoint")]
  end

  Caller --> Number --> ACS
  ACS --> Events -->|incoming call| Gateway
  Gateway <-->|call control + audio| ACS
  Gateway <-->|audio + delegation| Live
  Gateway -->|typed checkpoint| Observer
  Gateway -->|managed identity| Backend
  Operator -->|Entra sign-in| Backend
  Backend --> Table
```

- **Tenants:** the Teams number and resource account can be in the same tenant as
  the Azure resources or in a different one.
- **Call route:** only one incoming-call route should answer a number. See
  [Route calls to the gateway](deployment.md#5-route-calls-to-the-gateway).
- **Ingress:** Event Grid delivery is authenticated separately from ACS callbacks
  and media WebSockets.
- **Identity:** the gateway uses its own managed identity for Foundry, ACS and the
  backend. Its ACS role, `Communication and Email Service Owner`, is broad (it
  also allows key management and deletion), not least-privilege.
- **Networking:** Table Storage is reached through a private endpoint. The Foundry
  private endpoint covers inbound access from the VNet.
- **Telemetry:** both apps report to Application Insights and Log Analytics. See
  [Call tracing and analysis](#call-tracing-and-analysis).

## Agent configuration

The solution uses two Foundry agents. Neither has tools or calls the backend;
the gateway performs every action.

| | `voice-assistant` | `call-observer` |
| --- | --- | --- |
| Role | Talks with the caller and decides when to delegate | Turns the conversation into typed observations |
| Kind | Voice agent (GPT-Live, client delegation) | Prompt agent with a strict JSON schema output |
| Invoked | One Live session per call | One Responses API request per delegation |
| Memory | Holds the Live session | Stateless; receives the retained conversation each time |
| Example model | `gpt-live-1.2` | `gpt-5.4-mini`, low reasoning effort |
| Definition | [`voice-assistant.yaml`](../voice/voice-assistant.yaml) | [`call-observer.yaml`](../voice/call-observer.yaml) and [`call-observer-schema.json`](../voice/call-observer-schema.json) |

Model names, versions and capacity are Terraform variables; the examples come
from `terraform.tfvars.example`. The observer's reasoning effort
(`call_observer_reasoning_effort`, default `low`) is part of its published
definition, because Foundry rejects per-request overrides for agent calls.

Behavior is configured in three places:

| Change | Where |
| --- | --- |
| Conversation style, delegation rules, extraction rules, greeting | Agent YAML files |
| Text the gateway sends to GPT-Live during a call | [`messages.json`](../src/gateway/messages.json) (needs a gateway rebuild) |
| Gates, call state and backend actions | Gateway code |

### Deployment and versions

```mermaid
flowchart LR
  Files["voice/ files"] -->|terraform apply| Agents["Foundry<br/>new agent version"]
  Agents -->|version numbers as env vars| Gateway["Gateway<br/>pinned versions"]
```

- Terraform publishes both agents. Change the files and run
  `bash scripts/deploy.sh`; don't edit agents in the Foundry portal.
- The gateway requests specific versions
  (`FOUNDRY_VOICE_AGENT_VERSION`, `FOUNDRY_CALL_OBSERVER_AGENT_VERSION`), so a
  call never silently picks up a newer one. Terraform sets both to the latest
  published version.
- The observer schema must match the gateway's response models in
  [`call_observer.py`](../src/gateway/call_observer.py). A test enforces this.
  After changing them, rebuild the gateway with `--build-gateway`.
- The gateway checks at startup that the published observer reasoning effort
  matches its configuration.
- For local runs, copy both version numbers from the deployment. See
  [development](development.md#3-configure).

## Call Workflow

GPT-Live uses **client delegation**: it talks to the caller, and when something
needs checking, saving or ending, it emits `session.delegation.created`. The
gateway then asks the `call-observer` agent for a **typed response**, validates
it, applies its own gates and calls the backend. A delegation is a request to
look, not authorization to act.

The example below follows one synthetic caller, Alex. JSON is abbreviated. In the
diagrams, a gateway self-arrow labelled **State** is a change to the
[call state](#gateway-call-state).

### 1. Answering the call

```mermaid
sequenceDiagram
  actor C as Caller
  participant A as ACS
  participant G as Gateway
  participant B as Backend
  participant L as GPT-Live

  C->>A: Dials the demo number
  A->>G: IncomingCall event (via Event Grid)
  G->>B: MCP greeting lookup by caller number
  B-->>G: Greeting name "Alex"
  G->>A: Answer with callback and media URLs
  A->>G: Open media WebSocket
  G->>L: Open session with greeting name
  L-->>G: session.started (client delegation)
  G->>L: session.thinking.append (caller context)
  G->>G: State: created, phase = resolve_intent
  L-->>C: "How can I help you Alex?"
  Note over C,L: Gateway relays 24 kHz PCM both ways
```

Caller ID is only a lookup hint, not identity verification. Without a unique
match, or if the personalized session fails, the greeting is generic.

Caller audio that arrives while the call starts up is queued. Before sending it,
the gateway cuts each quiet stretch to 200 ms, because a long backlog would delay
GPT-Live's replies until it drained.

### 2. Delegation and typed response

Alex says: *"What's the status of the work order at 100 Main Street, Springfield?"*

```mermaid
sequenceDiagram
  actor C as Caller
  participant L as GPT-Live
  participant G as Gateway
  participant O as call-observer
  participant B as Backend

  C->>L: Asks about a work order
  L->>G: session.delegation.created
  G->>L: session.thinking.append (interim guidance)
  G->>B: Get reference address
  G->>O: Conversation + checkpoint
  O-->>G: Typed observations
  G->>G: State: address parts, phase = status
  G->>B: Verify address
  G->>L: session.thinking.append (verified address)
  G->>B: Get open work orders
  G->>L: session.thinking.append (status facts)
  G->>G: State: phase = call_close
  L-->>C: Reports status, asks if anything else
  G->>G: State: closing question asked
```

The delegation event names no task, which is why the gateway sends the retained
conversation to the observer:

```json
{ "type": "session.delegation.created",
  "delegation": { "id": "dlg_1", "target": "client" }, "offset_ms": 8400 }
```

Observer request: the conversation, current call facts and private reference data.

```json
{
  "conversation": [
    { "event_ids": ["e3"], "role": "caller",
      "text": "What's the status of the work order at 100 Main Street, Springfield?" }
  ],
  "fresh_episodes": [{ "turn_id": "t2", "event_ids": ["e3"] }],
  "workflow_context": { "phase": "resolve_intent", "address_verified": false },
  "private_reference_address": {
    "street_number": "100", "street_name": "Main Street", "city": "Springfield" }
}
```

Observer response, constrained by a
[strict schema](../voice/call-observer-schema.json):

```json
{
  "observations": [{
    "turn_id": "t2",
    "intent": "status",
    "street_number": [{ "state": "provided", "value": "100",
                        "evidence": "100", "match": "matched" }],
    "street_name": [{ "state": "provided", "value": "Main Street",
                      "evidence": "Main Street", "match": "matched" }],
    "safety": "unknown",
    "close_decision": null,
    "topic": "relevant"
  }]
}
```

Results go back to GPT-Live as directives:

| Directive | Effect | Used for |
| --- | --- | --- |
| `session.thinking.append` | Quiet context that the model words itself | Guidance, verified address, status and order facts, most prompts |
| `session.commentary.append` | Content for the model to speak | Farewells, first safety question, first issue read-back (up to 500 bytes), "no open work orders", repeating the closing question |

```json
{ "type": "session.thinking.append", "delegation_id": "dlg_1",
  "content": "<instruction> {\"work_order_id\": \"1048 2231\", \"status\": \"open\", ...}" }
```

### Gateway call state

The gateway, not either model, owns the state of the call. It is held in memory
(shown here after the status report):

```json
{
  "call_id": "8c1f…",
  "phase": "call_close",
  "disposition": "continue",
  "revision": { "generation": 0, "workflow_revision": 3, "issue_revision": 0 },
  "address": { "street_number": "100", "street_name": "Main Street",
               "city": "Springfield", "unresolved": [] },
  "intake": { "description": "", "safety_cleared": false,
              "duplicate": "unknown", "approved": false, "text_updates": null },
  "pending": null,
  "off_topic_streak": 0
}
```

`phase` is one of `resolve_intent`, `intake`, `status`, `call_close`, `handoff`,
`transferring`, `finishing` or `closed`. Revisions let the gateway discard results
that arrive after the call has moved on. A question counts as asked only once the
gateway sees it in GPT-Live's output transcript, not when it sends the directive.

### 3. Reporting a new issue and ending the call

Alex continues: *"Also, the elevator door won't close."* The address is already
verified. As before, each delegation only signals that something needs checking.
The meaning (`intent`, `safety` and so on) comes from the observer's typed
response.

```mermaid
sequenceDiagram
  actor C as Caller
  participant L as GPT-Live
  participant G as Gateway
  participant O as call-observer
  participant B as Backend

  C->>L: "The elevator door won't close"
  L->>G: Delegation
  G->>O: Conversation + checkpoint
  O-->>G: intent = new_issue
  G->>G: State: phase call_close → resolve_intent → intake
  G->>G: State: issue description, issue_revision = 1
  G->>L: Ask the safety question
  L-->>C: "Is anyone trapped, hurt, or in danger?"
  G->>G: State: safety question asked
  C->>L: "No, everyone's fine"
  L->>G: Delegation
  G->>O: Conversation + checkpoint
  O-->>G: safety = no_danger
  G->>G: State: safety_cleared = true
  G->>B: Save issue, safety clearance, duplicate check
  G->>G: State: duplicate = clear
  G->>L: Review the issue with the caller
  L-->>C: Reads back the issue
  G->>G: State: review asked
  C->>L: "Yes, that's right"
  L->>G: Delegation
  G->>O: Conversation + checkpoint
  O-->>G: review_decision = approve
  G->>G: State: approved = true
  G->>B: Record review
  G->>L: Offer text updates
  L-->>C: Offers text updates
  G->>G: State: text offer asked
  C->>L: "No thanks"
  L->>G: Delegation
  G->>O: Conversation + checkpoint
  O-->>G: sms_decision = decline
  G->>G: State: text_updates = false
  G->>B: Record choice, create work order
  G->>L: Order created, ask if anything else
  G->>G: State: phase = call_close
  L-->>C: Confirms order, asks if anything else
  G->>G: State: closing question asked
  C->>L: "No, that's all"
  L-->>C: "You're welcome. Thank you for calling Contoso..."
  L->>G: Delegation
  G->>O: Conversation + checkpoint
  O-->>G: close_decision = finish
  G->>G: State: phase = finishing
  G->>G: Wait for farewell audio to finish
  G->>G: Hang up through ACS
  G->>G: State: phase = closed
```

A new issue passes each gate in order: safety answer, duplicate check, review,
text-update choice, then create. The first read-back asks whether to change
anything. After a change, the voice model's own acknowledgment covers the new
detail and the gateway asks only the text-message question; moving on approves
the revised description unless the caller corrects it.
If it duplicates an open order, that order is
reported instead. Status checks need two matching address parts, not a safety
answer.

Duplicate comparison is a separate request, made by the gateway only when a
description and open orders exist, so the observer prompt carries no comparison
rules. To shorten the review pause it starts while the safety question is being
asked; that result is used only if the description and open orders are still the
same, and it never bypasses the safety gate. It uses the existing observer model with its own short instructions and
names every supplied open order by ID with `same_issue`, `different_issue` or
`uncertain`. The gateway validates ID coverage and rejects stale results, not
equivalent wording. A claimed match is judged a second time, against the claimed
orders only, before it can suppress creation. A confirmed match routes to the
existing order; all-different results continue intake only when no other
comparison remains uncertain. Uncertainty prompts one targeted question about the
differing equipment, component or symptom. Missing evidence or verifier failures
do not authorize creation or claim a duplicate. Awaited results are fenced against
caller changes. Both comparisons are model judgments, not deterministic proof; no
additional Azure service is used.

For safety, issue review, text-update consent, closing and handoff questions,
the observer assesses actual assistant speech and cites its transcript events
with the fresh caller reply. Meaning may be paraphrased, include context, or span
adjacent fragments. The gateway never matches the wording: it records a question
only from the observer's assessment of the caller's reply, and passes the observer
a short label for the question it last sent (`safety`, `review`, `sms`,
`handoff`) as a hint, never as proof that it was asked. The gateway checks
speaker, generation, request/issue revision and question-before-answer timing.
Safety also requires coverage of entrapment, injury and immediate danger;
partial coverage prompts only the missing aspects. Existing backend
ordering and approval gates remain mandatory. Missing question meaning or
invalid question/answer associations get at most one internal retry, bounded
to eight seconds, before caller clarification. The retry supplies only the
latest fresh caller reply and immediately preceding eligible current-revision
assistant speech, with the same trusted issue/order snapshot. It cannot
repair missing, stale or overlapping speech by guessing. Recovered evidence
remains bound to the original checkpoint; only a newer delegation supersedes it,
because trailing transcript fragments arrive routinely during inference. Previously validated issue and address facts are preserved.
Failed or unresolved recovery cannot authorize a question-dependent action;
reported danger takes priority without waiting for routine recovery.
Known partial safety coverage is not retried.
A question assessment is not
proof of audio playback or caller hearing, nor a real-world safety guarantee.

The text-message offer is semantic guidance, not a stored spoken phrase.
GPT-Live chooses natural wording that clearly identifies the text channel.
The observer must ground the offer and explicit reply before the gateway
records the preference; sending the guidance alone never establishes consent.

A clear, current observer summary that revises an issue replaces the draft directly;
the caller is not asked to repeat the complete issue. Conflicting summaries or a
request to change without replacement details still require clarification.
Description changes reset duplicate checks and approval. The observer recommends
whether an update materially changes the safety posture using the transcript and
trusted prior clearance, with a fresh caller quote supporting its recommendation.
Only an explicit, current recommendation that no recheck is needed preserves an
existing clearance and its original question/answer timestamps. The gateway binds
that same evidence to the revised backend issue; it does not invent a new answer.
Missing or uncertain recommendations reset safety, as do materially changed risks.
An unsupported optional recommendation is discarded independently, not allowed
to invalidate a grounded safety answer or other caller facts. Ordinary answers
without an issue update must leave both recommendation fields null.
A recheck uses "With that update, can you re-confirm if anyone is trapped, hurt, or
in immediate danger?" and requires generated question evidence and a fresh negative
answer. Reported danger always takes precedence. The observer recommendation is a
model judgment, not a guarantee of real-world safety.

### Workflow rules

- **Delegation only:** no idle-speech detection or periodic safety/topic checks.
  Repeated delegation IDs are ignored, and a delegation with no new caller speech
  joins the pending checkpoint.
- **Evidence:** observations cite caller speech. The gateway rejects stale or
  unsupported ones, and missing address parts are never filled in from the
  reference.
- **Danger:** GPT-Live is instructed to delegate reported danger in every phase.
  A later ordinary result doesn't override a positive one.
- **Failures:** failed or unclear inference is never treated as clearance.
- **Off topic:** three consecutive unrelated turns end the call.
- **Limits:** conversation context is capped at 256 entries or 16,384 characters.
  Overflow makes it unavailable rather than silently truncated.
- **Status reports:** the newest order is the default. GPT-Live words the report,
  so phrasing varies. With several open orders, all are added as quiet context;
  above `GATEWAY_ORDER_CONTEXT_MAX_BYTES` (2000) only the current one is
  detailed. Dates use `GATEWAY_TIMEZONE` (`America/Chicago`).
- **Wording:** gateway text is in
  [`messages.json`](../src/gateway/messages.json) (`en-US` only). The initial
  greeting is in the voice YAML.
- **Farewell:** when the caller is finished, GPT-Live says the closing line itself,
  so there is no pause while the observer checks. Before requesting a farewell,
  the gateway waits for the recent transcript to settle and asks the observer's
  model (not the observer agent), yes or no, whether a goodbye was already said,
  in any language or wording. If that fails, the gateway says the farewell.

  If the observer disagrees that the caller is finished, the call stays open even
  though the farewell was said. The gateway's own farewell is `en-US` only.
- **Hangup:** the gateway waits for farewell audio to be sent and play out, with
  timeouts. A hazard or a new request defers it. If the caller only talks over the
  farewell (a polite "thanks"), it hangs up after 5 seconds of quiet from both sides.
- **Playback timing:** playback is estimated from the audio sent (for untimed
  Live audio, from the byte count), so it doesn't prove the caller heard it.
  After a timeout, hangup or transfer can proceed without confirmation, and a
  transfer callback doesn't prove a person answered. Cancelled waits log their
  timing values at `WARNING`.

## Call tracing and analysis

With `APPLICATIONINSIGHTS_CONNECTION_STRING` set, the gateway emits a
`gateway.call` span for each call, tagged with the Live session ID and the reason
the call ended.

```mermaid
flowchart TB
  ID{{"Live session ID"}}

  subgraph GW["Gateway spans: gen_ai.conversation.id"]
    Call["gateway.call"]
    Delegation["gateway.delegation"]
    Directive["gateway.directive"]
    Observe["gateway.call_observer.observe"]
    Context["gateway.call_context.request"]
    Call --> Delegation
    Call --> Directive
    Delegation --> Observe
    Delegation --> Context
    Call --> Context
  end

  Voice["voice-assistant spans<br/>session.id"]
  Logs["Gateway logs (optional)<br/>traces table"]
  Observer["call-observer spans"]
  Backend["Backend call_context_request"]

  ID --- Call
  ID --- Voice
  ID --- Logs
  Observe -->|traceparent| Observer
  Context -->|traceparent| Backend
```

`GATEWAY_EXPORT_LOGS=true` (Terraform `gateway_export_logs`, off by default) sends
gateway application logs to the `traces` table. Exported errors keep only the
error type.

The [call-analysis skill](../.github/skills/call-analysis/SKILL.md) merges these
into one timeline. Voice audio spans follow the media timeline, which can drift
several seconds from the gateway clock.

## Backend and safety boundaries

- The only MCP tool is the greeting lookup. It returns a name for a single match
  and requires the gateway's application identity, which does not prove telephony
  provenance.
- The backend checks call binding, address and issue gates before protected
  operations. The operator REST API is authorized separately, and operator-created
  orders don't go through the safety gate.
- GPT-Live can speak independently of backend work. The system cannot guarantee
  truthful spoken results, hazard detection, prompt playback or what a caller
  heard. Safety depends on GPT-Live delegating; there is no independent monitor or
  timer fallback.
- Call correlation and duplicate-event detection are in memory, so they are not
  exactly-once across restarts. The gateway handles one call at a time.
- A crash or unavailable backend during order creation may need manual
  reconciliation. There is no automatic cleanup of call-context rows.
- The voice agent sets `store: true`, so Foundry retains each call's transcript
  and a stereo recording (caller left, agent right). Use demo data only, and set
  `store: false` in the
  [agent definition](../voice/voice-assistant.yaml) before handling real
  callers. ACS records calls only if `gateway_record_calls` is set
  ([call recording](deployment.md#call-recording)). Telemetry can also
  retain metadata, including the greeting name in the Foundry connection URL.

## Local verification and limitations

Local tests use simulated provider events and audio with an in-process backend.
They do not validate Teams Phone caller-number availability, live tokens, Azure
role propagation, route exclusivity, audio quality, interruption or spoken
behavior.

See the [deployment guide](deployment.md).
