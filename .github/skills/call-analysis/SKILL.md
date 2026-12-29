---
name: call-analysis
description: >-
  Analyze a SureCall phone call by joining GPT-Live voice agent, gateway and semantic observer
  traces from Application Insights into one timeline. Use when asked to review, debug or time a
  test call, explain what the agent said or did, investigate a dropped, slow or interrupted call,
  or when given a voice or observer trace ID, a live_ session ID or a gateway call ID.
---

# Call analysis

## Get the timeline

Run from the repository root with a signed-in Azure CLI:

```bash
python3 .github/skills/call-analysis/scripts/call_timeline.py --list
python3 .github/skills/call-analysis/scripts/call_timeline.py <id>
```

`<id>` is a voice agent or gateway trace ID, a `live_...` session ID, or the 16-hex `call=` value
from gateway logs. Options: `--since 7d` (default `48h`), `--full` (untruncated text), `--json`
(all span attributes), `--app <application id>` (default: the gateway `.env` connection string).

Spans take a few minutes to appear. The `gateway.call` span is exported only when the call ends.

## How the sources are joined

| Source | Join key |
|--------|----------|
| Voice agent (Foundry) | `session.id` |
| Gateway | `gen_ai.conversation.id`, equal to the voice `session.id` |
| Semantic observer (Foundry) | Same trace ID as the gateway, through `traceparent` |
| One delegation | `surecall.delegation.id` equals `microsoft.foundry.voice.delegation.id` |

Calls made before the gateway exported traces have no link. Their observer spans are matched by
time and shown as `observer?`; say so when relying on them. If a new call shows
`gateway traces: none`, check that the gateway had `APPLICATIONINSIGHTS_CONNECTION_STRING` and was
restarted.

## Reading the timeline

- `+sec` is recorded span time. `@s` is the voice media timeline. They can drift by several
  seconds, so do not infer speech/delegation order from `+sec` alone.
- A delegation's `output` is what the gateway sent. The following `agent` line is what was said.
  Commentary may be reworded.
- `gateway.directive` spans mark the moment the gateway sent an instruction or result.
- `gateway.call` `end_reason` is `gateway_hangup`, `transfer`, `remote_disconnect` (the caller,
  network or ACS dropped first), `live_closed` (the Live session ended first), `error` or
  `cancelled`. `control_state=hangup_unknown` means the hangup request was not confirmed.
- Gateway spans hold no transcripts, phone numbers or order text. Gateway console logs hold the
  workflow state (`Workflow state:`), timing (`Call timing:`) and disconnect or hangup detail;
  ask for them when the timeline does not explain the behavior.

## Report

Lead with what happened and the first point where it diverged from the expected flow. Quote the
timeline lines that show it, separate observed facts from hypotheses, and note any missing source.

Voice and observer spans contain demo transcripts and addresses. Do not copy them into committed
files.
