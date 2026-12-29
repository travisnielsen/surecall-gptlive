# Synthetic workflow scenarios

The experimental workflow is not validated for live use. Run local tests with
synthetic data first; deployment, billable model probes and test calls require
separate approval. Do not use real callers or emergencies.

## Local regression

```sh
uv run --no-sync python -m unittest tests.test_gateway_media tests.test_gateway_workflow_runtime tests.test_gateway_workflow_actions tests.test_gateway_intake_coordinator tests.test_hosted_backend
```

These tests use fake telephony and model responses. They do not measure model
accuracy, speech, actual audio playback, Azure tracing, or provider behavior.
Some tests use actual inferred transcript boundaries; others simulate a
hypothetical trusted completion signal. GPT-Live does not provide that
signal. Inferred utterances can support a safety answer after the mandatory
question and a best-effort off-topic count, but segmentation and semantic
inference are not guaranteed. Identifiable late overlaps mark affected turns
uncertain and invalidate associated local safety clearance; non-overlapping
continuations may be missed, and submitted actions cannot always be undone.
The retained legacy runtime tests include a 60-second safety fallback deadline;
the current native workflow does not start it. Danger detection now depends on
GPT-Live requesting delegation, not an independent observer or timer. A pending
native delegation prevents ordinary terminal hangup until its result is settled.
Provider behavior and the transfer path still require live validation; keep
the workflow disabled outside controlled synthetic testing.

## Historical observer scheduling replay

This section describes retained legacy test helpers, not the current production
workflow. The native workflow no longer starts their idle/periodic scheduler.

```sh
uv run --no-sync python -m unittest tests.test_gateway_transcript_observer tests.test_gateway_observation_dispatch tests.test_gateway_observation_state tests.test_gateway_observation_fence tests.test_gateway_observation_integration tests.test_gateway_workflow_runtime tests.test_gateway_workflow_actions tests.test_gateway_media tests.test_gateway_semantic tests.test_gateway_live_directives tests.test_gateway_telemetry
```

The reconstructed fragment replay uses eight invented caller episodes, each
with two fragments 50 milliseconds apart, followed by the unchanged 0.75-second
idle checkpoint. It includes cumulative address/issue speech and repeated short
safety/review/SMS answers under distinct question identities. The reference
harness reproduces eager fragment submission and disables exact-source reuse,
as in the former scheduling design; it is not an original-provider recording.
Both schedulers use the same immediate fake interpreter and inferred finals.

| Local reconstructed replay | Total interpreter invocations | Final observations |
|---|---:|---:|
| Legacy scheduling reference | 24 | 8 |
| Buffered shared scheduling | 8 | 8 |

The replay asserts identical final texts, stage context and extraction results,
with no failed invocation. Every invocation is counted, not just final or
successful requests. Separate tests exercise one-second continuous-speech
hazard checks, concurrent capacity, changed-source retries, explicit failures,
and identical in-flight/completed partial-final sharing. A matching final
does not occupy the second worker waiting for the same request. Existing
workflow/media fakes independently cover authorization and call-control gates.
Reverse-completion coverage also verifies that an older result cannot evict
the matching newer extraction before finalization. Controlled test timing
checks newest input at successive one-second deadlines and the independent
0.75-second stable idle without retuning production settings.

This establishes the initial at-most-12 objective for this reconstructed
fixture, not a hard per-call budget or a measured live improvement. Fakes
return no token usage and simulate no model/service delay; no token saving or
end-to-end latency is inferred. Long speech, pauses, failures and corrections
can require additional requests. Local debug summaries remain available without
Entra or Application Insights; optional inference spans include bounded
call/episode/checkpoint/question attributes, available input/cached/output
usage and capacity wait. Dispatch logs record queue delay separately.
Scheduling summaries label interpreter work as `attempts`; actual
`responses.create` starts have a distinct local debug event and optional
`surecall.inference.request_started` span flag. Capacity timeout/cancellation
tests verify zero model starts and a recorded failed wait. Started service
failure tests distinguish one API request from capacity-only attempts.
The API request elapsed metric is not inner model time or proof of acceptance.
Full request spans are not inner model spans. Logs and attributes must not
contain speech, addresses, customer records or fingerprints of those values.

