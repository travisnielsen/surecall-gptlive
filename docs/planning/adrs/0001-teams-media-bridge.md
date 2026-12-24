---
id: "0001"
title: Use an application-owned Teams media bridge
status: proposed
proposed_date: "2026-12-24"
deciders:
  - Repository Owner
affected_components:
  - Teams Phone and Azure Communication Services
  - GPT-Live voice assistant
  - src/surecall_gateway
related:
  - path: docs/planning/adrs/0002-gpt-live-client-delegation.md
    relation: informational
    note: The gateway handles the client-delegation and caller-context decision.
asr_triggers:
  - kind: performance
    evidence: docs/architecture.md
    note: The bridge carries interactive audio.
  - kind: security
    evidence: docs/architecture.md
    note: Call-provider events and media cross trust boundaries.
  - kind: availability
    evidence: docs/architecture.md
    note: Call lifecycle and failure handling affect availability.
  - kind: evolvability
    evidence: User-confirmed ADR frame
    note: The bridge establishes a foundation for future workflows.
success_criteria:
  - metric: Media bridge contract checks
    target: All applicable automated contract tests pass.
    measurement_window: For changes to the bridge.
    source: tests/test_gateway_media.py and tests/test_gateway_app.py
---

# Use an application-owned Teams media bridge

## Context

SureCall needs a Teams calling experience that can use GPT-Live client
delegation. The native Foundry phone path and an application-controlled
calling client place call and media ownership in different places. Research
for this decision documented a native phone-path limitation for client
delegation; revisit that platform constraint as the services evolve.

> Evidence: [Current architecture](../../architecture.md).
> Evidence: [GPT-Live voice agent integration](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/gpt-live-integration).
> Evidence: [ACS audio streaming](https://learn.microsoft.com/en-us/azure/communication-services/how-tos/call-automation/audio-streaming-quickstart).

## Decision drivers

- Support real-time conversation over the existing Teams/ACS calling path.
- Establish trustworthy call and media boundaries.
- Provide an evolvable foundation for future enterprise workflows.

## Considered options

1. Application-owned Teams/ACS media bridge to GPT-Live.
2. Native Foundry phone integration.

## Decision Outcome

Choose **an application-owned media bridge**. It owns the integration of the
Teams/ACS call and its audio with a GPT-Live session, enabling the selected
client-delegation approach. It is an architectural responsibility, not a
requirement for a separate service: the current gateway hosts it.

| Driver | Application-owned bridge | Native phone path |
|---|---|---|
| Client delegation | Supports the chosen approach | Research identified a limitation |
| Operational ownership | Application manages call and media | Platform manages more of the call path |
| Evolvability | Application controls integration | Depends on platform capabilities |

```mermaid
flowchart LR
    Teams[Teams Phone] --> ACS[Azure Communication Services]
    ACS <-->|Call media| Bridge[Application-owned media bridge]
    Bridge <-->|Live session audio| Live[GPT-Live voice assistant]
```

### Consequences

- **Positive:** The application controls how the call is connected and can
  evolve the bridge alongside client-side orchestration.
- **Negative:** The application owns call lifecycle, media handling, failure
  recovery, operational reliability, and provider integration changes.
- **Boundary:** This decision does not establish enterprise readiness,
  caller authentication, reliable interruption handling, or safety guarantees.
  Those require separate design and validation.

## Risks and Mitigations

Provider changes or media failures can disrupt calls; validate contracts and
exercise approved synthetic calls when the integration changes.

## Rollback / Exit Strategy

No automatic migration or compatible rollback is assumed. If the bridge is
replaced, design and approve the replacement and routing change separately.

## Affected Components

Teams/ACS calling, the application gateway, and the GPT-Live voice session.

## Confirmation and review

Exercise the media contract tests when the bridge changes, and use separately
approved synthetic calls to evaluate end-to-end audio and interruption. One
local synthetic call has demonstrated an audible personalized greeting; it
does not validate the deployed route or all failure modes. Revisit this
decision if platform support or enterprise requirements change.

## References

- [Current architecture](../../architecture.md)
- [GPT-Live voice agent integration](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/gpt-live-integration)
- [ACS audio streaming](https://learn.microsoft.com/en-us/azure/communication-services/how-tos/call-automation/audio-streaming-quickstart)
