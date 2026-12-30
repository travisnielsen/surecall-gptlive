---
id: "0003"
title: Keep call workflow state and rules in the gateway
status: accepted
proposed_date: "2026-12-30"
accepted_date: "2026-12-30"
deciders:
  - Repository Owner
affected_components:
  - src/gateway
  - call-observer agent
  - GPT-Live voice assistant
  - Backend service
related:
  - path: docs/planning/adrs/0002-gpt-live-client-delegation.md
    relation: influenced-by
    note: Client delegation gives the gateway the signal that starts each observation.
  - path: docs/planning/adrs/0004-delegation-only-safety-detection.md
    relation: influences
    note: Danger and off-topic checks use the same delegation-triggered observations.
asr_triggers:
  - kind: security
    evidence: docs/architecture.md#backend-and-safety-boundaries
    note: Model output never authorizes an action; gateway gates and backend checks do.
  - kind: maintainability
    evidence: docs/architecture.md#call-workflow
    note: Workflow rules live in application code that can be tested without a model.
  - kind: evolvability
    evidence: docs/architecture.md#gateway-call-state
    note: New call scenarios extend typed observations and gateway rules.
success_criteria:
  - metric: Workflow, observation-state and call-observer contract tests
    target: All applicable automated tests pass.
    measurement_window: For changes to the workflow or observation schema.
    source: tests/test_gateway_workflow_runtime.py, tests/test_gateway_observation_state.py and tests/test_gateway_call_observer.py
---

# Keep call workflow state and rules in the gateway

## Context

A call can report a new work order or ask for the status of one. It needs
address verification, a safety answer, a duplicate check, caller review and a
controlled ending. GPT-Live signals that something needs checking, but its
delegation event names no task. Which component interprets the conversation,
holds the call state and decides what happens next?

> Evidence: [Call workflow](../../architecture.md#call-workflow).
> Evidence: [Workflow runtime](../../../src/gateway/workflow_runtime.py).
> Evidence: [Call observer](../../../src/gateway/call_observer.py).

## Decision Drivers

- Protected actions must not depend on model output alone.
- Workflow rules should be testable without a live model.
- Stale or unsupported interpretations must be rejected.
- A demo should not need another deployed service without a concrete need.

## Considered Options

1. A prompt agent returns typed observations; the gateway owns state and rules.
2. A separate Agent Framework policy agent runs the workflow.

## Decision Outcome

Chosen option: **the `call-observer` prompt agent interprets the conversation,
and the gateway owns state and rules**, because it keeps every action behind
application code without adding a service.

- On each delegation, the gateway sends the retained conversation and current
  call facts to `call-observer`.
- The agent returns observations constrained by a
  [strict schema](../../../voice/call-observer-schema.json). It performs no
  actions.
- The gateway validates the evidence, updates in-memory state, applies its gates
  and calls the backend.
- The backend checks call binding, address and issue gates before protected
  operations.

| Driver | Gateway-owned workflow | Separate policy agent |
|---|---|---|
| Protected actions | Gated by application code and backend checks | Needs its own authorization and result validation |
| Testability | Rules run without a model | Workflow behavior spans another service |
| Stale results | Checked against gateway state revisions | Needs revision checks across a service boundary |
| Deployment | No additional service | One more service to deploy and observe |

```mermaid
flowchart LR
    Live[GPT-Live voice assistant] -->|Delegation| Gateway[Gateway: state and rules]
    Gateway -->|Conversation and call facts| Observer[call-observer agent]
    Observer -->|Typed observations| Gateway
    Gateway -->|Gated operations| Backend[Backend]
    Gateway -->|Directives| Live
```

### Consequences

- Good, because a model cannot create a work order or clear a safety answer by
  itself.
- Good, because failed or unclear inference is never treated as clearance.
- Bad, because every new call scenario needs schema, prompt and gateway rule
  changes, and workflow code in the gateway is large.
- Bad, because call state and duplicate-event detection are in memory. They are
  not exactly-once across restarts, and the gateway handles one call at a time.
- Bad, because each observation adds a model round trip before the gateway can
  act.
- Neutral, because the gates limit actions, not speech: GPT-Live words its own
  replies and can speak independently of backend work.

## Risks and Mitigations

The observer can misread a caller. The gateway requires evidence from caller
speech, rejects stale results and asks the caller to review an issue before a
work order is created.

## Rollback / Exit Strategy

Moving the workflow to another service would need a separately reviewed design.
The typed observation schema is the natural boundary for such a change.

## Affected Components

The application gateway, `call-observer` agent, GPT-Live voice assistant and
backend service.

## Confirmation and review

Run the workflow, observation-state and call-observer tests when these
boundaries change. Evaluate observation quality and spoken behavior separately
with synthetic calls, since local tests use simulated model output. Revisit this
decision if calls must run concurrently or survive a gateway restart, or if
another channel needs the same workflow rules.

## References

- [Current architecture](../../architecture.md)
- [Observer response schema](../../../voice/call-observer-schema.json)