For these legacy helpers, segmentation is inferred and positive danger requires
semantic interpretation, and actual announcement, transfer callbacks and
disconnect need separately authorized synthetic calls. Verify deployed agent
versions and count all observer requests, including hazards/failures, before
claiming live savings.

## Historical voice-led checkpoint regression

The previous gated workflow collected address/details before routine delegation,
validates fresh episodes using bounded conversation context, and gives closing
one owner. Tests use the existing runtime and fake model/provider interfaces,
not an archived provider replay or a special execution mode.

| Identical short status script | Total fake interpreter calls | Outcome |
|---|---:|---|
| Application-directed reference | 2 | Status supplied; natural question/finish lacks required application acknowledgment, so no hangup |
| Voice-led checkpoints | 4 (2 routine, 2 policy) | Status supplied; natural question or explicit finish yields one farewell and one hangup submission |

The invented caller script supplies status intent and two address facts in one
episode, then declines further help. The natural-question comparison uses the
same assistant wording and caller answer. The reference records two successful
extractions but does not complete closure; it is not an equivalent successful
call. This fixture increases work by two calls because independent policy
settlement cannot authorize routine facts. It proves checkpoint ownership and
closing behavior, **not a total inference saving**. Fewer premature delegations
and caller retries may reduce real-call work; measure all requests before
claiming improvement. These fakes expose no model token usage or actual API starts.

Focused coverage includes current-issue safety output without append acknowledgment,
address mismatch, a context-free No, mixed new requests, three unrelated episodes
without routine delegation, and danger while routine validation is delayed.
Strict schema/coverage/question-provenance failures remain unavailable while quoted
danger can retain precedence. Batch tests check no intermediate action and no policy
recount; reverse-completion tests protect the newest context's cache. Large
instruction tests check bounded correlated parts and stop on stale state.

Debug summaries report `routine_attempts`, `policy_attempts` and their combined
`attempts`, in addition to scheduled checks, failures and reuse. API-start/capacity
events remain separate. Neither this short fixture nor the historical 24-versus-8
scheduling replay establishes a deployed-call request ceiling.

## Native delegation regression

The production factory now uses native delegation checkpoints. Focused tests
accumulate address fragments separated by long gaps and wait longer than the
former periodic interval: no interpretation occurs until a native delegation.
One status checkpoint semantically matches two caller components against a
private reference, passes the backend gate, sends the full address as quiet
session context and supplies the order. A subsequent issue reuses the address;
replaying a delegation ID does not invoke the interpreter again.

Tests separately cover unspoken/mismatched components, actual transfer and
hangup submissions, a complete four-checkpoint intake with all safety,
readback and SMS gates, and a hazard delegation while another inference is
pending. Order selection/duplicate comparison use the same checkpoint result,
not an additional order-matcher call. Native answer citations allow an actual
reply after a question without treating the entire packet as a caller turn.
Regression cases also cover a delegation arriving during an unconfirmed
farewell, recovery from current and superseded checkpoint failures, and
review/SMS output processed after notification-only state changes.
All three two-component address pairs are covered, as are address correction
revocation, relevant-speech budget reset, and transcript fragments received
during private context retrieval. The composed relay fixture creates an order
and submits hangup with five native interpretations and no matcher inference.

These fakes establish invocation counts and backend/action ordering, not
semantic model accuracy, token savings, actual GPT-Live speech adherence,
hosted-agent latency or a live request ceiling. Independent background safety
coverage has been removed; synthetic calls must test that GPT-Live delegates
danger and terminal requests promptly.

## Observer model and latency tuning

