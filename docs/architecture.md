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
call rather than silently discarding audio. The outgoing playback buffer holds up
to 30 seconds of 24-kHz mono PCM to accommodate bursty Live output; exceeding
that bound also ends the call. Caller interruptions clear queued playback.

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

## Call tracing and analysis

With `APPLICATIONINSIGHTS_CONNECTION_STRING` set, the gateway emits a
`gateway.call` span with `gateway.delegation` and `gateway.directive` children,
all tagged `gen_ai.conversation.id` with the Live session ID. The `gateway.call`
span records why the call ended. The voice agent's
spans carry the same ID as `session.id`. Observer requests carry a W3C
`traceparent`, so their traces nest under the gateway delegation that caused them.

`GATEWAY_EXPORT_LOGS=true` (Terraform `gateway_export_logs`, off by default) also
sends gateway application log lines to the Application Insights `traces` table,
tagged with the Live session ID during the call. Exported errors keep only the
error type; process and container logs are unchanged.

The [call-analysis skill](../.github/skills/call-analysis/SKILL.md) merges these
into one timeline. Voice audio spans follow the media timeline, which can drift
several seconds from the gateway clock.

Each work order has an 8-digit ID, created and last-updated times and a free-text
note. The status report supplies the newest order (or the one the caller picks)
to GPT-Live, which words it itself; the gateway drops text the voice agent cannot
reliably say and formats the ID as two groups of four digits.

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
semantic observations, backend contexts and ACS call control. Backend access
uses Entra in Azure; the existing unauthenticated local Azurite configuration
also supports call contexts on loopback.
The backend checks call binding, address and current issue gates before
protected operations. The gateway sends only bounded directives and confirmed
results to GPT-Live. After the greeting suffix, the workflow voice is instructed
to wait silently for meaningful caller service content rather than react to
silence, line noise, greeting echoes, brief hellos or hesitations;
this remains model-directed behavior, not a deterministic audio gate.
The workflow voice leads collection, including multiple facts in one speech
turn, and delegates at meaningful validation, retrieval, save and terminal
checkpoints. The production workflow reacts to native
`session.delegation.created` events. It does not infer caller turns from gaps,
wait for idle speech, or run periodic safety/topic interpretation. Transcript
fragments only accumulate context; adjacent same-speaker fragments are joined
within the same generation/workflow/issue revision, without a time-based
boundary. Revision changes create provenance entries, not semantic speech
turns. A delegation is not itself authorization.

Each fresh delegation requests at most one semantic interpretation of the
retained conversation, newly supplied caller evidence and current call facts.
Repeated delegation IDs are ignored. Independent delegations can be interpreted
concurrently so a new danger request does not wait behind an earlier model
request; provider capacity can still delay either. Older positive danger
results retain precedence, while superseded ordinary results do not authorize
work. There is no fixed end-to-end transfer deadline.

Native packets include a trusted `workflow_context`: phase, backend address
verification, safety/review/SMS gates, pending operation and the last completed
result supplied to the voice. `status_result_supplied` and
`order_creation_reported` describe application progress, not proof of speech
or hearing. The last completed operation resets for each new request; address
verification can persist across requests. CALL_CLOSE supplies
`expected_response: close` even when the voice asked its own further-help
question. The observer must still
inspect the conversation: a creation-date/status follow-up remains further
help, while a question-based finish requires nonempty question and caller
answer citations. Missing citations remain invalid; workflow context is not
permission to invent them or treat a bare refusal as an explicit end-call
request. Publish the updated observer instructions and generated schema
together before selecting their new agent version.

The model receives one short ID (such as `e3`) per conversation entry, not the
native fragment IDs, which keeps requests and cited output small. The gateway
translates citations back before validation: an answer ID expands to the whole
entry and a question ID to one fragment of it. Unknown or duplicate IDs, wrong
speakers, stale revisions and questions overlapping the answer remain invalid.
Caller-answer evidence still requires the complete supporting caller entries.
Closing quotations tolerate whitespace differences around punctuation, such
as native fragments yielding "No , thank you"; the words and punctuation
remain unchanged. This is evidence formatting, not a phrase-based closing
classifier. Extra quotation marks around a quote are removed first. Address
facts restated from earlier caller speech are ignored rather than failing the
whole checkpoint; address evidence found nowhere in caller speech still fails.

Normal-goodbye output tracking also accepts at least 80% word-sequence
similarity after ignoring case and punctuation. This is a local `difflib`
comparison, not regex classification or another inference. Similarity is
twice the aligned word count divided by the combined word counts. The relaxed
match must end with the expected final word ("day"), so an unfinished prefix
cannot trigger early hangup. A misrecognized final word uses the timeout
fallback, which still waits for the farewell audio to be sent and go quiet, at
the cost of a longer pause before hang-up. Exact-prefix recognition and the existing timing/uncertainty checks
remain intact. The off-topic farewell is matched the same way. Safety, transfer
and other prompts remain exact. Both farewells are sent with
`session.commentary.append` so they are spoken promptly.

