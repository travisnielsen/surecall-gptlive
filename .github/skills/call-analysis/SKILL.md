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
- On `gateway.call`, `silence_inserted` counts the 20 ms frames (out of `input_frames`) the
  gateway filled because no caller audio had arrived. More than a few percent means late ACS audio.
- On `gateway.delegation`, `since_caller_transcript_ms` is how long the caller's transcript had
  been complete when the delegation arrived.
- `Speech playback started: queued_ms=` is how long the first audio of an utterance waited in the
  gateway before being sent to ACS. The log time minus `queued_ms` is when GPT-Live delivered it.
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

## Download the ACS recording

Needs `gateway_record_calls = true` and `gateway_export_logs = true`. Run within 24 hours of the
call, a few minutes after it ends:

```bash
uv run python .github/skills/call-analysis/scripts/download_recording.py [call ID]
```

Without a call ID it takes the newest recording. Files go to `.private/call-data/recordings/`:
an unmixed 16 kHz WAV (one channel per participant) and its metadata JSON, which says which
channel is which. The recording is made where the gateway's audio meets ACS, so the caller's
network delay is not in it: pauses the caller hears may be slightly longer.