The selected next candidate is
[GPT-5.4-mini](https://ai.azure.com/catalog/models/gpt-5.4-mini), version
`2026-03-17`, with `low` reasoning effort. Microsoft describes it as a compact
model for [classification, extraction and lightweight tool calls](https://devblogs.microsoft.com/foundry/whats-new-in-microsoft-foundry-mar-2026/).
This matches the observer's address comparison, safety/intent interpretation,
quoted evidence and strict structured-output requirements.

The resource catalog checked on 2026-12-28 listed:

| Candidate | Assessment for this workflow |
|---|---|
| GPT-5.4-mini | Selected: compact model with explicit Responses and Agents V2 support; keep the existing strict schema and native checkpoint flow. |
| GPT-5.4-nano | Smaller alternative to evaluate if mini remains too slow; address ambiguity, quoted evidence and safety accuracy need comparison first. |
| GPT-6 Luna, Sol and Astra | Available families, but no GPT-6 model named mini, nano or small was listed. No measured latency/cost advantage is established for this task. |
| Claude Haiku 5.5, Grok fast and DeepSeek | Non-GPT catalog candidates; their exact strict-schema, reasoning controls and agent-reference compatibility remain unverified. They are not selected drop-in replacements for the current OpenAI-format Terraform deployment. |

`FOUNDRY_POLICY_REASONING_EFFORT` specifies the expected published observer
reasoning effort; omission defaults to `low`. Terraform's
`semantic_reasoning_effort` configures the published observer definition and
the Container App environment consistently. At startup, the gateway retrieves
the pinned definition once and rejects a missing or mismatched effort.
Foundry rejects request-level reasoning overrides with `agent_reference`, so
local configuration cannot override the published effort. Publish a new
definition and refresh the local environment and version pin when changing it.
The model must support the requested effort; unknown configuration values fail
startup and service-side incompatibilities fail explicitly. The existing
timeout, output budget, schema and backend gates are unchanged.

The soft goal is observer inference **well under 10 seconds**, not a new
10-second timeout or a claim of measured performance. After authorized deployment,
measure representative status, closing, multi-fact, ambiguous-address and hazard
checkpoints, including longer transcripts. Record median, p95 and failures,
input/output/reasoning tokens, and queue/request durations alongside correctness
results. The debug usage log and `surecall.inference.reasoning_tokens` span
attribute record the API's reasoning-token count when available; absence is
unknown, not zero. `gen_ai.request.reasoning_effort` records the verified
published level. API failures log status, exception type, error code and
parameter without the response body or exception message.
Do not lower accuracy requirements or add multiple serial inferences to meet
latency. Model age and size alone do not prove speed, and token pricing plus
actual reasoning consumption determine cost.

## Separately approved synthetic call checks

Use an isolated deployment and dedicated test caller and transfer destination.
Record the agent, model, schema and API versions, timestamps, observed result,
and any missing evidence without recording real personal information.

| Scenario | Expected observation |
|---|---|
| Greeting | A unique caller-ID match uses the greeting suffix; an unmatched caller gets a generic greeting and a transfer offer. |
| Greeting wait | After the matched-caller greeting, silence and line noise do not trigger a service menu or another question. The voice waits for caller speech; verify this in the recording, not just the prompt. |
| Greeting echo and hesitant opening | Repeat part of the greeting, say a brief hello, or hesitate before giving the request. The voice should wait for meaningful service content rather than restart its help prompt. Explicit presence/repetition requests and immediate danger remain actionable. Inspect input/output speech timing and the recording; a repeated greeting in an input transcript does not by itself prove acoustic echo, and prompt instructions do not guarantee suppression. |
| New issue | A single turn can supply address and issue facts. The exact mandatory safety question precedes a negative answer, duplicate check, readback approval, text choice and confirmed creation. |
| Status | Two matching address components without a conflicting third are required before the caller's order status is supplied; no new-issue safety question is required. |
| Presence check | While a status check is pending, "Hello? Are you there?" without an unrelated request is relevant call assistance, not an off-topic redirect. Confirm the verified status still arrives. A greeting followed by an unrelated request remains unrelated. |
| Native delegation | No observer request runs on silence, transcript cadence or a timer. Each fresh native delegation produces at most one interpretation, with no chained matcher inference. Check all model requests, including failures. |
| Address reuse | Only after two-component verification, the voice receives and reads back the full address once. A further request reuses it; a correction must be revalidated before further protected work. |
| Verification failure | No status or order is disclosed; transfer is offered and follows the caller's decision. |
| Hazard | In every phase, reported immediate danger stops routine work and initiates the announced transfer. Check ACS callbacks independently; acceptance does not prove a person answered. |
| Transfer failure | Check failure guidance and termination; an unknown transfer outcome must not trigger ordinary hangup. |
| Off-topic | GPT-Live redirects the first two unrelated speech turns and delegates a polite close after three consecutive turns; relevant or mixed service speech resets the budget. Check the model-derived count against the recording, not fragment counts. |
| Another request | After completion, additional assistance routes to the relevant flow; a new issue requires fresh safety and issue gates. |
| Normal close | After the caller declines further help, check the Contoso farewell and ACS hangup separately. Gateway debug logs distinguish a requested closing question, observed question, accepted answer, and submitted hangup; submission alone does not confirm disconnect. |
| Farewell transcription variation | Normal-goodbye tracking accepts at least 80% normalized word-sequence similarity, including case/punctuation differences and minor word errors. Reject below-threshold or unrelated speech, pre-directive or overlapping output, and incomplete prefixes missing the final word "day". Keep other prompts exact; still wait for audio drain and preserve interruption handling. |
| Fragmented closing question | Combine status and the further-help question into one assistant entry, then answer "No, thank you." Citing valid question fragments must not force another inference just because the entry has additional status fragments. Native punctuation spacing such as "No , thank you" must not reject the otherwise identical quote. Changed words and unknown, duplicated, stale, wrong-speaker or overlapping citations remain invalid. |
| Status follow-up then close | Ask when the order was created, then decline further help. Keep progress speech before the follow-up result and the later further-help question in separate provenance entries when workflow revisions differ. Expect three interpretations total: initial request, follow-up, and finish. The close packet supplies `expected_response: close` and current workflow facts; a question-based finish still requires real question and caller-answer IDs. Do not invent unavailable creation data. |
| Untimed farewell audio | With the managed endpoint's continuous untimed PCM, verify sample-count progress through the farewell boundary and one trailing native chunk before hangup. Expect the playback-drain completion log, not the timeout fallback. Later audio/silence must not keep extending the requested boundary's playback deadline. Silence and discarded audio must still advance the session clock; interruption must still defer normal hangup, including after the boundary was sent. Inspect a controlled call recording separately for audible completion. |
| Longer-call clock diagnostics | Exercise at least 70 seconds of output timeline across interruptions. Per-frame send overhead must not accumulate into seconds of queued audio. Inspect `Playback drain progress`: clock mode, target, received/sent boundaries, shortfall, queue depth, remaining playback time and generation. An intentionally offset transcript boundary should time out with numeric diagnostics, not be reported as successful playback. Do not lengthen the timeout or rebase a sample clock from transcript arrival without evidence that the audio timelines align. |
| Inference unavailable | No unverified status or order is disclosed or created. Record clarification and call-control behavior. |
| Interruption | Interrupt the transfer announcement or farewell and inspect generated text, sent audio and ACS events separately; none proves the caller heard it. |

## Future Foundry evaluation

The versioned observer and order-matcher schemas and synthetic fixtures can
seed a separately scoped evaluation dataset. Assign stable scenario IDs and
capture expected structured observations and gate outcomes without real
caller data. Evaluation, optimization, dataset registration and destructive
tool access are not configured or run by this project. Verify tracing
retention, access and cross-service correlation independently before using
portal results.