A transcript can run several seconds ahead of its audio, so the drain also
completes when speech that began after the directive was requested has been
sent and followed by 1.5 seconds of quiet. That speech must contain voiced audio
in proportion to the prompt length, so a short "Okay." does not count. This is
an amplitude heuristic, not proof of what was said. Terminal confirmation and
terminal drains are each capped at three announcement timeouts (15 seconds by
default); the transfer announcement and its drain share a budget inside the
provider timeout.
A further delegation without new caller speech joins the pending checkpoint
instead of superseding it.

For continuous untimed output from the managed Live endpoint, playback derives
a session-relative clock from the received 24 kHz mono PCM16 byte count,
including silence and samples discarded on interruption. Interruption cancels
the current playback generation, not that stream clock. After observing the
farewell text, hangup waits for PCM through its approximate transcript boundary
plus one native audio chunk, and for the sent audio's estimated duration to
elapse. Explicitly timed output retains its supplied boundaries and gaps.
The untimed clock assumes continuous output from the session origin; an
untimed stream that omits silence would need explicit timing support.
Output frames follow monotonic playback deadlines rather than adding every
WebSocket send's overhead to the next frame's delay. This prevents a slowly
growing playback backlog in longer calls; the estimated playback tail still
accounts for already-sent queued audio before hangup.
Once the requested boundary is sent, its estimated playback deadline is
captured: subsequent audio or continuous silence cannot move that deadline.
An interruption still invalidates the playback generation during this wait.
Neither path proves ACS playback or that the caller heard the farewell.
Existing timeout and hazard/interruption authorization checks remain in force.
Every playback-drain wait logs its outcome and clock mode, target and trailing
margin, received/sent boundaries, boundary shortfall, queue depth, pending frame,
remaining stream/boundary playback duration, elapsed wait and current/expected generation.
Cancellation (including the existing timeout) logs at WARNING; successful or
interrupted waits log at DEBUG. These fields contain no caller speech.
A simulated 70-second stream spanning interruptions verifies that discarded
audio remains in the sample clock; an injected clock mismatch verifies the
timeout diagnostics. A separate virtual-clock regression includes 1 ms of
send overhead on each 20 ms frame and requires the 70-second stream to remain
within 100 ms of its playback schedule. Another regression keeps later output
flowing while the requested boundary drains, without extending its deadline.
These synthetic checks do not prove that service transcript and untimed PCM
clocks stay aligned in every real call.

The backend privately supplies the reference address through a call-bound
`reference-address` endpoint. Caller ID, customer version and unit remain
backend-controlled; the greeting lookup and suffix are unchanged. The semantic
interpreter compares each supplied component with this reference, tolerating
equivalent spoken numbers, abbreviations and clear transcription variations.
Only evidence-backed matched components become canonical values for the
backend's existing two-component gate. Missing components are never copied
from the reference into caller evidence; mismatches, uncertainty and
contradictions cannot silently verify the caller. Semantic equivalence is
model-interpreted, not a deterministic accuracy guarantee.

Only after backend verification does `session.thinking.append` deliver the
full address to GPT-Live as general call context. The voice reuses it for
subsequent requests in the same call and mentions only the street number and
name, never the city. The status report also carries the street. No
additional confirmation or inference is required for this. A caller
correction suspends verification until another native checkpoint validates it.
`session.update` cannot change instructions; the authored voice instructions
and append events govern address reuse.

`session.thinking.append` is quiet context that the voice model words itself.
`session.commentary.append` is content for the model to speak, and the gateway
uses it for the farewell, the first safety question per issue revision, and the
"no open work orders" line. Acceptance does not
guarantee exact wording or playback, so spoken evidence still comes from the
output transcript.

A status report is `session.thinking.append`: a short instruction plus JSON facts
(description, status label, ID, dates, note, street and count of other open
orders). The voice composes the sentence, so its wording is model-driven and
varies. When the caller has more than one open order, the gateway then appends
all of them as quiet context so follow-up questions need no delegation. Above
`GATEWAY_ORDER_CONTEXT_MAX_BYTES` (default 2000) only the current order is
detailed and the others are listed by creation date, and asking about one of
them delegates again. Dates use `GATEWAY_TIMEZONE` (default `America/Chicago`).
The newest order is the default; an unrecognized selection prompts the voice to
ask which one. A further checkpoint for an unchanged order does not repeat the
report. Orders carry no technician or arrival time, so the voice is told to say
it does not have such details. The voice is also asked to acknowledge the
caller briefly before delegating a close; this wording is model-driven. gateway text lives in
[`messages.json`](../src/surecall_gateway/messages.json), keyed by locale, with
`{token}` placeholders: `spoken` is heard by the caller and `guidance`
instructs the model. Only `en-US` is populated and every call uses it; language
detection, per-call locale and non-space-delimited farewell matching are not
implemented. The initial greeting template remains in the voice YAML.

