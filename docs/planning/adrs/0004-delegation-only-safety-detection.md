---
id: "0004"
title: Detect danger and off-topic calls through delegation only
status: accepted
proposed_date: "2026-12-30"
accepted_date: "2026-12-30"
deciders:
  - Repository Owner
affected_components:
  - src/gateway
  - GPT-Live voice assistant
  - call-observer agent
related:
  - path: docs/planning/adrs/0003-gateway-owned-call-workflow.md
    relation: influenced-by
    note: Detection reuses the observation path and gateway-owned state.
asr_triggers:
  - kind: security
    evidence: docs/architecture.md#backend-and-safety-boundaries
    note: Safety escalation depends on GPT-Live delegating; no fallback exists.
success_criteria:
  - metric: Danger and off-topic handling contract tests
    target: All applicable automated tests pass.
    measurement_window: For changes to delegation, observation or escalation.
    source: tests/test_gateway_workflow_runtime.py and tests/test_gateway_observation_state.py
---

# Detect danger and off-topic calls through delegation only

## Context

In the context of **a demo voice agent that must escalate reported danger and
end calls that stay off topic**,

facing **the choice between relying on GPT-Live to delegate and also checking
calls independently**,

we decided for **delegation-triggered checks only**, where GPT-Live is
instructed to delegate reported danger in every phase and the gateway acts on
the resulting `call-observer` observations,

and against **independent monitoring with idle-speech detection, periodic
safety and topic checks, or a safety timer**,

to achieve **a single observation path that is simpler to reason about and
test**,

accepting that **if GPT-Live fails to delegate reported danger, the gateway does
not act**, that off-topic turns are only counted when delegated, and that
detection quality depends on model behavior that local tests cannot verify.

> Evidence: [Workflow rules](../../architecture.md#workflow-rules).
> Evidence: [Backend and safety boundaries](../../architecture.md#backend-and-safety-boundaries).
> Evidence: [Voice assistant instructions](../../../voice/voice-assistant.yaml).

## Risks and Mitigations

A missed delegation leaves reported danger unhandled. The voice instructions
require delegating danger in every phase, and a positive danger result is not
overridden by a later ordinary result. Neither removes the risk. This design is
for a demo with synthetic data and is not a safety guarantee.

Detecting danger also does not prove that a transfer reaches a person. Teams
transfer completion is currently deferred work.

## Rollback / Exit Strategy

An independent check can be added alongside delegation through a separately
reviewed design. Revisit this decision before any use with real callers.

## Affected Components

The application gateway, GPT-Live voice assistant and `call-observer` agent.

## References

- [Workflow rules](../../architecture.md#workflow-rules)
- [Backend and safety boundaries](../../architecture.md#backend-and-safety-boundaries)
