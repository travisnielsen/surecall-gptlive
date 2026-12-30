---
name: call-analysis
description: >-
  Analyze a demo phone call by joining GPT-Live voice agent, gateway and call observer
  traces and gateway logs from Application Insights into one timeline. Use when asked to review,
  debug or time a test call, explain what the agent said or did, investigate a dropped, slow or
  interrupted call, or when given a voice or observer trace ID, a live_ session ID or a gateway
  call ID.
---

# Call analysis

## Get the timeline

Run from the repository root with a signed-in Azure CLI:

```bash
uv run --no-project .github/skills/call-analysis/scripts/call_timeline.py --list
uv run --no-project .github/skills/call-analysis/scripts/call_timeline.py <id>
```

`<id>` is a voice agent or gateway trace ID, a `live_...` session ID, or the 16-hex `call=` value
from gateway logs. Options: `--since 7d` (default `48h`), `--full` (untruncated text), `--json`
(all attributes), `--no-logs` (spans only), `--app <application id>` (default: the gateway `.env`
connection string).

Spans and log lines take a few minutes to appear. The `gateway.call` span is exported only when
the call ends. Query Application Insights before asking the user to paste any logs.

## How the sources are joined

| Source | Join key |
|--------|----------|
| Voice agent (Foundry) | `session.id` |
| Gateway | `gen_ai.conversation.id`, equal to the voice `session.id` |
| Call observer (Foundry) | Same trace ID as the gateway, through `traceparent` |
| One delegation | `app.delegation.id` equals `microsoft.foundry.voice.delegation.id` |
| Gateway logs (`traces` table) | Session ID, gateway trace ID, or `call=<call ID>` in the line |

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
- Gateway spans and logs hold no transcripts or order text; caller numbers are masked. `log`
  lines carry the workflow state (`Workflow state:`), timing (`Call timing:`) and disconnect or
  hangup detail. Most need `GATEWAY_LOG_LEVEL=DEBUG`.
- `gateway log lines: 0` means export was off (`GATEWAY_EXPORT_LOGS=true` is required, then a
  restart) or the lines have not arrived yet. Exported errors keep only the error type; ask for
  the process log only if a stack trace is needed.
- A call that never reached a Live session shows only log lines; look it up by call ID.

## Report

Lead with what happened and the first point where it diverged from the expected flow. Quote the
timeline lines that show it, separate observed facts from hypotheses, and note any missing source.

Voice and observer spans contain demo transcripts and addresses. Do not copy them into committed
files.
