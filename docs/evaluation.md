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
The experimental workflow starts a 60-second deadline when an issue is
recorded without safety clearance. On expiry it attempts an announced transfer,
even if observation is pending; it does not treat the deadline as clearance.
The deadline may interrupt a slow conversation. Provider behavior and the
transfer path still require live validation; keep the workflow disabled.

## Separately approved synthetic call checks

Use an isolated deployment and dedicated test caller and transfer destination.
Record the agent, model, schema and API versions, timestamps, observed result,
and any missing evidence without recording real personal information.

| Scenario | Expected observation |
|---|---|
| Greeting | A unique caller-ID match uses the greeting suffix; an unmatched caller gets a generic greeting and a transfer offer. |
| New issue | A single turn can supply address and issue facts. The exact mandatory safety question precedes a negative answer, duplicate check, readback approval, text choice and confirmed creation. |
| Status | Two matching address components without a conflicting third are required before the caller's order status is supplied; no new-issue safety question is required. |
| Verification failure | No status or order is disclosed; transfer is offered and follows the caller's decision. |
| Hazard | In every phase, reported immediate danger stops routine work and initiates the announced transfer. Check ACS callbacks independently; acceptance does not prove a person answered. |
| Transfer failure | Check failure guidance and termination; an unknown transfer outcome must not trigger ordinary hangup. |
| Off-topic | Three consecutive inferred unrelated utterances should prompt a polite close; a relevant or uncertain utterance resets the best-effort streak. Compare with the recording because segmentation can be wrong. |
| Another request | After completion, additional assistance routes to the relevant flow; a new issue requires fresh safety and issue gates. |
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
