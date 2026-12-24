---
id: "0002"
title: Own GPT-Live client delegation in the application gateway
status: proposed
proposed_date: "2026-12-24"
deciders:
  - Repository Owner
affected_components:
  - src/surecall_gateway
  - GPT-Live voice assistant
  - Backend MCP service
related:
  - path: docs/planning/adrs/0001-teams-media-bridge.md
    relation: informational
    note: The media bridge connects the calling path to the live session.
asr_triggers:
  - kind: security
    evidence: docs/architecture.md
    note: The gateway handles caller context and backend authorization boundaries.
  - kind: availability
    evidence: docs/architecture.md
    note: Lookup and delegation failures require explicit fallback outcomes.
  - kind: evolvability
    evidence: User-confirmed ADR frame
    note: The gateway provides a foundation for future enterprise workflows.
success_criteria:
  - metric: Gateway delegation and lookup contract checks
    target: All applicable automated contract tests pass.
    measurement_window: For changes to caller context or delegation.
    source: tests/test_gateway_app.py and tests/test_gateway_delegation.py
---

# Own GPT-Live client delegation in the application gateway

## Context

SureCall needs application control over the context supplied to its voice
assistant and the backend work it requests. The current demo also uses a
caller record to personalize a greeting. Future enterprise workflows need a
foundation that separates model interaction from authoritative records and
backend authorization.

> Evidence: [Current architecture](../../architecture.md).
> Evidence: [Gateway delegation implementation](../../../src/surecall_gateway/delegation.py).
> Evidence: [GPT-Live delegation](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/gpt-live-delegation).

## Decision drivers

- Keep application ownership of call context and delegated work.
- Minimize caller data shared with the model.
- Preserve room for future enterprise workflow design.

## Considered options

1. Application-owned client delegation, caller lookup, and controlled backend
   calls.
2. Foundry-managed agent delegation.

## Decision Outcome

Choose **GPT-Live client delegation managed by the application gateway**,
rather than Foundry-managed agent delegation. The gateway controls call-scoped
context and decides which authorized backend interactions are supported.
Caller lookup is initiated from a validated telephony event, independently of
model-requested work. The backend remains authoritative for its records; the
gateway supplies only the minimal relevant greeting fact to the voice session.

| Driver | Application-owned delegation | Foundry-managed agent |
|---|---|---|
| Application control | Explicit ownership of context and work | Work is delegated to the managed agent |
| Data minimization | Gateway selects context to share | Depends on the managed-agent integration |
| Operational responsibility | Gateway owns orchestration | More orchestration is platform-managed |

```mermaid
flowchart LR
    Call[Validated call event] --> Gateway[Application gateway]
    Gateway -->|Caller lookup| Backend[Authoritative backend]
    Backend -->|Lookup result| Gateway
    Gateway <-->|Context and delegated work| Live[GPT-Live voice assistant]
```

### Consequences

- **Positive:** Backend interactions and model-visible context are controlled
  by application code rather than delegated to a managed agent.
- **Negative:** The application owns orchestration, correlation, authorization,
  failure handling, and interpretation of supported delegation requests.
- **Boundary:** Caller ID is a lookup signal, not proof of identity. Context
  acknowledgment does not prove model use or caller playback, and client
  delegation does not guarantee truthful speech.

The current demonstration supports caller-name lookup and a narrowly scoped
connectivity check; protected voice business operations remain blocked. A
separate policy agent and enterprise workflow implementation are deferred,
not rejected or implied by this decision.

## Risks and Mitigations

Misassociated caller context or incorrect delegation can affect a call; bind
context to validated call state, limit supported actions, and test failures.

## Rollback / Exit Strategy

The retired managed-agent approach has no compatibility or migration path.
Any replacement requires a separately reviewed design and rollout.

## Affected Components

The application gateway, GPT-Live voice assistant, and backend MCP service.

## Confirmation and review

Run the relevant caller-context and delegation contract tests when those
boundaries change; separately evaluate spoken behavior with approved synthetic
calls. Revisit the design when enterprise authorization, policy, and workflow
requirements are defined.

## References

- [Current architecture](../../architecture.md)
- [GPT-Live delegation](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/gpt-live-delegation)