At startup the gateway sends one background warm-up request to the observer to
reduce first-turn latency. A failure is logged and does not block startup.
`Delegation timing` DEBUG messages report elapsed time to each directive and to
the next output transcript fragment, not to audio playback.

The interpreter receives speaker-labelled conversation and a checkpoint
packet, not reconstructed turns. The existing `fresh_episodes` wire name is
retained for compatibility, but production sends exactly one packet. Question
and answer event IDs preserve actual native provenance and timing for safety,
review, SMS and closing. History is context, not reusable approval. Context
remains bounded to 256 entries and 16,384 serialized characters including
metadata; overflow is explicitly unavailable, not silently truncated.

After address verification, available orders can accompany the next checkpoint
for selection and duplicate comparison. The native workflow does not chain a
second order-matcher inference. A changed backend duplicate snapshot or an
uncertain comparison remains unavailable until another meaningful delegation.

GPT-Live redirects unrelated speech, resets its budget on relevant service
speech, and delegates termination after three consecutive unrelated speech
turns. The checkpoint interpreter reports the model-derived count; the gateway
enforces the resulting terminal gate without counting audio fragments or
manufacturing turns. Presence checks while waiting are related assistance.
GPT-Live must immediately delegate reported danger in every phase, even before
address collection. Removing independent observer policing makes timely
detection dependent on GPT-Live delegation; this is a deliberate coverage
trade-off, not equivalent independent monitoring.

Native checkpoint and inference logs retain correlated identifiers, outcomes,
capacity wait, API elapsed time and token usage without caller text or private
addresses. Failed inference is unavailable, not clearance. Network and
announcement/playback timeouts remain; they are not transcript polling.
Failed native checkpoints retain their caller evidence for a later delegation.
A current successful interpretation resolves only failures whose complete
evidence it covers; superseded inference failures do not block newer results.
Ordinary hangup rechecks current native checkpoint state through the existing
call-control authorization callback, including on announcement timeout.
The older buffered observer and dispatcher remain for legacy callers/tests,
but the production workflow factory does not start them.

New-issue collection first establishes the current draft. Its exact safety
question and later answer must belong to that issue revision; earlier denials
cannot clear a newly established or changed issue. Review must be confirmed and
persisted before a text-update offer; explicit acceptance/decline precedes save.
Status still requires matching at least two caller-supplied address components,
but not new-issue safety clearance.

After a confirmed result, the voice asks about further help once. A source-backed
actual closing question or an explicit finish request after completed work can
authorize one FINISHING/farewell/ACS hangup path without an application-only
question acknowledgment. A context-free No cannot authorize finish; mixed new
service requests continue. The observer's intent can carry over from the request
just handled, so a grounded finish overrides it unless the same answer supplies
issue details. In native delegation, a closing delegation whose new caller speech
yields no usable decision gets the further-help question spoken again; a
delegation without new speech gets no spoken reply, which avoids re-delegation
loops. Actual safety/review/SMS output retains its prerequisite
and timing checks. Large client context is sent in correlated, byte-bounded parts
with an explicit final instruction, conservatively below the 500-token content
limit. Appends do not prove model consumption.

Terminal authorization, directive submission/acknowledgment, generated output,
playback drain, hangup submission and authenticated ACS disconnect callbacks are
distinct observations. Pending speech and legitimate playback interruption still
defer irreversible actions. Native session closure and hangup submission are not
provider disconnect confirmation or proof that the caller heard the farewell.

When a call closes during order creation, the backend's conditional close and
order transaction determine which operation wins. A closed call context keeps
the current issue's order ID, if created, as an idempotent reconciliation
receipt while removing the caller details and issue description. The receipt
remains in storage for as long as that context row is retained; no automatic
cleanup is implemented. An unavailable backend or process crash may still
require investigation, and local tests do not establish Azure's live behavior.
Runtime teardown retries an unconfirmed close once; an exhausted retry is
logged as unconfirmed, with no background recovery after teardown.

There is no timer-based safety fallback in the native workflow. Unclear safety
must be clarified or escalated through GPT-Live delegation, never treated as
clearance. Status does not require the new-issue safety question.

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
